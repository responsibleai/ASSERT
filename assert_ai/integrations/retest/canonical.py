# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Bounded wire decoding and the v1 canonical identity function."""

import hashlib
import json
import math
from typing import Any, NoReturn

MAX_BYTES = 256 * 1024
COMMAND_BYTES = 1024 * 1024
MAX_DEPTH = 12
SAFE_INT = 2**53 - 1


class Invalid(ValueError):
    """An input failed a closed contract. Messages never include input values."""


def require(condition: Any, message: str = "Invalid evidence or inconsistent binding.") -> None:
    if not condition:
        raise Invalid(message)


def closed(value: Any, keys: str) -> None:
    require(type(value) is dict and value.keys() == set(keys.split()))


def _check(value: Any, depth: int, identity: bool) -> None:
    if type(value) in (dict, list):
        require(depth < MAX_DEPTH, "JSON nesting limit exceeded.")
        if isinstance(value, dict):
            for key, child in value.items():
                require(type(key) is str)
                _check(key, depth + 1, identity)
                _check(child, depth + 1, identity)
        else:
            for child in value:
                _check(child, depth + 1, identity)
    elif type(value) is str:
        try:
            value.encode("utf-8")
        except UnicodeError:
            raise Invalid("Invalid Unicode scalar.") from None
    elif type(value) is int:
        require(not identity or abs(value) <= SAFE_INT)
    elif type(value) is float:
        require(not identity and math.isfinite(value))
    else:
        require(value is None or type(value) is bool)


def C(value: Any) -> bytes:
    """Canonical JSON for structured identities, never a source file checksum."""
    _check(value, 0, True)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def H(value: Any) -> str:
    return digest(C(value))


def as_bytes(raw: bytes | str, limit: int = MAX_BYTES) -> bytes:
    require(type(raw) in (str, bytes) and len(raw) <= limit, "File size limit exceeded.")
    try:
        data = raw.encode() if type(raw) is str else raw
    except UnicodeError:
        raise Invalid("Invalid Unicode scalar.") from None
    require(len(data) <= limit, "File size limit exceeded.")
    return data


def _object(pairs: list) -> dict:
    obj = dict(pairs)
    require(len(obj) == len(pairs), "Duplicate JSON member.")
    return obj


def _constant(_: str) -> NoReturn:
    raise Invalid("Non-finite number.")


def loads(raw: bytes | str) -> Any:
    data = as_bytes(raw)
    try:
        value = json.loads(data.decode("utf-8"), object_pairs_hook=_object, parse_constant=_constant)
    except Invalid:
        raise
    except (UnicodeError, ValueError, RecursionError):
        raise Invalid("Invalid UTF-8 JSON.") from None
    _check(value, 0, False)
    return value


def ndjson(raw: bytes | str, max_rows: int = 16) -> list[dict]:
    data = as_bytes(raw)
    if not data:
        return []
    terminal_lf = data.endswith(b"\n")
    if terminal_lf:
        data = data[:-1]
    records = data.count(b"\n") + 1
    require(records <= max_rows, "Too many evidence rows.")
    rows = []
    for i, line in enumerate(data.split(b"\n"), 1):
        if i < records or terminal_lf:
            line = line.removesuffix(b"\r")
        require(b"\r" not in line, "Invalid physical record terminator.")
        rows.append(loads(line))
    require(all(type(row) is dict for row in rows))
    return rows
