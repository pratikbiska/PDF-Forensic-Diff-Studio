import { useMemo, useState } from "react";
import {
  CATEGORY_ORDER,
  CHANGE_LABELS,
  CHANGE_TYPES,
  SEVERITY_ORDER,
  SEVERITY_RANK,
  categoryLabel,
  severityLabel,
} from "../lib/diffmeta";
import { formatLocation, truncate, valueToText } from "../lib/format";
import type { ReportIndex } from "../lib/report";
import type { Difference } from "../types/diff";
import Badge from "./Badge";
import SnapshotThumb from "./SnapshotThumb";

interface Props {
  index: ReportIndex;
  selectedId: string | null;
  onSelect: (d: Difference) => void;
}

type SortKey = "severity" | "category" | "change" | "title" | "comparison" | "page";

const PAGE_SIZE = 100;

function firstPage(d: Difference): number {
  return d.baseline_location?.page ?? d.candidate_location?.page ?? Number.MAX_SAFE_INTEGER;
}

export default function EvidenceTab({ index, selectedId, onSelect }: Props) {
  const [category, setCategory] = useState("all");
  const [severity, setSeverity] = useState("all");
  const [change, setChange] = useState("all");
  const [comparison, setComparison] = useState("all");
  const [query, setQuery] = useState("");
  const [sortKey, setSortKey] = useState<SortKey>("severity");
  const [sortAsc, setSortAsc] = useState(true);
  const [page, setPage] = useState(0);

  const categories = useMemo(() => {
    const present = new Set(index.allDiffs.map((d) => d.category as string));
    return [...CATEGORY_ORDER.filter((c) => present.has(c)), ...[...present].filter((c) => !(CATEGORY_ORDER as string[]).includes(c))];
  }, [index]);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    const list = index.allDiffs.filter((d) => {
      if (category !== "all" && d.category !== category) return false;
      if (severity !== "all" && d.severity !== severity) return false;
      if (change !== "all" && d.change_type !== change) return false;
      if (comparison !== "all" && d.comparison_id !== comparison) return false;
      if (q) {
        const hay = [
          d.id,
          d.title,
          d.description,
          d.analyzer,
          d.baseline_location?.path ?? "",
          d.candidate_location?.path ?? "",
          truncate(valueToText(d.evidence.before), 400),
          truncate(valueToText(d.evidence.after), 400),
        ]
          .join("\n")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
    const cmp = (a: Difference, b: Difference): number => {
      switch (sortKey) {
        case "severity":
          return SEVERITY_RANK[a.severity] - SEVERITY_RANK[b.severity] || firstPage(a) - firstPage(b);
        case "category":
          return a.category.localeCompare(b.category) || SEVERITY_RANK[a.severity] - SEVERITY_RANK[b.severity];
        case "change":
          return a.change_type.localeCompare(b.change_type);
        case "title":
          return a.title.localeCompare(b.title);
        case "comparison":
          return a.comparison_id.localeCompare(b.comparison_id) || SEVERITY_RANK[a.severity] - SEVERITY_RANK[b.severity];
        case "page":
          return firstPage(a) - firstPage(b) || SEVERITY_RANK[a.severity] - SEVERITY_RANK[b.severity];
        default:
          return 0;
      }
    };
    list.sort((a, b) => (sortAsc ? cmp(a, b) : -cmp(a, b)));
    return list;
  }, [index, category, severity, change, comparison, query, sortKey, sortAsc]);

  const pages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const current = Math.min(page, pages - 1);
  const rows = filtered.slice(current * PAGE_SIZE, (current + 1) * PAGE_SIZE);

  const sortBy = (k: SortKey) => {
    if (k === sortKey) setSortAsc((s) => !s);
    else {
      setSortKey(k);
      setSortAsc(true);
    }
  };

  const header = (k: SortKey, label: string) => (
    <th scope="col" aria-sort={sortKey === k ? (sortAsc ? "ascending" : "descending") : "none"}>
      <button type="button" className="th-sort" onClick={() => sortBy(k)}>
        {label}
        <span className="sort-ind" aria-hidden="true">
          {sortKey === k ? (sortAsc ? "▲" : "▼") : "↕"}
        </span>
      </button>
    </th>
  );

  const resetPage = <T,>(fn: (v: T) => void) => (v: T) => {
    fn(v);
    setPage(0);
  };

  const jobId = index.report.job_id;
  const multiComparison = index.report.comparisons.length > 1;

  return (
    <div className="evidence-tab">
      <div className="filter-bar" role="search">
        <input
          type="search"
          className="input"
          placeholder="Search title, values, paths, ids…"
          value={query}
          onChange={(e) => resetPage(setQuery)(e.target.value)}
          aria-label="Search differences"
        />
        <select className="input" value={category} onChange={(e) => resetPage(setCategory)(e.target.value)} aria-label="Category">
          <option value="all">All categories</option>
          {categories.map((c) => (
            <option key={c} value={c}>
              {categoryLabel(c)}
            </option>
          ))}
        </select>
        <select className="input" value={severity} onChange={(e) => resetPage(setSeverity)(e.target.value)} aria-label="Severity">
          <option value="all">All severities</option>
          {SEVERITY_ORDER.map((s) => (
            <option key={s} value={s}>
              {severityLabel(s)}
            </option>
          ))}
        </select>
        <select className="input" value={change} onChange={(e) => resetPage(setChange)(e.target.value)} aria-label="Change type">
          <option value="all">All change types</option>
          {CHANGE_TYPES.map((c) => (
            <option key={c} value={c}>
              {CHANGE_LABELS[c]}
            </option>
          ))}
        </select>
        {multiComparison && (
          <select
            className="input"
            value={comparison}
            onChange={(e) => resetPage(setComparison)(e.target.value)}
            aria-label="Comparison"
          >
            <option value="all">All comparisons</option>
            {index.report.comparisons.map((c) => (
              <option key={c.comparison_id} value={c.comparison_id}>
                {index.comparisonLabel(c)}
                {c.detail_level === "lite" ? " (lite)" : ""}
              </option>
            ))}
          </select>
        )}
        <span className="muted small filter-count" aria-live="polite">
          {filtered.length} of {index.allDiffs.length}
        </span>
      </div>

      <div className="table-wrap evidence-table-wrap">
        <table className="table evidence-table">
          <thead>
            <tr>
              <th scope="col">ID</th>
              {header("severity", "Severity")}
              {header("category", "Category")}
              {header("change", "Change")}
              {header("title", "Title")}
              {multiComparison && header("comparison", "Comparison")}
              {header("page", "Location")}
              <th scope="col">Snapshots</th>
            </tr>
          </thead>
          <tbody>
            {rows.map((d) => (
              <tr
                key={d.id}
                className={`clickable${d.id === selectedId ? " row-selected" : ""}`}
                tabIndex={0}
                onClick={() => onSelect(d)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    onSelect(d);
                  }
                }}
                aria-selected={d.id === selectedId}
              >
                <td className="mono small">{d.id.slice(0, 8)}</td>
                <td>
                  <Badge kind="severity" value={d.severity} />
                </td>
                <td>
                  <Badge kind="category" value={d.category} />
                </td>
                <td>
                  <Badge kind="change" value={d.change_type} />
                </td>
                <td className="cell-title">
                  <div className="diff-title">{d.title}</div>
                  {d.description && <div className="muted small">{truncate(d.description, 160)}</div>}
                  {d.shared_with.length > 0 && (
                    <div className="small shared-note">Also in {d.shared_with.map(index.docName).join(", ")}</div>
                  )}
                </td>
                {multiComparison && <td className="small">{index.comparisonLabel(d.comparison_id)}</td>}
                <td className="small mono cell-loc">
                  {d.baseline_location && <div>B: {formatLocation(d.baseline_location)}</div>}
                  {d.candidate_location && <div>C: {formatLocation(d.candidate_location)}</div>}
                  {!d.baseline_location && !d.candidate_location && "Document"}
                </td>
                <td>
                  <div className="snap-pair">
                    <SnapshotThumb jobId={jobId} name={d.evidence.snapshot_before} label="Baseline snapshot" />
                    <SnapshotThumb jobId={jobId} name={d.evidence.snapshot_after} label="Candidate snapshot" />
                  </div>
                </td>
              </tr>
            ))}
            {rows.length === 0 && (
              <tr>
                <td colSpan={multiComparison ? 8 : 7} className="empty-cell">
                  No differences match the current filters.
                </td>
              </tr>
            )}
          </tbody>
        </table>
      </div>

      {pages > 1 && (
        <nav className="pager" aria-label="Evidence pages">
          <button type="button" className="btn btn-sm" disabled={current === 0} onClick={() => setPage(current - 1)}>
            ← Prev
          </button>
          <span className="small">
            Page {current + 1} / {pages}
          </span>
          <button
            type="button"
            className="btn btn-sm"
            disabled={current >= pages - 1}
            onClick={() => setPage(current + 1)}
          >
            Next →
          </button>
        </nav>
      )}
    </div>
  );
}
