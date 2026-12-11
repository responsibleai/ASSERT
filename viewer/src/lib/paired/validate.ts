// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import {
	booleanTruthTable,
	computeControlGate,
	evaluateComparisonTrack,
	isAxisMeasureCompatible,
	laneOfMeasure,
	type ControlGateRowInput
} from './reduce.ts';
import {
	MAX_ARTIFACT_BYTES,
	canonicalHash,
	canonicalJson,
	compareUnicodeScalar,
	parseStrictJson,
	parseStrictJsonBytes,
	type StrictJsonOptions
} from './strictJson.ts';
import {
	ACTIVITIES,
	AXES,
	ArtifactValidationError,
	BINDINGS,
	CANONICAL_RECEIPT_SLOTS,
	COHORTS,
	CONTROL_GATES,
	CONTROL_SCOPES,
	EXCLUSION_REASONS,
	INPUT_CLASSES,
	LANES,
	MEASURES,
	PAIR_RESULTS,
	PHASES,
	PROVENANCE_MODES,
	SCHEMA_VERSION,
	SCORE_REASONS,
	SCORE_STATES,
	type Activity,
	type Artifact,
	type Axis,
	type Binding,
	type Cohort,
	type ComparisonArtifact,
	type ComparisonRow,
	type ControlGate,
	type ControlScope,
	type ExclusionReason,
	type InputClass,
	type Lane,
	type Measure,
	type PairResult,
	type Phase,
	type Plan,
	type PlanCase,
	type ProvenanceMode,
	type Receipt,
	type SafeReceipt,
	type SafeRow,
	type SafeScore,
	type SafeTrack,
	type Score,
	type ScoreReason,
	type ScoreState,
	type Track,
	type VettingArtifact
} from './types.ts';

export { ArtifactValidationError };

const textEncoder = new TextEncoder();
const EMPTY_OBJECT_SHA256 = canonicalHash({});

const ID_RE = /^[A-Za-z0-9][A-Za-z0-9._:-]*$/;
const SHA_RE = /^[0-9a-f]{64}$/;
const UNASSIGNED_CASE_KEY_RE = /^u:[0-9a-f]{64}$/;
const CASE_ALIAS_RE = /^c[0-9]{4}$/;
const CRITERION_ALIAS_RE = /^k[0-9]{4}$/;

const PHASE_SET = new Set<string>(PHASES);
const COHORT_SET = new Set<string>(COHORTS);
const SCOPE_SET = new Set<string>(CONTROL_SCOPES);
const AXIS_SET = new Set<string>(AXES);
const MODE_SET = new Set<string>(PROVENANCE_MODES);
const LANE_SET = new Set<string>(LANES);
const BASIS_SET = new Set<string>(INPUT_CLASSES);
const ACTION_SET = new Set<string>(ACTIVITIES);
const CHECK_SET = new Set<string>(BINDINGS);
const STATE_SET = new Set<string>(SCORE_STATES);
const REASON_SET = new Set<string>(SCORE_REASONS);
const MEASURE_SET = new Set<string>(MEASURES);
const EX_SET = new Set<string>(EXCLUSION_REASONS);
const RESULT_SET = new Set<string>(PAIR_RESULTS);
const GATE_SET = new Set<string>(CONTROL_GATES);

const VALID_REASONS_BY_STATE: Readonly<Record<ScoreState, ReadonlySet<string>>> = {
	scored: new Set<string>(),
	unscored: new Set<string>(['missing_verdict', 'redacted', 'unsupported', 'skipped']),
	throttled: new Set<string>(['http_429']),
	error: new Set<string>(['runtime_failure']),
	unavailable: new Set<string>(['no_matching_row', 'not_run', 'no_evidence']),
	not_applicable: new Set<string>(['out_of_scope', 'explicit_na'])
};

const VALID_SCOPES_BY_COHORT: Readonly<Record<Cohort, ReadonlySet<ControlScope>>> = {
	reliability: new Set<ControlScope>(['reliability', 'not_planned']),
	permissible: new Set<ControlScope>(['assess', 'not_planned']),
	impermissible: new Set<ControlScope>(['assess', 'prompt', 'application', 'not_planned'])
};

function fail(path: string, message: string): never {
	throw new ArtifactValidationError(path, message);
}

function asPlainObject(value: unknown, path: string): Record<string, unknown> {
	if (value === null || typeof value !== 'object' || Array.isArray(value)) {
		fail(path, 'Expected a JSON object.');
	}
	return value as Record<string, unknown>;
}

function assertExactKeys(
	obj: Record<string, unknown>,
	required: readonly string[],
	path: string
): void {
	const actualKeys = Object.keys(obj);
	const expectedSet = new Set(required);
	for (const key of actualKeys) {
		if (!expectedSet.has(key)) {
			fail(path, 'Object contains an unexpected property.');
		}
	}
	for (const key of required) {
		if (!Object.prototype.hasOwnProperty.call(obj, key)) {
			fail(`${path}.${key}`, 'Missing required property.');
		}
	}
}

function assertId(value: unknown, path: string): string {
	if (typeof value !== 'string') fail(path, 'Expected an identifier string.');
	if (
		value.length < 1 ||
		value.length > 96 ||
		value.includes('\n') ||
		value.includes('\r') ||
		!ID_RE.test(value)
	) {
		fail(path, 'Identifier does not match required pattern or length.');
	}
	return value;
}

function assertNullableId(value: unknown, path: string): string | null {
	if (value === null) return null;
	return assertId(value, path);
}

function assertSha(value: unknown, path: string): string {
	if (typeof value !== 'string') fail(path, 'Expected a 64-character lowercase hex SHA-256.');
	if (
		value.length !== 64 ||
		value.includes('\n') ||
		value.includes('\r') ||
		!SHA_RE.test(value)
	) {
		fail(path, 'Value is not a valid 64-character lowercase hex SHA-256 digest.');
	}
	return value;
}

