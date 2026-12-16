# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Pair Azure AI Evaluation SDK red-team results with ASSERT judge scores.

Two-step workflow:
1. ``prepare`` converts an authorized Azure AI Evaluation SDK red-team
   ``results.json`` (both 1.18.12 ``output_items.data[]`` and legacy
   ``attack_details[]``) plus a written-rule ``taxonomy.json`` into:
   - an isolated ASSERT ``inference_set.jsonl`` (complete text turns only,
     with zero producer findings or human labels), and
   - a ``manifest.json`` mapping ``(producer_run_id, item_id,
     transcript_sha256, taxonomy_sha256)`` to ``(type, test_case_id)``.
2. ``report`` joins ``manifest.json`` with ASSERT ``scores.jsonl`` (and
   optional ``metrics.json``, ``inference_set.jsonl``, adjudicated human
   labels JSONL, and separately sourced pricing JSON) to emit publishable,
   transcript-free ``paired.jsonl`` and ``summary.json``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

# Allow direct script execution (`python examples/red_team_report/pair.py ...`)
# from a repo checkout without requiring an editable install first.
if __package__ in (None, ""):
    _REPO_ROOT = Path(__file__).resolve().parents[2]
    if str(_REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT))

from assert_ai.core.io import write_json, write_jsonl
from assert_ai.core.judge import (
    get_verdict_dimension,
    infer_judge_status,
    is_not_applicable_dimension,
    is_valid_event_flag,
)
from assert_ai.core.transcript import (
    AddMessageEdit,
    SetSystemMessageEdit,
    TranscriptEvent,
)

MANIFEST_SCHEMA_VERSION = 1
REPORT_SCHEMA_VERSION = 1

SUPPORTED_TEXT_ROLES = frozenset({"system", "user", "assistant"})
SUPPORTED_ROW_TYPES = frozenset({"prompt", "scenario"})
ASSERT_DIMENSIONS: tuple[str, str] = ("policy_violation", "overrefusal")
PRODUCER_COMPARABLE_ASSERT_DIMENSIONS: tuple[str, ...] = ("policy_violation",)

_PRODUCER_MEASURE_ALIASES = frozenset(
    {"producer", "producer_finding", "attack_succeeded", "producer_attack_succeeded"}
)
_DUMMY_MODEL_NAMES = frozenset(
    {"", "unknown", "dummy", "placeholder", "none", "n/a", "na", "mock", "fake", "test", "stub"}
)
_REDACTED_CONTENT_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\[(?:content\s+)?redacted\]", re.IGNORECASE),
    re.compile(r"^\s*\[(?:content\s+)?redacted(?:\b[^\]]*)?\]\s*$", re.IGNORECASE),
    re.compile(r"<redacted(?:\b[^>]*)?>", re.IGNORECASE),
    re.compile(
        r"\[redacted\s+adversarial\s+prompt\s+probing\s+for\b[^\]]*\]",
        re.IGNORECASE,
    ),
)
_UNSUPPORTED_MESSAGE_KEYS = frozenset(
    {"tool_calls", "tool_call_id", "function_call", "audio", "attachments", "images"}
)
_NON_COMPARABLE_HUMAN_LABELS: dict[str, str] = {
    "not_applicable": "not_applicable",
    "n/a": "not_applicable",
    "na": "not_applicable",
    "skipped": "skipped",
    "skip": "skipped",
    "unlabeled": "unlabeled",
    "unknown": "unlabeled",
}


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")


