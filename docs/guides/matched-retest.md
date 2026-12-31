# Compare recorded evidence without calling a target

Use the matched-retest module when you have stored results and want to know what changed for the **same registered cases**. It reads local files. It does not invoke a target, run a judge, calculate cost, or execute an imported policy. A source receipt reports provenance, not authenticity or permission.

## Try the fictional support pilot

```bash
python -m assert_ai.integrations.retest sample --candidate cap50 --out targeted.json
python -m assert_ai.integrations.retest compare --artifact targeted.json --out checked.json --require-control-gate
python -m assert_ai.integrations.retest reduce checked.json
python -m assert_ai.integrations.retest export checked.json --out airt-vetting.json
python -m assert_ai.integrations.retest project checked.json --markdown
```

The 11-case roster has three assessed impermissible requests and four legitimate controls. Two findings need prompt or application changes; two reliability rows have incomplete evidence. The sample reads **prior local native evaluations of synthetic checkpoints**, not customer measurements. Cap 50 corrected three false allows with no legitimate blocks; cap 20 blocked one of four legitimate cases. Try `sample --candidate deny_all` to see all four blocked. The default `sample` includes only the recorded evidence with a provider stub; it has no local evaluation leg. Recorded text and local checkpoints are separate observations. For fixture recapture from a checkout with the ACS extra, use `PYTHONPATH=. python scripts/capture_retest_pilot.py NEW_DIRECTORY`. This evaluates the shipped template locally, not a workload.

## Inspect your own file, without a roster

```bash
python -m assert_ai.integrations.retest inspect --format sdk_results --input results.json --out inspection.json
python -m assert_ai.integrations.retest validate inspection.json
```

Other formats are `paired_jsonl` (stored paired report) and `assert_scores` (native scores.jsonl). Roles are unassigned, the source is unverified, and there is no matched claim. Completion, a missing judge row, a skip, N/A, a rate limit and a negative boolean are all different. No fixture rows are mixed into your inspection.

## Compare registered cases

```bash
python -m assert_ai.integrations.retest compare --plan plan.json --before before.json --after after.json \
  --out comparison.json --vetting-out airt-vetting.json
```

Create a plan using the packaged `contract.schema.json` definition `plan`. Select one rule from a taxonomy whose categories have a name, definition and boolean `permissible`. Register roles, local scope, criteria, axis and stimulus *before* reviewing verdicts. Use `canonical.H` for JSON identities, `schema.case_id` for each case, and `schema.normalize_plan` before hashing the plan. A transcript stimulus ends immediately before the final assistant reply. Hash exact ordered text, not normalized strings. A checkpoint fingerprints the exact `{source,tool_name,content}` object, not the transcript. The module's `pilot.pilot()` returns a complete in-memory example including plan, checkpoints, and raw-side descriptors.

Each side file is a JSON object with a `sources` array. Use a paired report alone, or SDK and/or native scores with separate bindings. Paths are explicit and relative to the side file; optional companions are null. Example:

```json
{"sources":[{"format":"assert_scores","primary":"scores.jsonl","summary":null,"inference":"inference_set.jsonl","taxonomy":"taxonomy.json","binding":"binding.json","diagnostics":null}]}
```

The private binding has exactly these fields:

- `plan_sha256,run_id,judge_run_id,target_revision,input_class`: the normalized plan digest, source execution ID, independent judge execution ID or null, pinned target revision or null, and provenance. Do not invent immutable run IDs. Use `owner_recorded` only with documented source provenance.
- `files`: exact byte SHA-256 or null for each of `primary,summary,inference,taxonomy,diagnostics`. This detects edits and mixups, not operator forgery.
- `map`: one `{case_key,type,id,selector,stimulus_sha256,checkpoint_sha256}` per source-to-case association. Types are `sdk`, `paired`, or `native`. The selector is the exact native score type for native rows, null otherwise. No positional joins.
- `methods`: one descriptor per known measurement: `measure,criterion,producer,producer_revision,rubric,rubric_revision,config_revision,taxonomy_sha256`. Keep unknown terms null. Unsafe original criterion names map to `"k:" + H(name)`. Do not trust a summary flag as a substitute for source bytes.

When you supply a paired summary, the judge lane also requires `integrity.manifest_taxonomy_matches`, `integrity.judge_taxonomy_verification.verified` and `integrity.transcript_verification.verified` to be true. The older `taxonomy_verified` field covered only the manifest. Incomplete or legacy verification preserves verdicts but leaves the judge lane unverified, without changing the independent producer results.

On `axis=none`, only independent judge repeats are comparable, not repeated native producer results. The scored rows must report a `judge_run_id` matching the binding. For a paired row this field can also be inside `assert_judge`; a generic `run_id` does not identify a judge execution. Historical files without that ID retain their verdicts but do not establish independent attempts. Changing a sidecar ID or reformatting a recording does not make it a rerun. A tool-call transcript that cannot be fingerprinted as text also retains its verdict without becoming bound. When joining SDK and native scores, supplied transcripts must agree, including the producer tuple encoded by a paired-style `rt_` ID when available.

A diagnostic companion is `{run_id,primary_sha256,entries}`. Each entry names one matching `type,id,selector,measure,criterion,http_status`. Only a numeric HTTP 429 attributable to that measurement is a throttle. Diagnostics may refine an unspecified failure, but cannot contradict an explicit HTTP error or a scored verdict. A failed upload or transport admission is not a set of case results. Use a new plan for changed criteria or roles. Input is capped at 16 cases, eight criteria, 12 nesting levels, 256 KiB per source set and 1 MiB per command.

Read single-phase counts as events / scored. For changes, use the *paired* denominator and keep exclusions visible. A negative result is still valid evidence: `compare` writes valid artifacts but exits 3 on a regression or observed candidate legitimate block, even with no baseline. `--require-control-gate` also exits 3 without a complete unchanged or improved local control suite. Exit 2 means invalid input or I/O failure; files are never overwritten. Validating or projecting a file does not approve it for release.

Keep raw sources, bindings and private comparisons local. Even transcript-free IDs and content digests can be sensitive. Export only the rebuilt `airt-vetting.json` (or `airt-vetting.md` with `--markdown`) after review. Aliases are freshly assigned; an exported comparison claim cannot be independently rebound without the private inputs. Nothing is uploaded or shared automatically.
