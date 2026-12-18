"""Analyzer base class, shared context and helpers.

Coordinate spaces in PyMuPDF (verified empirically, PyMuPDF 1.26 / MuPDF, on
pages with /Rotate 0/90/180/270 and with a cropbox offset from the mediabox)
---------------------------------------------------------------------------
* DISPLAY space (what ``BBox`` uses): ``page.rect`` (width/height swapped for
  90/270), ``page.get_pixmap()`` output, and ``page.get_links()[i]["from"]``.
* UNROTATED space (cropbox-relative, top-left origin, /Rotate ignored):
  ``page.get_text("words" | "dict" | "rawdict" | "blocks")`` bboxes,
  ``page.get_texttrace()`` bboxes, ``page.search_for()``,
  ``page.get_drawings()`` rects, ``page.get_image_rects()`` /
  ``page.get_image_info()``, ``annot.rect`` and ``widget.rect``.
  (``get_text("dict")["width"/"height"]`` also report the unrotated size.)
* ``unrotated_rect * page.rotation_matrix`` gives the display-space rect.
  Example on a 600x800 page with /Rotate 90: word at (100, 87, 127, 104)
  -> display (696, 100, 713, 127); its link created at the same spot is
  reported by ``get_links()`` as (698, 100, 712, 180), already in display space.

Therefore: every analyzer must pass text/drawing/image/annotation/widget rects
through :func:`to_display` (a no-op for /Rotate 0) and must NOT pass
``get_links()`` "from" rects through it.
"""

from __future__ import annotations

import datetime as _dt
import decimal
import enum
import hashlib
import json
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import TYPE_CHECKING, Any, Callable, Iterable, Optional

try:
    import pymupdf as fitz  # type: ignore
except ImportError:  # pragma: no cover
    import fitz  # type: ignore

from app.models.schema import (
    BBox,
    CompareOptions,
    Difference,
    Evidence,
    Location,
    PageAlignment,
    PageVisual,
)

if TYPE_CHECKING:  # pragma: no cover
    from app.core.artifacts import ArtifactStore
    from app.core.loader import LoadedDocument
    from app.core.render import PageRenderer


def _noop_progress(fraction: float, message: str) -> None:  # pragma: no cover - trivial
    return None


@dataclass(eq=False)
class AnalyzerContext:
    comparison_id: str
    baseline: "LoadedDocument"
    candidate: "LoadedDocument"
    alignment: list[PageAlignment]
    options: CompareOptions
    renderer: "PageRenderer"
    artifacts: "ArtifactStore"
    metrics: dict[str, float] = field(default_factory=dict)
    page_visuals: list[PageVisual] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    progress: Callable[[float, str], None] = _noop_progress

    def matched_pairs(self) -> list[tuple[int, int, PageAlignment]]:
        """(baseline_page0, candidate_page0, row) for alignment rows having both pages."""
        return [
            (row.baseline_page, row.candidate_page, row)
            for row in self.alignment
            if row.baseline_page is not None and row.candidate_page is not None
        ]

    def warn(self, message: str) -> None:
        if message not in self.warnings:
            self.warnings.append(message)


class BaseAnalyzer(ABC):
    name: str = "base"

    @abstractmethod
    def analyze(self, ctx: AnalyzerContext) -> list[Difference]:
        """Return the differences found between ``ctx.baseline`` and ``ctx.candidate``."""


# --------------------------------------------------------------------- JSON
_MAX_DEPTH = 12
_BYTES_PREVIEW = 64


def _bytes_preview(b: bytes) -> str:
    head = b[:_BYTES_PREVIEW].hex()
    if len(b) > _BYTES_PREVIEW:
        return f"{head}... ({len(b)} bytes)"
    return head