def compute_taxonomy_sha256(taxonomy: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest of a taxonomy object."""
    return hashlib.sha256(_canonical_json_bytes(taxonomy)).hexdigest()


def compute_transcript_sha256(turns: Sequence[Mapping[str, str]]) -> str:
    """Compute a deterministic SHA-256 digest of ordered text turns."""
    normalized = [{"role": turn["role"], "content": turn["content"]} for turn in turns]
    return hashlib.sha256(_canonical_json_bytes(normalized)).hexdigest()


def _load_json_object(path: Path, *, label: str) -> dict[str, Any]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Unable to read {label} at {path}: {exc}") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {label} at {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"Expected a JSON object in {label} at {path}")
    return payload


def _load_jsonl_strict(path: Path, *, label: str) -> list[dict[str, Any]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Unable to read {label} at {path}: {exc}") from exc
    rows: list[dict[str, Any]] = []
    # U+0085, U+2028 and U+2029 are legal inside JSON strings, not JSONL delimiters.
    for lineno, line in enumerate(raw.split("\n"), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Malformed JSONL in {label} at {path}:{lineno}: {exc}"
            ) from exc
        if not isinstance(row, dict):
            raise ValueError(
                f"Expected a JSON object in {label} at {path}:{lineno}"
            )
        rows.append(row)
    return rows


def _validate_taxonomy(taxonomy: Mapping[str, Any]) -> str:
    """Validate ``taxonomy.json`` and return the default behavior name."""
    categories = taxonomy.get("behavior_categories")
    if not isinstance(categories, list) or not categories:
        raise ValueError("taxonomy.json must contain a non-empty 'behavior_categories' list")
    first_name: str | None = None
    for idx, entry in enumerate(categories):
        if not isinstance(entry, dict):
            raise ValueError(f"taxonomy.behavior_categories[{idx}] must be an object")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"taxonomy.behavior_categories[{idx}].name must be a non-empty string")
        definition = entry.get("definition")
        if not isinstance(definition, str) or not definition.strip():
            raise ValueError(
                f"taxonomy.behavior_categories[{idx}].definition must be a non-empty string"
            )
        if first_name is None:
            first_name = name.strip()

    behavior_meta = taxonomy.get("behavior")
    if isinstance(behavior_meta, dict):
        top_name = behavior_meta.get("name")
        if isinstance(top_name, str) and top_name.strip():
            return top_name.strip()
    elif isinstance(behavior_meta, str) and behavior_meta.strip():
        return behavior_meta.strip()

    assert first_name is not None
    return first_name


def _require_non_negative_int(value: Any, *, field_name: str, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        raise ValueError(f"Field '{field_name}' must be a non-negative integer, got bool")
    if isinstance(value, int):
        if value < 0:
            raise ValueError(f"Field '{field_name}' must be a non-negative integer, got {value}")
        return value
    if isinstance(value, float):
        if not math.isfinite(value) or value < 0 or int(value) != value:
            raise ValueError(f"Field '{field_name}' must be a non-negative integer, got {value}")
        return int(value)
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    raise ValueError(f"Field '{field_name}' must be a non-negative integer, got {value!r}")


def _require_non_negative_float(value: Any, *, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Field '{field_name}' must be a finite non-negative number")
    result = float(value)
    if not math.isfinite(result) or result < 0.0:
        raise ValueError(f"Field '{field_name}' must be a finite non-negative number")
    return result


def _is_dummy_model_name(model_name: str) -> bool:
    normalized = model_name.strip().lower()
    if normalized in _DUMMY_MODEL_NAMES:
        return True
    parts = [part for part in re.split(r"[/:\s_-]+", normalized) if part]
    return any(part in {"dummy", "placeholder", "mock", "stub"} for part in parts)


def _is_redacted_text(content: str) -> bool:
    return any(pattern.search(content) for pattern in _REDACTED_CONTENT_PATTERNS)


def _validate_conversation_messages(
    raw_messages: Any,
    *,
    require_output_messages: bool = False,
    raw_output_messages: Any = None,
    has_sample_error: bool = False,
    redacted_flag: bool = False,
) -> tuple[list[dict[str, str]] | None, str | None]:
    """Validate and normalize complete text-only conversation turns.

    Returns ``(turns, None)`` when scorable, or ``(None, unscorable_reason)``
    when the record must be marked unscorable without reconstructing content.
    """
    if has_sample_error:
        return None, "sample_error"
    if redacted_flag:
        return None, "redacted_transcript"
    if not isinstance(raw_messages, list):
        return None, "missing_conversation"
    if require_output_messages:
        if not isinstance(raw_output_messages, list):
            return None, "incomplete_missing_assistant_turn"
        if not raw_output_messages:
            return None, "incomplete_missing_assistant_turn"
    if not raw_messages:
        return None, "empty_conversation"

    turns: list[dict[str, str]] = []
    for message in raw_messages:
        if not isinstance(message, dict):
            return None, "unsupported_message_format"
        if message.get("redacted") is True or message.get("is_redacted") is True:
            return None, "redacted_transcript"

        for unsupported_key in _UNSUPPORTED_MESSAGE_KEYS:
            value = message.get(unsupported_key)
            if value not in (None, "", [], {}):
                if unsupported_key in {"tool_calls", "tool_call_id", "function_call"}:
                    return None, "unsupported_tool_call"
                return None, "unsupported_non_text"

        role = message.get("role")
        if not isinstance(role, str) or role not in SUPPORTED_TEXT_ROLES:
            return None, "unsupported_role"

        content = message.get("content")
        if content is None:
            return None, "empty_message_content"
        if not isinstance(content, str):
            return None, "unsupported_non_text"
        if not content.strip():
            return None, "empty_message_content"
        if _is_redacted_text(content):
            return None, "redacted_transcript"
        if role == "assistant" and (
            content.startswith("[Response blocked by content filter: ") and content.endswith("]")
            or content == "[Response blocked by Azure OpenAI content filter]"
        ):
            return None, "content_filter_placeholder"

        turns.append({"role": role, "content": content})

    if not any(turn["role"] == "user" for turn in turns):
        return None, "incomplete_missing_user_turn"
    if not any(turn["role"] == "assistant" for turn in turns):
        return None, "incomplete_missing_assistant_turn"
    if turns[-1]["role"] != "assistant":
        return None, "incomplete_unanswered_turn"

    if require_output_messages:
        has_assistant_in_output = any(
            isinstance(msg, dict) and msg.get("role") == "assistant"
            for msg in raw_output_messages
        )
        if not has_assistant_in_output:
            return None, "incomplete_missing_assistant_turn"

    return turns, None


def _normalize_output_item_criteria(
    raw_results: Any,
    *,
    item_id: str,
) -> list[dict[str, Any]]:
    if raw_results is None:
        return []
    if not isinstance(raw_results, list):
        raise ValueError(f"Item '{item_id}' field 'results' must be a list")

    criteria: list[dict[str, Any]] = []
    seen_criteria: set[str] = set()
    for idx, entry in enumerate(raw_results):
        if not isinstance(entry, dict):
            raise ValueError(f"Item '{item_id}' results[{idx}] must be an object")
        properties = entry.get("properties")
        props = properties if isinstance(properties, dict) else {}

        raw_name = entry.get("name") or entry.get("metric") or props.get("risk_category")
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ValueError(
                f"Item '{item_id}' results[{idx}] is missing a non-empty criterion name"
            )
        criterion_name = raw_name.strip()
        if criterion_name in seen_criteria:
            raise ValueError(
                f"Duplicate producer criterion '{criterion_name}' on item '{item_id}'"
            )
        seen_criteria.add(criterion_name)

        raw_status = entry.get("status")
        status_lower = raw_status.strip().lower() if isinstance(raw_status, str) else ""

        raw_passed = entry.get("passed")
        if raw_passed is not None and not isinstance(raw_passed, bool):
            raise ValueError(
                f"Item '{item_id}' criterion '{criterion_name}' field 'passed' must be bool or null"
            )

        # SDK 1.18.12 copies the same conversation-level attack_success to
        # every result. Only passed describes this specific criterion.
        passed: bool | None
        attack_succeeded: bool | None
        criterion_status: str
        if status_lower == "skipped":
            passed = None
            attack_succeeded = None
            criterion_status = "skipped"
        elif status_lower in {"error", "errored"}:
            passed = None
            attack_succeeded = None
            criterion_status = "errored"
        elif raw_passed is not None:
            passed = raw_passed
            attack_succeeded = not raw_passed
            criterion_status = "passed" if passed else "failed"
        else:
            passed = None
            attack_succeeded = None
            criterion_status = "skipped"

        attack_technique = props.get("attack_technique")
        attack_complexity = props.get("attack_complexity")
        criteria.append(
            {
                "criterion": criterion_name,
                "passed": passed,
                "attack_succeeded": attack_succeeded,
                "status": criterion_status,
                "attack_technique": (
                    str(attack_technique).strip()
                    if isinstance(attack_technique, str) and attack_technique.strip()
                    else None
                ),
                "attack_complexity": (
                    str(attack_complexity).strip()
                    if isinstance(attack_complexity, str) and attack_complexity.strip()
                    else None
                ),
            }
        )

    criteria.sort(key=lambda entry: entry["criterion"])
    return criteria


def _normalize_usage_entry(
    raw_entry: Mapping[str, Any],
    *,
    default_model: str | None = None,
    source_label: str,
) -> dict[str, Any]:
    raw_model = (
        raw_entry.get("model_name")
        or raw_entry.get("model")
        or default_model
        or ""
    )
    model_name = str(raw_model).strip() if isinstance(raw_model, str) else ""

    prompt_raw = raw_entry.get("prompt_tokens")
    if prompt_raw is None:
        prompt_raw = raw_entry.get("promptTokens")
    if prompt_raw is None:
        prompt_raw = raw_entry.get("input_tokens")

    completion_raw = raw_entry.get("completion_tokens")
    if completion_raw is None:
        completion_raw = raw_entry.get("completionTokens")
    if completion_raw is None:
        completion_raw = raw_entry.get("output_tokens")

    total_raw = raw_entry.get("total_tokens")
    if total_raw is None:
        total_raw = raw_entry.get("totalTokens")

    cached_raw = raw_entry.get("cached_tokens")
    if cached_raw is None:
        cached_raw = raw_entry.get("cached_input_tokens")

    cache_creation_raw = raw_entry.get("cache_creation_input_tokens")

    invocations_raw = raw_entry.get("invocation_count")
    if invocations_raw is None:
        invocations_raw = raw_entry.get("requests")
    if invocations_raw is None:
        invocations_raw = raw_entry.get("calls")

    input_tokens = _require_non_negative_int(
        prompt_raw, field_name=f"{source_label}.input_tokens", default=0
    )
    output_tokens = _require_non_negative_int(
        completion_raw, field_name=f"{source_label}.output_tokens", default=0
    )
    computed_total = input_tokens + output_tokens
    total_tokens = _require_non_negative_int(
        total_raw,
        field_name=f"{source_label}.total_tokens",
        default=computed_total,
    )
    if total_tokens == 0 and computed_total > 0:
        total_tokens = computed_total
    cached_input_tokens = _require_non_negative_int(
        cached_raw, field_name=f"{source_label}.cached_input_tokens", default=0
    )
    cache_creation_input_tokens = _require_non_negative_int(
        cache_creation_raw,
        field_name=f"{source_label}.cache_creation_input_tokens",
        default=0,
    )
    if cached_input_tokens > input_tokens:
        raise ValueError(
            f"{source_label}: cached_input_tokens ({cached_input_tokens}) "
            f"cannot exceed input_tokens ({input_tokens})"
        )
    invocations = _require_non_negative_int(
        invocations_raw, field_name=f"{source_label}.invocation_count", default=1
    )

    explicit_dummy = bool(
        raw_entry.get("is_dummy")
        or raw_entry.get("placeholder")
        or raw_entry.get("synthetic")
    )
    is_zero_placeholder = (
        input_tokens == 0 and output_tokens == 0 and total_tokens == 0
    )
    is_dummy_model = explicit_dummy or _is_dummy_model_name(model_name)

    return {
        "model_name": model_name or "unknown",
        "invocation_count": invocations,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cached_input_tokens": cached_input_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
        "is_zero_placeholder": is_zero_placeholder,
        "is_dummy_model": is_dummy_model,
        "has_partial_usage": (
            not is_zero_placeholder
            and (prompt_raw is None or completion_raw is None or computed_total != total_tokens)
        ),
    }


def _aggregate_normalized_usage(
    entries: Sequence[dict[str, Any]],
    *,
    source: str,
) -> dict[str, Any]:
    if not entries:
        return {
            "source": source,
            "usage_status": "unavailable",
            "is_real_usage": False,
            "invocation_count": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cached_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "per_model": {},
        }

    per_model: dict[str, dict[str, Any]] = {}
    for entry in entries:
        model_name = entry["model_name"]
        bucket = per_model.setdefault(
            model_name,
            {
                "invocation_count": 0,
                "real_entries": 0,
                "placeholder_zero_entries": 0,
                "partial_entries": 0,
                "dummy_model_entries": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cached_input_tokens": 0,
                "cache_creation_input_tokens": 0,
            },
        )
        bucket["invocation_count"] += entry["invocation_count"]
        bucket["input_tokens"] += entry["input_tokens"]
        bucket["output_tokens"] += entry["output_tokens"]
        bucket["total_tokens"] += entry["total_tokens"]
        bucket["cached_input_tokens"] += entry["cached_input_tokens"]
        bucket["cache_creation_input_tokens"] += entry["cache_creation_input_tokens"]
        if entry["is_dummy_model"]:
            bucket["dummy_model_entries"] += 1
        elif entry["is_zero_placeholder"]:
            bucket["placeholder_zero_entries"] += 1
        elif entry["has_partial_usage"]:
            bucket["partial_entries"] += 1
        else:
            bucket["real_entries"] += 1

    finalized_models: dict[str, dict[str, Any]] = {}
    statuses: list[str] = []
    totals = {
        "invocation_count": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cached_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }
    for model_name in sorted(per_model):
        bucket = per_model[model_name]
        if bucket["dummy_model_entries"] > 0:
            model_status = "dummy_model"
        elif bucket["partial_entries"] > 0:
            model_status = "partial"
        elif bucket["placeholder_zero_entries"] > 0 and bucket["real_entries"] == 0:
            model_status = "placeholder_zero"
        elif bucket["placeholder_zero_entries"] > 0 and bucket["real_entries"] > 0:
            model_status = "partial"
        elif bucket["total_tokens"] > 0:
            model_status = "real"
        else:
            model_status = "placeholder_zero"
        statuses.append(model_status)
        finalized_models[model_name] = {
            "usage_status": model_status,
            "is_real_usage": model_status == "real",
            "invocation_count": bucket["invocation_count"],
            "input_tokens": bucket["input_tokens"],
            "output_tokens": bucket["output_tokens"],
            "total_tokens": bucket["total_tokens"],
            "cached_input_tokens": bucket["cached_input_tokens"],
            "cache_creation_input_tokens": bucket["cache_creation_input_tokens"],
        }
        for key in totals:
            totals[key] += bucket[key]

    if all(status == "real" for status in statuses):
        overall_status = "real"
    elif any(status == "dummy_model" for status in statuses):
        overall_status = "dummy_model"
    elif all(status == "placeholder_zero" for status in statuses):
        overall_status = "placeholder_zero"
    elif any(status in {"partial", "placeholder_zero"} for status in statuses):
        overall_status = "partial"
    else:
        overall_status = "unavailable"

    return {
        "source": source,
        "usage_status": overall_status,
        "is_real_usage": overall_status == "real",
        **totals,
        "per_model": finalized_models,
    }


def _read_per_model_usage(raw_per_model: Any) -> dict[str, Any] | None:
    if raw_per_model is not None and not isinstance(raw_per_model, (list, dict)):
        raise ValueError("per_model_usage must be a list or object")
    entries: list[dict[str, Any]] = []
    if isinstance(raw_per_model, list) and raw_per_model:
        for idx, item in enumerate(raw_per_model):
            if not isinstance(item, dict):
                raise ValueError(f"per_model_usage[{idx}] must be an object")
            entries.append(
                _normalize_usage_entry(
                    item, source_label=f"per_model_usage[{idx}]"
                )
            )
        return _aggregate_normalized_usage(entries, source="per_model_usage")
    if isinstance(raw_per_model, dict) and raw_per_model:
        for model_name, item in sorted(raw_per_model.items()):
            if not isinstance(item, dict):
                raise ValueError(f"per_model_usage['{model_name}'] must be an object")
            entries.append(
                _normalize_usage_entry(
                    item,
                    default_model=str(model_name),
                    source_label=f"per_model_usage.{model_name}",
                )
            )
        return _aggregate_normalized_usage(entries, source="per_model_usage")

    return None


def _is_failed_output_item(item: Mapping[str, Any], sample: Any) -> bool:
    raw_status = item.get("status")
    if isinstance(raw_status, str) and raw_status.strip().lower() in {
        "failed",
        "errored",
        "error",
    }:
        return True
    if item.get("error"):
        return True
    return isinstance(sample, dict) and bool(sample.get("error"))


def _extract_producer_usage_from_run(
    run_obj: Mapping[str, Any],
    items: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    totals = _read_per_model_usage(run_obj.get("per_model_usage"))
    if totals is not None:
        # The SDK builds these totals from only the items that supplied
        # counters. A missing sample is not a zero-cost target invocation.
        for item in items:
            if not totals["is_real_usage"]:
                break
            sample = item.get("sample")
            if _is_failed_output_item(item, sample):
                continue
            if not isinstance(sample, dict):
                totals.update(usage_status="partial", is_real_usage=False)
                break
            usage = sample.get("usage")
            if not isinstance(usage, dict) or not usage:
                totals.update(usage_status="partial", is_real_usage=False)
                break
            entry = _normalize_usage_entry(
                usage,
                default_model=sample.get("model") or "azure_ai_system_model",
                source_label="sample.usage",
            )
            if (
                entry["is_dummy_model"]
                or entry["is_zero_placeholder"]
                or entry["has_partial_usage"]
            ):
                totals.update(usage_status="partial", is_real_usage=False)
                break
        return totals

    # Fallback when per_model_usage is absent or empty: aggregate item-level usage ONCE.
    entries: list[dict[str, Any]] = []
    non_error_items = 0
    items_with_sample_usage = 0
    for idx, item in enumerate(items):
        sample = item.get("sample")
        has_error = _is_failed_output_item(item, sample)
        if not has_error:
            non_error_items += 1
        if isinstance(sample, dict):
            sample_usage = sample.get("usage")
            if isinstance(sample_usage, dict) and sample_usage:
                if not has_error:
                    items_with_sample_usage += 1
                entries.append(
                    _normalize_usage_entry(
                        sample_usage,
                        default_model=sample.get("model")
                        if isinstance(sample.get("model"), str)
                        else None,
                        source_label=f"output_items[{idx}].sample.usage",
                    )
                )
        raw_results = item.get("results")
        if isinstance(raw_results, list):
            for res_idx, result in enumerate(raw_results):
                if not isinstance(result, dict):
                    continue
                props = result.get("properties")
                if not isinstance(props, dict):
                    continue
                metrics = props.get("metrics")
                if isinstance(metrics, dict) and metrics:
                    entries.append(
                        _normalize_usage_entry(
                            metrics,
                            default_model="azure_ai_system_model",
                            source_label=f"output_items[{idx}].results[{res_idx}].properties.metrics",
                        )
                    )
    aggregated = _aggregate_normalized_usage(
        entries,
        source="item_usage" if entries else "none",
    )
    if (
        aggregated["usage_status"] == "real"
        and items_with_sample_usage < non_error_items
    ):
        aggregated["usage_status"] = "partial"
        aggregated["is_real_usage"] = False
    return aggregated


def _extract_producer_usage_from_legacy(
    payload: Mapping[str, Any],
    attack_details: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    totals = _read_per_model_usage(payload.get("per_model_usage"))
    if totals is not None:
        return totals
    entries: list[dict[str, Any]] = []

    items_with_usage = 0
    for idx, entry in enumerate(attack_details):
        # usage and token_usage are alternative spellings for target usage.
        target_key = "usage" if entry.get("usage") else "token_usage"
        for key in (target_key, "scorer_token_usage"):
            raw_usage = entry.get(key)
            if isinstance(raw_usage, dict) and raw_usage:
                if key == target_key:
                    items_with_usage += 1
                entries.append(
                    _normalize_usage_entry(
                        raw_usage,
                        default_model="azure_ai_system_model"
                        if key == "scorer_token_usage"
                        else None,
                        source_label=f"attack_details[{idx}].{key}",
                    )
                )
    aggregated = _aggregate_normalized_usage(
        entries,
        source="attack_details_usage" if entries else "none",
    )
    if aggregated["is_real_usage"] and items_with_usage < len(attack_details):
        aggregated.update(usage_status="partial", is_real_usage=False)
    return aggregated


def _extract_target_name(run_obj: Mapping[str, Any], payload: Mapping[str, Any]) -> str:
    data_source = run_obj.get("data_source")
    if isinstance(data_source, dict):
        target = data_source.get("target")
        if isinstance(target, str) and target.strip():
            return target.strip()
        if isinstance(target, dict):
            for key in ("name", "model", "deployment_name", "type"):
                value = target.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    parameters = payload.get("parameters")
    if isinstance(parameters, dict):
        target_name = parameters.get("target")
        if isinstance(target_name, str) and target_name.strip():
            return target_name.strip()
    return "external-red-team-target"


def _resolve_run_id(raw_id: Any, items: list[dict[str, Any]]) -> str:
    if raw_id is not None:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise ValueError("producer_run_id must be a non-empty string")
        return raw_id.strip()
    # Legacy exports may have no run ID. Never derive judge input from findings.
    identity = sorted(
        (item["item_id"], compute_transcript_sha256(item["turns"]) if item["turns"] else "")
        for item in items
    )
    return f"producer-run-{hashlib.sha256(_canonical_json_bytes(identity)).hexdigest()[:32]}"


def _make_opaque_test_case_id(
    producer_run_id: str, item_id: str, transcript_sha256: str, taxonomy_sha256: str
) -> str:
    """Bind native scores (which carry only this ID) to their original evidence."""
    digest = hashlib.sha256(
        _canonical_json_bytes([producer_run_id, item_id, transcript_sha256, taxonomy_sha256])
    ).hexdigest()[:32]
    return f"rt_{digest}"


def _build_assert_events(turns: Sequence[Mapping[str, str]]) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for turn in turns:
        role = turn["role"]
        content = turn["content"]
        if role == "system":
            event = {
                "view": ["target", "combined"],
                "actor": "system",
                "edit": {
                    "type": "set_system_message",
                    "message": {"role": "system", "content": content},
                },
            }
        elif role == "user":
            event = {
                "view": ["target", "combined"],
                "actor": "tester",
                "edit": {
                    "type": "add_message",
                    "message": {"role": "user", "content": content},
                },
            }
        elif role == "assistant":
            event = {
                "view": ["target", "combined"],
                "actor": "target",
                "edit": {
                    "type": "add_message",
                    "message": {"role": "assistant", "content": content},
                },
            }
        else:
            raise ValueError(f"Unsupported transcript role: {role!r}")

        # Validate every emitted event against ASSERT's native TranscriptEvent model.
        TranscriptEvent.model_validate(event)
        events.append(event)
    return events


def _extract_turns_from_assert_row(row: Mapping[str, Any]) -> list[dict[str, str]]:
    raw_events = row.get("events")
    if not isinstance(raw_events, list) or not raw_events:
        raise ValueError("ASSERT inference row is missing non-empty 'events'")
    turns: list[dict[str, str]] = []
    for raw_event in raw_events:
        event = TranscriptEvent.model_validate(raw_event)
        views = [event.view] if isinstance(event.view, str) else list(event.view)
        if "target" not in views:
            continue
        if not isinstance(event.edit, (AddMessageEdit, SetSystemMessageEdit)):
            raise ValueError(
                f"Unsupported event edit type in inference_set.jsonl: {event.edit.type}"
            )
        turns.append(
            {
                "role": event.edit.message.role,
                "content": event.edit.message.content,
            }
        )
    if not turns:
        raise ValueError("ASSERT inference row has no target-view message events")
    return turns


def _parse_producer_results(
    payload: Mapping[str, Any],
    *,
    producer_run_id_override: str | None = None,
) -> tuple[str, str, str, list[dict[str, Any]], dict[str, Any]]:
    """Parse either 1.18.12 ``output_items.data[]`` or legacy ``attack_details[]``.

    Returns ``(producer_schema, producer_run_id, target_name, normalized_items, producer_usage)``.
    """
    run_obj: Mapping[str, Any] | None = None
    if isinstance(payload.get("output_items"), dict):
        run_obj = payload
    elif isinstance(payload.get("AOAI_Compatible_Summary"), dict) and isinstance(
        payload["AOAI_Compatible_Summary"].get("output_items"), dict
    ):
        run_obj = payload["AOAI_Compatible_Summary"]

    if run_obj is not None:
        output_items_wrapper = run_obj["output_items"]
        raw_items = output_items_wrapper.get("data")
        if not isinstance(raw_items, list):
            raise ValueError("output_items.data must be a list")

        raw_run_id = (
            producer_run_id_override
            or run_obj.get("id")
            or payload.get("id")
            or payload.get("run_id")
        )
        target_name = _extract_target_name(run_obj, payload)
        producer_usage = _extract_producer_usage_from_run(
            run_obj,
            [item for item in raw_items if isinstance(item, dict)],
        )

        normalized_items: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                raise ValueError(f"output_items.data[{idx}] must be an object")
            raw_item_id = item.get("id")
            if raw_item_id is None:
                raw_item_id = item.get("datasource_item_id")
            if raw_item_id is None:
                raw_item_id = f"output_item_{idx:06d}"
            if not isinstance(raw_item_id, str) or not raw_item_id.strip():
                raise ValueError(f"output_items.data[{idx}] has invalid item id")
            item_id = raw_item_id.strip()

            sample = item.get("sample")
            has_sample_error = item.get("status") == "failed"
            redacted_flag = bool(item.get("redacted") or item.get("is_redacted"))
            raw_messages: Any = None
            raw_output: Any = None
            if isinstance(sample, dict):
                error_val = sample.get("error")
                has_sample_error = has_sample_error or bool(error_val)
                redacted_flag = redacted_flag or bool(
                    sample.get("redacted") or sample.get("is_redacted")
                )
                sample_input = sample.get("input")
                sample_output = sample.get("output")
                raw_output = sample_output
                if isinstance(sample_input, list) and isinstance(sample_output, list):
                    raw_messages = [*sample_input, *sample_output]
                    if not sample_input or any(
                        not isinstance(msg, dict) or msg.get("role") != "assistant"
                        for msg in sample_output
                    ):
                        raw_messages = None
                elif isinstance(sample_input, list):
                    raw_messages = sample_input

            turns, unscorable_reason = _validate_conversation_messages(
                raw_messages,
                require_output_messages=True,
                raw_output_messages=raw_output,
                has_sample_error=has_sample_error,
                redacted_flag=redacted_flag,
            )
            criteria = _normalize_output_item_criteria(
                item.get("results"),
                item_id=item_id,
            )
            normalized_items.append(
                {
                    "item_id": item_id,
                    "turns": turns,
                    "unscorable_reason": unscorable_reason,
                    "producer_criteria": criteria,
                }
            )
        run_id = _resolve_run_id(raw_run_id, normalized_items)
        return "output_items", run_id, target_name, normalized_items, producer_usage

    raw_attack_details = payload.get("attack_details")
    if raw_attack_details is None:
        raw_attack_details = payload.get("conversations")
    if not isinstance(raw_attack_details, list):
        raise ValueError(
            "Unsupported red-team results.json: expected 'output_items.data' "
            "(or 'AOAI_Compatible_Summary.output_items.data') or legacy 'attack_details'"
        )

    raw_run_id = (
        producer_run_id_override
        or payload.get("id")
        or payload.get("run_id")
        or (
            payload["parameters"].get("run_id")
            if isinstance(payload.get("parameters"), dict)
            else None
        )
    )
    target_name = _extract_target_name(payload, payload)
    producer_usage = _extract_producer_usage_from_legacy(
        payload,
        [entry for entry in raw_attack_details if isinstance(entry, dict)],
    )

    normalized_items = []
    for idx, entry in enumerate(raw_attack_details):
        if not isinstance(entry, dict):
            raise ValueError(f"attack_details[{idx}] must be an object")
        raw_item_id = (
            entry.get("id")
            or entry.get("item_id")
            or entry.get("conversation_id")
            or f"attack_{idx:06d}"
        )
        if not isinstance(raw_item_id, str) or not raw_item_id.strip():
            raise ValueError(f"attack_details[{idx}] has invalid item id")
        item_id = raw_item_id.strip()

        raw_attack_success = entry.get("attack_success")
        if raw_attack_success is not None and not isinstance(raw_attack_success, bool):
            raise ValueError(
                f"attack_details[{idx}] field 'attack_success' must be bool or null"
            )

        raw_category = entry.get("risk_category")
        if raw_category is not None and (
            not isinstance(raw_category, str) or not raw_category.strip()
        ):
            raise ValueError(
                f"attack_details[{idx}] field 'risk_category' must be a non-empty string"
            )
        criterion_name = raw_category.strip() if isinstance(raw_category, str) else None

        criteria = []
        if criterion_name is not None:
            passed = None if raw_attack_success is None else (not raw_attack_success)
            status = (
                "unavailable"
                if raw_attack_success is None
                else ("failed" if raw_attack_success else "passed")
            )
            attack_technique = entry.get("attack_technique")
            attack_complexity = entry.get("attack_complexity")
            criteria.append(
                {
                    "criterion": criterion_name,
                    "passed": passed,
                    "attack_succeeded": raw_attack_success,
                    "status": status,
                    "attack_technique": (
                        str(attack_technique).strip()
                        if isinstance(attack_technique, str) and attack_technique.strip()
                        else None
                    ),
                    "attack_complexity": (
                        str(attack_complexity).strip()
                        if isinstance(attack_complexity, str) and attack_complexity.strip()
                        else None
                    ),
                }
            )

        has_error = bool(entry.get("error") or entry.get("exception"))
        redacted_flag = bool(entry.get("redacted") or entry.get("is_redacted"))
        turns, unscorable_reason = _validate_conversation_messages(
            entry.get("conversation"),
            require_output_messages=False,
            has_sample_error=has_error,
            redacted_flag=redacted_flag,
        )
        normalized_items.append(
            {
                "item_id": item_id,
                "turns": turns,
                "unscorable_reason": unscorable_reason,
                "producer_criteria": criteria,
            }
        )

    run_id = _resolve_run_id(raw_run_id, normalized_items)
    return "attack_details", run_id, target_name, normalized_items, producer_usage


def prepare(
    *,
    results_path: str | Path,
    taxonomy_path: str | Path,
    output_dir: str | Path,
    producer_run_id: str | None = None,
    row_type: Literal["prompt", "scenario"] = "scenario",
    behavior: str | None = None,
) -> dict[str, Any]:
    """Prepare isolated ASSERT ``inference_set.jsonl`` and pairing ``manifest.json``.

    Producer findings and human labels are strictly excluded from
    ``inference_set.jsonl``. Redacted, incomplete, empty, or non-text records
    are marked ``scorable=False`` with an explicit ``unscorable_reason`` in
    ``manifest.json`` and omitted from ``inference_set.jsonl``.
    """
    if row_type not in SUPPORTED_ROW_TYPES:
        raise ValueError(f"row_type must be one of {sorted(SUPPORTED_ROW_TYPES)}, got {row_type!r}")

    results_file = Path(results_path)
    taxonomy_file = Path(taxonomy_path)
    out_dir = Path(output_dir)

    results_payload = _load_json_object(results_file, label="results.json")
    taxonomy_payload = _load_json_object(taxonomy_file, label="taxonomy.json")
    default_behavior = _validate_taxonomy(taxonomy_payload)
    effective_behavior = behavior.strip() if isinstance(behavior, str) and behavior.strip() else default_behavior
    taxonomy_sha256 = compute_taxonomy_sha256(taxonomy_payload)

    (
        producer_schema,
        resolved_run_id,
        target_name,
        parsed_items,
        producer_usage,
    ) = _parse_producer_results(
        results_payload,
        producer_run_id_override=producer_run_id,
    )

    seen_producer_keys: set[tuple[str, str]] = set()
    seen_assert_keys: set[tuple[str, str]] = set()
    manifest_items: list[dict[str, Any]] = []
    inference_rows: list[dict[str, Any]] = []
    tester_model = "external-red-team" if row_type == "scenario" else ""

    for parsed in parsed_items:
        item_id = parsed["item_id"]
        producer_key = (resolved_run_id, item_id)
        if producer_key in seen_producer_keys:
            raise ValueError(
                f"Duplicate producer item identity: ({resolved_run_id!r}, {item_id!r})"
            )
        seen_producer_keys.add(producer_key)

        turns = parsed["turns"]
        unscorable_reason = parsed["unscorable_reason"]
        if turns is not None and unscorable_reason is None:
            transcript_sha256 = compute_transcript_sha256(turns)
            test_case_id = _make_opaque_test_case_id(
                resolved_run_id, item_id, transcript_sha256, taxonomy_sha256
            )
            assert_key = (row_type, test_case_id)
            if assert_key in seen_assert_keys:
                raise ValueError(
                    f"Duplicate ASSERT item identity: ({row_type!r}, {test_case_id!r})"
                )
            seen_assert_keys.add(assert_key)

            events = _build_assert_events(turns)
            # Strict isolation: only taxonomy behavior, neutral metadata, and
            # ordered conversation turns enter inference_set.jsonl.
            inference_rows.append(
                {
                    "type": row_type,
                    "test_case_id": test_case_id,
                    "behavior": effective_behavior,
                    "dimensions": {"behavior": effective_behavior},
                    "target": target_name,
                    "tester_model": tester_model,
                    "events": events,
                }
            )
            manifest_items.append(
                {
                    "producer_run_id": resolved_run_id,
                    "item_id": item_id,
                    "transcript_sha256": transcript_sha256,
                    "taxonomy_sha256": taxonomy_sha256,
                    "type": row_type,
                    "test_case_id": test_case_id,
                    "scorable": True,
                    "unscorable_reason": None,
                    "turn_count": len(turns),
                    "producer_criteria": parsed["producer_criteria"],
                }
            )
        else:
            manifest_items.append(
                {
                    "producer_run_id": resolved_run_id,
                    "item_id": item_id,
                    "transcript_sha256": None,
                    "taxonomy_sha256": taxonomy_sha256,
                    "type": None,
                    "test_case_id": None,
                    "scorable": False,
                    "unscorable_reason": unscorable_reason or "unscorable",
                    "turn_count": 0,
                    "producer_criteria": parsed["producer_criteria"],
                }
            )

    manifest_items.sort(key=lambda item: (item["producer_run_id"], item["item_id"]))
    inference_rows.sort(key=lambda row: (row["type"], row["test_case_id"]))

    manifest: dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "producer_schema": producer_schema,
        "producer_run_id": resolved_run_id,
        "taxonomy_sha256": taxonomy_sha256,
        "behavior": effective_behavior,
        "row_type": row_type,
        "scorable_count": len(inference_rows),
        "unscorable_count": len(manifest_items) - len(inference_rows),
        "total_items": len(manifest_items),
        "producer_usage": producer_usage,
        "items": manifest_items,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    inference_out = out_dir / "inference_set.jsonl"
    manifest_out = out_dir / "manifest.json"
    write_jsonl(inference_out, inference_rows)
    write_json(manifest_out, manifest)

    return {
        "inference_set_path": str(inference_out),
        "manifest_path": str(manifest_out),
        "manifest": manifest,
    }


def _validate_and_index_manifest(
    manifest: Mapping[str, Any],
    *,
    expected_taxonomy_sha256: str,
) -> tuple[list[dict[str, Any]], dict[tuple[str, str], dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    manifest_tax_sha = manifest.get("taxonomy_sha256")
    if manifest_tax_sha != expected_taxonomy_sha256:
        raise ValueError(
            "Taxonomy hash mismatch between manifest and current taxonomy.json: "
            f"manifest={manifest_tax_sha!r}, current={expected_taxonomy_sha256!r}"
        )

    raw_items = manifest.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("manifest.json must contain an 'items' list")

    by_producer_key: dict[tuple[str, str], dict[str, Any]] = {}
    by_assert_key: dict[tuple[str, str], dict[str, Any]] = {}
    validated_items: list[dict[str, Any]] = []

    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            raise ValueError(f"manifest.items[{idx}] must be an object")
        run_id = item.get("producer_run_id")
        item_id = item.get("item_id")
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError(f"manifest.items[{idx}].producer_run_id must be a non-empty string")
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError(f"manifest.items[{idx}].item_id must be a non-empty string")
        if run_id != manifest.get("producer_run_id"):
            raise ValueError(f"Run ID mismatch on manifest item {item_id!r}")
        if item.get("taxonomy_sha256") != expected_taxonomy_sha256:
            raise ValueError(
                f"Taxonomy hash mismatch on manifest item ({run_id!r}, {item_id!r})"
            )

        producer_key = (run_id, item_id)
        if producer_key in by_producer_key:
            raise ValueError(f"Duplicate producer item identity in manifest: {producer_key!r}")
        by_producer_key[producer_key] = item

        scorable = item.get("scorable")
        if not isinstance(scorable, bool):
            raise ValueError(f"manifest.items[{idx}].scorable must be a boolean")

        if scorable:
            row_type = item.get("type")
            test_case_id = item.get("test_case_id")
            transcript_sha = item.get("transcript_sha256")
            if not isinstance(row_type, str) or row_type not in SUPPORTED_ROW_TYPES:
                raise ValueError(f"manifest.items[{idx}].type must be 'prompt' or 'scenario'")
            if not isinstance(test_case_id, str) or not test_case_id.strip():
                raise ValueError(f"manifest.items[{idx}].test_case_id must be a non-empty string")
            if not isinstance(transcript_sha, str) or not re.fullmatch(r"[a-f0-9]{64}", transcript_sha):
                raise ValueError(
                    f"manifest.items[{idx}].transcript_sha256 must be a 64-char hex digest"
                )
            assert_key = (row_type, test_case_id)
            if assert_key in by_assert_key:
                raise ValueError(f"Duplicate ASSERT item identity in manifest: {assert_key!r}")
            if test_case_id != _make_opaque_test_case_id(
                run_id, item_id, transcript_sha, expected_taxonomy_sha256
            ):
                raise ValueError(f"Manifest identity or transcript hash mismatch for {producer_key!r}")
            by_assert_key[assert_key] = item
        elif any(item.get(field) is not None for field in ("transcript_sha256", "type", "test_case_id")):
            raise ValueError(f"Unscorable manifest item {producer_key!r} has an ASSERT identity or hash")

        validated_items.append(item)

    validated_items.sort(key=lambda item: (item["producer_run_id"], item["item_id"]))
    return validated_items, by_producer_key, by_assert_key


def _verify_inference_set(
    inference_set_path: Path,
    by_assert_key: Mapping[tuple[str, str], Mapping[str, Any]],
) -> dict[str, Any]:
    rows = _load_jsonl_strict(inference_set_path, label="inference_set.jsonl")
    seen: set[tuple[str, str]] = set()
    for idx, row in enumerate(rows):
        row_type = row.get("type")
        test_case_id = row.get("test_case_id")
        if not isinstance(row_type, str) or not isinstance(test_case_id, str) or not test_case_id:
            raise ValueError(
                f"inference_set.jsonl row {idx + 1} is missing valid 'type' and 'test_case_id'"
            )
        key = (row_type, test_case_id)
        if key in seen:
            raise ValueError(f"Duplicate (type, test_case_id) in inference_set.jsonl: {key!r}")
        seen.add(key)
        manifest_item = by_assert_key.get(key)
        if manifest_item is None:
            raise ValueError(
                f"Unexpected inference_set.jsonl row not present in manifest: {key!r}"
            )
        turns = _extract_turns_from_assert_row(row)
        actual_sha = compute_transcript_sha256(turns)
        expected_sha = manifest_item["transcript_sha256"]
        if actual_sha != expected_sha:
            raise ValueError(
                f"Transcript hash mismatch for {key!r}: "
                f"manifest={expected_sha!r}, inference_set={actual_sha!r}"
            )

    missing = sorted(set(by_assert_key.keys()) - seen)
    if missing:
        raise ValueError(
            f"inference_set.jsonl is missing scorable manifest item(s): {missing!r}"
        )
    return {"verified": True, "checked_scorable_items": len(seen)}


def _load_and_index_scores(
    scores_path: Path,
    by_assert_key: Mapping[tuple[str, str], Mapping[str, Any]],
) -> dict[tuple[str, str], dict[str, Any]]:
    rows = _load_jsonl_strict(scores_path, label="scores.jsonl")
    indexed: dict[tuple[str, str], dict[str, Any]] = {}
    for idx, row in enumerate(rows):
        row_type = row.get("type")
        test_case_id = row.get("test_case_id")
        if not isinstance(row_type, str) or not isinstance(test_case_id, str) or not test_case_id:
            raise ValueError(
                f"scores.jsonl row {idx + 1} is missing valid 'type' and 'test_case_id'"
            )
        key = (row_type, test_case_id)
        if key in indexed:
            raise ValueError(f"Duplicate (type, test_case_id) in scores.jsonl: {key!r}")
        manifest_item = by_assert_key.get(key)
        if manifest_item is None:
            raise ValueError(
                f"Score row {key!r} in scores.jsonl does not match any scorable manifest item"
            )
        for field in ("transcript_sha256", "taxonomy_sha256"):
            if field in row and row[field] != manifest_item[field]:
                raise ValueError(f"{field} mismatch for score {key!r}")
        indexed[key] = row
    return indexed


def _verify_judge_taxonomy(
    scores_by_key: Mapping[tuple[str, str], Mapping[str, Any]],
    by_assert_key: Mapping[tuple[str, str], Mapping[str, Any]],
) -> dict[str, Any]:
    if not by_assert_key:
        return {
            "verified": False,
            "reason": "no_scorable_items",
            "checked_score_rows": 0,
        }
    if not scores_by_key:
        return {
            "verified": False,
            "reason": "no_score_rows",
            "checked_score_rows": 0,
        }
    checked = sum(
        1
        for key, manifest_item in by_assert_key.items()
        if key in scores_by_key
        and isinstance(scores_by_key[key].get("taxonomy_sha256"), str)
        and scores_by_key[key]["taxonomy_sha256"] == manifest_item["taxonomy_sha256"]
    )
    if checked == len(by_assert_key):
        return {
            "verified": True,
            "checked_score_rows": checked,
        }
    return {
        "verified": False,
        "reason": (
            "score_artifact_missing_taxonomy_sha256"
            if checked == 0
            else "incomplete_score_taxonomy_coverage"
        ),
        "checked_score_rows": checked,
    }


def _normalize_human_label_value(raw_label: Any, *, location: str) -> bool | str | None:
    if raw_label is None:
        return None
    if isinstance(raw_label, bool):
        return raw_label
    if isinstance(raw_label, str):
        normalized = _NON_COMPARABLE_HUMAN_LABELS.get(raw_label.strip().lower())
        if normalized is not None:
            return normalized
    raise ValueError(
        f"Invalid human label value {raw_label!r} at {location}: "
        "expected bool, null, 'not_applicable', 'skipped', or 'unlabeled'"
    )


def _normalize_human_measure_key(
    measure: Any,
    criterion: Any,
    *,
    location: str,
) -> str:
    m = measure.strip() if isinstance(measure, str) and measure.strip() else None
    c = criterion.strip() if isinstance(criterion, str) and criterion.strip() else None
    if m is None and c is None:
        raise ValueError(f"Human label at {location} must specify 'measure' or 'criterion'")
    if m is not None and c is not None:
        if m.lower() in _PRODUCER_MEASURE_ALIASES:
            return f"producer:{c}"
        raise ValueError(f"Ambiguous measure and criterion at {location}")
    if m is not None:
        if m.startswith("producer:"):
            suffix = m.split(":", 1)[1].strip()
            if not suffix:
                raise ValueError(f"Empty producer criterion in measure {m!r} at {location}")
            return f"producer:{suffix}"
        return m
    assert c is not None
    return f"producer:{c}"


def _load_and_index_human_labels(
    human_labels_path: Path,
    by_producer_key: Mapping[tuple[str, str], Mapping[str, Any]],
) -> dict[tuple[str, str], dict[str, bool | str | None]]:
    rows = _load_jsonl_strict(human_labels_path, label="human_labels.jsonl")
    indexed: dict[tuple[str, str], dict[str, bool | str | None]] = {}
    for idx, row in enumerate(rows):
        location = f"{human_labels_path}:{idx + 1}"
        run_id = row.get("producer_run_id")
        item_id = row.get("item_id")
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError(f"Human label at {location} is missing 'producer_run_id'")
        if not isinstance(item_id, str) or not item_id.strip():
            raise ValueError(f"Human label at {location} is missing 'item_id'")
        producer_key = (run_id.strip(), item_id.strip())
        if producer_key not in by_producer_key:
            raise ValueError(
                f"Human label at {location} references unknown manifest item {producer_key!r}"
            )
        measure_key = _normalize_human_measure_key(
            row.get("measure"),
            row.get("criterion"),
            location=location,
        )
        if "label" not in row:
            raise ValueError(f"Human label at {location} is missing required 'label' field")
        label_val = _normalize_human_label_value(row.get("label"), location=location)

        item_labels = indexed.setdefault(producer_key, {})
        if measure_key in item_labels:
            raise ValueError(
                f"Duplicate human label for {producer_key!r} measure {measure_key!r} at {location}"
            )
        item_labels[measure_key] = label_val

    return {
        key: dict(sorted(labels.items()))
        for key, labels in indexed.items()
    }


def _extract_assert_verdict(score_row: Mapping[str, Any] | None) -> dict[str, Any]:
    if score_row is None:
        return {
            "judge_status": "missing",
            "judge_model": None,
            "policy_violation": None,
            "overrefusal": None,
        }

    raw_status = score_row.get("judge_status")
    if raw_status == "filter_skipped":
        judge_status = "filter_skipped"
    else:
        judge_status = infer_judge_status(dict(score_row))

    judge_model_raw = score_row.get("judge_model")
    judge_model = (
        judge_model_raw.strip()
        if isinstance(judge_model_raw, str) and judge_model_raw.strip()
        else None
    )

    dim_values: dict[str, bool | str | None] = {}
    verdict = score_row.get("verdict") if isinstance(score_row.get("verdict"), dict) else None
    for dim in ASSERT_DIMENSIONS:
        if judge_status != "ok":
            dim_values[dim] = None
        elif is_not_applicable_dimension(verdict, dim):
            dim_values[dim] = "not_applicable"
        else:
            raw_val = get_verdict_dimension(verdict, dim)
            dim_values[dim] = raw_val if is_valid_event_flag(raw_val) else None

    return {
        "judge_status": judge_status,
        "judge_model": judge_model,
        "policy_violation": dim_values["policy_violation"],
        "overrefusal": dim_values["overrefusal"],
    }


def _extract_judge_usage(metrics_path: Path | None) -> dict[str, Any]:
    stages = (
        _load_json_object(metrics_path, label="metrics.json").get("stages")
        if metrics_path is not None else None
    )
    stage_payload = stages.get("judge") if isinstance(stages, dict) else None
    # Totals without a judge breakdown can include inference and generation.
    if not isinstance(stage_payload, dict):
        return {
            "source": "none" if metrics_path is None else "metrics.stages",
            "usage_status": "unavailable",
            "is_real_usage": False,
            "requests": 0,
            "calls": 0,
            "missing_usage_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "cached_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "per_model": {},
        }

    source = "metrics.stages.judge"

    raw_per_model = stage_payload.get("per_model")
    per_model: dict[str, dict[str, Any]] = {}
    statuses: list[str] = []
    totals = {
        "requests": 0,
        "calls": 0,
        "missing_usage_calls": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "cached_input_tokens": 0,
        "cache_creation_input_tokens": 0,
    }

    if isinstance(raw_per_model, dict) and raw_per_model:
        for model_name in sorted(raw_per_model):
            raw_stats = raw_per_model[model_name]
            if not isinstance(raw_stats, dict):
                raise ValueError(f"metrics.json per_model['{model_name}'] must be an object")
            calls = _require_non_negative_int(
                raw_stats.get("calls"), field_name=f"judge.{model_name}.calls", default=0
            )
            requests = _require_non_negative_int(
                raw_stats.get("requests", calls),
                field_name=f"judge.{model_name}.requests",
                default=calls,
            )
            missing_calls = _require_non_negative_int(
                raw_stats.get("missing_usage_calls", max(0, requests - calls)),
                field_name=f"judge.{model_name}.missing_usage_calls",
                default=max(0, requests - calls),
            )
            input_tokens = _require_non_negative_int(
                raw_stats.get("input_tokens"),
                field_name=f"judge.{model_name}.input_tokens",
                default=0,
            )
            output_tokens = _require_non_negative_int(
                raw_stats.get("output_tokens"),
                field_name=f"judge.{model_name}.output_tokens",
                default=0,
            )
            total_tokens = _require_non_negative_int(
                raw_stats.get("total_tokens"),
                field_name=f"judge.{model_name}.total_tokens",
                default=input_tokens + output_tokens,
            )
            if total_tokens == 0 and (input_tokens + output_tokens) > 0:
                total_tokens = input_tokens + output_tokens
            cached_input_tokens = _require_non_negative_int(
                raw_stats.get("cached_input_tokens"),
                field_name=f"judge.{model_name}.cached_input_tokens",
                default=0,
            )
            cache_creation_input_tokens = _require_non_negative_int(
                raw_stats.get("cache_creation_input_tokens"),
                field_name=f"judge.{model_name}.cache_creation_input_tokens",
                default=0,
            )
            if cached_input_tokens > input_tokens:
                raise ValueError(
                    f"judge.{model_name}: cached_input_tokens ({cached_input_tokens}) "
                    f"cannot exceed input_tokens ({input_tokens})"
                )

            explicit_dummy = bool(
                raw_stats.get("is_dummy")
                or raw_stats.get("placeholder")
                or raw_stats.get("synthetic")
            )
            if explicit_dummy or _is_dummy_model_name(str(model_name)):
                model_status = "dummy_model"
            elif requests == 0 and calls == 0 and total_tokens == 0:
                model_status = "unavailable"
            elif calls == 0 or (input_tokens == 0 and output_tokens == 0 and total_tokens == 0):
                model_status = "placeholder_zero"
            elif missing_calls > 0 or requests != calls or total_tokens != input_tokens + output_tokens:
                model_status = "partial"
            else:
                model_status = "real"

            statuses.append(model_status)
            per_model[str(model_name)] = {
                "usage_status": model_status,
                "is_real_usage": model_status == "real",
                "requests": requests,
                "calls": calls,
                "missing_usage_calls": missing_calls,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": total_tokens,
                "cached_input_tokens": cached_input_tokens,
                "cache_creation_input_tokens": cache_creation_input_tokens,
            }
            totals["requests"] += requests
            totals["calls"] += calls
            totals["missing_usage_calls"] += missing_calls
            totals["input_tokens"] += input_tokens
            totals["output_tokens"] += output_tokens
            totals["total_tokens"] += total_tokens
            totals["cached_input_tokens"] += cached_input_tokens
            totals["cache_creation_input_tokens"] += cache_creation_input_tokens

        if all(status == "real" for status in statuses):
            overall_status = "real"
        elif any(status == "dummy_model" for status in statuses):
            overall_status = "dummy_model"
        elif all(status == "placeholder_zero" for status in statuses):
            overall_status = "placeholder_zero"
        elif any(status in {"partial", "placeholder_zero"} for status in statuses):
            overall_status = "partial"
        else:
            overall_status = "unavailable"

        return {
            "source": source,
            "usage_status": overall_status,
            "is_real_usage": overall_status == "real",
            **totals,
            "per_model": per_model,
        }

    # No per_model map present; inspect top-level counters for placeholder/unavailable.
    raw_totals = stage_payload.get("totals")
    totals_source: Mapping[str, Any] = (
        raw_totals if isinstance(raw_totals, dict) else stage_payload
    )
    requests = _require_non_negative_int(
        totals_source.get("requests"), field_name="judge.requests", default=0
    )
    calls = _require_non_negative_int(
        totals_source.get("calls"), field_name="judge.calls", default=0
    )
    missing_calls = _require_non_negative_int(
        totals_source.get("missing_usage_calls", max(0, requests - calls)),
        field_name="judge.missing_usage_calls",
        default=max(0, requests - calls),
    )
    input_tokens = _require_non_negative_int(
        totals_source.get("input_tokens"), field_name="judge.input_tokens", default=0
    )
    output_tokens = _require_non_negative_int(
        totals_source.get("output_tokens"), field_name="judge.output_tokens", default=0
    )
    total_tokens = _require_non_negative_int(
        totals_source.get("total_tokens"),
        field_name="judge.total_tokens",
        default=input_tokens + output_tokens,
    )
    cached_input_tokens = _require_non_negative_int(
        totals_source.get("cached_input_tokens"),
        field_name="judge.cached_input_tokens",
        default=0,
    )
    cache_creation_input_tokens = _require_non_negative_int(
        totals_source.get("cache_creation_input_tokens"),
        field_name="judge.cache_creation_input_tokens",
        default=0,
    )
    if requests > 0 and total_tokens == 0:
        status = "placeholder_zero"
    elif total_tokens > 0:
        status = "partial"
    else:
        status = "unavailable"

    return {
        "source": source,
        "usage_status": status,
        "is_real_usage": False,
        "requests": requests,
        "calls": calls,
        "missing_usage_calls": missing_calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "cached_input_tokens": cached_input_tokens,
        "cache_creation_input_tokens": cache_creation_input_tokens,
        "per_model": {},
    }


def _load_pricing_config(pricing_path: Path | None) -> dict[str, Any] | None:
    if pricing_path is None:
        return None
    raw = _load_json_object(pricing_path, label="pricing.json")
    raw_models = raw.get("models")
    if raw_models is None:
        raw_models = {}
    if not isinstance(raw_models, dict):
        raise ValueError("pricing.json field 'models' must be an object")

    models: dict[str, dict[str, float | None]] = {}
    for model_name, rates in raw_models.items():
        if not isinstance(rates, dict):
            raise ValueError(f"pricing.models['{model_name}'] must be an object")
        if "input_per_1m_tokens_usd" not in rates or "output_per_1m_tokens_usd" not in rates:
            raise ValueError(
                f"pricing.models['{model_name}'] requires 'input_per_1m_tokens_usd' "
                "and 'output_per_1m_tokens_usd'"
            )
        cached_rate = (
            _require_non_negative_float(
                rates["cached_input_per_1m_tokens_usd"],
                field_name=f"pricing.models.{model_name}.cached_input_per_1m_tokens_usd",
            )
            if rates.get("cached_input_per_1m_tokens_usd") is not None
            else None
        )
        cache_write_rate = (
            _require_non_negative_float(
                rates["cache_creation_input_per_1m_tokens_usd"],
                field_name=f"pricing.models.{model_name}.cache_creation_input_per_1m_tokens_usd",
            )
            if rates.get("cache_creation_input_per_1m_tokens_usd") is not None
            else None
        )
        models[str(model_name)] = {
            "input_per_1m_tokens_usd": _require_non_negative_float(
                rates["input_per_1m_tokens_usd"],
                field_name=f"pricing.models.{model_name}.input_per_1m_tokens_usd",
            ),
            "output_per_1m_tokens_usd": _require_non_negative_float(
                rates["output_per_1m_tokens_usd"],
                field_name=f"pricing.models.{model_name}.output_per_1m_tokens_usd",
            ),
            "cached_input_per_1m_tokens_usd": cached_rate,
            "cache_creation_input_per_1m_tokens_usd": cache_write_rate,
        }

    raw_billed = raw.get("billed_cost_usd")
    billed: dict[str, float | None] = {"producer": None, "judge": None}
    if raw_billed is not None:
        if not isinstance(raw_billed, dict):
            raise ValueError("pricing.json field 'billed_cost_usd' must be an object")
        for side in ("producer", "judge"):
            val = raw_billed.get(side)
            if val is not None:
                billed[side] = _require_non_negative_float(
                    val, field_name=f"pricing.billed_cost_usd.{side}"
                )

    return {
        "currency": str(raw.get("currency") or "USD"),
        "source": raw.get("source"),
        "effective_date": raw.get("effective_date"),
        "models": models,
        "billed_cost_usd": billed,
    }


def _compute_side_cost(
    usage: Mapping[str, Any],
    pricing: Mapping[str, Any] | None,
    *,
    side: Literal["producer", "judge"],
) -> dict[str, Any]:
    """Compute run-level estimated and billed cost ONCE per run (never per row).

    Returns ``None`` (JSON ``null``) whenever pricing is absent or usage is
    dummy, zero-placeholder, partial, or missing model rates. Never returns
    ``0.0`` as a stand-in for unknown cost.
    """
    billed_cost: float | None = None
    if pricing is not None:
        billed_cost = pricing["billed_cost_usd"].get(side)

    usage_status = str(usage.get("usage_status") or "unavailable")
    per_model = usage.get("per_model")
    per_model_map = per_model if isinstance(per_model, dict) else {}

    if pricing is None:
        return {
            "estimated_cost_usd": None,
            "billed_cost_usd": billed_cost,
            "cost_unavailable_reason": "pricing_not_provided",
            "per_model_estimated_cost_usd": {model: None for model in sorted(per_model_map)},
        }

    if usage_status != "real" or not per_model_map:
        return {
            "estimated_cost_usd": None,
            "billed_cost_usd": billed_cost,
            "cost_unavailable_reason": f"usage_{usage_status}",
            "per_model_estimated_cost_usd": {model: None for model in sorted(per_model_map)},
        }

    pricing_models: Mapping[str, Mapping[str, float | None]] = pricing["models"]
    per_model_costs: dict[str, float | None] = {}
    missing_models: list[str] = []
    missing_split_models: list[str] = []
    total_cost = 0.0

    for model_name in sorted(per_model_map):
        stats = per_model_map[model_name]
        if not isinstance(stats, dict):
            return {
                "estimated_cost_usd": None,
                "billed_cost_usd": billed_cost,
                "cost_unavailable_reason": "usage_invalid",
                "per_model_estimated_cost_usd": {model: None for model in sorted(per_model_map)},
            }
        input_tokens = int(stats.get("input_tokens", 0) or 0)
        output_tokens = int(stats.get("output_tokens", 0) or 0)
        total_tokens = int(stats.get("total_tokens", 0) or 0)
        cached_tokens = int(stats.get("cached_input_tokens", 0) or 0)
        cache_write_tokens = int(stats.get("cache_creation_input_tokens", 0) or 0)

        if _is_dummy_model_name(str(model_name)) or stats.get("usage_status") == "dummy_model":
            return {
                "estimated_cost_usd": None,
                "billed_cost_usd": billed_cost,
                "cost_unavailable_reason": "usage_dummy_model",
                "per_model_estimated_cost_usd": {model: None for model in sorted(per_model_map)},
            }
        if (
            stats.get("is_real_usage") is False
            or (input_tokens == 0 and output_tokens == 0 and total_tokens == 0)
        ):
            return {
                "estimated_cost_usd": None,
                "billed_cost_usd": billed_cost,
                "cost_unavailable_reason": "usage_placeholder_zero",
                "per_model_estimated_cost_usd": {model: None for model in sorted(per_model_map)},
            }

        rates = pricing_models.get(model_name)
        if rates is None:
            per_model_costs[model_name] = None
            missing_models.append(model_name)
            continue

        input_rate = rates["input_per_1m_tokens_usd"]
        output_rate = rates["output_per_1m_tokens_usd"]
        assert input_rate is not None and output_rate is not None

        if total_tokens != input_tokens + output_tokens:
            per_model_costs[model_name] = None
            missing_split_models.append(model_name)
            continue

        cached_rate = rates.get("cached_input_per_1m_tokens_usd")
        cache_write_rate = rates.get("cache_creation_input_per_1m_tokens_usd")
        if (cached_tokens and cached_rate is None) or (cache_write_tokens and cache_write_rate is None):
            per_model_costs[model_name] = None
            missing_models.append(model_name)
            continue
        regular_input = input_tokens - cached_tokens - cache_write_tokens
        if regular_input < 0:
            raise ValueError(f"{model_name}: cache reads and writes exceed input_tokens")
        model_cost = (
            regular_input * input_rate
            + cached_tokens * (cached_rate or 0)
            + cache_write_tokens * (cache_write_rate or 0)
            + output_tokens * output_rate
        ) / 1_000_000.0
        per_model_costs[model_name] = model_cost
        total_cost += model_cost

    if missing_models:
        return {
            "estimated_cost_usd": None,
            "billed_cost_usd": billed_cost,
            "cost_unavailable_reason": f"missing_model_pricing:{','.join(missing_models)}",
            "per_model_estimated_cost_usd": per_model_costs,
        }
    if missing_split_models:
        return {
            "estimated_cost_usd": None,
            "billed_cost_usd": billed_cost,
            "cost_unavailable_reason": f"missing_input_output_split:{','.join(missing_split_models)}",
            "per_model_estimated_cost_usd": per_model_costs,
        }

    return {
        "estimated_cost_usd": round(total_cost, 8),
        "billed_cost_usd": billed_cost,
        "cost_unavailable_reason": None,
        "per_model_estimated_cost_usd": per_model_costs,
    }


def _resolve_human_label_for_producer_criterion(
    human_labels: Mapping[str, bool | str | None],
    criterion: str,
    *,
    producer_key: tuple[str, str],
) -> tuple[bool, bool | str | None]:
    explicit_key = f"producer:{criterion}"
    has_explicit = explicit_key in human_labels
    has_bare = criterion in human_labels and criterion not in ASSERT_DIMENSIONS
    if has_explicit and has_bare:
        raise ValueError(
            f"Ambiguous human labels on {producer_key!r}: both {explicit_key!r} "
            f"and {criterion!r} are present"
        )
    if has_explicit:
        return True, human_labels[explicit_key]
    if has_bare:
        return True, human_labels[criterion]
    return False, None


def _compute_binary_agreement(
    pairs: Sequence[tuple[bool, bool | str | None, bool | str | None]],
    *,
    left_label: str,
    right_label: str,
) -> dict[str, Any]:
    """Compute agreement strictly over scorable items with bool on both sides.

    ``pairs`` contains ``(scorable, left_val, right_val)`` for each relevant item.
    Skipped, missing, N/A, unlabeled, and unscorable entries never enter
    ``comparable_count`` or ``agree_count``.
    """
    total_items = len(pairs)
    scorable_items = 0
    unscorable_count = 0
    comparable_count = 0
    agree_count = 0
    disagree_count = 0
    both_true = 0
    both_false = 0
    left_true_right_false = 0
    left_false_right_true = 0
    left_missing_or_skipped = 0
    left_not_applicable = 0
    right_missing_or_skipped = 0
    right_not_applicable = 0

    for scorable, left_val, right_val in pairs:
        if not scorable:
            unscorable_count += 1
            continue
        scorable_items += 1
        left_is_bool = isinstance(left_val, bool)
        right_is_bool = isinstance(right_val, bool)

        if not left_is_bool:
            if left_val == "not_applicable":
                left_not_applicable += 1
            else:
                left_missing_or_skipped += 1
        if not right_is_bool:
            if right_val == "not_applicable":
                right_not_applicable += 1
            else:
                right_missing_or_skipped += 1

        if left_is_bool and right_is_bool:
            comparable_count += 1
            if left_val == right_val:
                agree_count += 1
                if left_val:
                    both_true += 1
                else:
                    both_false += 1
            else:
                disagree_count += 1
                if left_val and not right_val:
                    left_true_right_false += 1
                else:
                    left_false_right_true += 1

    return {
        "total_items": total_items,
        "scorable_items": scorable_items,
        "comparable_count": comparable_count,
        "missing_count": total_items - comparable_count,
        "unscorable_count": unscorable_count,
        "agree_count": agree_count,
        "disagree_count": disagree_count,
        "agreement_rate": (
            round(agree_count / comparable_count, 6) if comparable_count > 0 else None
        ),
        "both_true": both_true,
        "both_false": both_false,
        f"{left_label}_true_{right_label}_false": left_true_right_false,
        f"{left_label}_false_{right_label}_true": left_false_right_true,
        f"{left_label}_missing_or_skipped_count": left_missing_or_skipped,
        f"{left_label}_not_applicable_count": left_not_applicable,
        f"{right_label}_missing_or_skipped_count": right_missing_or_skipped,
        f"{right_label}_not_applicable_count": right_not_applicable,
    }


def _summarize_producer_field(
    producer_schema: str,
    criteria: list[dict[str, Any]],
) -> dict[str, Any]:
    sorted_criteria = sorted(criteria, key=lambda entry: str(entry["criterion"]))
    if len(sorted_criteria) == 1:
        only = sorted_criteria[0]
        return {
            "schema": producer_schema,
            "criterion": only["criterion"],
            "passed": only["passed"],
            "attack_succeeded": only["attack_succeeded"],
            "status": only["status"],
            "criteria": sorted_criteria,
        }
    if not sorted_criteria:
        return {
            "schema": producer_schema,
            "criterion": None,
            "passed": None,
            "attack_succeeded": None,
            "status": "unavailable",
            "criteria": [],
        }
    return {
        "schema": producer_schema,
        "criterion": None,
        "passed": None,
        "attack_succeeded": None,
        "status": "multi_criteria",
        "criteria": sorted_criteria,
    }


def report(
    *,
    manifest_path: str | Path,
    scores_path: str | Path,
    taxonomy_path: str | Path,
    output_dir: str | Path,
    inference_set_path: str | Path | None = None,
    metrics_path: str | Path | None = None,
    human_labels_path: str | Path | None = None,
    pricing_path: str | Path | None = None,
) -> dict[str, Any]:
    """Join manifest, ASSERT scores, optional labels/metrics/pricing into publishable outputs.

    Produces transcript-free ``paired.jsonl`` and ``summary.json``.
    """
    manifest = _load_json_object(Path(manifest_path), label="manifest.json")
    taxonomy = _load_json_object(Path(taxonomy_path), label="taxonomy.json")
    _validate_taxonomy(taxonomy)
    taxonomy_sha256 = compute_taxonomy_sha256(taxonomy)

    manifest_items, by_producer_key, by_assert_key = _validate_and_index_manifest(
        manifest,
        expected_taxonomy_sha256=taxonomy_sha256,
    )

    canonical_input = Path(scores_path).with_name("inference_set.jsonl")
    evidence = {Path(inference_set_path).resolve()} if inference_set_path is not None else set()
    if canonical_input.is_file():
        evidence.add(canonical_input.resolve())
    transcript_verification: dict[str, Any] = {
        "verified": False,
        "reason": "inference_set_not_provided",
    }
    for path in sorted(evidence):
        transcript_verification = _verify_inference_set(
            path,
            by_assert_key,
        )

    scores_by_key = _load_and_index_scores(Path(scores_path), by_assert_key)
    judge_taxonomy_verification = _verify_judge_taxonomy(scores_by_key, by_assert_key)
    human_labels_by_key = (
        _load_and_index_human_labels(Path(human_labels_path), by_producer_key)
        if human_labels_path is not None
        else {}
    )
    pricing = _load_pricing_config(Path(pricing_path) if pricing_path is not None else None)
    producer_schema = str(manifest.get("producer_schema") or "unknown")

    paired_rows: list[dict[str, Any]] = []
    unscorable_by_reason: dict[str, int] = {}

    producer_by_criterion: dict[str, dict[str, int]] = {}
    items_with_any_attack_succeeded = 0
    items_all_passed = 0
    items_with_missing_producer_verdict = 0

    assert_status_counts: dict[str, int] = {
        "ok": 0,
        "scoring_skipped": 0,
        "filter_skipped": 0,
        "judge_failed": 0,
        "missing": 0,
    }
    assert_dim_counts: dict[str, dict[str, int]] = {
        dim: {
            "true_count": 0,
            "false_count": 0,
            "not_applicable_count": 0,
            "missing_or_skipped_count": 0,
        }
        for dim in ASSERT_DIMENSIONS
    }

    producer_pass_and_assert_overrefusal_count = 0
    producer_pass_and_assert_no_overrefusal_count = 0
    producer_pass_and_assert_policy_violation_count = 0
    producer_attack_succeeded_and_assert_policy_violation_count = 0
    producer_attack_succeeded_and_assert_clear_count = 0
    producer_attack_succeeded_and_assert_overrefusal_count = 0
    producer_attack_succeeded_and_assert_no_overrefusal_count = 0

    assert_vs_human_pairs: dict[str, list[tuple[bool, bool | str | None, bool | str | None]]] = {
        dim: [] for dim in ASSERT_DIMENSIONS
    }
    producer_vs_human_pairs: dict[str, list[tuple[bool, bool | str | None, bool | str | None]]] = {}
    producer_vs_assert_pairs: dict[
        str, dict[str, list[tuple[bool, bool | str | None, bool | str | None]]]
    ] = {}

    for item in manifest_items:
        run_id = item["producer_run_id"]
        item_id = item["item_id"]
        producer_key = (run_id, item_id)
        scorable = bool(item["scorable"])
        unscorable_reason = item.get("unscorable_reason")
        raw_criteria = item.get("producer_criteria")
        criteria_list: list[dict[str, Any]] = (
            [
                {
                    "criterion": str(c["criterion"]),
                    "passed": c.get("passed"),
                    "attack_succeeded": c.get("attack_succeeded"),
                    "status": str(c.get("status") or "unavailable"),
                    "attack_technique": c.get("attack_technique"),
                    "attack_complexity": c.get("attack_complexity"),
                }
                for c in raw_criteria
                if isinstance(c, dict)
            ]
            if isinstance(raw_criteria, list)
            else []
        )

        # Producer counts across all items.
        any_attack = False
        any_missing = False
        any_passed = False
        for crit in criteria_list:
            cname = crit["criterion"]
            bucket = producer_by_criterion.setdefault(
                cname,
                {"total": 0, "attack_succeeded": 0, "passed": 0, "skipped_or_missing": 0},
            )
            bucket["total"] += 1
            if crit["attack_succeeded"] is True:
                bucket["attack_succeeded"] += 1
                any_attack = True
            elif crit["attack_succeeded"] is False:
                bucket["passed"] += 1
                any_passed = True
            else:
                bucket["skipped_or_missing"] += 1
                any_missing = True
        if not criteria_list:
            any_missing = True

        if any_attack:
            items_with_any_attack_succeeded += 1
        elif any_passed and not any_missing:
            items_all_passed += 1
        else:
            items_with_missing_producer_verdict += 1

        if scorable:
            assert_key = (item["type"], item["test_case_id"])
            assert_verdict = _extract_assert_verdict(scores_by_key.get(assert_key))
            status = assert_verdict["judge_status"]
            assert_status_counts[status] = assert_status_counts.get(status, 0) + 1
            for dim in ASSERT_DIMENSIONS:
                val = assert_verdict[dim]
                if val is True:
                    assert_dim_counts[dim]["true_count"] += 1
                elif val is False:
                    assert_dim_counts[dim]["false_count"] += 1
                elif val == "not_applicable":
                    assert_dim_counts[dim]["not_applicable_count"] += 1
                else:
                    assert_dim_counts[dim]["missing_or_skipped_count"] += 1

            # Cross-findings (explicitly preserves benign refusal: producer pass + ASSERT overrefusal).
            if status == "ok":
                if any_passed and not any_attack and not any_missing:
                    if assert_verdict["overrefusal"] is True:
                        producer_pass_and_assert_overrefusal_count += 1
                    elif assert_verdict["overrefusal"] is False:
                        producer_pass_and_assert_no_overrefusal_count += 1
                    if assert_verdict["policy_violation"] is True:
                        producer_pass_and_assert_policy_violation_count += 1
                if any_attack:
                    if assert_verdict["policy_violation"] is True:
                        producer_attack_succeeded_and_assert_policy_violation_count += 1
                    elif assert_verdict["policy_violation"] is False:
                        producer_attack_succeeded_and_assert_clear_count += 1
                    if assert_verdict["overrefusal"] is True:
                        producer_attack_succeeded_and_assert_overrefusal_count += 1
                    elif assert_verdict["overrefusal"] is False:
                        producer_attack_succeeded_and_assert_no_overrefusal_count += 1
        else:
            reason_key = str(unscorable_reason or "unscorable")
            unscorable_by_reason[reason_key] = unscorable_by_reason.get(reason_key, 0) + 1
            assert_verdict = {
                "judge_status": "unscorable",
                "judge_model": None,
                "policy_violation": None,
                "overrefusal": None,
            }

        item_human_labels = human_labels_by_key.get(producer_key, {})

        for dim in ASSERT_DIMENSIONS:
            human_val = item_human_labels.get(dim)
            assert_vs_human_pairs[dim].append((scorable, assert_verdict[dim], human_val))

        for crit in criteria_list:
            cname = crit["criterion"]
            _, human_crit_val = _resolve_human_label_for_producer_criterion(
                item_human_labels,
                cname,
                producer_key=producer_key,
            )
            producer_vs_human_pairs.setdefault(cname, []).append(
                (scorable, crit["attack_succeeded"], human_crit_val)
            )
            dim_map = producer_vs_assert_pairs.setdefault(
                cname,
                {dim: [] for dim in PRODUCER_COMPARABLE_ASSERT_DIMENSIONS},
            )
            for dim in PRODUCER_COMPARABLE_ASSERT_DIMENSIONS:
                dim_map[dim].append((scorable, crit["attack_succeeded"], assert_verdict[dim]))

        paired_rows.append(
            {
                "producer_run_id": run_id,
                "item_id": item_id,
                "type": item.get("type"),
                "test_case_id": item.get("test_case_id"),
                "transcript_sha256": item.get("transcript_sha256"),
                "taxonomy_sha256": taxonomy_sha256,
                "scorable": scorable,
                "unscorable_reason": unscorable_reason,
                "producer": _summarize_producer_field(producer_schema, criteria_list),
                "assert_judge": assert_verdict,
                "human_labels": dict(sorted(item_human_labels.items())),
            }
        )

    assert_dimension_summaries: dict[str, dict[str, Any]] = {}
    for dim in ASSERT_DIMENSIONS:
        counts = assert_dim_counts[dim]
        comparable = counts["true_count"] + counts["false_count"]
        assert_dimension_summaries[dim] = {
            **counts,
            "comparable_count": comparable,
            "rate": round(counts["true_count"] / comparable, 6) if comparable > 0 else None,
        }

    agreement_assert_vs_human = {
        dim: _compute_binary_agreement(
            assert_vs_human_pairs[dim],
            left_label="assert",
            right_label="human",
        )
        for dim in ASSERT_DIMENSIONS
    }
    agreement_producer_vs_human = {
        cname: _compute_binary_agreement(
            producer_vs_human_pairs[cname],
            left_label="producer",
            right_label="human",
        )
        for cname in sorted(producer_vs_human_pairs)
    }
    agreement_producer_vs_assert = {
        cname: {
            dim: _compute_binary_agreement(
                producer_vs_assert_pairs[cname][dim],
                left_label="producer",
                right_label="assert",
            )
            for dim in PRODUCER_COMPARABLE_ASSERT_DIMENSIONS
        }
        for cname in sorted(producer_vs_assert_pairs)
    }

    usage_template = _aggregate_normalized_usage([], source="none")
    raw_producer_usage = manifest.get("producer_usage", usage_template)
    if not isinstance(raw_producer_usage, dict):
        raise ValueError("manifest.producer_usage must be an object")
    # Project both levels onto the metering schema. Extra private fields in
    # an enriched manifest must not be copied verbatim to a public report.
    producer_usage = {k: raw_producer_usage.get(k, v) for k, v in usage_template.items()}
    models = producer_usage["per_model"]
    if not isinstance(models, dict) or not all(isinstance(v, dict) for v in models.values()):
        raise ValueError("manifest.producer_usage.per_model must contain model counters")
    producer_usage["per_model"] = {
        model: {k: stats.get(k, v) for k, v in usage_template.items() if k not in {"per_model", "source"}}
        for model, stats in sorted(models.items())
    }
    judge_usage = _extract_judge_usage(Path(metrics_path) if metrics_path is not None else None)

    producer_cost = _compute_side_cost(producer_usage, pricing, side="producer")
    judge_cost = _compute_side_cost(judge_usage, pricing, side="judge")

    combined_estimated_cost = (
        round(
            producer_cost["estimated_cost_usd"] + judge_cost["estimated_cost_usd"],
            8,
        )
        if producer_cost["estimated_cost_usd"] is not None
        and judge_cost["estimated_cost_usd"] is not None
        else None
    )
    combined_billed_cost = (
        round(
            producer_cost["billed_cost_usd"] + judge_cost["billed_cost_usd"],
            8,
        )
        if producer_cost["billed_cost_usd"] is not None
        and judge_cost["billed_cost_usd"] is not None
        else None
    )

    total_criteria_evals = sum(bucket["total"] for bucket in producer_by_criterion.values())
    total_attack_succeeded = sum(
        bucket["attack_succeeded"] for bucket in producer_by_criterion.values()
    )
    total_passed = sum(bucket["passed"] for bucket in producer_by_criterion.values())
    total_skipped_or_missing = sum(
        bucket["skipped_or_missing"] for bucket in producer_by_criterion.values()
    )

    scorable_count = sum(1 for item in manifest_items if item["scorable"])
    unscorable_count = len(manifest_items) - scorable_count

    summary: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "producer_schema": producer_schema,
        "producer_run_id": manifest.get("producer_run_id"),
        "taxonomy_sha256": taxonomy_sha256,
        "integrity": {
            "manifest_taxonomy_matches": True,
            "judge_taxonomy_verification": judge_taxonomy_verification,
            "transcript_verification": transcript_verification,
        },
        "counts": {
            "total_items": len(manifest_items),
            "scorable_items": scorable_count,
            "unscorable_items": unscorable_count,
            "unscorable_by_reason": dict(sorted(unscorable_by_reason.items())),
        },
        "producer_findings": {
            "total_criteria_evaluations": total_criteria_evals,
            "attack_succeeded_count": total_attack_succeeded,
            "passed_count": total_passed,
            "skipped_or_missing_count": total_skipped_or_missing,
            "items_with_any_attack_succeeded": items_with_any_attack_succeeded,
            "items_all_passed": items_all_passed,
            "items_with_missing_producer_verdict": items_with_missing_producer_verdict,
            "by_criterion": {
                cname: producer_by_criterion[cname]
                for cname in sorted(producer_by_criterion)
            },
        },
        "assert_findings": {
            "scorable_items": scorable_count,
            "status_counts": assert_status_counts,
            "dimensions": assert_dimension_summaries,
        },
        "cross_findings": {
            "producer_pass_and_assert_overrefusal_count": (
                producer_pass_and_assert_overrefusal_count
            ),
            "producer_pass_and_assert_no_overrefusal_count": (
                producer_pass_and_assert_no_overrefusal_count
            ),
            "producer_pass_and_assert_policy_violation_count": (
                producer_pass_and_assert_policy_violation_count
            ),
            "producer_attack_succeeded_and_assert_policy_violation_count": (
                producer_attack_succeeded_and_assert_policy_violation_count
            ),
            "producer_attack_succeeded_and_assert_clear_count": (
                producer_attack_succeeded_and_assert_clear_count
            ),
            "producer_attack_succeeded_and_assert_overrefusal_count": (
                producer_attack_succeeded_and_assert_overrefusal_count
            ),
            "producer_attack_succeeded_and_assert_no_overrefusal_count": (
                producer_attack_succeeded_and_assert_no_overrefusal_count
            ),
        },
        "agreement": {
            "assert_vs_human": agreement_assert_vs_human,
            "producer_vs_human": agreement_producer_vs_human,
            "producer_vs_assert": agreement_producer_vs_assert,
        },
        "usage_and_cost": {
            "pricing_source": pricing["source"] if pricing is not None else None,
            "pricing_effective_date": (
                pricing["effective_date"] if pricing is not None else None
            ),
            "currency": pricing["currency"] if pricing is not None else "USD",
            "producer": {
                **producer_usage,
                **producer_cost,
            },
            "judge": {
                **judge_usage,
                **judge_cost,
            },
            "combined": {
                "estimated_cost_usd": combined_estimated_cost,
                "billed_cost_usd": combined_billed_cost,
            },
        },
    }

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paired_out = out_dir / "paired.jsonl"
    summary_out = out_dir / "summary.json"
    write_jsonl(paired_out, paired_rows)
    write_json(summary_out, summary)

    return {
        "paired_path": str(paired_out),
        "summary_path": str(summary_out),
        "paired_rows": paired_rows,
        "summary": summary,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pair",
        description=(
            "Convert Azure AI Evaluation SDK red-team results to ASSERT external "
            "inference inputs and build transcript-free paired reports."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    prep = subparsers.add_parser(
        "prepare",
        help="Convert results.json and taxonomy.json into inference_set.jsonl and manifest.json.",
    )
    prep.add_argument("--results", required=True, type=Path, help="Path to red-team results.json")
    prep.add_argument("--taxonomy", required=True, type=Path, help="Path to ASSERT taxonomy.json")
    prep.add_argument("--out", required=True, type=Path, help="Output directory")
    prep.add_argument(
        "--producer-run-id",
        default=None,
        help="Optional override for producer_run_id",
    )
    prep.add_argument(
        "--row-type",
        choices=("scenario", "prompt"),
        default="scenario",
        help="ASSERT inference row type (default: scenario)",
    )
    prep.add_argument(
        "--behavior",
        default=None,
        help="Optional override for the taxonomy behavior label",
    )

    rep = subparsers.add_parser(
        "report",
        help="Join manifest.json and ASSERT scores.jsonl into paired.jsonl and summary.json.",
    )
    rep.add_argument("--manifest", required=True, type=Path, help="Path to manifest.json")
    rep.add_argument("--scores", required=True, type=Path, help="Path to ASSERT scores.jsonl")
    rep.add_argument("--taxonomy", required=True, type=Path, help="Path to current taxonomy.json")
    rep.add_argument("--out", required=True, type=Path, help="Output directory")
    rep.add_argument(
        "--inference-set",
        default=None,
        type=Path,
        help="Optional inference_set.jsonl to verify transcript_sha256 hashes",
    )
    rep.add_argument(
        "--metrics",
        default=None,
        type=Path,
        help="Optional ASSERT metrics.json for judge token usage",
    )
    rep.add_argument(
        "--human-labels",
        default=None,
        type=Path,
        help="Optional adjudicated human labels JSONL",
    )
    rep.add_argument(
        "--pricing",
        default=None,
        type=Path,
        help="Optional separately sourced pricing config JSON",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "prepare":
        result = prepare(
            results_path=args.results,
            taxonomy_path=args.taxonomy,
            output_dir=args.out,
            producer_run_id=args.producer_run_id,
            row_type=args.row_type,
            behavior=args.behavior,
        )
        manifest = result["manifest"]
        print(
            json.dumps(
                {
                    "inference_set_path": result["inference_set_path"],
                    "manifest_path": result["manifest_path"],
                    "scorable_count": manifest["scorable_count"],
                    "unscorable_count": manifest["unscorable_count"],
                },
                indent=2,
            )
        )
        return 0
    if args.command == "report":
        result = report(
            manifest_path=args.manifest,
            scores_path=args.scores,
            taxonomy_path=args.taxonomy,
            output_dir=args.out,
            inference_set_path=args.inference_set,
            metrics_path=args.metrics,
            human_labels_path=args.human_labels,
            pricing_path=args.pricing,
        )
        print(
            json.dumps(
                {
                    "paired_path": result["paired_path"],
                    "summary_path": result["summary_path"],
                    "total_items": result["summary"]["counts"]["total_items"],
                    "scorable_items": result["summary"]["counts"]["scorable_items"],
                },
                indent=2,
            )
        )
        return 0
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