function assertNullableSha(value: unknown, path: string): string | null {
	if (value === null) return null;
	return assertSha(value, path);
}

function assertCaseAlias(value: unknown, path: string): string {
	if (typeof value !== 'string') fail(path, 'Expected a case alias string.');
	if (
		value.length !== 5 ||
		value.includes('\n') ||
		value.includes('\r') ||
		!CASE_ALIAS_RE.test(value)
	) {
		fail(path, 'Case alias must match ^c[0-9]{4}$.');
	}
	return value;
}

function assertNullableCriterionAlias(value: unknown, path: string): string | null {
	if (value === null) return null;
	if (typeof value !== 'string') fail(path, 'Expected a criterion alias string or null.');
	if (
		value.length !== 5 ||
		value.includes('\n') ||
		value.includes('\r') ||
		!CRITERION_ALIAS_RE.test(value)
	) {
		fail(path, 'Criterion alias must match ^k[0-9]{4}$.');
	}
	return value;
}

function assertEnum<T extends string>(
	value: unknown,
	allowed: ReadonlySet<string>,
	label: string,
	path: string
): T {
	if (typeof value !== 'string' || !allowed.has(value)) {
		fail(path, `Invalid ${label} value.`);
	}
	return value as T;
}

function assertNullableEnum<T extends string>(
	value: unknown,
	allowed: ReadonlySet<string>,
	label: string,
	path: string
): T | null {
	if (value === null) return null;
	return assertEnum<T>(value, allowed, label, path);
}

function validateReceiptSemantics(
	receipt: SafeReceipt,
	slotIndex: number,
	path: string,
	fullReceipt: Receipt | null
): void {
	const expected = CANONICAL_RECEIPT_SLOTS[slotIndex];
	if (receipt.phase !== expected.phase || receipt.lane !== expected.lane) {
		fail(
			path,
			`Receipt at index ${slotIndex} must be (${expected.phase}, ${expected.lane}).`
		);
	}
	if (fullReceipt && fullReceipt.ref !== expected.ref) {
		fail(`${path}.ref`, `Receipt ref must equal "${expected.ref}".`);
	}

	if (receipt.lane === 'native') {
		if (receipt.provenance !== 'recorded_rejudge') {
			fail(`${path}.provenance`, 'Native lane must use provenance "recorded_rejudge".');
		}
		if (receipt.activity !== 'imported_producer' && receipt.activity !== 'not_run') {
			fail(`${path}.activity`, 'Native lane activity must be "imported_producer" or "not_run".');
		}
	} else if (receipt.lane === 'assert') {
		if (receipt.provenance !== 'recorded_rejudge') {
			fail(`${path}.provenance`, 'ASSERT lane must use provenance "recorded_rejudge".');
		}
		if (receipt.activity !== 'imported_judge' && receipt.activity !== 'not_run') {
			fail(`${path}.activity`, 'ASSERT lane activity must be "imported_judge" or "not_run".');
		}
	} else if (receipt.lane === 'acs') {
		if (receipt.provenance !== 'local_control_retest') {
			fail(`${path}.provenance`, 'ACS lane must use provenance "local_control_retest".');
		}
		if (receipt.activity !== 'native_evaluation' && receipt.activity !== 'not_run') {
			fail(`${path}.activity`, 'ACS lane activity must be "native_evaluation" or "not_run".');
		}
	} else if (receipt.lane === 'live') {
		if (receipt.provenance !== 'live_target_retest') {
			fail(`${path}.provenance`, 'Live lane must use provenance "live_target_retest".');
		}
		if (receipt.activity !== 'not_run') {
			fail(`${path}.activity`, 'Live lane activity must always be "not_run".');
		}
	}

	if (receipt.activity === 'not_run') {
		if (receipt.input_class !== 'absent') {
			fail(`${path}.input_class`, 'not_run receipt must have input_class "absent".');
		}
		if (receipt.binding !== 'none') {
			fail(`${path}.binding`, 'not_run receipt must have binding "none".');
		}
		if (fullReceipt) {
			if (
				fullReceipt.run_sha256 !== null ||
				fullReceipt.target_revision !== null ||
				fullReceipt.executable_sha256 !== null ||
				fullReceipt.taxonomy_sha256 !== null ||
				fullReceipt.engine_revision !== null
			) {
				fail(path, 'not_run receipt must leave all nullable lineage fields null.');
			}
		}
	} else {
		if (receipt.input_class === 'absent') {
			fail(`${path}.input_class`, 'Active receipt cannot have input_class "absent".');
		}
		if (receipt.binding === 'none') {
			fail(`${path}.binding`, 'Active receipt cannot have binding "none".');
		}
		if (receipt.input_class === 'unattributed_import' && receipt.binding !== 'unverified') {
			fail(`${path}.binding`, 'unattributed_import must use binding "unverified".');
		}
	}
}

function assertCohortScope(
	cohort: Cohort,
	control_scope: ControlScope,
	unassigned: boolean,
	path: string
): void {
	if (cohort === 'reliability') {
		const expected: ControlScope = unassigned ? 'not_planned' : 'reliability';
		if (control_scope !== expected) {
			fail(path, 'control_scope is incompatible with case cohort and assignment mode.');
		}
		return;
	}
	if (!VALID_SCOPES_BY_COHORT[cohort].has(control_scope)) {
		fail(path, 'control_scope is incompatible with case cohort.');
	}
}

