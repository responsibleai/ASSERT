# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Extract observations from owner-selected files, without importing a judge or SDK."""

import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .canonical import H, loads, ndjson, require
from .schema import ASSERT, NATIVE, shape

FORMATS = ("sdk_results", "paired_jsonl", "assert_scores")
DIMS = ("policy_violation", "overrefusal")
Observation = tuple[str, str | None, bool | None]
MISSING = ("unscored", "missing_verdict", None)
SKIPPED = ("unscored", "skipped", None)
REDACTED = ("unscored", "redacted", None)
UNSUPPORTED = ("unscored", "unsupported", None)
FAILED = ("error", "runtime_failure", None)
NA = ("not_applicable", "explicit_na", None)
NO_ROW = ("unavailable", "no_matching_row", None)
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,95}\Z")
MASK = re.compile(r"\[(?:content\s+)?redacted\b[^\]]*\]|<redacted\b[^>]*>", re.I)


def string(x: Any) -> str:
    require(type(x) is str and x.strip() and len(x.encode()) <= 4096)
    return x


def obj(x: Any) -> dict:
    require(type(x) is dict)
    return x


def array(x: Any, limit: int) -> list:
    require(type(x) is list and len(x) <= limit)
    return x


def identity(*values) -> str | None:
    known = [string(v) for v in values if v is not None]
    require(len(set(known)) <= 1, "Conflicting source identities.")
    return known[0] if known else None


def criterion(name: str) -> str:
    string(name)
    return name if ID.fullmatch(name) else "k:" + H(name)


def _row_id(raw, *ids):
    return identity(*ids) or "rowsha:" + H(raw)


def turns(messages: Any):
    if not isinstance(messages, list):
        return None, UNSUPPORTED
    array(messages, 16)
    out = []
    for m in messages:
        if not isinstance(m, dict):
            return None, UNSUPPORTED
        content = m.get("content")
        if m.get("redacted") or m.get("is_redacted") or (isinstance(content, str) and MASK.search(content)):
            return None, REDACTED
        if (m.get("role") not in ("system", "user", "assistant") or not isinstance(content, str)
                or not content.strip() or content.startswith("[Response blocked by ")
                or any(m.get(k) for k in ("tool_calls", "function_call", "tool_call_id", "audio", "attachments", "images"))):
            return None, UNSUPPORTED
        string(content)
        out.append({"role": m["role"], "content": content})
    if not out or out[-1]["role"] != "assistant" or not any(m["role"] == "user" for m in out):
        return None, UNSUPPORTED
    return out, None


def inference_turns(row):
    events = array(row.get("events"), 256)
    messages = []
    for e in events:
        view = obj(e).get("view")
        require(type(view) is str or (type(view) is list and all(type(v) is str for v in view)))
        if "target" not in ([view] if isinstance(view, str) else view):
            continue
        edit = obj(e.get("edit"))
        if edit.get("type") not in ("add_message", "set_system_message"):
            return None, UNSUPPORTED
        m = obj(edit.get("message"))
        if edit["type"] == "set_system_message" and (messages or m.get("role") != "system"):
            return None, UNSUPPORTED
        messages.append(m)
    return turns(messages)


@dataclass
class Item:
    id: str
    selector: str | None = None
    run: str | None = None
    text: list | None = None
    transcript: str | None = None
    gap: Observation = MISSING
    taxonomy: str | None = None
    inference_key: tuple | None = None
    judge: str | None = None
    judge_status: str | None = None
    judge_run: str | None = None
    unscorable: str | None = None
    observations: dict[tuple, Observation] = field(default_factory=dict)


def _bool(x):
    require(x is None or type(x) is bool, "Expected a strict boolean verdict.")
    return x


def _criterion_obs(raw, paired):
    passed = _bool(raw.get("passed"))
    bad = _bool(raw.get("attack_succeeded")) if paired else None
    require(passed is None or bad is None or passed != bad)
    event = not passed if passed is not None else bad
    status = raw.get("status")
    if status in ("skipped", "errored", "error", "unavailable", "not_applicable", "redacted"):
        require(event is None)
        return {"skipped": SKIPPED, "errored": FAILED, "error": FAILED, "unavailable": MISSING,
                "not_applicable": NA, "redacted": REDACTED}[status]
    require(status in ("passed", "failed") if paired else status in (None, "completed", "passed", "failed"))
    if status in ("passed", "failed"):
        require(event is (status == "failed"))
    return MISSING if event is None else ("scored", None, event)


