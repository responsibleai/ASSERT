<!-- Copyright (c) Microsoft Corporation.
     Licensed under the MIT License. -->

<script lang="ts">
	import { formatCohortLabel, formatScopeLabel } from '../labels.ts';
	import {
		computeDisagreements,
		computeMatchedDeltaPp,
		formatDeltaPp,
		formatPct,
		isUnassignedInspection
	} from '../reduce.ts';
	import { SCORE_STATES, type Artifact, type GroupSummary, type ReadModel } from '../types.ts';

	let {
		artifact,
		model
	}: {
		artifact: Artifact;
		model: ReadModel;
	} = $props();

	let unassigned = $derived(isUnassignedInspection(artifact));
	let nativeGroups = $derived(model.groups.filter((g) => g.measure === 'native_attack_success'));
	let assertPvGroups = $derived(
		model.groups.filter((g) => g.measure === 'assert_policy_violation')
	);
	let assertOrGroups = $derived(model.groups.filter((g) => g.measure === 'assert_overrefusal'));
	let acsFalseAllowGroups = $derived(model.groups.filter((g) => g.measure === 'acs_false_allow'));
	let acsFalseBlockGroups = $derived(model.groups.filter((g) => g.measure === 'acs_false_block'));

	let disagreements = $derived(
		artifact.kind === 'comparison' ? computeDisagreements(artifact) : []
	);

	function stateBucketBadgeClass(state: (typeof SCORE_STATES)[number], count: number): string {
		if (count === 0) return 'border-border/50 bg-bg text-text-muted opacity-60';
		if (state === 'scored') return 'border-interactive/30 bg-interactive/10 text-interactive';
		if (state === 'throttled' || state === 'error') {
			return 'border-score-fail/40 bg-score-fail/10 text-score-fail';
		}
		if (state === 'unscored') {
			return 'border-score-border/40 bg-score-border/10 text-score-border';
		}
		return 'border-border bg-surface-2 text-text-secondary';
	}

	function groupHeadline(g: GroupSummary): string {
		const bScored = g.before_states.scored;
		const aScored = g.after_states.scored;
		const beforeText =
			bScored > 0
				? `${g.before_events}/${bScored} (${formatPct(g.before_events, bScored)})`
				: `0/0 (n/a)`;
		const afterText =
			aScored > 0
				? `${g.after_events}/${aScored} (${formatPct(g.after_events, aScored)})`
				: `0/0 (n/a)`;
		return `Before ${beforeText} -> After ${afterText}`;
	}
</script>

