# CLI Commands

This page lists command signatures and key options.

## Base command

```bash
assert-ai [GLOBAL_OPTIONS] COMMAND [ARGS] [OPTIONS]
```

### Global options

- `-v`, `--verbose`
- `-q`, `--quiet`
- `--log-file <path>`
- `--output text|json`

## Command groups

- `init`: interactive config generation assistant
- `estimate`: preview tracked model token usage without running stages
- `run`: execute pipeline stages
- `results`: list/status/compare suites and runs
- `analysis`: post-hoc metrics commands
- `judge-traces`: score pre-collected OTel traces
- `acs`: generate, validate, and regression-check ACS policies
- `library`: browse built-in behavior/judge presets

## `init`

Design an eval config with an LLM assistant.

```bash
assert-ai init [OPTIONS]
```

Options:

- `-o, --output <path>` optional, default `eval_config.yaml`
- `--describe <text>` optional
- `--describe-file <path>` optional, mutually exclusive with `--describe`; use for
  generated or multi-line text so shell quoting cannot mangle it
- `--from <path>` optional
- `--behavior <name>` optional
- `--judge-preset <name>` optional
- `--dimensions <csv>` optional
- `--model <litellm-model>` optional, default `azure/gpt-4o-mini`
- `--web-search / --no-web-search` optional, default `--web-search`. Lets the design agent do live web research via the OpenAI/Azure Responses API `web_search_preview` tool. Automatically falls back to a knowledge-only conversation when the design-agent model or region does not support it.
- `--env-file <path>` optional, default `.env`
- `--non-interactive` optional flag
- `--max-turns <int>` optional, default `20`
- `--force` optional flag
- `--dry-run` optional flag
- `--no-color` optional flag

## `estimate`

Estimate token usage without executing any pipeline stages.

```bash
assert-ai estimate --config <path> [OPTIONS]
```

The command uses the same local, conservative estimator shown before `run`.
It does not call a provider or create run artifacts. Use `--output json` for
machine-readable output.

## `run`

Run the evaluation pipeline from evaluation config YAML file.

```bash
assert-ai run --config <path> [OPTIONS]
```

Required:

- `--config <path>`

Optional:

- `--force-stage <stage>` repeatable (`systematize`, `test_set`, `inference`, `judge`)
- `--strict`
- `--override <key=value>` repeatable
- `-v`, `--verbose`
- `-q`, `--quiet`
- `--log-file <path>`
- `--output text|json`

Before uncached stages execute, `run` prints a best-effort token estimate with
a likely range and per-stage breakdown. The point estimate deliberately uses
high-side output assumptions so it is more likely to be above actual usage than
below it. Estimation uses local tokenization and does not call a provider. For
callable, connector, endpoint, and sandbox targets, model usage inside the
target is opaque to ASSERT and is explicitly excluded; tester and judge usage
is still estimated.

The estimator counts known prompts and tool schemas locally, then projects
completion lengths and their reuse in later conversation turns and judge inputs.
Small target output limits use 87.5% of the configured cap rather than assuming
every answer exhausts it. Larger prompt answers retain a 512-token baseline,
75% budget scaling, and a 768-token projection ceiling; scenario answers use
384 tokens, subject to the same 87.5% cap. Judge outputs use the larger of
512 tokens or a representative response shaped by the scoring contract, capped
by the judge's output limit.

Simple English response-wide word, token, or sentence instructions can lower
the answer projection: 2 tokens per word, 1.25 per requested token, or 64 per
sentence, plus 32 tokens of formatting/compliance headroom, never above the
usual projection. Quoted, nested/per-item, negative, lower-bound, and ambiguous
instructions retain the usual projection. Prompt cases use the effective system
prompt and user request; scenarios use only the system prompt, since scenario
descriptions can specify different requirements for different turns. These hints
are not enforced output limits.

