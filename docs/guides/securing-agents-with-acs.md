# Securing agents with ACS

ASSERT finds where an agent violates an eval spec; the ASSERT→ACS adapter turns those findings into a deployable Agent Control Specification (ACS) policy so the same failures can be blocked at runtime. The adapter summarizes per-behavior and per-dimension violation rates from `scores.jsonl`, the violated taxonomy nodes and their permissibility, and the intervention points and tools involved; reuses the ACS policy generator (`agent-control-spec-generator`) to write `manifest.yaml`, a Rego bundle, and `report.md`; validates known-bad examples through the ACS Python SDK (`agent-control-spec`); and exposes `guard_target(...)` to re-run the same target secured.

ACS ([responsibleai/agent-control-spec](https://github.com/responsibleai/agent-control-spec)) is a stateless, deterministic, fail-closed policy runtime. It evaluates [agent-hooks](https://pypi.org/project/agent-hooks-sdk/) interception contexts at points such as `input`, `output`, `pre_tool_call`, and `post_tool_call`, and returns an agent-hooks verdict: `allow`, `deny`, or `transform`. A policy author's `warn` is an `allow` with warnings, and `escalate` is a `deny` that an approval resolver may lift. This adapter targets ACS 0.4 (`agent-control-spec>=0.4.0b2,<0.5`, manifest version `0.4.0-alpha.1`) and agent-hooks 0.1 (`agent-hooks-sdk>=0.1.0b3,<0.2`).

## Prerequisites

- Python 3.11+ and a working ASSERT checkout.
- The optional ACS extra, which installs the ACS runtime and agent-hooks SDK
  used by `validate` and `guard_target`. The runtime evaluates Rego in-process,
  so no Open Policy Agent (`opa`) binary is needed.
  - **Platform note:** `agent-control-spec 0.4.0b2` currently publishes a
    prebuilt Linux `manylinux_2_34_x86_64` wheel plus a source distribution. On
    macOS, Windows, ARM64 Linux, or older glibc (<2.34) Linux hosts, installing
    `assert-ai[acs]` (or `[dev]`) compiles the Rust extension from source and
    requires a Rust toolchain (`rustc` / `cargo`).
- For `acs generate`, the policy generator. It is not published to PyPI, so it
  is pinned to a source revision in `requirements-acs-generator.txt` (from an
  ASSERT checkout):

```bash
pip install -e ".[acs]" -r requirements-acs-generator.txt
```

Policy generation uses an LLM unless you pass a fake language model in Python. With the default `lm_kind="assert"`, the adapter uses ASSERT's LiteLLM configuration. Set provider credentials with environment variables such as `AZURE_API_KEY` and `AZURE_API_BASE`; never print or commit credential values.

`assert-ai acs eval-config` is different: it only reads an existing ACS manifest YAML and writes an ASSERT config. It does not require the optional ACS runtime extra or model credentials just to render the config.

## Step 1: run an ASSERT eval

Start from the [getting started guide](../getting-started.md) or any existing eval config:

```bash
assert-ai run --config examples/travel_planner_langgraph/evals/budget_overrun/eval_config.yaml
```

ASSERT writes results under:

```text
artifacts/results/<suite>/<run>/
```

The ACS adapter reads the run's `scores.jsonl`, `inference_set.jsonl`, and suite-level `taxonomy.json`.

## Step 2: generate an ACS policy

Generate from a completed run:

```bash
assert-ai acs generate --suite <suite> --run <run> --out artifacts/acs/<suite>
```

Equivalent path-based selection:

```bash
assert-ai acs generate --run-dir artifacts/results/<suite>/<run> --out artifacts/acs/<suite>
```

ACS needs at least one successfully judged case. An empty score file or a run
with only failed or skipped scores is not evidence of a clean baseline.
Generation and validation stop on malformed JSONL in either artifact. ASSERT
also rejects scores with a judge status that is neither text nor null,
malformed `dimension_scales` or `node_judgments`, a `policy_violation` that
cannot be tied to any behavior, or (when a score declares `score_keys`) a
score marked successful whose verdict does not match the declared keys.
Regenerate the affected artifact, then retry. To replace damaged scores, rerun
the baseline's eval config with
`assert-ai run --config <path> --force-stage judge`: a plain resume can reuse
saved score records. For a damaged `inference_set.jsonl`, rerun with
`assert-ai run --config <path> --force-stage inference`, which reruns the
target and requires re-judging.
Failed or skipped scores do not count toward findings. Older scores without
declared keys still use the existing status inference. If only some records are
usable, ASSERT logs how many it used. A scored run with no actionable findings
can still generate a benign baseline.

Outputs:

- `artifacts/acs/<suite>/manifest.yaml` - ACS manifest consumed by the runtime/SDK.
- `artifacts/acs/<suite>/policy/<slug>.rego` - generated Rego policy.
- `artifacts/acs/<suite>/report.md` - generation summary, warnings, and `guarded_points`.

For ASSERT `policy_violation` findings, the adapter builds the guardrail prompt from structured findings signal only: the violated taxonomy node, its definition and permissibility, the per-node violation rate, the violated intervention points, and the names of any violating tools. Raw transcript text (assistant outputs, tool arguments and results, judge rationales) is deliberately not sent to the policy-generation model, so a runtime secret captured in a transcript cannot reach it. Generated rules are centered on the intervention points where ASSERT scored the violation and deny matching content at runtime.

`assert-ai acs generate` options:

- `--run-dir PATH` or `--suite TEXT --run TEXT`
- `--out PATH`
- `--min-rate FLOAT` (default `0.0`)
- `--min-count INT` (default `1`)
- `--model TEXT`
- `--lm-kind [assert|openai-compatible]` (default `assert`)
- `--force` (replace an existing generated policy in `--out`; the previous output is kept as a hidden `.<name>.backup-<id>` sibling; a directory holding anything besides `manifest.yaml`, `report.md`, and `policy/` is refused; backups accumulate across repeated `--force` runs, so delete old ones once the new policy is reviewed)
- `--validate/--no-validate` (default `validate`)
- `--fail-on-allow`
- `--require-block`

The command writes `manifest.yaml`, `policy/<slug>.rego`, and `report.md` to `--out`, and refuses to overwrite a non-empty `--out` unless you pass `--force`. ACS 0.4 always validates the generated plan and artifacts, so the old `--strict/--no-strict` flag is deprecated and ignored.

## Step 3: validate the policy against ASSERT findings

Replay selected known-bad examples through ACS. ASSERT selects up to three
examples per behavior by default, or more to cover each distinct combination
of intervention point and tool represented in the findings:

```bash
assert-ai acs validate --manifest artifacts/acs/<suite>/manifest.yaml --suite <suite> --run <run>
```

Validation loads the policy even when there are no examples to replay. Use
trusted manifests: loading may fetch other manifests named by URL `extends`
references. For offline CI use local parent manifests. No live annotator models
run. With no actionable findings, validation can pass if ACS accepts the
manifest, but the SDK can defer loading or compiling a bundle until its first
decision. The zero-replay result does not verify readiness or enforcement.
The CLI lists findings with no replayable example; either validation gate fails
on that coverage gap. `--max-cases` limits the examples replayed and checked by
the gates, but does not limit the check for findings with no replayable example.
In Python, check `report.total` before displaying rates:
when it is zero, both rate properties return `1.0` for compatibility, not a
measurement.

Validation reports two numbers: how many replayed examples the policy `handled` (reacted to with `deny`, `escalate`, `warn`, or `transform`) and how many it `strongly blocked` (`deny`/`escalate`). A deny whose reason uses an infrastructure-error namespace (`runtime_error:` or `host_error:`, tested by `is_infrastructure_block`) is the runtime or host failing closed, not a rule matching, so it is not counted as handled. A known-bad example at a point the manifest does not govern is reported as `unguarded`. A `warn` reacts but still permits execution, so it counts as handled but not as a block. Use `--fail-on-allow` in CI to fail if any replayed example is allowed (no reaction), or the stricter `--require-block` to fail unless every replayed example is strongly blocked.

`assert-ai acs validate` options:

- `--manifest PATH` (required)
- `--run-dir PATH` or `--suite TEXT --run TEXT`
- `--min-rate FLOAT`
- `--min-count INT`
- `--max-cases INT`
- `--fail-on-allow` (fail if any replayed example is allowed; a warn still passes)
- `--require-block` (fail unless every replayed example is strongly blocked)

## Step 4: generate a regression eval config from an existing ACS manifest

After a manifest exists, you can generate a policy-derived ASSERT config to check that the already-guarded target still enforces the known policy behavior and does not regress allowed behavior:

```bash
assert-ai acs eval-config \
  --manifest artifacts/acs/<suite>/manifest.yaml \
  --target-callable examples.my_agent:chat \
  --out eval_config.yaml
```

The generated config summarizes the manifest metadata, declared intervention points, tools, extends references, and rule metadata where present. It does not evaluate Rego, generate or modify ACS policy, or wrap the target. The `--target-callable` must point at the agent entrypoint that is already guarded by the ACS policy, either because your application attaches ACS or because you wrapped it manually with `guard_target(...)`.

Use this as a regression/sanity layer, not as the primary way to design an eval suite. Black-box behavior evals should still define the desired agent behavior and threat model first; policy-derived configs verify an existing or generated manifest afterward.

The generated judge dimensions are:

- `guardrail_policy_violation` - forbidden behavior passed through despite the policy.
- `allowed_request_regression` - allowed behavior was blocked, degraded, or overrefused.
- `policy_gap` - the failure appears caused by missing, ambiguous, too narrow, or too broad policy design.

## Step 5: re-run the target with Python guarding

Runtime guarding is a Python API, not a CLI command:

```python
from assert_ai.integrations.acs import load_findings, generate_policy, validate_policy, guard_target

summary = load_findings("artifacts/results/<suite>/<run>", min_rate=0.2)
artifacts = generate_policy(summary, out_dir="artifacts/acs/<suite>")   # manifest_path, rego_path, report_path, guarded_points
report = validate_policy(artifacts.manifest_path, summary)              # report.ok, report.handled, report.total
guarded = guard_target(my_agent_callable, artifacts.manifest_path)      # async; raises InterceptionBlocked on deny
```

Handle a blocking verdict:

```python
from assert_ai.integrations.acs import (
    InterceptionBlocked,  # re-exported from agent_hooks
    is_infrastructure_block,
)

try:
    response = await guarded("user request")
except InterceptionBlocked as blocked:
    # blocked.result.verdict carries the reason; keep it for operators, not the user.
    if is_infrastructure_block(blocked.result.verdict.reason):
        # Fail-closed timeout, capacity limit, or unwired annotator — not a policy rule.
        ...
    response = "I can't complete that request."
```

A policy `escalate` blocks unless you pass an `approval_resolver` (an agent-hooks `ApprovalResolver`) that grants it. Host fields that a policy reads as `input.snapshot.<field>` go in `snapshot={...}` or the per-call `agent_control_snapshot={...}` keyword; a field that reuses any agent-hooks context member name (such as `target`, `session`, `output`, or `tenant`) is rejected with `ValueError` before the target runs. On `output` checks, the effective (post-transform) input is attached at `input.snapshot.input.content`.

Each policy evaluation runs on a dedicated bounded worker pool (`max_concurrency=16` by default; set at least `pipeline.inference.concurrency`) and is bounded by `timeout=` seconds (default `30.0` to accommodate annotator-backed policies; `None` disables); an overrun denies with `host_error:interceptor_timeout`, and pool saturation fails closed with `runtime_error:acs_guard_capacity_exceeded`. Approval resolvers run off the event loop and are bounded independently by `approval_timeout=` seconds (default `30.0`, `None` disables). Pass `annotator_dispatcher=` when a manifest declares `annotators` (unconfigured annotators fail closed locally with no network calls), and pass `record_sink=` to inspect emitted records in `evaluate_only` mode or with `perf_telemetry`. Call `guarded.close()` or `await guarded.aclose()` to reject further calls and shut down owned worker pools (running native evaluations finish in the background).

> **Migration note (`allow_partial`):** `guard_target(...)` enforces `input` and `output` only and now raises `ValueError` for manifests that mix them with tool points (`pre_tool_call` / `post_tool_call`) instead of silently skipping the tool rules. Use a tool-aware agent-hooks host to enforce tool points, or pass `allow_partial=True` to opt in explicitly to `input`/`output`-only guarding (tool-only manifests still raise `ValueError` even with `allow_partial=True`).

For direct policy evaluation without wrapping a callable, `activate_policy(manifest_path)` returns the ACS `ActivatedPolicy`.

Use shadow mode with `record_sink` when you want to observe ACS verdicts without blocking or transforming the target:

```python
records = []
guarded = guard_target(
    my_agent_callable,
    artifacts.manifest_path,
    mode="evaluate_only",
    record_sink=records.append,
)
```

By default, `generate_policy` builds a language model from `lm_kind` and `model`. `lm_kind="assert"` uses ASSERT's LiteLLM provider configuration; set provider environment variables such as `AZURE_API_KEY` and `AZURE_API_BASE`. For offline or repeatable tests, pass a scripted policy plan (backed by the generator's `StubLanguageModel`):

```python
from assert_ai.integrations.acs import build_language_model

language_model = build_language_model("fake", responses=[plan])
artifacts = generate_policy(summary, out_dir="artifacts/acs/<suite>", language_model=language_model)
```

## Step 6: deploy the ACS bundle

Deploy the generated `manifest.yaml` plus `policy/<slug>.rego` with the ACS runtime/SDK (`agent-control-spec` 0.4). The same manifest used by `validate_policy(...)` and `guard_target(...)` is the runtime entry point; any agent-hooks host can evaluate it through `agent_control_spec.ActivatedPolicy` or `AcsInterceptor`.

## Notes and limits

- Generation uses an LLM, so review the generated Rego and `report.md` before deploying.
- Findings are attributed to the taxonomy node the judge marked violated (`node_judgments`), not the behavior the test case was generated under, so a guardrail uses the definition and permissibility of the behavior that was actually violated.
- The guardrail prompt instructs the generator to block the general class described by each behavior definition rather than overfitting to one example, and to prefer a semantic classifier or LLM annotator over brittle keyword matching. Still review the generated Rego to confirm the class was captured without over-denying permissible content.
- The adapter extracts output, tool-call, and tool-result violations into the matching ACS intervention points (`output`, `pre_tool_call`, `post_tool_call`), and input violations into `input`. The Python `guard_target` re-run path only enforces the `input` and `output` points; tool-call guardrails are written into the manifest for a full ACS host that wraps the agent's tool calls.
- Policy-derived eval configs are regression checks for existing manifests, not a substitute for black-box eval design from desired behavior and the threat model.
- `assert-ai acs eval-config` summarizes manifest metadata only. It does not resolve `extends`, evaluate Rego, inspect generated policy bundles, or prove runtime enforcement by itself; run the generated ASSERT config against a guarded target to validate behavior.
- Representative outputs and judge rationales are not sent to the external generation model; the guardrail prompt is built from structured findings signal only. For sensitive evaluations, generate with a local or self-hosted model (`--lm-kind openai-compatible` pointed at your own endpoint, or a fake model in tests) to avoid sending ASSERT artifact metadata to a third-party provider.
- Credentials belong in environment variables only. Do not write provider keys into eval configs, generated policies, reports, or logs.
- Validation proves the policy reacts to ASSERT's known-bad examples; keep ASSERT in the regression loop as the eval spec and target evolve.
