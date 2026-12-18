import { useMemo, useState } from "react";
import { jsonKeyDiff } from "../lib/textdiff";

interface Props {
  before: unknown;
  after: unknown;
}

/** Key-level diff of two JSON-like values (flattened paths). */
export default function JsonDiffView({ before, after }: Props) {
  const [showSame, setShowSame] = useState(false);
  const rows = useMemo(() => jsonKeyDiff(before, after), [before, after]);
  const changed = rows.filter((r) => r.status !== "same").length;
  const visible = showSame ? rows : rows.filter((r) => r.status !== "same");

  return (
    <div className="jd">
      <div className="jd-toolbar small muted">
        {changed} changed key{changed === 1 ? "" : "s"} of {rows.length}
        {rows.length > changed && (
          <label className="field-check">
            <input type="checkbox" checked={showSame} onChange={(e) => setShowSame(e.target.checked)} />
            show unchanged
          </label>
        )}
      </div>
      <div className="jd-table" role="table" aria-label="Key-level differences">
        <div className="jd-row jd-header" role="row">
          <span role="columnheader">Key</span>
          <span role="columnheader">Before</span>
          <span role="columnheader">After</span>
        </div>
        {visible.map((r) => (
          <div key={r.path} className={`jd-row jd-${r.status}`} role="row">
            <span className="jd-key mono" role="cell" title={r.path}>
              {r.path}
            </span>
            <span className="jd-val mono" role="cell">
              {r.before ?? <span className="vd-none">—</span>}
            </span>
            <span className="jd-val mono" role="cell">
              {r.after ?? <span className="vd-none">—</span>}
            </span>
          </div>
        ))}
        {visible.length === 0 && <div className="muted small jd-empty">No key-level differences.</div>}
      </div>
    </div>
  );
}
