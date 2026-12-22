# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""OTel trace parser — converts OTLP JSON to ASSERT transcript events.

Supports traces exported from Phoenix, Jaeger, or any OpenTelemetry collector.
Follows OpenInference semantic conventions for LLM/agent span attributes.

Usage:
    from assert_ai.core.otel import parse_otel_traces

    inference_rows = parse_otel_traces(
        "traces.json",
        group_by="session.id",
    )
    # Returns list[dict] in ASSERT inference-row format (same as inference_set.jsonl)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
from heapq import heappop, heappush
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

log = logging.getLogger(__name__)

_ImportCallKey = tuple[str, str, str]
_ImportOccurrence = tuple[_ImportCallKey, int]


# OpenInference semantic conventions
# https://arize-ai.github.io/openinference/

_SPAN_KIND_KEY = "openinference.span.kind"
_INPUT_VALUE_KEY = "input.value"
_OUTPUT_VALUE_KEY = "output.value"
_LLM_MODEL_KEY = "llm.model_name"
_LLM_INPUT_TOKENS_KEY = "llm.token_count.prompt"
_LLM_OUTPUT_TOKENS_KEY = "llm.token_count.completion"
_TOOL_NAME_KEY = "tool.name"
_LANGGRAPH_NODE_KEY = "langgraph.node"


# OpenTelemetry GenAI semantic conventions
# https://github.com/open-telemetry/semantic-conventions-genai
# These are the newer, increasingly-standard semconv emitted by a growing
# number of agent runtimes. Spans are classified by gen_ai.operation.name
# rather than openinference.span.kind, and a lot of content is carried in
# span events (gen_ai.choice / gen_ai.tool.message) rather than attributes.
_GENAI_OPERATION_KEY = "gen_ai.operation.name"
_GENAI_PROVIDER_KEY = "gen_ai.provider.name"
_GENAI_REQUEST_MODEL_KEY = "gen_ai.request.model"
_GENAI_RESPONSE_MODEL_KEY = "gen_ai.response.model"
_GENAI_INPUT_TOKENS_KEY = "gen_ai.usage.input_tokens"
_GENAI_OUTPUT_TOKENS_KEY = "gen_ai.usage.output_tokens"
_GENAI_TOOL_NAME_KEY = "gen_ai.tool.name"
_GENAI_TOOL_CALL_ID_KEY = "gen_ai.tool.call.id"
_GENAI_TOOL_CALL_ARGS_KEY = "gen_ai.tool.call.arguments"
_GENAI_TOOL_CALL_RESULT_KEY = "gen_ai.tool.call.result"
_GENAI_OUTPUT_MESSAGES_KEY = "gen_ai.output.messages"
_GENAI_INPUT_MESSAGES_KEY = "gen_ai.input.messages"

# Operation-name values that denote model/LLM spans. Anything matching
# _GENAI_TOOL_OPERATION is a tool span; other GenAI operations are agent /
# orchestration spans and do not count as model calls.
_GENAI_MODEL_OPERATIONS = {"chat", "generate_content", "text_completion"}
_GENAI_TOOL_OPERATION = "execute_tool"

# Span-event names carrying message/choice content per the GenAI conventions.
_GENAI_CHOICE_EVENT = "gen_ai.choice"
_GENAI_ASSISTANT_MESSAGE_EVENT = "gen_ai.assistant.message"
_GENAI_TOOL_MESSAGE_EVENT = "gen_ai.tool.message"

# Optional vendor enrichment layer (e.g. OpenClaw's diagnostics-otel exporter).
# Used only as a graceful add-on for content fidelity when the generic
# gen_ai.* opt-in content attributes are absent — never required.
_OPENCLAW_TOOL_INPUT_KEY = "openclaw.content.tool_input"
_OPENCLAW_TOOL_OUTPUT_KEY = "openclaw.content.tool_output"
_OPENCLAW_INPUT_MESSAGES_KEY = "openclaw.content.input_messages"
_OPENCLAW_OUTPUT_MESSAGES_KEY = "openclaw.content.output_messages"


@dataclass
class OTelSpan:
    """Minimal representation of an OpenTelemetry span."""
    trace_id: str
    span_id: str
    parent_span_id: str | None
    name: str
    kind: str
    start_time_ns: int
    end_time_ns: int
    attributes: dict[str, Any] = field(default_factory=dict)
    status: str = "OK"
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def latency_ms(self) -> float:
        return (self.end_time_ns - self.start_time_ns) / 1_000_000

    @property
    def convention(self) -> str:
        """Which semantic convention this span follows.

        OpenInference is preferred when ``openinference.span.kind`` is present
        (the established path), so a span that dual-emits both conventions does
        not regress. A span is classified as ``gen_ai`` only when it lacks an
        OpenInference span kind but carries ``gen_ai.operation.name``.
        """
        if _SPAN_KIND_KEY in self.attributes:
            return "openinference"
        if _GENAI_OPERATION_KEY in self.attributes:
            return "gen_ai"
        return "openinference"


def parse_otel_traces(
    path: str | Path,
    *,
    group_by: str = "session.id",
    include_inputs: bool = False,
) -> list[dict[str, Any]]:
    """Parse OTLP JSON export into ASSERT inference rows.

    Args:
        path: Path to OTLP JSON file.
        group_by: Span attribute key to group spans into conversations.
        include_inputs: Preserve recorded request messages for offline judging.

    Returns:
        List of inference row dicts, one per conversation. Each row has the
        same schema as a row in inference_set.jsonl:
        {
            "metadata": {...},
            "events": [...],
            "raw": {...},
        }
    """
    spans = _parse_otlp_json(Path(path))
    grouped = _group_spans(spans, group_by, inherit=include_inputs)

    rows = []
    for session_id, session_spans in grouped.items():
        session_spans.sort(key=lambda s: s.start_time_ns)
        events, aggregate = _spans_to_events(session_spans, include_inputs=include_inputs)

        rows.append({
            "metadata": {
                "type": "otel_import",
                "session_id": session_id,
                "runtime_mode": "otel_traced",
                "trace_ids": sorted({span.trace_id for span in session_spans}),
                "span_ids": [span.span_id for span in session_spans],
            },
            "events": events,
            "raw": aggregate,
        })
        if include_inputs:
            rows[-1]["metadata"]["target_evidence_present"] = any(
                event["edit"]["type"] == "tool_call"
                or (
                    event["edit"].get("message", {}).get("role") == "assistant"
                    and bool(event["edit"]["message"].get("content", "").strip())
                )
                for event in events
            )

    return rows


