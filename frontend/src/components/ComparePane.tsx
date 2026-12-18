import { useCallback, useState } from "react";
import type { ReactNode } from "react";
import type { BoxIndex, Column, CompareLayout, Row, RowGeometry } from "../lib/layout";
import { PANE_PAD, ROW_LABEL_H, pageSize } from "../lib/layout";
import type { DocumentInfo, Difference } from "../types/diff";
import DiffBoxes from "./DiffBoxes";
import type { FlashState } from "./DiffBoxes";
import PagePlaceholder from "./PagePlaceholder";
import PdfPageCanvas from "./PdfPageCanvas";

export interface FlashRow {
  row: number;
  n: number;
}

interface Props {
  paneIndex: number;
  column: Column;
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

function cellLabel(row: Row, col: number): string {
  const p = row.cells[col];
  const kind = row.kinds[col];
  if (p == null) return "";
  if (kind === "base" || kind === null) return `Page ${p + 1}`;
  const sim = row.similarity[col];
  const simTxt = kind === "modified" && sim != null ? ` ${Math.round(sim * 100)}%` : "";
  return `Page ${p + 1} · ${kind}${simTxt}`;
}

/** One scrollable document column of the side-by-side Compare View. */
export default function ComparePane({
  paneIndex,
  column,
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
  const ref = useCallback(
    (el: HTMLDivElement | null) => {
      registerPane(el);
      setRoot(el);
    },
    [registerPane],
  );
  const doc = docs.get(column.docId);
  const contentW = layout.columnMaxW[paneIndex] * zoom + PANE_PAD * 2;

  return (
    <section className={`pane pane-${column.side}`} aria-label={`${column.side} document ${doc?.filename ?? column.docId}`}>
      <div className="pane-header">{header}</div>
      <div
        ref={ref}
        className={`pane-scroll${panReady ? " pan-ready" : ""}${panning ? " panning" : ""}`}
        tabIndex={0}
        data-pane={paneIndex}
      >
        <div className="pane-content" style={{ height: geometry.total, minWidth: contentW }}>
          {layout.rows.map((row, ri) => {
            const page = row.cells[paneIndex];
            const rowH = Math.ceil(row.maxH * zoom);
            const kind = row.kinds[paneIndex];
            const isFlashRow = flashRow?.row === ri;
            let body: ReactNode;
            if (page == null) {
              const baselineHas = row.cells[0] != null;
              const otherHas = row.cells.some((c, i) => i !== paneIndex && c != null);
              const title =
                column.side === "baseline"
                  ? "Page inserted"
                  : baselineHas
                    ? "Page deleted"
                    : "No corresponding page";
              const subtitle =
                column.side === "baseline"
                  ? "Exists only in the candidate"
                  : baselineHas
                    ? "Exists only in the baseline"
                    : otherHas
                      ? "Inserted in another candidate"
                      : undefined;
              body = (
                <PagePlaceholder
                  width={row.maxW * zoom}
                  height={rowH}
                  title={title}
                  subtitle={subtitle}
                  tone={column.side === "baseline" ? "inserted" : baselineHas ? "deleted" : "neutral"}
                />
              );
            } else {
              const size = pageSize(doc, page);
              body = (
                <div
                  className={`page-frame${kind === "inserted" ? " frame-inserted" : ""}${kind === "modified" ? " frame-modified" : ""}`}
                  style={{ width: size.w * zoom, height: size.h * zoom }}
                >
                  <PdfPageCanvas
                    jobId={jobId}
                    docId={column.docId}
                    pageIndex={page}
                    widthPt={size.w}
                    heightPt={size.h}
                    zoom={zoom}
                    root={root}
                  />
                  <DiffBoxes
                    boxes={boxes.get(`${paneIndex}:${page}`)}
                    zoom={zoom}
                    selectedId={selectedId}
                    flash={flash}
                    onSelect={onSelect}
                  />
                  {isFlashRow && <div key={`flash-${flashRow?.n ?? 0}`} className="frame-flash" aria-hidden="true" />}
                </div>
              );
            }
            return (
              <div
                key={row.key}
                className="cmp-row"
                data-row={ri}
                style={{ top: geometry.tops[ri], height: geometry.heights[ri] }}
              >
                <div className={`row-label kind-${kind ?? "none"}`} style={{ height: ROW_LABEL_H }}>
                  {cellLabel(row, paneIndex)}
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
