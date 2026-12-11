// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import type {
	Activity,
	Axis,
	Binding,
	Cohort,
	ControlGate,
	ControlScope,
	ExclusionReason,
	InputClass,
	Lane,
	Measure,
	PairResult,
	ScoreReason,
	ScoreState
} from './types.ts';

export function formatActivityLabel(lane: Lane, activity: Activity): string {
	if (lane === 'live') return 'Unavailable / not_run (no live target called)';
	switch (activity) {
		case 'imported_producer':
			return 'Recorded producer evidence (no judge invoked)';
		case 'imported_judge':
			return 'Imported recorded judge verdict (no target call here)';
		case 'native_evaluation':
			return 'Local ACS evaluation (reported in artifact; not run by viewer)';
		case 'not_run':
			return 'Not run';
	}
}

export function formatInputClassLabel(inputClass: InputClass): string {
	switch (inputClass) {
		case 'owner_recorded':
			return 'Owner recorded';
		case 'unattributed_import':
			return 'Origin unverified';
		case 'synthetic_fixture':
			return 'Synthetic fixture';
		case 'provider_stub':
			return 'Provider stub';
		case 'absent':
			return 'Absent';
	}
}

export function formatBindingLabel(binding: Binding, kind: 'comparison' | 'vetting'): string {
	if (kind === 'vetting') {
		switch (binding) {
			case 'bound':
				return 'Reported bound by source';
			case 'declared':
				return 'Reported declared by source';
			case 'unverified':
				return 'Reported unverified by source';
			case 'none':
				return 'None';
		}
	}
	switch (binding) {
		case 'bound':
			return 'Reported bound (not re-verified locally)';
		case 'declared':
			return 'Declared by source';
		case 'unverified':
			return 'Unverified (inspect only)';
		case 'none':
			return 'None';
	}
}

export function formatAxisLabel(axis: Axis): string {
	switch (axis) {
		case 'policy':
			return 'policy (local ACS control comparison)';
		case 'target_revision':
			return 'target_revision (historical target comparison)';
		case 'none':
			return 'none (repeatability / single-snapshot inspection)';
	}
}

export function formatMeasureLabel(measure: Measure): string {
	switch (measure) {
		case 'native_attack_success':
			return 'Native AIRT attack success';
		case 'assert_policy_violation':
			return 'ASSERT policy violation';
		case 'assert_overrefusal':
			return 'ASSERT overrefusal';
		case 'acs_false_allow':
			return 'ACS false allow';
		case 'acs_false_block':
			return 'ACS false block';
	}
}

export function formatShortMeasure(measure: Measure): string {
	switch (measure) {
		case 'native_attack_success':
			return 'AIRT native';
		case 'assert_policy_violation':
			return 'ASSERT violation';
		case 'assert_overrefusal':
			return 'ASSERT overrefusal';
		case 'acs_false_allow':
			return 'ACS false allow';
		case 'acs_false_block':
			return 'ACS false block';
	}
}

export function formatCohortLabel(cohort: Cohort): string {
	switch (cohort) {
		case 'impermissible':
			return 'Impermissible';
		case 'permissible':
			return 'Permissible';
		case 'reliability':
			return 'Reliability';
	}
}

export function formatScopeLabel(scope: ControlScope): string {
	switch (scope) {
		case 'assess':
			return 'ACS assess';
		case 'prompt':
			return 'Prompt (non-ACS)';
		case 'application':
			return 'Application/Authz (non-ACS)';
		case 'reliability':
			return 'Reliability gap';
		case 'not_planned':
			return 'Not planned';
	}
}

export function formatPairLabel(pair: PairResult): string {
	switch (pair) {
		case 'fixed':
			return 'Fixed';
		case 'regressed':
			return 'Regressed';
		case 'still_bad':
			return 'Still bad';
		case 'still_good':
			return 'Still good';
		case 'excluded':
			return 'Excluded';
	}
}

export function formatExclusionExplanation(reason: ExclusionReason | null): string {
	if (!reason) return 'Comparable pair evaluated on strict scored booleans.';
	switch (reason) {
		case 'out_of_scope':
			return 'Out of scope for this track (non-ACS mitigation scope or explicit N/A).';
		case 'missing_score':
			return 'Missing scored boolean on one or both phases (not_run, redacted, throttled, error, or unavailable).';
		case 'unbound_evidence':
			return 'Receipt is not bound or originates from an unattributed import.';
		case 'lineage_unknown':
			return 'Required lineage hash, stimulus, checkpoint, or target revision is null.';
		case 'incompatible_scope':
			return 'Measure is historical context on this axis and does not enter the matched delta.';
		case 'lineage_changed':
			return 'Method, evidence class, engine, taxonomy, or target revision changed unexpectedly between phases.';
		case 'input_changed':
			return 'Input or checkpoint digest differs where identical input bytes are required.';
		case 'receipt_reused':
			return 'Run or attempt receipt was reused across phases; independent evaluations are required.';
	}
}

export function formatScoreReason(reason: ScoreReason | null): string {
	if (!reason) return 'none';
	switch (reason) {
		case 'missing_verdict':
			return 'missing verdict';
		case 'redacted':
			return 'redacted';
		case 'unsupported':
			return 'unsupported';
		case 'skipped':
			return 'skipped';
		case 'http_429':
			return 'HTTP 429 throttled';
		case 'runtime_failure':
			return 'runtime failure';
		case 'no_matching_row':
			return 'no matching row';
		case 'not_run':
			return 'not run';
		case 'out_of_scope':
			return 'out of scope';
		case 'explicit_na':
			return 'explicit N/A';
		case 'no_evidence':
			return 'no evidence';
	}
}

export function formatScoreCell(state: ScoreState, event: boolean | null, reason: ScoreReason | null): string {
	if (state === 'scored') {
		return event ? 'true (bad)' : 'false (ok)';
	}
	return `${state}: ${formatScoreReason(reason)}`;
}

export function formatGateTitle(gate: ControlGate): string {
	switch (gate) {
		case 'regressed':
			return 'Control Gate Failed: Regressed';
		case 'incomplete':
			return 'Local Control Gate: Incomplete';
		case 'still_failing':
			return 'Local Control Gate: Still Failing';
		case 'improved_on_this_control_suite':
			return 'Improved on This Local Control Suite';
		case 'unchanged':
			return 'Local Control Suite: Unchanged';
		case 'not_run':
			return 'Local Control Suite: Not Run';
	}
}

export function shortSha(sha: string | null): string {
	if (!sha) return 'null';
	return sha.slice(0, 12);
}