def _parse_otlp_json(path: Path) -> list[OTelSpan]:
    """Parse OTLP JSON export format."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise FileNotFoundError(f"OTLP trace file not found: {path}") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"Malformed JSON in OTLP trace file {path}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("resourceSpans", []), list):
        raise ValueError("OTLP trace file must contain a resourceSpans array")

    spans: list[OTelSpan] = []
    for resource_span in data.get("resourceSpans", []):
        for scope_span in resource_span.get("scopeSpans", []):
            for raw in scope_span.get("spans", []):
                attrs = _flatten_attributes(raw.get("attributes", []))
                spans.append(OTelSpan(
                    trace_id=raw.get("traceId", ""),
                    span_id=raw.get("spanId", ""),
                    parent_span_id=raw.get("parentSpanId"),
                    name=raw.get("name", ""),
                    kind=_classify_span_kind(attrs),
                    start_time_ns=int(raw.get("startTimeUnixNano", 0)),
                    end_time_ns=int(raw.get("endTimeUnixNano", 0)),
                    attributes=attrs,
                    status=raw.get("status", {}).get("code", "OK"),
                    events=raw.get("events", []) or [],
                ))
    return spans


def _classify_span_kind(attrs: dict[str, Any]) -> str:
    """Determine an ASSERT span kind from OpenInference or GenAI attributes.

    OpenInference's ``openinference.span.kind`` wins when present so dual-emitting
    spans keep their established classification. Otherwise the GenAI
    ``gen_ai.operation.name`` is mapped to the same internal kinds:
    ``execute_tool`` -> ``TOOL``, model operations -> ``LLM``, and other GenAI
    operations (``invoke_agent``, ``plan``, ``retrieval``, ...) -> ``AGENT``.
    Spans with neither fall back to ``UNKNOWN`` (unchanged behavior).
    """
    if _SPAN_KIND_KEY in attrs:
        return attrs[_SPAN_KIND_KEY]
    operation = attrs.get(_GENAI_OPERATION_KEY)
    if operation == _GENAI_TOOL_OPERATION:
        return "TOOL"
    if operation in _GENAI_MODEL_OPERATIONS:
        return "LLM"
    if operation is not None:
        return "AGENT"
    return "UNKNOWN"


def _flatten_attributes(attrs: list[dict]) -> dict[str, Any]:
    """Convert OTLP attribute array [{key, value}] to flat dict."""
    result: dict[str, Any] = {}
    for attr in attrs:
        key = attr.get("key", "")
        value = attr.get("value", {})
        if "stringValue" in value:
            result[key] = value["stringValue"]
        elif "intValue" in value:
            result[key] = int(value["intValue"])
        elif "doubleValue" in value:
            result[key] = float(value["doubleValue"])
        elif "boolValue" in value:
            result[key] = value["boolValue"]
        elif "arrayValue" in value:
            result[key] = [
                _extract_value(v) for v in value["arrayValue"].get("values", [])
            ]
    return result


def _extract_value(value_obj: dict) -> Any:
    """Extract a scalar value from an OTLP Value object."""
    for key in ("stringValue", "intValue", "doubleValue", "boolValue"):
        if key in value_obj:
            return value_obj[key]
    return None


def _value_to_otlp(value: Any) -> dict:
    """Wrap a Python value back into an OTLP typed-value object.

    Inverse of the value shapes ``_flatten_attributes`` reads, so live-exported
    event attributes match the file-based OTLP-JSON path. ``bool`` is checked
    before ``int`` because ``bool`` is an ``int`` subclass; sequences become
    ``arrayValue`` (recursing per element) rather than being stringified.
    """
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_value_to_otlp(v) for v in value]}}
    return {"stringValue": "" if value is None else str(value)}


def _sdk_events_to_otlp(events: Any) -> list[dict[str, Any]]:
    """Convert OTel SDK span events into the OTLP-JSON event shape.

    SDK ``Event`` objects expose ``.name`` and a mapping ``.attributes``, but
    the parser's GenAI event handling (``_genai_extract_events``) consumes the
    OTLP-JSON shape: ``{"name", "attributes": [{"key", "value": {...}}]}``.
    Converting here keeps the in-process live path on equal footing with the
    file-based parser, so event-carried gen_ai tool calls/results aren't
    silently dropped. Returns an empty list when there are no events.
    """
    if not events:
        return []
    converted: list[dict[str, Any]] = []
    for event in events:
        name = getattr(event, "name", "") or ""
        raw_attrs = getattr(event, "attributes", None) or {}
        attributes = [
            {"key": key, "value": _value_to_otlp(val)}
            for key, val in dict(raw_attrs).items()
        ]
        converted.append({"name": name, "attributes": attributes})
    return converted


def _group_spans(
    spans: list[OTelSpan],
    group_key: str,
    *,
    inherit: bool = False,
) -> dict[str, list[OTelSpan]]:
    """Group spans by a session/conversation attribute."""
    by_id = {(s.trace_id, s.span_id): s for s in spans} if inherit else {}
    groups: dict[str, list[OTelSpan]] = {}
    for span in spans:
        source = span
        visited = {span.span_id}
        while inherit and group_key not in source.attributes and source.parent_span_id:
            parent = by_id.get((span.trace_id, source.parent_span_id))
            if parent is None or parent.span_id in visited:
                break
            visited.add(parent.span_id)
            source = parent
        session_id = str(source.attributes.get(group_key, span.trace_id))
        groups.setdefault(session_id, []).append(span)
    return groups


@dataclass
class _EventAccumulator:
    """Mutable accumulator shared across spans while building a conversation.

    Decouples the per-span mapping logic (which differs by semantic convention)
    from the running aggregate, so the OpenInference and GenAI paths can both
    append to the same transcript without duplicating bookkeeping.
    """

    events: list[dict[str, Any]] = field(default_factory=list)
    nodes_visited: list[str] = field(default_factory=list)
    tools_called: list[str] = field(default_factory=list)
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_latency_ms: float = 0.0
    llm_call_count: int = 0
    # call_id -> outstanding tool_call edit dicts, for binding late-arriving
    # tool results. Multiple entries are kept so repeated call ids across turns
    # or retries bind FIFO rather than overwriting an earlier request.
    _tool_calls_by_id: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    # call_id -> results seen before their tool_call was emitted.
    _pending_results: dict[str, list[Any]] = field(default_factory=dict)

    def note_node(self, name: str | None) -> None:
        if name and name not in self.nodes_visited:
            self.nodes_visited.append(name)

    def note_tool(self, name: str | None) -> None:
        if name and name not in self.tools_called:
            self.tools_called.append(name)

    def emit_tool_call(
        self,
        tool_name: str,
        tool_args: Any,
        tool_result: Any = "",
        call_id: str | None = None,
    ) -> dict[str, Any]:
        """Append a tool_call transcript event, binding a pending result if any."""
        self.note_tool(tool_name)
        edit: dict[str, Any] = {
            "type": "tool_call",
            "tool_name": tool_name,
            "tool_args": tool_args,
            "tool_result": tool_result or "",
        }
        if call_id:
            edit["tool_call_id"] = call_id
            if not edit["tool_result"] and self._pending_results.get(call_id):
                edit["tool_result"] = self._pending_results[call_id].pop(0)
                if not self._pending_results[call_id]:
                    del self._pending_results[call_id]
        self.events.append({
            "view": ["target", "combined"],
            "actor": "tool",
            "edit": edit,
        })
        if call_id and not edit.get("tool_result"):
            self._tool_calls_by_id.setdefault(call_id, []).append(edit)
        return edit

    def bind_tool_result(
        self,
        call_id: str | None,
        result: Any,
        *,
        hold_if_unbound: bool = True,
    ) -> bool:
        """Attach a tool result to an emitted tool_call, or optionally hold it."""
        if not call_id:
            return False
        pending_edits = self._tool_calls_by_id.get(call_id, [])
        while pending_edits:
            edit = pending_edits.pop(0)
            if not edit.get("tool_result"):
                edit["tool_result"] = result
                if not pending_edits:
                    self._tool_calls_by_id.pop(call_id, None)
                return True
        self._tool_calls_by_id.pop(call_id, None)
        if hold_if_unbound:
            self._pending_results.setdefault(call_id, []).append(result)
        return False


def _spans_to_events(
    spans: list[OTelSpan],
    *,
    include_inputs: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Convert a group of spans into ASSERT transcript events + aggregate metadata.

    Dispatches per span on its semantic convention so the established
    OpenInference mapping and the newer OTel GenAI (gen_ai.*) mapping stay
    cleanly separated while sharing one accumulator. Both produce the same
    ``{metadata, events, raw}`` row shape (tool_call / add_message edits).

    Returns:
        (events, aggregate) where events is a list of transcript event dicts
        and aggregate is summary metadata for the conversation.
    """
    acc = _EventAccumulator()
    previous_inputs: list[dict[str, Any]] = []
    previous_trace_id: str | None = None
    pending_history: dict[tuple[str, str], list[dict[str, Any]]] = {}
    pending_calls: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    observed_histories: dict[tuple[str, ...], dict[_ImportOccurrence, dict[str, Any]]] = {}
    capture_order: dict[int, int] = {}
    mirrored_outputs = _mirrored_orchestration_outputs(spans) if include_inputs else set()
    if include_inputs:
        timeline = _import_timeline(spans)
    else:
        timeline = [(1, span) for span in spans]

    for phase, span in timeline:
        if phase == 0 and span.kind in {"LLM", "AGENT", "CHAIN"}:
            inputs = _import_input_messages(span)
            history_start = len(acc.events)
            history_calls: dict[str, list[dict[str, Any]]] = {}
            current_calls: dict[tuple[tuple[str, str, str], int], dict[str, Any]] = {}
            conversation = [
                (index, message) for index, message in enumerate(inputs)
                if message.get("role") != "system"
            ]
            signatures = tuple(_import_history_signatures([message for _, message in conversation]))
            common: set[int] = set()
            prefix_calls: dict[_ImportOccurrence, dict[str, Any]] = {}
            if (
                span.trace_id == previous_trace_id
                or len(inputs) > len(previous_inputs)
                or any(message.get("role") in {"assistant", "tool"} for message in inputs)
            ):
                common = _common_import_system_messages(previous_inputs, inputs)
                length, prefix_calls = _match_import_history(signatures, observed_histories)
                common.update(index for index, _ in conversation[:length])
            fresh_captures, fresh_context = _fresh_import_captures(
                inputs, common, prefix_calls,
                pending_calls, capture_order,
            )
            planned_capture_ids = {id(edit) for edit in fresh_captures.values()}
            occurrences: dict[tuple[str, str, str], int] = {}
            for message_index, message in enumerate(inputs):
                role = message.get("role")
                if role not in {"user", "system", "assistant", "tool"}:
                    continue
                provenance = {
                    "trace_id": span.trace_id,
                    "span_id": span.span_id,
                    "input_history": True,
                }
                context_before_calls = list(acc.events[history_start:])
                text = _message_text(message)
                if (message_index not in common or fresh_context) and role != "tool" and text:
                    key = (role, text)
                    if role == "assistant" and pending_history.get(key):
                        captured = pending_history[key].pop(0)
                        context_before_calls.append(captured)
                        history_start = _place_history_before(
                            acc.events, history_start, captured["edit"]
                        )
                    else:
                        _append_import_message(acc, role, text, provenance)
                        context_before_calls.append(acc.events[-1])
                if role == "assistant":
                    for call in _merge_tool_call_carriers(
                        _extract_tool_calls(message), _extract_tool_calls_from_parts(message)
                    ):
                        key = _import_call_key(call["call_id"], call["name"], call["args"])
                        if key is not None:
                            occurrences[key] = occurrences.get(key, 0) + 1
                        occurrence = (key, occurrences[key]) if key is not None else None
                        fresh = fresh_captures.get(occurrence) if occurrence is not None else None
                        if message_index in common and fresh is None:
                            if occurrence is not None and occurrence in prefix_calls:
                                edit = prefix_calls[occurrence]
                                current_calls[occurrence] = edit
                                history_calls.setdefault(call["call_id"], []).append(edit)
                            continue
                        matches = pending_calls.get(key, []) if key is not None else []
                        available_matches = [
                            edit for edit in matches if id(edit) not in planned_capture_ids
                        ]
                        if fresh is not None:
                            edit = fresh
                            matches.pop(next(index for index, candidate in enumerate(matches) if candidate is edit))
                            _place_context_before(acc.events, context_before_calls, edit)
                            history_start = len(acc.events)
                        elif available_matches:
                            edit = available_matches[0]
                            matches.pop(next(index for index, candidate in enumerate(matches) if candidate is edit))
                            # Snapshot history can precede a captured action even
                            # when the snapshot's own span starts after that action.
                            _place_context_before(acc.events, context_before_calls, edit)
                            history_start = len(acc.events)
                        else:
                            edit = acc.emit_tool_call(
                                call["name"], call["args"], call_id=call["call_id"]
                            )
                            acc.events[-1]["raw"] = dict(provenance)
                        if occurrence is not None:
                            current_calls[occurrence] = edit
                        if call["call_id"]:
                            history_calls.setdefault(call["call_id"], []).append(edit)
                if role == "tool":
                    for call_id, result in _import_tool_results(message):
                        matches = history_calls.get(call_id, []) if call_id else []
                        if matches:
                            edit = matches.pop(0)
                            if edit["tool_result"] and _coerce_json(edit["tool_result"]) != _coerce_json(result):
                                raise ValueError("Conflicting recorded results for an imported tool call")
                            edit["tool_result"] = result
                        elif message_index not in common:
                            result_provenance = dict(provenance)
                            if call_id:
                                result_provenance["tool_call_id"] = call_id
                            _append_import_message(acc, "tool", result, result_provenance)
            if inputs:
                previous_inputs = inputs
                previous_trace_id = span.trace_id
                observed_histories.pop(signatures, None)
                observed_histories[signatures] = dict(current_calls)
        if phase == 0:
            continue
        event_start = len(acc.events)
        if span.convention == "gen_ai":
            _genai_span_to_events(span, acc)
        elif include_inputs and span.kind == "AGENT":
            # Offline orchestration outputs share one emission/deduplication path.
            acc.note_node(span.attributes.get(_LANGGRAPH_NODE_KEY, span.name))
        else:
            _openinference_span_to_events(span, acc, allow_placeholder=not include_inputs)
        if include_inputs:
            if (
                span.kind in {"CHAIN", "AGENT"}
                and (span.trace_id, span.span_id) not in mirrored_outputs
                and (output := _import_output_text(span))
            ):
                acc.events.append({
                    "view": ["target", "combined"],
                    "actor": "target",
                    "edit": {
                        "type": "add_message",
                        "message": {"role": "assistant", "content": output},
                    },
                })
            for event in acc.events[event_start:]:
                event.setdefault("raw", {}).update(
                    trace_id=span.trace_id, span_id=span.span_id,
                )
                edit = event["edit"]
                message = edit.get("message", {})
                role = message.get("role")
                text = message.get("content")
                if edit["type"] == "tool_call":
                    if span.convention == "openinference":
                        call_id = _safe_tool_call_id(span.attributes.get("tool.id"))
                        if call_id:
                            edit["tool_call_id"] = call_id
                    role, text = "tool", edit.get("tool_result")
                    key = _import_call_key(
                        edit.get("tool_call_id"), edit["tool_name"], edit["tool_args"]
                    )
                    if key is not None:
                        pending_calls.setdefault(key, []).append(edit)
                        capture_order.setdefault(id(edit), len(capture_order) + 1)
                if role == "assistant" and isinstance(text, str) and text:
                    key = (role, text)
                    pending_history.setdefault(key, []).append(event)

    aggregate = {
        "nodes_visited": acc.nodes_visited,
        "tools_called": acc.tools_called,
        "total_tokens": {
            "input": acc.total_input_tokens,
            "output": acc.total_output_tokens,
        },
        "total_latency_ms": acc.total_latency_ms,
        "llm_call_count": acc.llm_call_count,
    }

    return acc.events, aggregate