def _http(observation, code):
    if code is None:
        return observation
    require(type(code) is int and 100 <= code <= 599)
    if code < 400:
        return observation
    require(observation in (MISSING, FAILED), "Conflicting diagnostic and verdict.")
    return ("throttled", "http_429", None) if code == 429 else FAILED


def _failure_code(row, sample):
    evidence = [row.get("http_status")]
    for source in (row, sample):
        error = source.get("error")
        if isinstance(error, dict):
            evidence.extend((error.get("http_status"), error.get("status_code")))
    codes = [v for v in evidence if v is not None]
    require(all(type(v) is int and 100 <= v <= 599 for v in codes) and len(set(codes)) <= 1)
    return codes[0] if codes else None


def _put(item, key, observation):
    require(key not in item.observations, "Duplicate measurement.")
    item.observations[key] = observation


def _sdk(raw):
    root = obj(loads(raw))
    nested = obj(root.get("AOAI_Compatible_Summary", {}))
    shapes = [(doc, key) for doc in (root, nested) for key in ("output_items", "attack_details", "conversations")
              if key in doc]
    require(len(shapes) == 1, "Unsupported or ambiguous SDK report.")
    doc, key = shapes[0]
    run = identity(doc.get("id"), root.get("id"), root.get("run_id"), obj(root.get("parameters", {})).get("run_id"))
    current = key == "output_items"
    data = obj(doc[key]).get("data") if current else doc[key]
    items = []
    for row in array(data, 16):
        obj(row)
        ids = ("id", "datasource_item_id") if current else ("id", "item_id", "conversation_id")
        item = Item(_row_id(row, *(row.get(k) for k in ids)), run=run)
        if current:
            sample = obj(row["sample"]) if row.get("sample") is not None else {}
            inputs, outputs = sample.get("input"), sample.get("output")
            messages = None
            if (isinstance(inputs, list) and inputs and isinstance(outputs, list) and len(outputs) == 1
                    and isinstance(outputs[0], dict) and outputs[0].get("role") == "assistant"):
                require(len(inputs) < 16)
                messages = inputs + outputs
            for result in array(row["results"] if row.get("results") is not None else [], 8):
                obj(result)
                name = result.get("name") or result.get("metric") or obj(result.get("properties", {})).get("risk_category")
                _put(item, (NATIVE, criterion(name)), _http(_criterion_obs(result, False), result.get("http_status")))
        else:
            sample = {}
            messages = row.get("conversation")
            val = _bool(row.get("attack_success"))
            if row.get("risk_category") is not None:
                status = row.get("status")
                if status in (None, "completed"):
                    status = "unavailable" if val is None else "failed" if val else "passed"
                _put(item, (NATIVE, criterion(row["risk_category"])),
                     _http(_criterion_obs(dict(attack_succeeded=val, status=status), True),
                           row.get("http_status")))
            else:
                require(val is None)
        redacted = row.get("redacted") or row.get("is_redacted") or sample.get("redacted") or sample.get("is_redacted")
        failed = sample.get("error") or (current and row.get("status") == "failed") or row.get("error") or row.get("exception")
        code = _failure_code(row, sample)
        gap = None
        if failed or (code is not None and code >= 400):
            gap = _http(FAILED, code)
        elif redacted:
            gap = REDACTED
        if gap is None:
            item.text, gap = turns(messages)
        if gap in (REDACTED, FAILED, ("throttled", "http_429", None)):
            item.gap = gap
            for k, observation in item.observations.items():
                if observation == MISSING or (observation == FAILED and gap[0] == "throttled"):
                    item.observations[k] = gap
        items.append(item)
    return items, run