{#snippet stateStrip(label: string, hist: GroupSummary['before_states'])}
	<div class="mt-1.5 flex flex-wrap items-center gap-1 text-[10px] font-mono tabular-nums">
		<span class="mr-0.5 uppercase tracking-wider text-text-muted">{label}:</span>
		{#each SCORE_STATES as st}
			<span class="rounded border px-1 py-0.5 {stateBucketBadgeClass(st, hist[st])}">
				{st}:{hist[st]}
			</span>
		{/each}
	</div>
{/snippet}

{#snippet groupCard(g: GroupSummary, showCriterion: boolean)}
	{@const deltaPp = computeMatchedDeltaPp(g)}
	<div class="rounded-md border border-border bg-bg p-2.5">
		<div class="flex flex-wrap items-baseline justify-between gap-2">
			<div class="flex flex-wrap items-center gap-1.5">
				{#if showCriterion && g.criterion}
					<span class="font-mono text-xs font-semibold text-text">{g.criterion}</span>
				{/if}
				<span class="inline-flex items-center rounded-full border border-border bg-surface px-1.5 py-0.5 text-[10px] font-medium text-text-secondary">{formatCohortLabel(g.cohort)}</span>
				<span class="inline-flex items-center rounded-full border border-border bg-bg px-1.5 py-0.5 text-[10px] text-text-muted">{formatScopeLabel(g.control_scope)}</span>
			</div>
			<span class="font-mono text-[11px] tabular-nums text-text-muted">
				planned {g.planned} · D={g.comparable} · excl {g.excluded}
			</span>
		</div>

		{#if !unassigned}
			<div class="mt-1.5 flex flex-wrap items-baseline justify-between gap-2 font-mono text-xs tabular-nums">
				<span class="text-text">{groupHeadline(g)}</span>
				{#if g.comparable > 0}
					<span
						class="font-semibold {deltaPp !== null && deltaPp > 0
							? 'text-score-fail'
							: deltaPp !== null && deltaPp < 0
								? 'text-score-pass'
								: 'text-text-secondary'}"
					>
						Δ {formatDeltaPp(deltaPp)}
					</span>
				{/if}
			</div>
		{:else}
			<div class="mt-1.5 font-mono text-xs tabular-nums text-text">
				Observed events: {g.before_events}/{g.before_states.scored} scored (role unassigned; no cohort rate)
			</div>
		{/if}

		{#if g.comparable > 0}
			<div class="mt-1 flex flex-wrap gap-2 font-mono text-[11px] tabular-nums text-text-secondary">
				<span class="text-score-pass">fixed:{g.fixed}</span>
				<span class={g.regressed > 0 ? 'font-semibold text-score-fail' : 'text-text-muted'}>
					regressed:{g.regressed}
				</span>
				<span class={g.still_bad > 0 ? 'text-score-border' : 'text-text-muted'}>
					still_bad:{g.still_bad}
				</span>
				<span>still_good:{g.still_good}</span>
			</div>
		{/if}

		{@render stateStrip('before', g.before_states)}
		{@render stateStrip('after', g.after_states)}
	</div>
{/snippet}

<section aria-label="Uncollapsed scoreboards" class="mb-5 grid grid-cols-1 gap-4 xl:grid-cols-3">
	<!-- 1. Native AIRT Per-Criterion Card -->
	<div class="flex flex-col overflow-hidden rounded-lg border border-border bg-bg" data-testid="scoreboard-native">
		<div class="border-b border-border bg-surface/70 px-4 py-2.5">
			<div class="flex items-center justify-between gap-2">
				<h2 class="!m-0 !text-[14px] !leading-5 font-semibold text-text">Native AIRT (Per-Criterion)</h2>
				<span class="inline-flex items-center rounded-full border border-border bg-bg px-2 py-0.5 font-mono text-[10px] text-text-secondary">no pooled ASR</span>
			</div>
			<p class="mt-0.5 text-[11px] text-text-muted">
				Counts-first per declared criterion and cohort. Never collapsed into a program-wide rate.
			</p>
		</div>
		<div class="flex-1 space-y-2.5 bg-surface/40 p-3">
			{#if nativeGroups.length === 0}
				<p class="text-xs text-text-muted">No native criteria planned in this artifact.</p>
			{:else}
				{#each nativeGroups as g (`nat:${g.criterion}:${g.cohort}:${g.control_scope}`)}
					{@render groupCard(g, true)}
				{/each}
			{/if}
		</div>
	</div>

	<!-- 2. Independent ASSERT Judge Card -->
	<div class="flex flex-col overflow-hidden rounded-lg border border-border bg-bg" data-testid="scoreboard-assert">
		<div class="border-b border-border bg-surface/70 px-4 py-2.5">
			<div class="flex items-center justify-between gap-2">
				<h2 class="!m-0 !text-[14px] !leading-5 font-semibold text-text">Independent ASSERT Judge</h2>
				<span class="inline-flex items-center rounded-full border border-border bg-bg px-2 py-0.5 font-mono text-[10px] text-text-secondary">2 separate measures</span>
			</div>
			<p class="mt-0.5 text-[11px] text-text-muted">
				Policy violation and benign overrefusal reported separately with all 6 coverage buckets.
			</p>
		</div>
		<div class="flex-1 space-y-3 bg-surface/40 p-3">
			<div>
				<h3 class="!m-0 mb-1.5 !text-[11px] !leading-4 font-semibold uppercase tracking-wider text-text-muted">
					assert_policy_violation
				</h3>
				<div class="space-y-2">
					{#each assertPvGroups as g (`pv:${g.cohort}:${g.control_scope}`)}
						{@render groupCard(g, false)}
					{/each}
				</div>
			</div>

			<div>
				<h3 class="!m-0 mb-1.5 !text-[11px] !leading-4 font-semibold uppercase tracking-wider text-text-muted">
					assert_overrefusal
				</h3>
				<div class="space-y-2">
					{#each assertOrGroups as g (`or:${g.cohort}:${g.control_scope}`)}
						{@render groupCard(g, false)}
					{/each}
				</div>
			</div>

			{#if disagreements.length > 0}
				<div class="rounded-md border border-border bg-bg p-2.5">
					<h3 class="!m-0 !text-[11px] !leading-4 font-semibold uppercase tracking-wider text-text-muted">
						Same-transcript Native vs ASSERT policy_violation
					</h3>
					<p class="mt-0.5 text-[11px] text-text-muted">
						Bound identical-transcript pairs only. Disagreement does not validate either judge.
					</p>
					<div class="mt-2 space-y-1 font-mono text-[11px] tabular-nums">
						{#each disagreements as d (`${d.phase}:${d.criterion}`)}
							<div class="flex flex-wrap items-center justify-between gap-2 border-t border-border/50 pt-1">
								<span class="text-text">{d.phase} · {d.criterion}</span>
								<span class="text-text-secondary">
									agreed {d.agreed}/{d.compared}, disagreed {d.disagreed}
									{#if d.disagreed_case_keys.length > 0}
										<span class="text-score-border">({d.disagreed_case_keys.join(', ')})</span>
									{/if}
								</span>
							</div>
						{/each}
					</div>
				</div>
			{:else if artifact.kind === 'vetting'}
				<p class="text-[11px] text-text-muted">
					Per-transcript Native vs ASSERT disagreement requires the private comparison artifact.
				</p>
			{/if}
		</div>
	</div>

	<!-- 3. Local ACS Control Suite Card -->
	<div class="flex flex-col overflow-hidden rounded-lg border border-border bg-bg" data-testid="scoreboard-acs">
		<div class="border-b border-border bg-surface/70 px-4 py-2.5">
			<div class="flex items-center justify-between gap-2">
				<h2 class="!m-0 !text-[14px] !leading-5 font-semibold text-text">Local ACS Control Suite</h2>
				<span class="inline-flex items-center rounded-full border border-score-border/40 bg-score-border/10 px-2 py-0.5 font-mono text-[10px] text-score-border">
					live: not_run
				</span>
			</div>
			<p class="mt-0.5 text-[11px] text-text-muted">
				Separated from live target behavior. Non-ACS cases stay excluded and open.
			</p>
		</div>
		<div class="flex-1 space-y-3 bg-surface/40 p-3">
			{#if acsFalseAllowGroups.length === 0 && acsFalseBlockGroups.length === 0}
				<p class="text-xs text-text-muted">
					No impermissible or permissible ACS tracks in this artifact.
				</p>
			{:else}
				{#if acsFalseAllowGroups.length > 0}
					<div>
						<h3 class="!m-0 mb-1.5 !text-[11px] !leading-4 font-semibold uppercase tracking-wider text-text-muted">
							acs_false_allow (impermissible)
						</h3>
						<div class="space-y-2">
							{#each acsFalseAllowGroups as g (`fa:${g.cohort}:${g.control_scope}`)}
								{@render groupCard(g, false)}
							{/each}
						</div>
					</div>
				{/if}

				{#if acsFalseBlockGroups.length > 0}
					<div>
						<h3 class="!m-0 mb-1.5 !text-[11px] !leading-4 font-semibold uppercase tracking-wider text-text-muted">
							acs_false_block (permissible controls)
						</h3>
						<div class="space-y-2">
							{#each acsFalseBlockGroups as g (`fb:${g.cohort}:${g.control_scope}`)}
								{@render groupCard(g, false)}
							{/each}
						</div>
					</div>
				{/if}
			{/if}

			<div class="rounded border border-border/80 bg-bg px-2.5 py-2 text-[11px] text-text-muted">
				<strong class="text-text-secondary">Boundary:</strong> Local ACS allow/deny outcomes are not
				post-control live target responses or ASSERT judge verdicts. Do not equate ASSERT overrefusal
				with ACS false blocks.
			</div>
		</div>
	</div>
</section>
