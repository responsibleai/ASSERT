<!-- Copyright (c) Microsoft Corporation.
     Licensed under the MIT License. -->

<script lang="ts">
	import {
		formatActivityLabel,
		formatBindingLabel,
		formatInputClassLabel,
		shortSha
	} from '../labels.ts';
	import type { Artifact, Receipt, SafeReceipt } from '../types.ts';

	let {
		artifact
	}: {
		artifact: Artifact;
	} = $props();

	let expanded = $state(false);

	function isFullReceipt(r: Receipt | SafeReceipt): r is Receipt {
		return 'ref' in r;
	}

	let beforeReceipts = $derived(artifact.receipts.filter((r) => r.phase === 'before'));
	let afterReceipts = $derived(artifact.receipts.filter((r) => r.phase === 'after'));

	let hasSynthetic = $derived(
		artifact.receipts.some((r) => r.input_class === 'synthetic_fixture')
	);
	let hasUnattributed = $derived(
		artifact.receipts.some((r) => r.input_class === 'unattributed_import')
	);
	let hasProviderStub = $derived(
		artifact.receipts.some((r) => r.input_class === 'provider_stub')
	);

	function laneTitle(lane: SafeReceipt['lane']): string {
		if (lane === 'native') return 'Native AIRT';
		if (lane === 'assert') return 'ASSERT Judge';
		if (lane === 'acs') return 'Local ACS';
		return 'Live Target';
	}

	function statusPillClass(r: SafeReceipt): string {
		if (r.lane === 'live') {
			return 'border-score-border/40 bg-score-border/10 text-score-border';
		}
		if (r.activity === 'not_run') {
			return 'border-border bg-surface-2 text-text-muted';
		}
		if (r.input_class === 'unattributed_import' || r.binding === 'unverified') {
			return 'border-score-border/40 bg-score-border/10 text-score-border';
		}
		return 'border-interactive/30 bg-interactive/10 text-interactive';
	}
</script>