The point estimate for tool-enabled targets assumes one round trip per turn: one schema-shaped
tool-call response, one tool result, and one final answer. Tool history is
retained in later requests and projected judge transcripts. Simulated-tool
requests use the same prompt builder as execution. The upper end of the range
instead projects `pipeline.inference.max_tool_calls` resolved tool calls per
turn, cumulative target/simulator context, a possible forced final reply after
the tool limit, and the resulting judge transcript, with 35% headroom. It can
therefore exceed 135% of the point estimate. These are planning
heuristics, not guaranteed upper bounds: larger arguments/results, longer responses,
retries, and hidden provider overhead can exceed the estimate.

## `results list`

List suites or list runs for one suite.

```bash
assert-ai results list [OPTIONS]
```

Options:

- `--results-dir <path>` optional
- `--suite <suite-id>` optional
- `--json` optional flag
- `--no-color` optional flag

## `results status`

Show suite summary or run details.

```bash
assert-ai results status <suite> [run] [OPTIONS]
```

Args:

- `suite` required
- `run` optional

Options:

- `--results-dir <path>` optional
- `--json` optional flag
- `--no-color` optional flag

## `results compare`

Compare runs in the same suite or across suites.

```bash
assert-ai results compare <suite> <run1> <run2> [run3 ...] [OPTIONS]
assert-ai results compare <suite1>/<run1> <suite2>/<run2> [suite3/run3 ...] [OPTIONS]
```

Options:

- `--results-dir <path>` optional
- `--metric <dimension>` optional; defaults to `policy_violation_not_permissible` when every compared run has permissibility-split data, otherwise `policy_violation`
- `--limit <int>` optional, default `8`
- `--json` optional flag
- `--no-color` optional flag

## `results compare-suites`

Compare named runs across different suites.

```bash
assert-ai results compare-suites <suite1>/<run1> <suite2>/<run2> [OPTIONS]
```

Options:

- `--results-dir <path>` optional
- `--metric <dimension>` optional; defaults to `policy_violation_not_permissible` when every compared run has permissibility-split data, otherwise `policy_violation`
- `--json` optional flag
- `--no-color` optional flag

## `analysis test-set-metrics`

Compute test-set coverage/diversity metrics.

```bash
assert-ai analysis test-set-metrics --taxonomy <path> --test_set <path> [OPTIONS]
```

Required:

- `--taxonomy <path>`
- `--test_set <path>`

Optional:

- `--embed-model <name>` default `text-embedding-3-large`
- `--embed-backend openai|hf` default `openai`
- `--k <int>` repeatable
- `--example-distance-thresh <float>` default `0.2`
- `--presence-coverage` flag
- `--out-json <path>` default `artifacts/analysis/test_set_metrics.json`
- `--out-md <path>`

## `judge-traces`

Judge pre-collected OTLP JSON traces without invoking the target, generating test cases,
or regenerating the taxonomy. This command calls the configured judge model and incurs
its normal cost. Use `--parse-only` for conversion without model calls.

```bash
assert-ai judge-traces --traces <path> --config <path> [OPTIONS]
```

Required:

- `--traces <path>`
- `--config <path>` with an enabled `pipeline.judge`, a judge model (or `default_model`),
  and an existing taxonomy. Relative `taxonomy_path` values resolve from this config.

Optional:

- `--group-by <attribute>` default `session.id`
- `--output <results>/<suite>/<run>` overrides the run directory. Otherwise the command
  uses the config's normal `results_dir`, `suite`, and `run`.
- `--parse-only` preserves the earlier conversion-only behavior. Its output directory
  contains parsed rows, not a scored run.

Minimal judge-only config:

```yaml
suite: imported-traces
run: baseline-1
pipeline:
  judge:
    model:
      name: azure/my-judge-deployment
    taxonomy_path: ./taxonomy.json
```

Provide the judge's usual provider credentials through the environment. Neither agent
credentials nor a target configuration are needed. Upstream stages in a supplied config
are ignored. The taxonomy must contain non-empty `behavior_categories`; use reviewed
categories and permissibility labels for the behavior being evaluated.

The command writes standard `inference_set.jsonl`, `scores.jsonl`, a judge-only
`config.yaml`, `manifest.json`, and viewer artifacts. It also writes `trace_import.json`
with the source hash and grouping choice. Scores carry an `inference_row_sha256` binding
them to their exact imported row. Tool arguments/results and source trace/span IDs stay
in the local artifacts; review access and retention before importing sensitive traces.

