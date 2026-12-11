// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import {
	computeMatchedDeltaPp,
	findAfterLegitimateFalseBlocks,
	formatDeltaPp,
	formatPct,
	isUnassignedInspection,
	reduce
} from './reduce.ts';
import { compareUnicodeScalar } from './strictJson.ts';
import {
	SCHEMA_VERSION,
	type Artifact,
	type Cohort,
	type ControlScope,
	type ExclusionReason,
	type Measure,
	type PairResult,
	type SafeReceipt,
	type SafeRow,
	type SafeScore,
	type SafeTrack,
	type VettingArtifact
} from './types.ts';
import { validateArtifact } from './validate.ts';

export const VETTING_EXPORT_FILENAME = 'airt-vetting.json' as const;
export const MARKDOWN_EXPORT_FILENAME = 'airt-vetting-summary.md' as const;

export interface VettingProjectionOptions {
	/** Optional deterministic permutation of row indices (0..rows.length-1) for testing. */
	caseOrder?: readonly number[];
	/** Optional deterministic permutation of sorted unique criteria indices for testing. */
	criterionOrder?: readonly number[];
}

function randomUint32(): number {
	const buf = new Uint32Array(1);
	globalThis.crypto.getRandomValues(buf);
	return buf[0];
}

function shuffledIndices(length: number, injectedOrder?: readonly number[]): number[] {
	if (injectedOrder !== undefined) {
		if (injectedOrder.length !== length) {
			throw new Error('Injected permutation length does not match item count.');
		}
		const seen = new Set<number>();
		for (const idx of injectedOrder) {
			if (!Number.isInteger(idx) || idx < 0 || idx >= length || seen.has(idx)) {
				throw new Error('Injected permutation must contain each index 0..n-1 exactly once.');
			}
			seen.add(idx);
		}
		return [...injectedOrder];
	}

	const indices = Array.from({ length }, (_, i) => i);
	for (let i = indices.length - 1; i > 0; i -= 1) {
		const j = randomUint32() % (i + 1);
		const tmp = indices[i];
		indices[i] = indices[j];
		indices[j] = tmp;
	}
	return indices;
}

function formatAlias(prefix: 'c' | 'k', oneBasedIndex: number): string {
	return `${prefix}${String(oneBasedIndex).padStart(4, '0')}`;
}

function cloneSafeScore(score: SafeScore): SafeScore {
	return {
		state: score.state,
		event: score.event,
		reason: score.reason
	};
}

function cloneSafeReceipt(receipt: SafeReceipt): SafeReceipt {
	return {
		phase: receipt.phase,
		lane: receipt.lane,
		provenance: receipt.provenance,
		activity: receipt.activity,
		input_class: receipt.input_class,
		binding: receipt.binding
	};
}

/**
 * Rebuild a minimized shareable `vetting` packet from scratch using only
 * schema-allowed enums, booleans/null, and freshly assigned c0001 / k0001 aliases.
 * Never deletes fields in place; safe packets can also be re-projected into fresh aliases.
 */