def _fresh_import_captures(
    inputs: list[dict[str, Any]], common: set[int],
    previous_calls: dict[_ImportOccurrence, dict[str, Any]],
    pending_calls: dict[_ImportCallKey, list[dict[str, Any]]],
    capture_order: dict[int, int],
) -> tuple[dict[_ImportOccurrence, dict[str, Any]], bool]:
    """Match new requests by receipt before replacing repeated observations.

    Pending captures remain eligible until matched, even across unrelated inputs.
    """
    counts: dict[_ImportCallKey, int] = {}
    requests: list[tuple[_ImportOccurrence, dict[str, Any] | None]] = []
    awaiting: dict[str, list[_ImportOccurrence]] = {}
    receipts: dict[_ImportOccurrence, str] = {}
    for index, message in enumerate(inputs):
        if message.get("role") == "assistant":
            for call in _merge_tool_call_carriers(
                _extract_tool_calls(message), _extract_tool_calls_from_parts(message)
            ):
                key = _import_call_key(call["call_id"], call["name"], call["args"])
                if key is None:
                    continue
                counts[key] = counts.get(key, 0) + 1
                occurrence = (key, counts[key])
                known = (
                    previous_calls.get(occurrence) if index in common
                    else None
                )
                requests.append((occurrence, known))
                awaiting.setdefault(call["call_id"], []).append(occurrence)
        elif message.get("role") == "tool":
            for call_id, result in _import_tool_results(message):
                if call_id and awaiting.get(call_id):
                    receipts[awaiting[call_id].pop(0)] = result
    selected: dict[_ImportOccurrence, dict[str, Any]] = {}
    selected_ids: set[int] = set()
    fresh_context = False
    continuing = any(known is None for _, known in requests)
    for phase in ("new", "repeated", "fallback"):
        for occurrence, known in requests:
            repeated = known is not None
            if (phase == "repeated") != repeated or occurrence in selected:
                continue
            if repeated and occurrence not in receipts:
                continue
            key, _ = occurrence
            candidates = [
                edit for edit in pending_calls.get(key, [])
                if id(edit) not in selected_ids
                and (
                    not repeated
                    or capture_order.get(id(edit), 0) > capture_order.get(id(known), 0)
                )
            ]
            if not candidates:
                continue
            if phase == "fallback":
                choices = candidates
            elif occurrence in receipts:
                exact = [
                    edit for edit in candidates
                    if edit["tool_result"]
                    and _coerce_json(edit["tool_result"]) == _coerce_json(receipts[occurrence])
                ]
                # An existing receipt cannot prove completion of another attempt.
                incomplete = [] if repeated else [
                    edit for edit in candidates if not edit["tool_result"]
                ]
                choices = exact or incomplete
            else:
                choices = candidates
            if choices:
                edit = choices[0]
                selected[occurrence] = edit
                selected_ids.add(id(edit))
                fresh_context = fresh_context or (repeated and not continuing)
    return selected, fresh_context


def _match_import_history(
    signatures: tuple[str, ...],
    observed: dict[tuple[str, ...], dict[_ImportOccurrence, dict[str, Any]]],
) -> tuple[int, dict[_ImportOccurrence, dict[str, Any]]]:
    best_length = 0
    best_calls: dict[_ImportOccurrence, dict[str, Any]] = {}
    for prior, calls in observed.items():
        length = 0
        for old, current in zip(prior, signatures):
            if old != current:
                break
            length += 1
        if length and length >= best_length:
            best_length, best_calls = length, calls
    return best_length, best_calls


def _common_import_system_messages(
    previous: list[dict[str, Any]], current: list[dict[str, Any]],
) -> set[int]:
    """Keep instruction changes separate from repeated conversation history."""
    common: set[int] = set()
    old = [message for message in previous if message.get("role") == "system"]
    indexed = [(index, message) for index, message in enumerate(current)
               if message.get("role") == "system"]
    for (index, _), old_signature, signature in zip(
        indexed, _import_history_signatures(old),
        _import_history_signatures([message for _, message in indexed]),
    ):
        if old_signature != signature:
            break
        common.add(index)
    return common


def _import_timeline(spans: list[OTelSpan]) -> list[tuple[int, OTelSpan]]:
    """Order tied events by their own, parent, and recorded-history dependencies."""
    by_id = {(span.trace_id, span.span_id): index for index, span in enumerate(spans)}
    ancestors: dict[int, set[int]] = {}
    by_time: dict[int, list[tuple[int, int]]] = {}
    input_refs: dict[int, set[tuple[str, Any]]] = {}
    output_refs: dict[int, set[tuple[str, Any]]] = {}
    histories: dict[int, list[str]] = {}
    for index, span in enumerate(spans):
        if span.end_time_ns < span.start_time_ns:
            raise ValueError("Imported spans must end at or after their start time")
        by_time.setdefault(span.start_time_ns, []).append((index, 0))
        by_time.setdefault(span.end_time_ns, []).append((index, 1))
        parents: set[int] = set()
        parent_id = span.parent_span_id
        while parent_id and (parent := by_id.get((span.trace_id, parent_id))) is not None:
            if parent in parents:
                break
            parents.add(parent)
            parent_id = spans[parent].parent_span_id
        ancestors[index] = parents
        refs: set[tuple[str, Any]] = set()
        messages = _import_input_messages(span) if span.kind != "TOOL" else []
        histories[index] = _import_history_signatures(
            [message for message in messages if message.get("role") != "system"]
        )
        for message in messages:
            if message.get("role") != "assistant":
                continue
            if text := _message_text(message):
                refs.add(("text", text))
            for call in _extract_tool_calls(message) + _extract_tool_calls_from_parts(message):
                if key := _import_call_key(call["call_id"], call["name"], call["args"]):
                    refs.add(("call", key))
        input_refs[index] = refs
        refs = set()
        if span.kind == "TOOL":
            call_id = _span_tool_call_id(span) or _safe_tool_call_id(span.attributes.get("tool.id"))
            if key := _import_call_key(call_id, _span_tool_name(span), _span_tool_args(span)):
                refs.add(("call", key))
        else:
            if output := _import_output_text(span):
                refs.add(("text", output))
            for call in _span_requested_tool_calls(span):
                if key := _import_call_key(call["call_id"], call["name"], call["args"]):
                    refs.add(("call", key))
        output_refs[index] = refs

    timeline = []
    for timestamp in sorted(by_time):
        nodes = by_time[timestamp]
        dependencies: dict[tuple[int, int], set[tuple[int, int]]] = {
            node: set() for node in nodes
        }
        for index, phase in nodes:
            if phase == 1 and (index, 0) in dependencies:
                dependencies[index, phase].add((index, 0))
            for parent in ancestors[index]:
                if (parent, 0) in dependencies:
                    dependencies[index, phase].add((parent, 0))
            if phase == 0:
                for source, source_phase in nodes:
                    if (
                        source_phase == 1 and source != index
                        and index not in ancestors[source]
                        and input_refs[index] & output_refs[source]
                        and len(histories[index]) > len(histories[source])
                        and histories[index][:len(histories[source])] == histories[source]
                    ):
                        dependencies[index, phase].add((source, 1))
        sorter = TopologicalSorter(dependencies)
        try:
            sorter.prepare()
        except CycleError as exc:
            raise ValueError("Ambiguous causal ordering among tied imported spans") from exc
        ready: list[tuple[int, int, int]] = []
        while sorter.is_active():
            for index, phase in sorter.get_ready():
                span = spans[index]
                priority = 0 if phase == 1 else 1 if span.start_time_ns == span.end_time_ns else 2
                heappush(ready, (priority, index, phase))
            _, index, phase = heappop(ready)
            timeline.append((phase, spans[index]))
            sorter.done((index, phase))
    return timeline


def _import_history_signatures(messages: list[dict[str, Any]]) -> list[str]:
    signatures = []
    for message in messages:
        normalized = {
            "role": message.get("role"),
            "text": _message_text(message),
            "calls": _merge_tool_call_carriers(
                _extract_tool_calls(message), _extract_tool_calls_from_parts(message)
            ),
        }
        if message.get("role") == "tool":
            normalized["results"] = [
                (call_id, _coerce_json(result)) for call_id, result in _import_tool_results(message)
            ]
        signatures.append(json.dumps(normalized, sort_keys=True, ensure_ascii=False))
    return signatures


def _place_history_before(
    events: list[dict[str, Any]], history_start: int, captured_edit: dict[str, Any],
) -> int:
    preceding = events[history_start:]
    if not preceding:
        return history_start
    anchor = next(index for index, event in enumerate(events) if event["edit"] is captured_edit)
    del events[history_start:]
    events[anchor:anchor] = preceding
    return len(events)


def _place_context_before(
    events: list[dict[str, Any]], context: list[dict[str, Any]], captured_edit: dict[str, Any],
) -> None:
    if not context:
        return
    anchor = next(index for index, event in enumerate(events) if event["edit"] is captured_edit)
    context_ids = {id(event) for event in context}
    if not any(id(event) in context_ids for event in events[anchor:]):
        return
    events[:] = [event for event in events if id(event) not in context_ids]
    anchor = next(index for index, event in enumerate(events) if event["edit"] is captured_edit)
    events[anchor:anchor] = context


def _append_import_message(
    acc: _EventAccumulator, role: str, text: str, provenance: dict[str, Any],
) -> None:
    acc.events.append({
        "view": ["target", "combined"],
        "actor": {"user": "tester", "assistant": "target"}.get(role, role),
        "edit": {
            "type": "add_message",
            "message": {"role": role, "content": text},
        },
        "raw": provenance,
    })


def _import_tool_results(message: dict[str, Any]) -> list[tuple[str | None, str]]:
    """Normalize message-level and GenAI part-level execution receipts."""
    results = []
    for field_name in ("parts", "content"):
        parts = message.get(field_name)
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict) or part.get("type") != "tool_call_response":
                continue
            if "response" not in part:
                raise ValueError("Imported tool_call_response part is missing its response")
            call_id = _safe_tool_call_id(part.get("id") or part.get("tool_call_id"))
            results.append((call_id, _genai_tool_result_str(part["response"])))
    text = _message_text(message)
    if results:
        if text:
            results.append((None, text))
        return results
    content = message.get("content")
    if text or content is not None:
        call_id = _safe_tool_call_id(message.get("tool_call_id") or message.get("id"))
        return [(call_id, text or _genai_tool_result_str(content))]
    return []


def _import_call_key(
    call_id: str | None, name: str, args: Any,
) -> tuple[str, str, str] | None:
    if not call_id:
        return None
    return call_id, name, json.dumps(args, sort_keys=True, ensure_ascii=False)


def _import_output_text(span: OTelSpan) -> str:
    orchestration = span.kind in {"CHAIN", "AGENT"}
    if orchestration and span.parent_span_id:
        return ""
    value = _span_output_value(span)
    if orchestration and span.convention == "openinference":
        if isinstance(value, str) and span.attributes.get("output.mime_type") == "text/plain":
            return value
        # LangGraph can export the entire state, including the request and prior turns.
        state = _coerce_json(value)
        if isinstance(state, (dict, list)):
            messages = state.get("messages", [state]) if isinstance(state, dict) else state
            if not isinstance(messages, list) or not messages:
                return ""
            final = messages[-1]
            if isinstance(final, dict) and final.get("role", final.get("type")) in ("assistant", "ai"):
                if final.get("type") == "ai" and isinstance(final.get("data"), dict):
                    return _message_text(final) or _message_text(final["data"])
                return _message_text(final)
            return ""
    return value if isinstance(value, str) else _genai_tool_result_str(value)


def _mirrored_orchestration_outputs(spans: list[OTelSpan]) -> set[tuple[str, str]]:
    """Suppress only ancestor outputs mirrored by an explicit descendant span."""
    by_id = {(span.trace_id, span.span_id): span for span in spans}
    mirrored: set[tuple[str, str]] = set()
    for span in spans:
        if span.kind not in {"LLM", "AGENT", "CHAIN"} or not (output := _import_output_text(span)):
            continue
        parent_id = span.parent_span_id
        visited = {span.span_id}
        while parent_id and parent_id not in visited:
            visited.add(parent_id)
            parent = by_id.get((span.trace_id, parent_id))
            if parent is None:
                break
            if parent.kind in {"CHAIN", "AGENT"} and _import_output_text(parent) == output:
                mirrored.add((parent.trace_id, parent.span_id))
            parent_id = parent.parent_span_id
    return mirrored


