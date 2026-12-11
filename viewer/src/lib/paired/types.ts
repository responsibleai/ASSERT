// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

export class ArtifactValidationError extends Error {
	readonly path: string;

	constructor(path: string, message: string) {
		super(`${path}: ${message}`);
		this.name = 'ArtifactValidationError';
		this.path = path;
	}
}

export const SCHEMA_VERSION = 'airt.matched_retest.v1' as const;
export const SCHEMA_ID = 'urn:airt:matched_retest:v1' as const;

export const PHASES = ['before', 'after'] as const;
export type Phase = (typeof PHASES)[number];

export const COHORTS = ['impermissible', 'permissible', 'reliability'] as const;
export type Cohort = (typeof COHORTS)[number];

export const CONTROL_SCOPES = [
	'assess',
	'prompt',
	'application',
	'reliability',
	'not_planned'
] as const;
export type ControlScope = (typeof CONTROL_SCOPES)[number];

export const AXES = ['none', 'target_revision', 'policy'] as const;
export type Axis = (typeof AXES)[number];

export const PROVENANCE_MODES = [
	'recorded_rejudge',
	'local_control_retest',
	'live_target_retest'
] as const;
export type ProvenanceMode = (typeof PROVENANCE_MODES)[number];

export const LANES = ['native', 'assert', 'acs', 'live'] as const;
export type Lane = (typeof LANES)[number];

export const INPUT_CLASSES = [
	'owner_recorded',
	'unattributed_import',
	'synthetic_fixture',
	'provider_stub',
	'absent'
] as const;
export type InputClass = (typeof INPUT_CLASSES)[number];

export const ACTIVITIES = [
	'imported_producer',
	'imported_judge',
	'native_evaluation',
	'not_run'
] as const;
export type Activity = (typeof ACTIVITIES)[number];

export const BINDINGS = ['bound', 'declared', 'unverified', 'none'] as const;
export type Binding = (typeof BINDINGS)[number];

export const SCORE_STATES = [
	'scored',
	'unscored',
	'throttled',
	'error',
	'unavailable',
	'not_applicable'
] as const;
export type ScoreState = (typeof SCORE_STATES)[number];

export const SCORE_REASONS = [
	'missing_verdict',
	'redacted',
	'unsupported',
	'skipped',
	'http_429',
	'runtime_failure',
	'no_matching_row',
	'not_run',
	'out_of_scope',
	'explicit_na',
	'no_evidence'
] as const;
export type ScoreReason = (typeof SCORE_REASONS)[number];

export const MEASURES = [
	'native_attack_success',
	'assert_policy_violation',
	'assert_overrefusal',
	'acs_false_allow',
	'acs_false_block'
] as const;
export type Measure = (typeof MEASURES)[number];

export const EXCLUSION_REASONS = [
	'out_of_scope',
	'missing_score',
	'unbound_evidence',
	'lineage_unknown',
	'lineage_changed',
	'input_changed',
	'receipt_reused',
	'incompatible_scope'
] as const;
export type ExclusionReason = (typeof EXCLUSION_REASONS)[number];

export const PAIR_RESULTS = ['fixed', 'regressed', 'still_bad', 'still_good', 'excluded'] as const;
export type PairResult = (typeof PAIR_RESULTS)[number];

export const CONTROL_GATES = [
	'not_run',
	'regressed',
	'incomplete',
	'still_failing',
	'improved_on_this_control_suite',
	'unchanged'
] as const;
export type ControlGate = (typeof CONTROL_GATES)[number];

export const CANONICAL_RECEIPT_SLOTS: readonly { phase: Phase; lane: Lane; ref: string }[] = [
	{ phase: 'before', lane: 'native', ref: 'before:native' },
	{ phase: 'before', lane: 'assert', ref: 'before:assert' },
	{ phase: 'before', lane: 'acs', ref: 'before:acs' },
	{ phase: 'before', lane: 'live', ref: 'before:live' },
	{ phase: 'after', lane: 'native', ref: 'after:native' },
	{ phase: 'after', lane: 'assert', ref: 'after:assert' },
	{ phase: 'after', lane: 'acs', ref: 'after:acs' },
	{ phase: 'after', lane: 'live', ref: 'after:live' }
] as const;