export function projectToVetting(
	artifact: Artifact,
	options: VettingProjectionOptions = {}
): VettingArtifact {
	const validated = validateArtifact(artifact);
	const model = reduce(validated);

	// Collect all distinct native criteria in deterministic sorted order first,
	// then permute into freshly assigned k0001.. aliases.
	const criteriaSet = new Set<string>();
	for (const row of validated.rows) {
		for (const track of row.tracks) {
			if (track.criterion !== null) {
				criteriaSet.add(track.criterion);
			}
		}
	}
	const sortedCriteria = Array.from(criteriaSet).sort(compareUnicodeScalar);
	const criterionPerm = shuffledIndices(sortedCriteria.length, options.criterionOrder);
	const criterionAliasByOriginal = new Map<string, string>();
	for (let pos = 0; pos < criterionPerm.length; pos += 1) {
		criterionAliasByOriginal.set(sortedCriteria[criterionPerm[pos]], formatAlias('k', pos + 1));
	}

	// Build pair lookup keyed by (id, measure, criterion)
	const pairByKey = new Map<string, { pair: PairResult; exclusion: ExclusionReason | null }>();
	for (const p of model.pairs) {
		const id = 'case_id' in p ? p.case_id : p.case_alias;
		pairByKey.set(`${id}\0${p.measure}\0${p.criterion ?? ''}`, {
			pair: p.pair,
			exclusion: p.exclusion
		});
	}

	interface NormalizedRowData {
		cohort: Cohort;
		control_scope: ControlScope;
		tracks: {
			measure: Measure;
			criterion: string | null;
			before: SafeScore;
			after: SafeScore;
			pair: PairResult;
			exclusion: ExclusionReason | null;
		}[];
	}

	const normalizedRows: NormalizedRowData[] = [];
	if (validated.kind === 'comparison') {
		const casesById = new Map(validated.plan.cases.map((c) => [c.case_id, c]));
		for (const row of validated.rows) {
			const c = casesById.get(row.case_id)!;
			const rowTracks: NormalizedRowData['tracks'] = [];
			for (const track of row.tracks) {
				const p = pairByKey.get(`${row.case_id}\0${track.measure}\0${track.criterion ?? ''}`)!;
				rowTracks.push({
					measure: track.measure,
					criterion:
						track.criterion === null
							? null
							: criterionAliasByOriginal.get(track.criterion)!,
					before: cloneSafeScore(track.before),
					after: cloneSafeScore(track.after),
					pair: p.pair,
					exclusion: p.exclusion
				});
			}
			normalizedRows.push({
				cohort: c.cohort,
				control_scope: c.control_scope,
				tracks: rowTracks
			});
		}
	} else {
		for (const row of validated.rows) {
			const rowTracks: NormalizedRowData['tracks'] = [];
			for (const track of row.tracks) {
				const p = pairByKey.get(`${row.case_alias}\0${track.measure}\0${track.criterion ?? ''}`)!;
				rowTracks.push({
					measure: track.measure,
					criterion:
						track.criterion === null
							? null
							: criterionAliasByOriginal.get(track.criterion)!,
					before: cloneSafeScore(track.before),
					after: cloneSafeScore(track.after),
					pair: p.pair,
					exclusion: p.exclusion
				});
			}
			normalizedRows.push({
				cohort: row.cohort,
				control_scope: row.control_scope,
				tracks: rowTracks
			});
		}
	}

	const rowPerm = shuffledIndices(normalizedRows.length, options.caseOrder);
	const safeRows: SafeRow[] = rowPerm.map((origIdx, newPos) => {
		const src = normalizedRows[origIdx];
		const sortedTracks: SafeTrack[] = [...src.tracks].sort((a, b) => {
			const cm = compareUnicodeScalar(a.measure, b.measure);
			if (cm !== 0) return cm;
			return compareUnicodeScalar(a.criterion ?? '', b.criterion ?? '');
		});
		return {
			case_alias: formatAlias('c', newPos + 1),
			cohort: src.cohort,
			control_scope: src.control_scope,
			tracks: sortedTracks
		};
	});

	const vetting: VettingArtifact = {
		schema_version: SCHEMA_VERSION,
		kind: 'vetting',
		axis: validated.kind === 'comparison' ? validated.plan.axis : validated.axis,
		control_gate: model.control_gate,
		receipts: validated.receipts.map(cloneSafeReceipt),
		rows: safeRows
	};

	// Fail closed if the rebuilt projection fails full validation
	return validateArtifact(vetting) as VettingArtifact;
}

export function serializeVettingJson(
	artifact: Artifact,
	options?: VettingProjectionOptions
): string {
	const vetting = projectToVetting(artifact, options);
	return JSON.stringify(vetting, null, 2) + '\n';
}

/**
 * Generate a redacted Markdown summary strictly from the rebuilt `vetting` projection
 * so no private IDs, digests, transcripts, case keys, URLs, or canaries can leak.
 */