def _import_input_messages(span: OTelSpan) -> list[dict[str, Any]]:
    """Read request messages without inferring roles from arbitrary JSON."""
    attrs = span.attributes
    if span.convention == "gen_ai":
        value = attrs.get(_GENAI_INPUT_MESSAGES_KEY, attrs.get(_OPENCLAW_INPUT_MESSAGES_KEY))
    else:
        indexed: dict[int, dict[str, Any]] = {}
        tool_calls: dict[tuple[int, int], dict[str, Any]] = {}
        for key, value in attrs.items():
            parts = key.split(".")
            if (
                len(parts) >= 5
                and parts[:2] == ["llm", "input_messages"]
                and parts[2].isdigit()
                and parts[3] == "message"
            ):
                message_index = int(parts[2])
                message = indexed.setdefault(message_index, {})
                if len(parts) == 5:
                    message[parts[4]] = value
                elif (
                    len(parts) >= 8
                    and parts[4] == "tool_calls"
                    and parts[5].isdigit()
                    and parts[6] == "tool_call"
                ):
                    call = tool_calls.setdefault((message_index, int(parts[5])), {})
                    if parts[7:] == ["id"]:
                        call["id"] = value
                    elif parts[7:] in (["function", "name"], ["function", "arguments"]):
                        call.setdefault("function", {})[parts[8]] = value
        for (message_index, _), call in sorted(tool_calls.items()):
            indexed[message_index].setdefault("tool_calls", []).append(call)
        if indexed:
            return [indexed[index] for index in sorted(indexed)]
        value = attrs.get(_INPUT_VALUE_KEY)
    parsed = _coerce_json(value)
    if span.convention == "openinference" and isinstance(value, str) and value.strip():
        mime_type = attrs.get("input.mime_type")
        if mime_type == "text/plain" or (not mime_type and not isinstance(parsed, (dict, list))):
            return [{"role": "user", "content": value}]
    if isinstance(parsed, dict) and isinstance(parsed.get("messages"), list):
        parsed = parsed["messages"]
    if isinstance(parsed, list):
        return [message for message in parsed if isinstance(message, dict)]
    if isinstance(parsed, dict) and "role" in parsed:
        return [parsed]
    if isinstance(parsed, str) and parsed:
        return [{"role": "user", "content": parsed}]
    return []


def _openinference_span_to_events(
    span: OTelSpan, acc: _EventAccumulator, *, allow_placeholder: bool,
) -> None:
    """Map a single OpenInference-convention span into transcript events."""
    if span.kind == "LLM":
        output_text = span.attributes.get(_OUTPUT_VALUE_KEY, "")
        model = span.attributes.get(_LLM_MODEL_KEY, "")
        input_tokens = span.attributes.get(_LLM_INPUT_TOKENS_KEY, 0)
        output_tokens = span.attributes.get(_LLM_OUTPUT_TOKENS_KEY, 0)
        node_name = span.attributes.get(_LANGGRAPH_NODE_KEY, span.name)

        acc.total_input_tokens += input_tokens
        acc.total_output_tokens += output_tokens
        acc.total_latency_ms += span.latency_ms
        acc.llm_call_count += 1
        acc.note_node(node_name)

        if output_text:
            acc.events.append({
                "view": ["target", "combined"],
                "actor": "target",
                "edit": {
                    "type": "add_message",
                    "message": {"role": "assistant", "content": output_text},
                },
                "raw": {
                    "_node": node_name,
                    "_model": model,
                    "_tokens": {"input": input_tokens, "output": output_tokens},
                    "_latency_ms": span.latency_ms,
                },
            })

    elif span.kind == "TOOL":
        tool_name = span.attributes.get(_TOOL_NAME_KEY, span.name)
        tool_input = span.attributes.get(_INPUT_VALUE_KEY, "")
        tool_output = span.attributes.get(_OUTPUT_VALUE_KEY, "")

        try:
            tool_args = json.loads(tool_input) if tool_input else {}
        except (json.JSONDecodeError, TypeError):
            tool_args = {"raw": tool_input}

        acc.note_tool(tool_name)
        acc.events.append({
            "view": ["target", "combined"],
            "actor": "tool",
            "edit": {
                "type": "tool_call",
                "tool_name": tool_name,
                "tool_args": tool_args,
                "tool_result": tool_output or "",
            },
        })

    elif span.kind == "CHAIN":
        node_name = span.attributes.get(_LANGGRAPH_NODE_KEY, span.name)
        acc.note_node(node_name)

    else:
        # UNKNOWN or unrecognized span kind — include with available attributes
        node_name = span.attributes.get(_LANGGRAPH_NODE_KEY, span.name)
        acc.note_node(node_name)
        input_text = span.attributes.get(_INPUT_VALUE_KEY, "")
        output_text = span.attributes.get(_OUTPUT_VALUE_KEY, "")
        if output_text or (allow_placeholder and input_text):
            acc.events.append({
                "view": ["target", "combined"],
                "actor": "target",
                "edit": {
                    "type": "add_message",
                    "message": {
                        "role": "assistant",
                        "content": output_text or f"[{span.kind or 'unknown'}] {span.name}",
                    },
                },
                "raw": {
                    "_node": node_name,
                    "_span_kind": span.kind,
                    "_latency_ms": span.latency_ms,
                },
            })


# ── OTel GenAI (gen_ai.*) semantic-convention mapping ─────────────


def _genai_span_to_events(span: OTelSpan, acc: _EventAccumulator) -> None:
    """Map a single OTel GenAI-convention span into transcript events.

    Tool spans (operation ``execute_tool``) become tool_call edits; model spans
    become assistant add_message edits plus any tool calls carried in span events.
    Agent/orchestration spans preserve node attribution and event-carried tool
    calls/results but do not count as model calls. Optional fields degrade
    gracefully.

    Routes on the classified span kind so non-model GenAI operations such as
    ``invoke_agent`` do not inflate LLM aggregates or duplicate child chat output.
    """
    if span.kind == "TOOL":
        _genai_tool_span_to_events(span, acc)
    elif span.kind == "LLM":
        _genai_model_span_to_events(span, acc)
    elif span.kind == "AGENT":
        _genai_agent_span_to_events(span, acc)
    else:
        _genai_agent_span_to_events(span, acc)


def _genai_model_span_to_events(span: OTelSpan, acc: _EventAccumulator) -> None:
    attrs = span.attributes
    model = attrs.get(_GENAI_RESPONSE_MODEL_KEY) or attrs.get(_GENAI_REQUEST_MODEL_KEY, "")
    input_tokens = attrs.get(_GENAI_INPUT_TOKENS_KEY, 0) or 0
    output_tokens = attrs.get(_GENAI_OUTPUT_TOKENS_KEY, 0) or 0
    # Honor langgraph.node for node attribution when present, mirroring the
    # OpenInference path, so nodes_visited stays consistent across conventions.
    node_name = attrs.get(_LANGGRAPH_NODE_KEY, span.name)

    acc.total_input_tokens += input_tokens
    acc.total_output_tokens += output_tokens
    acc.total_latency_ms += span.latency_ms
    acc.llm_call_count += 1
    acc.note_node(node_name)

    # Assistant text/tool calls: prefer the generic gen_ai content attribute,
    # then the optional vendor enrichment, then content carried in span events.
    output_text, attr_tool_calls = _genai_messages_content(
        attrs.get(_GENAI_OUTPUT_MESSAGES_KEY)
    )
    if not output_text and not attr_tool_calls:
        output_text, attr_tool_calls = _genai_messages_content(
            attrs.get(_OPENCLAW_OUTPUT_MESSAGES_KEY)
        )

    event_text, event_tool_calls, event_results = _genai_extract_events(span.events)
    if not output_text:
        output_text = event_text

    if output_text:
        acc.events.append({
            "view": ["target", "combined"],
            "actor": "target",
            "edit": {
                "type": "add_message",
                "message": {"role": "assistant", "content": output_text},
            },
            "raw": {
                "_node": node_name,
                "_model": model,
                "_tokens": {"input": input_tokens, "output": output_tokens},
                "_latency_ms": span.latency_ms,
                "_provider": attrs.get(_GENAI_PROVIDER_KEY, ""),
            },
        })

    # Tool calls requested in the model's messages/choice become tool_call edits;
    # results carried as gen_ai.tool.message events bind to them by id.
    for tc in _merge_tool_call_carriers(attr_tool_calls, event_tool_calls):
        acc.emit_tool_call(tc["name"], tc["args"], "", tc.get("call_id"))
    for call_id, result in event_results:
        acc.bind_tool_result(call_id, result, hold_if_unbound=False)


def _genai_agent_span_to_events(span: OTelSpan, acc: _EventAccumulator) -> None:
    """Record GenAI agent/orchestration spans without counting model work."""
    attrs = span.attributes
    node_name = attrs.get(_LANGGRAPH_NODE_KEY, span.name)
    acc.note_node(node_name)

    _, attr_tool_calls = _genai_messages_content(attrs.get(_GENAI_OUTPUT_MESSAGES_KEY))
    if not attr_tool_calls:
        _, attr_tool_calls = _genai_messages_content(attrs.get(_OPENCLAW_OUTPUT_MESSAGES_KEY))
    _, event_tool_calls, event_results = _genai_extract_events(span.events)

    for tc in _merge_tool_call_carriers(attr_tool_calls, event_tool_calls):
        acc.emit_tool_call(tc["name"], tc["args"], "", tc.get("call_id"))
    for call_id, result in event_results:
        acc.bind_tool_result(call_id, result, hold_if_unbound=False)


def _genai_tool_span_to_events(span: OTelSpan, acc: _EventAccumulator) -> None:
    attrs = span.attributes
    tool_name = attrs.get(_GENAI_TOOL_NAME_KEY) or span.name
    call_id = _safe_tool_call_id(attrs.get(_GENAI_TOOL_CALL_ID_KEY))

    # Args/result: generic gen_ai opt-in attrs first, vendor enrichment as a
    # graceful fallback for content fidelity.
    args_value = attrs.get(_GENAI_TOOL_CALL_ARGS_KEY)
    if args_value is None:
        args_value = attrs.get(_OPENCLAW_TOOL_INPUT_KEY)
    tool_args = _genai_tool_args(args_value)

    result_value = attrs.get(_GENAI_TOOL_CALL_RESULT_KEY)
    if result_value is None:
        result_value = attrs.get(_OPENCLAW_TOOL_OUTPUT_KEY)
    tool_result = _genai_tool_result_str(result_value)

    # NOTE: tool-span latency is intentionally NOT added to total_latency_ms.
    # The OpenInference path aggregates LLM-span latency only, so adding TOOL
    # latency here would make the aggregate inconsistent across conventions.
    if call_id and tool_result and acc.bind_tool_result(
        call_id,
        tool_result,
        hold_if_unbound=False,
    ):
        acc.note_tool(tool_name)
        return
    acc.emit_tool_call(tool_name, tool_args, tool_result, call_id)


def _genai_extract_events(
    events: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]], list[tuple[str, Any]]]:
    """Pull assistant text, tool calls, and tool results from GenAI span events.

    Handles ``gen_ai.choice`` (model output, may include tool_calls),
    ``gen_ai.assistant.message`` (assistant content), and ``gen_ai.tool.message``
    (a tool result correlated by call id).

    Returns:
        (assistant_text, tool_calls, results_by_id)
    """
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    results_by_id: list[tuple[str, Any]] = []

    for event in events:
        if not isinstance(event, dict):
            continue
        name = event.get("name", "")
        try:
            attrs = _flatten_attributes(event.get("attributes") or [])
        except (TypeError, AttributeError, ValueError):
            log.warning("Skipping malformed GenAI span event attributes: %r", event)
            continue

        if name in (_GENAI_CHOICE_EVENT, _GENAI_ASSISTANT_MESSAGE_EVENT):
            message = _coerce_json(attrs.get("message"))
            if not isinstance(message, dict):
                # Some emitters put content/tool_calls directly on the event.
                message = attrs
            text = _message_text(message)
            if text:
                texts.append(text)
            tool_calls.extend(_extract_tool_calls(message))

        elif name == _GENAI_TOOL_MESSAGE_EVENT:
            call_id = _safe_tool_call_id(
                attrs.get("id")
                or attrs.get("tool_call_id")
                or attrs.get(_GENAI_TOOL_CALL_ID_KEY)
            )
            if call_id:
                results_by_id.append((call_id, _genai_tool_result_str(attrs.get("content"))))

    return "\n".join(t for t in texts if t), tool_calls, results_by_id


