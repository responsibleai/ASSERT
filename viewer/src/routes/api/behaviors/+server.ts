// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

import { json } from '@sveltejs/kit';
import { ARTIFACTS_ROOT } from '$lib/server/config.js';
import {
	listSubdirectories,
	readSavedBehavior,
	savedBehaviorKey
} from '$lib/server/artifacts.js';
import type { RequestHandler } from './$types.js';

export const GET: RequestHandler = async () => {
	const seen = new Map<string, { name: string; definition: string; suiteId: string }>();

	for (const suiteId of listSubdirectories(ARTIFACTS_ROOT)) {
		const behavior = readSavedBehavior(suiteId);
		if (!behavior) continue;
		const key = savedBehaviorKey(behavior.name);
		if (seen.has(key)) continue;
		seen.set(key, {
			name: behavior.name,
			definition: behavior.definition,
			suiteId
		});
	}

	return json([...seen.values()]);
};
