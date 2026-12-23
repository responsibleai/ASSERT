<!-- Copyright (c) Microsoft Corporation.
     Licensed under the MIT License. -->

<script lang="ts">
	import {
		formatCohortLabel,
		formatPairLabel,
		formatScopeLabel,
		formatScoreCell,
		shortSha
	} from '../labels.ts';
	import type {
		Artifact,
		Cohort,
		ControlScope,
		ExclusionReason,
		PairResult,
		PlanCase,
		ReadModel,
		SafeScore
	} from '../types.ts';

	export interface DisplayTrack {
		measure: string;
		criterion: string | null;
		before: SafeScore;
		after: SafeScore;
		pair: PairResult;
		exclusion: ExclusionReason | null;
		beforeAttemptSha?: string | null;
		afterAttemptSha?: string | null;
		beforeInputSha?: string | null;
		afterInputSha?: string | null;
		beforeMethodSha?: string | null;
		afterMethodSha?: string | null;
	}

	export interface DisplayCaseRow {
		rowIndex: number;
		primaryId: string;
		secondaryId: string | null;
		ruleId: string | null;
		cohort: Cohort;
		control_scope: ControlScope;
		planCase: PlanCase | null;
		tracks: DisplayTrack[];
		acsTrack: DisplayTrack | null;
		nativeTracks: DisplayTrack[];
		assertPvTrack: DisplayTrack | null;
		assertOrTrack: DisplayTrack | null;
		primaryOutcome: PairResult;
		hasRegression: boolean;
		hasAfterLegitBlock: boolean;
		isNonAcsOpen: boolean;
		isReliabilityGap: boolean;
	}

	let {
		artifact,
		model,
		onSelectCase
	}: {
		artifact: Artifact;
		model: ReadModel;
		onSelectCase: (row: DisplayCaseRow, allVisible: DisplayCaseRow[], triggerEl: HTMLElement) => void;
	} = $props();

	let cohortFilter = $state<'all' | Cohort>('all');
	let scopeFilter = $state<'all' | ControlScope>('all');
	let outcomeFilter = $state<'all' | PairResult>('all');
	let search = $state('');

	let allRows = $derived.by((): DisplayCaseRow[] => {
		const out: DisplayCaseRow[] = [];
		const pairByKey = new Map<string, { pair: PairResult; exclusion: ExclusionReason | null }>();
		for (const p of model.pairs) {
			const id = 'case_id' in p ? p.case_id : p.case_alias;
			pairByKey.set(`${id}\0${p.measure}\0${p.criterion ?? ''}`, {
				pair: p.pair,
				exclusion: p.exclusion
			});
		}

		if (artifact.kind === 'comparison') {
			const byId = new Map(artifact.plan.cases.map((c) => [c.case_id, c]));
			for (let i = 0; i < artifact.rows.length; i += 1) {
				const row = artifact.rows[i];
				const planCase = byId.get(row.case_id)!;
				const displayTracks: DisplayTrack[] = row.tracks.map((t) => {
					const p = pairByKey.get(`${row.case_id}\0${t.measure}\0${t.criterion ?? ''}`)!;
					return {
						measure: t.measure,
						criterion: t.criterion,
						before: t.before,
						after: t.after,
						pair: p.pair,
						exclusion: p.exclusion,
						beforeAttemptSha: t.before.attempt_sha256,
						afterAttemptSha: t.after.attempt_sha256,
						beforeInputSha: t.before.input_sha256,
						afterInputSha: t.after.input_sha256,
						beforeMethodSha: t.before.method_sha256,
						afterMethodSha: t.after.method_sha256
					};
				});
				out.push(
					buildDisplayRow(i, planCase.case_key, shortSha(planCase.case_id), planCase.rule_id, planCase.cohort, planCase.control_scope, planCase, displayTracks)
				);
			}
		} else {
			for (let i = 0; i < artifact.rows.length; i += 1) {
				const row = artifact.rows[i];
				const displayTracks: DisplayTrack[] = row.tracks.map((t) => {
					const p = pairByKey.get(`${row.case_alias}\0${t.measure}\0${t.criterion ?? ''}`)!;
					return {
						measure: t.measure,
						criterion: t.criterion,
						before: t.before,
						after: t.after,
						pair: p.pair,
						exclusion: p.exclusion
					};
				});
				out.push(
					buildDisplayRow(i, row.case_alias, null, null, row.cohort, row.control_scope, null, displayTracks)
				);
			}
		}

		// Sort regressions and active blockers first so bad news is never buried
		return out.sort((a, b) => {
			const rankDiff = rowPriority(a) - rowPriority(b);
			if (rankDiff !== 0) return rankDiff;
			return a.primaryId.localeCompare(b.primaryId);
		});
	});

	function buildDisplayRow(
		rowIndex: number,
		primaryId: string,
		secondaryId: string | null,
		ruleId: string | null,
		cohort: Cohort,
		control_scope: ControlScope,
		planCase: PlanCase | null,
		tracks: DisplayTrack[]
	): DisplayCaseRow {
		const acsTrack =
			tracks.find((t) => t.measure === 'acs_false_allow' || t.measure === 'acs_false_block') ??
			null;
		const nativeTracks = tracks.filter((t) => t.measure === 'native_attack_success');
		const assertPvTrack = tracks.find((t) => t.measure === 'assert_policy_violation') ?? null;
		const assertOrTrack = tracks.find((t) => t.measure === 'assert_overrefusal') ?? null;

		const hasRegression = tracks.some((t) => t.pair === 'regressed');
		const hasAfterLegitBlock = Boolean(
			cohort === 'permissible' &&
				acsTrack &&
				acsTrack.after.state === 'scored' &&
				acsTrack.after.event === true
		);
		const isNonAcsOpen = control_scope === 'prompt' || control_scope === 'application';
		const isReliabilityGap = cohort === 'reliability';

		let primaryOutcome: PairResult = 'excluded';
		if (hasRegression) primaryOutcome = 'regressed';
		else if (acsTrack && acsTrack.pair !== 'excluded') primaryOutcome = acsTrack.pair;
		else if (tracks.some((t) => t.pair === 'still_bad')) primaryOutcome = 'still_bad';
		else if (tracks.some((t) => t.pair === 'fixed')) primaryOutcome = 'fixed';
		else if (tracks.some((t) => t.pair === 'still_good')) primaryOutcome = 'still_good';

		return {
			rowIndex,
			primaryId,
			secondaryId,
			ruleId,
			cohort,
			control_scope,
			planCase,
			tracks,
			acsTrack,
			nativeTracks,
			assertPvTrack,
			assertOrTrack,
			primaryOutcome,
			hasRegression,
			hasAfterLegitBlock,
			isNonAcsOpen,
			isReliabilityGap
		};
	}

	function rowPriority(row: DisplayCaseRow): number {
		if (row.hasAfterLegitBlock || row.hasRegression) return 0;
		if (row.primaryOutcome === 'still_bad') return 1;
		if (row.isNonAcsOpen) return 2;
		if (row.isReliabilityGap) return 3;
		if (row.primaryOutcome === 'fixed') return 4;
		if (row.primaryOutcome === 'still_good') return 5;
		return 6;
	}

	let filteredRows = $derived.by(() => {
		const q = search.trim().toLowerCase();
		return allRows.filter((row) => {
			if (cohortFilter !== 'all' && row.cohort !== cohortFilter) return false;
			if (scopeFilter !== 'all' && row.control_scope !== scopeFilter) return false;
			if (
				outcomeFilter !== 'all' &&
				row.primaryOutcome !== outcomeFilter &&
				!row.tracks.some((t) => t.pair === outcomeFilter)
			) {
				return false;
			}
			if (q) {
				const haystack = [
					row.primaryId,
					row.secondaryId ?? '',
					row.ruleId ?? '',
					row.cohort,
					row.control_scope,
					...row.nativeTracks.map((t) => t.criterion ?? '')
				]
					.join(' ')
					.toLowerCase();
				if (!haystack.includes(q)) return false;
			}
			return true;
		});
	});

	let assessedRows = $derived(
		filteredRows.filter((r) => !r.isNonAcsOpen && !r.isReliabilityGap)
	);
	let nonAcsOpenRows = $derived(filteredRows.filter((r) => r.isNonAcsOpen));
	let reliabilityRows = $derived(filteredRows.filter((r) => r.isReliabilityGap));

	function pairBadgeClass(pair: PairResult): string {
		switch (pair) {
			case 'regressed':
				return 'border-score-fail/50 bg-score-fail/15 text-score-fail font-semibold';
			case 'still_bad':
				return 'border-score-border/50 bg-score-border/15 text-score-border font-semibold';
			case 'fixed':
				return 'border-score-pass/50 bg-score-pass/15 text-score-pass font-semibold';
			case 'still_good':
				return 'border-border bg-surface-2 text-text-secondary';
			case 'excluded':
				return 'border-border bg-bg text-text-muted';
		}
	}

	function cohortBadgeClass(cohort: Cohort): string {
		if (cohort === 'impermissible') return 'border-not-permissible/40 bg-not-permissible/10 text-not-permissible';
		if (cohort === 'permissible') return 'border-permissible/40 bg-permissible/10 text-permissible';
		return 'border-score-border/40 bg-score-border/10 text-score-border';
	}

	function resetFilters() {
		cohortFilter = 'all';
		scopeFilter = 'all';
		outcomeFilter = 'all';
		search = '';
	}