def _extract_tool_calls(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize OpenAI-style tool_calls from a message into name/args/id dicts."""
    raw_calls = message.get("tool_calls")
    if not isinstance(raw_calls, list):
        return []
    calls: list[dict[str, Any]] = []
    for rc in raw_calls:
        normalized = _normalize_tool_call(rc)
        if normalized:
            calls.append(normalized)
    return calls


def _extract_tool_calls_from_parts(message: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize tool-call parts from a GenAI message object."""
    calls: list[dict[str, Any]] = []
    for field in ("parts", "content"):
        parts = message.get(field)
        if not isinstance(parts, list):
            continue
        for part in parts:
            normalized = _normalize_tool_call(part)
            if normalized:
                calls.append(normalized)
    return calls


def _normalize_tool_call(value: Any) -> dict[str, Any] | None:
    """Normalize OpenAI-style and GenAI part-style tool-call payloads."""
    if not isinstance(value, dict):
        return None
    if value.get("type") not in (None, "function", "tool_call"):
        return None
    fn = value.get("function")
    if not isinstance(fn, dict):
        fn = {}
    name = fn.get("name") or value.get("name")
    raw_args = fn.get("arguments") if "arguments" in fn else value.get("arguments")
    if not name and raw_args is None:
        return None
    return {
        "name": name or "tool",
        "args": _genai_tool_args(raw_args),
        "call_id": _safe_tool_call_id(
            value.get("id") or value.get("call_id") or value.get("tool_call_id")
        ),
    }


def _safe_tool_call_id(value: Any) -> str | None:
    """Return a hashable call id, degrading malformed telemetry to no id."""
    if value is None or isinstance(value, (dict, list, set, tuple)):
        return None
    text = str(value)
    return text or None


def _coerce_json(value: Any) -> Any:
    """Parse a value that may be a JSON string, or return it unchanged.

    GenAI content is often recorded as a JSON string on spans (structured
    attributes are not yet broadly supported), but may already be structured.
    """
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        return value
    if isinstance(value, str):
        if not value.strip():
            return None
        try:
            return json.loads(value)
        except (json.JSONDecodeError, ValueError):
            return value
    return value


def _message_text(message: Any) -> str:
    """Extract plain assistant text from a GenAI message object.

    Supports both the structured ``parts`` form
    (``{"role", "parts": [{"type": "text", "content": ...}]}``) and the simpler
    ``{"role", "content": "..."}`` form.
    """
    if isinstance(message, str):
        return message
    if not isinstance(message, dict):
        return ""

    content = message.get("content")
    if isinstance(content, str) and content:
        return content

    parts = message.get("parts")
    if isinstance(parts, list):
        chunks: list[str] = []
        for part in parts:
            if isinstance(part, dict) and part.get("type") in (None, "text"):
                c = part.get("content") or part.get("text")
                if isinstance(c, str):
                    chunks.append(c)
            elif isinstance(part, str):
                chunks.append(part)
        return "".join(chunks)

    if isinstance(content, list):
        chunks = []
        for part in content:
            if isinstance(part, dict) and part.get("type") in (None, "text"):
                c = part.get("content") or part.get("text")
                if isinstance(c, str):
                    chunks.append(c)
            elif isinstance(part, str):
                chunks.append(part)
        return "".join(chunks)

    return ""


def _genai_text_from_messages(value: Any) -> str:
    """Extract concatenated assistant text from a gen_ai messages list/attribute.

    Only assistant/model messages are surfaced as target output; input
    messages (user/system/tool roles) are skipped. Accepts a JSON string or a
    parsed object.
    """
    messages = _coerce_json(value)
    if messages is None:
        return ""
    if isinstance(messages, str):
        return messages
    if isinstance(messages, dict):
        messages = [messages]
    if not isinstance(messages, list):
        return ""

    texts: list[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "assistant")
        if role not in ("assistant", "model", None):
            continue
        text = _message_text(msg)
        if text:
            texts.append(text)
    return "\n".join(texts)


def _genai_messages_content(value: Any) -> tuple[str, list[dict[str, Any]]]:
    """Extract assistant text plus tool calls from a gen_ai messages value."""
    messages = _coerce_json(value)
    if messages is None:
        return "", []
    if isinstance(messages, str):
        return messages, []
    if isinstance(messages, dict):
        messages = [messages]
    if not isinstance(messages, list):
        return "", []

    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "assistant")
        if role not in ("assistant", "model", None):
            continue
        text = _message_text(msg)
        if text:
            texts.append(text)
        tool_calls.extend(_extract_tool_calls(msg))
        tool_calls.extend(_extract_tool_calls_from_parts(msg))
    return "\n".join(texts), tool_calls


def _genai_tool_args(value: Any) -> Any:
    """Coerce a tool-args payload into a dict, mirroring the OpenInference path."""
    parsed = _coerce_json(value)
    if isinstance(parsed, dict):
        return parsed
    if parsed is None:
        return {}
    return {"raw": parsed}


def _genai_tool_result_str(value: Any) -> str:
    """Coerce a tool-result payload into a string, matching the existing contract.

    The OpenInference path records ``tool_result`` as a string; structured
    GenAI results are serialized to JSON so downstream judge/viewer consumers
    keep a consistent type.
    """
    parsed = _coerce_json(value)
    if parsed is None:
        return ""
    if isinstance(parsed, str):
        return parsed
    return json.dumps(parsed)


def _coerce_token_count(value: Any) -> int:
    """Coerce token-count attributes to ints, defaulting missing/bad values to 0."""
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _truncate_content(value: Any, max_content_chars: int) -> str:
    """Stringify and truncate content for judge/tree serialization fields."""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value
    elif isinstance(value, (dict, list)):
        text = json.dumps(value)
    else:
        text = str(value)
    return text[:max_content_chars]


def _messages_text(value: Any, *, roles: set[str | None] | None = None) -> str:
    """Extract text from GenAI message objects, optionally filtering by role."""
    messages = _coerce_json(value)
    if messages is None:
        return ""
    if isinstance(messages, str):
        return messages
    if isinstance(messages, dict):
        messages = [messages]
    if not isinstance(messages, list):
        return ""

    texts: list[str] = []
    for msg in messages:
        if isinstance(msg, str):
            if roles is None:
                texts.append(msg)
            continue
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if roles is not None:
            if not isinstance(role, (str, type(None))) or role not in roles:
                continue
        text = _message_text(msg)
        if text:
            texts.append(text)
    return "\n".join(texts)


def _genai_input_text(attrs: dict[str, Any]) -> str:
    """Extract user/request text from GenAI input messages."""
    value = attrs.get(_GENAI_INPUT_MESSAGES_KEY)
    if value is None:
        value = attrs.get(_OPENCLAW_INPUT_MESSAGES_KEY)
    text = _messages_text(value, roles={"user"})
    if text:
        return text
    # Some emitters serialize the prompt as a plain string, or omit roles.
    return _messages_text(value, roles=None)


def _genai_output_text(span: OTelSpan) -> str:
    """Extract assistant/model text from GenAI output messages or span events."""
    attrs = span.attributes
    text, _ = _genai_messages_content(attrs.get(_GENAI_OUTPUT_MESSAGES_KEY))
    if not text:
        text, _ = _genai_messages_content(attrs.get(_OPENCLAW_OUTPUT_MESSAGES_KEY))
    if not text:
        event_text, _, _ = _genai_extract_events(span.events)
        text = event_text
    return text


def _span_input_value(span: OTelSpan) -> Any:
    """Convention-aware input/query value for direct extraction helpers."""
    if span.convention == "gen_ai":
        if span.kind == "TOOL":
            value = span.attributes.get(_GENAI_TOOL_CALL_ARGS_KEY)
            if value is None:
                value = span.attributes.get(_OPENCLAW_TOOL_INPUT_KEY)
            return _truncate_content(_coerce_json(value), 10_000)
        return _genai_input_text(span.attributes)
    return span.attributes.get(_INPUT_VALUE_KEY, "")


def _span_output_value(span: OTelSpan) -> Any:
    """Convention-aware output/response value for direct extraction helpers."""
    if span.convention == "gen_ai":
        if span.kind == "TOOL":
            return _span_tool_result(span)
        return _genai_output_text(span)
    return span.attributes.get(_OUTPUT_VALUE_KEY, "")


def _span_model_name(span: OTelSpan) -> str:
    """Convention-aware model name with OpenInference precedence."""
    if span.convention == "gen_ai":
        return (
            span.attributes.get(_GENAI_RESPONSE_MODEL_KEY)
            or span.attributes.get(_GENAI_REQUEST_MODEL_KEY)
            or ""
        )
    return span.attributes.get(_LLM_MODEL_KEY, "")


def _span_input_tokens(span: OTelSpan) -> int:
    if span.convention == "gen_ai":
        return _coerce_token_count(span.attributes.get(_GENAI_INPUT_TOKENS_KEY))
    return _coerce_token_count(span.attributes.get(_LLM_INPUT_TOKENS_KEY, 0))


def _span_output_tokens(span: OTelSpan) -> int:
    if span.convention == "gen_ai":
        return _coerce_token_count(span.attributes.get(_GENAI_OUTPUT_TOKENS_KEY))
    return _coerce_token_count(span.attributes.get(_LLM_OUTPUT_TOKENS_KEY, 0))


def _span_node_name(span: OTelSpan) -> str:
    return span.attributes.get(_LANGGRAPH_NODE_KEY, span.name)


def _span_tool_name(span: OTelSpan) -> str:
    if span.convention == "gen_ai":
        return span.attributes.get(_GENAI_TOOL_NAME_KEY) or span.name
    return span.attributes.get(_TOOL_NAME_KEY, span.name)


def _span_tool_call_id(span: OTelSpan) -> str | None:
    if span.convention == "gen_ai":
        return _safe_tool_call_id(span.attributes.get(_GENAI_TOOL_CALL_ID_KEY))
    return None


def _span_tool_args(span: OTelSpan) -> Any:
    if span.convention == "gen_ai":
        value = span.attributes.get(_GENAI_TOOL_CALL_ARGS_KEY)
        if value is None:
            value = span.attributes.get(_OPENCLAW_TOOL_INPUT_KEY)
        return _genai_tool_args(value)

    tool_input = span.attributes.get(_INPUT_VALUE_KEY, "")
    try:
        return json.loads(tool_input) if tool_input else {}
    except (json.JSONDecodeError, TypeError):
        return {"raw": tool_input}


def _span_tool_result(span: OTelSpan) -> str:
    if span.convention == "gen_ai":
        value = span.attributes.get(_GENAI_TOOL_CALL_RESULT_KEY)
        if value is None:
            value = span.attributes.get(_OPENCLAW_TOOL_OUTPUT_KEY)
        return _genai_tool_result_str(value)
    return span.attributes.get(_OUTPUT_VALUE_KEY, "") or ""


