import type { PlacedBox } from "../lib/layout";
import type { Difference } from "../types/diff";

export interface FlashState {
  id: string;
  n: number;
}

interface Props {
  boxes: PlacedBox[] | undefined;
  zoom: number;
  selectedId: string | null;
  flash: FlashState | null;
  onSelect: (d: Difference) => void;
  /** Extra offset (px) when boxes sit inside a padded frame. */
  offsetX?: number;
  offsetY?: number;
}

const MIN_PX = 6;

function area(b: PlacedBox): number {
  return Math.abs(b.bbox.x1 - b.bbox.x0) * Math.abs(b.bbox.y1 - b.bbox.y0);
}

/** Clickable, color-coded difference rectangles positioned in page display space. */
export default function DiffBoxes({ boxes, zoom, selectedId, flash, onSelect, offsetX = 0, offsetY = 0 }: Props) {
  if (!boxes || boxes.length === 0) return null;
  // Paint largest boxes first so smaller ones stay on top and clickable
  // (a full-page box must never cover the precise boxes on the same page).
  const ordered = boxes
    .map((b, i) => ({ b, i, a: area(b) }))
    .sort((p, q) => q.a - p.a || p.i - q.i);
  return (
    <div className="diff-boxes">
      {ordered.map(({ b, i }, rank) => {
        const x0 = Math.min(b.bbox.x0, b.bbox.x1) * zoom;
        const y0 = Math.min(b.bbox.y0, b.bbox.y1) * zoom;
        let w = Math.abs(b.bbox.x1 - b.bbox.x0) * zoom;
        let h = Math.abs(b.bbox.y1 - b.bbox.y0) * zoom;
        let left = x0;
        let top = y0;
        if (w < MIN_PX) {
          left -= (MIN_PX - w) / 2;
          w = MIN_PX;
        }
        if (h < MIN_PX) {
          top -= (MIN_PX - h) / 2;
          h = MIN_PX;
        }
        const d = b.diff;
        const flashing = flash?.id === d.id;
        const cls = [
          "diff-box",
          `chg-${d.change_type}`,
          `side-${b.side}`,
          `sev-box-${d.severity}`,
          d.id === selectedId ? "selected" : "",
          flashing ? "flash" : "",
        ]
          .filter(Boolean)
          .join(" ");
        return (
          <button
            key={`${d.id}-${b.side}-${i}-${flashing ? flash?.n : 0}`}
            type="button"
            className={cls}
            style={{ left: left + offsetX, top: top + offsetY, width: w, height: h, zIndex: rank + 1 }}
            title={`${d.title} (${d.category}, ${d.change_type}, ${d.severity})`}
            aria-label={`${d.change_type} ${d.category}: ${d.title}`}
            onClick={(e) => {
              e.stopPropagation();
              onSelect(d);
            }}
          />
        );
      })}
    </div>
  );
}
