import { useEffect, useRef, useState } from "react";
import type { CSSProperties } from "react";
import { documentUrl } from "../api/client";
import { getPassword, markPasswordNeeded, usePasswordVersion } from "../lib/passwords";
import { isCancelError, isPasswordError, loadPdf } from "../lib/pdf";
import type { PdfPage, PdfRenderTask } from "../lib/pdf";

interface Props {
  jobId: string;
  docId: string;
  /** 0-based page index. */
  pageIndex: number;
  widthPt: number;
  heightPt: number;
  zoom: number;
  /** Scroll container used as IntersectionObserver root (null = viewport). */
  root: Element | null;
  className?: string;
  style?: CSSProperties;
}

const MAX_CANVAS_PIXELS = 16_777_216;
const RERENDER_DEBOUNCE_MS = 160;
/** Start rendering when the page comes this close to the viewport. */
const RENDER_MARGIN = "800px 400px";
/**
 * Free the bitmap once the page is this far away (hysteresis: larger than
 * RENDER_MARGIN so small scrolls do not thrash render/free cycles).
 */
const RELEASE_MARGIN = "3000px 1500px";

/** Drop a canvas' backing store (the only reliable way to free its memory). */
function clearCanvas(canvas: HTMLCanvasElement | null): void {
  if (!canvas) return;
  canvas.width = 0;
  canvas.height = 0;
}

type RenderState = "idle" | "loading" | "done" | "error" | "locked";

/**
 * Lazily renders one PDF page into a canvas at devicePixelRatio when it scrolls
 * near the viewport; re-renders (debounced) when the zoom changes. Until the
 * sharp render lands, the previous bitmap is CSS-scaled to the new size.
 */
export default function PdfPageCanvas({
  jobId,
  docId,
  pageIndex,
  widthPt,
  heightPt,
  zoom,
  root,
  className,
  style,
}: Props) {
  usePasswordVersion();
  const password = getPassword(jobId, docId) ?? null;
  const url = documentUrl(jobId, docId);
  const holderRef = useRef<HTMLDivElement>(null);
  const canvasRef = useRef<HTMLCanvasElement>(null);
  const renderedKey = useRef("");
  const pageRef = useRef<PdfPage | null>(null);
  const [visible, setVisible] = useState(false);
  const [near, setNear] = useState(false);
  const [state, setState] = useState<RenderState>("idle");
  const [error, setError] = useState("");
  const docKey = `${url}|${password ?? ""}|${pageIndex}`;

  // Two observers: one triggers rendering near the viewport, a wider one
  // releases the bitmap (and pdf.js page resources) once the page is far away.
  useEffect(() => {
    const el = holderRef.current;
    if (!el) return;
    if (typeof IntersectionObserver === "undefined") {
      setVisible(true);
      setNear(true);
      return;
    }
    const io = new IntersectionObserver(
      (entries) => {
        for (const e of entries) setVisible(e.isIntersecting);
      },
      { root, rootMargin: RENDER_MARGIN },
    );
    const far = new IntersectionObserver(
      (entries) => {
        for (const e of entries) setNear(e.isIntersecting);
      },
      { root, rootMargin: RELEASE_MARGIN },
    );
    io.observe(el);
    far.observe(el);
    return () => {
      io.disconnect();
      far.disconnect();
    };
  }, [root]);

  // Release memory when the page scrolls far out of view.
  useEffect(() => {
    if (near || !renderedKey.current) return;
    clearCanvas(canvasRef.current);
    renderedKey.current = "";
    pageRef.current?.cleanup();
    pageRef.current = null;
    setState("idle");
  }, [near]);

  // A different document/page (e.g. another comparison in Overlay mode) must
  // never show the previous bitmap while loading or after a failure.
  useEffect(() => {
    if (renderedKey.current && !renderedKey.current.startsWith(`${docKey}|`)) {
      clearCanvas(canvasRef.current);
      renderedKey.current = "";
      setState("idle");
    }
  }, [docKey]);

  // Free everything on unmount.
  useEffect(
    () => () => {
      clearCanvas(canvasRef.current);
      renderedKey.current = "";
      pageRef.current?.cleanup();
      pageRef.current = null;
    },
    [],
  );

  useEffect(() => {
    if (!visible) return;
    const key = `${docKey}|${zoom}`;
    if (renderedKey.current === key) return;
    let cancelled = false;
    let task: PdfRenderTask | null = null;
    const hadRender = renderedKey.current.startsWith(`${docKey}|`);
    if (!hadRender && renderedKey.current) {
      clearCanvas(canvasRef.current);
      renderedKey.current = "";
    }
    const timer = window.setTimeout(
      () => {
        void (async () => {
          try {
            if (!hadRender) setState("loading");
            const doc = await loadPdf(url, password);
            if (cancelled) return;
            if (pageIndex < 0 || pageIndex >= doc.numPages) {
              throw new Error(`Page ${pageIndex + 1} does not exist (document has ${doc.numPages})`);
            }
            const page = await doc.getPage(pageIndex + 1);
            if (cancelled) return;
            pageRef.current = page;
            const dpr = window.devicePixelRatio || 1;
            const base = page.getViewport({ scale: 1 });
            let scale = zoom * dpr;
            const px = base.width * base.height * scale * scale;
            if (px > MAX_CANVAS_PIXELS) scale *= Math.sqrt(MAX_CANVAS_PIXELS / px);
            const viewport = page.getViewport({ scale });
            const off = document.createElement("canvas");
            off.width = Math.max(1, Math.floor(viewport.width));
            off.height = Math.max(1, Math.floor(viewport.height));
            const ctx = off.getContext("2d", { alpha: false });
            if (!ctx) throw new Error("Canvas 2D context unavailable");
            task = page.render({ canvasContext: ctx, viewport });
            await task.promise;
            if (cancelled) return;
            const canvas = canvasRef.current;
            if (!canvas) return;
            canvas.width = off.width;
            canvas.height = off.height;
            canvas.getContext("2d")?.drawImage(off, 0, 0);
            clearCanvas(off);
            renderedKey.current = key;
            setState("done");
            setError("");
          } catch (err) {
            if (cancelled || isCancelError(err)) return;
            // Never leave a stale bitmap (possibly of another document) under the message.
            clearCanvas(canvasRef.current);
            renderedKey.current = "";
            if (isPasswordError(err)) {
              markPasswordNeeded(jobId, docId);
              setState("locked");
              return;
            }
            setError(err instanceof Error ? err.message : String(err));
            setState("error");
          }
        })();
      },
      hadRender ? RERENDER_DEBOUNCE_MS : 0,
    );
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      if (task) task.cancel();
    };
  }, [visible, docKey, url, password, pageIndex, zoom, jobId, docId]);

  return (
    <div
      ref={holderRef}
      className={`pdf-page ${className ?? ""}`}
      style={{ width: widthPt * zoom, height: heightPt * zoom, ...style }}
    >
      <canvas
        ref={canvasRef}
        className="pdf-canvas"
        style={{
          width: "100%",
          height: "100%",
          visibility:
            state === "done" || renderedKey.current.startsWith(`${docKey}|`) ? "visible" : "hidden",
        }}
        aria-label={`Page ${pageIndex + 1}`}
        role="img"
      />
      {state === "loading" && !renderedKey.current && <div className="page-status page-loading">Rendering…</div>}
      {state === "locked" && <div className="page-status page-error">Password required</div>}
      {state === "error" && (
        <div className="page-status page-error" title={error}>
          Render failed: {error}
        </div>
      )}
    </div>
  );
}
