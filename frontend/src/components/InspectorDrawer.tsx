import { useEffect, useRef, useState } from "react";
import type { PointerEvent as ReactPointerEvent } from "react";
import { artifactUrl } from "../api/client";
import { copyText, formatBBox } from "../lib/format";
import type { ReportIndex } from "../lib/report";
import type { Difference, Location } from "../types/diff";
import Badge from "./Badge";
import ValueDiff from "./ValueDiff";

interface Props {
  diff: Difference;
  index: ReportIndex;
  onClose: () => void;
  onShowInCompare?: (d: Difference) => void;
}

const MIN_W = 320;
const MAX_W = 960;

function LocationRow({ label, docName, loc }: { label: string; docName: string; loc: Location | null | undefined }) {
  return (
    <div className="loc-row">
      <span className="loc-label">{label}</span>
      <span className="loc-doc" title={docName}>
        {docName}
      </span>
      {loc ? (
        <span className="loc-val mono">
          {loc.page != null ? `page ${loc.page}` : "document"}
          {loc.bbox ? ` · ${formatBBox(loc.bbox)} pt` : ""}
          {loc.path ? ` · ${loc.path}` : ""}
        </span>
      ) : (
        <span className="loc-val muted">not present</span>
      )}
    </div>
  );
}

export default function InspectorDrawer({ diff, index, onClose, onShowInCompare }: Props) {
  const [width, setWidth] = useState(() => {
    const saved = Number(window.localStorage.getItem("inspector-width"));
    return Number.isFinite(saved) && saved >= MIN_W ? Math.min(saved, MAX_W) : 440;
  });
  const [copied, setCopied] = useState(false);
  const drag = useRef<{ x: number; w: number } | null>(null);
  const closeRef = useRef<HTMLButtonElement>(null);
  const comp = index.comparisons.get(diff.comparison_id);
  const jobId = index.report.job_id;

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  useEffect(() => {
    setCopied(false);
  }, [diff.id]);

  useEffect(() => {
    window.localStorage.setItem("inspector-width", String(Math.round(width)));
  }, [width]);

  const onDragStart = (e: ReactPointerEvent<HTMLDivElement>) => {
    e.preventDefault();
    e.currentTarget.setPointerCapture(e.pointerId);
    drag.current = { x: e.clientX, w: width };
  };
  const onDragMove = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (!drag.current) return;
    const next = drag.current.w + (drag.current.x - e.clientX);
    setWidth(Math.max(MIN_W, Math.min(MAX_W, next, window.innerWidth - 200)));
  };
  const onDragEnd = (e: ReactPointerEvent<HTMLDivElement>) => {
    drag.current = null;
    try {
      e.currentTarget.releasePointerCapture(e.pointerId);
    } catch {
      /* ignore */
    }
  };

  const copy = async () => {
    if (await copyText(JSON.stringify(diff, null, 2))) {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1400);
    }
  };

  const ev = diff.evidence;
  const details = ev.details ?? {};
  const snaps: { name: string; label: string }[] = [];
  if (ev.snapshot_before) snaps.push({ name: ev.snapshot_before, label: "Before" });
  if (ev.snapshot_after) snaps.push({ name: ev.snapshot_after, label: "After" });
  if (ev.snapshot_diff) snaps.push({ name: ev.snapshot_diff, label: "Diff" });

  return (
    <aside className="inspector" style={{ width }} aria-label="Difference inspector">
      <div
        className="inspector-resize"
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize inspector"
        tabIndex={0}
        onPointerDown={onDragStart}
        onPointerMove={onDragMove}
        onPointerUp={onDragEnd}
        onPointerCancel={onDragEnd}
        onKeyDown={(e) => {
          if (e.key === "ArrowLeft") setWidth((w) => Math.min(MAX_W, w + 24));
          if (e.key === "ArrowRight") setWidth((w) => Math.max(MIN_W, w - 24));
        }}
      />
      <header className="inspector-head">
        <div className="inspector-badges">
          <Badge kind="severity" value={diff.severity} />
          <Badge kind="category" value={diff.category} />
          <Badge kind="change" value={diff.change_type} />
          {diff.confidence < 1 && (
            <span className="badge badge-muted" title="Analyzer confidence">
              {Math.round(diff.confidence * 100)}% conf.
            </span>
          )}
        </div>
        <button ref={closeRef} type="button" className="btn btn-ghost btn-icon" onClick={onClose} aria-label="Close inspector">
          ✕
        </button>
      </header>
      <div className="inspector-body">
        <h2 className="inspector-title">{diff.title}</h2>
        {diff.description && <p className="inspector-desc">{diff.description}</p>}
        <div className="inspector-meta small muted">
          <span className="mono">{diff.id}</span> · analyzer <span className="mono">{diff.analyzer}</span>
          {comp && <> · {index.comparisonLabel(comp)}</>}
        </div>

        <section className="insp-section">
          <h3>Location</h3>
          <LocationRow
            label="Baseline"
            docName={comp ? index.docName(comp.baseline_id) : "baseline"}
            loc={diff.baseline_location}
          />
          <LocationRow
            label="Candidate"
            docName={comp ? index.docName(comp.candidate_id) : "candidate"}
            loc={diff.candidate_location}
          />
          {onShowInCompare && (diff.baseline_location?.page != null || diff.candidate_location?.page != null) && (
            <button type="button" className="btn btn-sm" onClick={() => onShowInCompare(diff)}>
              Show in Compare View
            </button>
          )}
        </section>

        <section className="insp-section">
          <h3>Before / after</h3>
          <ValueDiff before={ev.before} after={ev.after} charDiff={details.char_diff} />
        </section>

        {snaps.length > 0 && (
          <section className="insp-section">
            <h3>Snapshots</h3>
            <div className={`insp-snaps insp-snaps-${snaps.length}`}>
              {snaps.map((s) => (
                <figure key={s.name} className="insp-snap">
                  <a href={artifactUrl(jobId, s.name)} target="_blank" rel="noreferrer" title="Open full size">
                    <img src={artifactUrl(jobId, s.name)} alt={`${s.label} snapshot`} loading="lazy" />
                  </a>
                  <figcaption>{s.label}</figcaption>
                </figure>
              ))}
            </div>
          </section>
        )}

        {diff.shared_with.length > 0 && (
          <section className="insp-section">
            <h3>Also present in</h3>
            <div className="chip-row">
              {diff.shared_with.map((id) => (
                <span key={id} className="chip">
                  {index.docName(id)}
                </span>
              ))}
            </div>
          </section>
        )}

        {Object.keys(details).length > 0 && (
          <details className="insp-section insp-details">
            <summary>Details ({Object.keys(details).length} fields)</summary>
            <pre className="json-pre">{JSON.stringify(details, null, 2)}</pre>
          </details>
        )}

        <div className="insp-actions">
          <button type="button" className="btn btn-sm" onClick={() => void copy()}>
            {copied ? "Copied ✓" : "Copy as JSON"}
          </button>
          <span className="muted small">signature {diff.signature}</span>
        </div>
      </div>
    </aside>
  );
}
