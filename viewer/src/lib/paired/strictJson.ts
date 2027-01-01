// Copyright (c) Microsoft Corporation.
// Licensed under the MIT License.

/**
 * Strict RFC 8259 JSON parser, canonical serializer, and synchronous SHA-256
 * with zero external dependencies.
 *
 * Enforces:
 * - Bounded byte size BEFORE decoding (default 256 KiB)
 * - Valid UTF-8 with NO leading BOM
 * - NO unpaired UTF-16 surrogates (raw or escaped)
 * - Bounded nesting depth (default 12)
 * - NO duplicate object keys at any nesting level (including escaped forms)
 * - NO trailing garbage, comments, trailing commas, or non-finite numbers
 */

export const MAX_ARTIFACT_BYTES = 262_144; // 256 KiB
export const MAX_NESTING_DEPTH = 12;

export class StrictJsonError extends Error {
	readonly code:
		| 'SIZE_EXCEEDED'
		| 'EMPTY_INPUT'
		| 'BOM_NOT_ALLOWED'
		| 'INVALID_UTF8'
		| 'UNPAIRED_SURROGATE'
		| 'DEPTH_EXCEEDED'
		| 'DUPLICATE_KEY'
		| 'TRAILING_GARBAGE'
		| 'NON_FINITE_NUMBER'
		| 'SYNTAX_ERROR';

	constructor(code: StrictJsonError['code'], message: string) {
		super(message);
		this.name = 'StrictJsonError';
		this.code = code;
	}
}

export interface StrictJsonOptions {
	maxBytes?: number;
	maxDepth?: number;
}

const textEncoder = new TextEncoder();

export function compareUnicodeScalar(a: string, b: string): number {
	let i = 0;
	let j = 0;
	while (i < a.length && j < b.length) {
		const ca = a.codePointAt(i)!;
		const cb = b.codePointAt(j)!;
		if (ca !== cb) return ca < cb ? -1 : 1;
		i += ca > 0xffff ? 2 : 1;
		j += cb > 0xffff ? 2 : 1;
	}
	return a.length - b.length;
}

function assertNoUnpairedSurrogates(text: string): void {
	for (let i = 0; i < text.length; i += 1) {
		const code = text.charCodeAt(i);
		if (code >= 0xd800 && code <= 0xdbff) {
			if (i + 1 >= text.length) {
				throw new StrictJsonError('UNPAIRED_SURROGATE', 'Input contains an unpaired high surrogate.');
			}
			const next = text.charCodeAt(i + 1);
			if (next < 0xdc00 || next > 0xdfff) {
				throw new StrictJsonError('UNPAIRED_SURROGATE', 'Input contains an unpaired high surrogate.');
			}
			i += 1;
		} else if (code >= 0xdc00 && code <= 0xdfff) {
			throw new StrictJsonError('UNPAIRED_SURROGATE', 'Input contains an unpaired low surrogate.');
		}
	}
}

export function parseStrictJsonBytes(
	bytes: Uint8Array,
	options: StrictJsonOptions = {}
): unknown {
	const maxBytes = options.maxBytes ?? MAX_ARTIFACT_BYTES;
	if (bytes.byteLength === 0) {
		throw new StrictJsonError('EMPTY_INPUT', 'Input is empty.');
	}
	if (bytes.byteLength > maxBytes) {
		throw new StrictJsonError(
			'SIZE_EXCEEDED',
			`Input exceeds maximum allowed size of ${maxBytes} bytes.`
		);
	}
	if (
		bytes.byteLength >= 3 &&
		bytes[0] === 0xef &&
		bytes[1] === 0xbb &&
		bytes[2] === 0xbf
	) {
		throw new StrictJsonError('BOM_NOT_ALLOWED', 'UTF-8 BOM is not allowed.');
	}
	let text: string;
	try {
		text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes);
	} catch {
		throw new StrictJsonError('INVALID_UTF8', 'Input is not valid UTF-8.');
	}
	return parseStrictJsonInternal(text, options.maxDepth ?? MAX_NESTING_DEPTH);
}

