import type { ComparisonResult, Difference, DocumentInfo, JobReport } from "../types/diff";

export interface ReportIndex {
  report: JobReport;
  docs: Map<string, DocumentInfo>;
  comparisons: Map<string, ComparisonResult>;
  /** Full-detail comparisons in report order. */
  full: ComparisonResult[];
  /** Full comparisons of the baseline against each candidate (baseline as comparison baseline). */
  baselineComparisons: ComparisonResult[];
  allDiffs: Difference[];
  diffById: Map<string, Difference>;
  docName: (docId: string) => string;
  comparisonLabel: (c: ComparisonResult | string) => string;
}

export function indexReport(report: JobReport): ReportIndex {
  const docs = new Map(report.documents.map((d) => [d.doc_id, d] as const));
  const comparisons = new Map(report.comparisons.map((c) => [c.comparison_id, c] as const));
  const full = report.comparisons.filter((c) => c.detail_level === "full");
  const baselineComparisons = full.filter((c) => c.baseline_id === report.baseline_id);
  const allDiffs: Difference[] = [];
  const diffById = new Map<string, Difference>();
  for (const c of report.comparisons) {
    for (const d of c.differences) {
      allDiffs.push(d);
      diffById.set(d.id, d);
    }
  }
  const docName = (docId: string) => docs.get(docId)?.filename ?? docId;
  const comparisonLabel = (c: ComparisonResult | string) => {
    const comp = typeof c === "string" ? comparisons.get(c) : c;
    if (!comp) return typeof c === "string" ? c : "";
    return `${docName(comp.baseline_id)} ↔ ${docName(comp.candidate_id)}`;
  };
  return {
    report,
    docs,
    comparisons,
    full,
    baselineComparisons,
    allDiffs,
    diffById,
    docName,
    comparisonLabel,
  };
}
