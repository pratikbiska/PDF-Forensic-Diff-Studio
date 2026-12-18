import { useCallback, useState } from "react";
import type { ReactNode } from "react";
import type { BoxIndex, CompareLayout, RowGeometry } from "../lib/layout";
import { PANE_PAD, ROW_LABEL_H, pageSize } from "../lib/layout";
import type { Difference, DocumentInfo } from "../types/diff";
import DiffBoxes from "./DiffBoxes";
import type { FlashState } from "./DiffBoxes";
import type { FlashRow } from "./ComparePane";
import PdfPageCanvas from "./PdfPageCanvas";

interface Props {
  layout: CompareLayout;
  geometry: RowGeometry;
  zoom: number;
  jobId: string;
  docs: Map<string, DocumentInfo>;
  boxes: BoxIndex;
  opacity: number;
  blend: boolean;
  selectedId: string | null;
  flash: FlashState | null;
  flashRow: FlashRow | null;
  onSelect: (d: Difference) => void;
  registerPane: (el: HTMLDivElement | null) => void;
  header: ReactNode;
  panReady: boolean;
  panning: boolean;
}

/** Onion-skin view: candidate page stacked over the aligned baseline page. */
export default function OverlayPane({
  layout,
  geometry,
  zoom,
  jobId,
  docs,
  boxes,
  opacity,
  blend,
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
  const ref = useCallback(
    (el: HTMLDivElement | null) => {
      registerPane(el);
      setRoot(el);
    },
    [registerPane],
  );
  const baseCol = layout.columns[0];
  const candCol = layout.columns[1];
  const baseDoc = docs.get(baseCol.docId);
  const candDoc = candCol ? docs.get(candCol.docId) : undefined;
  const maxW = layout.rows.reduce((m, r) => Math.max(m, r.maxW), 0) || 612;

  return (
    <section className="pane pane-overlay" aria-label="Overlay view">
      <div className="pane-header">{header}</div>
      <div ref={ref} className={`pane-scroll${panReady ? " pan-ready" : ""}${panning ? " panning" : ""}`} tabIndex={0}>
        <div className="pane-content" style={{ height: geometry.total, minWidth: maxW * zoom + PANE_PAD * 2 }}>
          {layout.rows.map((row, ri) => {
            const bp = row.cells[0];
            const cp = row.cells[1] ?? null;
            const bs = pageSize(baseDoc, bp);
            const cs = pageSize(candDoc, cp);
            const isFlash = flashRow?.row === ri;
            const label =
              bp != null && cp != null
                ? `Baseline p.${bp + 1} ⟷ Candidate p.${cp + 1} · ${row.kinds[1] ?? ""}`
                : bp != null
                  ? `Baseline p.${bp + 1} · deleted in candidate`
                  : `Candidate p.${(cp ?? 0) + 1} · inserted`;
            return (
              <div key={row.key} className="cmp-row" data-row={ri} style={{ top: geometry.tops[ri], height: geometry.heights[ri] }}>
                <div className={`row-label kind-${row.kinds[1] ?? "none"}`} style={{ height: ROW_LABEL_H }}>
                  {label}
                </div>
                <div className="row-body">
                  <div
                    className="page-frame overlay-frame"
                    style={{ width: row.maxW * zoom, height: row.maxH * zoom }}
                  >
                    {bp != null && (
                      <PdfPageCanvas
                        key={`b:${baseCol.docId}:${bp}`}
                        jobId={jobId}
                        docId={baseCol.docId}
                        pageIndex={bp}
                        widthPt={bs.w}
                        heightPt={bs.h}
                        zoom={zoom}
                        root={root}
                        className="overlay-layer overlay-base"
                      />
                    )}
                    {cp != null && candCol && (
                      <PdfPageCanvas
                        key={`c:${candCol.docId}:${cp}`}
                        jobId={jobId}
                        docId={candCol.docId}
                        pageIndex={cp}
                        widthPt={cs.w}
                        heightPt={cs.h}
                        zoom={zoom}
                        root={root}
                        className="overlay-layer overlay-cand"
                        style={{
                          // A true difference image needs full opacity:
                          // (1-a)*base + a*|base-cand| is only |base-cand| at a=1.
                          opacity: bp == null || blend ? 1 : opacity,
                          mixBlendMode: blend && bp != null ? "difference" : "normal",
                        }}
                      />
                    )}
                    {bp == null && <div className="overlay-tag tag-inserted">Candidate only</div>}
                    {cp == null && <div className="overlay-tag tag-deleted">Baseline only</div>}
                    {bp != null && (
                      <DiffBoxes boxes={boxes.get(`0:${bp}`)} zoom={zoom} selectedId={selectedId} flash={flash} onSelect={onSelect} />
                    )}
                    {cp != null && (
                      <DiffBoxes boxes={boxes.get(`1:${cp}`)} zoom={zoom} selectedId={selectedId} flash={flash} onSelect={onSelect} />
                    )}
                    {isFlash && <div key={`flash-${flashRow?.n ?? 0}`} className="frame-flash" aria-hidden="true" />}
                  </div>
                </div>
              </div>
            );
          })}
        </div>
      </div>
    </section>
  );
}
