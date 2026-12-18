import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useSyncViewport } from "../hooks/useSyncViewport";
import { isEditableTarget } from "../lib/format";
import {
  PANE_PAD,
  ROW_GAP,
  ROW_LABEL_H,
  buildBoxIndex,
  buildLayout,
  columnBox,
  placeDiff,
  rowGeometry,
} from "../lib/layout";
import type { DiffPlacement } from "../lib/layout";
import type { ReportIndex } from "../lib/report";
import type { ComparisonResult, Difference } from "../types/diff";
import type { FlashRow } from "./ComparePane";
import ComparePane from "./ComparePane";
import CompareToolbar, { MULTI } from "./CompareToolbar";
import type { ViewMode } from "./CompareToolbar";
import type { FlashState } from "./DiffBoxes";
import DiffSidebar from "./DiffSidebar";
import type { SidebarFilters } from "./DiffSidebar";
import HeatmapPane from "./HeatmapPane";
import OverlayPane from "./OverlayPane";
import PasswordBanner from "./PasswordBanner";
import type { CompareTarget } from "./ResultsScreen";

interface Props {
  index: ReportIndex;
  target: CompareTarget | null;
  selectedId: string | null;
  onInspect: (d: Difference) => void;
}

const EMPTY_FILTERS = (): SidebarFilters => ({ categories: new Set(), severities: new Set(), query: "" });

function defaultSelection(index: ReportIndex): string {
  if (index.report.mode === "baseline" && index.baselineComparisons.length > 1) return MULTI;
  return (index.full[0] ?? index.report.comparisons[0])?.comparison_id ?? "";
}

function matchesQuery(d: Difference, q: string): boolean {
  if (!q) return true;
  const hay = `${d.title}\n${d.description}\n${d.analyzer}\n${d.id}\n${d.baseline_location?.path ?? ""}\n${
    d.candidate_location?.path ?? ""
  }\n${typeof d.evidence.before === "string" ? d.evidence.before.slice(0, 300) : ""}\n${
    typeof d.evidence.after === "string" ? d.evidence.after.slice(0, 300) : ""
  }`.toLowerCase();
  return hay.includes(q);
}

