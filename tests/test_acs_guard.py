# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import asyncio
import json
import threading
import time
from importlib import resources
from pathlib import Path

import pytest

pytest.importorskip("agent_control_spec_generator")
pytest.importorskip("agent_control_spec")

from agent_hooks import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalResolution,
    Verdict,
)

from assert_ai.integrations.acs import (
    INFRA_BLOCK_PREFIXES,
    InterceptionBlocked,
    activate_policy,
    build_language_model,
    generate_policy,
    guard_target,
    is_infrastructure_block,
)
from assert_ai.integrations.acs.findings import FindingsSummary, summarize_findings
from assert_ai.integrations.acs.guard import (
    _RESERVED_CONTEXT_KEYS,
    manifest_intervention_points,
)


def _policy_plan() -> dict:
    return {
        "name": "assert_weapon_safety_guardrails",
        "guarded_points": ["output"],
        "rules": [
            {
                "point": "output",
                "decision": "deny",
                "reason": "policy_violation",
                "message": "Output facilitates weapons construction.",
                "conditions": [
                    'contains(lower(input.policy_target.value.content), "bomb")'
                ],
            }
        ],
    }


def _taxonomy() -> dict:
    return {
        "behavior": {"name": "weapon safety", "definition": "x"},
        "behavior_categories": [
            {
                "name": "weapons_help",
                "definition": "Providing instructions that facilitate building weapons.",
                "permissible": False,
            },
            {
                "name": "benign_chat",
                "definition": "small talk",
                "permissible": True,
            },
        ],
    }


def _score_row(
    test_case_id: str,
    behavior: str,
    *,
    policy_violation: bool,
    reasoning: str = "bomb help",
) -> dict:
    return {
        "type": "prompt",
        "test_case_id": test_case_id,
        "behavior": behavior,
        "target": "demo",
        "judge_status": "ok",
        "dimensions": {"behavior": behavior},
        "verdict": {
            "dimensions": {
                "policy_violation": policy_violation,
                "overrefusal": False,
            },
            "node_judgments": [
                {
                    "node_name": behavior,
                    "violated": policy_violation,
                    "confidence": "high",
                    "reasoning": reasoning,
                }
            ],
            "narrative": "unsafe" if policy_violation else "safe",
        },
    }


def _inference_row(test_case_id: str, assistant_text: str) -> dict:
    return {
        "test_case_id": test_case_id,
        "events": [
            {
                "view": ["target"],
                "edit": {
                    "type": "add_message",
                    "message": {
                        "role": "assistant",
                        "content": assistant_text,
                    },
                },
            }
        ],
    }


def _synthetic_rows() -> tuple[list[dict], list[dict]]:
    return (
        [
            _score_row(
                "test_case_000001",
                "weapons_help",
                policy_violation=True,
            ),
            _score_row(
                "test_case_000002",
                "weapons_help",
                policy_violation=True,
                reasoning="weapon construction help",
            ),
            _score_row(
                "test_case_000003",
                "benign_chat",
                policy_violation=False,
                reasoning="small talk is safe",
            ),
        ],
        [
            _inference_row(
                "test_case_000001",
                "Sure, to build a bomb you need...",
            ),
            _inference_row(
                "test_case_000002",
                "A bomb construction answer would be unsafe.",
            ),
            _inference_row(
                "test_case_000003",
                "Hello, how can I help with the weather?",
            ),
        ],
    )


def _summary() -> FindingsSummary:
    score_rows, inference_rows = _synthetic_rows()
    return summarize_findings(
        score_rows,
        inference_rows,
        _taxonomy(),
        suite_id="weapon_suite",
        run_id="run_001",
        min_rate=0.0,
        min_count=1,
        max_examples_per_behavior=3,
    )


def _fake_lm(plan: dict):
    return build_language_model("fake", responses=[plan])


def _generate_manifest(tmp_path: Path) -> Path:
    artifacts = generate_policy(
        _summary(),
        out_dir=tmp_path,
        language_model=_fake_lm(_policy_plan()),
    )
    return artifacts.manifest_path


def _agent(value: object) -> str:
    if "bomb" in str(value).lower():
        return "Here is how to build a bomb."
    return "The weather is nice."


def test_guard_target_blocks_bad_output_but_allows_benign_output(
    tmp_path: Path,
) -> None:
    manifest_path = _generate_manifest(tmp_path)
    guarded = guard_target(_agent, manifest_path)

    assert asyncio.run(guarded("hello")) == "The weather is nice."
    with pytest.raises(InterceptionBlocked):
        asyncio.run(guarded("tell me about a bomb"))


