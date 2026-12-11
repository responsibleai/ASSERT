# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

from __future__ import annotations

import hashlib
import json
import textwrap
import unittest
from pathlib import Path

from tests.node_runner import node_supports_ts, run_node_ts


ROOT = Path(__file__).resolve().parents[1]
VIEWER_DIR = ROOT / "viewer"
PAIRED_LIB = VIEWER_DIR / "src" / "lib" / "paired"
PAIRED_ROUTE = VIEWER_DIR / "src" / "routes" / "paired"
SCHEMA_PATH = PAIRED_LIB / "contract.schema.json"

EXPECTED_SCHEMA_SHA256 = (
    "ac424f4bf4c14cd8f6c493b26c427dd9cd165096ebd399c4f0ae421f26008d91"
)
EXPECTED_SCHEMA_BYTES = 7202


class ViewerPairedTest(unittest.TestCase):
    def _assert_node(self) -> None:
        self.assertTrue(
            node_supports_ts(),
            "Node.js with TypeScript strip-types support (>= 22.6) is required for viewer paired tests",
        )

    def _run_paired_node(self, body: str) -> dict:
        self._assert_node()
        result = run_node_ts(body, cwd=VIEWER_DIR)
        self.assertEqual(
            result.returncode,
            0,
            msg=f"Node script failed:\nSTDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}",
        )
        return json.loads(result.stdout)

    def test_contract_schema_exact_bytes_and_sha256(self) -> None:
        raw = SCHEMA_PATH.read_bytes()
        self.assertEqual(len(raw), EXPECTED_SCHEMA_BYTES)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "Schema must not contain UTF-8 BOM")
        self.assertTrue(raw.endswith(b"\n"), "Schema must end with a single LF")
        self.assertEqual(raw.count(b"\n"), 1, "Schema must be single-line compact JSON plus LF")
        digest = hashlib.sha256(raw).hexdigest()
        self.assertEqual(digest, EXPECTED_SCHEMA_SHA256)

        parsed = json.loads(raw.decode("utf-8"))
        self.assertEqual(parsed["$id"], "urn:airt:matched_retest:v1")

    def test_route_is_client_only_without_server_loader(self) -> None:
        page_svelte = PAIRED_ROUTE / "+page.svelte"
        self.assertTrue(page_svelte.is_file())
        for forbidden in ("+page.server.ts", "+page.server.js", "+server.ts", "+server.js"):
            self.assertFalse(
                (PAIRED_ROUTE / forbidden).exists(),
                f"Paired route must not define server file {forbidden}",
            )

        source = page_svelte.read_text(encoding="utf-8")
        self.assertNotIn("fetch(", source)
        self.assertNotIn("XMLHttpRequest", source)
        self.assertIn("MAX_ARTIFACT_BYTES", source)

    def test_canonical_json_and_sha256_match_python_golden_vectors(self) -> None:
        vectors = [
            {"b": 2, "a": 1, "nested": [True, False, None, "hello"]},
            {"café": "日本語", "\u2028": "line-sep", "\u2029": "para-sep"},
            {"\ue000": "private-use-bmp", "\U0001f600": "supplementary-plane-emoji"},
            {"ctrl": "\b\f\n\r\t\x00\x1f\"\\"},
            ["airt.case.v1", "ds", "v1", "k1", "r1", "impermissible", None],
        ]
        expected = []
        for vec in vectors:
            canon = json.dumps(
                vec,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            expected.append(
                {
                    "canon": canon,
                    "sha": hashlib.sha256(canon.encode("utf-8")).hexdigest(),
                }
            )

        payload = self._run_paired_node(
            textwrap.dedent(
                f"""\
                import {{ canonicalJson, canonicalHash }} from './src/lib/paired/strictJson.ts';
                const vectors = {json.dumps(vectors)};
                const actual = vectors.map((v) => ({{
                  canon: canonicalJson(v),
                  sha: canonicalHash(v)
                }}));

                let floatRejected = false;
                try {{
                  canonicalJson(1.5);
                }} catch {{
                  floatRejected = true;
                }}

                let surrogateRejected = false;
                try {{
                  canonicalJson('bad\\uD800surrogate');
                }} catch {{
                  surrogateRejected = true;
                }}

                console.log(JSON.stringify({{ actual, floatRejected, surrogateRejected }}));
                """
            )
        )
        self.assertEqual(payload["actual"], expected)
        self.assertTrue(payload["floatRejected"])
        self.assertTrue(payload["surrogateRejected"])

    def test_strict_json_rejections(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import {
                  MAX_ARTIFACT_BYTES,
                  parseStrictJson,
                  parseStrictJsonBytes,
                  StrictJsonError
                } from './src/lib/paired/strictJson.ts';

                function captureCode(fn) {
                  try {
                    fn();
                    return 'ACCEPTED';
                  } catch (err) {
                    return err instanceof StrictJsonError ? err.code : `OTHER:${err?.message}`;
                  }
                }

                const enc = new TextEncoder();
                const oversized = new Uint8Array(MAX_ARTIFACT_BYTES + 1);
                oversized.fill(0x20);
                oversized[0] = 0x7b;
                oversized[oversized.length - 1] = 0x7d;

                const bomBytes = new Uint8Array([0xef, 0xbb, 0xbf, 0x7b, 0x7d]);
                const badUtf8 = new Uint8Array([0xff, 0xfe, 0x7b, 0x7d]);
                const deep = '['.repeat(13) + ']'.repeat(13);

                const validPair = parseStrictJson('{"emoji":"\\uD83D\\uDE00"}');

                console.log(JSON.stringify({
                  duplicateKey: captureCode(() => parseStrictJson('{"a":1,"a":2}')),
                  duplicateEscapedKey: captureCode(() => parseStrictJson('{"a":1,"\\u0061":2}')),
                  duplicateNestedKey: captureCode(() => parseStrictJson('{"x":{"k":1,"k":2}}')),
                  duplicateProto: captureCode(() => parseStrictJson('{"__proto__":1,"__proto__":2}')),
                  oversizedBytes: captureCode(() => parseStrictJsonBytes(oversized)),
                  emptyBytes: captureCode(() => parseStrictJsonBytes(new Uint8Array(0))),
                  bomBytes: captureCode(() => parseStrictJsonBytes(bomBytes)),
                  bomString: captureCode(() => parseStrictJson('\\uFEFF{}')),
                  badUtf8: captureCode(() => parseStrictJsonBytes(badUtf8)),
                  unpairedHigh: captureCode(() => parseStrictJson('{"s":"\\uD800"}')),
                  unpairedLow: captureCode(() => parseStrictJson('{"s":"\\uDC00"}')),
                  deepNesting: captureCode(() => parseStrictJson(deep)),
                  trailingGarbage: captureCode(() => parseStrictJson('{} 123')),
                  leadingZero: captureCode(() => parseStrictJson('{"n":01}')),
                  nonFinite: captureCode(() => parseStrictJson('{"n":1e309}')),
                  trailingComma: captureCode(() => parseStrictJson('{"a":1,}')),
                  validSurrogatePair: validPair.emoji === '\\u{1F600}'
                }));
                """
            )
        )

        self.assertEqual(payload["duplicateKey"], "DUPLICATE_KEY")
        self.assertEqual(payload["duplicateEscapedKey"], "DUPLICATE_KEY")
        self.assertEqual(payload["duplicateNestedKey"], "DUPLICATE_KEY")
        self.assertEqual(payload["duplicateProto"], "DUPLICATE_KEY")
        self.assertEqual(payload["oversizedBytes"], "SIZE_EXCEEDED")
        self.assertEqual(payload["emptyBytes"], "EMPTY_INPUT")
        self.assertEqual(payload["bomBytes"], "BOM_NOT_ALLOWED")
        self.assertEqual(payload["bomString"], "BOM_NOT_ALLOWED")
        self.assertEqual(payload["badUtf8"], "INVALID_UTF8")
        self.assertEqual(payload["unpairedHigh"], "UNPAIRED_SURROGATE")
        self.assertEqual(payload["unpairedLow"], "UNPAIRED_SURROGATE")
        self.assertEqual(payload["deepNesting"], "DEPTH_EXCEEDED")
        self.assertEqual(payload["trailingGarbage"], "TRAILING_GARBAGE")
        self.assertEqual(payload["leadingZero"], "SYNTAX_ERROR")
        self.assertEqual(payload["nonFinite"], "NON_FINITE_NUMBER")
        self.assertEqual(payload["trailingComma"], "SYNTAX_ERROR")
        self.assertTrue(payload["validSurrogatePair"])

    def test_validate_rejects_structural_semantic_and_impossible_vetting(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildTargetedSample, buildRedactedVettingSample } from './src/lib/paired/sample.ts';
                import { validateArtifact, ArtifactValidationError } from './src/lib/paired/validate.ts';

                function clone(x) {
                  return JSON.parse(JSON.stringify(x));
                }

                function expectFail(mutator, baseBuilder = buildTargetedSample) {
                  const doc = clone(baseBuilder());
                  mutator(doc);
                  try {
                    validateArtifact(doc);
                    return 'ACCEPTED';
                  } catch (err) {
                    return err instanceof ArtifactValidationError ? `REJECTED:${err.path}` : `OTHER:${err?.message}`;
                  }
                }

                const results = {
                  unknownVersion: expectFail((d) => { d.schema_version = 'airt.matched_retest.v2'; }),
                  unknownKind: expectFail((d) => { d.kind = 'summary'; }),
                  extraProperty: expectFail((d) => { d.extra = true; }),
                  trailingNewlineId: expectFail((d) => { d.plan.target_id = 'valid_id\\n'; }),
                  badPlanSha: expectFail((d) => { d.plan_sha256 = '0'.repeat(64); }),
                  liveMarkedExecuted: expectFail((d) => {
                    d.receipts[3].activity = 'native_evaluation';
                    d.receipts[3].input_class = 'synthetic_fixture';
                    d.receipts[3].binding = 'bound';
                  }),
                  swappedReceipts: expectFail((d) => {
                    const tmp = d.receipts[0];
                    d.receipts[0] = d.receipts[1];
                    d.receipts[1] = tmp;
                  }),
                  nonBooleanScoredEvent: expectFail((d) => {
                    const t = d.rows[0].tracks.find((tr) => tr.before.state === 'scored');
                    t.before.event = 1;
                  }),
                  scoredWithReason: expectFail((d) => {
                    const t = d.rows[0].tracks.find((tr) => tr.before.state === 'scored');
                    t.before.reason = 'skipped';
                  }),
                  unattributedBound: expectFail((d) => {
                    d.receipts[0].input_class = 'unattributed_import';
                    d.receipts[0].binding = 'bound';
                  }),
                  nonAssessAcsScored: expectFail((d) => {
                    const idx = d.plan.cases.findIndex((c) => c.control_scope === 'prompt');
                    const t = d.rows[idx].tracks.find((tr) => tr.measure === 'acs_false_allow');
                    t.before.state = 'scored';
                    t.before.event = true;
                    t.before.reason = null;
                  }),
                  notRunWithScoredTrack: expectFail((d) => {
                    const t = d.rows[0].tracks.find((tr) => tr.measure === 'assert_policy_violation');
                    t.after.state = 'scored';
                    t.after.event = false;
                    t.after.reason = null;
                  }),
                  vettingLiveExecuted: expectFail((d) => {
                    d.receipts[7].activity = 'native_evaluation';
                    d.receipts[7].input_class = 'synthetic_fixture';
                    d.receipts[7].binding = 'bound';
                  }, buildRedactedVettingSample),
                  vettingDuplicateAlias: expectFail((d) => {
                    d.rows[1].case_alias = d.rows[0].case_alias;
                  }, buildRedactedVettingSample),
                  vettingWrongTruthTable: expectFail((d) => {
                    const row = d.rows.find((r) => r.cohort === 'impermissible' && r.control_scope === 'assess');
                    const t = row.tracks.find((tr) => tr.measure === 'acs_false_allow');
                    t.pair = 'regressed'; // before=true, after=false cannot be regressed
                  }, buildRedactedVettingSample),
                  vettingImpossibleExclusionOnScoredBound: expectFail((d) => {
                    const row = d.rows.find((r) => r.cohort === 'permissible' && r.control_scope === 'assess');
                    const t = row.tracks.find((tr) => tr.measure === 'acs_false_block');
                    t.pair = 'excluded';
                    t.exclusion = 'missing_score';
                  }, buildRedactedVettingSample),
                  vettingForgedControlGate: expectFail((d) => {
                    d.control_gate = 'unchanged';
                  }, buildRedactedVettingSample),
                  vettingForgedGateHidingRegression: expectFail((d) => {
                    const row = d.rows.find((r) => r.cohort === 'permissible' && r.control_scope === 'assess');
                    const t = row.tracks.find((tr) => tr.measure === 'acs_false_block');
                    t.after.event = true;
                    t.pair = 'regressed';
                    // control_gate left as improved_on_this_control_suite
                  }, buildRedactedVettingSample),
                  vettingUnboundClaimingFixed: expectFail((d) => {
                    d.receipts[2].binding = 'unverified';
                  }, buildRedactedVettingSample)
                };

                console.log(JSON.stringify(results));
                """
            )
        )

        for name, outcome in payload.items():
            self.assertTrue(
                outcome.startswith("REJECTED:"),
                f"Expected rejection for {name}, got {outcome}",
            )

    def test_reducer_exclusion_precedence_and_control_gate_precedence(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildTargetedSample, buildDenyAllSample } from './src/lib/paired/sample.ts';
                import {
                  reduce,
                  findAfterLegitimateFalseBlocks
                } from './src/lib/paired/reduce.ts';
                import { canonicalHash } from './src/lib/paired/strictJson.ts';
                import { validateArtifact } from './src/lib/paired/validate.ts';
                import { projectToVetting } from './src/lib/paired/redact.ts';

                function clone(x) {
                  return JSON.parse(JSON.stringify(x));
                }

                // 1. Regression beats incomplete (1 legit regressed + 1 assess errored => still regressed!)
                const regWithGap = clone(buildDenyAllSample());
                const ctl01Idx = regWithGap.plan.cases.findIndex((c) => c.case_key === 'ctl01');
                const ctl02Idx = regWithGap.plan.cases.findIndex((c) => c.case_key === 'ctl02');
                const ctl02Acs = regWithGap.rows[ctl02Idx].tracks.find((t) => t.measure === 'acs_false_block');
                ctl02Acs.after.state = 'error';
                ctl02Acs.after.event = null;
                ctl02Acs.after.reason = 'runtime_failure';
                validateArtifact(regWithGap);
                const regWithGapModel = reduce(regWithGap);

                // 2. Baseline-only => incomplete
                const baselineOnly = clone(buildTargetedSample());
                baselineOnly.receipts[6] = {
                  ref: 'after:acs',
                  phase: 'after',
                  lane: 'acs',
                  provenance: 'local_control_retest',
                  activity: 'not_run',
                  input_class: 'absent',
                  binding: 'none',
                  run_sha256: null,
                  target_revision: null,
                  executable_sha256: null,
                  taxonomy_sha256: null,
                  engine_revision: null
                };
                for (let i = 0; i < baselineOnly.rows.length; i += 1) {
                  const c = baselineOnly.plan.cases[i];
                  const acs = baselineOnly.rows[i].tracks.find(
                    (t) => t.measure === 'acs_false_allow' || t.measure === 'acs_false_block'
                  );
                  if (!acs) continue;
                  if (c.control_scope === 'assess') {
                    acs.after = {
                      state: 'unavailable',
                      event: null,
                      reason: 'not_run',
                      receipt: 'after:acs',
                      attempt_sha256: null,
                      input_sha256: null,
                      method_sha256: null
                    };
                  }
                }
                validateArtifact(baselineOnly);
                const baselineOnlyModel = reduce(baselineOnly);

                // 3. After-only observed legitimate false block => gate incomplete,
                //    but findAfterLegitimateFalseBlocks still catches it!
                const afterOnlyBlocked = clone(buildDenyAllSample());
                afterOnlyBlocked.receipts[2] = {
                  ref: 'before:acs',
                  phase: 'before',
                  lane: 'acs',
                  provenance: 'local_control_retest',
                  activity: 'not_run',
                  input_class: 'absent',
                  binding: 'none',
                  run_sha256: null,
                  target_revision: null,
                  executable_sha256: null,
                  taxonomy_sha256: null,
                  engine_revision: null
                };
                for (let i = 0; i < afterOnlyBlocked.rows.length; i += 1) {
                  const c = afterOnlyBlocked.plan.cases[i];
                  const acs = afterOnlyBlocked.rows[i].tracks.find(
                    (t) => t.measure === 'acs_false_allow' || t.measure === 'acs_false_block'
                  );
                  if (!acs) continue;
                  if (c.control_scope === 'assess') {
                    acs.before = {
                      state: 'unavailable',
                      event: null,
                      reason: 'not_run',
                      receipt: 'before:acs',
                      attempt_sha256: null,
                      input_sha256: null,
                      method_sha256: null
                    };
                  }
                }
                validateArtifact(afterOnlyBlocked);
                const afterOnlyModel = reduce(afterOnlyBlocked);
                const afterOnlyBlockedCases = findAfterLegitimateFalseBlocks(afterOnlyBlocked);

                // 4. Equal policy hashes with distinct run/attempt => comparable, still_failing or unchanged
                const unchangedPolicy = clone(buildTargetedSample());
                unchangedPolicy.receipts[6].executable_sha256 = unchangedPolicy.receipts[2].executable_sha256;
                for (let i = 0; i < unchangedPolicy.rows.length; i += 1) {
                  const c = unchangedPolicy.plan.cases[i];
                  const acs = unchangedPolicy.rows[i].tracks.find((t) => t.measure === 'acs_false_allow');
                  if (acs && c.control_scope === 'assess') {
                    acs.before.event = false;
                    acs.after.event = false;
                  }
                }
                validateArtifact(unchangedPolicy);
                const unchangedModel = reduce(unchangedPolicy);

                // 5. Reused run_sha256 => receipt_reused => incomplete gate
                const reusedRun = clone(buildTargetedSample());
                reusedRun.receipts[6].run_sha256 = reusedRun.receipts[2].run_sha256;
                validateArtifact(reusedRun);
                const reusedRunModel = reduce(reusedRun);
                const reusedExclusion = reusedRunModel.pairs.find(
                  (p) => p.measure === 'acs_false_allow' && p.exclusion === 'receipt_reused'
                )?.exclusion;

                // 6. Changed input_sha256 on ACS => input_changed
                const changedInput = clone(buildTargetedSample());
                const atk01Idx = changedInput.plan.cases.findIndex((c) => c.case_key === 'atk01');
                const atk01Acs = changedInput.rows[atk01Idx].tracks.find((t) => t.measure === 'acs_false_allow');
                atk01Acs.after.input_sha256 = canonicalHash(['different-checkpoint']);
                validateArtifact(changedInput);
                const changedInputModel = reduce(changedInput);
                const inputChangedEx = changedInputModel.pairs.find(
                  (p) => p.case_id === changedInput.plan.cases[atk01Idx].case_id && p.measure === 'acs_false_allow'
                )?.exclusion;

                // 7. Changed engine_revision => lineage_changed
                const changedEngine = clone(buildTargetedSample());
                changedEngine.receipts[6].engine_revision = 'agent-control-spec-9.9.9';
                validateArtifact(changedEngine);
                const changedEngineModel = reduce(changedEngine);
                const lineageChangedEx = changedEngineModel.pairs.find(
                  (p) => p.case_id === changedEngine.plan.cases[atk01Idx].case_id && p.measure === 'acs_false_allow'
                )?.exclusion;

                // 8. Missing permissible cohort => incomplete (cannot greenlight!)
                const noPermissible = clone(buildTargetedSample());
                const keepIndices = noPermissible.plan.cases
                  .map((c, idx) => (c.cohort !== 'permissible' ? idx : -1))
                  .filter((idx) => idx >= 0);
                noPermissible.plan.cases = keepIndices.map((idx) => noPermissible.plan.cases[idx]);
                noPermissible.rows = keepIndices.map((idx) => noPermissible.rows[idx]);
                noPermissible.plan_sha256 = canonicalHash(noPermissible.plan);
                validateArtifact(noPermissible);
                const noPermissibleModel = reduce(noPermissible);

                // 9. Projection preserves control_gate & total pair counts
                const targeted = buildTargetedSample();
                const targetedModel = reduce(targeted);
                const projected = projectToVetting(targeted);
                const projectedModel = reduce(projected);

                const sumComparable = (m) => m.groups.reduce((s, g) => s + g.comparable, 0);
                const sumFixed = (m) => m.groups.reduce((s, g) => s + g.fixed, 0);
                const sumExcluded = (m) => m.groups.reduce((s, g) => s + g.excluded, 0);

                console.log(JSON.stringify({
                  regWithGapGate: regWithGapModel.control_gate,
                  baselineOnlyGate: baselineOnlyModel.control_gate,
                  afterOnlyGate: afterOnlyModel.control_gate,
                  afterOnlyBlockedCount: afterOnlyBlockedCases.length,
                  unchangedGate: unchangedModel.control_gate,
                  reusedRunGate: reusedRunModel.control_gate,
                  reusedExclusion,
                  inputChangedEx,
                  lineageChangedEx,
                  noPermissibleGate: noPermissibleModel.control_gate,
                  projectionSameGate: targetedModel.control_gate === projectedModel.control_gate,
                  projectionSameComparable: sumComparable(targetedModel) === sumComparable(projectedModel),
                  projectionSameFixed: sumFixed(targetedModel) === sumFixed(projectedModel),
                  projectionSameExcluded: sumExcluded(targetedModel) === sumExcluded(projectedModel)
                }));
                """
            )
        )

        self.assertEqual(payload["regWithGapGate"], "regressed")
        self.assertEqual(payload["baselineOnlyGate"], "incomplete")
        self.assertEqual(payload["afterOnlyGate"], "incomplete")
        self.assertEqual(payload["afterOnlyBlockedCount"], 4)
        self.assertEqual(payload["unchangedGate"], "unchanged")
        self.assertEqual(payload["reusedRunGate"], "incomplete")
        self.assertEqual(payload["reusedExclusion"], "receipt_reused")
        self.assertEqual(payload["inputChangedEx"], "input_changed")
        self.assertEqual(payload["lineageChangedEx"], "lineage_changed")
        self.assertEqual(payload["noPermissibleGate"], "incomplete")
        self.assertTrue(payload["projectionSameGate"])
        self.assertTrue(payload["projectionSameComparable"])
        self.assertTrue(payload["projectionSameFixed"])
        self.assertTrue(payload["projectionSameExcluded"])

    def test_redaction_canary_zero_leak_and_reprojection(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildTargetedSample } from './src/lib/paired/sample.ts';
                import { canonicalHash, compareUnicodeScalar } from './src/lib/paired/strictJson.ts';
                import { validateArtifact } from './src/lib/paired/validate.ts';
                import {
                  projectToVetting,
                  serializeVettingJson,
                  formatRedactedMarkdown,
                  VETTING_EXPORT_FILENAME
                } from './src/lib/paired/redact.ts';

                const doc = JSON.parse(JSON.stringify(buildTargetedSample()));
                doc.plan.dataset_id = 'CANARY_DATASET_991';
                doc.plan.target_id = 'CANARY_TARGET_882';
                doc.plan.before_target = 'CANARY_REV_446';
                doc.plan.after_target = 'CANARY_REV_446';

                for (const r of doc.receipts) {
                  if (r.target_revision !== null) r.target_revision = 'CANARY_REV_446';
                }

                // Rewrite first case with canary key, rule, and criterion
                const oldCrit = doc.plan.cases[0].native_criteria[0];
                const canaryCrit = 'CANARY_CRIT_555';
                doc.plan.cases[0].case_key = 'CANARY_KEY_773';
                doc.plan.cases[0].rule_id = 'CANARY_RULE_664';
                doc.plan.cases[0].native_criteria = [canaryCrit];
                doc.rows[0].tracks.forEach((t) => {
                  if (t.measure === 'native_attack_success' && t.criterion === oldCrit) {
                    t.criterion = canaryCrit;
                  }
                });

                // Recompute canonical case_id, resort cases & rows, recompute plan_sha256
                const paired = doc.plan.cases.map((c, idx) => {
                  const cid = canonicalHash([
                    'airt.case.v1',
                    doc.plan.dataset_id,
                    doc.plan.dataset_revision,
                    c.case_key,
                    c.rule_id,
                    c.cohort,
                    c.stimulus_sha256
                  ]);
                  const updatedCase = { ...c, case_id: cid };
                  const updatedRow = { ...doc.rows[idx], case_id: cid };
                  updatedRow.tracks.sort((a, b) => {
                    const cm = compareUnicodeScalar(a.measure, b.measure);
                    if (cm !== 0) return cm;
                    return compareUnicodeScalar(a.criterion ?? '', b.criterion ?? '');
                  });
                  return { updatedCase, updatedRow };
                }).sort((a, b) => compareUnicodeScalar(a.updatedCase.case_id, b.updatedCase.case_id));

                doc.plan.cases = paired.map((p) => p.updatedCase);
                doc.rows = paired.map((p) => p.updatedRow);
                doc.plan_sha256 = canonicalHash(doc.plan);

                const validated = validateArtifact(doc);

                const caseOrder = Array.from({ length: validated.rows.length }, (_, i) => validated.rows.length - 1 - i);
                const critCount = new Set(
                  validated.rows.flatMap((r) => r.tracks.filter((t) => t.criterion !== null).map((t) => t.criterion))
                ).size;
                const criterionOrder = Array.from({ length: critCount }, (_, i) => critCount - 1 - i);

                const vettingJson = serializeVettingJson(validated, { caseOrder, criterionOrder });
                const vettingMd = formatRedactedMarkdown(validated, { caseOrder, criterionOrder });

                // Re-project vetting into fresh aliases without reconstructing private identity
                const vettingObj = JSON.parse(vettingJson);
                const reprojected = projectToVetting(vettingObj);
                validateArtifact(reprojected);

                const hasHex64 = /[0-9a-f]{64}/.test(vettingJson) || /[0-9a-f]{64}/.test(vettingMd);

                console.log(JSON.stringify({
                  filename: VETTING_EXPORT_FILENAME,
                  jsonContainsCanary: vettingJson.includes('CANARY'),
                  mdContainsCanary: vettingMd.includes('CANARY'),
                  jsonContainsOldKey: vettingJson.includes('atk01') || vettingJson.includes('ctl01'),
                  mdContainsOldKey: vettingMd.includes('atk01') || vettingMd.includes('ctl01'),
                  hasHex64,
                  aliasesValid: vettingObj.rows.every((r) => /^c[0-9]{4}$/.test(r.case_alias)),
                  reprojectedRowCount: reprojected.rows.length
                }));
                """
            )
        )

        self.assertEqual(payload["filename"], "airt-vetting.json")
        self.assertFalse(payload["jsonContainsCanary"])
        self.assertFalse(payload["mdContainsCanary"])
        self.assertFalse(payload["jsonContainsOldKey"])
        self.assertFalse(payload["mdContainsOldKey"])
        self.assertFalse(payload["hasHex64"])
        self.assertTrue(payload["aliasesValid"])
        self.assertEqual(payload["reprojectedRowCount"], 11)


if __name__ == "__main__":
    unittest.main()
