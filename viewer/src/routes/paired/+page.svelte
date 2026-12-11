<!-- Copyright (c) Microsoft Corporation.
     Licensed under the MIT License. -->

<script lang="ts">
	import CaseDrawer from '$lib/paired/components/CaseDrawer.svelte';
	import ControlGateBanner from '$lib/paired/components/ControlGateBanner.svelte';
	import MatchedCaseTable, {
		type DisplayCaseRow
	} from '$lib/paired/components/MatchedCaseTable.svelte';
	import ReceiptLedger from '$lib/paired/components/ReceiptLedger.svelte';
	import ScoreboardGrid from '$lib/paired/components/ScoreboardGrid.svelte';
	import { formatAxisLabel } from '$lib/paired/labels.js';
	import {
		formatRedactedMarkdown,
		MARKDOWN_EXPORT_FILENAME,
		serializeVettingJson,
		VETTING_EXPORT_FILENAME
	} from '$lib/paired/redact.js';
	import { reduce } from '$lib/paired/reduce.js';
	import { getSampleById, SYNTHETIC_SAMPLES, type SampleId } from '$lib/paired/sample.js';
	import { MAX_ARTIFACT_BYTES, StrictJsonError } from '$lib/paired/strictJson.js';
	import type { Artifact } from '$lib/paired/types.js';
	import {
		ArtifactValidationError,
		parseAndValidateArtifactBytes
	} from '$lib/paired/validate.js';

	let artifact = $state<Artifact | null>(null);
	let sourceBannerLabel = $state<string | null>(null);
	let activeSampleId = $state<SampleId | null>(null);
	let errorMessage = $state<string | null>(null);
	let statusMessage = $state<string>('');
	let isDragging = $state(false);
	let isReadingFile = $state(false);

	let fileInputEl: HTMLInputElement | undefined = $state();

	let selectedRow = $state<DisplayCaseRow | null>(null);
	let drawerRows = $state<DisplayCaseRow[]>([]);
	let drawerIndex = $state(0);
	let lastDrawerTrigger: HTMLElement | null = null;

	let model = $derived(artifact ? reduce(artifact) : null);

	function openSyntheticSample(id: SampleId) {
		errorMessage = null;
		const loaded = getSampleById(id);
		const descriptor = SYNTHETIC_SAMPLES.find((s) => s.id === id);
		artifact = loaded;
		activeSampleId = id;
		sourceBannerLabel = descriptor
			? `Synthetic fixture: ${descriptor.label}`
			: 'Synthetic fixture';
		selectedRow = null;
		statusMessage = `Loaded ${sourceBannerLabel} (${loaded.kind}, ${loaded.rows.length} cases).`;
	}

	function clearArtifact() {
		artifact = null;
		activeSampleId = null;
		sourceBannerLabel = null;
		errorMessage = null;
		selectedRow = null;
		statusMessage = 'Cleared loaded artifact from memory.';
	}

	async function handleSelectedFile(file: File | null | undefined) {
		if (!file) return;
		errorMessage = null;

		// Check byte size strictly BEFORE reading any bytes into memory
		if (file.size === 0) {
			errorMessage = 'Selected file is empty (0 bytes).';
			statusMessage = errorMessage;
			return;
		}
		if (file.size > MAX_ARTIFACT_BYTES) {
			errorMessage = `File rejected before reading: size ${file.size.toLocaleString()} bytes exceeds the ${MAX_ARTIFACT_BYTES.toLocaleString()}-byte (256 KiB) limit.`;
			statusMessage = errorMessage;
			return;
		}

		isReadingFile = true;
		try {
			const buffer = await file.arrayBuffer();
			const bytes = new Uint8Array(buffer);
			if (bytes.byteLength > MAX_ARTIFACT_BYTES) {
				throw new StrictJsonError(
					'SIZE_EXCEEDED',
					`Input exceeds maximum allowed size of ${MAX_ARTIFACT_BYTES} bytes.`
				);
			}
			const validated = parseAndValidateArtifactBytes(bytes);
			artifact = validated;
			activeSampleId = null;
			sourceBannerLabel = `Local file (in memory only, ${bytes.byteLength.toLocaleString()} bytes)`;
			selectedRow = null;
			statusMessage = `Validated ${validated.kind} artifact in memory (${validated.rows.length} cases).`;
		} catch (err) {
			if (err instanceof StrictJsonError || err instanceof ArtifactValidationError) {
				errorMessage = `Validation failed: ${err.message}`;
			} else {
				errorMessage = 'Validation failed: file could not be read as a valid matched-retest JSON artifact.';
			}
			statusMessage = errorMessage;
		} finally {
			isReadingFile = false;
			if (fileInputEl) fileInputEl.value = '';
		}
	}

	function onFileInputChange(event: Event) {
		const input = event.currentTarget as HTMLInputElement;
		void handleSelectedFile(input.files?.[0]);
	}

	function onDrop(event: DragEvent) {
		event.preventDefault();
		isDragging = false;
		const file = event.dataTransfer?.files?.[0];
		void handleSelectedFile(file);
	}

	function onDragOver(event: DragEvent) {
		event.preventDefault();
		isDragging = true;
	}

	function onDragLeave(event: DragEvent) {
		event.preventDefault();
		isDragging = false;
	}

	function triggerFileChooser() {
		fileInputEl?.click();
	}

	function downloadTextFile(filename: string, content: string, mimeType: string) {
		const blob = new Blob([content], { type: mimeType });
		const url = URL.createObjectURL(blob);
		const anchor = document.createElement('a');
		anchor.href = url;
		anchor.download = filename;
		document.body.appendChild(anchor);
		anchor.click();
		anchor.remove();
		URL.revokeObjectURL(url);
	}

	function handleDownloadVettingJson() {
		if (!artifact) return;
		try {
			const jsonText = serializeVettingJson(artifact);
			downloadTextFile(VETTING_EXPORT_FILENAME, jsonText, 'application/json;charset=utf-8');
			statusMessage = `Downloaded redacted vetting packet (${VETTING_EXPORT_FILENAME}) with freshly shuffled aliases.`;
		} catch {
			errorMessage = 'Could not project artifact into a redacted vetting packet.';
		}
	}

	async function handleCopyRedactedMarkdown() {
		if (!artifact) return;
		try {
			const md = formatRedactedMarkdown(artifact);
			if (navigator.clipboard?.writeText) {
				await navigator.clipboard.writeText(md);
				statusMessage = 'Copied redacted Markdown summary to clipboard.';
			} else {
				downloadTextFile(MARKDOWN_EXPORT_FILENAME, md, 'text/markdown;charset=utf-8');
				statusMessage = `Clipboard unavailable; downloaded ${MARKDOWN_EXPORT_FILENAME} instead.`;
			}
		} catch {
			errorMessage = 'Could not copy redacted Markdown summary.';
		}
	}

	function handleDownloadRedactedMarkdown() {
		if (!artifact) return;
		try {
			const md = formatRedactedMarkdown(artifact);
			downloadTextFile(MARKDOWN_EXPORT_FILENAME, md, 'text/markdown;charset=utf-8');
			statusMessage = `Downloaded redacted Markdown summary (${MARKDOWN_EXPORT_FILENAME}).`;
		} catch {
			errorMessage = 'Could not generate redacted Markdown summary.';
		}
	}

	function openCaseDrawer(row: DisplayCaseRow, visibleRows: DisplayCaseRow[], triggerEl: HTMLElement) {
		lastDrawerTrigger = triggerEl;
		drawerRows = visibleRows;
		const idx = visibleRows.findIndex((r) => r.rowIndex === row.rowIndex);
		drawerIndex = idx >= 0 ? idx : 0;
		selectedRow = row;
	}

	function closeCaseDrawer() {
		selectedRow = null;
		const trigger = lastDrawerTrigger;
		lastDrawerTrigger = null;
		if (trigger && typeof trigger.focus === 'function') {
			requestAnimationFrame(() => trigger.focus());
		}
	}

	function prevCase() {
		if (drawerIndex > 0) {
			drawerIndex -= 1;
			selectedRow = drawerRows[drawerIndex] ?? null;
		}
	}

	function nextCase() {
		if (drawerIndex < drawerRows.length - 1) {
			drawerIndex += 1;
			selectedRow = drawerRows[drawerIndex] ?? null;
		}
	}