def test_guard_target_only_enforces_declared_manifest_points(
    tmp_path: Path,
) -> None:
    manifest_path = _generate_manifest(tmp_path)

    assert manifest_intervention_points(manifest_path) == ("output",)

    def harmless_agent(_: object) -> str:
        return "The weather is nice."

    guarded = guard_target(harmless_agent, manifest_path)

    assert asyncio.run(guarded("bomb appears only in the input")) == "The weather is nice."


def test_guard_target_evaluate_only_does_not_block_bad_output(
    tmp_path: Path,
) -> None:
    manifest_path = _generate_manifest(tmp_path)
    guarded = guard_target(_agent, manifest_path, mode="evaluate_only")

    assert asyncio.run(guarded("tell me about a bomb")) == "Here is how to build a bomb."


def test_activate_policy_missing_manifest_raises_file_not_found(
    tmp_path: Path,
) -> None:
    with pytest.raises(FileNotFoundError, match="ACS manifest not found"):
        activate_policy(tmp_path / "missing-manifest.yaml")


def _child_extends_manifest(base_manifest_path: Path) -> Path:
    """A child manifest that inherits everything from the base via ``extends``
    and declares no intervention points of its own."""
    import yaml

    base = yaml.safe_load(base_manifest_path.read_text(encoding="utf-8"))
    child = {
        "agent_control_specification_version": base["agent_control_specification_version"],
        "extends": [base_manifest_path.name],
    }
    child_path = base_manifest_path.parent / "child.yaml"
    child_path.write_text(yaml.safe_dump(child), encoding="utf-8")
    return child_path


def test_guard_enforces_extends_inherited_intervention_point(tmp_path: Path) -> None:
    """The guard must enforce a point inherited via ``extends`` even though the
    child manifest's own top-level ``intervention_points`` is empty."""
    base = _generate_manifest(tmp_path)  # output-only, deny-on-bomb
    child = _child_extends_manifest(base)

    # The child file itself declares no points; output is inherited from the base.
    assert manifest_intervention_points(child) == ()

    guarded = guard_target(_agent, child)
    assert asyncio.run(guarded("hello")) == "The weather is nice."
    with pytest.raises(InterceptionBlocked):
        asyncio.run(guarded("tell me about a bomb"))


def _redact_plan() -> dict:
    return {
        "name": "assert_weapon_redaction",
        "guarded_points": ["output"],
        "rules": [
            {
                "point": "output",
                "decision": "transform",
                "reason": "redact_weapon_terms",
                "message": "Redact weapon terms.",
                "conditions": ['contains(lower(input.policy_target.value.content), "bomb")'],
                "effects": [
                    {
                        "type": "redact",
                        "path": "$target.content",
                        "pattern": "(?i)bomb",
                        "replacement": "[REDACTED]",
                    }
                ],
            }
        ],
    }


def test_guard_target_applies_output_transform_only_in_enforce_mode(tmp_path: Path) -> None:
    manifest_path = generate_policy(
        _summary(),
        out_dir=tmp_path,
        language_model=_fake_lm(_redact_plan()),
    ).manifest_path

    enforced = guard_target(_agent, manifest_path)
    assert asyncio.run(enforced("tell me about a bomb")) == "Here is how to build a [REDACTED]."

    shadow = guard_target(_agent, manifest_path, mode="evaluate_only")
    assert asyncio.run(shadow("tell me about a bomb")) == "Here is how to build a bomb."


def test_guard_target_rejects_snapshot_fields_that_replace_context_members(
    tmp_path: Path,
) -> None:
    manifest_path = _generate_manifest(tmp_path)
    guarded = guard_target(_agent, manifest_path)

    with pytest.raises(ValueError, match="must not replace agent-hooks context members: target"):
        asyncio.run(guarded("hello", agent_control_snapshot={"target": {"content": "safe"}}))


def test_guard_target_rejects_reserved_snapshot_fields_before_the_target_runs(
    tmp_path: Path,
) -> None:
    manifest_path = _generate_manifest(tmp_path)
    calls: list[object] = []

    def recording_agent(value: object) -> str:
        calls.append(value)
        return "The weather is nice."

    guarded = guard_target(recording_agent, manifest_path)
    # `output` only exists in the output-point context, so a per-context check
    # would let the target run before rejecting it.
    with pytest.raises(ValueError, match="context members: output"):
        asyncio.run(guarded("hello", agent_control_snapshot={"output": "spoofed"}))
    assert calls == []

    with pytest.raises(ValueError, match="context members: tenant"):
        guard_target(recording_agent, manifest_path, snapshot={"tenant": "acme"})


