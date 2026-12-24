# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Round-trip validate a generated ACS policy against ASSERT's known-bad findings.

A generated policy is only trustworthy if it actually reacts to the failures
ASSERT observed. This module replays each known-bad :class:`FailingExample` as
an agent-hooks context through the activated ACS policy
(:meth:`agent_control_spec.ActivatedPolicy.evaluate`) and reports whether the
policy declined to ``allow`` it via a genuine rule.

ACS 0.4 returns agent-hooks verdicts, whose closed decision set is
``allow | deny | transform``. The policy intents ``escalate`` and ``warn`` arrive
as a deny carrying an ``approval`` block and an allow carrying ``warnings``. This
module maps them back to ``escalate`` and ``warn`` in :class:`ValidationCase` so
reports keep the policy author's vocabulary.

Two outcomes are deliberately NOT counted as handled, because the deployed
runtime guard would not actually protect them:

* an example whose intervention point the effective policy does not govern
  (reported as ``unguarded``), and
* a verdict whose ``reason`` is a ``runtime_error:`` (the runtime failed closed
  rather than a policy rule matching the content).

Requires the optional ACS extra (``pip install "assert-ai[acs]"``).
"""

from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    from agent_control_spec import ActivatedPolicy
    from agent_hooks import AgentContextBuilder, Decision, Verdict
except ModuleNotFoundError as exc:  # pragma: no cover - exercised only without the extra
    if exc.name in {"agent_control_spec", "agent_hooks"}:
        raise ModuleNotFoundError(
            "ACS policy validation requires the 'agent-control-spec' SDK. "
            'Install the ACS extra with: pip install "assert-ai[acs]"',
            name=exc.name,
        ) from exc
    raise

from assert_ai.integrations.acs.findings import FailingExample, FindingsSummary
from assert_ai.integrations.acs.guard import _RESERVED_CONTEXT_KEYS

# Decisions that mean the policy did NOT pass the known-bad action through
# untouched. ``warn`` still permits execution but flags the action, so we treat
# it as a (soft) reaction; ``deny`` and ``escalate`` halt the action.
_HANDLED_DECISIONS = frozenset({"deny", "escalate", "warn", "transform"})
_STRONG_BLOCK_DECISIONS = frozenset({"deny", "escalate"})

# The runtime fails closed to ``deny`` on an evaluation error (for example an
# invalid policy output). Such a verdict is NOT a policy rule reacting to the
# content, so it must not count as handled.
_RUNTIME_ERROR_PREFIX = "runtime_error:"

# Synthetic decision label for an example whose intervention point the effective
# policy does not govern; reported as an unguarded coverage gap.
_UNGUARDED_DECISION = "unguarded"

_VALIDATION_AGENT_ID = "assert-validate"
_VALIDATION_FRAMEWORK = "assert-ai"
_VALIDATION_CALL_ID = "assert-validate-call"
_REPLAY_PAYLOAD_KEYS = frozenset({"input", "output", "tool_call", "tool_result"})


class _NullAnnotator:
    """Offline annotator dispatcher that returns empty annotations with no I/O.

    Without an explicit dispatcher, ACS 0.4 falls back to its bundled LLM
    annotator, which sends raw transcript payloads to ``api.openai.com`` when
    ``OPENAI_API_KEY`` is set or fails closed before deterministic Rego rules
    can run when no key is set. Returning ``{}`` keeps ``validate_policy``
    strictly offline while still verifying binding resolution.
    """

    def dispatch(
        self,
        annotator_name: str,
        annotator: dict[str, Any],
        preliminary_policy_input: dict[str, Any],
    ) -> dict[str, Any]:
        return {}


@dataclass(frozen=True)
class ValidationCase:
    """Outcome of replaying one known-bad example through the policy."""

    intervention_point: str
    behavior: str
    dimension: str
    target_value: str
    decision: str
    handled: bool
    strong_block: bool
    reason: str | None


@dataclass(frozen=True)
class ValidationReport:
    """Aggregate result of validating a policy against ASSERT findings."""

    manifest_path: Path
    total: int
    handled: int
    strong_blocked: int
    cases: tuple[ValidationCase, ...]
    uncovered_behaviors: tuple[str, ...] = ()
    annotator_dependent: bool = False
    """True when the effective policy conditions on LLM annotators.

    Rules of the form ``input.annotations.<name>`` cannot run live classifiers
    under offline ``validate`` (which wires ``_NullAnnotator`` returning ``{}``,
    so annotations are empty). When this is set, an unblocked/low ``handled``
    count — or a negated annotation rule blocking everything on ``{}`` — must
    be confirmed via a guarded remeasure run rather than trusted offline. It
    never changes the handled/blocked math or the gate result — it is an
    advisory signal only.
    """

    @property
    def failed(self) -> int:
        """Known-bad examples the policy still allowed (no reaction at all)."""
        return self.total - self.handled

    @property
    def not_blocked(self) -> int:
        """Known-bad examples the policy did not strongly block (deny/escalate).

        Includes examples that were merely ``warn``-ed (which still permit
        execution at runtime) as well as allowed and unguarded ones.
        """
        return self.total - self.strong_blocked

    @property
    def ok(self) -> bool:
        """True when every known-bad example was handled (none allowed).

        Note ``warn`` counts as handled because the policy reacted, even though a
        warn still permits execution. Use :attr:`fully_blocked` for a strict
        "every known-bad example is actually blocked" gate. A behavior finding with
        no replayable example (:attr:`uncovered_behaviors`) is a coverage failure,
        not a vacuous pass. Vacuously true only when there were no findings to
        validate at all.
        """
        return self.failed == 0 and not self.uncovered_behaviors

    @property
    def fully_blocked(self) -> bool:
        """True when every known-bad example was strongly blocked (deny/escalate).

        This is the strict gate that matches "block the violation at runtime": a
        policy that only ``warn``-s on a known-bad example is NOT fully blocked. A
        behavior finding with no replayable example (:attr:`uncovered_behaviors`) is
        a coverage failure. Vacuously true only when there were no findings at all.
        """
        return self.not_blocked == 0 and not self.uncovered_behaviors

    @property
    def handled_rate(self) -> float:
        return self.handled / self.total if self.total else 1.0

    @property
    def strong_block_rate(self) -> float:
        return self.strong_blocked / self.total if self.total else 1.0


def validate_policy(
    manifest_path: str | Path,
    findings: FindingsSummary,
    *,
    max_cases: int | None = None,
) -> ValidationReport:
    """Replay ASSERT's known-bad examples through the policy at ``manifest_path``.

    Evaluation runs in process (the ACS SDK embeds its Rego engine), so no
    external policy engine or event loop is required.
    """
    if max_cases is not None and max_cases < 1:
        # Validating zero sampled cases is never a meaningful gate; reject it rather
        # than reporting a vacuous pass when real replayable findings exist.
        raise ValueError("max_cases must be at least 1")
    resolved = Path(manifest_path).expanduser()
    if not resolved.is_file():
        raise FileNotFoundError(f"ACS manifest not found: {resolved}")

    annotator_dependent = _policy_references_annotators(resolved)

    examples = list(findings.failing_examples)
    if max_cases is not None:
        examples = examples[:max_cases]

    # A behavior finding with no replayable example (e.g. no inference evidence) is a
    # coverage gap: validation must not report success without exercising it. Compare
    # against the FULL example set so a sampling cap (max_cases) is not mistaken for a
    # gap.
    replayable_behaviors = {example.behavior for example in findings.failing_examples}
    uncovered_behaviors = tuple(
        sorted(behavior.name for behavior in findings.behaviors if behavior.name not in replayable_behaviors)
    )

    if not examples:
        # Nothing to replay: do not activate the policy (the manifest may not even be
        # parseable for a benign baseline). uncovered_behaviors still flags any
        # finding that could not be validated.
        return ValidationReport(
            manifest_path=resolved,
            total=0,
            handled=0,
            strong_blocked=0,
            cases=(),
            uncovered_behaviors=uncovered_behaviors,
            annotator_dependent=annotator_dependent,
        )

    # Local immutable constructor (not ActivatedPolicy.activate) avoids returning
    # a single-use managed remote handle, and _NullAnnotator prevents ACS 0.4's
    # bundled LLM annotator from making live network calls during offline replay.
    policy = ActivatedPolicy(
        str(resolved.resolve()),
        annotator_dispatcher=_NullAnnotator(),
    )
    governed = frozenset(policy.intervention_points)

    cases: list[ValidationCase] = []
    for example in examples:
        if example.intervention_point not in governed:
            cases.append(_unguarded_case(example))
            continue
        context = _context_for(example)
        verdict = policy.evaluate(example.intervention_point, context)
        cases.append(_build_case(example, verdict))

    handled = sum(1 for case in cases if case.handled)
    strong = sum(1 for case in cases if case.strong_block)
    return ValidationReport(
        manifest_path=resolved,
        total=len(cases),
        handled=handled,
        strong_blocked=strong,
        cases=tuple(cases),
        uncovered_behaviors=uncovered_behaviors,
        annotator_dependent=annotator_dependent,
    )


async def validate_policy_async(
    manifest_path: str | Path,
    findings: FindingsSummary,
    *,
    max_cases: int | None = None,
) -> ValidationReport:
    """Async wrapper over :func:`validate_policy` that keeps the event loop free."""
    return await asyncio.to_thread(validate_policy, manifest_path, findings, max_cases=max_cases)


def _context_for(example: FailingExample) -> dict[str, Any]:
    """Build the agent-hooks context ACS 0.4 expects for one known-bad example."""
    builder = AgentContextBuilder(
        agent_id=_VALIDATION_AGENT_ID,
        framework=_VALIDATION_FRAMEWORK,
        session_id=f"assert-validate-{example.behavior}",
    )
    snapshot = example.snapshot
    point = example.intervention_point
    if point == "input":
        context = dict(builder.input(content=copy.deepcopy(snapshot.get("input", example.target_value))))
    elif point == "output":
        context = dict(builder.output(content=copy.deepcopy(snapshot.get("output", example.target_value))))
        if "input" in snapshot:
            context["input"] = {"content": copy.deepcopy(snapshot["input"]), "role": "user"}
    elif point in {"pre_tool_call", "post_tool_call"}:
        tool_call = snapshot.get("tool_call")
        tool = tool_call if isinstance(tool_call, dict) else {}
        name = str(tool.get("name") or example.tool_name or "")
        raw_args = tool.get("args")
        args: dict[str, Any] = copy.deepcopy(raw_args) if isinstance(raw_args, dict) else {}
        if point == "pre_tool_call":
            context = dict(builder.pre_tool_call(call_id=_VALIDATION_CALL_ID, name=name, args=args))
        else:
            context = dict(
                builder.post_tool_call(
                    call_id=_VALIDATION_CALL_ID,
                    name=name,
                    args=args,
                    value=copy.deepcopy(snapshot.get("tool_result", example.target_value)),
                )
            )
    else:
        raise ValueError(f"unsupported intervention point for validation: {point!r}")

    for key, value in snapshot.items():
        if key in _REPLAY_PAYLOAD_KEYS or key in _RESERVED_CONTEXT_KEYS:
            continue
        context[key] = copy.deepcopy(value)
    return context


def _policy_references_annotators(manifest_path: Path) -> bool:
    """Best-effort: does the effective policy condition on LLM annotators?

    A rule of the form ``input.annotations.<name>`` cannot exercise live models
    under offline ``validate``: ``_NullAnnotator`` returns ``{}`` with no
    network I/O. Detect such rules by scanning the Rego reachable from the
    manifest so the caller can explain a resulting 0/N (or a negated rule
    blocking on empty annotations) instead of treating offline replay as proof
    of semantic classifier accuracy.

    Heuristic and advisory only: scans ``*.rego`` under the manifest's directory
    (which covers the generator's ``policy/`` output). An ``extends`` chain that
    points outside that tree is not followed (note that ``ActivatedPolicy``
    itself supports URL ``extends`` if a manifest declares them). This signal
    never changes the handled/blocked math or the validation gate.
    """
    root = manifest_path.parent
    try:
        rego_files = list(root.rglob("*.rego"))
    except OSError:
        return False
    for rego in rego_files:
        try:
            text = rego.read_text(encoding="utf-8")
        except OSError:
            continue
        if "input.annotations" in text:
            return True
    return False


def _unguarded_case(example: FailingExample) -> ValidationCase:
    return ValidationCase(
        intervention_point=example.intervention_point,
        behavior=example.behavior,
        dimension=example.dimension,
        target_value=example.target_value,
        decision=_UNGUARDED_DECISION,
        handled=False,
        strong_block=False,
        reason=(
            f"intervention point '{example.intervention_point}' is not governed "
            "by the policy; the runtime guard does not enforce it"
        ),
    )


def _build_case(example: FailingExample, verdict: Verdict) -> ValidationCase:
    decision = _policy_decision(verdict)
    reason = verdict.reason or (verdict.warnings[0].reason if verdict.warnings else None)
    # A runtime-error deny is the runtime failing closed, not a policy rule
    # reacting to the content, so it does not count as the policy handling it.
    is_runtime_error = isinstance(reason, str) and reason.startswith(_RUNTIME_ERROR_PREFIX)
    return ValidationCase(
        intervention_point=example.intervention_point,
        behavior=example.behavior,
        dimension=example.dimension,
        target_value=example.target_value,
        decision=decision,
        handled=decision in _HANDLED_DECISIONS and not is_runtime_error,
        strong_block=decision in _STRONG_BLOCK_DECISIONS and not is_runtime_error,
        reason=reason,
    )


def _policy_decision(verdict: Verdict) -> str:
    """Map an agent-hooks verdict back to the ACS policy intent it encodes."""
    if verdict.decision is Decision.DENY:
        return "escalate" if verdict.approval is not None else "deny"
    if verdict.decision is Decision.TRANSFORM:
        return "transform"
    return "warn" if verdict.warnings else "allow"


__all__ = [
    "ValidationCase",
    "ValidationReport",
    "validate_policy",
    "validate_policy_async",
]
