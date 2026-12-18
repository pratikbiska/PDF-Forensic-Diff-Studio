import { useMemo, useState } from "react";
import { SEVERITY_RANK } from "../lib/diffmeta";
import type { ReportIndex } from "../lib/report";
import type { Difference } from "../types/diff";
import Badge from "./Badge";

interface Props {
  index: ReportIndex;
  onSelectDiff: (d: Difference) => void;
}

interface SigRow {
  signature: string;
  sample: Difference;
  /** candidate doc_id -> difference */
  byCandidate: Map<string, Difference>;
}

const LIMIT = 300;

/** Signatures (location-free diff identities) × candidates: which candidates share each change. */
export default function AgreementTable({ index, onSelectDiff }: Props) {
  const [onlyShared, setOnlyShared] = useState(false);
  const comps = index.baselineComparisons;
  const candidates = comps.map((c) => c.candidate_id);

  const rows = useMemo(() => {
    const map = new Map<string, SigRow>();
    for (const c of comps) {
      for (const d of c.differences) {
        let row = map.get(d.signature);
        if (!row) {
          row = { signature: d.signature, sample: d, byCandidate: new Map() };
          map.set(d.signature, row);
        }
        if (!row.byCandidate.has(c.candidate_id)) row.byCandidate.set(c.candidate_id, d);
      }
    }
    return [...map.values()].sort(
      (a, b) =>
        b.byCandidate.size - a.byCandidate.size ||
        SEVERITY_RANK[a.sample.severity] - SEVERITY_RANK[b.sample.severity] ||
        a.sample.title.localeCompare(b.sample.title),
    );
  }, [comps]);

  if (comps.length < 2) {
    return <p className="muted">Agreement analysis needs a baseline compared against at least two candidates.</p>;
  }

  const visible = (onlyShared ? rows.filter((r) => r.byCandidate.size > 1) : rows).slice(0, LIMIT);
  const shared = rows.filter((r) => r.byCandidate.size > 1).length;

  return (
    <div className="agreement">
      <div className="agreement-head">
        <p className="muted small">
          {rows.length} distinct changes vs baseline · {shared} shared by 2+ candidates
          {rows.length > LIMIT ? ` · showing first ${LIMIT}` : ""}
        </p>
        <label className="field-check small">
          <input type="checkbox" checked={onlyShared} onChange={(e) => setOnlyShared(e.target.checked)} />
          Only shared changes
        </label>
      </div>
      <div className="table-wrap">
        <table className="table agreement-table">
          <thead>
            <tr>
              <th scope="col">Change</th>
              <th scope="col">Severity</th>
              {candidates.map((id) => (
                <th key={id} scope="col" className="center" title={index.docName(id)}>
                  {index.docName(id)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {visible.map((r) => (
              <tr key={r.signature}>
                <td>
                  <Badge kind="category" value={r.sample.category} /> {r.sample.title}
                </td>
                <td>
                  <Badge kind="severity" value={r.sample.severity} />
                </td>
                {candidates.map((id) => {
                  const d = r.byCandidate.get(id);
                  return (
                    <td key={id} className="center">
                      {d ? (
                        <button
                          type="button"
                          className="agree-yes"
                          onClick={() => onSelectDiff(d)}
                          aria-label={`Present in ${index.docName(id)}: inspect`}
                        >
                          ●
                        </button>
                      ) : (
                        <span className="agree-no" aria-label="Absent">
                          ·
                        </span>
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