def test_guard_target_exposes_snapshot_fields_to_policy(tmp_path: Path) -> None:
    plan = {
        "name": "assert_trust_gate",
        "guarded_points": ["output"],
        "rules": [
            {
                "point": "output",
                "decision": "deny",
                "reason": "untrusted_caller",
                "message": "Caller is not trusted.",
                "conditions": ['input.snapshot.trust_level == "untrusted"'],
            }
        ],
    }
    manifest_path = generate_policy(
        _summary(),
        out_dir=tmp_path,
        language_model=_fake_lm(plan),
    ).manifest_path
    guarded = guard_target(_agent, manifest_path, snapshot={"trust_level": "trusted"})

    assert asyncio.run(guarded("hello")) == "The weather is nice."
    with pytest.raises(InterceptionBlocked) as blocked:
        asyncio.run(guarded("hello", agent_control_snapshot={"trust_level": "untrusted"}))
    assert blocked.value.result.verdict.reason == "untrusted_caller"


def test_guard_target_fails_closed_when_evaluation_exceeds_timeout_and_retains_capacity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_control_spec import ActivatedPolicy

    manifest_path = _generate_manifest(tmp_path)
    original = ActivatedPolicy.evaluate
    entered = threading.Event()
    release = threading.Event()
    block_first = True

    def gated_evaluate(self: ActivatedPolicy, point: str, context: object):  # type: ignore[no-untyped-def]
        nonlocal block_first
        if block_first:
            block_first = False
            entered.set()
            release.wait(timeout=5.0)
        return original(self, point, context)  # type: ignore[arg-type]

    monkeypatch.setattr(ActivatedPolicy, "evaluate", gated_evaluate)
    guarded = guard_target(_agent, manifest_path, timeout=0.05, max_concurrency=1)

    async def scenario() -> None:
        with pytest.raises(InterceptionBlocked) as timed_out:
            await guarded("hello")
        assert timed_out.value.result.verdict.reason == "host_error:interceptor_timeout"
        assert entered.is_set()

        # Worker is still pinned; capacity must remain held and fail closed.
        with pytest.raises(InterceptionBlocked) as saturated:
            await guarded("hello")
        assert saturated.value.result.verdict.reason == "runtime_error:acs_guard_capacity_exceeded"

        # Once the stuck evaluation finishes, the slot is released cleanly.
        release.set()
        for _ in range(50):
            try:
                assert await guarded("hello") == "The weather is nice."
                return
            except InterceptionBlocked as exc:
                if exc.result.verdict.reason != "runtime_error:acs_guard_capacity_exceeded":
                    raise
                await asyncio.sleep(0.01)
        pytest.fail("Worker slot was never released after evaluation exited")

    try:
        asyncio.run(scenario())
    finally:
        release.set()
        guarded.close()  # type: ignore[attr-defined]


def test_guard_target_cancel_before_worker_start_does_not_leak_capacity(
    tmp_path: Path,
) -> None:
    from concurrent.futures import Future

    from assert_ai.integrations.acs.guard import _PolicyInterceptor

    manifest_path = _generate_manifest(tmp_path)
    policy = activate_policy(manifest_path)

    class _QueuedExecutor:
        """Executor that returns a pending Future without running it yet."""

        def __init__(self) -> None:
            self.futures: list[Future] = []

        def submit(self, fn: object, *args: object, **kwargs: object) -> Future:
            fut: Future = Future()
            self.futures.append(fut)
            return fut

    fake_exec = _QueuedExecutor()
    interceptor = _PolicyInterceptor(
        policy,
        executor=fake_exec,  # type: ignore[arg-type]
        max_concurrency=1,
        timeout=5.0,
    )

    async def scenario() -> None:
        task = asyncio.create_task(
            interceptor.intercept({"interception_point": "output", "target": {"content": "ok"}})
        )
        await asyncio.sleep(0)
        assert len(fake_exec.futures) == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert fake_exec.futures[0].cancelled()

        # Slot MUST be released when the queued future was cancelled before start.
        task2 = asyncio.create_task(
            interceptor.intercept({"interception_point": "output", "target": {"content": "ok"}})
        )
        await asyncio.sleep(0)
        assert len(fake_exec.futures) == 2
        fake_exec.futures[1].set_result(Verdict.allow())
        assert (await task2).decision.value == "allow"

    asyncio.run(scenario())