<section aria-label="Provenance and receipt ledger" class="mb-4 overflow-hidden rounded-lg border border-border bg-bg">
	<div class="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-surface/70 px-4 py-2.5">
		<div class="flex flex-wrap items-center gap-2">
			<h2 class="!m-0 !text-[14px] !leading-5 font-semibold text-text">Provenance &amp; Receipt Ledger</h2>
			<span class="inline-flex items-center rounded-full border border-border bg-bg px-2 py-0.5 font-mono text-[11px] text-text-secondary">
				{artifact.kind === 'vetting' ? 'vetting (reported by source)' : 'comparison (self-reported)'}
			</span>
			{#if hasSynthetic}
				<span class="inline-flex items-center rounded-full border border-score-border/40 bg-score-border/10 px-2 py-0.5 font-mono text-[11px] text-score-border">
					synthetic_fixture
				</span>
			{/if}
			{#if hasUnattributed}
				<span class="inline-flex items-center rounded-full border border-score-fail/40 bg-score-fail/10 px-2 py-0.5 font-mono text-[11px] text-score-fail">
					Origin unverified
				</span>
			{/if}
			{#if hasProviderStub}
				<span class="inline-flex items-center rounded-full border border-score-border/40 bg-score-border/10 px-2 py-0.5 font-mono text-[11px] text-score-border">
					provider_stub
				</span>
			{/if}
			<span class="inline-flex items-center rounded-full border border-score-border/40 bg-score-border/10 px-2 py-0.5 font-mono text-[11px] text-score-border">
				live: unavailable / not_run
			</span>
		</div>
		<div class="flex flex-wrap items-center gap-3 text-xs text-text-muted">
			<span>Historical cost not supplied in this artifact</span>
			<button
				type="button"
				class="btn btn-small"
				aria-expanded={expanded}
				onclick={() => (expanded = !expanded)}
			>
				{expanded ? 'Hide full receipts' : 'Inspect all 8 receipts'}
			</button>
		</div>
	</div>

	<div class="px-4 py-3">
		{#if artifact.kind === 'vetting'}
			<p class="mb-3 rounded border border-border bg-surface px-3 py-2 text-xs text-text-secondary">
				<strong class="text-text">Non-rebindable vetting projection:</strong> Private case IDs, digests,
				and raw source bindings have been removed. Pair comparability and lineage flags are reported by source
				only and cannot be re-verified locally without original inputs.
			</p>
		{:else}
			<div class="mb-3 flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-text-secondary">
				<span>
					Dataset: <strong class="font-mono text-text">{artifact.plan.dataset_id}</strong>
					<span class="font-mono text-text-muted">({artifact.plan.dataset_revision})</span>
				</span>
				<span>
					Target: <strong class="font-mono text-text">{artifact.plan.target_id}</strong>
				</span>
				<span class="font-mono tabular-nums text-text-muted" title={artifact.plan_sha256}>
					plan_sha256: {shortSha(artifact.plan_sha256)}
				</span>
				<span class="font-mono tabular-nums text-text-muted" title={artifact.plan.spec_sha256}>
					spec_sha256: {shortSha(artifact.plan.spec_sha256)}
				</span>
			</div>
		{/if}

		<!-- Compact 2-column summary of all 8 canonical receipts -->
		<div class="grid grid-cols-1 gap-3 md:grid-cols-2">
			{#each [
				{ label: 'Before phase', items: beforeReceipts },
				{ label: 'After phase', items: afterReceipts }
			] as phaseGroup}
				<div class="rounded-md border border-border bg-surface p-2.5">
					<div class="mb-2 text-[11px] font-semibold uppercase tracking-wider text-text-muted">
						{phaseGroup.label}
					</div>
					<div class="space-y-1.5">
						{#each phaseGroup.items as r (`${r.phase}:${r.lane}`)}
							<div class="flex flex-wrap items-center justify-between gap-2 rounded border border-border/60 bg-bg px-2.5 py-1.5 text-xs">
								<div class="flex min-w-0 items-center gap-2">
									<span class="font-mono font-semibold text-text">{laneTitle(r.lane)}</span>
									<span class="rounded border px-1.5 py-0.5 text-[11px] font-medium {statusPillClass(r)}">
										{r.activity}
									</span>
								</div>
								<div class="flex flex-wrap items-center gap-2 text-[11px] text-text-secondary">
									<span>{formatInputClassLabel(r.input_class)}</span>
									<span aria-hidden="true">·</span>
									<span>{formatBindingLabel(r.binding, artifact.kind)}</span>
								</div>
							</div>
						{/each}
					</div>
				</div>
			{/each}
		</div>

		{#if expanded}
			<div class="mt-3 overflow-x-auto rounded border border-border">
				<table class="w-full border-collapse text-left text-xs">
					<thead>
						<tr class="border-b border-border bg-surface text-[11px] uppercase tracking-wider text-text-muted">
							<th class="px-2.5 py-2 font-semibold">Slot</th>
							<th class="px-2.5 py-2 font-semibold">Provenance</th>
							<th class="px-2.5 py-2 font-semibold">Activity</th>
							<th class="px-2.5 py-2 font-semibold">Input class</th>
							<th class="px-2.5 py-2 font-semibold">Binding</th>
							{#if artifact.kind === 'comparison'}
								<th class="px-2.5 py-2 font-semibold">Target rev</th>
								<th class="px-2.5 py-2 font-semibold">Run / Exec SHA</th>
								<th class="px-2.5 py-2 font-semibold">Engine</th>
							{/if}
						</tr>
					</thead>
					<tbody>
						{#each artifact.receipts as r (`full:${r.phase}:${r.lane}`)}
							<tr class="border-b border-border/60 last:border-b-0">
								<td class="whitespace-nowrap px-2.5 py-2 font-mono font-medium text-text">
									{r.phase}:{r.lane}
								</td>
								<td class="whitespace-nowrap px-2.5 py-2 font-mono text-text-secondary">
									{r.provenance}
								</td>
								<td class="px-2.5 py-2 text-text">
									{formatActivityLabel(r.lane, r.activity)}
								</td>
								<td class="whitespace-nowrap px-2.5 py-2 font-mono text-text-secondary">
									{r.input_class}
								</td>
								<td class="whitespace-nowrap px-2.5 py-2 text-text-secondary">
									{formatBindingLabel(r.binding, artifact.kind)}
								</td>
								{#if artifact.kind === 'comparison' && isFullReceipt(r)}
									<td class="whitespace-nowrap px-2.5 py-2 font-mono text-text-muted">
										{r.target_revision ?? 'null'}
									</td>
									<td class="whitespace-nowrap px-2.5 py-2 font-mono tabular-nums text-text-muted">
										<div>run: {shortSha(r.run_sha256)}</div>
										{#if r.executable_sha256}
											<div>exec: {shortSha(r.executable_sha256)}</div>
										{/if}
									</td>
									<td class="whitespace-nowrap px-2.5 py-2 font-mono text-text-muted">
										{r.engine_revision ?? 'null'}
									</td>
								{/if}
							</tr>
						{/each}
					</tbody>
				</table>
			</div>
		{/if}
	</div>
</section>
