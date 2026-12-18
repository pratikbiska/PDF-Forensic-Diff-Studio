import { useCallback, useEffect, useMemo, useState } from "react";
import type { KeyboardEvent } from "react";
import { indexReport } from "../lib/report";
import type { Difference, JobReport } from "../types/diff";
import CompareView from "./CompareView";
import EvidenceTab from "./EvidenceTab";
import ExportButtons from "./ExportButtons";
import InspectorDrawer from "./InspectorDrawer";
import MatrixTab from "./MatrixTab";
import SummaryTab from "./SummaryTab";

type Tab = "summary" | "evidence" | "matrix" | "compare";

export interface CompareTarget {
  comparisonId: string;
  diffId?: string;
  nonce: number;
}

interface Props {
  report: JobReport;
  onBack: () => void;
}

export default function ResultsScreen({ report, onBack }: Props) {
  const index = useMemo(() => indexReport(report), [report]);
  const showMatrix = report.documents.length >= 3;
  const [tab, setTab] = useState<Tab>("summary");
  const [inspected, setInspected] = useState<Difference | null>(null);
  const [target, setTarget] = useState<CompareTarget | null>(null);

  useEffect(() => {
    if (!showMatrix && tab === "matrix") setTab("summary");
  }, [showMatrix, tab]);

  const tabs: { id: Tab; label: string; count?: number }[] = [
    { id: "summary", label: "Summary" },
    { id: "evidence", label: "Evidence", count: index.allDiffs.length },
    ...(showMatrix ? [{ id: "matrix" as const, label: "Matrix" }] : []),
    { id: "compare", label: "Compare View" },
  ];

  const openComparison = useCallback((comparisonId: string, diffId?: string) => {
    setTab("compare");
    setTarget((t) => ({ comparisonId, diffId, nonce: (t?.nonce ?? 0) + 1 }));
  }, []);

  const showInCompare = useCallback(
    (d: Difference) => openComparison(d.comparison_id, d.id),
    [openComparison],
  );

  const onTabKey = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const i = tabs.findIndex((t) => t.id === tab);
    const next = tabs[(i + (e.key === "ArrowRight" ? 1 : tabs.length - 1)) % tabs.length];
    setTab(next.id);
    document.getElementById(`tab-${next.id}`)?.focus();
  };

  const baselineName = index.docName(report.baseline_id);

  return (
    <div className="results">
      <div className="results-header">
        <div className="results-title">
          <button type="button" className="btn btn-ghost btn-sm" onClick={onBack} aria-label="Back to upload">
            ←
          </button>
          <div>
            <h1>
              {report.documents.length} documents · {report.mode === "matrix" ? "matrix" : "baseline"} mode
            </h1>
            <div className="muted small">
              Baseline <strong>{baselineName}</strong> · job <span className="mono">{report.job_id}</span>
            </div>
          </div>
        </div>
        <div className="tabs" role="tablist" aria-label="Result views" onKeyDown={onTabKey}>
          {tabs.map((t) => (
            <button
              key={t.id}
              id={`tab-${t.id}`}
              type="button"
              role="tab"
              aria-selected={tab === t.id}
              aria-controls={`panel-${t.id}`}
              tabIndex={tab === t.id ? 0 : -1}
              className={`tab${tab === t.id ? " tab-active" : ""}`}
              onClick={() => setTab(t.id)}
            >
              {t.label}
              {t.count !== undefined && <span className="tab-count">{t.count}</span>}
            </button>
          ))}
        </div>
        <ExportButtons jobId={report.job_id} />
      </div>

      <div className="results-body">
        <div
          className={`results-content${tab === "compare" ? " results-content-full" : ""}`}
          role="tabpanel"
          id={`panel-${tab}`}
          aria-labelledby={`tab-${tab}`}
        >
          {tab === "summary" && <SummaryTab index={index} onOpenComparison={openComparison} />}
          {tab === "evidence" && (
            <EvidenceTab index={index} selectedId={inspected?.id ?? null} onSelect={setInspected} />
          )}
          {tab === "matrix" && showMatrix && (
            <MatrixTab index={index} onOpenComparison={openComparison} onSelectDiff={setInspected} />
          )}
          {tab === "compare" && (
            <CompareView
              index={index}
              target={target}
              selectedId={inspected?.id ?? null}
              onInspect={setInspected}
            />
          )}
        </div>
        {inspected && (
          <InspectorDrawer
            diff={inspected}
            index={index}
            onClose={() => setInspected(null)}
            onShowInCompare={tab === "compare" ? undefined : showInCompare}
          />
        )}
      </div>
    </div>
  );
}
