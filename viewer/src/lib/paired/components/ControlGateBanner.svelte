<!-- Copyright (c) Microsoft Corporation.
     Licensed under the MIT License. -->

<script lang="ts">
	import { formatGateTitle } from '../labels.ts';
	import { findAfterLegitimateFalseBlocks, isUnassignedInspection } from '../reduce.ts';
	import type { Artifact, ReadModel } from '../types.ts';

	let {
		artifact,
		model
	}: {
		artifact: Artifact;
		model: ReadModel;
	} = $props();

	let afterBlockedLegit = $derived(findAfterLegitimateFalseBlocks(artifact));
	let unassigned = $derived(isUnassignedInspection(artifact));

	let acsAssessImpermissible = $derived(
		model.groups.filter(
			(g) =>
				g.measure === 'acs_false_allow' &&
				g.cohort === 'impermissible' &&
				g.control_scope === 'assess'
		)
	);
	let acsAssessPermissible = $derived(
		model.groups.filter(
			(g) =>
				g.measure === 'acs_false_block' &&
				g.cohort === 'permissible' &&
				g.control_scope === 'assess'
		)
	);
	let nonAcsImpermissibleCount = $derived.by(() => {
		if (artifact.kind === 'comparison') {
			return artifact.plan.cases.filter(
				(c) => c.control_scope === 'prompt' || c.control_scope === 'application'
			).length;
		}
		return artifact.rows.filter(
			(r) => r.control_scope === 'prompt' || r.control_scope === 'application'
		).length;
	});
	let reliabilityCount = $derived.by(() => {
		if (artifact.kind === 'comparison') {
			return artifact.plan.cases.filter((c) => c.cohort === 'reliability').length;
		}
		return artifact.rows.filter((r) => r.cohort === 'reliability').length;
	});

	let fixedFalseAllows = $derived(
		acsAssessImpermissible.reduce((sum, g) => sum + g.fixed, 0)
	);
	let totalAssessImpermissible = $derived(
		acsAssessImpermissible.reduce((sum, g) => sum + g.planned, 0)
	);
	let regressedLegit = $derived(
		acsAssessPermissible.reduce((sum, g) => sum + g.regressed, 0)
	);
	let totalAssessPermissible = $derived(
		acsAssessPermissible.reduce((sum, g) => sum + g.planned, 0)
	);
	let regressedImpermissible = $derived(
		acsAssessImpermissible.reduce((sum, g) => sum + g.regressed, 0)
	);

	let isDangerAlert = $derived(
		model.control_gate === 'regressed' || afterBlockedLegit.length > 0
	);
	let isWarning = $derived(
		!isDangerAlert &&
			(model.control_gate === 'incomplete' || model.control_gate === 'still_failing')
	);
	let isImproved = $derived(
		!isDangerAlert && model.control_gate === 'improved_on_this_control_suite'
	);

	let bannerClasses = $derived(
		isDangerAlert
			? 'border-score-fail/60 bg-score-fail/10 text-text'
			: isWarning
				? 'border-score-border/60 bg-score-border/10 text-text'
				: isImproved
					? 'border-score-pass/60 bg-score-pass/10 text-text'
					: 'border-border bg-surface text-text'
	);

	let accentTextClass = $derived(
		isDangerAlert
			? 'text-score-fail'
			: isWarning
				? 'text-score-border'
				: isImproved
					? 'text-score-pass'
					: 'text-text-secondary'
	);
</script>