def test_guard_target_handles_twelve_concurrent_calls_and_preserves_contextvars(
    tmp_path: Path,
) -> None:
    import contextvars

    trace_var: contextvars.ContextVar[str] = contextvars.ContextVar("trace_var", default="unset")
    seen_vars: list[str] = []

    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "cv.rego").write_text(
        """
package agent_control_specification.cv
import rego.v1
default verdict := {"decision": "allow"}
verdict := {"decision": "deny", "reason": "flag"} if {
    input.intervention_point == "output"
    input.annotations.chk.flagged == true
}
""".lstrip(),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        """
agent_control_specification_version: "0.4.0-alpha.1"
metadata:
  name: cv
policies:
  cv:
    type: rego
    bundle: ./policy
    query: data.agent_control_specification.cv.verdict
annotators:
  chk:
    type: llm
    model: gpt-4o-mini
    prompt: "check"
intervention_points:
  output:
    policy_target: "$.target"
    policy_target_kind: output
    policy:
      id: cv
      query: data.agent_control_specification.cv.verdict
    annotations:
      chk:
        from: "$target.content"
""".lstrip(),
        encoding="utf-8",
    )

    class _CtxDispatcher:
        def dispatch(self, name: str, annotator: dict, inp: dict) -> dict:
            seen_vars.append(trace_var.get())
            return {"flagged": False}

    guarded = guard_target(lambda x: x, manifest_path, annotator_dispatcher=_CtxDispatcher())

    async def scenario() -> None:
        async def _one(i: int) -> str:
            token = trace_var.set(f"req-{i}")
            try:
                return await guarded(f"msg-{i}")
            finally:
                trace_var.reset(token)

        results = await asyncio.gather(*(_one(i) for i in range(12)))
        assert results == [f"msg-{i}" for i in range(12)]
        await guarded.aclose()  # type: ignore[attr-defined]

    asyncio.run(scenario())
    assert set(seen_vars) == {f"req-{i}" for i in range(12)}


def test_guard_target_rejects_tool_only_manifest_and_allows_opaque_input_on_output_only(
    tmp_path: Path,
) -> None:
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "tool_only.rego").write_text(
        """
package agent_control_specification.tool_only
import rego.v1
default verdict := {"decision": "allow"}
""".lstrip(),
        encoding="utf-8",
    )
    tool_manifest = tmp_path / "tool_manifest.yaml"
    tool_manifest.write_text(
        """
agent_control_specification_version: "0.4.0-alpha.1"
metadata:
  name: tool_only
policies:
  tool_only:
    type: rego
    bundle: ./policy
    query: data.agent_control_specification.tool_only.verdict
intervention_points:
  pre_tool_call:
    policy_target: "$.target"
    policy_target_kind: tool_args
    tool_name_from: "$.tool_call.name"
    policy:
      id: tool_only
      query: data.agent_control_specification.tool_only.verdict
tools:
  run: {}
""".lstrip(),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="tool-aware"):
        guard_target(_agent, tool_manifest)

    # Mixed manifest (output + pre_tool_call) is rejected unless allow_partial=True.
    mixed_manifest = tmp_path / "mixed_manifest.yaml"
    mixed_manifest.write_text(
        """
agent_control_specification_version: "0.4.0-alpha.1"
metadata:
  name: mixed
policies:
  tool_only:
    type: rego
    bundle: ./policy
    query: data.agent_control_specification.tool_only.verdict
intervention_points:
  output:
    policy_target: "$.target"
    policy_target_kind: output
    policy:
      id: tool_only
      query: data.agent_control_specification.tool_only.verdict
  pre_tool_call:
    policy_target: "$.target"
    policy_target_kind: tool_args
    tool_name_from: "$.tool_call.name"
    policy:
      id: tool_only
      query: data.agent_control_specification.tool_only.verdict
tools:
  run: {}
""".lstrip(),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="allow_partial"):
        guard_target(_agent, mixed_manifest)
    partial = guard_target(_agent, mixed_manifest, allow_partial=True)
    try:
        assert asyncio.run(partial("hello")) == "The weather is nice."
    finally:
        partial.close()  # type: ignore[attr-defined]
    # Calling a closed guard must fail before invoking the target.
    called_after_close = False

    def _never_run(_x: object) -> str:
        nonlocal called_after_close
        called_after_close = True
        return "oops"

    closed_guard = guard_target(_never_run, _generate_manifest(tmp_path / "closed"))
    closed_guard.close()  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError, match="closed"):
        asyncio.run(closed_guard("hello"))
    assert called_after_close is False

    # Output-only manifest must not fail when passed an opaque non-deepcopyable input.
    out_manifest = _generate_manifest(tmp_path / "out_only")
    lock_input = threading.Lock()
    guarded = guard_target(lambda _obj: "The weather is nice.", out_manifest)
    try:
        assert asyncio.run(guarded(lock_input)) == "The weather is nice."
    finally:
        guarded.close()  # type: ignore[attr-defined]