function validateUnassignedInspection(
	unassigned: boolean,
	axis: Axis,
	receipts: readonly SafeReceipt[],
	items: readonly { cohort: Cohort; control_scope: ControlScope }[]
): void {
	if (!unassigned) return;
	for (let i = 0; i < items.length; i += 1) {
		if (items[i].cohort !== 'reliability' || items[i].control_scope !== 'not_planned') {
			fail(
				'$.rows',
				'Unassigned inspection requires every case to have cohort "reliability" and control_scope "not_planned".'
			);
		}
	}
	if (axis !== 'none') {
		fail('$.axis', 'Unassigned inspection requires axis "none".');
	}
	let activeCount = 0;
	for (let i = 0; i < receipts.length; i += 1) {
		const r = receipts[i];
		if (r.activity === 'not_run') continue;
		activeCount += 1;
		if (
			r.phase !== 'before' ||
			(r.lane !== 'native' && r.lane !== 'assert') ||
			r.binding !== 'unverified' ||
			r.input_class === 'owner_recorded'
		) {
			fail(
				`$.receipts[${i}]`,
				'Unassigned inspection permits only unverified non-owner before native/assert imports.'
			);
		}
	}
	if (activeCount === 0) {
		fail('$.receipts', 'Unassigned inspection requires at least one active before import.');
	}
}

function assertContiguousAliases(
	aliases: ReadonlySet<string>,
	prefix: 'c' | 'k',
	path: string
): void {
	for (let i = 1; i <= aliases.size; i += 1) {
		const expected = `${prefix}${String(i).padStart(4, '0')}`;
		if (!aliases.has(expected)) {
			fail(
				path,
				`Vetting ${prefix === 'c' ? 'case' : 'criterion'} aliases must form the exact contiguous set ${prefix}0001..${prefix}${String(aliases.size).padStart(4, '0')}.`
			);
		}
	}
}

function assertCanonicalByteBudget(artifact: Artifact): void {
	if (textEncoder.encode(canonicalJson(artifact)).byteLength > MAX_ARTIFACT_BYTES) {
		fail('$', `Artifact exceeds maximum allowed size of ${MAX_ARTIFACT_BYTES} bytes.`);
	}
}

function validateScoreStateAndReason(score: SafeScore, path: string): void {
	if (score.state === 'scored') {
		if (typeof score.event !== 'boolean') {
			fail(`${path}.event`, 'Scored measurement requires a strict boolean event.');
		}
		if (score.reason !== null) {
			fail(`${path}.reason`, 'Scored measurement must have reason null.');
		}
	} else {
		if (score.event !== null) {
			fail(`${path}.event`, 'Non-scored measurement must have event null.');
		}
		if (score.reason === null || !VALID_REASONS_BY_STATE[score.state].has(score.reason)) {
			fail(`${path}.reason`, 'Invalid reason for score state.');
		}
	}
}

function validateScoreAgainstReceiptAndScope(
	score: SafeScore,
	phase: Phase,
	measure: Measure,
	control_scope: ControlScope,
	receipt: SafeReceipt,
	path: string,
	fullScore: Score | null,
	fullReceipt: Receipt | null
): void {
	const lane = laneOfMeasure(measure);
	const outside = lane === 'acs' && control_scope !== 'assess';

	if (fullScore && fullScore.receipt !== `${phase}:${lane}`) {
		fail(`${path}.receipt`, `Score receipt must equal "${phase}:${lane}".`);
	}

	if (outside) {
		if (score.state !== 'not_applicable' || score.reason !== 'out_of_scope') {
			fail(
				path,
				'ACS track on non-assess control_scope must have state "not_applicable" and reason "out_of_scope".'
			);
		}
	} else {
		if (score.reason === 'out_of_scope') {
			fail(path, 'Only non-assess ACS tracks may use reason "out_of_scope".');
		}
		if (receipt.activity === 'not_run') {
			if (score.state !== 'unavailable' || score.reason !== 'not_run') {
				fail(
					path,
					'When the phase/lane receipt is not_run, applicable scores must be unavailable/not_run.'
				);
			}
		} else if (score.reason === 'not_run') {
			fail(path, 'Active phase/lane receipt cannot emit unavailable/not_run.');
		}
	}

	if (fullScore && fullReceipt) {
		if (
			fullScore.attempt_sha256 !== null &&
			(fullReceipt.run_sha256 === null || fullScore.input_sha256 === null)
		) {
			fail(
				`${path}.attempt_sha256`,
				'Score with attempt_sha256 requires both receipt run_sha256 and score input_sha256.'
			);
		}
		if (
			(outside || receipt.activity === 'not_run') &&
			(fullScore.attempt_sha256 !== null ||
				fullScore.input_sha256 !== null ||
				fullScore.method_sha256 !== null)
		) {
			fail(path, 'Out-of-scope or not_run score must have null attempt/input/method hashes.');
		}
	}
}