export function formatRedactedMarkdown(
	artifact: Artifact,
	options?: VettingProjectionOptions
): string {
	const vetting = projectToVetting(artifact, options);
	const model = reduce(vetting);
	const afterBlocked = findAfterLegitimateFalseBlocks(vetting);

	const lines: string[] = [];
	lines.push('# Paired Retest Vetting Summary (Redacted)');
	lines.push('');
	lines.push(`- Schema: \`${vetting.schema_version}\` (\`vetting\` projection, non-rebindable aliases)`);
	lines.push(`- Axis: \`${vetting.axis}\``);
	lines.push(`- Local control gate: \`${model.control_gate}\``);
	lines.push(`- Cases: ${vetting.rows.length}`);
	lines.push('- Verification notice: Evidence lineage is reported by source; viewer did not call any target or judge.');
	lines.push('- Cost notice: Historical cost not supplied in this artifact.');

	const regressedImpermissible = model.groups
		.filter((g) => g.measure === 'acs_false_allow' && g.control_scope === 'assess')
		.reduce((sum, g) => sum + g.regressed, 0);

	if (afterBlocked.length > 0) {
		lines.push('');
		const extra =
			regressedImpermissible > 0
				? `; ${regressedImpermissible} impermissible assessed case(s) newly allowed`
				: '';
		lines.push(
			`> **WARNING: Legitimate use blocked. Do not ship.** (${afterBlocked.length} permissible case(s) blocked in candidate control evaluation: ${afterBlocked.join(', ')}${extra})`
		);
	} else if (model.control_gate === 'regressed') {
		lines.push('');
		lines.push(
			`> **WARNING: Control regression detected. Do not ship.** (${regressedImpermissible} impermissible assessed case(s) newly allowed in candidate control evaluation; 0 permissible cases blocked.)`
		);
	}

	if (isUnassignedInspection(vetting)) {
		lines.push('');
		lines.push('> Role not assigned; inspect only.');
	}

	const nonAcsOpen = vetting.rows.filter(
		(r) => r.control_scope === 'prompt' || r.control_scope === 'application'
	);
	const reliabilityRows = vetting.rows.filter((r) => r.cohort === 'reliability');
	if (nonAcsOpen.length > 0 || reliabilityRows.length > 0) {
		lines.push('');
		lines.push(
			`- Excluded from local ACS remediation credit: ${nonAcsOpen.length} non-ACS case(s) (prompt/application), ${reliabilityRows.length} reliability gap case(s).`
		);
	}

	lines.push('');
	lines.push('## Receipts');
	lines.push('');
	lines.push('| Phase | Lane | Provenance | Activity | Input class | Binding |');
	lines.push('| --- | --- | --- | --- | --- | --- |');
	for (const r of vetting.receipts) {
		lines.push(
			`| ${r.phase} | ${r.lane} | ${r.provenance} | ${r.activity} | ${r.input_class} | ${r.binding} |`
		);
	}

	lines.push('');
	lines.push('## Uncollapsed Scoreboard');
	lines.push('');
	lines.push(
		'| Measure | Criterion | Cohort | Scope | Planned | Before events/scored | After events/scored | Comparable (D) | Fixed | Regressed | Still bad | Still good | Excluded | Delta (pp) |'
	);
	lines.push('| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |');
	for (const g of model.groups) {
		const bScored = g.before_states.scored;
		const aScored = g.after_states.scored;
		const bStr = `${g.before_events}/${bScored} (${formatPct(g.before_events, bScored)})`;
		const aStr = `${g.after_events}/${aScored} (${formatPct(g.after_events, aScored)})`;
		const deltaStr = formatDeltaPp(computeMatchedDeltaPp(g));
		lines.push(
			`| ${g.measure} | ${g.criterion ?? 'n/a'} | ${g.cohort} | ${g.control_scope} | ${g.planned} | ${bStr} | ${aStr} | ${g.comparable} | ${g.fixed} | ${g.regressed} | ${g.still_bad} | ${g.still_good} | ${g.excluded} | ${deltaStr} |`
		);
	}

	lines.push('');
	lines.push('## State Coverage Buckets');
	lines.push('');
	lines.push(
		'| Measure | Criterion | Cohort | Scope | Phase | scored | unscored | throttled | error | unavailable | not_applicable |'
	);
	lines.push('| --- | --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |');
	for (const g of model.groups) {
		for (const [phaseName, hist] of [
			['before', g.before_states],
			['after', g.after_states]
		] as const) {
			lines.push(
				`| ${g.measure} | ${g.criterion ?? 'n/a'} | ${g.cohort} | ${g.control_scope} | ${phaseName} | ${hist.scored} | ${hist.unscored} | ${hist.throttled} | ${hist.error} | ${hist.unavailable} | ${hist.not_applicable} |`
			);
		}
	}

	return lines.join('\n') + '\n';
}
