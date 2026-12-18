import { parseCharDiff } from "../lib/textdiff";
import CharDiffView from "./CharDiffView";
import JsonDiffView from "./JsonDiffView";

interface Props {
  before: unknown;
  after: unknown;
  charDiff?: unknown;
}

function isScalar(v: unknown): v is string | number | boolean | null | undefined {
  return v === null || v === undefined || typeof v === "string" || typeof v === "number" || typeof v === "boolean";
}

function scalarText(v: string | number | boolean | null | undefined): string {
  return v === null || v === undefined ? "" : String(v);
}

/** Renders before/after evidence: char-level for scalars, key-level for objects. */
export default function ValueDiff({ before, after, charDiff }: Props) {
  if ((before === null || before === undefined) && (after === null || after === undefined)) {
    return <p className="muted small">No before/after values recorded.</p>;
  }
  if (isScalar(before) && isScalar(after)) {
    return (
      <CharDiffView before={scalarText(before)} after={scalarText(after)} opcodes={parseCharDiff(charDiff)} />
    );
  }
  return <JsonDiffView before={before} after={after} />;
}