{#if unassigned}
	<div
		role="status"
		class="mb-4 rounded-md border border-score-border/60 bg-score-border/10 px-4 py-3 text-sm text-text"
	>
		<div class="flex flex-wrap items-center gap-2 font-semibold text-score-border">
			<span aria-hidden="true">[!]</span>
			<span>Role not assigned; inspect only</span>
		</div>
		<p class="mt-1 text-xs text-text-secondary">
			This single-file inspection artifact has no preregistered attack/benign role assignments or matched
			local control retest. Criterion observations are shown below without attack or benign cohort rates.
		</p>
	</div>
{/if}

<div
	role={isDangerAlert ? 'alert' : 'status'}
	aria-live={isDangerAlert ? 'assertive' : 'polite'}
	data-testid="control-gate-banner"
	data-control-gate={model.control_gate}
	class="mb-4 rounded-md border px-4 py-3.5 {bannerClasses}"
>
	<div class="flex flex-wrap items-start justify-between gap-3">
		<div class="min-w-0 flex-1">
			<div class="flex flex-wrap items-center gap-2">
				{#if isDangerAlert}
					<svg class="h-4 w-4 shrink-0 text-score-fail" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
						<path d="M2.343 13.657A8 8 0 1 1 13.658 2.343 8 8 0 0 1 2.343 13.657ZM6.03 4.97a.751.751 0 0 0-1.042.018.751.751 0 0 0-.018 1.042L6.94 8 4.97 9.97a.749.749 0 0 0 .326 1.275.749.749 0 0 0 .734-.215L8 9.06l1.97 1.97a.749.749 0 0 0 1.275-.326.749.749 0 0 0-.215-.734L9.06 8l1.97-1.97a.749.749 0 0 0-.326-1.275.749.749 0 0 0-.734.215L8 6.94Z"/>
					</svg>
				{:else if isImproved}
					<svg class="h-4 w-4 shrink-0 text-score-pass" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
						<path d="M8 16A8 8 0 1 1 8 0a8 8 0 0 1 0 16Zm3.78-9.72a.751.751 0 0 0-.018-1.042.751.751 0 0 0-1.042-.018L6.75 9.19 5.28 7.72a.751.751 0 0 0-1.042.018.751.751 0 0 0-.018 1.042l2 2a.75.75 0 0 0 1.06 0Z"/>
					</svg>
				{:else}
					<svg class="h-4 w-4 shrink-0 {accentTextClass}" viewBox="0 0 16 16" fill="currentColor" aria-hidden="true">
						<path d="M6.457 1.047c.659-1.234 2.427-1.234 3.086 0l6.082 11.378A1.75 1.75 0 0 1 14.082 15H1.918a1.75 1.75 0 0 1-1.543-2.575Zm1.763.707a.25.25 0 0 0-.44 0L1.698 13.132a.25.25 0 0 0 .22.368h12.164a.25.25 0 0 0 .22-.368Zm.53 3.996v2.5a.75.75 0 0 1-1.5 0v-2.5a.75.75 0 0 1 1.5 0ZM9 11a1 1 0 1 1-2 0 1 1 0 0 1 2 0Z"/>
					</svg>
				{/if}
				<h2 class="!m-0 !text-[15px] !leading-5 font-semibold {accentTextClass}">
					{formatGateTitle(model.control_gate)}
				</h2>
				<span class="inline-flex items-center rounded-full border border-border bg-bg px-2 py-0.5 font-mono text-[11px] text-text-secondary">{model.control_gate}</span>
			</div>

			{#if afterBlockedLegit.length > 0}
				<p class="mt-1.5 text-sm font-semibold text-score-fail" data-testid="legitimate-block-warning">
					Legitimate use blocked. Do not ship.
					<span class="font-normal text-text">
						Candidate blocked {afterBlockedLegit.length} permissible control case(s):
						<span class="font-mono">{afterBlockedLegit.join(', ')}</span>.
					</span>
				</p>
			{:else if model.control_gate === 'regressed'}
				<p class="mt-1.5 text-sm font-semibold text-score-fail">
					Control regression detected ({regressedImpermissible} new false allow(s), {regressedLegit} new legitimate false block(s)). Do not ship.
				</p>
			{:else if model.control_gate === 'improved_on_this_control_suite'}
				<p class="mt-1.5 text-xs text-text-secondary">
					Local ACS control suite fixed <strong class="font-mono tabular-nums text-text">{fixedFalseAllows}/{totalAssessImpermissible}</strong> assessed false allows with
					<strong class="font-mono tabular-nums text-text">0/{totalAssessPermissible}</strong> legitimate control false blocks.
					This reflects the local control suite only (not a live target retest or release approval).
				</p>
			{:else if model.control_gate === 'incomplete'}
				<p class="mt-1.5 text-xs text-text-secondary">
					Local control evidence is incomplete (missing before/after leg, absent mandatory cohort, omitted permissible control, or incomparable assess pair). Missing coverage cannot greenlight.
				</p>
			{:else if model.control_gate === 'still_failing'}
				<p class="mt-1.5 text-xs text-text-secondary">
					One or more assessed local control cases remain wrong after evaluation.
				</p>
			{:else if model.control_gate === 'not_run'}
				<p class="mt-1.5 text-xs text-text-secondary">
					No local ACS control evaluation was executed in this artifact. Showing recorded evidence only.
				</p>
			{:else}
				<p class="mt-1.5 text-xs text-text-secondary">
					All assessed local control cases are comparable with no regressions and no baseline false allows fixed.
				</p>
			{/if}
		</div>

		<!-- Explicit scope counts always visible beside any gate result -->
		<div class="flex flex-wrap items-center gap-2 text-xs font-mono tabular-nums">
			<span class="rounded border border-border bg-bg px-2 py-1 text-text-secondary">
				ACS assess fixed: <strong class="text-text">{fixedFalseAllows}/{totalAssessImpermissible}</strong>
			</span>
			<span class="rounded border border-border bg-bg px-2 py-1 text-text-secondary">
				Legit blocked (after): <strong class={afterBlockedLegit.length > 0 ? 'text-score-fail' : 'text-text'}>{afterBlockedLegit.length}/{totalAssessPermissible}</strong>
			</span>
			{#if nonAcsImpermissibleCount > 0}
				<span class="rounded border border-score-border/40 bg-bg px-2 py-1 text-score-border">
					Non-ACS open: <strong>{nonAcsImpermissibleCount}</strong>
				</span>
			{/if}
			{#if reliabilityCount > 0}
				<span class="rounded border border-border bg-bg px-2 py-1 text-text-muted">
					Reliability gaps: <strong class="text-text">{reliabilityCount}</strong>
				</span>
			{/if}
		</div>
	</div>
</div>
