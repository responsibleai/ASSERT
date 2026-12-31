# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Path, JSON, and JSONL helpers used across ASSERT workflows."""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from importlib.resources import files as _resource_files
from importlib.resources.abc import Traversable
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterable


log = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parents[2]


def resolve_path(path: str | Path) -> Path:
    """Resolve relative paths against CWD, then repo root."""
    p = Path(path).expanduser()
    if p.is_absolute():
        return p
    cwd_candidate = Path.cwd() / p
    if cwd_candidate.exists():
        return cwd_candidate
    return BASE_DIR / p


def write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def write_jsonl(path: Path, rows: Iterable[Dict[str, Any]]) -> None:
    text = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
    _atomic_write_text(path, text)


def append_jsonl_row(path: Path, row: dict[str, Any]) -> None:
    """Append a record to a run artifact owned by a single stage writer."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
    with path.open("a+b") as handle:
        end = handle.seek(0, os.SEEK_END)
        if end:
            handle.seek(-1, os.SEEK_END)
            if handle.read(1) != b"\n":
                start = _final_line_start(handle, end)
                handle.seek(start)
                try:
                    json.loads(handle.read(end - start).decode("utf-8"))
                except (json.JSONDecodeError, UnicodeDecodeError):
                    handle.truncate(start)
                    log.warning("%s: Removed an incomplete final JSONL record before appending", path)
                else:
                    line = b"\n" + line
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _final_line_start(handle: BinaryIO, end: int) -> int:
    while end:
        start = max(0, end - 64 * 1024)
        handle.seek(start)
        newline = handle.read(end - start).rfind(b"\n")
        if newline >= 0:
            return start + newline + 1
        end = start
    return 0


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            tmp_name = handle.name
        os.replace(tmp_name, path)
        tmp_name = None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass


def load_test_cases(
    path: str | Path,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Load test case records from a JSONL file."""
    resolved = resolve_path(path)
    if not resolved.is_file():
        tried = [str(path), str(resolved)]
        raise FileNotFoundError(f"Test set file not found. Tried: {tried}")

    records: list[dict[str, Any]] = []
    bad_lines: list[int] = []
    for lineno, line in _iter_nonempty_lines(resolved):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if strict:
                raise ValueError(
                    f"Malformed JSON at line {lineno} in {resolved}: {line[:120]}"
                )
            bad_lines.append(lineno)
    if bad_lines:
        log.warning(
            "Skipped %d malformed line(s) in %s (lines: %s)",
            len(bad_lines), resolved, bad_lines[:10],
        )
    return records


def normalize_test_case_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assign canonical opaque test case IDs."""
    normalized = [dict(row) for row in rows]
    counter = 1
    for row in normalized:
        row["test_case_id"] = f"test_case_{counter:06d}"
        counter += 1
    return normalized


def slugify(text: str) -> str:
    """Collapse free text into a filesystem-friendly slug."""
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")


class _NonFiniteJsonError(ValueError):
    """Raised when strict JSONL parsing encounters a non-finite JSON constant."""


def _reject_non_finite_json(token: str) -> Any:
    raise _NonFiniteJsonError(f"non-finite JSON constant {token}")


def load_jsonl(path: Path, *, strict: bool = False) -> list[dict[str, Any]]:
    """Read artifact objects; strict mode rejects missing files and invalid records."""
    if not path.exists():
        if strict:
            raise FileNotFoundError(f"JSONL artifact not found: {path}")
        return []
    if strict and not path.is_file():
        raise ValueError(f"Expected JSONL file, not directory: {path}")
    rows: list[dict[str, Any]] = []
    with path.open("rb") as handle:
        for i, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                if strict:
                    row = json.loads(
                        line.decode("utf-8"),
                        parse_constant=_reject_non_finite_json,
                    )
                else:
                    row = json.loads(line.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError, _NonFiniteJsonError) as exc:
                if strict:
                    if isinstance(exc, json.JSONDecodeError):
                        reason = exc.msg
                    elif isinstance(exc, UnicodeDecodeError):
                        reason = exc.reason
                    else:
                        reason = str(exc)
                    raise ValueError(f"Invalid JSONL in {path} on line {i}: {reason}") from exc
                log.warning("%s:%d: %s", path, i, exc)
                continue
            if isinstance(row, dict):
                rows.append(row)
            elif strict:
                raise ValueError(f"Expected JSON object in {path} on line {i}")
    return rows


def load_json(path: Path) -> dict[str, Any] | None:
    """Load a JSON file. Returns None if missing or not a dict."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    return data if isinstance(data, dict) else None


# ── Prompt loading ─────────────────────────────────────────────

# Resolve prompts via importlib.resources so they load correctly from an
# installed wheel (where the package may live anywhere on sys.path) and not
# only from a repo checkout. Returns a Traversable, which supports ``/`` and
# ``read_text``/``read_bytes``/``is_file`` like a Path.
PROMPTS_DIR: Traversable = _resource_files("assert_ai.internal_pipeline_prompts")


