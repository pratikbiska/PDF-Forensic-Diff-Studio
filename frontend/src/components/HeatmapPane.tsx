import { useCallback, useMemo, useState } from "react";
import type { ReactNode } from "react";
import { artifactUrl } from "../api/client";
import type { BoxIndex, CompareLayout, RowGeometry } from "../lib/layout";
import { PANE_PAD, ROW_LABEL_H, pageSize } from "../lib/layout";
import type { ComparisonResult, Difference, DocumentInfo, PageVisual } from "../types/diff";
import DiffBoxes from "./DiffBoxes";
import type { FlashState } from "./DiffBoxes";
import type { FlashRow } from "./ComparePane";
import PagePlaceholder from "./PagePlaceholder";
import PdfPageCanvas from "./PdfPageCanvas";

interface Props {
  comparison: ComparisonResult;
  layout: CompareLayout;
  geometry: RowGeometry;
  zoom: number;
  jobId: string;
  docs: Map<string, DocumentInfo>;
  boxes: BoxIndex;
  selectedId: string | null;
  flash: FlashState | null;
  flashRow: FlashRow | null;
  onSelect: (d: Difference) => void;
  registerPane: (el: HTMLDivElement | null) => void;
  header: ReactNode;
  panReady: boolean;
  panning: boolean;
}

/** Pixel-difference heatmaps (backend artifacts) per aligned row, with visual region boxes. */
export default function HeatmapPane({
  comparison,
  layout,
  geometry,
  zoom,
  jobId,
  docs,
  boxes,
  selectedId,
  flash,
  flashRow,
  onSelect,
  registerPane,
  header,
  panReady,
  panning,
}: Props) {
  const [root, setRoot] = useState<HTMLDivElement | null>(null);
  const [broken, setBroken] = useState<Set<string>>(() => new Set());
  const ref = useCallback(
    (el: HTMLDivElement | null) => {
      registerPane(el);
      setRoot(el);
    },
    [registerPane],
  );
  const visuals = useMemo(() => {
    const m = new Map<string, PageVisual>();
    for (const pv of comparison.page_visuals) m.set(`${pv.baseline_page}:${pv.candidate_page}`, pv);
    return m;
  }, [comparison.page_visuals]);
  const baseCol = layout.columns[0];
  const baseDoc = docs.get(baseCol.docId);
  const contentW = layout.columnMaxW[0] * zoom + PANE_PAD * 2;

  const visualBoxes = (page: number) => boxes.get(`0:${page}`)?.filter((b) => b.diff.category === "visual");

  return (
    <section className="pane pane-heatmap" aria-label="Heatmap view">
      <div className="pane-header">{header}</div>
      <div ref={ref} className={`pane-scroll${panReady ? " pan-ready" : ""}${panning ? " panning" : ""}`} tabIndex={0}>
        <div className="pane-content" style={{ height: geometry.total, minWidth: contentW }}>
          {layout.rows.map((row, ri) => {
            const bp = row.cells[0];
            const cp = row.cells[1] ?? null;
            const isFlash = flashRow?.row === ri;
            let label: string;
            let body: ReactNode;
            if (bp == null || cp == null) {
              label = bp == null ? `Candidate p.${(cp ?? 0) + 1} · inserted` : `Baseline p.${bp + 1} · deleted`;
              body = (
                <PagePlaceholder
                  width={row.maxW * zoom}
                  height={row.maxH * zoom}
                  title={bp == null ? "Page inserted" : "Page deleted"}
                  subtitle="No pixel comparison for unpaired pages"
                  tone={bp == null ? "inserted" : "deleted"}
                />
              );
            } else {
              const pv = visuals.get(`${bp}:${cp}`);
              const size = pageSize(baseDoc, bp);
              const heat = pv?.heatmap && !broken.has(pv.heatmap) ? pv.heatmap : null;
              label = pv
                ? `p.${bp + 1} ⟷ p.${cp + 1} · SSIM ${pv.ssim.toFixed(4)} · ${(pv.pixel_diff_ratio * 100).toFixed(2)}% pixels · ${pv.diff_regions} region${pv.diff_regions === 1 ? "" : "s"}`
                : `p.${bp + 1} ⟷ p.${cp + 1}`;
              body = (
                <div
                  className="page-frame"
                  style={{ width: size.w * zoom, height: size.h * zoom }}
                >
                  {heat ? (
                    <img
                      className="heatmap-img"
                      src={artifactUrl(jobId, heat)}
                      alt={`Difference heatmap for baseline page ${bp + 1}`}
                      loading="lazy"
                      decoding="async"
                      draggable={false}
                      onError={() => setBroken((s) => new Set(s).add(heat))}
                    />
                  ) : (
                    <>
                      <PdfPageCanvas
                        key={`b:${baseCol.docId}:${bp}`}
                        jobId={jobId}
                        docId={baseCol.docId}
                        pageIndex={bp}
                        widthPt={size.w}
                        heightPt={size.h}
                        zoom={zoom}
                        root={root}
                        className="dimmed"
                      />
                      <div className="heatmap-msg">
                        {pv ? "No visual difference on this page" : "Page not visually compared"}
                      </div>
                    </>
                  )}
                  <DiffBoxes boxes={visualBoxes(bp)} zoom={zoom} selectedId={selectedId} flash={flash} onSelect={onSelect} />
                  {isFlash && <div key={`flash-${flashRow?.n ?? 0}`} className="frame-flash" aria-hidden="true" />}
                </div>
              );
            }
            return (
              <div key={row.key} className="cmp-row" data-row={ri} style={{ top: geometry.tops[ri], height: geometry.heights[ri] }}>
                <div className={`row-label kind-${row.kinds[1] ?? "none"}`} style={{ height: ROW_LABEL_H }}>
                  {label}
                </div>
                <div className="row-body">{body}</div>
              </div>
            );
          })}
        </div>
      </div>
    </section>
  );
}
