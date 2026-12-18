/** Small character-level diff (difflib-like opcodes) used when the backend gives no char_diff. */

export type DiffOp = "equal" | "insert" | "delete" | "replace";
export type CharOpcode = [DiffOp, string, string];

const MAX_CELLS = 2_500_000;

function isDiffOp(v: unknown): v is DiffOp {
  return v === "equal" || v === "insert" || v === "delete" || v === "replace";
}

/** Validate and normalize backend `details.char_diff`. Returns null if malformed. */
export function parseCharDiff(v: unknown): CharOpcode[] | null {
  if (!Array.isArray(v)) return null;
  const out: CharOpcode[] = [];
  for (const item of v) {
    if (!Array.isArray(item) || item.length < 3) return null;
    const [op, a, b] = item as unknown[];
    if (!isDiffOp(op)) return null;
    out.push([op, typeof a === "string" ? a : String(a ?? ""), typeof b === "string" ? b : String(b ?? "")]);
  }
  return out;
}

function tokenize(s: string, byWord: boolean): string[] {
  if (!byWord) return Array.from(s);
  return s.match(/\s+|[^\s\w]|\w+/gu) ?? [];
}

/** LCS-based diff over tokens; coalesces into opcodes. */
export function computeDiff(a: string, b: string): CharOpcode[] {
  if (a === b) return a ? [["equal", a, b]] : [];
  // Trim common prefix/suffix (cheap, and keeps the DP small).
  let pre = 0;
  const minLen = Math.min(a.length, b.length);
  while (pre < minLen && a[pre] === b[pre]) pre += 1;
  let suf = 0;
  while (suf < minLen - pre && a[a.length - 1 - suf] === b[b.length - 1 - suf]) suf += 1;
  const aMid = a.slice(pre, a.length - suf);
  const bMid = b.slice(pre, b.length - suf);

  const ops: CharOpcode[] = [];
  if (pre) ops.push(["equal", a.slice(0, pre), b.slice(0, pre)]);

  let byWord = aMid.length * bMid.length > MAX_CELLS;
  let ta = tokenize(aMid, byWord);
  let tb = tokenize(bMid, byWord);
  if (!byWord && ta.length * tb.length > MAX_CELLS) {
    byWord = true;
    ta = tokenize(aMid, true);
    tb = tokenize(bMid, true);
  }

  if (ta.length * tb.length > MAX_CELLS || ta.length === 0 || tb.length === 0) {
    if (aMid || bMid) {
      ops.push([aMid && bMid ? "replace" : aMid ? "delete" : "insert", aMid, bMid]);
    }
  } else {
    ops.push(...lcsOps(ta, tb));
  }

  if (suf) ops.push(["equal", a.slice(a.length - suf), b.slice(b.length - suf)]);
  return coalesce(ops);
}

function lcsOps(a: string[], b: string[]): CharOpcode[] {
  const n = a.length;
  const m = b.length;
  const w = m + 1;
  const dp = new Uint32Array((n + 1) * w);
  for (let i = n - 1; i >= 0; i -= 1) {
    for (let j = m - 1; j >= 0; j -= 1) {
      dp[i * w + j] =
        a[i] === b[j] ? dp[(i + 1) * w + j + 1] + 1 : Math.max(dp[(i + 1) * w + j], dp[i * w + j + 1]);
    }
  }
  const raw: CharOpcode[] = [];
  let i = 0;
  let j = 0;
  while (i < n && j < m) {
    if (a[i] === b[j]) {
      raw.push(["equal", a[i], b[j]]);
      i += 1;
      j += 1;
    } else if (dp[(i + 1) * w + j] >= dp[i * w + j + 1]) {
      raw.push(["delete", a[i], ""]);
      i += 1;
    } else {
      raw.push(["insert", "", b[j]]);
      j += 1;
    }
  }
  while (i < n) raw.push(["delete", a[i++], ""]);
  while (j < m) raw.push(["insert", "", b[j++]]);
  return raw;
}

/** Merge adjacent ops; adjacent delete+insert runs become replace. */
function coalesce(ops: CharOpcode[]): CharOpcode[] {
  const out: CharOpcode[] = [];
  for (const [op, a, b] of ops) {
    const last = out[out.length - 1];
    if (!last) {
      out.push([op, a, b]);
      continue;
    }
    if (op === "equal") {
      if (last[0] === "equal") {
        last[1] += a;
        last[2] += b;
      } else out.push([op, a, b]);
      continue;
    }
    if (last[0] === "equal") {
      out.push([op, a, b]);
      continue;
    }
    // last is a change op, merge into replace/insert/delete as appropriate.
    last[1] += a;
    last[2] += b;
    last[0] = last[1] && last[2] ? "replace" : last[1] ? "delete" : "insert";
  }
  return out;
}

/* ---------------- key-level JSON diff ---------------- */

export type KeyStatus = "same" | "changed" | "added" | "removed";

export interface KeyRow {
  path: string;
  before: string | undefined;
  after: string | undefined;
  status: KeyStatus;
}

function flatten(v: unknown, prefix: string, out: Map<string, string>, depth: number): void {
  if (depth > 12) {
    out.set(prefix || "$", JSON.stringify(v));
    return;
  }
  if (Array.isArray(v)) {
    if (v.length === 0) out.set(prefix || "$", "[]");
    v.forEach((item, i) => flatten(item, `${prefix}[${i}]`, out, depth + 1));
    return;
  }
  if (typeof v === "object" && v !== null) {
    const entries = Object.entries(v as Record<string, unknown>);
    if (entries.length === 0) out.set(prefix || "$", "{}");
    for (const [key, val] of entries) flatten(val, prefix ? `${prefix}.${key}` : key, out, depth + 1);
    return;
  }
  out.set(prefix || "$", v === undefined ? "undefined" : JSON.stringify(v));
}

export function jsonKeyDiff(before: unknown, after: unknown, limit = 600): KeyRow[] {
  const a = new Map<string, string>();
  const b = new Map<string, string>();
  if (before !== undefined && before !== null) flatten(before, "", a, 0);
  if (after !== undefined && after !== null) flatten(after, "", b, 0);
  const keys: string[] = [];
  const seen = new Set<string>();
  for (const key of [...a.keys(), ...b.keys()]) {
    if (!seen.has(key)) {
      seen.add(key);
      keys.push(key);
    }
  }
  const rows: KeyRow[] = [];
  for (const key of keys) {
    const va = a.get(key);
    const vb = b.get(key);
    const status: KeyStatus =
      va === undefined ? "added" : vb === undefined ? "removed" : va === vb ? "same" : "changed";
    rows.push({ path: key, before: va, after: vb, status });
    if (rows.length >= limit) break;
  }
  return rows;
}