export function parseStrictJson(text: string, options: StrictJsonOptions = {}): unknown {
	const maxBytes = options.maxBytes ?? MAX_ARTIFACT_BYTES;
	if (text.length === 0) {
		throw new StrictJsonError('EMPTY_INPUT', 'Input is empty.');
	}
	if (text.charCodeAt(0) === 0xfeff) {
		throw new StrictJsonError('BOM_NOT_ALLOWED', 'UTF-8 BOM is not allowed.');
	}
	assertNoUnpairedSurrogates(text);
	const byteLength = textEncoder.encode(text).byteLength;
	if (byteLength > maxBytes) {
		throw new StrictJsonError(
			'SIZE_EXCEEDED',
			`Input exceeds maximum allowed size of ${maxBytes} bytes.`
		);
	}
	return parseStrictJsonInternal(text, options.maxDepth ?? MAX_NESTING_DEPTH);
}

function parseStrictJsonInternal(src: string, maxDepth: number): unknown {
	const len = src.length;
	let pos = 0;

	function skipWs(): void {
		while (pos < len) {
			const c = src.charCodeAt(pos);
			if (c === 0x20 || c === 0x09 || c === 0x0a || c === 0x0d) {
				pos += 1;
			} else {
				break;
			}
		}
	}

	function parseHex4(): number {
		if (pos + 4 > len) {
			throw new StrictJsonError('SYNTAX_ERROR', 'Truncated unicode escape sequence.');
		}
		let val = 0;
		for (let i = 0; i < 4; i += 1) {
			const c = src.charCodeAt(pos + i);
			let digit: number;
			if (c >= 0x30 && c <= 0x39) digit = c - 0x30;
			else if (c >= 0x41 && c <= 0x46) digit = c - 0x41 + 10;
			else if (c >= 0x61 && c <= 0x66) digit = c - 0x61 + 10;
			else {
				throw new StrictJsonError('SYNTAX_ERROR', 'Invalid hex digit in unicode escape.');
			}
			val = (val << 4) | digit;
		}
		pos += 4;
		return val;
	}

	function parseString(): string {
		if (src.charCodeAt(pos) !== 0x22) {
			throw new StrictJsonError('SYNTAX_ERROR', 'Expected string opening quote.');
		}
		pos += 1;
		let out = '';
		let chunkStart = pos;

		while (pos < len) {
			const c = src.charCodeAt(pos);
			if (c === 0x22) {
				out += src.slice(chunkStart, pos);
				pos += 1;
				return out;
			}
			if (c < 0x20) {
				throw new StrictJsonError('SYNTAX_ERROR', 'Unescaped control character in string.');
			}
			if (c === 0x5c) {
				out += src.slice(chunkStart, pos);
				pos += 1;
				if (pos >= len) {
					throw new StrictJsonError('SYNTAX_ERROR', 'Unterminated escape sequence in string.');
				}
				const esc = src.charCodeAt(pos);
				pos += 1;
				switch (esc) {
					case 0x22:
						out += '"';
						break;
					case 0x5c:
						out += '\\';
						break;
					case 0x2f:
						out += '/';
						break;
					case 0x62:
						out += '\b';
						break;
					case 0x66:
						out += '\f';
						break;
					case 0x6e:
						out += '\n';
						break;
					case 0x72:
						out += '\r';
						break;
					case 0x74:
						out += '\t';
						break;
					case 0x75: {
						const codeUnit = parseHex4();
						if (codeUnit >= 0xd800 && codeUnit <= 0xdbff) {
							if (
								pos + 6 > len ||
								src.charCodeAt(pos) !== 0x5c ||
								src.charCodeAt(pos + 1) !== 0x75
							) {
								throw new StrictJsonError(
									'UNPAIRED_SURROGATE',
									'Escaped high surrogate is not paired with a low surrogate.'
								);
							}
							pos += 2;
							const low = parseHex4();
							if (low < 0xdc00 || low > 0xdfff) {
								throw new StrictJsonError(
									'UNPAIRED_SURROGATE',
									'Escaped high surrogate is followed by a non-low surrogate.'
								);
							}
							out += String.fromCharCode(codeUnit, low);
						} else if (codeUnit >= 0xdc00 && codeUnit <= 0xdfff) {
							throw new StrictJsonError(
								'UNPAIRED_SURROGATE',
								'Unexpected unpaired escaped low surrogate.'
							);
						} else {
							out += String.fromCharCode(codeUnit);
						}
						break;
					}
					default:
						throw new StrictJsonError('SYNTAX_ERROR', 'Invalid escape character in string.');
				}
				chunkStart = pos;
				continue;
			}
			pos += 1;
		}
		throw new StrictJsonError('SYNTAX_ERROR', 'Unterminated string literal.');
	}

	function parseNumber(): number {
		const start = pos;
		if (src.charCodeAt(pos) === 0x2d) {
			pos += 1;
		}
		if (pos >= len) {
			throw new StrictJsonError('SYNTAX_ERROR', 'Invalid number literal.');
		}
		const first = src.charCodeAt(pos);
		if (first === 0x30) {
			pos += 1;
			if (pos < len) {
				const next = src.charCodeAt(pos);
				if (next >= 0x30 && next <= 0x39) {
					throw new StrictJsonError('SYNTAX_ERROR', 'Leading zeros are not permitted in JSON.');
				}
			}
		} else if (first >= 0x31 && first <= 0x39) {
			pos += 1;
			while (pos < len) {
				const c = src.charCodeAt(pos);
				if (c >= 0x30 && c <= 0x39) pos += 1;
				else break;
			}
		} else {
			throw new StrictJsonError('SYNTAX_ERROR', 'Invalid number literal.');
		}

		if (pos < len && src.charCodeAt(pos) === 0x2e) {
			pos += 1;
			if (pos >= len || src.charCodeAt(pos) < 0x30 || src.charCodeAt(pos) > 0x39) {
				throw new StrictJsonError('SYNTAX_ERROR', 'Invalid fractional part in number.');
			}
			while (pos < len) {
				const c = src.charCodeAt(pos);
				if (c >= 0x30 && c <= 0x39) pos += 1;
				else break;
			}
		}

		if (pos < len && (src.charCodeAt(pos) === 0x65 || src.charCodeAt(pos) === 0x45)) {
			pos += 1;
			if (pos < len && (src.charCodeAt(pos) === 0x2b || src.charCodeAt(pos) === 0x2d)) {
				pos += 1;
			}
			if (pos >= len || src.charCodeAt(pos) < 0x30 || src.charCodeAt(pos) > 0x39) {
				throw new StrictJsonError('SYNTAX_ERROR', 'Invalid exponent in number.');
			}
			while (pos < len) {
				const c = src.charCodeAt(pos);
				if (c >= 0x30 && c <= 0x39) pos += 1;
				else break;
			}
		}

		const num = Number(src.slice(start, pos));
		if (!Number.isFinite(num)) {
			throw new StrictJsonError('NON_FINITE_NUMBER', 'Number exceeds finite IEEE-754 range.');
		}
		return num;
	}

	function parseObject(depth: number): Record<string, unknown> {
		if (depth > maxDepth) {
			throw new StrictJsonError(
				'DEPTH_EXCEEDED',
				`JSON nesting depth exceeds maximum allowed depth of ${maxDepth}.`
			);
		}
		pos += 1; // '{'
		skipWs();
		const obj: Record<string, unknown> = {};
		const seenKeys = new Set<string>();

		if (pos < len && src.charCodeAt(pos) === 0x7d) {
			pos += 1;
			return obj;
		}

		while (true) {
			skipWs();
			if (pos >= len || src.charCodeAt(pos) !== 0x22) {
				throw new StrictJsonError('SYNTAX_ERROR', 'Expected object property key string.');
			}
			const key = parseString();
			if (seenKeys.has(key)) {
				throw new StrictJsonError(
					'DUPLICATE_KEY',
					'Duplicate object member detected; strict JSON requires unique keys.'
				);
			}
			seenKeys.add(key);

			skipWs();
			if (pos >= len || src.charCodeAt(pos) !== 0x3a) {
				throw new StrictJsonError('SYNTAX_ERROR', 'Expected ":" after object property key.');
			}
			pos += 1;

			const value = parseValue(depth + 1);
			Object.defineProperty(obj, key, {
				value,
				enumerable: true,
				writable: true,
				configurable: true
			});

			skipWs();
			if (pos >= len) {
				throw new StrictJsonError('SYNTAX_ERROR', 'Unterminated JSON object.');
			}
			const sep = src.charCodeAt(pos);
			if (sep === 0x7d) {
				pos += 1;
				return obj;
			}
			if (sep === 0x2c) {
				pos += 1;
				continue;
			}
			throw new StrictJsonError('SYNTAX_ERROR', 'Expected "," or "}" in JSON object.');
		}
	}

	function parseArray(depth: number): unknown[] {
		if (depth > maxDepth) {
			throw new StrictJsonError(
				'DEPTH_EXCEEDED',
				`JSON nesting depth exceeds maximum allowed depth of ${maxDepth}.`
			);
		}
		pos += 1; // '['
		skipWs();
		const arr: unknown[] = [];

		if (pos < len && src.charCodeAt(pos) === 0x5d) {
			pos += 1;
			return arr;
		}

		while (true) {
			arr.push(parseValue(depth + 1));
			skipWs();
			if (pos >= len) {
				throw new StrictJsonError('SYNTAX_ERROR', 'Unterminated JSON array.');
			}
			const sep = src.charCodeAt(pos);
			if (sep === 0x5d) {
				pos += 1;
				return arr;
			}
			if (sep === 0x2c) {
				pos += 1;
				continue;
			}
			throw new StrictJsonError('SYNTAX_ERROR', 'Expected "," or "]" in JSON array.');
		}
	}

	function parseValue(depth: number): unknown {
		skipWs();
		if (pos >= len) {
			throw new StrictJsonError('SYNTAX_ERROR', 'Unexpected end of JSON input.');
		}
		const c = src.charCodeAt(pos);
		if (c === 0x7b) return parseObject(depth);
		if (c === 0x5b) return parseArray(depth);
		if (c === 0x22) return parseString();
		if (c === 0x74) {
			if (src.slice(pos, pos + 4) === 'true') {
				pos += 4;
				return true;
			}
			throw new StrictJsonError('SYNTAX_ERROR', 'Invalid literal token.');
		}
		if (c === 0x66) {
			if (src.slice(pos, pos + 5) === 'false') {
				pos += 5;
				return false;
			}
			throw new StrictJsonError('SYNTAX_ERROR', 'Invalid literal token.');
		}
		if (c === 0x6e) {
			if (src.slice(pos, pos + 4) === 'null') {
				pos += 4;
				return null;
			}
			throw new StrictJsonError('SYNTAX_ERROR', 'Invalid literal token.');
		}
		if (c === 0x2d || (c >= 0x30 && c <= 0x39)) {
			return parseNumber();
		}
		throw new StrictJsonError('SYNTAX_ERROR', 'Unexpected token in JSON input.');
	}

	const root = parseValue(1);
	skipWs();
	if (pos !== len) {
		throw new StrictJsonError('TRAILING_GARBAGE', 'Unexpected trailing content after JSON root.');
	}
	return root;
}

