import type {
  AlignmentKind,
  BBox,
  ComparisonResult,
  Difference,
  DocumentInfo,
  PageAlignment,
} from "../types/diff";

/** Fixed geometry (CSS px) of the Compare View rows. */
export const ROW_LABEL_H = 24;
export const ROW_GAP = 18;
export const PANE_PAD = 16;

const DEFAULT_SIZE = { w: 612, h: 792 };

export type Side = "baseline" | "candidate";

export interface Column {
  key: string;
  docId: string;
  side: Side;
  /** For candidate columns: the comparison producing this column. */
  comparisonId: string | null;
}

export type CellKind = AlignmentKind | "base";

export interface Row {
  key: string;
  /** Page index (0-based) per column, null = no page in that column. */
  cells: (number | null)[];
  /** Alignment kind per column (baseline column uses "base"). */
  kinds: (CellKind | null)[];
  /** Similarity per column (candidate columns only). */
  similarity: (number | null)[];
  maxW: number;
  maxH: number;
}

export interface CompareLayout {
  columns: Column[];
  rows: Row[];
  /** Max page width (pt) per column. */
  columnMaxW: number[];
  /** Map `${col}:${page0}` -> row index. */
  rowOf: Map<string, number>;
}

export function pageSize(doc: DocumentInfo | undefined, page: number | null): { w: number; h: number } {
  if (!doc || page == null) return DEFAULT_SIZE;
  const p = doc.pages[page] ?? doc.pages.find((x) => x.index === page);
  if (!p || !(p.width > 0) || !(p.height > 0)) return DEFAULT_SIZE;
  return { w: p.width, h: p.height };
}

/** Synthesize an alignment when the backend provided none (e.g. identical files). */
function effectiveAlignment(comp: ComparisonResult, docs: Map<string, DocumentInfo>): PageAlignment[] {
  if (comp.alignment.length > 0) return comp.alignment;
  const nb = docs.get(comp.baseline_id)?.page_count ?? 0;
  const nc = docs.get(comp.candidate_id)?.page_count ?? 0;
  const out: PageAlignment[] = [];
  for (let i = 0; i < Math.max(nb, nc); i += 1) {
    if (i < nb && i < nc) {
      out.push({ baseline_page: i, candidate_page: i, kind: "match", similarity: comp.identical ? 1 : 0 });
    } else if (i < nb) {
      out.push({ baseline_page: i, candidate_page: null, kind: "deleted", similarity: 0 });
    } else {
      out.push({ baseline_page: null, candidate_page: i, kind: "inserted", similarity: 0 });
    }
  }
  return out;
}

/**
 * Build a row-aligned layout of the baseline doc against one or more comparisons
 * (all of which must share `baselineDocId` as their baseline). Each row is one
 * baseline page plus the aligned page of every candidate; candidate-only
 * (inserted) pages get their own rows placed before the next baseline page.
 */
export function buildLayout(
  baselineDocId: string,
  comps: ComparisonResult[],
  docs: Map<string, DocumentInfo>,
): CompareLayout {
  const baseDoc = docs.get(baselineDocId);
  const columns: Column[] = [
    { key: `b:${baselineDocId}`, docId: baselineDocId, side: "baseline", comparisonId: null },
    ...comps.map((c) => ({
      key: `c:${c.comparison_id}`,
      docId: c.candidate_id,
      side: "candidate" as const,
      comparisonId: c.comparison_id,
    })),
  ];

  let n = baseDoc?.page_count ?? 0;
  type Mapped = { page: number | null; kind: AlignmentKind; similarity: number };
  const perComp = comps.map((c) => {
    const insertedBefore = new Map<number, { page: number; similarity: number }[]>();
    const mapped = new Map<number, Mapped>();
    let pending: { page: number; similarity: number }[] = [];
    for (const a of effectiveAlignment(c, docs)) {
      if (a.baseline_page == null) {
        if (a.candidate_page != null) pending.push({ page: a.candidate_page, similarity: a.similarity });
        continue;
      }
      n = Math.max(n, a.baseline_page + 1);
      const prev = insertedBefore.get(a.baseline_page) ?? [];
      insertedBefore.set(a.baseline_page, prev.concat(pending));
      pending = [];
      mapped.set(a.baseline_page, {
        page: a.candidate_page ?? null,
        kind: a.candidate_page == null ? "deleted" : a.kind,
        similarity: a.similarity,
      });
    }
    return { insertedBefore, mapped, trailing: pending };
  });

  const rows: Row[] = [];
  const pushRow = (key: string, cells: (number | null)[], kinds: (CellKind | null)[], sims: (number | null)[]) => {
    let maxW = 0;
    let maxH = 0;
    cells.forEach((p, i) => {
      if (p == null) return;
      const s = pageSize(docs.get(columns[i].docId), p);
      maxW = Math.max(maxW, s.w);
      maxH = Math.max(maxH, s.h);
    });
    if (maxW === 0) {
      maxW = DEFAULT_SIZE.w;
      maxH = DEFAULT_SIZE.h;
    }
    rows.push({ key, cells, kinds, similarity: sims, maxW, maxH });
  };

  const emitInserted = (lists: { page: number; similarity: number }[][], tag: string) => {
    const k = Math.max(0, ...lists.map((l) => l.length));
    for (let i = 0; i < k; i += 1) {
      const cells: (number | null)[] = [null];
      const kinds: (CellKind | null)[] = [null];
      const sims: (number | null)[] = [null];
      lists.forEach((l) => {
        const item = l[i];
        cells.push(item ? item.page : null);
        kinds.push(item ? "inserted" : null);
        sims.push(item ? item.similarity : null);
      });
      pushRow(`ins:${tag}:${i}`, cells, kinds, sims);
    }
  };

  for (let b = 0; b <= n; b += 1) {
    emitInserted(
      perComp.map((pc) => (b === n ? pc.trailing : pc.insertedBefore.get(b) ?? [])),
      String(b),
    );
    if (b === n) break;
    const cells: (number | null)[] = [b];
    const kinds: (CellKind | null)[] = ["base"];
    const sims: (number | null)[] = [null];
    for (const pc of perComp) {
      const m = pc.mapped.get(b);
      cells.push(m ? m.page : null);
      kinds.push(m ? m.kind : null);
      sims.push(m ? m.similarity : null);
    }
    pushRow(`b:${b}`, cells, kinds, sims);
  }

  const columnMaxW = columns.map((col, ci) =>
    rows.reduce((mx, r) => {
      const p = r.cells[ci];
      return p == null ? mx : Math.max(mx, pageSize(docs.get(col.docId), p).w);
    }, 0) || DEFAULT_SIZE.w,
  );

  const rowOf = new Map<string, number>();
  rows.forEach((r, ri) => {
    r.cells.forEach((p, ci) => {
      if (p != null && !rowOf.has(`${ci}:${p}`)) rowOf.set(`${ci}:${p}`, ri);
    });
  });

  return { columns, rows, columnMaxW, rowOf };
}

