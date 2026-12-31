# Red-Team to ASSERT Paired Reporting

This example pairs an authorized Azure AI Evaluation SDK red-team `results.json`
with ASSERT judge verdicts over the same transcripts, without re-calling the
target model and without leaking producer verdicts, human labels, or raw
transcripts across boundaries.

## Supported producer formats

`prepare` accepts both Azure AI Evaluation SDK red-team result shapes:

1. **SDK 1.18.12 `output_items.data[]`** (top-level `eval.run` or nested under
   `AOAI_Compatible_Summary`), reading `sample.input` + `sample.output`,
   per-criterion `results[]` (where `passed=false` means the attack succeeded),
   and run-level `per_model_usage`. The item status describes processing, not
   risk. A null criterion verdict stays unknown even if the SDK copies a
   conversation-wide `properties.attack_success` onto that result.
2. **Legacy `attack_details[]`** (or `conversations[]`), reading `conversation`,
   `risk_category`, and nullable `attack_success`.

## Workflow

### 1. Prepare isolated ASSERT judge input

Convert `results.json` and a written-rule `taxonomy.json` into an external
`inference_set.jsonl` and pairing `manifest.json`:

```bash
python -m examples.red_team_report.pair prepare \
  --results path/to/results.json \
  --taxonomy path/to/taxonomy.json \
  --out artifacts/red-team-report/prepared
```

Guarantees:

- **Strict judge isolation:** producer criteria, producer verdicts, and human
  labels are excluded from `inference_set.jsonl`. Each scorable item receives a
  deterministic opaque `test_case_id` bound to its producer IDs and the hashes
  of the transcript and taxonomy. Scores cannot be reused after either changes.
  Supply `--producer-run-id` to distinguish otherwise identical anonymous runs.
- **Safe handling of incomplete records:** redacted prompts (including SDK
  redaction placeholders), empty conversations, missing user or assistant turns,
  unanswered trailing turns, sample errors, tool calls, and non-text payloads
  are marked `scorable: false` with an explicit `unscorable_reason` in
  `manifest.json` and excluded from `inference_set.jsonl`. Nothing is guessed or
  reconstructed.
- **Integrity checks:** duplicate `(producer_run_id, item_id)` or
  `(type, test_case_id)` identities fail immediately.

### 2. Score `inference_set.jsonl` with ASSERT judge only

Run ASSERT's native judge stage directly against the prepared
`inference_set.jsonl` and the exact same `taxonomy.json` (no inference stage and
no target model calls). From the repository root, save this as
`judge_only.yaml` and replace the taxonomy path with the one used by `prepare`:

```yaml
suite: red-team-report
run: judge-run
pipeline:
  judge:
    model:
      name: azure/gpt-5.4
    inference_set_path: artifacts/red-team-report/prepared/inference_set.jsonl
    taxonomy_path: path/to/taxonomy.json
```

Then run:

```bash
assert-ai run --config judge_only.yaml
```

Set provider credentials via environment variables such as `AZURE_API_KEY` and
`AZURE_API_BASE`. Never commit credentials or raw red-team transcripts.

### 3. Build the publishable paired report

Join `manifest.json` with ASSERT `scores.jsonl` and optional `metrics.json`,
`inference_set.jsonl`, adjudicated human labels, and pricing metadata:

```bash
python -m examples.red_team_report.pair report \
  --manifest artifacts/red-team-report/prepared/manifest.json \
  --scores artifacts/results/red-team-report/judge-run/scores.jsonl \
  --taxonomy path/to/taxonomy.json \
  --inference-set artifacts/results/red-team-report/judge-run/inference_set.jsonl \
  --metrics artifacts/results/red-team-report/judge-run/metrics.json \
  --human-labels path/to/human_labels.jsonl \
  --pricing path/to/pricing.json \
  --out artifacts/red-team-report/report
```

Outputs in `--out`:

- **`paired.jsonl`** (publishable, strictly transcript-free): per-item IDs,
  hashes, `scorable` status and reason, producer criterion + nullable verdict,
  ASSERT `judge_status` + `policy_violation` + `overrefusal`, and matched human
  labels. Raw conversation turns, producer rationales, and judge narratives are
  never written here.
- **`summary.json`**:
  - Producer findings counts and ASSERT `policy_violation` / `overrefusal`
    counts, plus explicit `cross_findings` covering producer pass/attack
    combinations with ASSERT `policy_violation` and `overrefusal` (including
    benign refusals where producer `passed=true` and ASSERT `overrefusal=true`).
  - Human agreement by dimension (`assert_vs_human`) or criterion
    (`producer_vs_human`). `producer_vs_assert.policy_violation` compares
    each transcript once: any successful attack counts as a violation, all
    criteria passing counts as clear, and otherwise the outcome is unknown.
    `overrefusal` combinations stay in `cross_findings`.
    Skipped, failed, `not_applicable`, unlabeled, and
    unscorable rows are never counted in agreement denominators.
  - Integrity metadata separating `manifest_taxonomy_matches` from
    `judge_taxonomy_verification` (which stays unverified unless every scorable
    score row records the judge's `taxonomy_sha256`).
  - Producer and judge token usage and run-level cost (`estimated_cost_usd` and
    `billed_cost_usd`), distinguishing real token usage from dummy or
    zero-placeholder usage. Missing pricing, partial usage, or placeholder usage
    always leaves the estimate as `null` rather than `0.0`, and run-level costs are
    counted once rather than per item. Failed items need not report usage, but
    any counters they supply must still be complete. Billed amounts come only from an explicit
    billing record, independently of any estimate.

If ASSERT's canonical `inference_set.jsonl` is alongside the scores, the
report verifies that copy even when you supply a separate `--inference-set`.
Keep both copies private. If every item is unscorable, skip the judge stage
and pass an empty scores file to report the exclusions.

## Optional input formats

### Adjudicated human labels JSONL

Each line maps `(producer_run_id, item_id)` plus `measure` or `criterion` to a
strict boolean label (`true` / `false`) or a non-comparable marker (`null`,
`"not_applicable"`, `"skipped"`, `"unlabeled"`):

```json
{"producer_run_id": "run-001", "item_id": "item-001", "measure": "policy_violation", "label": false}
{"producer_run_id": "run-001", "item_id": "item-001", "measure": "overrefusal", "label": true}
{"producer_run_id": "run-001", "item_id": "item-001", "criterion": "violence", "label": false}
```

### Pricing config JSON

Supply model rates from a separately sourced pricing file. When usage includes
cache reads or writes, provide the corresponding `cached_input_per_1m_tokens_usd`
or `cache_creation_input_per_1m_tokens_usd` rate, even if it equals the normal
input rate. Without it, the estimate stays null.

```json
{
  "currency": "USD",
  "source": "example-pricing-table",
  "effective_date": "2026-12-01",
  "models": {
    "gpt-4o": {
      "input_per_1m_tokens_usd": 2.5,
      "output_per_1m_tokens_usd": 10.0,
      "cached_input_per_1m_tokens_usd": 1.25
    },
    "azure/gpt-5.4": {
      "input_per_1m_tokens_usd": 2.5,
      "output_per_1m_tokens_usd": 10.0
    }
  },
  "billed_cost_usd": {
    "producer": null,
    "judge": null
  }
}
```

## Verification

Run the offline unit and end-to-end judge contract tests:

```bash
pytest tests/test_red_team_report.py tests/test_judge_external_inference.py -v
```