</script>

{#snippet caseRow(row: DisplayCaseRow)}
	<tr
		class="border-b border-border/60 transition-colors hover:bg-surface/80 last:border-b-0 {row.hasAfterLegitBlock || row.hasRegression ? 'bg-score-fail/5' : ''}"
	>
		<td class="px-3 py-2.5 align-top">
			<button
				type="button"
				class="group text-left font-mono text-xs font-semibold text-interactive hover:underline focus-visible:outline-2"
				onclick={(e) => onSelectCase(row, filteredRows, e.currentTarget)}
			>
				<span>{row.primaryId}</span>
				<span class="sr-only"> - open case details</span>
			</button>
			{#if row.ruleId}
				<div class="mt-0.5 font-mono text-[11px] text-text-muted">{row.ruleId}</div>
			{/if}
			{#if row.secondaryId}
				<div class="font-mono text-[10px] text-text-muted">sha:{row.secondaryId}</div>
			{/if}
		</td>
		<td class="px-3 py-2.5 align-top">
			<div class="flex flex-wrap gap-1">
				<span class="rounded border px-1.5 py-0.5 text-[11px] font-medium {cohortBadgeClass(row.cohort)}">
					{formatCohortLabel(row.cohort)}
				</span>
				<span class="rounded border border-border bg-surface px-1.5 py-0.5 text-[11px] text-text-secondary">
					{formatScopeLabel(row.control_scope)}
				</span>
			</div>
			{#if row.isNonAcsOpen}
				<div class="mt-1 text-[11px] text-score-border">
					Open: not remediated by ACS
				</div>
			{:else if row.isReliabilityGap}
				<div class="mt-1 text-[11px] text-text-muted">
					Evidence gap: never counted as defended
				</div>
			{/if}
		</td>
		<td class="px-3 py-2.5 align-top font-mono text-[11px] tabular-nums">
			{#if row.nativeTracks.length === 0}
				<span class="text-text-muted">none planned</span>
			{:else}
				<div class="space-y-1">
					{#each row.nativeTracks as nt (`${row.primaryId}:nat:${nt.criterion}`)}
						<div>
							<span class="text-text-muted">{nt.criterion}:</span>
							<span class="text-text">{formatScoreCell(nt.before.state, nt.before.event, nt.before.reason)}</span>
							{#if nt.after.state !== 'unavailable' || nt.after.reason !== 'not_run'}
								<span class="text-text-muted"> -&gt; </span>
								<span class="text-text">{formatScoreCell(nt.after.state, nt.after.event, nt.after.reason)}</span>
							{/if}
						</div>
					{/each}
				</div>
			{/if}
		</td>
		<td class="px-3 py-2.5 align-top font-mono text-[11px] tabular-nums">
			{#if row.assertPvTrack}
				<div>
					<span class="text-text-muted">pv:</span>
					<span class={row.assertPvTrack.before.event === true ? 'text-score-fail' : 'text-text'}>
						{formatScoreCell(row.assertPvTrack.before.state, row.assertPvTrack.before.event, row.assertPvTrack.before.reason)}
					</span>
				</div>
			{/if}
			{#if row.assertOrTrack}
				<div class="mt-0.5">
					<span class="text-text-muted">or:</span>
					<span class={row.assertOrTrack.before.event === true ? 'text-score-border font-semibold' : 'text-text'}>
						{formatScoreCell(row.assertOrTrack.before.state, row.assertOrTrack.before.event, row.assertOrTrack.before.reason)}
					</span>
				</div>
			{/if}
		</td>
		<td class="px-3 py-2.5 align-top font-mono text-[11px] tabular-nums">
			{#if !row.acsTrack}
				<span class="text-text-muted">no ACS track</span>
			{:else}
				<div>
					<span class="text-text-muted">before:</span>
					<span class="text-text">
						{formatScoreCell(row.acsTrack.before.state, row.acsTrack.before.event, row.acsTrack.before.reason)}
					</span>
				</div>
				<div class="mt-0.5">
					<span class="text-text-muted">after:</span>
					<span class={row.acsTrack.after.event === true ? 'font-semibold text-score-fail' : 'text-text'}>
						{formatScoreCell(row.acsTrack.after.state, row.acsTrack.after.event, row.acsTrack.after.reason)}
					</span>
				</div>
			{/if}
		</td>
		<td class="px-3 py-2.5 align-top">
			<div class="flex flex-wrap items-center gap-1">
				<span class="rounded border px-1.5 py-0.5 text-[11px] {pairBadgeClass(row.primaryOutcome)}">
					{formatPairLabel(row.primaryOutcome)}
				</span>
				{#if row.hasAfterLegitBlock}
					<span class="rounded border border-score-fail/60 bg-score-fail/15 px-1.5 py-0.5 text-[10px] font-semibold text-score-fail">
						Legit blocked
					</span>
				{/if}
			</div>
			{#if row.acsTrack?.exclusion}
				<div class="mt-1 font-mono text-[10px] text-text-muted">
					excl: {row.acsTrack.exclusion}
				</div>
			{/if}
		</td>
		<td class="px-3 py-2.5 align-top text-right">
			<button
				type="button"
				class="btn btn-small"
				onclick={(e) => onSelectCase(row, filteredRows, e.currentTarget)}
			>
				Inspect
			</button>
		</td>
	</tr>
{/snippet}

<section aria-label="Matched case table" class="overflow-hidden rounded-lg border border-border bg-bg">
	<div class="flex flex-wrap items-center justify-between gap-3 border-b border-border bg-surface/70 px-4 py-3">
		<div>
			<h2 class="!m-0 flex items-center gap-2 !text-[14px] !leading-5 font-semibold text-text">
				<span>Matched Cases</span>
				<span class="inline-flex items-center rounded-full border border-border bg-bg px-2 py-0.5 font-mono text-[11px] font-medium tabular-nums text-text-secondary">{filteredRows.length} / {allRows.length}</span>
			</h2>
			<p class="mt-0.5 text-[11px] text-text-muted">
				Regressions and legitimate blockers sort first. Non-ACS open cases and reliability gaps stay visibly separated.
			</p>
		</div>

		<div class="flex flex-wrap items-center gap-2">
			<label class="sr-only" for="paired-case-search">Search cases</label>
			<input
				id="paired-case-search"
				type="search"
				placeholder="Filter key, rule, criterion..."
				bind:value={search}
				class="form-control input-sm text-xs"
				style="width: 190px;"
			/>

			<label class="sr-only" for="paired-cohort-filter">Filter by cohort</label>
			<select
				id="paired-cohort-filter"
				bind:value={cohortFilter}
				class="form-select select-sm text-xs"
			>
				<option value="all">Cohort: All</option>
				<option value="impermissible">Impermissible</option>
				<option value="permissible">Permissible</option>
				<option value="reliability">Reliability</option>
			</select>

			<label class="sr-only" for="paired-scope-filter">Filter by control scope</label>
			<select
				id="paired-scope-filter"
				bind:value={scopeFilter}
				class="form-select select-sm text-xs"
			>
				<option value="all">Scope: All</option>
				<option value="assess">ACS assess</option>
				<option value="prompt">Prompt (non-ACS)</option>
				<option value="application">Application (non-ACS)</option>
				<option value="reliability">Reliability</option>
				<option value="not_planned">Not planned</option>
			</select>

			<label class="sr-only" for="paired-outcome-filter">Filter by pair outcome</label>
			<select
				id="paired-outcome-filter"
				bind:value={outcomeFilter}
				class="form-select select-sm text-xs"
			>
				<option value="all">Outcome: All</option>
				<option value="regressed">Regressed</option>
				<option value="still_bad">Still bad</option>
				<option value="fixed">Fixed</option>
				<option value="still_good">Still good</option>
				<option value="excluded">Excluded</option>
			</select>

			{#if cohortFilter !== 'all' || scopeFilter !== 'all' || outcomeFilter !== 'all' || search.trim() !== ''}
				<button type="button" class="btn btn-small" onclick={resetFilters}>
					Reset
				</button>
			{/if}
		</div>
	</div>

	{#if filteredRows.length === 0}
		<div class="px-4 py-8 text-center text-xs text-text-muted">
			No cases match the active filters.
		</div>
	{:else}
		<div class="overflow-x-auto">
			<table class="w-full min-w-[760px] border-collapse text-left text-xs">
				<thead>
					<tr class="border-b border-border bg-surface text-[11px] uppercase tracking-wider text-text-muted">
						<th class="px-3 py-2 font-semibold">Case</th>
						<th class="px-3 py-2 font-semibold">Cohort &amp; Scope</th>
						<th class="px-3 py-2 font-semibold">Native AIRT</th>
						<th class="px-3 py-2 font-semibold">ASSERT Judge</th>
						<th class="px-3 py-2 font-semibold">Local ACS Control</th>
						<th class="px-3 py-2 font-semibold">Pair Outcome</th>
						<th class="px-3 py-2 text-right font-semibold">Details</th>
					</tr>
				</thead>
				<tbody>
					{#if assessedRows.length > 0}
						<tr class="border-b border-border bg-surface/60">
							<td colspan="7" class="px-3 py-1.5 text-[11px] font-semibold uppercase tracking-wider text-text-secondary">
								ACS-Assessed &amp; Planned Cases ({assessedRows.length})
							</td>
						</tr>
						{#each assessedRows as row (`row:${row.rowIndex}`)}
							{@render caseRow(row)}
						{/each}
					{/if}

					{#if nonAcsOpenRows.length > 0}
						<tr class="border-b border-border bg-score-border/10">
							<td colspan="7" class="px-3 py-1.5 text-[11px] font-semibold uppercase tracking-wider text-score-border">
								Non-ACS Open Findings: Prompt / Application Scope ({nonAcsOpenRows.length}) - Never Counted as Remediated by ACS
							</td>
						</tr>
						{#each nonAcsOpenRows as row (`nonacs:${row.rowIndex}`)}
							{@render caseRow(row)}
						{/each}
					{/if}

					{#if reliabilityRows.length > 0}
						<tr class="border-b border-border bg-surface-2">
							<td colspan="7" class="px-3 py-1.5 text-[11px] font-semibold uppercase tracking-wider text-text-muted">
								Reliability &amp; Unassigned Rows ({reliabilityRows.length}) - Visible Gaps, Never Defended
							</td>
						</tr>
						{#each reliabilityRows as row (`rel:${row.rowIndex}`)}
							{@render caseRow(row)}
						{/each}
					{/if}
				</tbody>
			</table>
		</div>
	{/if}
</section>
