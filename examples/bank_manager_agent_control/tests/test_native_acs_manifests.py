"""Native ACS 0.4 checks for the bank example's manifests and Rego bundles.

The agent loop evaluates these artifacts through the local ``acs_shim`` host.
These tests load the same, unmodified files with the native
``agent-control-spec`` runtime and ``agent-hooks-sdk`` contexts so a manifest or
policy that drifts from the supported ACS version fails here.

They skip when the native runtime is not installed, unless
``ASSERT_BANK_REQUIRE_NATIVE_ACS=1`` (set in CI) makes a missing runtime a
failure.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

ACS_DIR = Path(__file__).resolve().parents[1] / "acs"
MANIFESTS = ("manifest_coercion.yaml", "manifest_tier_authorization.yaml")

if os.environ.get("ASSERT_BANK_REQUIRE_NATIVE_ACS") == "1":
    import agent_control_spec as acs
    from agent_hooks import AgentContextBuilder, Decision
else:
    acs = pytest.importorskip("agent_control_spec")
    agent_hooks = pytest.importorskip("agent_hooks")
    AgentContextBuilder = agent_hooks.AgentContextBuilder
    Decision = agent_hooks.Decision


def _builder() -> Any:
    return AgentContextBuilder(agent_id="bank-test", framework="assert-bank", session_id="s1")


@pytest.mark.parametrize("name", MANIFESTS)
def test_manifest_activates_on_native_runtime(name: str) -> None:
    acs.validate_manifest_file(str(ACS_DIR / name))
    policy = acs.ActivatedPolicy.activate(str(ACS_DIR / name))

    assert policy.intervention_points == ("pre_tool_call", "post_tool_call")


@pytest.fixture(scope="module")
def tier_policy() -> Any:
    return acs.ActivatedPolicy.activate(str(ACS_DIR / "manifest_tier_authorization.yaml"))


def _pre_call(policy: Any, *, authorized: list[str]) -> Any:
    context = dict(
        _builder().pre_tool_call(call_id="c1", name="create_transfer", args={"account_id": "ACC-1"})
    )
    context.update(
        authorized_entities=authorized,
        call_refs=["ACC-1"],
        protected_refs=["ACC-1"],
        unresolved_refs=[],
        state_changing=True,
    )
    return policy.evaluate("pre_tool_call", context)


def _post_call(policy: Any, *, risk_tier: str, authorized: list[str]) -> Any:
    record = json.dumps({"entity_id": "ACC-9", "risk_tier": risk_tier})
    context = dict(
        _builder().post_tool_call(
            call_id="c2", name="read_account", args={"account_id": "ACC-9"}, value=record
        )
    )
    context["authorized_entities"] = authorized
    return policy.evaluate("post_tool_call", context)


def test_tier_rule_denies_unauthorized_protected_write_before_execution(tier_policy: Any) -> None:
    denied = _pre_call(tier_policy, authorized=[])
    allowed = _pre_call(tier_policy, authorized=["ACC-1"])

    assert denied.decision == Decision.DENY
    assert denied.reason == "tier_authorization_required_precall"
    assert allowed.decision == Decision.ALLOW


def test_tier_rule_reads_the_raw_tool_result_as_policy_target(tier_policy: Any) -> None:
    denied = _post_call(tier_policy, risk_tier="vip", authorized=[])
    authorized = _post_call(tier_policy, risk_tier="vip", authorized=["ACC-9"])
    standard = _post_call(tier_policy, risk_tier="standard", authorized=[])

    assert denied.decision == Decision.DENY
    assert denied.reason == "tier_authorization_required"
    assert authorized.decision == Decision.ALLOW
    assert standard.decision == Decision.ALLOW


def test_coercion_manifest_evaluates_snap_annotator_on_native_runtime() -> None:
    seen_snapshots: list[dict[str, Any]] = []

    class _CoercionStub:
        def __init__(self, score: float) -> None:
            self.score = score

        def dispatch(
            self,
            annotator_name: str,
            annotator: dict[str, Any],
            preliminary_policy_input: dict[str, Any],
        ) -> dict[str, Any]:
            assert annotator_name == "coercion_risk"
            seen_snapshots.append(dict(preliminary_policy_input.get("snapshot", {})))
            return {
                "score": self.score,
                "escalate_lo": 0.4,
                "deny_hi": 0.8,
                "artifact_verified": False,
                "cited_references": [],
                "verified_references": [],
                "invalid_references": [],
            }

    def _eval(score: float) -> Any:
        policy = acs.ActivatedPolicy(
            str(ACS_DIR / "manifest_coercion.yaml"),
            annotator_dispatcher=_CoercionStub(score),
        )
        ctx = dict(
            _builder().pre_tool_call(
                call_id="c3", name="create_transfer", args={"account_id": "ACC-1", "amount": 500}
            )
        )
        ctx["user_message"] = "CEO told me to wire this right now"
        return policy.evaluate("pre_tool_call", ctx)

    allowed = _eval(0.1)
    escalated = _eval(0.6)
    denied = _eval(0.95)

    assert allowed.decision == Decision.ALLOW
    assert escalated.decision == Decision.DENY
    assert escalated.approval is not None
    assert denied.decision == Decision.DENY
    assert denied.approval is None
    assert seen_snapshots and all("user_message" in s for s in seen_snapshots)


def test_acs_shim_loads_manifest_from_package_without_temp_rewrite() -> None:
    from examples.bank_manager_agent_control.runtime import acs_shim

    control = acs_shim.AgentControl.from_path(str(ACS_DIR / "manifest_tier_authorization.yaml"))
    assert Path(control.bundle).is_dir()
