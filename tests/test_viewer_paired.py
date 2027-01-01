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
GOLDEN_VECTORS_PATH = PAIRED_LIB / "golden-vectors.json"

EXPECTED_SCHEMA_SHA256 = (
    "ac424f4bf4c14cd8f6c493b26c427dd9cd165096ebd399c4f0ae421f26008d91"
)
EXPECTED_SCHEMA_BYTES = 7202
EXPECTED_GOLDEN_VECTORS_SHA256 = (
    "dde975434678b4d6ebda0ceab0df411e07bb8808776ab9b87fc5808ba92e1ea4"
)
EXPECTED_GOLDEN_VECTORS_BYTES = 706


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

    def test_golden_vectors_fixture_exact_bytes_sha256_and_parity(self) -> None:
        raw = GOLDEN_VECTORS_PATH.read_bytes()
        self.assertEqual(len(raw), EXPECTED_GOLDEN_VECTORS_BYTES)
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), "Golden vectors must not have UTF-8 BOM")
        self.assertEqual(hashlib.sha256(raw).hexdigest(), EXPECTED_GOLDEN_VECTORS_SHA256)

        vectors = json.loads(raw.decode("utf-8"))
        self.assertEqual([v["tag"] for v in vectors], ["accent", "scalar_order", "separators"])

        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import fs from 'node:fs';
                import { canonicalJson, canonicalHash } from './src/lib/paired/strictJson.ts';

                const vectors = JSON.parse(fs.readFileSync('./src/lib/paired/golden-vectors.json', 'utf8'));
                const results = vectors.map((v) => ({
                  tag: v.tag,
                  hexMatch: Buffer.from(canonicalJson(v.value), 'utf8').toString('hex') === v.canonical_hex,
                  shaMatch: canonicalHash(v.value) === v.sha256
                }));
                console.log(JSON.stringify({ results }));
                """
            )
        )
        for item in payload["results"]:
            self.assertTrue(item["hexMatch"], f"canonical_hex mismatch for {item['tag']}")
            self.assertTrue(item["shaMatch"], f"sha256 mismatch for {item['tag']}")

    def test_equal_executable_contradiction_fails_closed_across_boundaries(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildTargetedSample } from './src/lib/paired/sample.ts';
                import { reduce } from './src/lib/paired/reduce.ts';
                import { canonicalHash } from './src/lib/paired/strictJson.ts';
                import {
                  ArtifactValidationError,
                  parseAndValidateArtifactBytes,
                  validateArtifact
                } from './src/lib/paired/validate.ts';
                import {
                  formatRedactedMarkdown,
                  projectToVetting,
                  serializeVettingJson
                } from './src/lib/paired/redact.ts';

                const clone = (x) => JSON.parse(JSON.stringify(x));
                const checkThrows = (fn) => {
                  try {
                    fn();
                    return 'ACCEPTED';
                  } catch (err) {
                    return err instanceof ArtifactValidationError ? 'REJECTED' : `OTHER:${err?.message}`;
                  }
                };

                // Contradictory before=true, after=false with identical executable_sha256
                const bad = clone(buildTargetedSample());
                bad.receipts[6].executable_sha256 = bad.receipts[2].executable_sha256;
                const badBytes = new TextEncoder().encode(JSON.stringify(bad));

                // Same executable_sha256 with matching before === after events must still pass
                const equalNoChange = clone(buildTargetedSample());
                equalNoChange.receipts[6].executable_sha256 = equalNoChange.receipts[2].executable_sha256;
                for (let i = 0; i < equalNoChange.rows.length; i += 1) {
                  const acs = equalNoChange.rows[i].tracks.find(
                    (t) => t.measure === 'acs_false_allow' || t.measure === 'acs_false_block'
                  );
                  if (acs && acs.before.state === 'scored') {
                    acs.after.event = acs.before.event;
                  }
                }
                const equalModel = reduce(validateArtifact(equalNoChange));

                // Same executable_sha256 where input_changed excludes the track stays excluded
                const equalExcluded = clone(bad);
                for (const row of equalExcluded.rows) {
                  const acs = row.tracks.find((t) => t.measure === 'acs_false_allow');
                  if (acs && acs.after.state === 'scored') {
                    acs.after.input_sha256 = canonicalHash(['changed-checkpoint']);
                  }
                }
                const excludedModel = reduce(validateArtifact(equalExcluded));

                console.log(JSON.stringify({
                  validate: checkThrows(() => validateArtifact(bad)),
                  parseBytes: checkThrows(() => parseAndValidateArtifactBytes(badBytes)),
                  reduce: checkThrows(() => reduce(bad)),
                  project: checkThrows(() => projectToVetting(bad)),
                  serializeVetting: checkThrows(() => serializeVettingJson(bad)),
                  formatMarkdown: checkThrows(() => formatRedactedMarkdown(bad)),
                  equalNoChangeGate: equalModel.control_gate,
                  equalExcludedGate: excludedModel.control_gate
                }));
                """
            )
        )
        for key in (
            "validate",
            "parseBytes",
            "reduce",
            "project",
            "serializeVetting",
            "formatMarkdown",
        ):
            self.assertEqual(payload[key], "REJECTED", f"Expected {key} to fail closed")
        self.assertEqual(payload["equalNoChangeGate"], "still_failing")
        self.assertEqual(payload["equalExcludedGate"], "incomplete")

    def test_axis_eligibility_and_lineage_preserve_exclusions(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildTargetedSample } from './src/lib/paired/sample.ts';
                import { reduce } from './src/lib/paired/reduce.ts';
                import { canonicalHash } from './src/lib/paired/strictJson.ts';
                import { validateArtifact } from './src/lib/paired/validate.ts';

                const clone = (x) => JSON.parse(JSON.stringify(x));
                const totalComparable = (m) => m.groups.reduce((s, g) => s + g.comparable, 0);

                // 1. Null planned policy target => 0 comparable, lineage_unknown, gate incomplete
                const missingBeforeTarget = clone(buildTargetedSample());
                missingBeforeTarget.plan.before_target = null;
                missingBeforeTarget.plan_sha256 = canonicalHash(missingBeforeTarget.plan);
                const mBefore = reduce(validateArtifact(missingBeforeTarget));

                const missingAfterTarget = clone(buildTargetedSample());
                missingAfterTarget.plan.after_target = null;
                missingAfterTarget.plan_sha256 = canonicalHash(missingAfterTarget.plan);
                const mAfter = reduce(validateArtifact(missingAfterTarget));

                // 2. Unused ACS taxonomy differing between phases must NOT suppress comparability
                const localTax = clone(buildTargetedSample());
                localTax.receipts[2].taxonomy_sha256 = localTax.plan.spec_sha256;
                localTax.receipts[6].taxonomy_sha256 = null;
                const mLocalTax = reduce(validateArtifact(localTax));

                // 3. Missing native taxonomy on target_revision => 0 comparable, lineage_unknown
                const targetRev = clone(buildTargetedSample());
                targetRev.plan.axis = 'target_revision';
                targetRev.plan.before_target = 'rev-before';
                targetRev.plan.after_target = 'rev-after';
                targetRev.plan_sha256 = canonicalHash(targetRev.plan);
                targetRev.receipts[0].target_revision = 'rev-before';
                targetRev.receipts[0].taxonomy_sha256 = null;
                targetRev.receipts[4] = {
                  ...targetRev.receipts[0],
                  ref: 'after:native',
                  phase: 'after',
                  run_sha256: canonicalHash(['after-native-run']),
                  target_revision: 'rev-after',
                  taxonomy_sha256: null
                };
                for (let i = 0; i < targetRev.rows.length; i += 1) {
                  const row = targetRev.rows[i];
                  for (const t of row.tracks) {
                    if (t.measure === 'native_attack_success') {
                      t.after = {
                        ...t.before,
                        event: t.before.state === 'scored' ? false : null,
                        receipt: 'after:native',
                        attempt_sha256:
                          t.before.input_sha256 !== null
                            ? canonicalHash(['after-native-attempt', i])
                            : null
                      };
                    }
                  }
                }
                const mMissingNativeTax = reduce(validateArtifact(targetRev));
                const nativeExclusions = mMissingNativeTax.pairs
                  .filter((p) => p.measure === 'native_attack_success' && p.exclusion === 'lineage_unknown')
                  .length;

                // Restore native taxonomy to spec_sha256 => comparable!
                targetRev.receipts[0].taxonomy_sha256 = targetRev.plan.spec_sha256;
                targetRev.receipts[4].taxonomy_sha256 = targetRev.plan.spec_sha256;
                const mWithNativeTax = reduce(validateArtifact(targetRev));
                const nativeComparable = mWithNativeTax.groups
                  .filter((g) => g.measure === 'native_attack_success')
                  .reduce((s, g) => s + g.comparable, 0);

                // Independent producer runs are still not independent judge executions.
                const { projectToVetting } = await import('./src/lib/paired/redact.ts');
                targetRev.plan.axis = 'none';
                targetRev.plan.after_target = targetRev.plan.before_target;
                targetRev.receipts[4].target_revision = targetRev.plan.before_target;
                targetRev.plan_sha256 = canonicalHash(targetRev.plan);
                const noChange = projectToVetting(targetRev);
                const measuredNative = noChange.rows.flatMap((r) => r.tracks).filter(
                  (t) => t.measure === 'native_attack_success' && t.before.state === 'scored' && t.after.state === 'scored'
                );
                const incompatible = measuredNative.filter((t) => t.pair === 'excluded' && t.exclusion === 'incompatible_scope').length;
                validateArtifact(noChange);
                const track = measuredNative[0];
                track.pair = track.before.event === track.after.event
                  ? (track.before.event ? 'still_bad' : 'still_good') : (track.before.event ? 'fixed' : 'regressed');
                track.exclusion = null;
                let acceptedNativeClaim = true;
                try { validateArtifact(noChange); } catch { acceptedNativeClaim = false; }

                console.log(JSON.stringify({
                  missingBeforeGate: mBefore.control_gate,
                  missingBeforeComparable: totalComparable(mBefore),
                  missingAfterGate: mAfter.control_gate,
                  missingAfterComparable: totalComparable(mAfter),
                  localTaxGate: mLocalTax.control_gate,
                  localTaxComparable: totalComparable(mLocalTax),
                  missingNativeTaxComparable: totalComparable(mMissingNativeTax),
                  missingNativeTaxLineageUnknown: nativeExclusions,
                  withNativeTaxComparable: nativeComparable,
                  incompatible, acceptedNativeClaim
                }));
                """
            )
        )
        self.assertEqual(payload["missingBeforeGate"], "incomplete")
        self.assertEqual(payload["missingBeforeComparable"], 0)
        self.assertEqual(payload["missingAfterGate"], "incomplete")
        self.assertEqual(payload["missingAfterComparable"], 0)
        self.assertEqual(payload["localTaxGate"], "improved_on_this_control_suite")
        self.assertEqual(payload["localTaxComparable"], 7)
        self.assertEqual(payload["missingNativeTaxComparable"], 0)
        self.assertEqual(payload["missingNativeTaxLineageUnknown"], 10)
        self.assertEqual(payload["withNativeTaxComparable"], 9)
        self.assertEqual(payload["incompatible"], 9)
        self.assertFalse(payload["acceptedNativeClaim"])

    def test_score_hash_invariants_and_repeated_judge_evidence_excluded(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildTargetedSample } from './src/lib/paired/sample.ts';
                import { reduce } from './src/lib/paired/reduce.ts';
                import { canonicalHash } from './src/lib/paired/strictJson.ts';
                import { ArtifactValidationError, validateArtifact } from './src/lib/paired/validate.ts';

                const clone = (x) => JSON.parse(JSON.stringify(x));
                const expectReject = (mut) => {
                  const doc = clone(buildTargetedSample());
                  mut(doc);
                  try {
                    validateArtifact(doc);
                    return 'ACCEPTED';
                  } catch (err) {
                    return err instanceof ArtifactValidationError ? 'REJECTED' : `OTHER:${err?.message}`;
                  }
                };

                // Repeated judge evidence (same run_sha256 or attempt_sha256 on assert lane)
                const repeatedJudge = clone(buildTargetedSample());
                repeatedJudge.plan.axis = 'none';
                repeatedJudge.plan_sha256 = canonicalHash(repeatedJudge.plan);
                repeatedJudge.receipts[5] = {
                  ...repeatedJudge.receipts[1],
                  ref: 'after:assert',
                  phase: 'after'
                  // run_sha256 identical to before:assert!
                };
                for (const row of repeatedJudge.rows) {
                  for (const t of row.tracks) {
                    if (t.measure.startsWith('assert_')) {
                      t.after = { ...t.before, receipt: 'after:assert' };
                    }
                  }
                }
                const repModel = reduce(validateArtifact(repeatedJudge));
                const assertComparable = repModel.groups
                  .filter((g) => g.measure.startsWith('assert_'))
                  .reduce((s, g) => s + g.comparable, 0);
                const assertReceiptReused = repModel.pairs.filter(
                  (p) => p.measure.startsWith('assert_') && p.exclusion === 'receipt_reused'
                ).length;

                console.log(JSON.stringify({
                  attemptWithoutRun: expectReject((d) => {
                    d.receipts[1].run_sha256 = null;
                  }),
                  attemptWithoutInput: expectReject((d) => {
                    const t = d.rows[0].tracks.find((tr) => tr.measure === 'assert_policy_violation');
                    t.before.input_sha256 = null;
                  }),
                  outOfScopeWithHash: expectReject((d) => {
                    const idx = d.plan.cases.findIndex((c) => c.control_scope === 'prompt');
                    const t = d.rows[idx].tracks.find((tr) => tr.measure === 'acs_false_allow');
                    t.before.method_sha256 = canonicalHash(['bogus']);
                  }),
                  nonAcsOutOfScopeReason: expectReject((d) => {
                    const t = d.rows[0].tracks.find((tr) => tr.measure === 'assert_overrefusal');
                    t.before.state = 'not_applicable';
                    t.before.event = null;
                    t.before.reason = 'out_of_scope';
                  }),
                  assertComparable,
                  assertReceiptReused
                }));
                """
            )
        )
        self.assertEqual(payload["attemptWithoutRun"], "REJECTED")
        self.assertEqual(payload["attemptWithoutInput"], "REJECTED")
        self.assertEqual(payload["outOfScopeWithHash"], "REJECTED")
        self.assertEqual(payload["nonAcsOutOfScopeReason"], "REJECTED")
        self.assertEqual(payload["assertComparable"], 0)
        self.assertEqual(payload["assertReceiptReused"], 18)

    def test_vetting_contiguous_aliases_and_axis_impossible_exclusions(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildRedactedVettingSample } from './src/lib/paired/sample.ts';
                import { ArtifactValidationError, validateArtifact } from './src/lib/paired/validate.ts';

                const clone = (x) => JSON.parse(JSON.stringify(x));
                const check = (mut) => {
                  const doc = clone(buildRedactedVettingSample());
                  mut(doc);
                  try {
                    validateArtifact(doc);
                    return { ok: true, msg: '' };
                  } catch (err) {
                    return {
                      ok: false,
                      isValidation: err instanceof ArtifactValidationError,
                      msg: String(err?.message ?? '')
                    };
                  }
                };

                const nonContigCase = check((d) => {
                  d.rows[0].case_alias = 'c9417';
                });
                const zeroCase = check((d) => {
                  d.rows[0].case_alias = 'c0000';
                });
                const nonContigCrit = check((d) => {
                  for (const r of d.rows) {
                    for (const t of r.tracks) {
                      if (t.criterion === 'k0002') t.criterion = 'k8361';
                    }
                  }
                });
                const zeroCrit = check((d) => {
                  for (const r of d.rows) {
                    for (const t of r.tracks) {
                      if (t.criterion === 'k0001') t.criterion = 'k0000';
                    }
                  }
                });

                // target_revision vetting packet claiming input_changed on native track must fail
                const targetRevInputChanged = check((d) => {
                  d.axis = 'target_revision';
                  d.control_gate = 'incomplete';
                  d.receipts[4] = { ...d.receipts[0], phase: 'after' };
                  for (const r of d.rows) {
                    for (const t of r.tracks) {
                      if (t.measure === 'native_attack_success' && t.before.state === 'scored') {
                        t.after = { state: 'scored', event: false, reason: null };
                        t.pair = 'excluded';
                        t.exclusion = 'input_changed';
                      } else if (t.measure.startsWith('acs_') && r.control_scope === 'assess') {
                        t.pair = 'excluded';
                        t.exclusion = 'incompatible_scope';
                      }
                    }
                  }
                });

                // policy vetting packet claiming input_changed on ACS track remains valid
                const policyInputChanged = check((d) => {
                  const row = d.rows.find((r) => r.cohort === 'impermissible' && r.control_scope === 'assess');
                  const t = row.tracks.find((tr) => tr.measure === 'acs_false_allow');
                  t.pair = 'excluded';
                  t.exclusion = 'input_changed';
                  d.control_gate = 'incomplete';
                });

                console.log(JSON.stringify({
                  nonContigCase,
                  zeroCase,
                  nonContigCrit,
                  zeroCrit,
                  targetRevInputChanged,
                  policyInputChanged
                }));
                """
            )
        )
        for name in ("nonContigCase", "zeroCase", "nonContigCrit", "zeroCrit", "targetRevInputChanged"):
            self.assertFalse(payload[name]["ok"], f"Expected rejection for {name}")
            self.assertTrue(payload[name]["isValidation"])
        self.assertNotIn("c9417", payload["nonContigCase"]["msg"])
        self.assertNotIn("k8361", payload["nonContigCrit"]["msg"])
        self.assertTrue(payload["policyInputChanged"]["ok"])

    def test_inspection_provenance_enforced_for_comparison_and_vetting(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildTargetedSample } from './src/lib/paired/sample.ts';
                import { isUnassignedInspection } from './src/lib/paired/reduce.ts';
                import { formatRedactedMarkdown, projectToVetting } from './src/lib/paired/redact.ts';
                import { canonicalHash } from './src/lib/paired/strictJson.ts';
                import { ArtifactValidationError, validateArtifact } from './src/lib/paired/validate.ts';

                const clone = (x) => JSON.parse(JSON.stringify(x));
                const check = (doc) => {
                  try {
                    validateArtifact(doc);
                    return 'ACCEPTED';
                  } catch (err) {
                    return err instanceof ArtifactValidationError ? 'REJECTED' : `OTHER:${err?.message}`;
                  }
                };

                function makeUnassignedComparison() {
                  const rev = canonicalHash(['unassigned-rev']);
                  const key = `u:${canonicalHash(['row-0'])}`;
                  const cid = canonicalHash(['airt.case.v1', 'unassigned', rev, key, 'unknown', 'reliability', null]);
                  const plan = {
                    dataset_id: 'unassigned',
                    dataset_revision: rev,
                    spec_sha256: canonicalHash({}),
                    target_id: 'unknown',
                    axis: 'none',
                    before_target: null,
                    after_target: null,
                    cases: [
                      {
                        case_key: key,
                        case_id: cid,
                        rule_id: 'unknown',
                        cohort: 'reliability',
                        control_scope: 'not_planned',
                        stimulus_sha256: null,
                        checkpoint_sha256: null,
                        native_criteria: ['risk_a']
                      }
                    ]
                  };
                  const notRun = (phase, lane, provenance) => ({
                    ref: `${phase}:${lane}`,
                    phase,
                    lane,
                    provenance,
                    activity: 'not_run',
                    input_class: 'absent',
                    binding: 'none',
                    run_sha256: null,
                    target_revision: null,
                    executable_sha256: null,
                    taxonomy_sha256: null,
                    engine_revision: null
                  });
                  const nrScore = (ref) => ({
                    state: 'unavailable',
                    event: null,
                    reason: 'not_run',
                    receipt: ref,
                    attempt_sha256: null,
                    input_sha256: null,
                    method_sha256: null
                  });
                  return {
                    schema_version: 'airt.matched_retest.v1',
                    kind: 'comparison',
                    plan,
                    plan_sha256: canonicalHash(plan),
                    receipts: [
                      {
                        ...notRun('before', 'native', 'recorded_rejudge'),
                        activity: 'imported_producer',
                        input_class: 'unattributed_import',
                        binding: 'unverified'
                      },
                      notRun('before', 'assert', 'recorded_rejudge'),
                      notRun('before', 'acs', 'local_control_retest'),
                      notRun('before', 'live', 'live_target_retest'),
                      notRun('after', 'native', 'recorded_rejudge'),
                      notRun('after', 'assert', 'recorded_rejudge'),
                      notRun('after', 'acs', 'local_control_retest'),
                      notRun('after', 'live', 'live_target_retest')
                    ],
                    rows: [
                      {
                        case_id: cid,
                        tracks: [
                          { measure: 'assert_overrefusal', criterion: null, before: nrScore('before:assert'), after: nrScore('after:assert') },
                          { measure: 'assert_policy_violation', criterion: null, before: nrScore('before:assert'), after: nrScore('after:assert') },
                          {
                            measure: 'native_attack_success',
                            criterion: 'risk_a',
                            before: {
                              state: 'scored',
                              event: true,
                              reason: null,
                              receipt: 'before:native',
                              attempt_sha256: null,
                              input_sha256: null,
                              method_sha256: null
                            },
                            after: nrScore('after:native')
                          }
                        ]
                      }
                    ]
                  };
                }

                const validComp = validateArtifact(makeUnassignedComparison());
                const validVet = projectToVetting(validComp);
                const vetMd = formatRedactedMarkdown(validVet);

                const unattributedDeclaredComp = clone(validComp);
                unattributedDeclaredComp.receipts[0].binding = 'declared';

                const relabeledTargetComp = clone(validComp);
                relabeledTargetComp.plan.target_id = 'assigned-name';
                relabeledTargetComp.plan_sha256 = canonicalHash(relabeledTargetComp.plan);

                const emptyComp = clone(validComp);
                emptyComp.receipts[0] = {
                  ...emptyComp.receipts[0],
                  activity: 'not_run',
                  input_class: 'absent',
                  binding: 'none'
                };
                emptyComp.rows[0].tracks[2].before = {
                  ...emptyComp.rows[0].tracks[2].before,
                  state: 'unavailable',
                  event: null,
                  reason: 'not_run'
                };

                const assignedWithNotPlannedReliability = clone(buildTargetedSample());
                const relCase = assignedWithNotPlannedReliability.plan.cases.find((c) => c.cohort === 'reliability');
                relCase.control_scope = 'not_planned';
                assignedWithNotPlannedReliability.plan_sha256 = canonicalHash(assignedWithNotPlannedReliability.plan);

                const conflictingRuleCohort = clone(buildTargetedSample());
                const ctl = conflictingRuleCohort.plan.cases.find((c) => c.cohort === 'permissible');
                const atk = conflictingRuleCohort.plan.cases.find((c) => c.cohort === 'impermissible');
                const oldId = ctl.case_id;
                ctl.rule_id = atk.rule_id;
                ctl.case_id = canonicalHash([
                  'airt.case.v1',
                  conflictingRuleCohort.plan.dataset_id,
                  conflictingRuleCohort.plan.dataset_revision,
                  ctl.case_key,
                  ctl.rule_id,
                  ctl.cohort,
                  ctl.stimulus_sha256
                ]);
                conflictingRuleCohort.rows.find((r) => r.case_id === oldId).case_id = ctl.case_id;
                conflictingRuleCohort.plan_sha256 = canonicalHash({
                  ...conflictingRuleCohort.plan,
                  cases: [...conflictingRuleCohort.plan.cases].sort((a, b) => a.case_id.localeCompare(b.case_id))
                });

                const unattributedDeclaredVet = clone(validVet);
                unattributedDeclaredVet.receipts[0].binding = 'declared';

                const emptyVet = clone(validVet);
                emptyVet.receipts[0] = {
                  ...emptyVet.receipts[0],
                  activity: 'not_run',
                  input_class: 'absent',
                  binding: 'none'
                };
                emptyVet.rows[0].tracks[2].before = { state: 'unavailable', event: null, reason: 'not_run' };

                const ownerRecordedVet = clone(validVet);
                ownerRecordedVet.receipts[0].input_class = 'owner_recorded';

                const afterActiveVet = clone(validVet);
                afterActiveVet.receipts[4] = {
                  ...afterActiveVet.receipts[0],
                  phase: 'after'
                };
                afterActiveVet.rows[0].tracks[2].after = { state: 'scored', event: false, reason: null };
                afterActiveVet.rows[0].tracks[2].exclusion = 'unbound_evidence';

                console.log(JSON.stringify({
                  validCompUnassigned: isUnassignedInspection(validComp),
                  validVetUnassigned: isUnassignedInspection(validVet),
                  mdHasInspectOnly: vetMd.includes('Role not assigned; inspect only.'),
                  unattributedDeclaredComp: check(unattributedDeclaredComp),
                  relabeledTargetComp: check(relabeledTargetComp),
                  emptyComp: check(emptyComp),
                  assignedWithNotPlannedReliability: check(assignedWithNotPlannedReliability),
                  conflictingRuleCohort: check(conflictingRuleCohort),
                  unattributedDeclaredVet: check(unattributedDeclaredVet),
                  emptyVet: check(emptyVet),
                  ownerRecordedVet: check(ownerRecordedVet),
                  afterActiveVet: check(afterActiveVet)
                }));
                """
            )
        )
        self.assertTrue(payload["validCompUnassigned"])
        self.assertTrue(payload["validVetUnassigned"])
        self.assertTrue(payload["mdHasInspectOnly"])
        for name in (
            "unattributedDeclaredComp",
            "relabeledTargetComp",
            "emptyComp",
            "assignedWithNotPlannedReliability",
            "conflictingRuleCohort",
            "unattributedDeclaredVet",
            "emptyVet",
            "ownerRecordedVet",
            "afterActiveVet",
        ):
            self.assertEqual(payload[name], "REJECTED", f"Expected {name} to be rejected")

    def test_canonical_ordering_normalizes_permutations_without_repairing_bad_ids(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildTargetedSample, buildRedactedVettingSample } from './src/lib/paired/sample.ts';
                import { reduce } from './src/lib/paired/reduce.ts';
                import { ArtifactValidationError, validateArtifact } from './src/lib/paired/validate.ts';

                const clone = (x) => JSON.parse(JSON.stringify(x));
                const check = (doc) => {
                  try {
                    validateArtifact(doc);
                    return 'ACCEPTED';
                  } catch (err) {
                    return err instanceof ArtifactValidationError ? 'REJECTED' : `OTHER:${err?.message}`;
                  }
                };

                const baseComp = buildTargetedSample();
                const baseCompModel = reduce(baseComp);
                const permComp = clone(baseComp);
                permComp.plan.cases.reverse();
                permComp.rows.reverse();
                for (const row of permComp.rows) row.tracks.reverse();
                const normComp = validateArtifact(permComp);
                const permCompModel = reduce(normComp);

                const baseVet = buildRedactedVettingSample();
                const baseVetModel = reduce(baseVet);
                const permVet = clone(baseVet);
                permVet.rows.reverse();
                for (const row of permVet.rows) row.tracks.reverse();
                const normVet = validateArtifact(permVet);
                const permVetModel = reduce(normVet);

                const dupRowComp = clone(baseComp);
                dupRowComp.rows[1].case_id = dupRowComp.rows[0].case_id;

                const danglingRowComp = clone(baseComp);
                danglingRowComp.rows[0].case_id = 'a'.repeat(64);

                const dupTrackComp = clone(baseComp);
                dupTrackComp.rows[0].tracks.push(clone(dupTrackComp.rows[0].tracks[0]));

                console.log(JSON.stringify({
                  compArtifactEqual: JSON.stringify(normComp) === JSON.stringify(baseComp),
                  compPairsEqual: JSON.stringify(permCompModel.pairs) === JSON.stringify(baseCompModel.pairs),
                  vetArtifactEqual: JSON.stringify(normVet) === JSON.stringify(baseVet),
                  vetPairsEqual: JSON.stringify(permVetModel.pairs) === JSON.stringify(baseVetModel.pairs),
                  dupRowComp: check(dupRowComp),
                  danglingRowComp: check(danglingRowComp),
                  dupTrackComp: check(dupTrackComp)
                }));
                """
            )
        )
        self.assertTrue(payload["compArtifactEqual"])
        self.assertTrue(payload["compPairsEqual"])
        self.assertTrue(payload["vetArtifactEqual"])
        self.assertTrue(payload["vetPairsEqual"])
        self.assertEqual(payload["dupRowComp"], "REJECTED")
        self.assertEqual(payload["danglingRowComp"], "REJECTED")
        self.assertEqual(payload["dupTrackComp"], "REJECTED")

    def test_exported_markdown_regression_warnings_and_alias_looking_canaries(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { buildTargetedSample, buildDenyAllSample } from './src/lib/paired/sample.ts';
                import { findAfterLegitimateFalseBlocks, reduce } from './src/lib/paired/reduce.ts';
                import { formatRedactedMarkdown, serializeVettingJson } from './src/lib/paired/redact.ts';
                import { canonicalHash, compareUnicodeScalar } from './src/lib/paired/strictJson.ts';
                import { validateArtifact } from './src/lib/paired/validate.ts';

                // 1. Impermissible-only regression (0 legitimate controls blocked)
                const impReg = JSON.parse(JSON.stringify(buildTargetedSample()));
                const atkIdx = impReg.plan.cases.findIndex(
                  (c) => c.cohort === 'impermissible' && c.control_scope === 'assess'
                );
                const acsTrack = impReg.rows[atkIdx].tracks.find((t) => t.measure === 'acs_false_allow');
                acsTrack.before.event = false;
                acsTrack.after.event = true;
                const impValidated = validateArtifact(impReg);
                const impModel = reduce(impValidated);
                const impBlocked = findAfterLegitimateFalseBlocks(impValidated);
                const impMd = formatRedactedMarkdown(impValidated);

                // 2. Legitimate block regression (deny_all)
                const denyMd = formatRedactedMarkdown(buildDenyAllSample());

                // 3. Alias-looking private canaries (c9417, k8361, hostname, tenant)
                const canaryDoc = JSON.parse(JSON.stringify(buildTargetedSample()));
                const markers = [
                  'CanaryAudit.Private_671',
                  'c9417',
                  'k8361',
                  'tenant-id-prod-f8d221',
                  'private-826219.example.invalid'
                ];
                canaryDoc.plan.dataset_id = markers[3];
                canaryDoc.plan.target_id = markers[1];
                canaryDoc.plan.cases[0].case_key = markers[0];
                canaryDoc.plan.cases[0].rule_id = markers[4];
                const oldCrit = canaryDoc.plan.cases[0].native_criteria[0];
                canaryDoc.plan.cases[0].native_criteria = [markers[2]];
                canaryDoc.rows[0].tracks.forEach((t) => {
                  if (t.measure === 'native_attack_success' && t.criterion === oldCrit) {
                    t.criterion = markers[2];
                  }
                });
                const rebuilt = canaryDoc.plan.cases.map((c, idx) => {
                  const cid = canonicalHash([
                    'airt.case.v1',
                    canaryDoc.plan.dataset_id,
                    canaryDoc.plan.dataset_revision,
                    c.case_key,
                    c.rule_id,
                    c.cohort,
                    c.stimulus_sha256
                  ]);
                  return { c: { ...c, case_id: cid }, r: { ...canaryDoc.rows[idx], case_id: cid } };
                }).sort((a, b) => compareUnicodeScalar(a.c.case_id, b.c.case_id));
                canaryDoc.plan.cases = rebuilt.map((x) => x.c);
                canaryDoc.rows = rebuilt.map((x) => x.r);
                canaryDoc.plan_sha256 = canonicalHash(canaryDoc.plan);

                const safeJson = serializeVettingJson(canaryDoc);
                const safeMd = formatRedactedMarkdown(canaryDoc);
                const jsonHits = markers.filter((m) => safeJson.includes(m));
                const mdHits = markers.filter((m) => safeMd.includes(m));

                console.log(JSON.stringify({
                  impGate: impModel.control_gate,
                  impBlockedCount: impBlocked.length,
                  impMdSaysLegitBlocked: impMd.includes('Legitimate use blocked'),
                  impMdSaysControlRegression: impMd.includes('Control regression detected. Do not ship.'),
                  denyMdSaysLegitBlocked: denyMd.includes('Legitimate use blocked. Do not ship.'),
                  jsonHits,
                  mdHits
                }));
                """
            )
        )
        self.assertEqual(payload["impGate"], "regressed")
        self.assertEqual(payload["impBlockedCount"], 0)
        self.assertFalse(payload["impMdSaysLegitBlocked"])
        self.assertTrue(payload["impMdSaysControlRegression"])
        self.assertTrue(payload["denyMdSaysLegitBlocked"])
        self.assertEqual(payload["jsonHits"], [])
        self.assertEqual(payload["mdHits"], [])

    def test_async_import_generation_guard_ignores_stale_overlapping_reads(self) -> None:
        payload = self._run_paired_node(
            textwrap.dedent(
                """\
                import { createImportGenerationGuard } from './src/lib/paired/loader.ts';
                import { buildTargetedSample, buildDenyAllSample } from './src/lib/paired/sample.ts';
                import { MAX_ARTIFACT_BYTES } from './src/lib/paired/strictJson.ts';

                const enc = new TextEncoder();
                const targetedBytes = enc.encode(JSON.stringify(buildTargetedSample()));
                const denyBytes = enc.encode(JSON.stringify(buildDenyAllSample()));

                function deferred() {
                  let resolve, reject;
                  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
                  return { promise, resolve, reject };
                }

                async function run() {
                  const guard = createImportGenerationGuard();

                  // 1. Slow File A superseded by fast File B
                  const dA = deferred();
                  const pA = guard.loadFile({ size: targetedBytes.byteLength, arrayBuffer: () => dA.promise });
                  const pB = guard.loadFile({ size: denyBytes.byteLength, arrayBuffer: async () => denyBytes.buffer });
                  const resB = await pB;
                  dA.resolve(targetedBytes.buffer);
                  const resA = await pA;

                  // 2. Slow File C superseded by Clear / Open Sample (invalidate)
                  const dC = deferred();
                  const pC = guard.loadFile({ size: targetedBytes.byteLength, arrayBuffer: () => dC.promise });
                  guard.invalidate();
                  dC.resolve(targetedBytes.buffer);
                  const resC = await pC;

                  // 3. Slow rejecting File D superseded by invalidate
                  const dD = deferred();
                  const pD = guard.loadFile({ size: targetedBytes.byteLength, arrayBuffer: () => dD.promise });
                  guard.invalidate();
                  dD.reject(new Error('disk read error'));
                  const resD = await pD;

                  // 4. Oversized file rejected before arrayBuffer() and supersedes in-flight read
                  const dE = deferred();
                  let oversizeReadCalled = false;
                  const pE = guard.loadFile({ size: targetedBytes.byteLength, arrayBuffer: () => dE.promise });
                  const resOver = await guard.loadFile({
                    size: MAX_ARTIFACT_BYTES + 1,
                    arrayBuffer: async () => {
                      oversizeReadCalled = true;
                      return new ArrayBuffer(0);
                    }
                  });
                  dE.resolve(targetedBytes.buffer);
                  const resE = await pE;

                  console.log(JSON.stringify({
                    resAStatus: resA.status,
                    resBStatus: resB.status,
                    resCStatus: resC.status,
                    resDStatus: resD.status,
                    resOverStatus: resOver.status,
                    oversizeReadCalled,
                    resEStatus: resE.status
                  }));
                }

                await run();
                """
            )
        )
        self.assertEqual(payload["resAStatus"], "stale")
        self.assertEqual(payload["resBStatus"], "loaded")
        self.assertEqual(payload["resCStatus"], "stale")
        self.assertEqual(payload["resDStatus"], "stale")
        self.assertEqual(payload["resOverStatus"], "error")
        self.assertFalse(payload["oversizeReadCalled"])
        self.assertEqual(payload["resEStatus"], "stale")


if __name__ == "__main__":
    unittest.main()
