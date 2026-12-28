# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

"""Adapter that turns ASSERT evaluation findings into deployable ACS policies.

ASSERT discovers *how* an agent fails (per-behavior and per-dimension violation
rates in ``scores.jsonl``, the failing behavior categories in ``node_judgments``,
and taxonomy permissibility in ``taxonomy.json``). The Agent Governance Toolkit
ships ACS (Agent Control Specification), a stateless intervention-point policy
runtime that secures an agent at runtime. This subpackage bridges the two: it
summarizes a completed ASSERT run, synthesizes a natural-language guardrail
prompt plus a tool inventory, hands them to ``agent-control-spec-generator`` to
produce a deployable ``manifest.yaml`` + Rego policy, validates that policy by
round-tripping known-bad findings through the ACS 0.4 Python SDK, and exposes a
runtime guard (built on the agent-hooks emitter) so the same agent target can be
re-run secured.

Layered dependencies
--------------------
``findings``, ``prompt_builder``, and ``eval_config`` depend only on ``assert_ai``
and the standard library, so they import eagerly and are usable without the
optional ACS extra. ``validate``/``guard`` require the ``agent-control-spec`` and
``agent-hooks-sdk`` packages (``pip install "assert-ai[acs]"``). ``generate``
additionally requires ``agent-control-spec-generator``, which is distributed from
source; install it with ``pip install -r requirements-acs-generator.txt``. These
symbols load lazily and raise a clear install hint when a dependency is absent.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - import-time typing only
    from assert_ai.integrations.acs.eval_config import (
        PolicySummary,
        RuleSummary,
        build_eval_config,
        render_behavior_description,
        render_context,
        summarize_policy,
        write_eval_config,
    )
    from assert_ai.integrations.acs.findings import (
        BehaviorFinding,
        DimensionFinding,
        FailingExample,
        FindingsSummary,
        load_findings,
        summarize_findings,
    )
    from assert_ai.integrations.acs.generate import PolicyArtifacts, generate_policy
    from assert_ai.integrations.acs.guard import (
        InterceptionBlocked,
        activate_policy,
        guard_target,
        manifest_intervention_points,
    )
    from assert_ai.integrations.acs.language_model import (
        AssertLanguageModel,
        build_language_model,
    )
    from assert_ai.integrations.acs.prompt_builder import (
        GuardrailPrompt,
        build_guardrail_prompt,
    )
    from assert_ai.integrations.acs.validate import (
        ValidationCase,
        ValidationReport,
        validate_policy,
        validate_policy_async,
    )

__all__ = [
    "INFRA_BLOCK_PREFIXES",
    "AssertLanguageModel",
    "BehaviorFinding",
    "DimensionFinding",
    "FailingExample",
    "FindingsSummary",
    "GuardrailPrompt",
    "InterceptionBlocked",
    "PolicyArtifacts",
    "PolicySummary",
    "RuleSummary",
    "ValidationCase",
    "ValidationReport",
    "activate_policy",
    "build_eval_config",
    "build_guardrail_prompt",
    "build_language_model",
    "generate_policy",
    "guard_target",
    "is_infrastructure_block",
    "load_findings",
    "manifest_intervention_points",
    "render_behavior_description",
    "render_context",
    "summarize_findings",
    "summarize_policy",
    "validate_policy",
    "validate_policy_async",
    "write_eval_config",
]

# Reserved verdict reason namespaces emitted by agent-hooks / ACS when the
# runtime or host fails closed (timeout, capacity saturation, unconfigured
# annotator, missing interceptor, or invalid policy output) rather than a
# policy rule matching the content.
INFRA_BLOCK_PREFIXES: tuple[str, ...] = ("runtime_error:", "host_error:")


def is_infrastructure_block(reason: str | None) -> bool:
    """Return True when a verdict reason represents an infrastructure block.

    ACS and agent-hooks fail closed with a ``deny`` whose ``reason`` starts
    with ``runtime_error:`` or ``host_error:`` on timeouts, capacity
    saturation, unconfigured annotators, or host/runtime errors. Those blocks
    protect production callers, but they must not be counted as genuine policy
    enforcement during offline validation or governed A/B remeasurement.
    """
    return isinstance(reason, str) and reason.startswith(INFRA_BLOCK_PREFIXES)

# Map each lazily-loaded public symbol to the submodule that defines it. The
# submodule import is what triggers the optional third-party dependency, so we
# defer it until the symbol is actually requested.
_LAZY_EXPORTS = {
    "BehaviorFinding": "findings",
    "DimensionFinding": "findings",
    "FailingExample": "findings",
    "FindingsSummary": "findings",
    "load_findings": "findings",
    "summarize_findings": "findings",
    "PolicySummary": "eval_config",
    "RuleSummary": "eval_config",
    "summarize_policy": "eval_config",
    "render_behavior_description": "eval_config",
    "render_context": "eval_config",
    "build_eval_config": "eval_config",
    "write_eval_config": "eval_config",
    "GuardrailPrompt": "prompt_builder",
    "build_guardrail_prompt": "prompt_builder",
    "AssertLanguageModel": "language_model",
    "build_language_model": "language_model",
    "PolicyArtifacts": "generate",
    "generate_policy": "generate",
    "ValidationCase": "validate",
    "ValidationReport": "validate",
    "validate_policy": "validate",
    "validate_policy_async": "validate",
    "InterceptionBlocked": "guard",
    "activate_policy": "guard",
    "guard_target": "guard",
    "manifest_intervention_points": "guard",
}

from assert_ai.integrations.acs.language_model import ACS_GENERATOR_PINNED_SPEC

# Human-readable install hints per submodule, surfaced when the optional
# dependency that backs a lazy symbol is missing.
_MISSING_DEPENDENCY_HINT = {
    "generate": (
        "The ACS policy generator requires the 'agent-control-spec-generator' package. "
        'From an ASSERT checkout run: pip install "assert-ai[acs]" -r requirements-acs-generator.txt '
        f"(or install '{ACS_GENERATOR_PINNED_SPEC}')."
    ),
    "validate": (
        "ACS policy validation requires the 'agent-control-spec' SDK. "
        'Install the ACS extra with: pip install "assert-ai[acs]"'
    ),
    "guard": (
        "The ACS runtime guard requires the 'agent-control-spec' SDK. "
        'Install the ACS extra with: pip install "assert-ai[acs]"'
    ),
}


def __getattr__(name: str) -> object:
    """Lazily import ACS-backed symbols (PEP 562).

    Keeping these imports lazy means ``import assert_ai.integrations.acs`` and the
    pure findings/prompt helpers work even when the optional ACS packages are not
    installed. The optional dependency is only required when a caller actually
    reaches for ``generate_policy``, ``validate_policy``, or ``guard_target``.
    """
    submodule = _LAZY_EXPORTS.get(name)
    if submodule is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    try:
        module = importlib.import_module(f"{__name__}.{submodule}")
    except ModuleNotFoundError as exc:
        hint = _MISSING_DEPENDENCY_HINT.get(submodule)
        if hint is None:
            raise
        raise ModuleNotFoundError(hint, name=exc.name) from exc
    return getattr(module, name)


def __dir__() -> list[str]:
    return sorted(__all__)
