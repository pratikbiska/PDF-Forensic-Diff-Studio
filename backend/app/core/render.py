"""Page rasterization with an LRU cache.

Renders are in DISPLAY space (page rotation applied, cropbox-relative), so a
pixel (px, py) corresponds to display-space point (px / scale, py / scale)
where ``scale = dpi / 72``.

Pixel budget: a single render never exceeds ``max_pixels`` (default 32 MP,
~96 MB RGB).  Very large pages (A0 drawings, crafted 14400pt pages) are
rendered at a reduced *effective* DPI instead of allocating gigabytes; use
``page_scale()`` / ``effective_dpi()`` to get the real pixels-per-point of a
page render, and ``notices`` for human-readable warnings about capped pages.
"""

from __future__ import annotations

import math
import os
import threading
from collections import OrderedDict
from typing import TYPE_CHECKING

import numpy as np

try:
    import pymupdf as fitz  # type: ignore
except ImportError:  # pragma: no cover
    import fitz  # type: ignore

if TYPE_CHECKING:  # pragma: no cover
    from app.core.loader import LoadedDocument

#: Hard upper bound on cached bytes regardless of ``max_cache`` (512 MiB).
_MAX_CACHE_BYTES = 512 * 1024 * 1024
#: Default per-render pixel budget (env PDFCMP_MAX_RENDER_PIXELS overrides).
DEFAULT_MAX_PIXELS = int(os.environ.get("PDFCMP_MAX_RENDER_PIXELS", "32000000") or 32000000)
#: Never go below this effective DPI, even for absurdly large pages.
_MIN_DPI = 2


def pixmap_to_array(pix: "fitz.Pixmap") -> np.ndarray:
    """Convert a PyMuPDF pixmap to a contiguous HxWxN uint8 array (copy)."""
    arr = np.frombuffer(pix.samples, dtype=np.uint8)
    h, w, n = pix.height, pix.width, pix.n
    stride = getattr(pix, "stride", w * n)
    if stride != w * n:  # defensive: row padding
        arr = arr.reshape(h, stride)[:, : w * n]
    # One copy only: detach from the pixmap's buffer.
    return np.array(arr.reshape(h, w, n), dtype=np.uint8, copy=True, order="C")


class PageRenderer:
    """Renders pages to RGB numpy arrays, LRU-cached by (doc_id, page, dpi)."""

    def __init__(self, dpi: int = 150, max_cache: int = 64, max_pixels: int | None = None):
        self.dpi = int(dpi)
        self.max_cache = max(1, int(max_cache))
        self.max_pixels = max(1_000_000, int(max_pixels or DEFAULT_MAX_PIXELS))
        #: Warnings about pages rendered below the requested DPI.
        self.notices: list[str] = []
        self._capped: set[tuple[str, int]] = set()
        self._cache: "OrderedDict[tuple[str, int, int], np.ndarray]" = OrderedDict()
        self._bytes = 0
        self._thumbs: dict[tuple[str, int, int], np.ndarray] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ API
    def scale(self, dpi: int | None = None) -> float:
        """Pixels per PDF point."""
        return float(dpi or self.dpi) / 72.0

    def effective_dpi(self, doc: "LoadedDocument", page_index: int, dpi: int | None = None) -> int:
        """DPI actually used to render ``page_index`` (requested DPI capped by the pixel budget)."""
        dpi = int(dpi or self.dpi)
        try:
            r = doc.fitz[page_index].rect
            w_pt, h_pt = max(float(r.width), 1.0), max(float(r.height), 1.0)
        except Exception:  # noqa: BLE001
            return dpi
        px = (w_pt * dpi / 72.0) * (h_pt * dpi / 72.0)
        if px <= self.max_pixels:
            return dpi
        capped = int(math.floor(math.sqrt(self.max_pixels / (w_pt * h_pt)) * 72.0))
        capped = max(_MIN_DPI, min(dpi, capped))
        key = (getattr(doc, "doc_id", "?"), int(page_index))
        with self._lock:
            if key not in self._capped:
                self._capped.add(key)
                self.notices.append(
                    f"Page {page_index + 1} of {getattr(doc, 'filename', key[0])} is very large "
                    f"({w_pt:.0f}x{h_pt:.0f} pt); rendered at {capped} dpi instead of {dpi} dpi "
                    f"to stay within the {self.max_pixels / 1e6:.0f} MP render budget"
                )
        return capped

    def page_scale(self, doc: "LoadedDocument", page_index: int, dpi: int | None = None) -> float:
        """Real pixels per point of ``render(doc, page_index, dpi)`` (accounts for the pixel budget)."""
        return self.effective_dpi(doc, page_index, dpi) / 72.0

    def render(self, doc: "LoadedDocument", page_index: int, dpi: int | None = None, copy: bool = True) -> np.ndarray:
        """Return an HxWx3 uint8 RGB render of a page (rotation applied, no alpha).

        The page is rendered at ``effective_dpi(doc, page_index, dpi)``, which is
        the requested DPI unless the page would exceed the pixel budget.
        With ``copy=True`` (default) the result is a private, writable copy;
        ``copy=False`` returns the shared read-only cached array (no extra memory).
        """
        dpi = self.effective_dpi(doc, page_index, dpi)
        key = (doc.doc_id, int(page_index), dpi)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                self._cache.move_to_end(key)
                return hit.copy() if copy else hit
            arr = self._render_uncached(doc, page_index, dpi)
            self._cache[key] = arr
            self._bytes += arr.nbytes
            self._evict()
            return arr.copy() if copy else arr

    def thumbnail(self, doc: "LoadedDocument", page_index: int, max_side: int = 192) -> np.ndarray:
        """Small grayscale (HxW uint8) render whose longest side is ~``max_side`` px.

        Kept in a separate cache so it never evicts full-resolution renders.
        """
        key = (doc.doc_id, int(page_index), int(max_side))
        with self._lock:
            hit = self._thumbs.get(key)
            if hit is not None:
                return hit
            page = doc.fitz[page_index]
            r = page.rect
            longest = max(r.width, r.height, 1.0)
            zoom = max_side / longest
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csGRAY, alpha=False)
            arr = pixmap_to_array(pix)[:, :, 0]
            self._thumbs[key] = arr
            return arr

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._thumbs.clear()
            self._bytes = 0
            self._capped.clear()
            self.notices.clear()

    # ------------------------------------------------------------ internals
    def _render_uncached(self, doc: "LoadedDocument", page_index: int, dpi: int) -> np.ndarray:
        page = doc.fitz[page_index]
        zoom = dpi / 72.0
        pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), colorspace=fitz.csRGB, alpha=False, annots=True)
        arr = pixmap_to_array(pix)
        if arr.shape[2] != 3:  # pragma: no cover - csRGB/alpha=False always gives n=3
            arr = np.ascontiguousarray(arr[:, :, :3])
        arr.setflags(write=False)
        return arr

    def _evict(self) -> None:
        while self._cache and (len(self._cache) > self.max_cache or self._bytes > _MAX_CACHE_BYTES):
            if len(self._cache) == 1:
                break  # always keep the most recent render
            _, old = self._cache.popitem(last=False)
            self._bytes -= old.nbytes