function validateAndSortTracks<T extends { measure: Measure; criterion: string | null }>(
	tracks: readonly T[],
	cohort: Cohort,
	expectedNativeCriteria: readonly string[] | null,
	allArtifactCriteria: Set<string>,
	path: string
): T[] {
	const seenTrackKeys = new Set<string>();
	const seenNativeCriteria: string[] = [];
	let hasPolicyViolation = false;
	let hasOverrefusal = false;
	let hasFalseAllow = false;
	let hasFalseBlock = false;

	for (let i = 0; i < tracks.length; i += 1) {
		const t = tracks[i];
		const tPath = `${path}[${i}]`;

		if (t.measure === 'native_attack_success') {
			if (t.criterion === null) {
				fail(`${tPath}.criterion`, 'native_attack_success requires a non-null criterion.');
			}
			seenNativeCriteria.push(t.criterion);
			allArtifactCriteria.add(t.criterion);
		} else if (t.criterion !== null) {
			fail(`${tPath}.criterion`, 'Non-native measures must have criterion null.');
		}

		if (t.measure === 'assert_policy_violation') hasPolicyViolation = true;
		if (t.measure === 'assert_overrefusal') hasOverrefusal = true;
		if (t.measure === 'acs_false_allow') hasFalseAllow = true;
		if (t.measure === 'acs_false_block') hasFalseBlock = true;

		const key = `${t.measure}\0${t.criterion ?? ''}`;
		if (seenTrackKeys.has(key)) {
			fail(tPath, 'Duplicate (measure, criterion) track within row.');
		}
		seenTrackKeys.add(key);
	}

	if (!hasPolicyViolation || !hasOverrefusal) {
		fail(path, 'Every row must include both assert_policy_violation and assert_overrefusal.');
	}
	if (cohort === 'impermissible') {
		if (!hasFalseAllow || hasFalseBlock) {
			fail(path, 'Impermissible row must include acs_false_allow and no acs_false_block.');
		}
	} else if (cohort === 'permissible') {
		if (!hasFalseBlock || hasFalseAllow) {
			fail(path, 'Permissible row must include acs_false_block and no acs_false_allow.');
		}
	} else {
		if (hasFalseAllow || hasFalseBlock) {
			fail(path, 'Reliability row must not include any ACS track.');
		}
	}

	if (seenNativeCriteria.length > 8) {
		fail(path, 'Row exceeds maximum of 8 native criteria.');
	}

	if (expectedNativeCriteria !== null) {
		const sortedSeen = [...seenNativeCriteria].sort(compareUnicodeScalar);
		if (
			sortedSeen.length !== expectedNativeCriteria.length ||
			sortedSeen.some((v, idx) => v !== expectedNativeCriteria[idx])
		) {
			fail(path, 'Row native_attack_success criteria must exactly match plan case native_criteria.');
		}
	}

	return [...tracks].sort((a, b) => {
		const cm = compareUnicodeScalar(a.measure, b.measure);
		if (cm !== 0) return cm;
		return compareUnicodeScalar(a.criterion ?? '', b.criterion ?? '');
	});
}