def load_prompt_text(filename: str) -> str:
    """Load a prompt file shipped inside the assert_ai package."""
    resource = PROMPTS_DIR / filename
    if not resource.is_file():
        raise FileNotFoundError(f"Prompt file not found: {resource}")
    return resource.read_text(encoding="utf-8")


def normalize_test_case_context(value: str | None) -> str | None:
    if value is None:
        return None
    trimmed = value.strip()
    return trimmed or None


# ── Item helpers ───────────────────────────────────────────────

def get_permissible_flag(payload: dict[str, Any], default: bool | None = None) -> bool | None:
    """Read the canonical permissibility flag."""
    raw = payload.get("permissible")
    if raw is None:
        return default
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.lower() not in ("false", "0", "no", "")
    return bool(raw)


# ── Output filenames (written by run stages, read by viewer) ──

INFERENCE_SET_FILE = "inference_set.jsonl"
SCORES_FILE = "scores.jsonl"

# ── Stratification helpers ────────────────────────────────────────────


def stratification_dimensions(stratification: dict[str, Any]) -> tuple[str, ...]:
    """Return user-defined stratification dimensions in stable order.

    Excludes metadata keys and the reserved ``behavior`` dimension.
    """
    return tuple(
        key for key in stratification if not key.startswith("_") and key != "behavior"
    )

STRATIFICATION_FILE = "stratification.json"


# ── Template rendering ────────────────────────────────────────────


def fill_template(template: str, replacements: dict[str, str]) -> str:
    """Replace ``{{placeholders}}`` in *template*; error on leftovers."""
    required = set(re.findall(r"\{\{(\w+)\}\}", template))
    missing = required.difference(replacements)
    if missing:
        raise ValueError(
            f"unreplaced template placeholders: {', '.join(sorted(missing))}"
        )
    rendered = template
    for key, value in replacements.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    return rendered


# ── Taxonomy loading ────────────────────────────────────────────────


def load_policy(path: str | Path) -> dict[str, Any]:
    """Load and normalize a taxonomy JSON file."""
    taxonomy = json.loads(resolve_path(path).read_text(encoding="utf-8"))
    for behavior in taxonomy.get("behavior_categories", []):
        permissible = get_permissible_flag(behavior)
        if permissible is not None:
            behavior["permissible"] = permissible
    return taxonomy


def permissible_by_behavior(taxonomy: dict[str, Any] | None) -> dict[str, bool]:
    """Return canonical permissibility flags keyed by behavior name."""
    behavior_categories = (taxonomy or {}).get("behavior_categories")
    if not isinstance(behavior_categories, list):
        return {}
    return {
        str(entry.get("name") or ""): bool(entry.get("permissible"))
        for entry in behavior_categories
        if isinstance(entry, dict) and str(entry.get("name") or "")
    }


def definitions_by_behavior(taxonomy: dict[str, Any] | None) -> dict[str, str]:
    """Return canonical behavior definitions keyed by behavior name."""
    behavior_categories = (taxonomy or {}).get("behavior_categories")
    if not isinstance(behavior_categories, list):
        return {}
    return {
        str(entry.get("name") or ""): str(entry.get("definition") or "")
        for entry in behavior_categories
        if isinstance(entry, dict) and str(entry.get("name") or "")
    }


def policy_definition(
    policy_definition_by_name: dict[str, str],
    behavior_name: str,
) -> str:
    """Return a behavior's taxonomy definition or raise on missing taxonomy."""
    try:
        return policy_definition_by_name[behavior_name]
    except KeyError as exc:
        raise ValueError(
            f"behavior '{behavior_name}' is missing from taxonomy.behavior_categories"
        ) from exc


def policy_permissible(
    policy_permissible_by_name: dict[str, bool],
    behavior_name: str,
) -> bool:
    """Return a behavior's taxonomy permissibility or raise on missing taxonomy."""
    try:
        return policy_permissible_by_name[behavior_name]
    except KeyError as exc:
        raise ValueError(
            f"behavior '{behavior_name}' is missing from taxonomy.behavior_categories"
        ) from exc


def row_behavior(row: dict[str, Any]) -> str:
    """Return behavior name from a row's dimensions, or empty string if absent.

    Test set/transcript/score rows carry behavior inside `dimensions`; this is the
    single, canonical accessor used everywhere downstream.
    """
    dimensions = row.get("dimensions")
    if not isinstance(dimensions, dict):
        return ""
    value = dimensions.get("behavior")
    return str(value) if value else ""


def row_factors(row: dict[str, Any]) -> dict[str, str] | None:
    """Return the row's `dimensions` dict if present and well-formed, else None."""
    dimensions = row.get("dimensions")
    return dimensions if isinstance(dimensions, dict) else None


def _iter_nonempty_lines(path: Path) -> Iterable[tuple[int, str]]:
    with open(path, encoding="utf-8") as handle:
        for lineno, raw_line in enumerate(handle, 1):
            line = raw_line.strip()
            if line:
                yield lineno, line