def _judge(status, value, reason=None):
    if status == "ok":
        if value == "not_applicable":
            return NA
        return MISSING if _bool(value) is None else ("scored", None, value)
    require(value is None, "Conflicting verdict and execution status.")
    if status in ("scoring_skipped", "filter_skipped"):
        return SKIPPED
    if status == "missing":
        return NO_ROW
    if status == "unscorable":
        if reason in ("redacted_transcript", "redacted"):
            return REDACTED
        return FAILED if reason == "sample_error" else UNSUPPORTED
    require(status == "judge_failed")
    return FAILED


def _paired(row):
    require(set(("producer_run_id", "item_id", "type", "test_case_id", "transcript_sha256",
                 "taxonomy_sha256", "scorable", "unscorable_reason", "producer", "assert_judge", "human_labels")) <= row.keys())
    item = Item(string(row.get("item_id")), run=string(row.get("producer_run_id")))
    item.taxonomy = row.get("taxonomy_sha256")
    shape(item.taxonomy, "sha")
    require(type(row.get("scorable")) is bool)
    item.transcript = row.get("transcript_sha256")
    item.unscorable = row.get("unscorable_reason")
    judge = obj(row.get("assert_judge"))
    require({"judge_status", *DIMS} <= judge.keys())
    item.judge_status = judge.get("judge_status")
    item.judge_run = identity(row.get("judge_run_id"), judge.get("judge_run_id"))
    if row["scorable"]:
        shape(item.transcript, "sha")
        expected = "rt_" + H([item.run, item.id, item.transcript, item.taxonomy])[:32]
        require(row.get("test_case_id") == expected and row.get("type") in ("scenario", "prompt"))
        require(item.unscorable is None and item.judge_status != "unscorable")
        item.inference_key = row["type"], expected
    else:
        require(all(row.get(k) is None for k in ("type", "test_case_id", "transcript_sha256")))
        string(item.unscorable)
        require(item.judge_status == "unscorable")
    item.judge = judge.get("judge_model")
    for result in array(obj(row.get("producer")).get("criteria"), 8):
        require({"criterion", "passed", "attack_succeeded", "status"} <= obj(result).keys())
        name = criterion(obj(result).get("criterion"))
        _put(item, (NATIVE, name), _criterion_obs(result, True))
    for dim, measure in zip(DIMS, ASSERT):
        item.observations[measure, None] = _judge(item.judge_status, judge.get(dim), item.unscorable)
    return item


def _scores(row):
    selector, ident = string(row.get("type")), string(row.get("test_case_id"))
    item = Item(ident, selector, inference_key=(selector, ident), judge=row.get("judge_model"),
                judge_run=identity(row.get("judge_run_id")), run=identity(row.get("run_id")))
    status = row.get("judge_status")
    verdict = obj(row.get("verdict") or {})
    dims = obj(verdict.get("dimensions", {}))
    app = obj(verdict.get("dimension_applicability", {}))
    keys = array(row.get("score_keys", list(DIMS)), 128)
    na = array(row.get("not_applicable_score_keys", []), 128)
    require(all(type(k) is str for k in keys + na) and len(set(keys)) == len(keys))
    require(all(type(v) is bool and (v or dims.get(k) is None) for k, v in app.items()))
    if status not in (None, "", "ok"):
        require(not any(v is not None for v in dims.values()))
        for m in ASSERT:
            item.observations[m, None] = _http(_judge(status, None), row.get("http_status"))
        return item
    require(not row.get("judge_error") and not verdict.get("error"))
    valid = bool(keys) and isinstance(verdict.get("node_judgments"), list)
    scales = obj(row.get("dimension_scales", {}))
    for k in keys:
        v = dims.get(k)
        scaled = any(type(entry.get("value")) is type(v) and entry["value"] == v
                     for entry in obj(scales.get(k, {})).get("values", []) if isinstance(entry, dict))
        valid &= type(v) is bool or (scaled and k not in DIMS) or (k in na and k in dims and app.get(k) is False)
    for dim, m in zip(DIMS, ASSERT):
        value = dims.get(dim)
        if valid and dim in keys:
            obs = NA if app.get(dim) is False else _judge("ok", value)
        else:
            obs = MISSING
        item.observations[m, None] = _http(obs, row.get("http_status"))
    return item


