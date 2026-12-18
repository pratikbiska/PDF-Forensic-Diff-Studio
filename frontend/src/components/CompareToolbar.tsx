import type { ReportIndex } from "../lib/report";

export type ViewMode = "side" | "overlay" | "heatmap";
export const MULTI = "__multi__";

interface Props {
  index: ReportIndex;
  selection: string;
  onSelection: (id: string) => void;
  mode: ViewMode;
  onMode: (m: ViewMode) => void;
  zoom: number;
  onZoomIn: () => void;
  onZoomOut: () => void;
  onFitWidth: () => void;
  onFitPage: () => void;
  locked: boolean;
  onLocked: (v: boolean) => void;
  handTool: boolean;
  onHandTool: (v: boolean) => void;
  opacity: number;
  onOpacity: (v: number) => void;
  blend: boolean;
  onBlend: (v: boolean) => void;
  onPrev: () => void;
  onNext: () => void;
  navPosition: string;
  sidebarOpen: boolean;
  onToggleSidebar: () => void;
}

const MODES: { id: ViewMode; label: string; key: string }[] = [
  { id: "side", label: "Side by side", key: "1" },
  { id: "overlay", label: "Overlay", key: "2" },
  { id: "heatmap", label: "Heatmap", key: "3" },
];

export default function CompareToolbar(p: Props) {
  const { index } = p;
  const canMulti = index.baselineComparisons.length > 1;
  return (
    <div className="cmp-toolbar" role="toolbar" aria-label="Compare view controls">
      <button
        type="button"
        className={`btn btn-sm btn-icon${p.sidebarOpen ? " active" : ""}`}
        onClick={p.onToggleSidebar}
        aria-pressed={p.sidebarOpen}
        title="Toggle differences sidebar"
        aria-label="Toggle differences sidebar"
      >
        ☰
      </button>

      <label className="tb-group">
        <span className="sr-only">Comparison</span>
        <select className="input input-sm cmp-select" value={p.selection} onChange={(e) => p.onSelection(e.target.value)}>
          {canMulti && (
            <option value={MULTI} disabled={p.mode !== "side"}>
              Multi-pane: baseline + all {index.baselineComparisons.length} candidates
            </option>
          )}
          {index.report.comparisons.map((c) => (
            <option key={c.comparison_id} value={c.comparison_id}>
              {index.comparisonLabel(c)} — {c.similarity.toFixed(1)}%{c.detail_level === "lite" ? " (lite)" : ""}
            </option>
          ))}
        </select>
      </label>

      <div className="segmented segmented-sm" role="radiogroup" aria-label="View mode">
        {MODES.map((m) => (
          <button
            key={m.id}
            type="button"
            role="radio"
            aria-checked={p.mode === m.id}
            className={p.mode === m.id ? "active" : ""}
            onClick={() => p.onMode(m.id)}
            title={`${m.label} (${m.key})`}
          >
            {m.label}
          </button>
        ))}
      </div>

      {p.mode === "overlay" && (
        <div className="tb-group">
          <label
            className="tb-slider"
            title={p.blend ? "Difference blend uses full candidate opacity (identical pixels turn black)" : undefined}
          >
            <span className="small">Candidate opacity</span>
            <input
              type="range"
              min={0}
              max={1}
              step={0.01}
              value={p.blend ? 1 : p.opacity}
              disabled={p.blend}
              onChange={(e) => p.onOpacity(Number(e.target.value))}
              aria-valuetext={`${Math.round((p.blend ? 1 : p.opacity) * 100)}%`}
            />
            <span className="small mono tb-num">{Math.round((p.blend ? 1 : p.opacity) * 100)}%</span>
          </label>
          <label className="field-check small">
            <input type="checkbox" checked={p.blend} onChange={(e) => p.onBlend(e.target.checked)} />
            Difference blend
          </label>
        </div>
      )}

      <div className="tb-spacer" />

      <div className="tb-group" role="group" aria-label="Difference navigation">
        <button type="button" className="btn btn-sm" onClick={p.onPrev} title="Previous difference (p)">
          ‹ Prev
        </button>
        <span className="small mono tb-num" aria-live="polite">
          {p.navPosition}
        </span>
        <button type="button" className="btn btn-sm" onClick={p.onNext} title="Next difference (n)">
          Next ›
        </button>
      </div>

      <div className="tb-group" role="group" aria-label="Zoom">
        <button type="button" className="btn btn-sm btn-icon" onClick={p.onZoomOut} title="Zoom out (-)" aria-label="Zoom out">
          −
        </button>
        <span className="small mono tb-num" aria-live="polite">
          {Math.round(p.zoom * 100)}%
        </span>
        <button type="button" className="btn btn-sm btn-icon" onClick={p.onZoomIn} title="Zoom in (+)" aria-label="Zoom in">
          +
        </button>
        <button type="button" className="btn btn-sm" onClick={p.onFitWidth} title="Fit width (w)">
          Fit width
        </button>
        <button type="button" className="btn btn-sm" onClick={p.onFitPage} title="Fit page (f)">
          Fit page
        </button>
      </div>

      <div className="tb-group" role="group" aria-label="Viewport">
        <button
          type="button"
          className={`btn btn-sm${p.locked ? " active" : ""}`}
          aria-pressed={p.locked}
          onClick={() => p.onLocked(!p.locked)}
          title="Lock scrolling across panes (l)"
          disabled={p.mode !== "side"}
        >
          {p.locked ? "🔒 Locked" : "🔓 Unlocked"}
        </button>
        <button
          type="button"
          className={`btn btn-sm btn-icon${p.handTool ? " active" : ""}`}
          aria-pressed={p.handTool}
          onClick={() => p.onHandTool(!p.handTool)}
          title="Hand tool: drag to pan (h). Hold Space or use the middle mouse button anytime."
          aria-label="Hand tool"
        >
          ✋
        </button>
      </div>
    </div>
  );
}
