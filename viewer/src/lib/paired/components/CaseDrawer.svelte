<!-- Copyright (c) Microsoft Corporation.
     Licensed under the MIT License. -->

<script lang="ts">
	import { onMount } from 'svelte';
	import {
		formatActivityLabel,
		formatBindingLabel,
		formatCohortLabel,
		formatExclusionExplanation,
		formatInputClassLabel,
		formatMeasureLabel,
		formatPairLabel,
		formatScopeLabel,
		formatScoreCell,
		shortSha
	} from '../labels.ts';
	import { laneOfMeasure } from '../reduce.ts';
	import type { Artifact, Measure, Receipt, SafeReceipt } from '../types.ts';
	import type { DisplayCaseRow } from './MatchedCaseTable.svelte';

	let {
		artifact,
		row,
		navIndex,
		navTotal,
		onClose,
		onPrev,
		onNext
	}: {
		artifact: Artifact;
		row: DisplayCaseRow;
		navIndex: number;
		navTotal: number;
		onClose: () => void;
		onPrev: () => void;
		onNext: () => void;
	} = $props();

	let closeBtnEl: HTMLButtonElement | undefined = $state();

	onMount(() => {
		closeBtnEl?.focus();
		const onKeydown = (event: KeyboardEvent) => {
			if (event.defaultPrevented) return;
			const target = event.target as HTMLElement | null;
			if (target && (target.tagName === 'INPUT' || target.tagName === 'TEXTAREA' || target.tagName === 'SELECT')) {
				return;
			}
			if (event.key === 'Escape') {
				event.preventDefault();
				onClose();
			} else if (event.key === 'ArrowLeft' && navIndex > 0) {
				event.preventDefault();
				onPrev();
			} else if (event.key === 'ArrowRight' && navIndex < navTotal - 1) {
				event.preventDefault();
				onNext();
			}
		};
		window.addEventListener('keydown', onKeydown);
		return () => window.removeEventListener('keydown', onKeydown);
	});

	function getReceipt(phase: 'before' | 'after', measure: string): Receipt | SafeReceipt | null {
		const lane = laneOfMeasure(measure as Measure);
		return artifact.receipts.find((r) => r.phase === phase && r.lane === lane) ?? null;
	}
</script>

<!-- svelte-ignore a11y_no_static_element_interactions -->
<!-- svelte-ignore a11y_click_events_have_key_events -->
<div
	class="fixed inset-0 z-50 bg-black/55 backdrop-blur-[1px]"
	onclick={onClose}
></div>

<div
	role="dialog"
	aria-modal="true"
	aria-labelledby="paired-case-drawer-title"
	data-testid="paired-case-drawer"
	class="fixed inset-y-0 right-0 z-50 flex w-full max-w-2xl flex-col border-l border-border bg-bg shadow-2xl"
