import { useMemo } from "react";
import { similarityColor } from "../lib/format";
import type { ReportIndex } from "../lib/report";
import type { Difference, MatrixCell } from "../types/diff";
import AgreementTable from "./AgreementTable";

interface Props {
  index: ReportIndex;
  onOpenComparison: (comparisonId: string) => void;
  onSelectDiff: (d: Difference) => void;
}

export default function MatrixTab({ index, onOpenComparison, onSelectDiff }: Props) {
  const { report } = index;
  const docs = report.documents;

  const cellMap = useMemo(() => {
    const m = new Map<string, MatrixCell>();
    for (const c of report.matrix) {
      m.set(`${c.doc_a}|${c.doc_b}`, c);
      m.set(`${c.doc_b}|${c.doc_a}`, c);
    }
    return m;
  }, [report.matrix]);

  const findComparisonId = (a: string, b: string, cell: MatrixCell | undefined): string | null => {
    if (cell?.comparison_id && index.comparisons.has(cell.comparison_id)) return cell.comparison_id;
    for (const id of [`${a}__${b}`, `${b}__${a}`]) if (index.comparisons.has(id)) return id;
    return null;
  };

  return (
    <div className="matrix-tab">
      <section className="card" aria-labelledby="matrix-title">
        <h2 id="matrix-title" className="section-title">
          Similarity matrix
        </h2>
        <p className="muted small">Click a cell to open that comparison in the Compare View.</p>
        <div className="matrix-wrap">
          <table className="matrix">
            <thead>
              <tr>
                <th scope="col" />
                {docs.map((d) => (
                  <th key={d.doc_id} scope="col" className="matrix-colhead" title={d.filename}>
                    <span>{d.filename}</span>
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {docs.map((row) => (
                <tr key={row.doc_id}>
                  <th scope="row" className="matrix-rowhead" title={row.filename}>
                    {row.is_baseline && <span className="badge badge-baseline">B</span>} {row.filename}
                  </th>
                  {docs.map((col) => {
                    if (row.doc_id === col.doc_id) {
                      return (
                        <td key={col.doc_id} className="matrix-cell matrix-diag" aria-label="Same document">
                          —
                        </td>
                      );
                    }
                    const cell = cellMap.get(`${row.doc_id}|${col.doc_id}`);
                    const compId = findComparisonId(row.doc_id, col.doc_id, cell);
                    if (!cell) {
                      return (
                        <td key={col.doc_id} className="matrix-cell matrix-empty">
                          n/a
                        </td>
                      );
                    }
                    return (
                      <td key={col.doc_id} className="matrix-cell" style={{ background: similarityColor(cell.similarity, 0.22) }}>
                        <button
                          type="button"
                          className="matrix-btn"
                          disabled={!compId}
                          onClick={() => compId && onOpenComparison(compId)}
                          aria-label={`${row.filename} vs ${col.filename}: ${cell.similarity.toFixed(1)}% similar, ${cell.diff_count} differences`}
                        >
                          <span className="matrix-sim" style={{ color: similarityColor(cell.similarity) }}>
                            {cell.similarity.toFixed(1)}%
                          </span>
                          <span className="matrix-sub">
                            {cell.diff_count} diffs
                            {cell.critical_count > 0 && <span className="matrix-crit"> · {cell.critical_count} critical</span>}
                          </span>
                        </button>
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section className="card" aria-labelledby="agree-title">
        <h2 id="agree-title" className="section-title">
          Agreement across candidates
        </h2>
        <AgreementTable index={index} onSelectDiff={onSelectDiff} />
      </section>
    </div>
  );
}