export default function CompareView({ index, target, selectedId, onInspect }: Props) {
  const { report, docs } = index;
  const jobId = report.job_id;
  const [selection, setSelection] = useState<string>(() => defaultSelection(index));
  const [mode, setMode] = useState<ViewMode>("side");
  const [opacity, setOpacity] = useState(0.5);
  const [blend, setBlend] = useState(false);
  const [sidebarOpen, setSidebarOpen] = useState(true);
  const [filters, setFilters] = useState<SidebarFilters>(EMPTY_FILTERS);
  const [flash, setFlash] = useState<FlashState | null>(null);
  const [flashRow, setFlashRow] = useState<FlashRow | null>(null);
  const [pendingNav, setPendingNav] = useState<string | null>(null);
  const flashSeq = useRef(0);
  const lastNonce = useRef(0);
  const sync = useSyncViewport(1);

  const isMulti = selection === MULTI;

  const comps: ComparisonResult[] = useMemo(() => {
    if (selection === MULTI) return index.baselineComparisons;
    const c = index.comparisons.get(selection);
    return c ? [c] : [];
  }, [selection, index]);

  const baselineId = comps[0]?.baseline_id ?? report.baseline_id;
  const layout = useMemo(() => buildLayout(baselineId, comps, docs), [baselineId, comps, docs]);
  const allDiffs = useMemo(() => comps.flatMap((c) => c.differences), [comps]);

  const filtered = useMemo(() => {
    const q = filters.query.trim().toLowerCase();
    return allDiffs.filter(
      (d) =>
        (filters.categories.size === 0 || filters.categories.has(d.category)) &&
        (filters.severities.size === 0 || filters.severities.has(d.severity)) &&
        matchesQuery(d, q),
    );
  }, [allDiffs, filters]);

  const boxIndex = useMemo(() => buildBoxIndex(layout, filtered), [layout, filtered]);
  const placements = useMemo(() => {
    const m = new Map<string, DiffPlacement | null>();
    for (const d of allDiffs) m.set(d.id, placeDiff(layout, d));
    return m;
  }, [layout, allDiffs]);
  const geometry = useMemo(() => rowGeometry(layout.rows, sync.zoom), [layout.rows, sync.zoom]);

  /** Navigation order: document-level first, then by row and vertical position. */
  const navList = useMemo(() => {
    const withKey = filtered.map((d) => {
      const p = placements.get(d.id);
      return { d, row: p ? p.row : -1, y: p?.bbox?.y0 ?? -1, x: p?.bbox?.x0 ?? -1 };
    });
    withKey.sort((a, b) => a.row - b.row || a.y - b.y || a.x - b.x);
    return withKey.map((w) => w.d);
  }, [filtered, placements]);

  const paneMaxW = useMemo(() => {
    if (mode === "side") return layout.columnMaxW;
    if (mode === "overlay") return [layout.rows.reduce((m, r) => Math.max(m, r.maxW), 0) || 612];
    return [layout.columnMaxW[0]];
  }, [mode, layout]);

  const fit = useCallback(
    (kind: "width" | "page") => {
      const els = sync.paneElements();
      if (els.length === 0) return;
      let z = Number.POSITIVE_INFINITY;
      els.forEach((el, i) => {
        const w = paneMaxW[i] ?? paneMaxW[0];
        const avail = el.clientWidth - PANE_PAD * 2 - 2;
        if (w > 0 && avail > 0) z = Math.min(z, avail / w);
      });
      if (kind === "page") {
        const maxH = layout.rows.reduce((m, r) => Math.max(m, r.maxH), 0) || 792;
        const availH = els[0].clientHeight - ROW_LABEL_H - ROW_GAP - PANE_PAD * 2;
        if (availH > 0) z = Math.min(z, availH / maxH);
      }
      if (Number.isFinite(z) && z > 0) sync.setZoom(z);
    },
    [sync, paneMaxW, layout.rows],
  );

  // Fit width on first show and whenever the pane arrangement changes.
  const fitRef = useRef(fit);
  fitRef.current = fit;
  useLayoutEffect(() => {
    fitRef.current("width");
  }, [mode, selection, sidebarOpen]);

  const scrollToPlacement = useCallback(
    (p: DiffPlacement) => {
      const z = sync.zoom;
      const rowTop = (geometry.tops[p.row] ?? 0) + ROW_LABEL_H;
      sync.paneElements().forEach((el, i) => {
        // Side-by-side: pane i shows column i; centre that column's own box
        // (candidate pages can be rotated or differently sized).
        const box = mode === "side" ? columnBox(layout, p, i) : p.bbox;
        const top = box
          ? rowTop + ((box.y0 + box.y1) / 2) * z - el.clientHeight / 2
          : rowTop - ROW_LABEL_H - 8;
        const frame = el.querySelector<HTMLElement>(`[data-row="${p.row}"] .page-frame, [data-row="${p.row}"] .page-placeholder`);
        const fx = frame ? frame.offsetLeft : PANE_PAD;
        const left = box ? fx + ((box.x0 + box.x1) / 2) * z - el.clientWidth / 2 : 0;
        sync.scrollPane(el, top, left);
      });
    },
    [sync, geometry, mode, layout],
  );

  const navigate = useCallback(
    (d: Difference) => {
      onInspect(d);
      flashSeq.current += 1;
      const n = flashSeq.current;
      setFlash({ id: d.id, n });
      const p = placements.get(d.id) ?? null;
      setFlashRow(p && !p.bbox ? { row: p.row, n } : null);
      if (p) scrollToPlacement(p);
    },
    [onInspect, placements, scrollToPlacement],
  );

  // External navigation requests (from Summary / Evidence / Matrix / Inspector).
  useEffect(() => {
    if (!target || target.nonce === lastNonce.current) return;
    lastNonce.current = target.nonce;
    const comp = index.comparisons.get(target.comparisonId);
    if (!comp) return;
    const coveredByMulti =
      selection === MULTI && mode === "side" && index.baselineComparisons.some((c) => c.comparison_id === comp.comparison_id);
    if (!coveredByMulti) setSelection(comp.comparison_id);
    if (target.diffId) {
      setFilters(EMPTY_FILTERS());
      setPendingNav(target.diffId);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [target]);

  useEffect(() => {
    if (!pendingNav) return;
    const d = index.diffById.get(pendingNav);
    if (!d) {
      setPendingNav(null);
      return;
    }
    if (!comps.some((c) => c.comparison_id === d.comparison_id)) return;
    const raf = requestAnimationFrame(() => {
      navigate(d);
      setPendingNav(null);
    });
    return () => cancelAnimationFrame(raf);
  }, [pendingNav, comps, navigate, index, sync.zoom]);

  // Keep the selected sidebar item visible.
  useEffect(() => {
    if (!selectedId) return;
    const el = document.querySelector<HTMLElement>(`.sidebar [data-diff="${CSS.escape(selectedId)}"]`);
    el?.scrollIntoView({ block: "nearest" });
  }, [selectedId]);

  const changeMode = useCallback(
    (m: ViewMode) => {
      if (m !== "side" && selection === MULTI) {
        const first = index.baselineComparisons[0];
        if (first) setSelection(first.comparison_id);
      }
      setMode(m);
    },
    [selection, index],
  );

  const currentIdx = navList.findIndex((d) => d.id === selectedId);
  const step = useCallback(
    (delta: 1 | -1) => {
      if (navList.length === 0) return;
      const i = navList.findIndex((d) => d.id === selectedId);
      const j = i < 0 ? (delta > 0 ? 0 : navList.length - 1) : (i + delta + navList.length) % navList.length;
      navigate(navList[j]);
    },
    [navList, selectedId, navigate],
  );

  // Keyboard shortcuts.
  const keyHandler = useRef<(e: KeyboardEvent) => void>(() => undefined);
  keyHandler.current = (e: KeyboardEvent) => {
    if (e.ctrlKey || e.metaKey || e.altKey || isEditableTarget(e.target)) return;
    switch (e.key) {
      case "n":
      case "j":
        step(1);
        break;
      case "p":
      case "k":
        step(-1);
        break;
      case "+":
      case "=":
        sync.zoomIn();
        break;
      case "-":
      case "_":
        sync.zoomOut();
        break;
      case "1":
        changeMode("side");
        break;
      case "2":
        changeMode("overlay");
        break;
      case "3":
        changeMode("heatmap");
        break;
      case "w":
        fit("width");
        break;
      case "f":
        fit("page");
        break;
      case "l":
        sync.setLocked(!sync.locked);
        break;
      case "h":
        sync.setHandTool(!sync.handTool);
        break;
      default:
        return;
    }
    e.preventDefault();
  };
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => keyHandler.current(e);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const rowLabel = useCallback(
    (ri: number) => {
      const r = layout.rows[ri];
      if (!r) return "";
      const b = r.cells[0];
      if (b != null) {
        if (isMulti) return `Baseline page ${b + 1}`;
        const c = r.cells[1];
        return c != null ? `Page ${b + 1} ↔ ${c + 1}` : `Page ${b + 1} (deleted)`;
      }
      const parts = r.cells
        .map((c, i) => (i > 0 && c != null ? (isMulti ? `${index.docName(layout.columns[i].docId)} p.${c + 1}` : `p.${c + 1}`) : null))
        .filter((x): x is string => x !== null);
      return `Inserted: ${parts.join(", ")}`;
    },
    [layout, isMulti, index],
  );

  const comparisonTag = useCallback(
    (d: Difference) => {
      if (!isMulti) return null;
      const c = index.comparisons.get(d.comparison_id);
      return c ? index.docName(c.candidate_id) : null;
    },
    [isMulti, index],
  );

  if (report.comparisons.length === 0) {
    return <p className="muted">This job has no comparisons to display.</p>;
  }

  const comp0 = comps[0];
  const paneHeader = (i: number) => {
    const col = layout.columns[i];
    const doc = docs.get(col.docId);
    const comp = col.comparisonId ? index.comparisons.get(col.comparisonId) : undefined;
    return (
      <>
        <span className={`role-tag role-${col.side}`}>{col.side === "baseline" ? "Baseline" : "Candidate"}</span>
        <span className="pane-name" title={doc?.filename}>
          {doc?.filename ?? col.docId}
        </span>
        {comp && (
          <span className="pane-sim" title="Overall similarity to baseline">
            {comp.similarity.toFixed(1)}%
          </span>
        )}
      </>
    );
  };

  const singleHeader =
    comp0 &&
    (mode === "overlay" ? (
      <>
        <span className="role-tag role-baseline">Bottom</span>
        <span className="pane-name">{index.docName(comp0.baseline_id)}</span>
        <span className="role-tag role-candidate">Top</span>
        <span className="pane-name">{index.docName(comp0.candidate_id)}</span>
      </>
    ) : (
      <>
        <span className="role-tag role-heat">Heatmap</span>
        <span className="pane-name">{index.comparisonLabel(comp0)}</span>
        {comp0.page_visuals.length === 0 && <span className="muted small">no visual analysis available</span>}
      </>
    ));

  return (
    <div className="compare-view">
      <CompareToolbar
        index={index}
        selection={selection}
        onSelection={(id) => {
          setSelection(id);
          if (id === MULTI) setMode("side");
        }}
        mode={mode}
        onMode={changeMode}
        zoom={sync.zoom}
        onZoomIn={sync.zoomIn}
        onZoomOut={sync.zoomOut}
        onFitWidth={() => fit("width")}
        onFitPage={() => fit("page")}
        locked={sync.locked}
        onLocked={sync.setLocked}
        handTool={sync.handTool}
        onHandTool={sync.setHandTool}
        opacity={opacity}
        onOpacity={setOpacity}
        blend={blend}
        onBlend={setBlend}
        onPrev={() => step(-1)}
        onNext={() => step(1)}
        navPosition={`${currentIdx >= 0 ? currentIdx + 1 : "–"} / ${navList.length}`}
        sidebarOpen={sidebarOpen}
        onToggleSidebar={() => setSidebarOpen((s) => !s)}
      />
      <PasswordBanner index={index} />
      <div className="compare-body">
        {sidebarOpen && (
          <DiffSidebar
            allDiffs={allDiffs}
            diffs={navList}
            placements={placements}
            rowLabel={rowLabel}
            filters={filters}
            onFilters={setFilters}
            selectedId={selectedId}
            onSelect={navigate}
            comparisonTag={isMulti ? comparisonTag : undefined}
          />
        )}
        <div className={`panes panes-${mode === "side" ? layout.columns.length : 1}`}>
          {comps.length === 0 && <p className="muted pane-empty">Select a comparison.</p>}
          {comps.length > 0 &&
            mode === "side" &&
            layout.columns.map((col, i) => (
              <ComparePane
                key={col.key}
                paneIndex={i}
                column={col}
                layout={layout}
                geometry={geometry}
                zoom={sync.zoom}
                jobId={jobId}
                docs={docs}
                boxes={boxIndex}
                selectedId={selectedId}
                flash={flash}
                flashRow={flashRow}
                onSelect={navigate}
                registerPane={sync.registerPane(i)}
                header={paneHeader(i)}
                panReady={sync.panReady}
                panning={sync.panning}
              />
            ))}
          {comp0 && mode === "overlay" && (
            <OverlayPane
              layout={layout}
              geometry={geometry}
              zoom={sync.zoom}
              jobId={jobId}
              docs={docs}
              boxes={boxIndex}
              opacity={opacity}
              blend={blend}
              selectedId={selectedId}
              flash={flash}
              flashRow={flashRow}
              onSelect={navigate}
              registerPane={sync.registerPane(0)}
              header={singleHeader}
              panReady={sync.panReady}
              panning={sync.panning}
            />
          )}
          {comp0 && mode === "heatmap" && (
            <HeatmapPane
              comparison={comp0}
              layout={layout}
              geometry={geometry}
              zoom={sync.zoom}
              jobId={jobId}
              docs={docs}
              boxes={boxIndex}
              selectedId={selectedId}
              flash={flash}
              flashRow={flashRow}
              onSelect={navigate}
              registerPane={sync.registerPane(0)}
              header={singleHeader}
              panReady={sync.panReady}
              panning={sync.panning}
            />
          )}
        </div>
      </div>
      <div className="cmp-legend small" aria-label="Legend and shortcuts">
        <span className="lg lg-added">Added</span>
        <span className="lg lg-removed">Removed</span>
        <span className="lg lg-modified">Modified</span>
        <span className="lg lg-moved">Moved</span>
        <span className="lg lg-anomaly">Anomaly</span>
        <span className="tb-spacer" />
        <span className="muted">
          <kbd>n</kbd>/<kbd>p</kbd> next/prev · <kbd>+</kbd>/<kbd>−</kbd> zoom · <kbd>1</kbd>/<kbd>2</kbd>/<kbd>3</kbd> mode ·{" "}
          <kbd>w</kbd> fit width · <kbd>f</kbd> fit page · <kbd>l</kbd> lock · <kbd>h</kbd>/<kbd>Space</kbd> pan · Ctrl+wheel zoom
        </span>
      </div>
    </div>
  );
}