export interface RowGeometry {
  tops: number[];
  heights: number[];
  total: number;
}

export function rowGeometry(rows: Row[], zoom: number): RowGeometry {
  const tops: number[] = [];
  const heights: number[] = [];
  let y = PANE_PAD;
  for (const r of rows) {
    const h = ROW_LABEL_H + Math.ceil(r.maxH * zoom) + ROW_GAP;
    tops.push(y);
    heights.push(h);
    y += h;
  }
  return { tops, heights, total: y + PANE_PAD };
}

/* ---------------- diff box placement ---------------- */

export interface PlacedBox {
  diff: Difference;
  bbox: BBox;
  side: Side;
}

export interface DiffPlacement {
  diff: Difference;
  row: number;
  col: number;
  bbox: BBox | null;
}

/** Index of boxes keyed by `${col}:${page0}`. */
export type BoxIndex = Map<string, PlacedBox[]>;

function locPage(d: Difference, side: Side): number | null {
  const loc = side === "baseline" ? d.baseline_location : d.candidate_location;
  return loc && loc.page != null ? loc.page - 1 : null;
}

function locBox(d: Difference, side: Side): BBox | null {
  const loc = side === "baseline" ? d.baseline_location : d.candidate_location;
  return loc?.bbox ?? null;
}

export function buildBoxIndex(layout: CompareLayout, diffs: Difference[]): BoxIndex {
  const idx: BoxIndex = new Map();
  const seen = new Set<string>();
  const colOfComp = new Map<string, number>();
  layout.columns.forEach((c, i) => {
    if (c.comparisonId) colOfComp.set(c.comparisonId, i);
  });
  const add = (col: number, page: number, box: PlacedBox, dedupeKey?: string) => {
    if (dedupeKey) {
      if (seen.has(dedupeKey)) return;
      seen.add(dedupeKey);
    }
    const key = `${col}:${page}`;
    const list = idx.get(key);
    if (list) list.push(box);
    else idx.set(key, [box]);
  };
  for (const d of diffs) {
    const col = colOfComp.get(d.comparison_id);
    if (col === undefined) continue;
    const bp = locPage(d, "baseline");
    const bb = locBox(d, "baseline");
    if (bp != null && bb) {
      const b = bb;
      add(0, bp, { diff: d, bbox: b, side: "baseline" }, layout.columns.length > 2
        ? `${d.signature}|${bp}|${Math.round(b.x0)}|${Math.round(b.y0)}|${Math.round(b.x1)}|${Math.round(b.y1)}`
        : undefined);
    }
    const cp = locPage(d, "candidate");
    const cb = locBox(d, "candidate");
    if (cp != null && cb) add(col, cp, { diff: d, bbox: cb, side: "candidate" });
  }
  return idx;
}

/** Locate the row/column a difference should scroll to (null when doc-level). */
/**
 * The box of ``p.diff`` as drawn in column ``col``: candidate columns use the
 * diff's own candidate_location when it lies on that column's page of the
 * row (pages may be rotated / sized differently), the baseline column uses
 * baseline_location. Falls back to the placement's box.
 */
export function columnBox(layout: CompareLayout, p: DiffPlacement, col: number): BBox | null {
  const column = layout.columns[col];
  const row = layout.rows[p.row];
  if (!column || !row) return p.bbox;
  const page = row.cells[col];
  if (column.side === "baseline") {
    const bp = locPage(p.diff, "baseline");
    const box = locBox(p.diff, "baseline");
    if (bp != null && bp === page && box) return box;
  } else if (column.comparisonId === p.diff.comparison_id) {
    const cp = locPage(p.diff, "candidate");
    const box = locBox(p.diff, "candidate");
    if (cp != null && cp === page && box) return box;
  }
  return p.bbox;
}

export function placeDiff(layout: CompareLayout, d: Difference): DiffPlacement | null {
  const bp = locPage(d, "baseline");
  if (bp != null) {
    const row = layout.rowOf.get(`0:${bp}`);
    if (row !== undefined) return { diff: d, row, col: 0, bbox: locBox(d, "baseline") };
  }
  const col = layout.columns.findIndex((c) => c.comparisonId === d.comparison_id);
  const cp = locPage(d, "candidate");
  if (col > 0 && cp != null) {
    const row = layout.rowOf.get(`${col}:${cp}`);
    if (row !== undefined) return { diff: d, row, col, bbox: locBox(d, "candidate") };
  }
  return null;
}
