import { CATEGORY_ORDER, SEVERITY_ORDER, categoryLabel, severityLabel } from "../lib/diffmeta";
import type { ReportIndex } from "../lib/report";
import type { ComparisonResult } from "../types/diff";
import BreakdownBars from "./BreakdownBars";
import SimilarityGauge from "./SimilarityGauge";

const METRIC_LABELS: Record<string, string> = {
  text_similarity: "Text",
  visual_similarity: "Visual",
  structure_score: "Structure",
};

function alignmentStats(c: ComparisonResult) {
  const s = { match: 0, modified: 0, inserted: 0, deleted: 0 };
  for (const a of c.alignment) s[a.kind] += 1;
  return s;
}

export default function ComparisonCard({
  c,
  index,
  onOpen,
}: {
  c: ComparisonResult;
  index: ReportIndex;
  onOpen: () => void;
}) {
  const al = alignmentStats(c);
  const extraCats = Object.keys(c.summary.by_category).filter(
    (k) => !(CATEGORY_ORDER as string[]).includes(k),
  );
  return (
    <article className="card comparison-card">
      <header className="comparison-head">
        <div className="comparison-names">
          <span className="doc-pill doc-pill-base" title={index.docName(c.baseline_id)}>
            {index.docName(c.baseline_id)}
          </span>
          <span aria-hidden="true">↔</span>
          <span className="doc-pill" title={index.docName(c.candidate_id)}>
            {index.docName(c.candidate_id)}
          </span>
        </div>
        <div className="comparison-tags">
          {c.identical && <span className="badge badge-ok">Byte-identical</span>}
          {c.detail_level === "lite" && (
            <span className="badge badge-muted" title="Matrix-only comparison with a reduced analyzer set">
              Lite
            </span>
          )}
        </div>
      </header>
      <div className="comparison-body">
        <div className="comparison-gauge">
          <SimilarityGauge value={c.similarity} />
          <div className="metrics">
            {Object.entries(c.metrics)
              .filter(([k]) => k in METRIC_LABELS)
              .map(([k, v]) => (
                <div key={k} className="metric">
                  <span className="metric-label">{METRIC_LABELS[k]}</span>
                  <span className="metric-value">{(v * 100).toFixed(1)}%</span>
                </div>
              ))}
          </div>
        </div>
        <BreakdownBars
          title={`By severity · ${c.summary.total} total`}
          items={SEVERITY_ORDER.map((s) => ({
            key: s,
            label: severityLabel(s),
            value: c.summary.by_severity[s] ?? 0,
            className: `fill-sev-${s}`,
          }))}
          emptyText="No differences"
        />
        <BreakdownBars
          title="By category"
          items={[...CATEGORY_ORDER, ...extraCats].map((k) => ({
            key: k,
            label: categoryLabel(k),
            value: c.summary.by_category[k] ?? 0,
            className: `fill-cat-${k}`,
          }))}
          emptyText="No differences"
        />
      </div>
      <footer className="comparison-foot">
        <span className="muted small">
          Pages: {al.match} match · {al.modified} modified · {al.inserted} inserted · {al.deleted} deleted
        </span>
        <button type="button" className="btn btn-sm" onClick={onOpen}>
          Open in Compare View
        </button>
      </footer>
      {c.analyzer_errors.length > 0 && (
        <div className="alert alert-warn">
          <strong>Analyzer errors</strong>
          <ul>
            {c.analyzer_errors.map((e, i) => (
              <li key={i}>
                <span className="mono">{e.analyzer}</span>: {e.message}
              </li>
            ))}
          </ul>
        </div>
      )}
    </article>
  );
}