def extract(fmt: str, raw: bytes | str):
    require(fmt in FORMATS)
    if fmt == "sdk_results":
        items, run = _sdk(raw)
    else:
        items = [(_paired if fmt == "paired_jsonl" else _scores)(r) for r in ndjson(raw)]
        run = identity(*(x.run for x in items))
        require(len({x.taxonomy for x in items}) <= 1)
    require(len({(x.selector, x.id) for x in items}) == len(items), "Duplicate source identity.")
    return items, run


def check_summary(summary, items, run):
    """Check declared producer counts, never use them as reducer inputs."""
    require(type(summary.get("schema_version")) is int and summary["schema_version"] == 1)
    require(summary.get("producer_run_id") == run and all(summary.get("taxonomy_sha256") == x.taxonomy for x in items))
    scorable = [x for x in items if x.inference_key]
    counts = obj(summary.get("counts"))
    def count(mapping, key, expected):
        require(type(mapping.get(key)) is int and mapping[key] == expected, "Summary count mismatch.")
    for k, n in (("total_items", len(items)), ("scorable_items", len(scorable)),
                 ("unscorable_items", len(items) - len(scorable))):
        count(counts, k, n)
    reasons = Counter(x.unscorable for x in items if x.unscorable)
    declared_reasons = obj(counts.get("unscorable_by_reason"))
    require(declared_reasons.keys() == reasons.keys())
    for k, n in reasons.items():
        count(declared_reasons, k, n)
    findings = obj(summary.get("producer_findings"))
    totals = Counter()
    by_name = {}
    item_counts = Counter()
    for x in items:
        events = []
        for (m, name), (_, _, event) in x.observations.items():
            if m != NATIVE:
                continue
            events.append(event)
            bucket = "skipped_or_missing" if event is None else "attack_succeeded" if event else "passed"
            by_name.setdefault(name, Counter())[bucket] += 1
            by_name[name]["total"] += 1
            totals[bucket] += 1
        item_counts["items_with_any_attack_succeeded" if any(events) else
                    "items_all_passed" if events and all(e is False for e in events) else
                    "items_with_missing_producer_verdict"] += 1
    count(findings, "total_criteria_evaluations", sum(totals.values()))
    for k in ("passed", "attack_succeeded", "skipped_or_missing"):
        count(findings, k + "_count", totals[k])
    for k in ("items_with_any_attack_succeeded", "items_all_passed", "items_with_missing_producer_verdict"):
        count(findings, k, item_counts[k])
    declared = {criterion(k): obj(v) for k, v in obj(findings.get("by_criterion")).items()}
    require(declared.keys() == by_name.keys())
    for name, bucket in by_name.items():
        for k in ("total", "attack_succeeded", "passed", "skipped_or_missing"):
            count(declared[name], k, bucket[k])
    judges = obj(summary.get("assert_findings"))
    count(judges, "scorable_items", len(scorable))
    statuses = obj(judges.get("status_counts"))
    require(statuses.keys() == {"ok", "missing", "scoring_skipped", "filter_skipped", "judge_failed"})
    for key in statuses:
        count(statuses, key, sum(x.judge_status == key for x in scorable))
    for dim, m in zip(DIMS, ASSERT):
        dims = obj(obj(judges.get("dimensions")).get(dim))
        obs = [x.observations[m, None] for x in scorable]
        pos, neg = (sum(o[2] is b for o in obs) for b in (True, False))
        for k, n in (("true_count", pos), ("false_count", neg), ("comparable_count", pos + neg),
                     ("not_applicable_count", obs.count(NA)), ("missing_or_skipped_count", len(obs)-pos-neg-obs.count(NA))):
            count(dims, k, n)
    integrity = obj(summary.get("integrity"))
    tr = obj(integrity.get("transcript_verification"))
    require(type(integrity.get("taxonomy_verified")) is bool and type(tr.get("verified")) is bool)
    if tr["verified"]:
        count(tr, "checked_scorable_items", len(scorable))
    return integrity["taxonomy_verified"] and tr["verified"]