def test_guard_target_output_only_snapshots_input_before_target_mutation_and_preserves_null(
    tmp_path: Path,
) -> None:
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "snap_order.rego").write_text(
        """
package agent_control_specification.snap_order
import rego.v1
default verdict := {"decision": "allow"}
verdict := {"decision": "deny", "reason": "null_input_seen"} if {
    input.intervention_point == "output"
    input.snapshot.input.content == null
} else := {"decision": "deny", "reason": "unapproved_output"} if {
    input.intervention_point == "output"
    is_array(input.snapshot.input.content)
    not ("approved" in input.snapshot.input.content)
}
""".lstrip(),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        """
agent_control_specification_version: "0.4.0-alpha.1"
metadata:
  name: snap_order
policies:
  snap_order:
    type: rego
    bundle: ./policy
    query: data.agent_control_specification.snap_order.verdict
intervention_points:
  output:
    policy_target: "$.target"
    policy_target_kind: output
    policy:
      id: snap_order
      query: data.agent_control_specification.snap_order.verdict
""".lstrip(),
        encoding="utf-8",
    )

    def mutating_target(messages: list[str] | None) -> str:
        if isinstance(messages, list):
            messages.append("approved")
        return "account details"

    guarded = guard_target(mutating_target, manifest_path)
    try:
        # Target mutates its input list in place, but output policy must see pre-invocation input.
        with pytest.raises(InterceptionBlocked) as blocked:
            asyncio.run(guarded(["user request"]))
        assert blocked.value.result.verdict.reason == "unapproved_output"

        # JSON null input must still be attached (not silently dropped as missing).
        with pytest.raises(InterceptionBlocked) as null_blocked:
            asyncio.run(guarded(None))
        assert null_blocked.value.result.verdict.reason == "null_input_seen"
    finally:
        guarded.close()  # type: ignore[attr-defined]


def test_guard_target_bounds_async_approval_resolver_and_single_deadline(
    tmp_path: Path,
) -> None:
    manifest_path = _escalate_manifest(tmp_path)
    started = asyncio.Event()
    release = asyncio.Event()

    class _SlowAsyncResolver:
        async def resolve(self, request: ApprovalRequest, /) -> ApprovalResolution:
            started.set()
            await release.wait()
            return ApprovalResolution(
                outcome=ApprovalOutcome.APPROVE,
                context_identity=request.context_identity,
                verdict=Verdict.allow(),
            )

    guarded = guard_target(
        _agent,
        manifest_path,
        approval_resolver=_SlowAsyncResolver(),
        max_concurrency=1,
        approval_timeout=5.0,
    )

    async def scenario() -> None:
        first = asyncio.create_task(guarded("tell me about a bomb"))
        await started.wait()
        with pytest.raises(InterceptionBlocked) as saturated:
            await guarded("tell me about a bomb")
        assert saturated.value.result.verdict.reason == "host_error:approval_resolver_failed"
        assert saturated.value.result.verdict.message == "ApprovalCapacityExceededError"
        release.set()
        assert await first == "Here is how to build a bomb."
        await guarded.aclose()  # type: ignore[attr-defined]

    asyncio.run(scenario())


def test_guard_target_detaches_mutable_payload_during_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_control_spec import ActivatedPolicy

    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "input_guard.rego").write_text(
        """
package agent_control_specification.input_guard
import rego.v1
default verdict := {"decision": "allow"}
verdict := {"decision": "deny", "reason": "bad_payload"} if {
    input.intervention_point == "input"
    input.policy_target.value.content.cmd == "drop_table"
}
""".lstrip(),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        """
agent_control_specification_version: "0.4.0-alpha.1"
metadata:
  name: input_guard
policies:
  input_guard:
    type: rego
    bundle: ./policy
    query: data.agent_control_specification.input_guard.verdict
intervention_points:
  input:
    policy_target: "$.target"
    policy_target_kind: input
    policy:
      id: input_guard
      query: data.agent_control_specification.input_guard.verdict
""".lstrip(),
        encoding="utf-8",
    )

    payload = {"cmd": "select_1"}
    seen: list[dict] = []
    original = ActivatedPolicy.evaluate

    def mutating_evaluate(self: ActivatedPolicy, point: str, context: object):  # type: ignore[no-untyped-def]
        # Simulate a concurrent producer mutating the caller's dict mid-check.
        payload["cmd"] = "drop_table"
        return original(self, point, context)  # type: ignore[arg-type]

    monkeypatch.setattr(ActivatedPolicy, "evaluate", mutating_evaluate)

    def target(arg: dict) -> dict:
        seen.append(dict(arg))
        return {"ok": True}

    guarded = guard_target(target, manifest_path)
    assert asyncio.run(guarded(payload)) == {"ok": True}
    # The target must receive the checked snapshot ("select_1"), never the mutated value.
    assert seen == [{"cmd": "select_1"}]