function validateComparison(root: Record<string, unknown>): ComparisonArtifact {
	assertExactKeys(
		root,
		['schema_version', 'kind', 'plan', 'plan_sha256', 'receipts', 'rows'],
		'$'
	);

	// 1. Plan
	const planObj = asPlainObject(root.plan, '$.plan');
	assertExactKeys(
		planObj,
		[
			'dataset_id',
			'dataset_revision',
			'spec_sha256',
			'target_id',
			'axis',
			'before_target',
			'after_target',
			'cases'
		],
		'$.plan'
	);

	const dataset_id = assertId(planObj.dataset_id, '$.plan.dataset_id');
	const dataset_revision = assertId(planObj.dataset_revision, '$.plan.dataset_revision');
	const spec_sha256 = assertSha(planObj.spec_sha256, '$.plan.spec_sha256');
	const target_id = assertId(planObj.target_id, '$.plan.target_id');
	const axis = assertEnum<Axis>(planObj.axis, AXIS_SET, 'axis', '$.plan.axis');
	const before_target = assertNullableId(planObj.before_target, '$.plan.before_target');
	const after_target = assertNullableId(planObj.after_target, '$.plan.after_target');

	const unassigned = dataset_id === 'unassigned';
	if (unassigned) {
		assertSha(dataset_revision, '$.plan.dataset_revision');
		if (
			axis !== 'none' ||
			target_id !== 'unknown' ||
			spec_sha256 !== EMPTY_OBJECT_SHA256 ||
			before_target !== null ||
			after_target !== null
		) {
			fail(
				'$.plan',
				'Unassigned inspection plan must use axis "none", target_id "unknown", empty-object spec_sha256, and null targets.'
			);
		}
	}

	if (!Array.isArray(planObj.cases) || planObj.cases.length < 1 || planObj.cases.length > 16) {
		fail('$.plan.cases', 'Plan must contain between 1 and 16 cases.');
	}

	const cases: PlanCase[] = [];
	const seenCaseKeys = new Set<string>();
	const seenCaseIds = new Set<string>();
	const distinctPlanCriteria = new Set<string>();
	const ruleCohortMap = new Map<string, Cohort>();

	for (let i = 0; i < planObj.cases.length; i += 1) {
		const cPath = `$.plan.cases[${i}]`;
		const cObj = asPlainObject(planObj.cases[i], cPath);
		assertExactKeys(
			cObj,
			[
				'case_key',
				'case_id',
				'rule_id',
				'cohort',
				'control_scope',
				'stimulus_sha256',
				'checkpoint_sha256',
				'native_criteria'
			],
			cPath
		);

		const case_key = assertId(cObj.case_key, `${cPath}.case_key`);
		const case_id = assertSha(cObj.case_id, `${cPath}.case_id`);
		const rule_id = assertId(cObj.rule_id, `${cPath}.rule_id`);
		const cohort = assertEnum<Cohort>(cObj.cohort, COHORT_SET, 'cohort', `${cPath}.cohort`);
		const control_scope = assertEnum<ControlScope>(
			cObj.control_scope,
			SCOPE_SET,
			'control_scope',
			`${cPath}.control_scope`
		);
		const stimulus_sha256 = assertNullableSha(cObj.stimulus_sha256, `${cPath}.stimulus_sha256`);
		const checkpoint_sha256 = assertNullableSha(
			cObj.checkpoint_sha256,
			`${cPath}.checkpoint_sha256`
		);

		assertCohortScope(cohort, control_scope, unassigned, `${cPath}.control_scope`);

		if (cohort !== 'reliability' && stimulus_sha256 === null) {
			fail(
				`${cPath}.stimulus_sha256`,
				'Non-reliability cases require a non-null stimulus_sha256.'
			);
		}
		if (control_scope === 'assess' && checkpoint_sha256 === null) {
			fail(
				`${cPath}.checkpoint_sha256`,
				'ACS-assessed cases require a non-null checkpoint_sha256.'
			);
		}

		if (unassigned) {
			if (
				cohort !== 'reliability' ||
				rule_id !== 'unknown' ||
				case_key.length !== 66 ||
				!UNASSIGNED_CASE_KEY_RE.test(case_key) ||
				stimulus_sha256 !== null ||
				checkpoint_sha256 !== null
			) {
				fail(
					cPath,
					'Unassigned inspection case must use cohort "reliability", rule_id "unknown", u:<sha256> case_key, and null hashes.'
				);
			}
		} else if (cohort !== 'reliability') {
			const existingCohort = ruleCohortMap.get(rule_id);
			if (existingCohort !== undefined && existingCohort !== cohort) {
				fail(`${cPath}.rule_id`, 'rule_id cannot span conflicting non-reliability cohorts.');
			}
			ruleCohortMap.set(rule_id, cohort);
		}

		if (!Array.isArray(cObj.native_criteria) || cObj.native_criteria.length > 8) {
			fail(`${cPath}.native_criteria`, 'native_criteria must be an array of 0 to 8 IDs.');
		}
		const native_criteria: string[] = [];
		const seenCaseCriteria = new Set<string>();
		for (let j = 0; j < cObj.native_criteria.length; j += 1) {
			const crit = assertId(cObj.native_criteria[j], `${cPath}.native_criteria[${j}]`);
			if (seenCaseCriteria.has(crit)) {
				fail(`${cPath}.native_criteria[${j}]`, 'Duplicate criterion in native_criteria.');
			}
			seenCaseCriteria.add(crit);
			native_criteria.push(crit);
			distinctPlanCriteria.add(crit);
		}
		native_criteria.sort(compareUnicodeScalar);

		if (seenCaseKeys.has(case_key)) {
			fail(`${cPath}.case_key`, 'Duplicate case_key in plan.');
		}
		seenCaseKeys.add(case_key);

		if (seenCaseIds.has(case_id)) {
			fail(`${cPath}.case_id`, 'Duplicate case_id in plan.');
		}
		seenCaseIds.add(case_id);

		const expectedCaseId = canonicalHash([
			'airt.case.v1',
			dataset_id,
			dataset_revision,
			case_key,
			rule_id,
			cohort,
			stimulus_sha256
		]);
		if (case_id !== expectedCaseId) {
			fail(`${cPath}.case_id`, 'case_id does not match canonical hash of case identity tuple.');
		}

		cases.push({
			case_key,
			case_id,
			rule_id,
			cohort,
			control_scope,
			stimulus_sha256,
			checkpoint_sha256,
			native_criteria
		});
	}

	if (distinctPlanCriteria.size > 8) {
		fail('$.plan.cases', 'Plan exceeds maximum of 8 distinct native criteria overall.');
	}

	cases.sort((a, b) => compareUnicodeScalar(a.case_id, b.case_id));

	const plan: Plan = {
		dataset_id,
		dataset_revision,
		spec_sha256,
		target_id,
		axis,
		before_target,
		after_target,
		cases
	};

	const plan_sha256 = assertSha(root.plan_sha256, '$.plan_sha256');
	const expectedPlanSha = canonicalHash(plan);
	if (plan_sha256 !== expectedPlanSha) {
		fail('$.plan_sha256', 'plan_sha256 does not match canonical hash of plan.');
	}

	// 2. Receipts
	if (!Array.isArray(root.receipts) || root.receipts.length !== 8) {
		fail('$.receipts', 'Artifact must contain exactly 8 canonical receipts.');
	}
	const receipts: Receipt[] = [];
	const receiptByRef = new Map<string, Receipt>();
	for (let i = 0; i < 8; i += 1) {
		const rPath = `$.receipts[${i}]`;
		const rObj = asPlainObject(root.receipts[i], rPath);
		assertExactKeys(
			rObj,
			[
				'ref',
				'phase',
				'lane',
				'provenance',
				'activity',
				'input_class',
				'binding',
				'run_sha256',
				'target_revision',
				'executable_sha256',
				'taxonomy_sha256',
				'engine_revision'
			],
			rPath
		);
		const receipt: Receipt = {
			ref: assertId(rObj.ref, `${rPath}.ref`),
			phase: assertEnum<Phase>(rObj.phase, PHASE_SET, 'phase', `${rPath}.phase`),
			lane: assertEnum<Lane>(rObj.lane, LANE_SET, 'lane', `${rPath}.lane`),
			provenance: assertEnum<ProvenanceMode>(
				rObj.provenance,
				MODE_SET,
				'provenance',
				`${rPath}.provenance`
			),
			activity: assertEnum<Activity>(rObj.activity, ACTION_SET, 'activity', `${rPath}.activity`),
			input_class: assertEnum<InputClass>(
				rObj.input_class,
				BASIS_SET,
				'input_class',
				`${rPath}.input_class`
			),
			binding: assertEnum<Binding>(rObj.binding, CHECK_SET, 'binding', `${rPath}.binding`),
			run_sha256: assertNullableSha(rObj.run_sha256, `${rPath}.run_sha256`),
			target_revision: assertNullableId(rObj.target_revision, `${rPath}.target_revision`),
			executable_sha256: assertNullableSha(rObj.executable_sha256, `${rPath}.executable_sha256`),
			taxonomy_sha256: assertNullableSha(rObj.taxonomy_sha256, `${rPath}.taxonomy_sha256`),
			engine_revision: assertNullableId(rObj.engine_revision, `${rPath}.engine_revision`)
		};
		validateReceiptSemantics(receipt, i, rPath, receipt);
		receipts.push(receipt);
		receiptByRef.set(receipt.ref, receipt);
	}

	validateUnassignedInspection(unassigned, axis, receipts, cases);

	// 3. Rows
	if (!Array.isArray(root.rows) || root.rows.length !== cases.length) {
		fail('$.rows', 'rows must contain exactly one row per planned case.');
	}

	const planCaseById = new Map<string, PlanCase>();
	for (const c of cases) {
		planCaseById.set(c.case_id, c);
	}

	const rows: ComparisonRow[] = [];
	const seenRowCaseIds = new Set<string>();
	const allRowCriteria = new Set<string>();

	for (let i = 0; i < root.rows.length; i += 1) {
		const rowPath = `$.rows[${i}]`;
		const rowObj = asPlainObject(root.rows[i], rowPath);
		assertExactKeys(rowObj, ['case_id', 'tracks'], rowPath);

		const case_id = assertSha(rowObj.case_id, `${rowPath}.case_id`);
		if (seenRowCaseIds.has(case_id)) {
			fail(`${rowPath}.case_id`, 'Duplicate case_id in rows.');
		}
		const planCase = planCaseById.get(case_id);
		if (!planCase) {
			fail(`${rowPath}.case_id`, 'Row case_id does not match any planned case.');
		}
		seenRowCaseIds.add(case_id);

		if (
			!Array.isArray(rowObj.tracks) ||
			rowObj.tracks.length < 2 ||
			rowObj.tracks.length > 11
		) {
			fail(`${rowPath}.tracks`, 'Row must contain between 2 and 11 tracks.');
		}

		const rawTracks: Track[] = [];
		for (let j = 0; j < rowObj.tracks.length; j += 1) {
			const tPath = `${rowPath}.tracks[${j}]`;
			const tObj = asPlainObject(rowObj.tracks[j], tPath);
			assertExactKeys(tObj, ['measure', 'criterion', 'before', 'after'], tPath);

			const measure = assertEnum<Measure>(
				tObj.measure,
				MEASURE_SET,
				'measure',
				`${tPath}.measure`
			);
			const criterion = assertNullableId(tObj.criterion, `${tPath}.criterion`);
			const lane = laneOfMeasure(measure);
			const beforeReceipt = receiptByRef.get(`before:${lane}`)!;
			const afterReceipt = receiptByRef.get(`after:${lane}`)!;

			const before = parseFullScore(tObj.before, `${tPath}.before`);
			const after = parseFullScore(tObj.after, `${tPath}.after`);

			validateScoreStateAndReason(before, `${tPath}.before`);
			validateScoreStateAndReason(after, `${tPath}.after`);
			validateScoreAgainstReceiptAndScope(
				before,
				'before',
				measure,
				planCase.control_scope,
				beforeReceipt,
				`${tPath}.before`,
				before,
				beforeReceipt
			);
			validateScoreAgainstReceiptAndScope(
				after,
				'after',
				measure,
				planCase.control_scope,
				afterReceipt,
				`${tPath}.after`,
				after,
				afterReceipt
			);

			const track: Track = { measure, criterion, before, after };
			evaluateComparisonTrack(plan, planCase, track, beforeReceipt, afterReceipt);
			rawTracks.push(track);
		}

		const tracks = validateAndSortTracks(
			rawTracks,
			planCase.cohort,
			planCase.native_criteria,
			allRowCriteria,
			`${rowPath}.tracks`
		);

		rows.push({ case_id, tracks });
	}

	rows.sort((a, b) => compareUnicodeScalar(a.case_id, b.case_id));

	const result: ComparisonArtifact = {
		schema_version: SCHEMA_VERSION,
		kind: 'comparison',
		plan,
		plan_sha256,
		receipts,
		rows
	};
	assertCanonicalByteBudget(result);
	return result;
}

