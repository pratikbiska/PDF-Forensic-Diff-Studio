import { useMemo } from "react";
import { computeDiff } from "../lib/textdiff";
import type { CharOpcode } from "../lib/textdiff";

interface Props {
  before: string;
  after: string;
  /** Precomputed opcodes from evidence.details.char_diff, if available. */
  opcodes?: CharOpcode[] | null;
}

/** Side-by-side monospace text with character-level <del>/<ins> highlighting. */
export default function CharDiffView({ before, after, opcodes }: Props) {
  const ops = useMemo(() => {
    if (opcodes && opcodes.length) {
      // Only trust backend opcodes if they reconstruct the shown values.
      const a = opcodes.map((o) => o[1]).join("");
      const b = opcodes.map((o) => o[2]).join("");
      if (a === before && b === after) return opcodes;
    }
    return computeDiff(before, after);
  }, [before, after, opcodes]);

  return (
    <div className="vd-grid">
      <div className="vd-col">
        <div className="vd-head vd-head-before">Before (baseline)</div>
        <pre className="vd-pre">
          {ops.map(([op, a], i) =>
            op === "equal" ? (
              <span key={i}>{a}</span>
            ) : op === "delete" || op === "replace" ? (
              <del key={i}>{a}</del>
            ) : null,
          )}
          {!before && <span className="vd-none">(none)</span>}
        </pre>
      </div>
      <div className="vd-col">
        <div className="vd-head vd-head-after">After (candidate)</div>
        <pre className="vd-pre">
          {ops.map(([op, , b], i) =>
            op === "equal" ? (
              <span key={i}>{b}</span>
            ) : op === "insert" || op === "replace" ? (
              <ins key={i}>{b}</ins>
            ) : null,
          )}
          {!after && <span className="vd-none">(none)</span>}
        </pre>
      </div>
    </div>
  );
}