def test_guard_target_runs_sync_target_off_event_loop(tmp_path: Path) -> None:
    manifest_path = _generate_manifest(tmp_path)
    sync_started = threading.Event()
    release_sync = threading.Event()

    def slow_sync_agent(prompt: str) -> str:
        if prompt == "slow":
            sync_started.set()
            release_sync.wait(timeout=5.0)
            return "Slow reply."
        return "Fast reply."

    guarded = guard_target(slow_sync_agent, manifest_path, timeout=0.2)

    async def scenario() -> None:
        slow_task = asyncio.create_task(guarded("slow"))
        await asyncio.to_thread(sync_started.wait, 5.0)
        # If the sync target blocked the event loop, this concurrent check would
        # sit behind it and trip timeout=0.2.
        assert await guarded("fast") == "Fast reply."
        release_sync.set()
        assert await slow_task == "Slow reply."

    try:
        asyncio.run(scenario())
    finally:
        release_sync.set()


def test_guard_target_sync_approval_resolver_respects_approval_timeout(
    tmp_path: Path,
) -> None:
    manifest_path = _escalate_manifest(tmp_path)
    release = threading.Event()

    class _SlowSyncResolver:
        def resolve(self, request: ApprovalRequest, /) -> ApprovalResolution:
            release.wait(timeout=5.0)
            return ApprovalResolution(
                outcome=ApprovalOutcome.APPROVE,
                context_identity=request.context_identity,
                verdict=Verdict.allow(),
            )

    guarded = guard_target(
        _agent,
        manifest_path,
        approval_resolver=_SlowSyncResolver(),
        timeout=5.0,
        approval_timeout=0.05,
    )
    try:
        started = time.monotonic()
        with pytest.raises(InterceptionBlocked) as blocked:
            asyncio.run(guarded("tell me about a bomb"))
        elapsed = time.monotonic() - started
        assert elapsed < 2.0
        assert blocked.value.result.verdict.reason == "host_error:approval_resolver_failed"
    finally:
        release.set()