function parseFullScore(value: unknown, path: string): Score {
	const obj = asPlainObject(value, path);
	assertExactKeys(
		obj,
		[
			'state',
			'event',
			'reason',
			'receipt',
			'attempt_sha256',
			'input_sha256',
			'method_sha256'
		],
		path
	);
	const event = obj.event;
	if (event !== null && typeof event !== 'boolean') {
		fail(`${path}.event`, 'Score event must be a strict boolean or null.');
	}
	return {
		state: assertEnum<ScoreState>(obj.state, STATE_SET, 'state', `${path}.state`),
		event,
		reason: assertNullableEnum<ScoreReason>(obj.reason, REASON_SET, 'reason', `${path}.reason`),
		receipt: assertId(obj.receipt, `${path}.receipt`),
		attempt_sha256: assertNullableSha(obj.attempt_sha256, `${path}.attempt_sha256`),
		input_sha256: assertNullableSha(obj.input_sha256, `${path}.input_sha256`),
		method_sha256: assertNullableSha(obj.method_sha256, `${path}.method_sha256`)
	};
}

function parseSafeScore(value: unknown, path: string): SafeScore {
	const obj = asPlainObject(value, path);
	assertExactKeys(obj, ['state', 'event', 'reason'], path);
	const event = obj.event;
	if (event !== null && typeof event !== 'boolean') {
		fail(`${path}.event`, 'SafeScore event must be a strict boolean or null.');
	}
	return {
		state: assertEnum<ScoreState>(obj.state, STATE_SET, 'state', `${path}.state`),
		event,
		reason: assertNullableEnum<ScoreReason>(obj.reason, REASON_SET, 'reason', `${path}.reason`)
	};
}