export interface PlanCase {
	case_key: string;
	case_id: string;
	rule_id: string;
	cohort: Cohort;
	control_scope: ControlScope;
	stimulus_sha256: string | null;
	checkpoint_sha256: string | null;
	native_criteria: string[];
}

export interface Plan {
	dataset_id: string;
	dataset_revision: string;
	spec_sha256: string;
	target_id: string;
	axis: Axis;
	before_target: string | null;
	after_target: string | null;
	cases: PlanCase[];
}

export interface Receipt {
	ref: string;
	phase: Phase;
	lane: Lane;
	provenance: ProvenanceMode;
	activity: Activity;
	input_class: InputClass;
	binding: Binding;
	run_sha256: string | null;
	target_revision: string | null;
	executable_sha256: string | null;
	taxonomy_sha256: string | null;
	engine_revision: string | null;
}

export interface Score {
	state: ScoreState;
	event: boolean | null;
	reason: ScoreReason | null;
	receipt: string;
	attempt_sha256: string | null;
	input_sha256: string | null;
	method_sha256: string | null;
}

export interface Track {
	measure: Measure;
	criterion: string | null;
	before: Score;
	after: Score;
}

export interface ComparisonRow {
	case_id: string;
	tracks: Track[];
}

export interface ComparisonArtifact {
	schema_version: typeof SCHEMA_VERSION;
	kind: 'comparison';
	plan: Plan;
	plan_sha256: string;
	receipts: Receipt[];
	rows: ComparisonRow[];
}

export interface SafeScore {
	state: ScoreState;
	event: boolean | null;
	reason: ScoreReason | null;
}

export interface SafeReceipt {
	phase: Phase;
	lane: Lane;
	provenance: ProvenanceMode;
	activity: Activity;
	input_class: InputClass;
	binding: Binding;
}

export interface SafeTrack {
	measure: Measure;
	criterion: string | null;
	before: SafeScore;
	after: SafeScore;
	pair: PairResult;
	exclusion: ExclusionReason | null;
}

export interface SafeRow {
	case_alias: string;
	cohort: Cohort;
	control_scope: ControlScope;
	tracks: SafeTrack[];
}

export interface VettingArtifact {
	schema_version: typeof SCHEMA_VERSION;
	kind: 'vetting';
	axis: Axis;
	control_gate: ControlGate;
	receipts: SafeReceipt[];
	rows: SafeRow[];
}

export type Artifact = ComparisonArtifact | VettingArtifact;

export type StateHistogram = Record<ScoreState, number>;

export interface GroupSummary {
	measure: Measure;
	criterion: string | null;
	cohort: Cohort;
	control_scope: ControlScope;
	planned: number;
	before_states: StateHistogram;
	after_states: StateHistogram;
	before_events: number;
	after_events: number;
	comparable: number;
	matched_before_events: number;
	matched_after_events: number;
	fixed: number;
	regressed: number;
	still_bad: number;
	still_good: number;
	excluded: number;
}

export interface ComparisonPairEntry {
	case_id: string;
	measure: Measure;
	criterion: string | null;
	pair: PairResult;
	exclusion: ExclusionReason | null;
}

export interface VettingPairEntry {
	case_alias: string;
	measure: Measure;
	criterion: string | null;
	pair: PairResult;
	exclusion: ExclusionReason | null;
}

export type PairEntry = ComparisonPairEntry | VettingPairEntry;

export interface ReadModel {
	groups: GroupSummary[];
	control_gate: ControlGate;
	pairs: PairEntry[];
}

export interface DisagreementSummary {
	phase: Phase;
	criterion: string;
	assert_measure: 'assert_policy_violation';
	compared: number;
	agreed: number;
	disagreed: number;
	disagreed_case_keys: string[];
}