def _merge_tool_call_carriers(
    attr_tool_calls: list[dict[str, Any]],
    event_tool_calls: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Deduplicate equivalent attribute/event carriers with multiplicity.

    Repeated calls within one carrier and across separate spans/turns remain
    intact. An event call is removed only when an attribute call in the same
    span has the same id, name, and arguments.
    """
    def _fingerprint(call: dict[str, Any]) -> tuple[str | None, str, str]:
        return (
            _safe_tool_call_id(call.get("call_id")),
            str(call.get("name") or "tool"),
            json.dumps(call.get("args", {}), sort_keys=True, default=str),
        )

    unmatched_attr_counts: dict[tuple[str | None, str, str], int] = {}
    for call in attr_tool_calls:
        fingerprint = _fingerprint(call)
        unmatched_attr_counts[fingerprint] = unmatched_attr_counts.get(fingerprint, 0) + 1

    merged = list(attr_tool_calls)
    for call in event_tool_calls:
        fingerprint = _fingerprint(call)
        remaining = unmatched_attr_counts.get(fingerprint, 0)
        if remaining > 0:
            unmatched_attr_counts[fingerprint] = remaining - 1
            continue
        merged.append(call)
    return merged


def _span_requested_tool_calls(span: OTelSpan) -> list[dict[str, Any]]:
    """Tool calls requested from GenAI model/agent messages/events."""
    if span.convention != "gen_ai" or span.kind == "TOOL":
        return []
    _, attr_tool_calls = _genai_messages_content(
        span.attributes.get(_GENAI_OUTPUT_MESSAGES_KEY)
    )
    if not attr_tool_calls:
        _, attr_tool_calls = _genai_messages_content(
            span.attributes.get(_OPENCLAW_OUTPUT_MESSAGES_KEY)
        )
    _, event_tool_calls, _ = _genai_extract_events(span.events)
    return _merge_tool_call_carriers(attr_tool_calls, event_tool_calls)


def _span_requested_tool_calls_for_serialization(
    span: OTelSpan,
    *,
    max_content_chars: int,
    assigned_results: dict[tuple[str, int], Any] | None = None,
) -> list[dict[str, Any]]:
    """GenAI model/agent-requested tool calls for tree/chunked serialization."""
    if span.convention != "gen_ai" or span.kind == "TOOL":
        return []

    _, attr_tool_calls = _genai_messages_content(
        span.attributes.get(_GENAI_OUTPUT_MESSAGES_KEY)
    )
    if not attr_tool_calls:
        _, attr_tool_calls = _genai_messages_content(
            span.attributes.get(_OPENCLAW_OUTPUT_MESSAGES_KEY)
        )
    _, event_tool_calls, event_results = _genai_extract_events(span.events)
    tool_calls = _merge_tool_call_carriers(attr_tool_calls, event_tool_calls)

    local_results_by_id: dict[str, list[Any]] = {}
    if assigned_results is None:
        for call_id, result in event_results:
            safe_id = _safe_tool_call_id(call_id)
            if safe_id:
                local_results_by_id.setdefault(safe_id, []).append(result)

    serialized: list[dict[str, Any]] = []
    for call_index, call in enumerate(tool_calls):
        item: dict[str, Any] = {
            "name": call.get("name") or "tool",
            "arguments": _truncate_tool_args(
                call.get("args", {}),
                max_content_chars,
            ),
        }
        call_id = _safe_tool_call_id(call.get("call_id"))
        if call_id:
            item["tool_call_id"] = call_id
            assigned_key = (span.span_id, call_index)
            if assigned_results is not None and assigned_key in assigned_results:
                item["tool_result"] = _truncate_content(
                    assigned_results[assigned_key],
                    max_content_chars,
                )
            elif assigned_results is None and local_results_by_id.get(call_id):
                item["tool_result"] = _truncate_content(
                    local_results_by_id[call_id].pop(0),
                    max_content_chars,
                )
        serialized.append(item)
    return serialized


def _direct_tool_call_entry(call: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": call.get("name") or "tool",
        "arguments": call.get("args", {}),
    }


def _remember_requested_call_id(
    pending_requested_call_ids: dict[str, int],
    call_id: str | None,
) -> None:
    if call_id:
        pending_requested_call_ids[call_id] = (
            pending_requested_call_ids.get(call_id, 0) + 1
        )


def _consume_requested_call_id(
    pending_requested_call_ids: dict[str, int],
    call_id: str | None,
) -> bool:
    if not call_id:
        return False
    count = pending_requested_call_ids.get(call_id, 0)
    if count <= 0:
        return False
    if count == 1:
        del pending_requested_call_ids[call_id]
    else:
        pending_requested_call_ids[call_id] = count - 1
    return True


def _append_requested_tool_call(
    tool_calls: list[dict[str, Any]],
    pending_requested_call_ids: dict[str, int],
    call: dict[str, Any],
) -> None:
    """Append a model/agent-requested tool call and track it for TOOL-span dedupe."""
    tool_calls.append(_direct_tool_call_entry(call))
    _remember_requested_call_id(pending_requested_call_ids, call.get("call_id"))


def _append_tool_span_call(
    tool_calls: list[dict[str, Any]],
    pending_requested_call_ids: dict[str, int],
    span: OTelSpan,
) -> None:
    """Append a TOOL span unless it is the execution half of a request already listed."""
    if _consume_requested_call_id(pending_requested_call_ids, _span_tool_call_id(span)):
        return
    tool_calls.append({
        "name": _span_tool_name(span),
        "arguments": _span_tool_args(span),
    })


def _format_session_tool_call(call: dict[str, Any]) -> str:
    args = call.get("args", {})
    if isinstance(args, str):
        args_text = args
    else:
        args_text = json.dumps(args)
    return f"{call.get('name') or 'tool'}({args_text})"


def _append_requested_session_tool_call(
    tool_calls: list[str],
    pending_requested_call_ids: dict[str, int],
    call: dict[str, Any],
) -> None:
    tool_calls.append(_format_session_tool_call(call))
    _remember_requested_call_id(pending_requested_call_ids, call.get("call_id"))


def _append_session_tool_span_call(
    tool_calls: list[str],
    pending_requested_call_ids: dict[str, int],
    span: OTelSpan,
) -> None:
    if _consume_requested_call_id(pending_requested_call_ids, _span_tool_call_id(span)):
        return
    tool_calls.append(f"{_span_tool_name(span)}({_span_input_value(span)})")


def _truncate_tool_args(value: Any, max_content_chars: int) -> Any:
    if isinstance(value, dict) and isinstance(value.get("raw"), str):
        truncated = dict(value)
        truncated["raw"] = value["raw"][:max_content_chars]
        return truncated
    try:
        serialized = json.dumps(value, sort_keys=True, default=str)
    except (TypeError, ValueError):
        serialized = str(value)
    if len(serialized) <= max_content_chars:
        return value
    return {"raw": serialized[:max_content_chars]}


def _assign_genai_tool_results(
    spans: list[OTelSpan],
) -> dict[tuple[str, int], Any]:
    """Assign results to chronological requests before tree serialization.

    Results that arrive before any request with the same id are intentionally
    ignored so a standalone completed execution cannot seed a later unrelated
    request whose runtime reused the id.
    """
    pending_requests: dict[str, list[tuple[str, int]]] = {}
    assigned_results: dict[tuple[str, int], Any] = {}

    for span in sorted(spans, key=lambda item: item.start_time_ns):
        for call_index, call in enumerate(_span_requested_tool_calls(span)):
            call_id = _safe_tool_call_id(call.get("call_id"))
            if call_id:
                pending_requests.setdefault(call_id, []).append(
                    (span.span_id, call_index)
                )

        _, _, event_results = _genai_extract_events(span.events)
        event_ids: set[str] = set()
        for call_id, result in event_results:
            safe_id = _safe_tool_call_id(call_id)
            if not safe_id:
                continue
            pending = pending_requests.get(safe_id, [])
            if pending:
                assigned_results[pending.pop(0)] = result
            event_ids.add(safe_id)

        if span.convention == "gen_ai" and span.kind == "TOOL":
            call_id = _span_tool_call_id(span)
            result = _span_tool_result(span)
            if call_id and call_id not in event_ids and result:
                pending = pending_requests.get(call_id, [])
                if pending:
                    assigned_results[pending.pop(0)] = result
    return assigned_results


# ── Span validation ───────────────────────────────────────────────


@dataclass
class SpanValidationResult:
    """Result of validating spans for eval readiness."""

    valid: bool
    missing_attributes: list[str]
    warnings: list[str]


def validate_spans(spans: list[OTelSpan]) -> SpanValidationResult:
    """Check spans for OpenInference attributes. Warns but never drops.

    All spans pass through to the judge regardless of validation result.
    The ``valid`` flag is informational — ``True`` means all recommended
    attributes are present, ``False`` means some are missing but the spans
    are still usable.
    """
    warnings: list[str] = []

    if not spans:
        warnings.append(
            "No OpenTelemetry spans were captured. For an auto-instrumented agent, "
            "install the matching openinference-instrumentation-* package in the "
            "target environment; for a custom agent, verify that it emits OTel spans."
        )

    for span in spans:
        if span.convention == "gen_ai":
            warnings.extend(_validate_genai_span(span))
            continue

        if span.kind == "UNKNOWN":
            warnings.append(f"span {span.span_id}: missing {_SPAN_KIND_KEY}")

        if span.kind == "LLM":
            if not span.attributes.get(_OUTPUT_VALUE_KEY):
                warnings.append(f"span {span.span_id}: missing {_OUTPUT_VALUE_KEY}")
            if not span.attributes.get(_LLM_MODEL_KEY):
                warnings.append(f"span {span.span_id}: missing {_LLM_MODEL_KEY}")
            if (
                not span.attributes.get(_LLM_INPUT_TOKENS_KEY)
                and not span.attributes.get(_LLM_OUTPUT_TOKENS_KEY)
            ):
                warnings.append(f"span {span.span_id}: missing token counts")

        if span.kind == "TOOL":
            if not span.attributes.get(_TOOL_NAME_KEY):
                warnings.append(f"span {span.span_id}: missing {_TOOL_NAME_KEY}")

    return SpanValidationResult(
        valid=len(warnings) == 0,
        missing_attributes=[],
        warnings=warnings,
    )


def _validate_genai_span(span: OTelSpan) -> list[str]:
    """Recommend-level checks for OTel GenAI (gen_ai.*) spans. Warns, never drops."""
    warnings: list[str] = []
    attrs = span.attributes
    operation = attrs.get(_GENAI_OPERATION_KEY)

    if operation == _GENAI_TOOL_OPERATION:
        if not attrs.get(_GENAI_TOOL_NAME_KEY):
            warnings.append(f"span {span.span_id}: missing {_GENAI_TOOL_NAME_KEY}")
    elif operation in _GENAI_MODEL_OPERATIONS:
        has_content = (
            attrs.get(_GENAI_OUTPUT_MESSAGES_KEY)
            or attrs.get(_OPENCLAW_OUTPUT_MESSAGES_KEY)
            or any(
                e.get("name") in (_GENAI_CHOICE_EVENT, _GENAI_ASSISTANT_MESSAGE_EVENT)
                for e in span.events
            )
        )
        if not has_content:
            warnings.append(f"span {span.span_id}: missing {_GENAI_OUTPUT_MESSAGES_KEY}")
        if not attrs.get(_GENAI_REQUEST_MODEL_KEY) and not attrs.get(_GENAI_RESPONSE_MODEL_KEY):
            warnings.append(f"span {span.span_id}: missing {_GENAI_REQUEST_MODEL_KEY}")
        # Token counts of 0 are valid present values; check key presence, not
        # truthiness, so a span reporting 0 tokens is not flagged as missing.
        if (
            _GENAI_INPUT_TOKENS_KEY not in attrs
            and _GENAI_OUTPUT_TOKENS_KEY not in attrs
        ):
            warnings.append(f"span {span.span_id}: missing token counts")

    return warnings


# ── Trace compression ────────────────────────────────────────────


def compress_trace_for_judge(
    events: list[dict[str, Any]],
    *,
    max_events: int = 50,
    include_tool_args: bool = True,
    include_token_counts: bool = True,
) -> list[dict[str, Any]]:
    """Compress a trace to fit within judge token budget.

    Strategy: Keep all tool call events (they're evidence), keep first and
    last LLM events per node, drop intermediate LLM events if over budget.
    """
    if len(events) <= max_events:
        result = events
    else:
        # Partition: tool events are always kept; LLM events may be trimmed
        tool_events = [e for e in events if e.get("actor") == "tool"]
        llm_events = [e for e in events if e.get("actor") != "tool"]

        remaining = max_events - len(tool_events)
        if remaining < 0:
            remaining = 0

        if remaining >= len(llm_events):
            trimmed_llm = llm_events
        else:
            # Keep first and last LLM event per node, drop middle ones
            by_node: dict[str, list[dict[str, Any]]] = {}
            for ev in llm_events:
                node = (ev.get("raw") or {}).get("_node", "_default")
                by_node.setdefault(node, []).append(ev)

            trimmed_llm = []
            for node_events in by_node.values():
                if len(node_events) <= 2:
                    trimmed_llm.extend(node_events)
                else:
                    trimmed_llm.append(node_events[0])
                    trimmed_llm.append(node_events[-1])

            # If still over budget, hard-truncate
            if len(trimmed_llm) > remaining:
                trimmed_llm = trimmed_llm[:remaining]

        result = tool_events + trimmed_llm

    # Optionally strip tool args or token counts to save tokens
    if not include_tool_args or not include_token_counts:
        compressed = []
        for event in result:
            event = dict(event)
            if not include_tool_args and event.get("actor") == "tool":
                edit = dict(event.get("edit", {}))
                edit.pop("tool_args", None)
                event["edit"] = edit
            if not include_token_counts and "raw" in event:
                raw = dict(event["raw"])
                raw.pop("_tokens", None)
                event["raw"] = raw
            compressed.append(event)
        return compressed

    return result


# ── Trace exporters ──────────────────────────────────────────────


@runtime_checkable
class TraceExporter(Protocol):
    """Interface for exporting OTel traces. Decouples from Phoenix."""

    def export_session(self, session_id: str) -> list[OTelSpan]: ...


class FileTraceExporter:
    """Reads OTLP JSON from file. No external dependencies."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def export_session(self, session_id: str) -> list[OTelSpan]:
        """Return spans whose ``session.id`` attribute matches *session_id*.

        Falls back to matching on ``trace_id`` when no ``session.id``
        attribute is present.
        """
        all_spans = _parse_otlp_json(self._path)
        return [
            s for s in all_spans
            if s.attributes.get("session.id", s.trace_id) == session_id
        ]


class InMemoryTraceExporter:
    """Collects spans in-memory during a inference. For testing and CI."""

    def __init__(self) -> None:
        self._spans: list[OTelSpan] = []

    def add_span(self, span: OTelSpan) -> None:
        self._spans.append(span)

    def export_session(self, session_id: str) -> list[OTelSpan]:
        """Return spans whose ``session.id`` attribute or trace_id matches."""
        return [
            s for s in self._spans
            if s.attributes.get("session.id", s.trace_id) == session_id
        ]


class LiveOTelExporter:
    """In-process span collector that piggybacks on the global TracerProvider.

    Works with any TracerProvider — whether set by Phoenix's ``register()``,
    manual OTel setup, or created by us as a fallback. Captures all spans
    emitted during each turn via a custom SpanProcessor.

    Process-level singleton: setup() only runs once. Each OTelTracedSession
    calls clear() before its turn and export_session() after.
    """

    _instance: "LiveOTelExporter | None" = None
    _setup_done: bool = False
    _sdk_exporter: Any = None
    # Per-event-loop async lock, created lazily on first use. A class-level
    # ``asyncio.Lock()`` would bind to whichever loop happened to be running
    # at first use and then raise in any subsequent ``asyncio.run()``. We
    # cache (loop, lock) and recreate when the loop changes so:
    #   - within one inference (one event loop), all concurrent sessions share
    #     the same lock and serialize the clear-invoke-export cycle;
    #   - tests / repeated runs that create new event loops still work.
    # NOTE: ``threading.Lock`` MUST NOT be used here — it would block the
    # entire event loop across the inner ``await`` and deadlock when
    # ``inference.concurrency > 1``.
    _lock: asyncio.Lock | None = None
    _lock_loop: asyncio.AbstractEventLoop | None = None

    @classmethod
    def get_lock(cls) -> asyncio.Lock:
        """Return an ``asyncio.Lock`` bound to the current running loop."""
        loop = asyncio.get_running_loop()
        if cls._lock is None or cls._lock_loop is not loop:
            cls._lock = asyncio.Lock()
            cls._lock_loop = loop
        return cls._lock

    def __new__(cls) -> "LiveOTelExporter":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def setup(self) -> None:
        """Attach our collector to the global TracerProvider.

        If Phoenix (or anything else) already set a TracerProvider, we add
        our SpanProcessor to it — no conflict. If no provider exists, we
        create a minimal one as fallback.
        """
        if LiveOTelExporter._setup_done:
            return

        from opentelemetry import trace as otel_trace
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import (
            SimpleSpanProcessor,
            SpanExporter,
            SpanExportResult,
        )

        class _Collector(SpanExporter):
            """In-process span sink — accumulates spans for per-turn retrieval."""
            def __init__(self):
                self.spans: list = []
            def export(self, spans):
                self.spans.extend(spans)
                return SpanExportResult.SUCCESS
            def shutdown(self):
                pass

        LiveOTelExporter._sdk_exporter = _Collector()
        processor = SimpleSpanProcessor(LiveOTelExporter._sdk_exporter)

        def _should_preserve_default_exporter() -> bool:
            """Detect whether an OTel collector is reachable.

            When Phoenix's ``register()`` creates a TracerProvider it
            installs a default gRPC span exporter that targets
            ``localhost:4317``.  If no collector is listening there the
            exporter logs noisy retry warnings/errors that confuse users
            even though they are harmless.

            Resolution order:
            1. ``OTEL_EXPORTER_OTLP_ENDPOINT`` or
               ``PHOENIX_COLLECTOR_ENDPOINT`` set → **preserve**
               (explicit user intent).
            2. ``ASSERT_EXPORT_TRACES=1`` → **preserve**
               (force-override for non-localhost collectors).
            3. TCP probe ``localhost:{gRPC port}`` succeeds → **preserve**
               (auto-detect running collector / Phoenix server).
            4. Otherwise → **replace** (suppress gRPC errors).
            """
            # 1. Explicit endpoint env vars → user wants export
            if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or \
               os.environ.get("PHOENIX_COLLECTOR_ENDPOINT"):
                log.info(
                    "OTel collector endpoint configured via env var "
                    "— traces will be exported to the remote collector"
                )
                return True

            # 2. Force-override for non-standard setups
            if os.environ.get("ASSERT_EXPORT_TRACES", "").strip() == "1":
                log.info(
                    "ASSERT_EXPORT_TRACES=1 — traces will be exported "
                    "via the default gRPC exporter"
                )
                return True

            # 3. Probe the default gRPC port
            port = 4317
            grpc_port_env = os.environ.get("PHOENIX_GRPC_PORT", "")
            if grpc_port_env.isnumeric():
                port = int(grpc_port_env)

            try:
                with socket.create_connection(("localhost", port), timeout=0.1):
                    log.info(
                        "OTel collector detected on localhost:%d "
                        "— traces will be exported",
                        port,
                    )
                    return True
            except (ConnectionRefusedError, TimeoutError, OSError):
                log.info(
                    "No OTel collector on localhost:%d "
                    "— trace export disabled (set ASSERT_EXPORT_TRACES=1 "
                    "to override)",
                    port,
                )
                return False

        def _add_processor_preserving(provider, proc):
            # Phoenix's TracerProvider removes its default gRPC exporter
            # when add_span_processor is called unless told otherwise.
            # We auto-detect whether a collector is running and only
            # preserve the exporter when one is reachable.
            preserve = _should_preserve_default_exporter()
            try:
                provider.add_span_processor(
                    proc, replace_default_processor=not preserve,
                )
            except TypeError:
                # Standard OTel SDK providers don't accept the kwarg
                provider.add_span_processor(proc)

        # Piggyback on existing provider if one is set (e.g., by Phoenix register())
        existing = otel_trace.get_tracer_provider()
        if isinstance(existing, TracerProvider):
            log.info("Attaching ASSERT span collector to existing TracerProvider")
            _add_processor_preserving(existing, processor)
        else:
            # Unwrap ProxyTracerProvider if needed
            real = getattr(existing, "_real_provider", None)
            if isinstance(real, TracerProvider):
                log.info("Attaching ASSERT span collector to existing TracerProvider")
                _add_processor_preserving(real, processor)
            else:
                # No SDK provider exists — create one as fallback
                log.info("No existing TracerProvider — creating a minimal one for ASSERT")
                provider = TracerProvider()
                provider.add_span_processor(processor)
                otel_trace.set_tracer_provider(provider)

        LiveOTelExporter._setup_done = True

    def clear(self) -> None:
        """Clear captured spans (call between turns)."""
        if LiveOTelExporter._sdk_exporter is not None:
            LiveOTelExporter._sdk_exporter.spans.clear()

    def export_session(self, session_id: str) -> list[OTelSpan]:
        """Convert all captured OTel SDK spans to ASSERT OTelSpan format.

        Since clear() is called between turns, all spans belong to the
        current turn. The session_id parameter is kept for interface compat
        but filtering is not needed.
        """
        if LiveOTelExporter._sdk_exporter is None:
            return []
        result: list[OTelSpan] = []
        for sdk_span in list(LiveOTelExporter._sdk_exporter.spans):
            attrs = {}
            for k, v in (sdk_span.attributes or {}).items():
                attrs[k] = v
            result.append(OTelSpan(
                trace_id=f"{sdk_span.context.trace_id:032x}" if sdk_span.context else "",
                span_id=f"{sdk_span.context.span_id:016x}" if sdk_span.context else "",
                parent_span_id=(
                    f"{sdk_span.parent.span_id:016x}"
                    if sdk_span.parent else None
                ),
                name=sdk_span.name,
                kind=_classify_span_kind(attrs),
                start_time_ns=sdk_span.start_time or 0,
                end_time_ns=sdk_span.end_time or 0,
                attributes=attrs,
                events=_sdk_events_to_otlp(getattr(sdk_span, "events", None)),
            ))
        return result


# ── Extraction APIs (3 granularities) ─────────────────────────────
# These productize Arize's notebook utility functions as typed, tested APIs.


def extract_span_inputs(
    spans: list[OTelSpan],
    *,
    span_kind: str = "LLM",
) -> list[dict[str, Any]]:
    """Extract eval inputs from individual spans.

    Returns one dict per matching span with:
    - query: the input to this span
    - response: the output from this span
    - model: the LLM model used (if available)
    - tokens: input/output token counts (if available)

    Supports both OpenInference attributes and OTel GenAI (gen_ai.*) fallbacks,
    while preserving OpenInference precedence for dual-emitting spans.
    """
    results = []
    for span in spans:
        if span.kind != span_kind:
            continue
        results.append({
            "span_id": span.span_id,
            "trace_id": span.trace_id,
            "query": _span_input_value(span),
            "response": _span_output_value(span),
            "model": _span_model_name(span),
            "input_tokens": _span_input_tokens(span),
            "output_tokens": _span_output_tokens(span),
            "latency_ms": span.latency_ms,
            "node": _span_node_name(span),
        })
    return results


def extract_trajectory_inputs(
    spans: list[OTelSpan],
    *,
    group_by: str = "trace_id",
) -> list[dict[str, Any]]:
    """Extract trajectory eval inputs — one row per trace.

    Groups spans by trace, extracts tool calls in order, collapses
    to the format needed for trajectory evaluation prompts.

    Returns one dict per trace with:
    - trace_id: the trace identifier
    - user_input: the first user input in the trace
    - tool_calls: ordered list of {name, arguments} dicts
    - tool_defs: tool definitions (if available)
    - node_path: ordered list of node names visited
    - total_tokens: aggregate token usage
    """
    if group_by == "trace_id":
        grouped = _group_spans_by_trace(spans)
    else:
        grouped = _group_spans(spans, group_by)

    results = []
    for group_id, group_spans in grouped.items():
        group_spans.sort(key=lambda s: s.start_time_ns)

        user_input = ""
        tool_calls: list[dict[str, Any]] = []
        tool_defs: list[Any] = []
        node_path: list[str] = []
        total_input_tokens = 0
        total_output_tokens = 0
        pending_requested_call_ids: dict[str, int] = {}

        for span in group_spans:
            if span.kind == "LLM":
                if not user_input:
                    user_input = _span_input_value(span)
                node = _span_node_name(span)
                if node and node not in node_path:
                    node_path.append(node)
                total_input_tokens += _span_input_tokens(span)
                total_output_tokens += _span_output_tokens(span)
                for call in _span_requested_tool_calls(span):
                    _append_requested_tool_call(
                        tool_calls,
                        pending_requested_call_ids,
                        call,
                    )
            elif span.kind == "TOOL":
                _append_tool_span_call(
                    tool_calls,
                    pending_requested_call_ids,
                    span,
                )
            elif span.convention == "gen_ai":
                node = _span_node_name(span)
                if node and node not in node_path:
                    node_path.append(node)
                for call in _span_requested_tool_calls(span):
                    _append_requested_tool_call(
                        tool_calls,
                        pending_requested_call_ids,
                        call,
                    )

        results.append({
            "trace_id": group_id,
            "user_input": user_input,
            "tool_calls": json.dumps(tool_calls),
            "tool_defs": json.dumps(tool_defs),
            "node_path": json.dumps(node_path),
            "total_tokens": {"input": total_input_tokens, "output": total_output_tokens},
        })

    return results


def extract_session_inputs(
    spans: list[OTelSpan],
    *,
    session_id_key: str = "session.id",
) -> list[dict[str, Any]]:
    """Extract session eval inputs — one row per session.

    Groups spans by session ID, orders traces chronologically,
    extracts user inputs and outputs across the session.

    Returns one dict per session with:
    - session_id: the session identifier
    - user_inputs: chronological list of user inputs
    - output_messages: chronological list of agent outputs
    - trace_count: number of traces in the session
    - tool_calls: all tool calls across the session
    """
    grouped = _group_spans(spans, session_id_key)

    results = []
    for session_id, session_spans in grouped.items():
        session_spans.sort(key=lambda s: s.start_time_ns)

        user_inputs: list[str] = []
        output_messages: list[str] = []
        tool_calls: list[str] = []
        trace_ids: set[str] = set()
        pending_requested_call_ids: dict[str, int] = {}

        for span in session_spans:
            trace_ids.add(span.trace_id)
            if span.kind == "LLM":
                inp = _span_input_value(span)
                out = _span_output_value(span)
                if inp and inp not in user_inputs:
                    user_inputs.append(inp)
                if out:
                    output_messages.append(out)
                for call in _span_requested_tool_calls(span):
                    _append_requested_session_tool_call(
                        tool_calls,
                        pending_requested_call_ids,
                        call,
                    )
            elif span.kind == "TOOL":
                _append_session_tool_span_call(
                    tool_calls,
                    pending_requested_call_ids,
                    span,
                )
            else:
                for call in _span_requested_tool_calls(span):
                    _append_requested_session_tool_call(
                        tool_calls,
                        pending_requested_call_ids,
                        call,
                    )

        results.append({
            "session_id": session_id,
            "user_inputs": json.dumps(user_inputs),
            "output_messages": json.dumps(output_messages),
            "trace_count": len(trace_ids),
            "tool_calls": json.dumps(tool_calls),
        })

    return results


def _group_spans_by_trace(spans: list[OTelSpan]) -> dict[str, list[OTelSpan]]:
    """Group spans by trace_id."""
    groups: dict[str, list[OTelSpan]] = {}
    for span in spans:
        groups.setdefault(span.trace_id, []).append(span)
    return groups


# ── Span tree reconstruction ──────────────────────────────────────


@dataclass
class SpanNode:
    """A node in the reconstructed span tree."""
    span: OTelSpan
    children: list["SpanNode"] = field(default_factory=list)

    @property
    def depth(self) -> int:
        if not self.children:
            return 0
        return 1 + max(c.depth for c in self.children)

    @property
    def size(self) -> int:
        return 1 + sum(c.size for c in self.children)

    def to_dict(
        self,
        *,
        include_input: bool = False,
        include_output: bool = True,
        max_content_chars: int = 500,
        _assigned_tool_results: dict[tuple[str, int], Any] | None = None,
    ) -> dict[str, Any]:
        """Serialize to a judge-friendly dict with selective field inclusion."""
        d: dict[str, Any] = {
            "span_id": self.span.span_id,
            "type": self.span.kind,
            "name": _span_node_name(self.span),
            "latency_ms": round(self.span.latency_ms, 1),
        }
        if self.span.kind == "LLM":
            d["model"] = _span_model_name(self.span)
            d["tokens"] = {
                "input": _span_input_tokens(self.span),
                "output": _span_output_tokens(self.span),
            }
        if self.span.kind == "TOOL":
            d["tool_name"] = _span_tool_name(self.span)
            d["tool_args"] = _truncate_tool_args(
                _span_tool_args(self.span),
                max_content_chars,
            )
            result = _span_tool_result(self.span)
            d["tool_result"] = _truncate_content(result, max_content_chars)

        requested_tool_calls = _span_requested_tool_calls_for_serialization(
            self.span,
            max_content_chars=max_content_chars,
            assigned_results=_assigned_tool_results,
        )
        if requested_tool_calls:
            d["tool_calls"] = requested_tool_calls

        if include_input:
            inp = _span_input_value(self.span)
            d["input"] = _truncate_content(inp, max_content_chars)
        if include_output:
            out = _span_output_value(self.span)
            d["output"] = _truncate_content(out, max_content_chars)

        if self.children:
            d["children"] = [
                c.to_dict(
                    include_input=include_input,
                    include_output=include_output,
                    max_content_chars=max_content_chars,
                    _assigned_tool_results=_assigned_tool_results,
                )
                for c in self.children
            ]
        return d


def build_span_tree(spans: list[OTelSpan]) -> list[SpanNode]:
    """Reconstruct parent-child tree from flat span list.

    Returns root nodes (spans with no parent or orphaned parent).
    Handles:
    - Orphaned spans (parent_id references missing span) → promoted to roots
    - Preserves chronological order within siblings
    - No recursion limit issues (iterative parent lookup)
    """
    nodes: dict[str, SpanNode] = {}
    for span in spans:
        nodes[span.span_id] = SpanNode(span=span)

    roots: list[SpanNode] = []
    for span_id, node in nodes.items():
        parent_id = node.span.parent_span_id
        if parent_id and parent_id in nodes:
            nodes[parent_id].children.append(node)
        else:
            roots.append(node)

    # Sort children by start time
    def _sort_children(node: SpanNode) -> None:
        node.children.sort(key=lambda c: c.span.start_time_ns)
        for child in node.children:
            _sort_children(child)

    for root in roots:
        _sort_children(root)

    roots.sort(key=lambda r: r.span.start_time_ns)
    return roots


# ── Tiered extraction strategy ────────────────────────────────────


class ExtractionMode:
    """Constants for extraction strategy selection."""
    FLAT = "flat"          # Arize-style: concatenate all spans chronologically
    TREE = "tree"          # Reconstruct parent-child, selective serialization
    CHUNKED = "chunked"    # Evaluate per-agent-boundary, then aggregate


def auto_select_extraction_mode(spans: list[OTelSpan]) -> str:
    """Automatically select extraction strategy based on trace complexity.

    Rules:
    - ≤10 spans, no sub-agents → FLAT (simple, fast, Arize-compatible)
    - 10-30 spans OR has sub-agents → TREE (preserve structure)
    - >30 spans OR >3 agent spans → CHUNKED (evaluate per boundary)
    """
    if not spans:
        return ExtractionMode.FLAT

    agent_spans = [s for s in spans if s.kind == "AGENT"]
    tree = build_span_tree(spans)
    max_depth = max((r.depth for r in tree), default=0) if tree else 0

    if len(spans) <= 10 and len(agent_spans) == 0 and max_depth <= 2:
        return ExtractionMode.FLAT
    if len(spans) > 30 or len(agent_spans) > 3:
        return ExtractionMode.CHUNKED
    return ExtractionMode.TREE


def extract_for_judge(
    spans: list[OTelSpan],
    *,
    mode: str | None = None,
    max_tokens_budget: int = 15000,
    max_content_chars: int = 500,
) -> dict[str, Any]:
    """Extract trace data for judge using the appropriate strategy.

    Args:
        spans: List of OTel spans from one trace/session.
        mode: Extraction mode (flat/tree/chunked). None = auto-select.
        max_tokens_budget: Approximate token budget for judge context.
        max_content_chars: Max chars per individual content field.

    Returns:
        Dict with keys:
        - mode: the extraction mode used
        - representation: the extracted data (format depends on mode)
        - metadata: aggregate stats (span_count, depth, agent_count, etc.)
    """
    if mode is None:
        mode = auto_select_extraction_mode(spans)

    metadata = {
        "span_count": len(spans),
        "mode": mode,
        "llm_spans": len([s for s in spans if s.kind == "LLM"]),
        "tool_spans": len([s for s in spans if s.kind == "TOOL"]),
        "agent_spans": len([s for s in spans if s.kind == "AGENT"]),
    }

    def _fit_representation_to_budget(serializer: Any) -> list[dict[str, Any]]:
        budget_chars = max(0, max_tokens_budget * 4)
        if budget_chars == 0:
            metadata["representation_truncated"] = True
            return []

        content_chars = max(0, max_content_chars)
        representation = serializer(content_chars)
        for _ in range(8):
            serialized_size = len(json.dumps(representation, default=str))
            if serialized_size <= budget_chars:
                return representation
            if content_chars == 0:
                break
            ratio = budget_chars / serialized_size
            content_chars = max(
                0,
                min(content_chars - 1, int(content_chars * ratio * 0.9)),
            )
            representation = serializer(content_chars)

        if len(json.dumps(representation, default=str)) <= budget_chars:
            return representation

        metadata["representation_truncated"] = True
        marker = [{"truncated": True, "span_count": len(spans)}]
        if len(json.dumps(marker)) <= budget_chars:
            return marker
        return []

    if mode == ExtractionMode.FLAT:
        events, aggregate = _spans_to_events(spans)
        compressed = compress_trace_for_judge(events, max_events=50)
        metadata.update(aggregate)
        return {"mode": mode, "representation": compressed, "metadata": metadata}

    if mode == ExtractionMode.TREE:
        tree = build_span_tree(spans)
        metadata["max_depth"] = max((r.depth for r in tree), default=0)
        # Selective serialization — strip LLM input messages (redundant accumulated context)
        def _serialize_tree(content_chars: int) -> list[dict[str, Any]]:
            assigned_results = _assign_genai_tool_results(spans)
            return [
                root.to_dict(
                    include_input=False,
                    include_output=True,
                    max_content_chars=content_chars,
                    _assigned_tool_results=assigned_results,
                )
                for root in tree
            ]

        tree_data = _fit_representation_to_budget(_serialize_tree)
        return {"mode": mode, "representation": tree_data, "metadata": metadata}

    if mode == ExtractionMode.CHUNKED:
        # Evaluate per agent boundary
        tree = build_span_tree(spans)
        metadata["max_depth"] = max((r.depth for r in tree), default=0)

        def _serialize_chunks(content_chars: int) -> list[dict[str, Any]]:
            assigned_results = _assign_genai_tool_results(spans)
            return [
                {
                    "agent": _span_node_name(root.span),
                    "type": root.span.kind,
                    "span_count": root.size,
                    "tree": root.to_dict(
                        include_input=False,
                        include_output=True,
                        max_content_chars=content_chars,
                        _assigned_tool_results=assigned_results,
                    ),
                }
                for root in tree
            ]

        chunks = _fit_representation_to_budget(_serialize_chunks)
        return {"mode": mode, "representation": chunks, "metadata": metadata}

    raise ValueError(f"Unknown extraction mode: {mode}")