def json_safe(value: Any, _depth: int = 0) -> Any:
    """Convert ``value`` into something ``json.dumps`` accepts.

    bytes -> hex preview string, datetimes -> ISO strings, pikepdf objects -> str,
    fitz Rect/Point/Matrix -> lists, numpy -> python scalars/lists, NaN/inf -> None,
    sets -> sorted lists, pydantic models -> dicts; anything else -> str().
    """
    if _depth > _MAX_DEPTH:
        return str(value)
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _bytes_preview(bytes(value))
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        f = float(value)
        return f if math.isfinite(f) else str(value)
    if isinstance(value, enum.Enum):
        return json_safe(value.value, _depth + 1)
    if isinstance(value, PurePath):
        return str(value)
    # numpy (optional import)
    try:
        import numpy as np

        if isinstance(value, np.generic):
            return json_safe(value.item(), _depth + 1)
        if isinstance(value, np.ndarray):
            if value.size > 10_000:
                return f"<ndarray shape={value.shape} dtype={value.dtype}>"
            return json_safe(value.tolist(), _depth + 1)
    except ImportError:  # pragma: no cover
        pass
    # fitz geometry
    if isinstance(value, (fitz.Rect, fitz.IRect, fitz.Point, fitz.Matrix, fitz.Quad)):
        return [json_safe(float(v)) for v in tuple(value)] if not isinstance(value, fitz.Quad) else [
            [float(p.x), float(p.y)] for p in (value.ul, value.ur, value.ll, value.lr)
        ]
    # pikepdf objects
    mod = type(value).__module__ or ""
    if mod.startswith("pikepdf"):
        return _pikepdf_safe(value, _depth)
    if hasattr(value, "model_dump") and callable(value.model_dump):
        try:
            return json_safe(value.model_dump(mode="json"), _depth + 1)
        except Exception:
            return str(value)
    if isinstance(value, dict):
        return {str(json_safe(k, _depth + 1)) if not isinstance(k, str) else k: json_safe(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (set, frozenset)):
        items = [json_safe(v, _depth + 1) for v in value]
        try:
            return sorted(items)
        except TypeError:
            return sorted(items, key=lambda x: json.dumps(x, sort_keys=True, default=str))
    if isinstance(value, (list, tuple)):
        return [json_safe(v, _depth + 1) for v in value]
    return str(value)


def _pikepdf_safe(value: Any, depth: int) -> Any:
    try:
        import pikepdf
    except ImportError:  # pragma: no cover
        return str(value)
    try:
        if isinstance(value, pikepdf.Name):
            return str(value)
        if isinstance(value, pikepdf.String):
            try:
                return str(value)
            except Exception:
                return _bytes_preview(bytes(value))
        if isinstance(value, pikepdf.Array):
            return [json_safe(v, depth + 1) for v in list(value)[:200]]
        if isinstance(value, pikepdf.Stream):
            try:
                n = len(value.read_raw_bytes())
            except Exception:
                n = -1
            return f"<stream {n} bytes>"
        if isinstance(value, pikepdf.Dictionary):
            return {str(k): json_safe(value.get(k), depth + 1) for k in list(value.keys())[:200]}
        if isinstance(value, pikepdf.Object):
            # Scalars: boolean, integer, real, null
            code = getattr(value, "_type_code", None)
            OT = pikepdf.ObjectType
            if code == OT.null:
                return None
            if code == OT.boolean:
                return bool(value)
            if code == OT.integer:
                return int(value)
            if code == OT.real:
                return json_safe(float(value), depth + 1)
            return str(value)
    except Exception:
        pass
    return str(value)


# ----------------------------------------------------------------- geometry
def to_bbox(x: Any) -> Optional[BBox]:
    """BBox | fitz.Rect | (x0, y0, x1, y1) | dict -> normalized BBox (or None)."""
    if x is None:
        return None
    try:
        if isinstance(x, BBox):
            x0, y0, x1, y1 = x.x0, x.y0, x.x1, x.y1
        elif isinstance(x, dict):
            x0, y0, x1, y1 = x["x0"], x["y0"], x["x1"], x["y1"]
        else:
            vals = tuple(x)
            if len(vals) < 4:
                return None
            x0, y0, x1, y1 = (float(v) for v in vals[:4])
        x0, y0, x1, y1 = float(x0), float(y0), float(x1), float(y1)
    except (TypeError, ValueError, KeyError):
        return None
    if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
        return None
    return BBox(
        x0=round(min(x0, x1), 3),
        y0=round(min(y0, y1), 3),
        x1=round(max(x0, x1), 3),
        y1=round(max(y0, y1), 3),
    )


def union_bbox(items: Iterable[Any]) -> Optional[BBox]:
    """Union of many bbox-like objects (ignores invalid ones)."""
    boxes = [b for b in (to_bbox(i) for i in items or []) if b is not None]
    if not boxes:
        return None
    return BBox(
        x0=min(b.x0 for b in boxes),
        y0=min(b.y0 for b in boxes),
        x1=max(b.x1 for b in boxes),
        y1=max(b.y1 for b in boxes),
    )


def to_display(page: "fitz.Page", rect: Any) -> "fitz.Rect":
    """Map an UNROTATED page rect to DISPLAY space (rotation applied).

    Verified behaviour (see module docstring): text ("words"/"dict"/"rawdict"),
    ``get_texttrace``, ``search_for``, ``get_drawings``, ``get_image_rects``,
    ``get_image_info``, ``annot.rect`` and ``widget.rect`` are returned in
    unrotated (cropbox-relative) coordinates and must be passed through this
    function.  ``get_links()[..]["from"]`` is ALREADY in display space and must
    not.  ``page.rect`` and rendered pixmaps are display space.  Implementation:
    ``Rect(rect) * page.rotation_matrix`` (identity for /Rotate 0), normalized.
    """
    r = fitz.Rect(rect)
    if not page.rotation:
        return r
    out = r * page.rotation_matrix
    out.normalize()
    return out


def map_display_rect(src_page: "fitz.Page", dst_page: "fitz.Page", rect: Any) -> "fitz.Rect":
    """Map a DISPLAY-space rect of ``src_page`` onto the corresponding display
    position of ``dst_page`` (e.g. to borrow the other side's box when the
    two aligned pages have different /Rotate values).  The rect goes back to
    unrotated page space of the source and forward through the destination's
    rotation, then is clipped to the destination page."""
    r = fitz.Rect(rect)
    if src_page.rotation == dst_page.rotation:
        out = r
    else:
        out = r * src_page.derotation_matrix * dst_page.rotation_matrix
        out.normalize()
    page_r = page_display_rect(dst_page)
    clipped = out & page_r
    if not clipped.is_empty:
        return clipped
    return clamp_to_page_edge(out, page_r)


def clamp_to_page_edge(rect: Any, page_r: "fitz.Rect", thickness: float = 2.0) -> "fitz.Rect":
    """Clamp a rect lying (partly) outside ``page_r`` onto the nearest page edge.

    Used when a borrowed box has no overlap with the destination page (e.g.
    text placed outside the visible area): the result is a thin box hugging
    the closest edge so every reported bbox stays inside its page.
    """
    r = fitz.Rect(rect)
    W, H = float(page_r.width), float(page_r.height)
    t = max(0.5, min(thickness, W, H))
    x0 = min(max(r.x0, 0.0), W)
    x1 = min(max(r.x1, 0.0), W)
    y0 = min(max(r.y0, 0.0), H)
    y1 = min(max(r.y1, 0.0), H)
    if x1 - x0 < t:
        if x0 >= W - t:
            x0, x1 = W - t, W
        else:
            x1 = x0 + t
    if y1 - y0 < t:
        if y0 >= H - t:
            y0, y1 = H - t, H
        else:
            y1 = y0 + t
    return fitz.Rect(x0, y0, x1, y1)


def page_display_rect(page: "fitz.Page") -> "fitz.Rect":
    """Full page in display space (used for whole-page locations)."""
    return fitz.Rect(0, 0, page.rect.width, page.rect.height)


# ------------------------------------------------- page-contents-only text
# MuPDF's default text extraction (``fz_run_page``) also runs annotation and
# widget appearance streams.  Form values / free-text / stamps are owned by the
# interactive analyzer, so text analysis must see the *page contents only*.
# Excluding words by "centre inside an annotation rect" is NOT acceptable: a
# transparent, empty widget placed over body text would hide real content
# edits.  These helpers run only the page content stream (``fz_run_page_contents``)
# and return results in the same coordinate space as the default APIs
# (unrotated, cropbox-relative).  They return ``None`` when the low-level API
# is unavailable so callers can fall back.

def doc_cache(doc: Any, namespace: str) -> dict:
    """Per-document memo dict (on ``LoadedDocument.cache``) for expensive,
    comparison-independent extraction results, so the baseline is extracted
    once per job even when it is compared with many candidates."""
    cache = getattr(doc, "cache", None)
    if not isinstance(cache, dict):
        return {}
    ns = cache.get(namespace)
    if ns is None:
        ns = cache[namespace] = {}
    return ns


def _fz_page(page: "fitz.Page") -> Any:
    from pymupdf import mupdf  # type: ignore

    p = page.this
    if isinstance(p, mupdf.FzPage):
        return p
    return p.super()


def contents_textpage(page: "fitz.Page", flags: int | None = None) -> "fitz.TextPage | None":
    """TextPage built from the page content stream only (no annotations)."""
    try:
        from pymupdf import mupdf  # type: ignore

        if flags is None:
            flags = fitz.TEXTFLAGS_WORDS
        p = _fz_page(page)
        m = page.derotation_matrix  # display -> unrotated, like the default APIs
        # The text page box must be in the same (unrotated) space as the
        # output, otherwise MEDIABOX_CLIP drops text on rotated pages.
        ur = fitz.Rect(page.rect) * m
        ur.normalize()
        stp = mupdf.FzStextPage(mupdf.FzRect(ur.x0, ur.y0, ur.x1, ur.y1))
        dev = mupdf.fz_new_stext_device(stp, mupdf.FzStextOptions(int(flags)))
        try:
            mupdf.fz_run_page_contents(p, dev, mupdf.FzMatrix(m.a, m.b, m.c, m.d, m.e, m.f), mupdf.FzCookie())
        finally:
            mupdf.fz_close_device(dev)
        tp = fitz.TextPage(stp)
        tp.parent = page
        return tp
    except Exception:  # noqa: BLE001 - fall back to the default extraction
        return None


def contents_text(page: "fitz.Page", option: str = "text", flags: int | None = None, **kwargs: Any) -> Any:
    """``page.get_text(option)`` restricted to the page contents (no annotations).

    Falls back to the regular extraction (annotations included) if the
    low-level path fails.
    """
    defaults = {
        "text": getattr(fitz, "TEXTFLAGS_TEXT", None),
        "words": getattr(fitz, "TEXTFLAGS_WORDS", None),
        "dict": getattr(fitz, "TEXTFLAGS_DICT", None),
        "rawdict": getattr(fitz, "TEXTFLAGS_RAWDICT", None),
        "blocks": getattr(fitz, "TEXTFLAGS_BLOCKS", None),
    }
    tp = contents_textpage(page, flags if flags is not None else defaults.get(option))
    if tp is None:
        return page.get_text(option, **kwargs) if flags is None else page.get_text(option, flags=flags, **kwargs)
    return page.get_text(option, textpage=tp, **kwargs)


def contents_texttrace(page: "fitz.Page") -> list[dict] | None:
    """``page.get_texttrace()`` restricted to the page contents (no annotations)."""
    try:
        from pymupdf import extra, mupdf  # type: ignore
    except Exception:  # noqa: BLE001
        return None
    old_rotation = page.rotation
    rc: list[dict] = []
    try:
        if old_rotation != 0:
            page.set_rotation(0)
        p = _fz_page(page)
        dev = extra.JM_new_texttrace_device(rc)
        prect = mupdf.fz_bound_page(p)
        dev.ptm = mupdf.FzMatrix(1, 0, 0, -1, 0, prect.y1)
        try:
            mupdf.fz_run_page_contents(p, dev, mupdf.FzMatrix(), mupdf.FzCookie())
        finally:
            mupdf.fz_close_device(dev)
        return rc
    except Exception:  # noqa: BLE001
        return None
    finally:
        if old_rotation != 0:
            try:
                page.set_rotation(old_rotation)
            except Exception:  # noqa: BLE001
                pass


# --------------------------------------------------------------- differences
def _location(page0: Optional[int], bbox: Any, path: Optional[str]) -> Optional[Location]:
    b = to_bbox(bbox)
    if page0 is None and b is None and path is None:
        return None
    return Location(page=(int(page0) + 1) if page0 is not None else None, bbox=b, path=path)


def _sha16(*parts: Any) -> str:
    h = hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def make_diff(
    ctx: AnalyzerContext,
    *,
    analyzer: str,
    category: str,
    change_type: str,
    severity: str,
    title: str,
    description: str = "",
    before: Any = None,
    after: Any = None,
    details: Optional[dict] = None,
    b_page0: Optional[int] = None,
    b_bbox: Any = None,
    c_page0: Optional[int] = None,
    c_bbox: Any = None,
    b_path: Optional[str] = None,
    c_path: Optional[str] = None,
    confidence: float = 1.0,
) -> Difference:
    """Build a :class:`Difference` with deterministic ``id`` and ``signature``.

    ``id`` covers the comparison and locations (unique within a job);
    ``signature`` is location-free so the same change in several candidates
    can be recognized (cross-candidate agreement).
    """
    b_loc = _location(b_page0, b_bbox, b_path)
    c_loc = _location(c_page0, c_bbox, c_path)
    before_s = json_safe(before)
    after_s = json_safe(after)
    details_s = json_safe(details or {})
    if not isinstance(details_s, dict):
        details_s = {"value": details_s}
    rb = repr(before_s)[:500]
    ra = repr(after_s)[:500]
    locs = json.dumps(
        [b_loc.model_dump() if b_loc else None, c_loc.model_dump() if c_loc else None],
        sort_keys=True,
    )
    diff_id = _sha16(ctx.comparison_id, analyzer, category, change_type, title, locs, rb, ra)
    signature = _sha16(analyzer, category, change_type, title, rb, ra)
    try:
        conf = float(confidence)
        conf = min(1.0, max(0.0, conf)) if math.isfinite(conf) else 1.0
    except (TypeError, ValueError):
        conf = 1.0
    return Difference(
        id=diff_id,
        signature=signature,
        comparison_id=ctx.comparison_id,
        analyzer=analyzer,
        category=category,  # type: ignore[arg-type]
        change_type=change_type,  # type: ignore[arg-type]
        severity=severity,  # type: ignore[arg-type]
        title=str(title),
        description=str(description or ""),
        baseline_location=b_loc,
        candidate_location=c_loc,
        evidence=Evidence(before=before_s, after=after_s, details=details_s),
        confidence=conf,
    )