</script>

<svelte:head>
	<title>Paired Retest Viewer - ASSERT</title>
</svelte:head>

<div class="sr-only" aria-live="polite" data-testid="paired-status-live">
	{statusMessage}
</div>

<div class="mb-5 flex flex-wrap items-start justify-between gap-3">
	<div class="min-w-0">
		<div class="flex flex-wrap items-center gap-2">
			<h1 class="!m-0 !text-[22px] !leading-7 font-semibold tracking-tight text-text">Paired AIRT &amp; ASSERT Retest Viewer</h1>
			<span class="inline-flex items-center rounded-full border border-border bg-surface px-2 py-0.5 font-mono text-[11px] text-text-secondary">airt.matched_retest.v1</span>
		</div>
		<p class="mt-1 text-sm text-text-muted">
			Client-side in-memory inspection of matched retest <code class="font-mono text-xs">comparison</code> and
			minimized <code class="font-mono text-xs">vetting</code> artifacts. No file upload, server loader, or target execution.
		</p>
	</div>

	<div class="flex flex-wrap items-center gap-2">
		{#if artifact}
			<button
				type="button"
				class="btn btn-small"
				data-testid="export-vetting-json"
				onclick={handleDownloadVettingJson}
			>
				Download Redacted Vetting JSON
			</button>
			<button
				type="button"
				class="btn btn-small"
				data-testid="copy-redacted-md"
				onclick={handleCopyRedactedMarkdown}
			>
				Copy Redacted Markdown
			</button>
			<button
				type="button"
				class="btn btn-small"
				data-testid="download-redacted-md"
				onclick={handleDownloadRedactedMarkdown}
			>
				Download Markdown
			</button>
			<button
				type="button"
				class="btn btn-small"
				onclick={clearArtifact}
			>
				Clear
			</button>
		{/if}
	</div>
</div>

<!-- Onboarding, Synthetic Sample Picker & Client-Side File Loader -->
<section aria-label="Load paired retest artifact" class="mb-5 overflow-hidden rounded-lg border border-border bg-bg">
	<div class="flex flex-wrap items-center justify-between gap-2 border-b border-border bg-surface/70 px-4 py-2.5">
		<div class="flex flex-wrap items-center gap-2">
			<h2 class="!m-0 !text-[14px] !leading-5 font-semibold text-text">Load Artifact or Open Synthetic Example</h2>
			{#if sourceBannerLabel}
				<span class="inline-flex items-center rounded-full border border-interactive/30 bg-interactive/10 px-2 py-0.5 text-[11px] font-medium text-interactive">
					{sourceBannerLabel}
				</span>
			{/if}
		</div>
		<span class="font-mono text-[11px] text-text-muted">
			Strict UTF-8 JSON · max 256 KiB · no duplicate keys · parsed locally
		</span>
	</div>

	<div class="space-y-4 px-4 py-4">
		<!-- Synthetic examples strip -->
		<div>
			<div class="mb-2 flex flex-wrap items-center justify-between gap-2">
				<span class="text-xs font-semibold uppercase tracking-wider text-text-muted">
					Open synthetic example (clearly labeled synthetic_fixture)
				</span>
			</div>
			<div class="grid grid-cols-1 gap-2.5 md:grid-cols-3">
				{#each SYNTHETIC_SAMPLES as sample (sample.id)}
					{@const isActive = activeSampleId === sample.id}
					<button
						type="button"
						data-testid="sample-btn-{sample.id}"
						aria-pressed={isActive}
						onclick={() => openSyntheticSample(sample.id)}
						class="flex flex-col items-start rounded-md border p-3 text-left transition-colors {isActive
							? 'border-interactive bg-interactive/10'
							: 'border-border bg-surface hover:border-interactive/60'}"
					>
						<div class="flex w-full flex-wrap items-center justify-between gap-1.5">
							<span class="text-xs font-semibold text-text">{sample.label}</span>
							<span
								class="rounded border px-1.5 py-0.5 font-mono text-[10px] {sample.id === 'broad_deny_all'
									? 'border-score-fail/40 bg-score-fail/10 text-score-fail'
									: sample.id === 'targeted_cap_50'
										? 'border-score-pass/40 bg-score-pass/10 text-score-pass'
										: 'border-border bg-bg text-text-secondary'}"
							>
								{sample.badge}
							</span>
						</div>
						<p class="mt-1.5 text-[11px] leading-relaxed text-text-secondary">
							{sample.description}
						</p>
					</button>
				{/each}
			</div>
		</div>

		<!-- Keyboard-accessible file chooser & drag-and-drop zone -->
		<div
			role="region"
			aria-label="Drop or choose a local JSON artifact"
			ondrop={onDrop}
			ondragover={onDragOver}
			ondragleave={onDragLeave}
			class="flex flex-col items-start justify-between gap-3 rounded-md border border-dashed px-4 py-3 sm:flex-row sm:items-center {isDragging
				? 'border-interactive bg-interactive/10'
				: 'border-border bg-surface/60'}"
		>
			<div class="min-w-0">
				<div class="text-xs font-semibold text-text">
					Inspect a local <code class="font-mono">comparison</code> or <code class="font-mono">vetting</code> JSON file
				</div>
				<p class="mt-0.5 text-[11px] text-text-muted">
					Drag and drop a file here or choose from disk. Byte size (&lt;= 256 KiB) is checked before reading.
					Bytes never leave your browser.
				</p>
			</div>
			<div class="flex shrink-0 items-center gap-2">
				<input
					bind:this={fileInputEl}
					id="paired-artifact-file-input"
					type="file"
					accept=".json,application/json"
					class="sr-only"
					onchange={onFileInputChange}
				/>
				<button
					type="button"
					class="btn btn-primary btn-small"
					disabled={isReadingFile}
					data-testid="choose-artifact-btn"
					onclick={triggerFileChooser}
				>
					{isReadingFile ? 'Validating...' : 'Choose JSON file'}
				</button>
			</div>
		</div>

		{#if errorMessage}
			<div
				role="alert"
				data-testid="paired-error-banner"
				class="rounded-md border border-score-fail/60 bg-score-fail/10 px-3.5 py-2.5 text-xs text-text"
			>
				<div class="flex items-start justify-between gap-2">
					<div>
						<strong class="text-score-fail">Artifact rejected:</strong>
						<span class="ml-1">{errorMessage}</span>
					</div>
					<button
						type="button"
						class="btn btn-small shrink-0"
						onclick={() => (errorMessage = null)}
					>
						Dismiss
					</button>
				</div>
			</div>
		{/if}
	</div>
</section>

{#if artifact && model}
	<!-- Axis & Kind Metadata Strip -->
	<div class="mb-4 flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-surface px-4 py-2 text-xs text-text-secondary">
		<div class="flex flex-wrap items-center gap-x-4 gap-y-1">
			<span>
				Kind: <strong class="font-mono text-text">{artifact.kind}</strong>
			</span>
			<span>
				Axis: <strong class="font-mono text-text">{formatAxisLabel(artifact.kind === 'comparison' ? artifact.plan.axis : artifact.axis)}</strong>
			</span>
			<span>
				Cases: <strong class="font-mono tabular-nums text-text">{artifact.rows.length}</strong>
			</span>
		</div>
		<span class="text-[11px] text-text-muted">
			Viewer is read-only: no policy evaluation, LLM judge, or target execution occurs here.
		</span>
	</div>

	<ControlGateBanner {artifact} {model} />
	<ReceiptLedger {artifact} />
	<ScoreboardGrid {artifact} {model} />
	<MatchedCaseTable {artifact} {model} onSelectCase={openCaseDrawer} />

	{#if selectedRow}
		<CaseDrawer
			{artifact}
			row={selectedRow}
			navIndex={drawerIndex}
			navTotal={drawerRows.length}
			onClose={closeCaseDrawer}
			onPrev={prevCase}
			onNext={nextCase}
		/>
	{/if}
{:else}
	<div class="rounded-lg border border-border bg-bg px-6 py-10 text-center">
		<h2 class="!m-0 !text-[16px] !leading-6 font-semibold text-text">No artifact loaded</h2>
		<p class="mx-auto mt-1.5 max-w-xl text-xs text-text-secondary">
			Select one of the clearly labeled synthetic Contoso Support &amp; Refund examples above, or choose a
			local <code class="font-mono">airt.matched_retest.v1</code> JSON artifact produced by
			<code class="font-mono">python -m assert_ai.integrations.retest</code>.
		</p>
		<div class="mt-4 flex flex-wrap justify-center gap-2">
			<button
				type="button"
				class="btn btn-primary btn-small"
				onclick={() => openSyntheticSample('targeted_cap_50')}
			>
				Open synthetic example: Targeted Fix
			</button>
			<button
				type="button"
				class="btn btn-small"
				onclick={() => openSyntheticSample('broad_deny_all')}
			>
				Open synthetic example: Broad Regression
			</button>
		</div>
	</div>
{/if}
