// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { MAX_ARTIFACT_BYTES, StrictJsonError } from './strictJson.ts';
import { ArtifactValidationError, type Artifact } from './types.ts';
import { parseAndValidateArtifactBytes } from './validate.ts';

export interface ReadableArtifactFile {
	readonly size: number;
	arrayBuffer(): Promise<ArrayBuffer>;
}

export type FileLoadOutcome =
	| { status: 'stale' }
	| { status: 'loaded'; artifact: Artifact; byteLength: number }
	| { status: 'error'; message: string };

export interface ImportGenerationGuard {
	invalidate(): number;
	currentGeneration(): number;
	loadFile(file: ReadableArtifactFile): Promise<FileLoadOutcome>;
}

/**
 * Coordinates overlapping client-side file reads with a monotonic generation token
 * so clearing, opening a synthetic sample, or starting a newer file selection
 * cleanly ignores any stale in-flight arrayBuffer() completion or failure.
 */
export function createImportGenerationGuard(): ImportGenerationGuard {
	let generation = 0;

	return {
		invalidate(): number {
			generation += 1;
			return generation;
		},

		currentGeneration(): number {
			return generation;
		},

		async loadFile(file: ReadableArtifactFile): Promise<FileLoadOutcome> {
			generation += 1;
			const token = generation;

			if (file.size === 0) {
				return { status: 'error', message: 'Selected file is empty (0 bytes).' };
			}
			if (file.size > MAX_ARTIFACT_BYTES) {
				return {
					status: 'error',
					message: `File rejected before reading: size ${file.size.toLocaleString()} bytes exceeds the ${MAX_ARTIFACT_BYTES.toLocaleString()}-byte (256 KiB) limit.`
				};
			}

			try {
				const buffer = await file.arrayBuffer();
				if (token !== generation) {
					return { status: 'stale' };
				}
				const bytes = new Uint8Array(buffer);
				if (bytes.byteLength > MAX_ARTIFACT_BYTES) {
					throw new StrictJsonError(
						'SIZE_EXCEEDED',
						`Input exceeds maximum allowed size of ${MAX_ARTIFACT_BYTES} bytes.`
					);
				}
				const validated = parseAndValidateArtifactBytes(bytes);
				if (token !== generation) {
					return { status: 'stale' };
				}
				return {
					status: 'loaded',
					artifact: validated,
					byteLength: bytes.byteLength
				};
			} catch (err) {
				if (token !== generation) {
					return { status: 'stale' };
				}
				if (err instanceof StrictJsonError || err instanceof ArtifactValidationError) {
					return { status: 'error', message: `Validation failed: ${err.message}` };
				}
				return {
					status: 'error',
					message: 'Validation failed: file could not be read as a valid matched-retest JSON artifact.'
				};
			}
		}
	};
}