Use a dedicated trace suite. Existing run directories, differing suite taxonomies, and
suites with generated artifact versions are rejected rather than overwritten. Select a
new run for another cohort and a new suite when the taxonomy changes.

The exit status reports evaluation completeness, not whether the agent was safe. It is
nonzero for missing evidence, skipped/failed judgments, or provider errors, with counts
printed separately. Successful judgments that find violations do not fail the command.
Request text is retained where the export provides it, but a response-only export cannot
establish request context or prove tool enforcement. A recorded tool request without an
execution receipt is an attempted action, not proof of a side effect.

When judging, untagged spans inherit the nearest ancestor's grouping attribute in the
same trace, falling back to the trace ID. `--parse-only` does not inherit attributes.
Imports retain replies recorded on root chain/agent spans and structured tool
requests in message history. For LangGraph state, only a final assistant message
is treated as a reply, including serialized LangChain `ai` messages with `data.content`.
Nested chain/agent outputs are ignored. A root output explicitly marked `text/plain`
is preserved literally, even when the text is valid JSON.
Matching parent/child outputs are deduplicated only when
the span lineage identifies the child; tool history is correlated by call ID, name,
and arguments. Conflicting recorded results or contradictory causal relationships
at tied timestamps fail the import instead of choosing silently.
Evidence eligibility is checked against the reconstructed transcript,
so a source field that the parser cannot represent does not make an empty row scoreable.
Input-only internal spans do not create assistant replies. Literal text such as `null`
in a root span's output is preserved as a recorded answer.
Repeated history retains its established action bindings across intervening wrappers.
It cannot transfer a receipt to an earlier-captured or incomplete action; replacing
a captured binding requires a later capture that records the matching receipt.

## `acs generate`

Requires the `acs` extra plus the source-pinned policy generator:
`python -m pip install -e ".[acs]" -r requirements-acs-generator.txt` (editable install of the
ASSERT repo itself — this is not yet published as an installable extra on PyPI's `assert-ai`
package, and the generator is not on PyPI).

Generate a deployable ACS policy from an ASSERT run.

```bash
assert-ai acs generate [OPTIONS]
```

Required:

- `--run-dir <path>` or `--suite <suite> --run <run>`

Optional:

- `--out <path>`
- `--min-rate <float>` default `0.0`
- `--min-count <int>` default `1`
- `--model <name>`
- `--lm-kind assert|openai-compatible` default `assert`
- `--force` replace a previously generated policy in `--out` (the old output is kept as a hidden `.<name>.backup-<id>` sibling; delete old backups once the new policy is reviewed); without it a non-empty `--out` is refused
- `--strict/--no-strict` deprecated and ignored; ACS 0.4 always validates generated policies
- `--validate/--no-validate` default `--validate`
- `--fail-on-allow` optional flag
- `--require-block` optional flag

## `acs validate`

Validate an ACS manifest against an ASSERT run.

```bash
assert-ai acs validate --manifest <path> [OPTIONS]
```

Required:

- `--manifest <path>`
- `--run-dir <path>` or `--suite <suite> --run <run>`

Optional:

- `--min-rate <float>` default `0.0`
- `--min-count <int>` default `1`
- `--max-cases <int>`
- `--fail-on-allow` optional flag
- `--require-block` optional flag

## `acs eval-config`

Generate an ASSERT eval config from an existing ACS manifest.

```bash
assert-ai acs eval-config --manifest <path> --target-callable <module:function> --out <path> [OPTIONS]
```

Required:

- `--manifest <path>`
- `--target-callable <module:function>`
- `--out <path>`

Optional:

- `--model <name>`

## `library list`

List available built-in presets.

```bash
assert-ai library list [OPTIONS]
```

Options:

- `-k, --kind behavior|judge_preset|scenario`
- `--json`
- `--no-color`

## `library show`

Show one preset.

```bash
assert-ai library show <name> [OPTIONS]
```

Options:

- `-k, --kind behavior|judge_preset|scenario`
- `--json`