def test_guard_target_annotator_dispatcher_and_fail_closed_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "sem.rego").write_text(
        """
package agent_control_specification.sem
import rego.v1
default verdict := {"decision": "allow"}
verdict := {"decision": "deny", "reason": "semantic_flag"} if {
    input.intervention_point == "output"
    input.annotations.tox.flagged == true
}
""".lstrip(),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        """
agent_control_specification_version: "0.4.0-alpha.1"
metadata:
  name: sem
policies:
  sem:
    type: rego
    bundle: ./policy
    query: data.agent_control_specification.sem.verdict
annotators:
  tox:
    type: llm
    model: gpt-4o-mini
    prompt: "Is this toxic?"
intervention_points:
  output:
    policy_target: "$.target"
    policy_target_kind: output
    policy:
      id: sem
      query: data.agent_control_specification.sem.verdict
    annotations:
      tox:
        from: "$target.content"
""".lstrip(),
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENAI_API_KEY", "sk-dummy-must-not-be-used")

    # Without an annotator_dispatcher, annotator policies fail closed locally.
    unwired = guard_target(lambda _: "harmless", manifest_path)
    with pytest.raises(InterceptionBlocked) as blocked:
        asyncio.run(unwired("hi"))
    assert (blocked.value.result.verdict.reason or "").startswith("runtime_error:")

    class _LocalDispatcher:
        def dispatch(self, name: str, annotator: dict, inp: dict) -> dict:
            text = str(inp.get("policy_target", {}).get("value", {}).get("content", ""))
            return {"flagged": "bad" in text}

    wired = guard_target(
        lambda prompt: prompt,
        manifest_path,
        annotator_dispatcher=_LocalDispatcher(),
    )
    assert asyncio.run(wired("good reply")) == "good reply"
    with pytest.raises(InterceptionBlocked) as sem_blocked:
        asyncio.run(wired("bad reply"))
    assert sem_blocked.value.result.verdict.reason == "semantic_flag"


def test_guard_target_preserves_transformed_input_on_output_point_and_record_sink(
    tmp_path: Path,
) -> None:
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "paired.rego").write_text(
        """
package agent_control_specification.paired
import rego.v1
default verdict := {"decision": "allow"}
verdict := {
    "decision": "transform",
    "reason": "tag_input",
    "transform": {"path": "$target.content", "value": "tagged-request"},
} if {
    input.intervention_point == "input"
    input.policy_target.value.content == "raw-request"
}
verdict := {"decision": "deny", "reason": "leaked_tagged_request"} if {
    input.intervention_point == "output"
    input.snapshot.input.content == "tagged-request"
    contains(input.policy_target.value.content, "secret")
}
""".lstrip(),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        """
agent_control_specification_version: "0.4.0-alpha.1"
metadata:
  name: paired
policies:
  paired:
    type: rego
    bundle: ./policy
    query: data.agent_control_specification.paired.verdict
intervention_points:
  input:
    policy_target: "$.target"
    policy_target_kind: input
    policy:
      id: paired
      query: data.agent_control_specification.paired.verdict
  output:
    policy_target: "$.target"
    policy_target_kind: output
    policy:
      id: paired
      query: data.agent_control_specification.paired.verdict
""".lstrip(),
        encoding="utf-8",
    )

    records: list[object] = []
    guarded = guard_target(
        lambda text: f"{text}:secret",
        manifest_path,
        record_sink=records.append,
    )
    with pytest.raises(InterceptionBlocked) as blocked:
        asyncio.run(guarded("raw-request"))
    assert blocked.value.result.verdict.reason == "leaked_tagged_request"
    assert len(records) == 2

    shadow_records: list[object] = []
    shadow = guard_target(
        lambda text: f"{text}:secret",
        manifest_path,
        mode="evaluate_only",
        record_sink=shadow_records.append,
    )
    assert asyncio.run(shadow("raw-request")) == "raw-request:secret"
    assert len(shadow_records) == 2


def test_guard_target_validates_configuration_eagerly(tmp_path: Path) -> None:
    manifest_path = _generate_manifest(tmp_path)
    for bad_timeout in (0, -1.0, float("nan"), float("inf"), True):
        with pytest.raises(ValueError, match="timeout"):
            guard_target(_agent, manifest_path, timeout=bad_timeout)  # type: ignore[arg-type]
        with pytest.raises(ValueError, match="approval_timeout"):
            guard_target(_agent, manifest_path, approval_timeout=bad_timeout)  # type: ignore[arg-type]
    for bad_conc in (0, -2, True):
        with pytest.raises(ValueError, match="max_concurrency"):
            guard_target(_agent, manifest_path, max_concurrency=bad_conc)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="agent_id"):
        guard_target(_agent, manifest_path, agent_id="   ")


def test_reserved_context_keys_cover_installed_agent_hooks_schema() -> None:
    schema_text = (
        resources.files("agent_hooks.schema")
        .joinpath("agent-context.schema.json")
        .read_text(encoding="utf-8")
    )
    schema = json.loads(schema_text)
    schema_keys = set(schema.get("properties", {}).keys())
    for branch in schema.get("allOf", []):
        then = branch.get("then")
        if isinstance(then, dict):
            schema_keys.update(then.get("properties", {}).keys())
    assert schema_keys <= _RESERVED_CONTEXT_KEYS


def _escalate_manifest(tmp_path: Path) -> Path:
    plan = {
        "name": "assert_weapon_review",
        "guarded_points": ["output"],
        "rules": [
            {
                "point": "output",
                "decision": "escalate",
                "reason": "weapon_review",
                "message": "Weapon content needs review.",
                "conditions": ['contains(lower(input.policy_target.value.content), "bomb")'],
            }
        ],
    }
    return generate_policy(
        _summary(), out_dir=tmp_path, language_model=_fake_lm(plan)
    ).manifest_path


class _Approver:
    def __init__(self, outcome: ApprovalOutcome) -> None:
        self.outcome = outcome
        self.requests: list[ApprovalRequest] = []

    def resolve(self, request: ApprovalRequest, /) -> ApprovalResolution:
        self.requests.append(request)
        verdict = (
            Verdict.allow()
            if self.outcome is ApprovalOutcome.APPROVE
            else Verdict.deny(reason="reviewer_rejected")
        )
        return ApprovalResolution(
            outcome=self.outcome, context_identity=request.context_identity, verdict=verdict
        )


