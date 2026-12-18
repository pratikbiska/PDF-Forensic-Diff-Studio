import { SEVERITY_DESCRIPTIONS, SEVERITY_ORDER, severityLabel } from "../lib/diffmeta";
import { formatDate } from "../lib/format";
import type { ReportIndex } from "../lib/report";
import ComparisonCard from "./ComparisonCard";
import DocumentsTable from "./DocumentsTable";

interface Props {
  index: ReportIndex;
  onOpenComparison: (comparisonId: string) => void;
}

export default function SummaryTab({ index, onOpenComparison }: Props) {
  const { report } = index;
  const full = report.comparisons.filter((c) => c.detail_level === "full");
  const lite = report.comparisons.filter((c) => c.detail_level === "lite");
  const totalErrors = report.comparisons.reduce((s, c) => s + c.analyzer_errors.length, 0);
  return (
    <div className="summary-tab">
      <section className="severity-legend card" aria-label="Severity legend">
        {SEVERITY_ORDER.map((s) => (
          <div key={s} className="legend-item">
            <span className={`badge sev sev-${s}`}>{severityLabel(s)}</span>
            <span className="muted small">{SEVERITY_DESCRIPTIONS[s]}</span>
          </div>
        ))}
      </section>

      <section aria-labelledby="sum-comparisons">
        <h2 id="sum-comparisons" className="section-title">
          Comparisons
        </h2>
        <div className="comparison-grid">
          {full.map((c) => (
            <ComparisonCard
              key={c.comparison_id}
              c={c}
              index={index}
              onOpen={() => onOpenComparison(c.comparison_id)}
            />
          ))}
        </div>
        {lite.length > 0 && (
          <>
            <h3 className="subsection-title">Candidate cross-comparisons (lite)</h3>
            <div className="comparison-grid">
              {lite.map((c) => (
                <ComparisonCard
                  key={c.comparison_id}
                  c={c}
                  index={index}
                  onOpen={() => onOpenComparison(c.comparison_id)}
                />
              ))}
            </div>
          </>
        )}
      </section>

      <section aria-labelledby="sum-docs">
        <h2 id="sum-docs" className="section-title">
          Documents
        </h2>
        <DocumentsTable documents={report.documents} />
      </section>

      {(report.warnings.length > 0 || totalErrors > 0) && (
        <section aria-labelledby="sum-warn">
          <h2 id="sum-warn" className="section-title">
            Warnings &amp; errors
          </h2>
          {report.warnings.length > 0 && (
            <div className="alert alert-warn">
              <ul>
                {report.warnings.map((w, i) => (
                  <li key={i}>{w}</li>
                ))}
              </ul>
            </div>
          )}
          {totalErrors > 0 && (
            <div className="alert alert-error">
              <ul>
                {report.comparisons.flatMap((c) =>
                  c.analyzer_errors.map((e, i) => (
                    <li key={`${c.comparison_id}-${i}`}>
                      <strong>{index.comparisonLabel(c)}</strong> — <span className="mono">{e.analyzer}</span>:{" "}
                      {e.message}
                    </li>
                  )),
                )}
              </ul>
            </div>
          )}
        </section>
      )}

      <p className="muted small report-foot">
        Schema {report.schema_version} · created {formatDate(report.created_at)}
        {report.completed_at ? ` · completed ${formatDate(report.completed_at)}` : ""} · DPI {report.options.dpi}
        {report.options.ocr ? " · OCR on" : ""}
      </p>
    </div>
  );
}
