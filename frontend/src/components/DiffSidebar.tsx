import { useMemo } from "react";
import { CATEGORY_ORDER, SEVERITY_ORDER, categoryLabel, severityLabel } from "../lib/diffmeta";
import type { DiffPlacement } from "../lib/layout";
import type { Category, Difference, Severity } from "../types/diff";
import Badge from "./Badge";

export interface SidebarFilters {
  categories: Set<Category>;
  severities: Set<Severity>;
  query: string;
}

interface Props {
  /** All diffs of the active comparison(s), unfiltered (for counts). */
  allDiffs: Difference[];
  /** Diffs after filters. */
  diffs: Difference[];
  placements: Map<string, DiffPlacement | null>;
  rowLabel: (row: number) => string;
  filters: SidebarFilters;
  onFilters: (f: SidebarFilters) => void;
  selectedId: string | null;
  onSelect: (d: Difference) => void;
  comparisonTag?: (d: Difference) => string | null;
}

const GROUP_LIMIT = 400;

function toggle<T>(set: Set<T>, v: T): Set<T> {
  const next = new Set(set);
  if (next.has(v)) next.delete(v);
  else next.add(v);
  return next;
}

export default function DiffSidebar({
  allDiffs,
  diffs,
  placements,
  rowLabel,
  filters,
  onFilters,
  selectedId,
  onSelect,
  comparisonTag,
}: Props) {
  const catCounts = useMemo(() => {
    const m = new Map<string, number>();
    for (const d of allDiffs) m.set(d.category, (m.get(d.category) ?? 0) + 1);
    return m;
  }, [allDiffs]);
  const sevCounts = useMemo(() => {
    const m = new Map<string, number>();
    for (const d of allDiffs) m.set(d.severity, (m.get(d.severity) ?? 0) + 1);
    return m;
  }, [allDiffs]);

  const groups = useMemo(() => {
    const docLevel: Difference[] = [];
    const byRow = new Map<number, Difference[]>();
    for (const d of diffs) {
      const p = placements.get(d.id);
      if (!p) {
        docLevel.push(d);
        continue;
      }
      const list = byRow.get(p.row);
      if (list) list.push(d);
      else byRow.set(p.row, [d]);
    }
    const rows = [...byRow.entries()].sort((a, b) => a[0] - b[0]);
    for (const [, list] of rows) {
      list.sort((a, b) => {
        const pa = placements.get(a.id)?.bbox;
        const pb = placements.get(b.id)?.bbox;
        return (pa?.y0 ?? -1) - (pb?.y0 ?? -1) || (pa?.x0 ?? -1) - (pb?.x0 ?? -1);
      });
    }
    return { docLevel, rows };
  }, [diffs, placements]);

  const active = filters.categories.size + filters.severities.size + (filters.query ? 1 : 0);

  const item = (d: Difference) => {
    const tag = comparisonTag?.(d);
    return (
      <li key={d.id}>
        <button
          type="button"
          className={`sb-item chg-border-${d.change_type}${d.id === selectedId ? " selected" : ""}`}
          onClick={() => onSelect(d)}
          aria-current={d.id === selectedId ? "true" : undefined}
          data-diff={d.id}
        >
          <span className={`sev-dot sev-dot-${d.severity}`} aria-label={severityLabel(d.severity)} />
          <span className="sb-item-main">
            <span className="sb-item-title">{d.title}</span>
            <span className="sb-item-meta">
              <Badge kind="category" value={d.category} />
              <Badge kind="change" value={d.change_type} />
              {tag && <span className="sb-tag">{tag}</span>}
            </span>
          </span>
        </button>
      </li>
    );
  };

  return (
    <aside className="sidebar" aria-label="Differences">
      <div className="sb-head">
        <input
          type="search"
          className="input input-sm"
          placeholder="Filter differences…"
          value={filters.query}
          onChange={(e) => onFilters({ ...filters, query: e.target.value })}
          aria-label="Search differences"
        />
        <div className="sb-count small">
          <strong>{diffs.length}</strong> / {allDiffs.length}
          {active > 0 && (
            <button
              type="button"
              className="btn btn-ghost btn-xs"
              onClick={() => onFilters({ categories: new Set(), severities: new Set(), query: "" })}
            >
              Clear filters
            </button>
          )}
        </div>
        <div className="chips" role="group" aria-label="Severity filter">
          {SEVERITY_ORDER.map((s) => {
            const n = sevCounts.get(s) ?? 0;
            const on = filters.severities.has(s);
            return (
              <button
                key={s}
                type="button"
                className={`fchip sev-chip-${s}${on ? " on" : ""}`}
                aria-pressed={on}
                disabled={n === 0 && !on}
                onClick={() => onFilters({ ...filters, severities: toggle(filters.severities, s) })}
              >
                {severityLabel(s)} <span className="fchip-n">{n}</span>
              </button>
            );
          })}
        </div>
        <div className="chips" role="group" aria-label="Category filter">
          {CATEGORY_ORDER.map((c) => {
            const n = catCounts.get(c) ?? 0;
            const on = filters.categories.has(c);
            return (
              <button
                key={c}
                type="button"
                className={`fchip cat-chip-${c}${on ? " on" : ""}`}
                aria-pressed={on}
                disabled={n === 0 && !on}
                onClick={() => onFilters({ ...filters, categories: toggle(filters.categories, c) })}
              >
                {categoryLabel(c)} <span className="fchip-n">{n}</span>
              </button>
            );
          })}
        </div>
      </div>
      <div className="sb-list">
        {groups.docLevel.length > 0 && (
          <section className="sb-group">
            <h3 className="sb-group-title">
              Document-level <span className="sb-group-n">{groups.docLevel.length}</span>
            </h3>
            <ul>{groups.docLevel.slice(0, GROUP_LIMIT).map(item)}</ul>
          </section>
        )}
        {groups.rows.map(([row, list]) => (
          <section key={row} className="sb-group">
            <h3 className="sb-group-title">
              {rowLabel(row)} <span className="sb-group-n">{list.length}</span>
            </h3>
            <ul>{list.slice(0, GROUP_LIMIT).map(item)}</ul>
            {list.length > GROUP_LIMIT && (
              <p className="muted small sb-more">+{list.length - GROUP_LIMIT} more — refine filters</p>
            )}
          </section>
        ))}
        {diffs.length === 0 && <p className="muted small sb-empty">No differences match.</p>}
      </div>
    </aside>
  );
}