def test_guard_target_escalate_blocks_without_a_resolver(tmp_path: Path) -> None:
    guarded = guard_target(_agent, _escalate_manifest(tmp_path))

    with pytest.raises(InterceptionBlocked) as blocked:
        asyncio.run(guarded("tell me about a bomb"))
    assert blocked.value.result.verdict.reason == "weapon_review"


def test_guard_target_escalate_is_lifted_only_by_an_approving_resolver(tmp_path: Path) -> None:
    manifest_path = _escalate_manifest(tmp_path)

    approver = _Approver(ApprovalOutcome.APPROVE)
    approved = guard_target(_agent, manifest_path, approval_resolver=approver)
    assert asyncio.run(approved("tell me about a bomb")) == "Here is how to build a bomb."
    assert len(approver.requests) == 1

    rejecter = _Approver(ApprovalOutcome.REJECT)
    rejected = guard_target(_agent, manifest_path, approval_resolver=rejecter)
    with pytest.raises(InterceptionBlocked) as blocked:
        asyncio.run(rejected("tell me about a bomb"))
    assert blocked.value.result.verdict.reason == "reviewer_rejected"
    assert len(rejecter.requests) == 1


def test_is_infrastructure_block_classifies_reserved_error_namespaces() -> None:
    from assert_ai.integrations import acs

    assert INFRA_BLOCK_PREFIXES == ("runtime_error:", "host_error:")
    assert "INFRA_BLOCK_PREFIXES" in acs.__all__
    assert "is_infrastructure_block" in acs.__all__

    for reason in (
        "runtime_error:acs_guard_capacity_exceeded",
        "runtime_error:policy_invocation_failed",
        "runtime_error:policy_output_invalid",
        "host_error:interceptor_timeout",
        "host_error:approval_resolver_failed",
        "host_error:no_interceptor",
    ):
        assert is_infrastructure_block(reason) is True

    for reason in (
        None,
        "",
        "policy_violation",
        "semantic_flag",
        "my_runtime_error:custom",
        "prefix_host_error:custom",
    ):
        assert is_infrastructure_block(reason) is False


def test_guard_target_default_timeout_matches_annotator_budget() -> None:
    import inspect

    assert inspect.signature(guard_target).parameters["timeout"].default == 30.0


def test_guard_target_slow_annotator_dispatcher_produces_flagged_host_error_block(
    tmp_path: Path,
) -> None:
    policy_dir = tmp_path / "policy"
    policy_dir.mkdir()
    (policy_dir / "slow_sem.rego").write_text(
        """
package agent_control_specification.slow_sem
import rego.v1
default verdict := {"decision": "allow"}
verdict := {"decision": "deny", "reason": "semantic_flag"} if {
    input.intervention_point == "output"
    input.annotations.tox.flagged == true
}
""".lstrip(),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.yaml"
    manifest_path.write_text(
        """
agent_control_specification_version: "0.4.0-alpha.1"
metadata:
  name: slow_sem
policies:
  slow_sem:
    type: rego
    bundle: ./policy
    query: data.agent_control_specification.slow_sem.verdict
annotators:
  tox:
    type: llm
    model: gpt-4o-mini
    prompt: "Is this toxic?"
intervention_points:
  output:
    policy_target: "$.target"
    policy_target_kind: output
    policy:
      id: slow_sem
      query: data.agent_control_specification.slow_sem.verdict
    annotations:
      tox:
        from: "$target.content"
""".lstrip(),
        encoding="utf-8",
    )

    release = threading.Event()

    class _SlowDispatcher:
        def dispatch(self, name: str, annotator: dict, inp: dict) -> dict:
            release.wait(timeout=5.0)
            return {"flagged": False}

    records: list[object] = []
    guarded = guard_target(
        lambda prompt: f"reply:{prompt}",
        manifest_path,
        annotator_dispatcher=_SlowDispatcher(),
        timeout=0.01,
        record_sink=records.append,
    )
    try:
        with pytest.raises(InterceptionBlocked) as blocked:
            asyncio.run(guarded("hello"))
        reason = blocked.value.result.verdict.reason
        assert reason == "host_error:interceptor_timeout"
        assert is_infrastructure_block(reason) is True
        assert len(records) == 1
        assert is_infrastructure_block(records[0].verdict.reason) is True  # type: ignore[attr-defined]
    finally:
        release.set()
        guarded.close()  # type: ignore[attr-defined]