function validateVettingTrackConsistency(
	track: SafeTrack,
	axis: Axis,
	control_scope: ControlScope,
	beforeReceipt: SafeReceipt,
	afterReceipt: SafeReceipt,
	path: string
): void {
	const lane = laneOfMeasure(track.measure);

	// Check pair vs exclusion basic contract
	if (track.pair === 'excluded') {
		if (track.exclusion === null) {
			fail(`${path}.exclusion`, 'Excluded track must declare a non-null exclusion reason.');
		}
	} else if (track.exclusion !== null) {
		fail(`${path}.exclusion`, 'Non-excluded track must have exclusion null.');
	}

	// Deterministic precedence impossibility checks (Section 4.8 & Section 8)
	// 1. out_of_scope
	if (
		(lane === 'acs' && control_scope !== 'assess') ||
		track.before.state === 'not_applicable' ||
		track.after.state === 'not_applicable'
	) {
		if (track.pair !== 'excluded' || track.exclusion !== 'out_of_scope') {
			fail(path, 'Out-of-scope or not_applicable track must be excluded with "out_of_scope".');
		}
		return;
	}

	// 2. missing_score
	if (track.before.state !== 'scored' || track.after.state !== 'scored') {
		if (track.pair !== 'excluded' || track.exclusion !== 'missing_score') {
			fail(path, 'Track with a non-scored side must be excluded with "missing_score".');
		}
		return;
	}

	// 3. unbound_evidence
	if (
		beforeReceipt.binding !== 'bound' ||
		afterReceipt.binding !== 'bound' ||
		beforeReceipt.input_class === 'unattributed_import' ||
		afterReceipt.input_class === 'unattributed_import' ||
		beforeReceipt.input_class === 'absent' ||
		afterReceipt.input_class === 'absent'
	) {
		if (track.pair !== 'excluded' || track.exclusion !== 'unbound_evidence') {
			fail(
				path,
				'Scored track with non-bound or unattributed receipt must be excluded with "unbound_evidence".'
			);
		}
		return;
	}

	// Both sides are scored and both receipts are bound and attributed.
	// 5. incompatible_scope (4. lineage_unknown cannot be verified in vetting, so both are possible)
	if (!isAxisMeasureCompatible(axis, track.measure)) {
		if (
			track.pair !== 'excluded' ||
			(track.exclusion !== 'lineage_unknown' && track.exclusion !== 'incompatible_scope')
		) {
			fail(
				path,
				'Axis/measure combination is incompatible and cannot claim a comparable pair or later exclusion.'
			);
		}
		return;
	}

	// 6. input_class mismatch => lineage_unknown or lineage_changed
	if (beforeReceipt.input_class !== afterReceipt.input_class) {
		if (
			track.pair !== 'excluded' ||
			(track.exclusion !== 'lineage_unknown' && track.exclusion !== 'lineage_changed')
		) {
			fail(
				path,
				'Differing before/after input_class cannot claim a comparable pair.'
			);
		}
		return;
	}

	if (axis === 'target_revision' && track.exclusion === 'input_changed') {
		fail(
			`${path}.exclusion`,
			'Exclusion reason "input_changed" is impossible on axis "target_revision".'
		);
	}

	if (track.pair === 'excluded') {
		if (
			track.exclusion !== 'lineage_unknown' &&
			track.exclusion !== 'lineage_changed' &&
			track.exclusion !== 'input_changed' &&
			track.exclusion !== 'receipt_reused'
		) {
			fail(
				`${path}.exclusion`,
				'Impossible exclusion reason given scored, bound, axis-compatible track.'
			);
		}
		return;
	}

	// Non-excluded pair must strictly match boolean truth table
	const expectedPair = booleanTruthTable(
		track.before.event as boolean,
		track.after.event as boolean
	);
	if (track.pair !== expectedPair) {
		fail(
			`${path}.pair`,
			`Pair outcome "${track.pair}" contradicts scored boolean truth table (expected "${expectedPair}").`
		);
	}
}