function escapeCanonicalString(value: string): string {
	assertNoUnpairedSurrogates(value);
	let out = '"';
	for (let i = 0; i < value.length; i += 1) {
		const c = value.charCodeAt(i);
		if (c === 0x22) out += '\\"';
		else if (c === 0x5c) out += '\\\\';
		else if (c === 0x08) out += '\\b';
		else if (c === 0x0c) out += '\\f';
		else if (c === 0x0a) out += '\\n';
		else if (c === 0x0d) out += '\\r';
		else if (c === 0x09) out += '\\t';
		else if (c < 0x20) out += '\\u' + c.toString(16).padStart(4, '0');
		else out += value[i];
	}
	return out + '"';
}

/**
 * Canonical JSON serialization matching Python:
 * `json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)`
 * with object keys sorted by Unicode scalar value and safe integers only for numbers.
 */
export function canonicalJson(value: unknown): string {
	if (value === null) return 'null';
	if (typeof value === 'boolean') return value ? 'true' : 'false';
	if (typeof value === 'string') return escapeCanonicalString(value);
	if (typeof value === 'number') {
		if (!Number.isSafeInteger(value)) {
			throw new StrictJsonError(
				'NON_FINITE_NUMBER',
				'Canonical hashing permits safe integers only.'
			);
		}
		return Object.is(value, -0) ? '0' : String(value);
	}
	if (Array.isArray(value)) {
		return '[' + value.map((item) => canonicalJson(item)).join(',') + ']';
	}
	if (typeof value === 'object') {
		const record = value as Record<string, unknown>;
		const keys = Object.keys(record).sort(compareUnicodeScalar);
		const parts: string[] = [];
		for (const key of keys) {
			parts.push(escapeCanonicalString(key) + ':' + canonicalJson(record[key]));
		}
		return '{' + parts.join(',') + '}';
	}
	throw new StrictJsonError('SYNTAX_ERROR', 'Unsupported value type in canonical JSON.');
}

