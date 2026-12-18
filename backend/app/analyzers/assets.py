"""Assets analyzer: embedded images, vector graphics and embedded files.

Images
    ``page.get_images(full=True)`` + ``doc.extract_image(xref)`` give the
    image stream properties (sha256 of the extracted bytes, width, height,
    colorspace, bpc, ext, filter).  Placements come from
    ``page.get_image_rects(xref)`` (unrotated -> converted to DISPLAY space).
    Inline images (no xref) are taken from ``page.get_image_info(hashes=True)``.
    Placements of aligned pages are matched by hash first (best IoU among equal
    hashes), then by placement IoU; unmatched placements are added/removed.
    Modified images carry a resized-SSIM visual score in details.

Vector graphics
    ``page.get_drawings()`` is summarised per page (count, path items, stroke /
    fill colors, union bbox).  Individual drawings are matched by type + rect
    (with tolerance); unmatched drawings are clustered into regions reported as
    added/removed, color-only changes are aggregated per page.

Embedded files
    Document-level ``EmbeddedFiles`` (embfile_*) and file-attachment
    annotations: name, size, sha256, description and dates.
"""
from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any

try:
    import pymupdf as fitz  # type: ignore
except ImportError:  # pragma: no cover
    import fitz  # type: ignore
import numpy as np

from app.analyzers.base import AnalyzerContext, BaseAnalyzer, make_diff
from app.analyzers.text import display_rect, rect_list, union_rects
from app.models.schema import Difference

log = logging.getLogger(__name__)

ANALYZER_NAME = "assets"
CATEGORY = "assets"

MIN_IOU = 0.3
MAX_BOXES = 200
MAX_DRAWINGS_FOR_MATCHING = 20000
MAX_REGIONS_PER_PAGE = 50
CLUSTER_GAP = 6.0  # points; drawings closer than this are one region
SSIM_SIZE = 128
REENCODED_SSIM = 0.98


# --------------------------------------------------------------------------- #
# Generic helpers
# --------------------------------------------------------------------------- #
def iou(a: fitz.Rect | None, b: fitz.Rect | None) -> float:
    if a is None or b is None:
        return 0.0
    inter = fitz.Rect(a) & fitz.Rect(b)
    if inter.is_empty:
        return 0.0
    ia = inter.width * inter.height
    ua = a.width * a.height + b.width * b.height - ia
    return float(ia / ua) if ua > 0 else 0.0


def center_distance(a: fitz.Rect | None, b: fitz.Rect | None) -> float:
    if a is None or b is None:
        return 1e9
    ca = (a.x0 + a.x1) / 2, (a.y0 + a.y1) / 2
    cb = (b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2
    return ((ca[0] - cb[0]) ** 2 + (ca[1] - cb[1]) ** 2) ** 0.5


def color_to_hex(color: Any) -> str | None:
    if color is None:
        return None
    try:
        c = [float(v) for v in color]
    except Exception:
        return None
    if len(c) == 1:
        c = c * 3
    elif len(c) == 4:
        cy, m, y, k = c
        c = [(1 - cy) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k)]
    if len(c) != 3:
        return None
    return "#" + "".join(f"{max(0, min(255, round(v * 255))):02x}" for v in c)


def ssim_score(a: np.ndarray, b: np.ndarray) -> float | None:
    """SSIM of two grayscale arrays after resizing to a common size."""
    try:
        from PIL import Image
    except Exception:  # pragma: no cover
        return None
    if a is None or b is None or a.size == 0 or b.size == 0:
        return None
    ha, wa = a.shape[:2]
    hb, wb = b.shape[:2]
    aspect = ((wa / ha) + (wb / hb)) / 2 if ha and hb else 1.0
    if aspect >= 1:
        w, h = SSIM_SIZE, max(8, int(round(SSIM_SIZE / aspect)))
    else:
        w, h = max(8, int(round(SSIM_SIZE * aspect))), SSIM_SIZE
    ra = np.asarray(Image.fromarray(a).resize((w, h), Image.BILINEAR), dtype=np.float64)
    rb = np.asarray(Image.fromarray(b).resize((w, h), Image.BILINEAR), dtype=np.float64)
    try:
        from skimage.metrics import structural_similarity

        win = min(7, h if h % 2 else h - 1, w if w % 2 else w - 1)
        if win >= 3:
            return float(structural_similarity(ra, rb, data_range=255, win_size=win))
    except Exception:
        pass
    # global SSIM fallback
    c1, c2 = (0.01 * 255) ** 2, (0.03 * 255) ** 2
    ma, mb = ra.mean(), rb.mean()
    va, vb = ra.var(), rb.var()
    cov = ((ra - ma) * (rb - mb)).mean()
    return float(((2 * ma * mb + c1) * (2 * cov + c2)) / ((ma ** 2 + mb ** 2 + c1) * (va + vb + c2)))


