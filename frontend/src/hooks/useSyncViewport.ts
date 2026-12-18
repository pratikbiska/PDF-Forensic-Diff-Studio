import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { clamp, isEditableTarget } from "../lib/format";

export const MIN_ZOOM = 0.1;
export const MAX_ZOOM = 6;
const ZOOM_STEP = 1.2;

export interface ViewportState {
  zoom: number;
  scrollTop: number;
  scrollLeft: number;
}

export interface ZoomAnchor {
  clientX: number;
  clientY: number;
}

export interface SyncViewport {
  zoom: number;
  locked: boolean;
  handTool: boolean;
  /** True while the user can drag-to-pan (hand tool active or space held). */
  panReady: boolean;
  panning: boolean;
  setLocked: (v: boolean) => void;
  setHandTool: (v: boolean) => void;
  setZoom: (zoom: number, anchor?: ZoomAnchor) => void;
  zoomIn: () => void;
  zoomOut: () => void;
  /** Ref callback factory: attach to each scrollable pane, by stable index. */
  registerPane: (index: number) => (el: HTMLDivElement | null) => void;
  /** Registered pane elements ordered by index. */
  paneElements: () => HTMLDivElement[];
  /** Scroll every pane to the same position (no feedback loops). */
  scrollAll: (top: number, left?: number) => void;
  /** Scroll one pane without propagating to the others (caller positions each pane). */
  scrollPane: (el: HTMLElement, top: number, left: number) => void;
  /** Last known shared scroll state. */
  getState: () => ViewportState;
}

interface PanState {
  pointerId: number;
  el: HTMLElement;
  x: number;
  y: number;
  top: number;
  left: number;
}

/**
 * Shared viewport (zoom + scroll) for multiple scroll panes whose content has
 * identical vertical geometry. Provides scroll locking, ctrl+wheel zoom
 * anchored at the cursor, and drag-to-pan (hand tool, space+drag or middle mouse).
 */