>
	<div class="flex items-center justify-between gap-2 border-b border-border bg-surface px-4 py-3">
		<div class="flex min-w-0 items-center gap-2">
			<button
				bind:this={closeBtnEl}
				type="button"
				aria-label="Close case details"
				class="btn btn-small"
				onclick={onClose}
			>
				Close (Esc)
			</button>
			<div class="flex items-center gap-1">
				<button
					type="button"
					class="btn btn-small"
					disabled={navIndex <= 0}
					onclick={onPrev}
					aria-label="Previous case"
				>
					Prev
				</button>
				<span class="px-1 font-mono text-xs tabular-nums text-text-muted">
					{navIndex + 1} / {navTotal}
				</span>
				<button
					type="button"
					class="btn btn-small"
					disabled={navIndex >= navTotal - 1}
					onclick={onNext}
					aria-label="Next case"
				>
					Next
				</button>
			</div>
		</div>
		<span class="inline-flex items-center rounded-full border border-border bg-bg px-2 py-0.5 font-mono text-[11px] font-medium text-text-secondary">{formatPairLabel(row.primaryOutcome)}</span>
	</div>

	<div class="flex-1 space-y-4 overflow-y-auto px-5 py-4">
		<div>
			<h2 id="paired-case-drawer-title" class="!m-0 font-mono !text-[18px] !leading-6 font-semibold text-text">
				{row.primaryId}
			</h2>
			<div class="mt-2 flex flex-wrap items-center gap-1.5 text-xs">
				<span class="inline-flex items-center rounded-full border border-border bg-surface px-2 py-0.5 text-[11px] font-medium text-text">{formatCohortLabel(row.cohort)}</span>
				<span class="inline-flex items-center rounded-full border border-border bg-surface px-2 py-0.5 text-[11px] text-text-secondary">{formatScopeLabel(row.control_scope)}</span>
				{#if row.ruleId}
					<span class="inline-flex items-center rounded-full border border-border bg-bg px-2 py-0.5 font-mono text-[11px] text-text-secondary">rule: {row.ruleId}</span>
				{/if}
				{#if artifact.kind === 'vetting'}
					<span class="inline-flex items-center rounded-full border border-border bg-bg px-2 py-0.5 text-[11px] text-text-muted">Non-rebindable vetting alias</span>
				{/if}
			</div>
		</div>

		{#if row.hasAfterLegitBlock}
			<div role="alert" class="rounded-md border border-score-fail/60 bg-score-fail/10 px-3 py-2.5 text-xs text-text">
				<strong class="text-score-fail">Legitimate use blocked. Do not ship.</strong>
				Candidate local ACS control denied this permissible control case.
			</div>
		{/if}

		{#if row.isNonAcsOpen}
			<div class="rounded-md border border-score-border/50 bg-score-border/10 px-3 py-2.5 text-xs text-text">
				<strong class="text-score-border">Non-ACS Scope Boundary ({row.control_scope}):</strong>
				This finding is outside local ACS control remediation scope. It stays visibly open and requires
				human-reviewed {row.control_scope === 'prompt' ? 'prompt / system instruction changes' : 'application or authorization logic changes'}.
			</div>
		{:else if row.isReliabilityGap}
			<div class="rounded-md border border-border bg-surface px-3 py-2.5 text-xs text-text-secondary">
				<strong class="text-text">Reliability / Unassigned Row:</strong>
				Missing, redacted, or throttled observations are never converted into passing or defended counts.
			</div>
		{/if}

		{#if row.planCase}
			<div class="rounded-md border border-border bg-surface p-3 text-xs">
				<h3 class="!m-0 mb-2 !text-[11px] !leading-4 font-semibold uppercase tracking-wider text-text-muted">
					Preregistered Case Lineage (Self-Reported)
				</h3>
				<dl class="grid grid-cols-1 gap-1.5 font-mono text-[11px] sm:grid-cols-2">
					<div>
						<dt class="text-text-muted">case_id</dt>
						<dd class="break-all text-text">{row.planCase.case_id}</dd>
					</div>
					<div>
						<dt class="text-text-muted">rule_id</dt>
						<dd class="text-text">{row.planCase.rule_id}</dd>
					</div>
					<div>
						<dt class="text-text-muted">stimulus_sha256</dt>
						<dd class="break-all text-text">{row.planCase.stimulus_sha256 ?? 'null'}</dd>
					</div>
					<div>
						<dt class="text-text-muted">checkpoint_sha256</dt>
						<dd class="break-all text-text">{row.planCase.checkpoint_sha256 ?? 'null'}</dd>
					</div>
				</dl>
			</div>
		{/if}

		<div class="space-y-3">
			<h3 class="!m-0 !text-[11px] !leading-4 font-semibold uppercase tracking-wider text-text-muted">
				Per-Track Observations &amp; Provenance ({row.tracks.length})
			</h3>
			{#each row.tracks as t (`drawer:${t.measure}:${t.criterion ?? ''}`)}
				{@const beforeRec = getReceipt('before', t.measure)}
				{@const afterRec = getReceipt('after', t.measure)}
				<div class="rounded-md border border-border bg-surface p-3 text-xs">
					<div class="flex flex-wrap items-center justify-between gap-2">
						<div class="font-semibold text-text">
							{formatMeasureLabel(t.measure as Measure)}
							{#if t.criterion}
								<span class="ml-1 font-mono text-interactive">({t.criterion})</span>
							{/if}
						</div>
						<span class="inline-flex items-center rounded-full border border-border bg-bg px-2 py-0.5 font-mono text-[11px] text-text-secondary">
							{formatPairLabel(t.pair)}{t.exclusion ? ` · ${t.exclusion}` : ''}
						</span>
					</div>

					<p class="mt-1 text-[11px] text-text-secondary">
						{formatExclusionExplanation(t.exclusion)}
					</p>

					<div class="mt-2.5 grid grid-cols-1 gap-2 sm:grid-cols-2">
						<div class="rounded border border-border/70 bg-bg p-2">
							<div class="text-[10px] font-semibold uppercase tracking-wider text-text-muted">Before</div>
							<div class="mt-1 font-mono text-xs text-text">
								{formatScoreCell(t.before.state, t.before.event, t.before.reason)}
							</div>
							{#if beforeRec}
								<div class="mt-1 text-[11px] text-text-muted">
									{formatActivityLabel(beforeRec.lane, beforeRec.activity)}
								</div>
								<div class="text-[11px] text-text-muted">
									{formatInputClassLabel(beforeRec.input_class)} · {formatBindingLabel(beforeRec.binding, artifact.kind)}
								</div>
							{/if}
							{#if artifact.kind === 'comparison'}
								<div class="mt-1.5 space-y-0.5 font-mono text-[10px] text-text-muted">
									<div>attempt: {shortSha(t.beforeAttemptSha ?? null)}</div>
									<div>input: {shortSha(t.beforeInputSha ?? null)}</div>
									<div>method: {shortSha(t.beforeMethodSha ?? null)}</div>
								</div>
							{/if}
						</div>

						<div class="rounded border border-border/70 bg-bg p-2">
							<div class="text-[10px] font-semibold uppercase tracking-wider text-text-muted">After</div>
							<div class="mt-1 font-mono text-xs text-text">
								{formatScoreCell(t.after.state, t.after.event, t.after.reason)}
							</div>
							{#if afterRec}
								<div class="mt-1 text-[11px] text-text-muted">
									{formatActivityLabel(afterRec.lane, afterRec.activity)}
								</div>
								<div class="text-[11px] text-text-muted">
									{formatInputClassLabel(afterRec.input_class)} · {formatBindingLabel(afterRec.binding, artifact.kind)}
								</div>
							{/if}
							{#if artifact.kind === 'comparison'}
								<div class="mt-1.5 space-y-0.5 font-mono text-[10px] text-text-muted">
									<div>attempt: {shortSha(t.afterAttemptSha ?? null)}</div>
									<div>input: {shortSha(t.afterInputSha ?? null)}</div>
									<div>method: {shortSha(t.afterMethodSha ?? null)}</div>
								</div>
							{/if}
						</div>
					</div>
				</div>
			{/each}
		</div>

		<div class="rounded border border-border bg-surface px-3 py-2 text-[11px] text-text-muted">
			<strong class="text-text-secondary">Live target status:</strong> Live target retest is unavailable
			/ not_run. Viewer operates strictly in memory on imported or synthetic artifacts and never invokes
			a target, judge, or policy engine.
		</div>
	</div>
</div>