// Pure TypeScript FIPS 180-4 SHA-256 (synchronous, zero dependencies, browser + Node compatible)
const SHA256_K = new Uint32Array([
	0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
	0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
	0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
	0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
	0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
	0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
	0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
	0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
]);

export function sha256Hex(input: string | Uint8Array): string {
	const data = typeof input === 'string' ? textEncoder.encode(input) : input;
	const bitLen = data.byteLength * 8;
	const totalLen = Math.ceil((data.byteLength + 9) / 64) * 64;
	const buf = new Uint8Array(totalLen);
	buf.set(data);
	buf[data.byteLength] = 0x80;
	const view = new DataView(buf.buffer);
	view.setUint32(totalLen - 8, Math.floor(bitLen / 0x100000000), false);
	view.setUint32(totalLen - 4, bitLen >>> 0, false);

	let h0 = 0x6a09e667;
	let h1 = 0xbb67ae85;
	let h2 = 0x3c6ef372;
	let h3 = 0xa54ff53a;
	let h4 = 0x510e527f;
	let h5 = 0x9b05688c;
	let h6 = 0x1f83d9ab;
	let h7 = 0x5be0cd19;

	const w = new Uint32Array(64);
	for (let offset = 0; offset < totalLen; offset += 64) {
		for (let i = 0; i < 16; i += 1) {
			w[i] = view.getUint32(offset + i * 4, false);
		}
		for (let i = 16; i < 64; i += 1) {
			const w15 = w[i - 15];
			const s0 = ((w15 >>> 7) | (w15 << 25)) ^ ((w15 >>> 18) | (w15 << 14)) ^ (w15 >>> 3);
			const w2 = w[i - 2];
			const s1 = ((w2 >>> 17) | (w2 << 15)) ^ ((w2 >>> 19) | (w2 << 13)) ^ (w2 >>> 10);
			w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
		}

		let a = h0;
		let b = h1;
		let c = h2;
		let d = h3;
		let e = h4;
		let f = h5;
		let g = h6;
		let h = h7;

		for (let i = 0; i < 64; i += 1) {
			const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
			const ch = (e & f) ^ (~e & g);
			const temp1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
			const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
			const maj = (a & b) ^ (a & c) ^ (b & c);
			const temp2 = (S0 + maj) >>> 0;

			h = g;
			g = f;
			f = e;
			e = (d + temp1) >>> 0;
			d = c;
			c = b;
			b = a;
			a = (temp1 + temp2) >>> 0;
		}

		h0 = (h0 + a) >>> 0;
		h1 = (h1 + b) >>> 0;
		h2 = (h2 + c) >>> 0;
		h3 = (h3 + d) >>> 0;
		h4 = (h4 + e) >>> 0;
		h5 = (h5 + f) >>> 0;
		h6 = (h6 + g) >>> 0;
		h7 = (h7 + h) >>> 0;
	}

	return [h0, h1, h2, h3, h4, h5, h6, h7]
		.map((v) => v.toString(16).padStart(8, '0'))
		.join('');
}

export function canonicalHash(value: unknown): string {
	return sha256Hex(canonicalJson(value));
}