export function useSyncViewport(initialZoom = 1): SyncViewport {
  const [zoom, setZoomState] = useState(() => clamp(initialZoom, MIN_ZOOM, MAX_ZOOM));
  const [locked, setLockedState] = useState(true);
  const [handTool, setHandTool] = useState(false);
  const [spaceHeld, setSpaceHeld] = useState(false);
  const [panning, setPanning] = useState(false);

  const zoomRef = useRef(zoom);
  const lockedRef = useRef(locked);
  const panReadyRef = useRef(false);
  lockedRef.current = locked;
  panReadyRef.current = handTool || spaceHeld;

  const panes = useRef(new Map<number, HTMLDivElement>());
  const cleanups = useRef(new Map<number, () => void>());
  const refCallbacks = useRef(new Map<number, (el: HTMLDivElement | null) => void>());
  const expected = useRef(new WeakMap<HTMLElement, { top: number; left: number }>());
  const state = useRef<ViewportState>({ zoom, scrollTop: 0, scrollLeft: 0 });
  const pendingZoomScroll = useRef<Map<HTMLElement, { top: number; left: number }> | null>(null);
  const pan = useRef<PanState | null>(null);

  const setSilently = useCallback((el: HTMLElement, top: number, left: number) => {
    const t = clamp(top, 0, Math.max(0, el.scrollHeight - el.clientHeight));
    const l = clamp(left, 0, Math.max(0, el.scrollWidth - el.clientWidth));
    if (Math.abs(el.scrollTop - t) < 0.5 && Math.abs(el.scrollLeft - l) < 0.5) return;
    expected.current.set(el, { top: t, left: l });
    el.scrollTop = t;
    el.scrollLeft = l;
  }, []);

  const propagate = useCallback(
    (source: HTMLElement) => {
      state.current.scrollTop = source.scrollTop;
      state.current.scrollLeft = source.scrollLeft;
      if (!lockedRef.current) return;
      for (const other of panes.current.values()) {
        if (other !== source) setSilently(other, source.scrollTop, source.scrollLeft);
      }
    },
    [setSilently],
  );

  const applyZoom = useCallback((next: number, anchor?: ZoomAnchor) => {
    const z = Math.round(clamp(next, MIN_ZOOM, MAX_ZOOM) * 1000) / 1000;
    const prev = zoomRef.current;
    if (z === prev) return;
    const ratio = z / prev;
    const pending = new Map<HTMLElement, { top: number; left: number }>();
    for (const el of panes.current.values()) {
      const rect = el.getBoundingClientRect();
      let ax = el.clientWidth / 2;
      let ay = el.clientHeight / 2;
      if (
        anchor &&
        anchor.clientX >= rect.left &&
        anchor.clientX <= rect.right &&
        anchor.clientY >= rect.top &&
        anchor.clientY <= rect.bottom
      ) {
        ax = anchor.clientX - rect.left;
        ay = anchor.clientY - rect.top;
      } else if (anchor && lockedRef.current) {
        // Keep locked panes consistent: use the same vertical offset as the anchored pane.
        ay = clamp(anchor.clientY - rect.top, 0, el.clientHeight);
      }
      pending.set(el, {
        top: (el.scrollTop + ay) * ratio - ay,
        left: (el.scrollLeft + ax) * ratio - ax,
      });
    }
    pendingZoomScroll.current = pending;
    zoomRef.current = z;
    state.current.zoom = z;
    setZoomState(z);
  }, []);

  // After the zoomed layout is committed, restore anchored scroll positions.
  useLayoutEffect(() => {
    const pending = pendingZoomScroll.current;
    if (!pending) return;
    pendingZoomScroll.current = null;
    for (const [el, pos] of pending) setSilently(el, pos.top, pos.left);
    const first = panes.current.values().next().value as HTMLDivElement | undefined;
    if (first) {
      state.current.scrollTop = first.scrollTop;
      state.current.scrollLeft = first.scrollLeft;
    }
  }, [zoom, setSilently]);

  const attach = useCallback(
    (index: number, el: HTMLDivElement) => {
      const onScroll = () => {
        const exp = expected.current.get(el);
        if (exp) {
          expected.current.delete(el);
          if (Math.abs(el.scrollTop - exp.top) < 1.5 && Math.abs(el.scrollLeft - exp.left) < 1.5) return;
        }
        propagate(el);
      };
      const onWheel = (e: WheelEvent) => {
        if (!(e.ctrlKey || e.metaKey)) return;
        e.preventDefault();
        const unit = e.deltaMode === 1 ? 0.05 : e.deltaMode === 2 ? 0.5 : 0.0015;
        const factor = Math.exp(-e.deltaY * unit);
        applyZoom(zoomRef.current * factor, { clientX: e.clientX, clientY: e.clientY });
      };
      const onMouseDown = (e: MouseEvent) => {
        // Suppress middle-click autoscroll so middle-drag pans instead.
        if (e.button === 1) e.preventDefault();
      };
      const onPointerDown = (e: PointerEvent) => {
        const middle = e.button === 1;
        const primaryPan = e.button === 0 && panReadyRef.current;
        if (!middle && !primaryPan) return;
        e.preventDefault();
        try {
          el.setPointerCapture(e.pointerId);
        } catch {
          /* ignore */
        }
        pan.current = {
          pointerId: e.pointerId,
          el,
          x: e.clientX,
          y: e.clientY,
          top: el.scrollTop,
          left: el.scrollLeft,
        };
        setPanning(true);
      };
      const onPointerMove = (e: PointerEvent) => {
        const p = pan.current;
        if (!p || p.pointerId !== e.pointerId || p.el !== el) return;
        el.scrollLeft = p.left - (e.clientX - p.x);
        el.scrollTop = p.top - (e.clientY - p.y);
      };
      const endPan = (e: PointerEvent) => {
        const p = pan.current;
        if (!p || p.pointerId !== e.pointerId || p.el !== el) return;
        pan.current = null;
        try {
          el.releasePointerCapture(e.pointerId);
        } catch {
          /* ignore */
        }
        setPanning(false);
      };
      el.addEventListener("scroll", onScroll, { passive: true });
      el.addEventListener("wheel", onWheel, { passive: false });
      el.addEventListener("mousedown", onMouseDown);
      el.addEventListener("pointerdown", onPointerDown);
      el.addEventListener("pointermove", onPointerMove);
      el.addEventListener("pointerup", endPan);
      el.addEventListener("pointercancel", endPan);
      cleanups.current.set(index, () => {
        el.removeEventListener("scroll", onScroll);
        el.removeEventListener("wheel", onWheel);
        el.removeEventListener("mousedown", onMouseDown);
        el.removeEventListener("pointerdown", onPointerDown);
        el.removeEventListener("pointermove", onPointerMove);
        el.removeEventListener("pointerup", endPan);
        el.removeEventListener("pointercancel", endPan);
      });
      // New panes join at the shared position.
      if (lockedRef.current && panes.current.size > 0) {
        requestAnimationFrame(() => setSilently(el, state.current.scrollTop, state.current.scrollLeft));
      }
      panes.current.set(index, el);
    },
    [applyZoom, propagate, setSilently],
  );

  const registerPane = useCallback(
    (index: number) => {
      let cb = refCallbacks.current.get(index);
      if (!cb) {
        cb = (el: HTMLDivElement | null) => {
          const prevCleanup = cleanups.current.get(index);
          if (prevCleanup) {
            prevCleanup();
            cleanups.current.delete(index);
          }
          panes.current.delete(index);
          if (el) attach(index, el);
        };
        refCallbacks.current.set(index, cb);
      }
      return cb;
    },
    [attach],
  );

  // Space-to-pan.
  useEffect(() => {
    // Only take over Space when focus is on the page itself or inside a compare
    // pane; focused buttons/links/summaries keep their native Space activation.
    const ownsSpace = (t: EventTarget | null): boolean => {
      if (isEditableTarget(t)) return false;
      if (t === null || t === window || t === document) return true;
      if (!(t instanceof Element)) return false;
      if (t === document.body || t === document.documentElement) return true;
      if (t.closest("button, a[href], summary, [role='button'], [role='link'], [role='checkbox'], [role='tab'], [role='menuitem'], label")) return false;
      for (const el of panes.current.values()) if (el === t || el.contains(t)) return true;
      return false;
    };
    const down = (e: KeyboardEvent) => {
      if (e.code !== "Space" || panes.current.size === 0 || !ownsSpace(e.target)) return;
      e.preventDefault();
      if (!e.repeat) setSpaceHeld(true);
    };
    const up = (e: KeyboardEvent) => {
      if (e.code === "Space") setSpaceHeld(false);
    };
    const blur = () => setSpaceHeld(false);
    window.addEventListener("keydown", down);
    window.addEventListener("keyup", up);
    window.addEventListener("blur", blur);
    return () => {
      window.removeEventListener("keydown", down);
      window.removeEventListener("keyup", up);
      window.removeEventListener("blur", blur);
    };
  }, []);

  const setLocked = useCallback(
    (v: boolean) => {
      lockedRef.current = v;
      setLockedState(v);
      if (v) {
        const first = [...panes.current.entries()].sort((a, b) => a[0] - b[0])[0]?.[1];
        if (first) propagate(first);
      }
    },
    [propagate],
  );

  const paneElements = useCallback(
    () => [...panes.current.entries()].sort((a, b) => a[0] - b[0]).map((e) => e[1]),
    [],
  );

  const scrollAll = useCallback(
    (top: number, left?: number) => {
      for (const el of panes.current.values()) setSilently(el, top, left ?? el.scrollLeft);
      state.current.scrollTop = top;
      if (left !== undefined) state.current.scrollLeft = left;
    },
    [setSilently],
  );

  const scrollPane = useCallback(
    (el: HTMLElement, top: number, left: number) => {
      setSilently(el, top, left);
      state.current.scrollTop = el.scrollTop;
      state.current.scrollLeft = el.scrollLeft;
    },
    [setSilently],
  );

  const zoomIn = useCallback(() => applyZoom(zoomRef.current * ZOOM_STEP), [applyZoom]);
  const zoomOut = useCallback(() => applyZoom(zoomRef.current / ZOOM_STEP), [applyZoom]);
  const getState = useCallback(() => ({ ...state.current }), []);

  return useMemo(
    () => ({
      zoom,
      locked,
      handTool,
      panReady: handTool || spaceHeld,
      panning,
      setLocked,
      setHandTool,
      setZoom: applyZoom,
      zoomIn,
      zoomOut,
      registerPane,
      paneElements,
      scrollAll,
      scrollPane,
      getState,
    }),
    [
      zoom,
      locked,
      handTool,
      spaceHeld,
      panning,
      setLocked,
      applyZoom,
      zoomIn,
      zoomOut,
      registerPane,
      paneElements,
      scrollAll,
      scrollPane,
      getState,
    ],
  );
}