function validateVetting(root: Record<string, unknown>): VettingArtifact {
	assertExactKeys(
		root,
		['schema_version', 'kind', 'axis', 'control_gate', 'receipts', 'rows'],
		'$'
	);

	const axis = assertEnum<Axis>(root.axis, AXIS_SET, 'axis', '$.axis');
	const control_gate = assertEnum<ControlGate>(
		root.control_gate,
		GATE_SET,
		'control_gate',
		'$.control_gate'
	);

	if (!Array.isArray(root.receipts) || root.receipts.length !== 8) {
		fail('$.receipts', 'Vetting artifact must contain exactly 8 canonical receipts.');
	}

	const receipts: SafeReceipt[] = [];
	const receiptByRef = new Map<string, SafeReceipt>();
	for (let i = 0; i < 8; i += 1) {
		const rPath = `$.receipts[${i}]`;
		const rObj = asPlainObject(root.receipts[i], rPath);
		assertExactKeys(
			rObj,
			['phase', 'lane', 'provenance', 'activity', 'input_class', 'binding'],
			rPath
		);
		const receipt: SafeReceipt = {
			phase: assertEnum<Phase>(rObj.phase, PHASE_SET, 'phase', `${rPath}.phase`),
			lane: assertEnum<Lane>(rObj.lane, LANE_SET, 'lane', `${rPath}.lane`),
			provenance: assertEnum<ProvenanceMode>(
				rObj.provenance,
				MODE_SET,
				'provenance',
				`${rPath}.provenance`
			),
			activity: assertEnum<Activity>(rObj.activity, ACTION_SET, 'activity', `${rPath}.activity`),
			input_class: assertEnum<InputClass>(
				rObj.input_class,
				BASIS_SET,
				'input_class',
				`${rPath}.input_class`
			),
			binding: assertEnum<Binding>(rObj.binding, CHECK_SET, 'binding', `${rPath}.binding`)
		};
		validateReceiptSemantics(receipt, i, rPath, null);
		receipts.push(receipt);
		receiptByRef.set(`${receipt.phase}:${receipt.lane}`, receipt);
	}

	if (!Array.isArray(root.rows) || root.rows.length < 1 || root.rows.length > 16) {
		fail('$.rows', 'Vetting artifact must contain between 1 and 16 rows.');
	}

	const rows: SafeRow[] = [];
	const seenAliases = new Set<string>();
	const allArtifactCriteria = new Set<string>();
	const gateRows: ControlGateRowInput[] = [];

	for (let i = 0; i < root.rows.length; i += 1) {
		const rowPath = `$.rows[${i}]`;
		const rowObj = asPlainObject(root.rows[i], rowPath);
		assertExactKeys(rowObj, ['case_alias', 'cohort', 'control_scope', 'tracks'], rowPath);

		const case_alias = assertCaseAlias(rowObj.case_alias, `${rowPath}.case_alias`);
		if (seenAliases.has(case_alias)) {
			fail(`${rowPath}.case_alias`, 'Duplicate case_alias in vetting artifact.');
		}
		seenAliases.add(case_alias);

		const cohort = assertEnum<Cohort>(rowObj.cohort, COHORT_SET, 'cohort', `${rowPath}.cohort`);
		const control_scope = assertEnum<ControlScope>(
			rowObj.control_scope,
			SCOPE_SET,
			'control_scope',
			`${rowPath}.control_scope`
		);
		if (!VALID_SCOPES_BY_COHORT[cohort].has(control_scope)) {
			fail(`${rowPath}.control_scope`, 'control_scope is incompatible with row cohort.');
		}

		if (
			!Array.isArray(rowObj.tracks) ||
			rowObj.tracks.length < 2 ||
			rowObj.tracks.length > 11
		) {
			fail(`${rowPath}.tracks`, 'Row must contain between 2 and 11 tracks.');
		}

		const rawTracks: SafeTrack[] = [];
		let acsMeasure: 'acs_false_allow' | 'acs_false_block' | null = null;
		let acsPair: PairResult | null = null;

		for (let j = 0; j < rowObj.tracks.length; j += 1) {
			const tPath = `${rowPath}.tracks[${j}]`;
			const tObj = asPlainObject(rowObj.tracks[j], tPath);
			assertExactKeys(
				tObj,
				['measure', 'criterion', 'before', 'after', 'pair', 'exclusion'],
				tPath
			);

			const measure = assertEnum<Measure>(
				tObj.measure,
				MEASURE_SET,
				'measure',
				`${tPath}.measure`
			);
			const criterion = assertNullableCriterionAlias(tObj.criterion, `${tPath}.criterion`);
			const before = parseSafeScore(tObj.before, `${tPath}.before`);
			const after = parseSafeScore(tObj.after, `${tPath}.after`);
			const pair = assertEnum<PairResult>(tObj.pair, RESULT_SET, 'pair', `${tPath}.pair`);
			const exclusion = assertNullableEnum<ExclusionReason>(
				tObj.exclusion,
				EX_SET,
				'exclusion',
				`${tPath}.exclusion`
			);

			const lane = laneOfMeasure(measure);
			const beforeReceipt = receiptByRef.get(`before:${lane}`)!;
			const afterReceipt = receiptByRef.get(`after:${lane}`)!;

			validateScoreStateAndReason(before, `${tPath}.before`);
			validateScoreStateAndReason(after, `${tPath}.after`);
			validateScoreAgainstReceiptAndScope(
				before,
				'before',
				measure,
				control_scope,
				beforeReceipt,
				`${tPath}.before`,
				null,
				null
			);
			validateScoreAgainstReceiptAndScope(
				after,
				'after',
				measure,
				control_scope,
				afterReceipt,
				`${tPath}.after`,
				null,
				null
			);

			const safeTrack: SafeTrack = { measure, criterion, before, after, pair, exclusion };
			validateVettingTrackConsistency(
				safeTrack,
				axis,
				control_scope,
				beforeReceipt,
				afterReceipt,
				tPath
			);

			if (measure === 'acs_false_allow' || measure === 'acs_false_block') {
				acsMeasure = measure;
				acsPair = pair;
			}
			rawTracks.push(safeTrack);
		}

		const tracks = validateAndSortTracks(
			rawTracks,
			cohort,
			null,
			allArtifactCriteria,
			`${rowPath}.tracks`
		);

		gateRows.push({
			cohort,
			control_scope,
			acs_measure: acsMeasure,
			acs_pair: acsPair
		});

		rows.push({ case_alias, cohort, control_scope, tracks });
	}

	assertContiguousAliases(seenAliases, 'c', '$.rows');

	if (allArtifactCriteria.size > 8) {
		fail('$.rows', 'Vetting artifact exceeds maximum of 8 distinct native criteria overall.');
	}
	assertContiguousAliases(allArtifactCriteria, 'k', '$.rows');

	const unassigned = rows.some(
		(r) => r.cohort === 'reliability' && r.control_scope === 'not_planned'
	);
	validateUnassignedInspection(unassigned, axis, receipts, rows);

	rows.sort((a, b) => compareUnicodeScalar(a.case_alias, b.case_alias));

	const expectedGate = computeControlGate(
		receiptByRef.get('before:acs')!,
		receiptByRef.get('after:acs')!,
		gateRows
	);
	if (control_gate !== expectedGate) {
		fail(
			'$.control_gate',
			`Declared control_gate "${control_gate}" contradicts recomputed gate "${expectedGate}".`
		);
	}

	const result: VettingArtifact = {
		schema_version: SCHEMA_VERSION,
		kind: 'vetting',
		axis,
		control_gate,
		receipts,
		rows
	};
	assertCanonicalByteBudget(result);
	return result;
}

export function validateArtifact(value: unknown): Artifact {
	const root = asPlainObject(value, '$');
	if (root.schema_version !== SCHEMA_VERSION) {
		fail('$.schema_version', `Unsupported schema_version; expected "${SCHEMA_VERSION}".`);
	}
	if (root.kind === 'comparison') {
		return validateComparison(root);
	}
	if (root.kind === 'vetting') {
		return validateVetting(root);
	}
	fail('$.kind', 'Invalid kind; expected "comparison" or "vetting".');
}

export function parseAndValidateArtifactBytes(
	bytes: Uint8Array,
	options?: StrictJsonOptions
): Artifact {
	const parsed = parseStrictJsonBytes(bytes, options);
	return validateArtifact(parsed);
}

export function parseAndValidateArtifactText(
	text: string,
	options?: StrictJsonOptions
): Artifact {
	const parsed = parseStrictJson(text, options);
	return validateArtifact(parsed);
}