# --------------------------------------------------------------------------- #
# Images
# --------------------------------------------------------------------------- #
@dataclass
class ImagePlacement:
    xref: int
    hash: str
    width: int
    height: int
    colorspace: str
    bpc: int
    ext: str
    filter: str
    bbox: fitz.Rect | None
    has_smask: bool = False
    inline: bool = False
    urect: fitz.Rect | None = None  # unrotated page space (geometry matching)

    def props(self) -> dict[str, Any]:
        return {
            "sha256" if not self.inline else "md5": self.hash.split(":", 1)[-1],
            "width": self.width,
            "height": self.height,
            "colorspace": self.colorspace,
            "bpc": self.bpc,
            "ext": self.ext,
            "filter": self.filter,
            "smask": self.has_smask,
            "inline": self.inline,
        }


class _ImageCache:
    """Per-document cache of xref -> stream properties."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, int], dict[str, Any]] = {}

    def get(self, ld: Any, xref: int) -> dict[str, Any]:
        key = (ld.doc_id, xref)
        if key in self._data:
            return self._data[key]
        doc: fitz.Document = ld.fitz
        meta: dict[str, Any] = {}
        try:
            ext = doc.extract_image(xref) or {}
        except Exception:
            ext = {}
        data = ext.get("image")
        if not data:
            try:
                data = doc.xref_stream_raw(xref) or b""
            except Exception:
                data = b""
        meta["sha256"] = hashlib.sha256(data).hexdigest()
        meta["ext"] = ext.get("ext", "")
        meta["width"] = ext.get("width")
        meta["height"] = ext.get("height")
        meta["bpc"] = ext.get("bpc")
        meta["cs_name"] = ext.get("cs-name")
        meta["size"] = len(data)
        self._data[key] = meta
        return meta


def collect_images(ld: Any, page_index: int, cache: _ImageCache) -> list[ImagePlacement]:
    page: fitz.Page = ld.fitz[page_index]
    out: list[ImagePlacement] = []
    try:
        entries = page.get_images(full=True)
    except Exception:
        entries = []
    seen: set[int] = set()
    for entry in entries:
        xref, smask, width, height, bpc, cs, _alt, _name, filt = entry[:9]
        if xref in seen:
            continue
        seen.add(xref)
        meta = cache.get(ld, xref)
        try:
            rects = page.get_image_rects(xref)
        except Exception:
            rects = []
        common = dict(
            xref=xref, hash=f"sha256:{meta['sha256']}",
            width=int(meta.get("width") or width or 0), height=int(meta.get("height") or height or 0),
            colorspace=str(cs or meta.get("cs_name") or ""), bpc=int(meta.get("bpc") or bpc or 0),
            ext=str(meta.get("ext") or ""), filter=str(filt or ""), has_smask=bool(smask),
        )
        if not rects:
            out.append(ImagePlacement(bbox=None, **common))
        for r in rects:
            out.append(ImagePlacement(bbox=display_rect(page, r), urect=fitz.Rect(r), **common))
    # inline images (no xref)
    try:
        infos = page.get_image_info(hashes=True, xrefs=True)
    except Exception:
        infos = []
    for info in infos:
        if info.get("xref", 0):
            continue
        digest = info.get("digest") or b""
        hx = digest.hex() if isinstance(digest, (bytes, bytearray)) else str(digest)
        out.append(ImagePlacement(
            xref=0, hash=f"md5:{hx}", width=int(info.get("width", 0)), height=int(info.get("height", 0)),
            colorspace=str(info.get("cs-name", "") or info.get("colorspace", "")), bpc=int(info.get("bpc", 0)),
            ext="inline", filter="", bbox=display_rect(page, info["bbox"]), inline=True,
            urect=fitz.Rect(info["bbox"]),
        ))
    return out


def image_gray(ctx: AnalyzerContext, ld: Any, page_index: int, img: ImagePlacement) -> np.ndarray | None:
    """Decoded grayscale pixels of an image (stream decode, else page-render crop)."""
    if img.xref > 0:
        try:
            pix = fitz.Pixmap(ld.fitz, img.xref)
            if pix.alpha:
                pix = fitz.Pixmap(pix, 0)
            if pix.colorspace is None:
                raise ValueError("stencil mask")
            if pix.colorspace.n != 1:
                pix = fitz.Pixmap(fitz.csGRAY, pix)
            # limit memory for huge images
            while pix.width * pix.height > 4_000_000:
                pix.shrink(1)
            arr = np.frombuffer(pix.samples, dtype=np.uint8)
            arr = arr.reshape(pix.height, pix.stride)[:, : pix.width]
            return np.ascontiguousarray(arr)
        except Exception:
            pass
    if img.bbox is None:
        return None
    try:
        render = ctx.renderer.render(ld, page_index, copy=False)
        s = ctx.renderer.page_scale(ld, page_index)
        h, w = render.shape[:2]
        x0, y0 = max(0, int(img.bbox.x0 * s)), max(0, int(img.bbox.y0 * s))
        x1, y1 = min(w, int(np.ceil(img.bbox.x1 * s))), min(h, int(np.ceil(img.bbox.y1 * s)))
        if x1 - x0 < 2 or y1 - y0 < 2:
            return None
        crop = render[y0:y1, x0:x1]
        if crop.ndim == 3:
            crop = (crop[..., 0] * 0.299 + crop[..., 1] * 0.587 + crop[..., 2] * 0.114).astype(np.uint8)
        return np.ascontiguousarray(crop)
    except Exception:
        return None


# --------------------------------------------------------------------------- #
# Drawings
# --------------------------------------------------------------------------- #
@dataclass
class Drawing:
    type: str
    rect: fitz.Rect
    color: str | None
    fill: str | None
    items: int
    width: float
    urect: fitz.Rect = field(default_factory=fitz.Rect)  # unrotated page space


def collect_drawings(page: fitz.Page) -> list[Drawing]:
    out: list[Drawing] = []
    try:
        paths = page.get_drawings()
    except Exception:
        log.debug("get_drawings failed", exc_info=True)
        return out
    for p in paths:
        try:
            rect = display_rect(page, p.get("rect"))
        except Exception:
            continue
        out.append(Drawing(
            type=str(p.get("type", "")), rect=rect,
            color=color_to_hex(p.get("color")), fill=color_to_hex(p.get("fill")),
            items=len(p.get("items") or []), width=float(p.get("width") or 0.0),
            urect=fitz.Rect(p.get("rect")),
        ))
    return out


def summarize_drawings(drawings: list[Drawing]) -> dict[str, Any]:
    u = union_rects(d.rect for d in drawings)
    return {
        "count": len(drawings),
        "path_items": sum(d.items for d in drawings),
        "stroke_colors": sorted({d.color for d in drawings if d.color and "s" in d.type})[:50],
        "fill_colors": sorted({d.fill for d in drawings if d.fill and "f" in d.type})[:50],
        "bbox": rect_list(u) if u is not None else None,
    }


def match_drawings(a: list[Drawing], b: list[Drawing], tol: float, unrotated: bool = False
                   ) -> tuple[list[tuple[Drawing, Drawing]], list[Drawing], list[Drawing]]:
    """Match drawings by type + rect (within tol). Returns (pairs, only_a, only_b).

    With ``unrotated`` the geometry is compared in unrotated page space (used
    when only the pages' /Rotate differs).
    """
    def geo(d: Drawing) -> fitz.Rect:
        return d.urect if unrotated else d.rect

    cell = max(10.0, tol * 4)
    buckets: dict[tuple, list[int]] = defaultdict(list)
    for j, d in enumerate(b):
        r = geo(d)
        buckets[(d.type, int(r.x0 // cell), int(r.y0 // cell))].append(j)
    used = [False] * len(b)
    pairs: list[tuple[Drawing, Drawing]] = []
    only_a: list[Drawing] = []
    for d in a:
        dr = geo(d)
        gx, gy = int(dr.x0 // cell), int(dr.y0 // cell)
        best, best_score = -1, None
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in buckets.get((d.type, gx + dx, gy + dy), ()):
                    if used[j]:
                        continue
                    e = b[j]
                    er = geo(e)
                    dev = max(abs(dr.x0 - er.x0), abs(dr.y0 - er.y0),
                              abs(dr.x1 - er.x1), abs(dr.y1 - er.y1))
                    if dev > tol:
                        continue
                    score = (dev, int(d.items != e.items), int(d.color != e.color) + int(d.fill != e.fill))
                    if best_score is None or score < best_score:
                        best, best_score = j, score
        if best >= 0:
            used[best] = True
            pairs.append((d, b[best]))
        else:
            only_a.append(d)
    only_b = [b[j] for j in range(len(b)) if not used[j]]
    return pairs, only_a, only_b


def cluster_rects(items: list[Drawing], gap: float = CLUSTER_GAP) -> list[tuple[fitz.Rect, list[Drawing]]]:
    clusters: list[tuple[fitz.Rect, list[Drawing]]] = []
    for d in sorted(items, key=lambda x: (x.rect.y0, x.rect.x0)):
        r = fitz.Rect(d.rect)
        grown = fitz.Rect(r.x0 - gap, r.y0 - gap, r.x1 + gap, r.y1 + gap)
        merged_rect, members = r, [d]
        keep: list[tuple[fitz.Rect, list[Drawing]]] = []
        for cr, cm in clusters:
            if _touches(grown, cr):
                merged_rect = merged_rect | cr
                members.extend(cm)
            else:
                keep.append((cr, cm))
        keep.append((merged_rect, members))
        clusters = keep
    # second pass: merge clusters that grew into each other
    changed = True
    while changed:
        changed = False
        out: list[tuple[fitz.Rect, list[Drawing]]] = []
        for cr, cm in clusters:
            g = fitz.Rect(cr.x0 - gap, cr.y0 - gap, cr.x1 + gap, cr.y1 + gap)
            for k, (orr, om) in enumerate(out):
                if _touches(g, orr):
                    out[k] = (orr | cr, om + cm)
                    changed = True
                    break
            else:
                out.append((cr, cm))
        clusters = out
    return clusters


def _touches(a: fitz.Rect, b: fitz.Rect) -> bool:
    return not (a.x1 < b.x0 or b.x1 < a.x0 or a.y1 < b.y0 or b.y1 < a.y0)


# --------------------------------------------------------------------------- #
# Embedded files
# --------------------------------------------------------------------------- #
@dataclass
class EmbeddedFile:
    key: str
    name: str
    filename: str
    size: int
    sha256: str
    description: str = ""
    created: str = ""
    modified: str = ""
    source: str = "EmbeddedFiles"
    page: int | None = None
    bbox: fitz.Rect | None = None

    @property
    def path(self) -> str:
        if self.source == "EmbeddedFiles":
            return f"EmbeddedFiles/{self.name}"
        return f"annot/{(self.page or 0) + 1}/FileAttachment/{self.filename}"

    def props(self) -> dict[str, Any]:
        return {
            "name": self.name, "filename": self.filename, "size": self.size, "sha256": self.sha256,
            "description": self.description, "created": self.created, "modified": self.modified,
            "source": self.source,
        }


def collect_embedded_files(doc: fitz.Document) -> list[EmbeddedFile]:
    out: list[EmbeddedFile] = []
    try:
        names = doc.embfile_names() if doc.embfile_count() else []
    except Exception:
        names = []
    for name in names:
        try:
            info = doc.embfile_info(name) or {}
        except Exception:
            info = {}
        try:
            data = doc.embfile_get(name) or b""
        except Exception:
            data = b""
        out.append(EmbeddedFile(
            key=f"ef:{name}", name=name,
            filename=str(info.get("ufilename") or info.get("filename") or name),
            size=len(data), sha256=hashlib.sha256(data).hexdigest(),
            description=str(info.get("description") or info.get("desc") or ""),
            created=str(info.get("creationDate") or ""), modified=str(info.get("modDate") or ""),
        ))
    counts: dict[str, int] = defaultdict(int)
    for pno in range(doc.page_count):
        page = doc[pno]
        try:
            annots = list(page.annots(types=[fitz.PDF_ANNOT_FILE_ATTACHMENT]))
        except Exception:
            annots = []
        for annot in annots:
            try:
                info = annot.file_info or {}
            except Exception:
                info = {}
            try:
                data = annot.get_file() or b""
            except Exception:
                data = b""
            fname = str(info.get("filename") or info.get("ufilename") or "attachment")
            counts[fname] += 1
            n = counts[fname]
            try:
                info_a = annot.info or {}
            except Exception:
                info_a = {}
            out.append(EmbeddedFile(
                key=f"annot:{fname}#{n}", name=fname, filename=fname, size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                description=str(info.get("description") or info.get("desc") or ""),
                created=str(info_a.get("creationDate") or ""), modified=str(info_a.get("modDate") or ""),
                source="FileAttachmentAnnot", page=pno, bbox=display_rect(page, annot.rect),
            ))
    return out


# --------------------------------------------------------------------------- #
# Analyzer
# --------------------------------------------------------------------------- #
class AssetsAnalyzer(BaseAnalyzer):
    name = ANALYZER_NAME

    def analyze(self, ctx: AnalyzerContext) -> list[Difference]:
        diffs: list[Difference] = []
        cache = _ImageCache()
        pairs = ctx.matched_pairs()
        n = max(1, len(pairs))
        for idx, (b0, c0, _row) in enumerate(pairs):
            ctx.progress(0.9 * idx / n, f"assets: page {b0 + 1}/{c0 + 1}")
            try:
                diffs.extend(self._images(ctx, cache, b0, c0))
            except Exception as exc:
                log.exception("image comparison failed")
                ctx.warnings.append(f"assets: image comparison failed on page {b0 + 1}: {exc}")
            try:
                diffs.extend(self._drawings(ctx, b0, c0))
            except Exception as exc:
                log.exception("drawing comparison failed")
                ctx.warnings.append(f"assets: vector graphics comparison failed on page {b0 + 1}: {exc}")
        ctx.progress(0.92, "assets: embedded files")
        try:
            diffs.extend(self._embedded(ctx))
        except Exception as exc:
            log.exception("embedded file comparison failed")
            ctx.warnings.append(f"assets: embedded file comparison failed: {exc}")
        ctx.progress(1.0, "assets: done")
        return diffs

    # ------------------------------------------------------------------ #
    def _images(self, ctx: AnalyzerContext, cache: _ImageCache, b0: int, c0: int) -> list[Difference]:
        A = collect_images(ctx.baseline, b0, cache)
        B = collect_images(ctx.candidate, c0, cache)
        if not A and not B:
            return []
        unrotated = (ctx.baseline.fitz[b0].rotation % 360) != (ctx.candidate.fitz[c0].rotation % 360)

        def geo(p: ImagePlacement) -> fitz.Rect | None:
            return p.urect if unrotated else p.bbox

        tol = float(ctx.options.position_tolerance)
        out: list[Difference] = []
        used_a: set[int] = set()
        used_b: set[int] = set()

        # Pass 1: equal hashes, best placement first
        cands = []
        for i, a in enumerate(A):
            for j, b in enumerate(B):
                if a.hash == b.hash:
                    cands.append((-iou(geo(a), geo(b)), center_distance(geo(a), geo(b)), i, j))
        cands.sort()
        for _niou, _dist, i, j in cands:
            if i in used_a or j in used_b:
                continue
            used_a.add(i)
            used_b.add(j)
            d = self._placement_change(ctx, b0, c0, A[i], B[j], tol, geo)
            if d is not None:
                out.append(d)

        # Pass 2: placement IoU
        cands = []
        for i, a in enumerate(A):
            if i in used_a:
                continue
            for j, b in enumerate(B):
                if j in used_b:
                    continue
                v = iou(geo(a), geo(b))
                if v >= MIN_IOU:
                    cands.append((-v, i, j))
        cands.sort()
        for niou, i, j in cands:
            if i in used_a or j in used_b:
                continue
            used_a.add(i)
            used_b.add(j)
            out.append(self._image_modified(ctx, b0, c0, A[i], B[j], -niou))

        for i, a in enumerate(A):
            if i not in used_a:
                out.append(make_diff(
                    ctx, analyzer=self.name, category=CATEGORY, change_type="removed", severity="major",
                    title=f"Image removed ({a.width}x{a.height} {a.colorspace})".replace(" )", ")"),
                    description=f"Image on baseline page {b0 + 1} has no counterpart on candidate page {c0 + 1}.",
                    before=a.props(), after=None,
                    details={"xref": a.xref, "placement": rect_list(a.bbox) if a.bbox else None},
                    b_page0=b0, b_bbox=a.bbox, c_page0=c0,
                ))
        for j, b in enumerate(B):
            if j not in used_b:
                out.append(make_diff(
                    ctx, analyzer=self.name, category=CATEGORY, change_type="added", severity="major",
                    title=f"Image added ({b.width}x{b.height} {b.colorspace})".replace(" )", ")"),
                    description=f"Image on candidate page {c0 + 1} has no counterpart on baseline page {b0 + 1}.",
                    before=None, after=b.props(),
                    details={"xref": b.xref, "placement": rect_list(b.bbox) if b.bbox else None},
                    b_page0=b0, c_page0=c0, c_bbox=b.bbox,
                ))
        return out

    def _placement_change(self, ctx: AnalyzerContext, b0: int, c0: int, a: ImagePlacement, b: ImagePlacement,
                          tol: float, geo: Any = None) -> Difference | None:
        if a.bbox is None or b.bbox is None:
            return None
        ga, gb = (geo(a), geo(b)) if geo is not None else (a.bbox, b.bbox)
        if ga is None or gb is None:
            return None
        dx, dy = gb.x0 - ga.x0, gb.y0 - ga.y0
        dw, dh = gb.width - ga.width, gb.height - ga.height
        if max(abs(dx), abs(dy), abs(dw), abs(dh)) <= tol:
            return None
        resized = max(abs(dw), abs(dh)) > tol
        details = {"dx": round(dx, 2), "dy": round(dy, 2), "dw": round(dw, 2), "dh": round(dh, 2),
                   "hash": a.hash, "same_content": True}
        if resized:
            return make_diff(
                ctx, analyzer=self.name, category=CATEGORY, change_type="modified", severity="minor",
                title="Image placement resized",
                description=(f"Same image (identical stream) is drawn at a different size: "
                             f"{a.bbox.width:.1f}x{a.bbox.height:.1f}pt \u2192 {b.bbox.width:.1f}x{b.bbox.height:.1f}pt."),
                before=rect_list(a.bbox), after=rect_list(b.bbox), details=details,
                b_page0=b0, b_bbox=a.bbox, c_page0=c0, c_bbox=b.bbox,
            )
        return make_diff(
            ctx, analyzer=self.name, category=CATEGORY, change_type="moved", severity="minor",
            title="Image moved",
            description=f"Same image moved by dx={dx:+.1f}pt, dy={dy:+.1f}pt.",
            before=rect_list(a.bbox), after=rect_list(b.bbox), details=details,
            b_page0=b0, b_bbox=a.bbox, c_page0=c0, c_bbox=b.bbox,
        )

    def _image_modified(self, ctx: AnalyzerContext, b0: int, c0: int, a: ImagePlacement, b: ImagePlacement,
                        overlap: float) -> Difference:
        pa, pb = a.props(), b.props()
        changed = sorted(k for k in set(pa) | set(pb) if pa.get(k) != pb.get(k))
        score = None
        try:
            ga = image_gray(ctx, ctx.baseline, b0, a)
            gb = image_gray(ctx, ctx.candidate, c0, b)
            if ga is not None and gb is not None:
                score = ssim_score(ga, gb)
        except Exception:
            log.debug("image ssim failed", exc_info=True)
        resolution_changed = (a.width, a.height) != (b.width, b.height)
        if score is not None and score >= REENCODED_SSIM and not resolution_changed:
            title, severity = "Image re-encoded (visually equivalent)", "minor"
        elif resolution_changed and score is not None and score >= REENCODED_SSIM:
            title, severity = "Image resolution changed", "major"
        else:
            title, severity = "Image content changed", "major"
        details = {
            "changed_properties": changed,
            "visual_ssim": round(score, 4) if score is not None else None,
            "placement_iou": round(overlap, 4),
            "xref_before": a.xref, "xref_after": b.xref,
        }
        desc = f"Image at the same placement differs in: {', '.join(changed) or 'content'}."
        if score is not None:
            desc += f" Visual similarity (SSIM, resized): {score:.3f}."
        return make_diff(
            ctx, analyzer=self.name, category=CATEGORY, change_type="modified", severity=severity,
            title=title, description=desc, before=pa, after=pb, details=details,
            b_page0=b0, b_bbox=a.bbox, c_page0=c0, c_bbox=b.bbox,
        )

    # ------------------------------------------------------------------ #
    def _drawings(self, ctx: AnalyzerContext, b0: int, c0: int) -> list[Difference]:
        bpage, cpage = ctx.baseline.fitz[b0], ctx.candidate.fitz[c0]
        A = collect_drawings(bpage)
        B = collect_drawings(cpage)
        if not A and not B:
            return []
        out: list[Difference] = []
        sa, sb = summarize_drawings(A), summarize_drawings(B)
        summary_keys = ("count", "path_items", "stroke_colors", "fill_colors")
        if any(sa[k] != sb[k] for k in summary_keys):
            out.append(make_diff(
                ctx, analyzer=self.name, category=CATEGORY, change_type="modified", severity="minor",
                title="Vector graphics summary changed",
                description=(f"Vector drawings: {sa['count']} paths / {sa['path_items']} items \u2192 "
                             f"{sb['count']} paths / {sb['path_items']} items."),
                before=sa, after=sb,
                details={"changed": [k for k in summary_keys if sa[k] != sb[k]]},
                b_page0=b0, c_page0=c0,
            ))
        if len(A) + len(B) > MAX_DRAWINGS_FOR_MATCHING:
            ctx.warnings.append(
                f"assets: page {b0 + 1}/{c0 + 1} has too many vector paths ({len(A)}/{len(B)}); "
                f"only the summary was compared.")
            return out

        tol = max(1.0, float(ctx.options.position_tolerance))
        unrotated = (bpage.rotation % 360) != (cpage.rotation % 360)
        pairs, only_a, only_b = match_drawings(A, B, tol, unrotated)

        # color-only changes, aggregated per (old, new)
        color_groups: dict[tuple, list[tuple[Drawing, Drawing]]] = defaultdict(list)
        for d, e in pairs:
            if d.color != e.color or d.fill != e.fill:
                color_groups[(d.color, d.fill, e.color, e.fill)].append((d, e))
        for (oc, of, nc, nf), grp in color_groups.items():
            before = {"stroke": oc, "fill": of}
            after = {"stroke": nc, "fill": nf}
            out.append(make_diff(
                ctx, analyzer=self.name, category=CATEGORY, change_type="modified", severity="minor",
                title=f"Vector graphic color changed ({_fmt_colors(before)} \u2192 {_fmt_colors(after)})",
                description=f"{len(grp)} vector path(s) changed color.",
                before=before, after=after,
                details={"occurrences": len(grp),
                         "boxes": [rect_list(e.rect) for _, e in grp[:MAX_BOXES]],
                         "baseline_boxes": [rect_list(d.rect) for d, _ in grp[:MAX_BOXES]]},
                b_page0=b0, b_bbox=union_rects(d.rect for d, _ in grp),
                c_page0=c0, c_bbox=union_rects(e.rect for _, e in grp),
            ))

        page_area = max(1.0, cpage.rect.width * cpage.rect.height)
        for side, items in (("removed", only_a), ("added", only_b)):
            if not items:
                continue
            clusters = cluster_rects(items)
            if len(clusters) > MAX_REGIONS_PER_PAGE:
                rect = union_rects(r for r, _ in clusters)
                out.append(self._drawing_region(ctx, side, b0, c0, rect, items, page_area,
                                                boxes=[r for r, _ in clusters]))
            else:
                for rect, members in clusters:
                    out.append(self._drawing_region(ctx, side, b0, c0, rect, members, page_area))
        return out

    def _drawing_region(self, ctx: AnalyzerContext, side: str, b0: int, c0: int, rect: fitz.Rect,
                        members: list[Drawing], page_area: float, boxes: list[fitz.Rect] | None = None
                        ) -> Difference:
        summary = {
            "paths": len(members),
            "path_items": sum(m.items for m in members),
            "types": sorted({m.type for m in members}),
            "stroke_colors": sorted({m.color for m in members if m.color})[:20],
            "fill_colors": sorted({m.fill for m in members if m.fill})[:20],
        }
        area_ratio = (rect.width * rect.height) / page_area if rect is not None else 0.0
        severity = "major" if area_ratio > 0.05 else "minor"
        details: dict[str, Any] = {"area_ratio": round(area_ratio, 5),
                                   "boxes": [rect_list(m.rect) for m in members[:MAX_BOXES]]}
        if boxes is not None:
            details["boxes"] = [rect_list(r) for r in boxes[:MAX_BOXES]]
            details["regions"] = len(boxes)
        if side == "added":
            return make_diff(
                ctx, analyzer=self.name, category=CATEGORY, change_type="added", severity=severity,
                title="Vector graphics added",
                description=f"{len(members)} vector path(s) exist only on candidate page {c0 + 1}.",
                before=None, after=summary, details=details,
                b_page0=b0, c_page0=c0, c_bbox=rect,
            )
        return make_diff(
            ctx, analyzer=self.name, category=CATEGORY, change_type="removed", severity=severity,
            title="Vector graphics removed",
            description=f"{len(members)} vector path(s) exist only on baseline page {b0 + 1}.",
            before=summary, after=None, details=details,
            b_page0=b0, b_bbox=rect, c_page0=c0,
        )

    # ------------------------------------------------------------------ #
    def _embedded(self, ctx: AnalyzerContext) -> list[Difference]:
        A = collect_embedded_files(ctx.baseline.fitz)
        B = collect_embedded_files(ctx.candidate.fitz)
        if not A and not B:
            return []
        out: list[Difference] = []
        bmap = {f.key: f for f in B}
        matched_b: set[str] = set()
        unmatched_a: list[EmbeddedFile] = []
        for a in A:
            b = bmap.get(a.key)
            if b is None:
                unmatched_a.append(a)
                continue
            matched_b.add(b.key)
            d = self._embedded_change(ctx, a, b)
            if d is not None:
                out.append(d)
        rest_b = [b for b in B if b.key not in matched_b]
        # renamed: identical content under another name
        for a in list(unmatched_a):
            for b in rest_b:
                if a.sha256 == b.sha256 and a.source == b.source:
                    out.append(make_diff(
                        ctx, analyzer=self.name, category=CATEGORY, change_type="modified", severity="minor",
                        title="Embedded file renamed",
                        description=f"'{a.name}' \u2192 '{b.name}' (identical content).",
                        before=a.props(), after=b.props(), details={"sha256": a.sha256},
                        b_page0=a.page, b_bbox=a.bbox, c_page0=b.page, c_bbox=b.bbox,
                        b_path=a.path, c_path=b.path,
                    ))
                    unmatched_a.remove(a)
                    rest_b.remove(b)
                    break
        for a in unmatched_a:
            out.append(make_diff(
                ctx, analyzer=self.name, category=CATEGORY, change_type="removed", severity="major",
                title=f"Embedded file removed: {a.name}",
                description=f"{a.source} '{a.name}' ({a.size} bytes) exists only in the baseline.",
                before=a.props(), after=None, details={"source": a.source},
                b_page0=a.page, b_bbox=a.bbox, b_path=a.path,
            ))
        for b in rest_b:
            out.append(make_diff(
                ctx, analyzer=self.name, category=CATEGORY, change_type="added", severity="major",
                title=f"Embedded file added: {b.name}",
                description=f"{b.source} '{b.name}' ({b.size} bytes) exists only in the candidate.",
                before=None, after=b.props(), details={"source": b.source},
                c_page0=b.page, c_bbox=b.bbox, c_path=b.path,
            ))
        return out

    def _embedded_change(self, ctx: AnalyzerContext, a: EmbeddedFile, b: EmbeddedFile) -> Difference | None:
        pa, pb = a.props(), b.props()
        changed = [k for k in pa if pa[k] != pb[k]]
        if not changed:
            return None
        content = a.sha256 != b.sha256
        title = f"Embedded file content changed: {a.name}" if content else f"Embedded file metadata changed: {a.name}"
        return make_diff(
            ctx, analyzer=self.name, category=CATEGORY, change_type="modified",
            severity="major" if content else "minor", title=title,
            description=f"{a.source} '{a.name}' differs in: {', '.join(changed)}.",
            before={k: pa[k] for k in changed}, after={k: pb[k] for k in changed},
            details={"changed": changed, "baseline": pa, "candidate": pb},
            b_page0=a.page, b_bbox=a.bbox, c_page0=b.page, c_bbox=b.bbox, b_path=a.path, c_path=b.path,
        )


def _fmt_colors(c: dict[str, str | None]) -> str:
    parts = []
    if c.get("stroke"):
        parts.append(f"stroke {c['stroke']}")
    if c.get("fill"):
        parts.append(f"fill {c['fill']}")
    return ", ".join(parts) or "none"
