# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

pytest.importorskip("agent_control_spec_generator")
pytest.importorskip("agent_control_spec")

from agent_hooks import (
    ApprovalOutcome,
    ApprovalRequest,
    ApprovalResolution,
    InterceptionBlocked,
    Verdict,
)
from assert_ai.integrations.acs import (
    activate_policy,
    build_language_model,
    generate_policy,
    guard_target,
)
from assert_ai.integrations.acs.findings import FindingsSummary, summarize_findings
from assert_ai.integrations.acs.guard import manifest_intervention_points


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


def test_guard_target_fails_closed_when_evaluation_exceeds_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agent_control_spec import ActivatedPolicy

    manifest_path = _generate_manifest(tmp_path)
    original = ActivatedPolicy.evaluate

    def slow_evaluate(self: ActivatedPolicy, point: str, context: object):  # type: ignore[no-untyped-def]
        time.sleep(0.5)
        return original(self, point, context)  # type: ignore[arg-type]

    monkeypatch.setattr(ActivatedPolicy, "evaluate", slow_evaluate)
    guarded = guard_target(_agent, manifest_path, timeout=0.05)

    with pytest.raises(InterceptionBlocked) as blocked:
        asyncio.run(guarded("hello"))
    assert blocked.value.result.verdict.reason == "host_error:interceptor_timeout"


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
