"""Text analyzer.

For every aligned page pair that exists in both documents the analyzer:

* extracts words with ``page.get_text("words", sort=False)`` and maps their
  boxes into DISPLAY space (PyMuPDF returns text geometry in *unrotated* page
  coordinates, verified empirically for words/dict/rawdict/texttrace on a
  rotated page),
* diffs normalized tokens with ``difflib.SequenceMatcher(autojunk=False)`` and
  emits one Difference per non-equal opcode (insert=added, delete=removed,
  replace=modified).  Runs spanning several lines get one box per line in
  ``details["boxes"]``; ``replace`` opcodes carry a char-level diff in
  ``details["char_diff"]``,
* detects pure reading-order changes (same word multiset, different sequence),
* detects text anomalies (invisible / transparent / hidden / off-page /
  microscopic text, font-encoding tricks) present in one document only,
* handles image-only (scanned) pages with optional OCR (pytesseract) and a
  graceful fallback when OCR is disabled or unavailable.

``ctx.metrics["text_similarity"]`` is set to the word-count weighted similarity
over all aligned rows (unmatched pages count as similarity 0).
"""
from __future__ import annotations

import logging
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Any, Iterable

try:
    import pymupdf as fitz  # type: ignore
except ImportError:  # pragma: no cover
    import fitz  # type: ignore

from app.analyzers.base import (
    AnalyzerContext,
    BaseAnalyzer,
    clamp_to_page_edge,
    contents_text,
    contents_textpage,
    contents_texttrace,
    doc_cache,
    make_diff,
    map_display_rect,
    page_display_rect,
    to_display,
)
from app.models.schema import Difference

log = logging.getLogger(__name__)

ANALYZER_NAME = "text"

# Evidence text is capped to keep reports manageable.
MAX_EVIDENCE_CHARS = 4000
# Char-level diffs are only computed for reasonably small replacements.
MAX_CHAR_DIFF_CHARS = 6000
# Maximum per-line boxes stored in details["boxes"].
MAX_BOXES = 200
# Width (points) of the caret box marking an insertion/deletion point on the
# side where the text does not exist.
CARET_WIDTH = 2.0

# Characters removed during token normalization (zero-width / soft hyphen / BOM).
_INVISIBLE_CHARS = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"), None)


# --------------------------------------------------------------------------- #
# Generic helpers (also used by typography.py)
# --------------------------------------------------------------------------- #
def normalize_token(text: str) -> str:
    """Normalize a token for comparison (NFKC, strip zero-width characters)."""
    if not text:
        return ""
    t = unicodedata.normalize("NFKC", text).translate(_INVISIBLE_CHARS)
    return t.strip()


def rect_list(r: fitz.Rect | Iterable[float]) -> list[float]:
    """Rect -> rounded [x0, y0, x1, y1] list (JSON friendly)."""
    r = fitz.Rect(r)
    return [round(r.x0, 2), round(r.y0, 2), round(r.x1, 2), round(r.y1, 2)]


def union_rects(rects: Iterable[fitz.Rect]) -> fitz.Rect | None:
    out: fitz.Rect | None = None
    for r in rects:
        r = fitz.Rect(r)
        if out is None:
            out = fitz.Rect(r)
        else:
            out |= r
    return out


def display_rect(page: fitz.Page, rect: Any) -> fitz.Rect:
    """Unrotated page coordinates -> display space (no-op for rotation 0)."""
    r = fitz.Rect(rect)
    if not page.rotation:
        return r
    return fitz.Rect(to_display(page, r))


def snippet(text: str, limit: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def cap_text(text: str, limit: int = MAX_EVIDENCE_CHARS) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + "\u2026", True


def char_diff(a: str, b: str) -> list[list[str]] | None:
    """Char-level opcodes as [op, a_text, b_text] (op in equal/insert/delete/replace)."""
    if len(a) + len(b) > MAX_CHAR_DIFF_CHARS:
        return None
    sm = SequenceMatcher(None, a, b, autojunk=False)
    return [[op, a[i1:i2], b[j1:j2]] for op, i1, i2, j1, j2 in sm.get_opcodes()]


def line_boxes(words: list["Word"]) -> list[fitz.Rect]:
    """Split a run of words into one box per text line.

    Consecutive words sharing the extractor's (block, line) key are merged; the
    key is orientation independent, so this also works on rotated pages.
    """
    boxes: list[fitz.Rect] = []
    current_key: Any = object()
    for w in words:
        if boxes and w.line_key == current_key:
            boxes[-1] |= w.bbox
        else:
            boxes.append(fitz.Rect(w.bbox))
            current_key = w.line_key
    return boxes


# --------------------------------------------------------------------------- #
# Word extraction
# --------------------------------------------------------------------------- #
@dataclass
class Word:
    text: str  # normalized token
    raw: str
    bbox: fitz.Rect  # display space
    line_key: tuple = ()


# Annotation types whose appearance text is owned by the interactive analyzer
# (form field values, free-text callouts, stamps).  MuPDF's default text
# extraction runs annotation appearance streams too; the text analyzers
# therefore extract from the *page contents only* (``contents_textpage``).
# The rect-based exclusion below is only a fallback for when that low-level
# path is unavailable (it would also hide page text under a widget).
_EXCLUDED_ANNOT_TYPES = {
    getattr(fitz, "PDF_ANNOT_FREE_TEXT", 2),
    getattr(fitz, "PDF_ANNOT_STAMP", 13),
    getattr(fitz, "PDF_ANNOT_WIDGET", 20),
}


def annotation_text_rects(page: fitz.Page) -> list[fitz.Rect]:
    """UNROTATED rects of widgets / free-text / stamp annotations on ``page``."""
    rects: list[fitz.Rect] = []
    try:
        for annot in page.annots():
            if annot.type[0] in _EXCLUDED_ANNOT_TYPES:
                rects.append(fitz.Rect(annot.rect))
    except Exception:
        pass
    try:
        for widget in page.widgets():
            rects.append(fitz.Rect(widget.rect))
    except Exception:
        pass
    return rects


def in_rects(rect: Any, rects: list[fitz.Rect]) -> bool:
    """True if the center of ``rect`` (same coordinate space) lies in any of ``rects``."""
    if not rects:
        return False
    r = fitz.Rect(rect)
    p = fitz.Point((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2)
    return any(x.contains(p) for x in rects)


def extract_words(page: fitz.Page, sort: bool = False) -> list[Word]:
    out: list[Word] = []
    excluded: list[fitz.Rect] = []
    try:
        tp = contents_textpage(page, fitz.TEXTFLAGS_WORDS)
        if tp is not None:
            raw_words = page.get_text("words", sort=sort, textpage=tp)
        else:  # pragma: no cover - low-level API unavailable
            raw_words = page.get_text("words", sort=sort)
            excluded = annotation_text_rects(page)
    except Exception:  # pragma: no cover - corrupted content streams
        log.exception("get_text(words) failed")
        return out
    for x0, y0, x1, y1, txt, block, line, _wno in raw_words:
        tok = normalize_token(txt)
        if not tok:
            continue
        if excluded and in_rects((x0, y0, x1, y1), excluded):
            continue
        out.append(Word(tok, txt, display_rect(page, (x0, y0, x1, y1)), (block, line)))
    return out


def cached_words(ld: Any, page_index: int, sort: bool = False) -> list[Word]:
    """``extract_words`` memoised per document (see ``doc_cache``)."""
    memo = doc_cache(ld, "text_words")
    key = (int(page_index), bool(sort))
    hit = memo.get(key)
    if hit is None:
        hit = memo[key] = extract_words(ld.fitz[page_index], sort=sort)
    return list(hit)


@lru_cache(maxsize=1)
def ocr_available() -> bool:
    """True when pytesseract and the Tesseract binary are both usable."""
    try:
        import pytesseract  # type: ignore

        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


def ocr_words(ctx: AnalyzerContext, ld: Any, page_index: int) -> list[Word]:
    """OCR a rendered page; returns words in display-space points."""
    import pytesseract  # type: ignore

    dpi = max(int(ctx.options.dpi), 200)
    img = ctx.renderer.render(ld, page_index, dpi=dpi)
    scale = ctx.renderer.page_scale(ld, page_index, dpi)
    data = pytesseract.image_to_data(img, output_type=pytesseract.Output.DICT)
    out: list[Word] = []
    n = len(data.get("text", []))
    for i in range(n):
        txt = data["text"][i]
        tok = normalize_token(txt or "")
        if not tok:
            continue
        try:
            conf = float(data["conf"][i])
        except (TypeError, ValueError):
            conf = -1.0
        if conf < 0:
            continue
        x, y, w, h = (data["left"][i], data["top"][i], data["width"][i], data["height"][i])
        bbox = fitz.Rect(x / scale, y / scale, (x + w) / scale, (y + h) / scale)
        key = (data["block_num"][i], data["par_num"][i], data["line_num"][i])
        out.append(Word(tok, txt, bbox, key))
    return out


# --------------------------------------------------------------------------- #
# Anomaly detection
# --------------------------------------------------------------------------- #
ANOMALY_LABELS = {
    "render_invisible": "Invisible text (render mode 3/7)",
    "transparent": "Transparent text (opacity 0)",
    "not_visible": "Text not visible when rendered (same color as background or covered)",
    "outside_page": "Text outside the visible page area",
    "microscopic": "Microscopic text (font size < 1pt)",
    "replacement_char": "Unmappable glyphs (U+FFFD replacement characters)",
    "private_use": "Private Use Area characters in text",
    "control_char": "Control characters in extracted text",
    "glyph_mapping": "Inconsistent glyph-to-Unicode mapping (font encoding trick)",
    "glyph_count": "Extracted text does not match number of drawn glyphs",
}
ANOMALY_SEVERITY = {
    "render_invisible": "major",
    "transparent": "major",
    "not_visible": "major",
    "outside_page": "major",
    "microscopic": "major",
    "replacement_char": "minor",
    "private_use": "minor",
    "control_char": "minor",
    "glyph_mapping": "major",
    "glyph_count": "minor",
}


@dataclass
class AnomalyItem:
    kind: str
    text: str
    bbox: fitz.Rect | None
    info: dict[str, Any] = field(default_factory=dict)


def _is_pua(cp: int) -> bool:
    return 0xE000 <= cp <= 0xF8FF or 0xF0000 <= cp <= 0xFFFFD or 0x100000 <= cp <= 0x10FFFD


def _luminance(color: Any) -> float | None:
    try:
        c = [float(v) for v in color]
    except Exception:
        return None
    if len(c) == 1:
        return c[0]
    if len(c) == 3:
        return 0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]
    if len(c) == 4:
        cy, m, y, k = c
        return (1 - k) * (1 - (0.299 * cy + 0.587 * m + 0.114 * y))
    return None


def _color_hex(color: Any) -> str | None:
    try:
        c = [float(v) for v in color]
    except Exception:
        return None
    if len(c) == 1:
        c = [c[0]] * 3
    elif len(c) == 4:
        cy, m, y, k = c
        c = [(1 - cy) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k)]
    if len(c) != 3:
        return None
    return "#" + "".join(f"{max(0, min(255, round(v * 255))):02x}" for v in c)


def _region_uniform(img: Any, rect: fitz.Rect, scale: float) -> bool | None:
    """True if the rendered pixels inside ``rect`` are (nearly) uniform."""
    try:
        import numpy as np
    except Exception:  # pragma: no cover
        return None
    h, w = img.shape[:2]
    x0 = int(max(0, rect.x0 * scale + 1))
    y0 = int(max(0, rect.y0 * scale + 1))
    x1 = int(min(w, rect.x1 * scale - 1))
    y1 = int(min(h, rect.y1 * scale - 1))
    if x1 - x0 < 2 or y1 - y0 < 2:
        return None
    crop = np.asarray(img[y0:y1, x0:x1], dtype=np.float32)
    if crop.ndim == 3:
        crop = crop.mean(axis=2)
    return float(crop.std()) < 1.5 and float(crop.max() - crop.min()) < 12


def page_anomalies(ctx: AnalyzerContext, ld: Any, page_index: int) -> list[AnomalyItem]:
    """Collect text anomalies of one page (display-space boxes)."""
    page = ld.fitz[page_index]
    items: list[AnomalyItem] = []
    excluded: list[fitz.Rect] = []
    traces = contents_texttrace(page)
    if traces is None:  # pragma: no cover - low-level API unavailable
        try:
            traces = page.get_texttrace()
        except Exception:
            log.debug("get_texttrace failed on page %s", page_index, exc_info=True)
            traces = []
        excluded = annotation_text_rects(page)
    page_rect = page.rect
    glyph_map: dict[str, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
    visible_glyphs = 0
    render_candidates: list[tuple[str, fitz.Rect, dict]] = []
    image_rects: list[fitz.Rect] | None = None

    for span in traces:
        chars = span.get("chars") or []
        if excluded and span.get("bbox") is not None and in_rects(span["bbox"], excluded):
            continue
        text = "".join(chr(c[0]) if isinstance(c[0], int) and c[0] >= 0 else "\ufffd" for c in chars)
        stripped = text.strip()
        try:
            bbox = display_rect(page, span.get("bbox"))
        except Exception:
            bbox = None
        font = str(span.get("font", ""))
        size = float(span.get("size", 0) or 0)
        info = {"font": font, "size": round(size, 3)}
        span_type = span.get("type", 0)
        opacity = span.get("opacity", 1.0)
        if opacity is None:
            opacity = 1.0
        outside = False
        if bbox is not None:
            if bbox.is_empty:  # zero-area rects never "intersect": use the corner point
                outside = not page_rect.contains(fitz.Point(bbox.x0, bbox.y0))
            else:
                outside = not bbox.intersects(page_rect)

        if not outside:
            visible_glyphs += sum(1 for c in chars if isinstance(c[0], int) and c[0] > 32)
        for c in chars:
            cp, gid = c[0], c[1]
            if isinstance(cp, int) and isinstance(gid, int) and cp > 32 and gid > 0:
                glyph_map[font][gid].add(cp)

        if not stripped:
            continue
        if span_type == 3:
            items.append(AnomalyItem("render_invisible", stripped, bbox, dict(info, render_mode=3)))
        elif float(opacity) <= 0.0:
            items.append(AnomalyItem("transparent", stripped, bbox, info))
        elif outside:
            items.append(AnomalyItem("outside_page", stripped, bbox, info))
        elif 0 < size < 1.0:
            items.append(AnomalyItem("microscopic", stripped, bbox, info))
        elif bbox is not None and len(stripped) >= 2 and span_type in (0, 1):
            # Every painted span is checked against the rendering: light text
            # on a light background, text under raster images and dark text
            # covered by an opaque vector shape (e.g. a white rectangle) all
            # leave a uniform region.  Renders are cached, so this is cheap.
            info2 = dict(info, color=_color_hex(span.get("color", ())))
            render_candidates.append((stripped, bbox, info2))

        if "\ufffd" in text:
            items.append(AnomalyItem("replacement_char", stripped, bbox, info))
        if any(_is_pua(ord(ch)) for ch in text):
            items.append(AnomalyItem("private_use", stripped, bbox, info))
        if any(ord(ch) < 32 and ch not in "\t\n\r" for ch in text):
            items.append(AnomalyItem("control_char", stripped.encode("unicode_escape").decode("ascii"), bbox, info))

    # Text that is drawn but invisible in the rendering (white-on-white, covered)
    if render_candidates:
        try:
            img = ctx.renderer.render(ld, page_index, copy=False)
            scale = ctx.renderer.page_scale(ld, page_index)
            for stripped, bbox, info in render_candidates:
                if _region_uniform(img, bbox, scale):
                    items.append(AnomalyItem("not_visible", stripped, bbox, info))
        except Exception:
            log.debug("render for visibility check failed", exc_info=True)

    # Same glyph of the same font mapped to different Unicode values
    for font, gmap in glyph_map.items():
        for gid, cps in gmap.items():
            if len(cps) > 1:
                chars = "".join(sorted(chr(c) for c in cps))
                items.append(AnomalyItem("glyph_mapping", f"{font}: glyph {gid} -> {chars!r}", None,
                                         {"font": font, "glyph": gid, "unicode": [f"U+{c:04X}" for c in sorted(cps)]}))

    # Clip-only text (render mode 7) is never painted and does not appear in
    # the texttrace at all; MuPDF reports it as a "clipped" span (char flag
    # FZ_STEXT_CLIPPED) with no matching filled/stroked span.
    clip_only = _clip_only_spans(page)
    for stripped, bbox, info, nglyphs in clip_only:
        visible_glyphs += nglyphs
        items.append(AnomalyItem("render_invisible", stripped, bbox, dict(info, render_mode=7)))

    # Extracted text vs. drawn glyph count
    try:
        extracted = sum(1 for ch in contents_text(page, "text") if not ch.isspace())
    except Exception:
        extracted = visible_glyphs
    diff = abs(extracted - visible_glyphs)
    if diff >= 5 and diff > 0.1 * max(extracted, visible_glyphs):
        items.append(AnomalyItem("glyph_count", "", None,
                                 {"extracted_chars": extracted, "drawn_glyphs": visible_glyphs}))
    return items


_STEXT_FILLED = 16
_STEXT_STROKED = 32
_STEXT_CLIPPED = 64


def _clip_only_spans(page: fitz.Page) -> list[tuple[str, fitz.Rect, dict, int]]:
    """Spans used only as a clipping path (Tr 7): present in the text layer, never painted."""
    out: list[tuple[str, fitz.Rect, dict, int]] = []
    try:
        data = contents_text(page, "dict")
    except Exception:
        return out
    painted: set[tuple[str, int, int]] = set()
    clipped: list[dict] = []
    for block in data.get("blocks", []):
        for line in block.get("lines", []) or []:
            for span in line.get("spans", []) or []:
                cf = span.get("char_flags")
                if cf is None:  # older PyMuPDF: no render-mode information
                    return out
                text = (span.get("text") or "").strip()
                if not text:
                    continue
                key = (text, int(round(span["bbox"][0])), int(round(span["bbox"][1])))
                if cf & _STEXT_CLIPPED:
                    clipped.append(span)
                elif cf & (_STEXT_FILLED | _STEXT_STROKED):
                    painted.add(key)
    for span in clipped:
        text = (span.get("text") or "").strip()
        key = (text, int(round(span["bbox"][0])), int(round(span["bbox"][1])))
        if key in painted or len(text) < 1:
            continue
        info = {"font": str(span.get("font", "")), "size": round(float(span.get("size", 0) or 0), 3)}
        out.append((text, display_rect(page, span["bbox"]), info, sum(1 for ch in text if not ch.isspace())))
    return out


def _page_image_rects(page: fitz.Page) -> list[fitz.Rect]:
    rects: list[fitz.Rect] = []
    try:
        for info in page.get_image_info():
            rects.append(display_rect(page, info["bbox"]))
    except Exception:
        pass
    return rects


# --------------------------------------------------------------------------- #
# Analyzer
# --------------------------------------------------------------------------- #
class TextAnalyzer(BaseAnalyzer):
    name = ANALYZER_NAME

    def analyze(self, ctx: AnalyzerContext) -> list[Difference]:
        diffs: list[Difference] = []
        total_weight = 0.0
        weighted_ratio = 0.0
        skipped_pages = 0
        ocr_warned = False
        rows = ctx.alignment
        n_rows = max(1, len(rows))
        anomaly_cache: dict[tuple[str, int], list[AnomalyItem]] = {}

        def anomalies(ld: Any, idx: int) -> list[AnomalyItem]:
            key = (ld.doc_id, idx)
            if key not in anomaly_cache:
                memo = doc_cache(ld, "text_anomalies")
                mkey = (idx, int(ctx.options.dpi))
                if mkey not in memo:
                    try:
                        memo[mkey] = page_anomalies(ctx, ld, idx)
                    except Exception:
                        log.exception("anomaly detection failed")
                        memo[mkey] = []
                anomaly_cache[key] = memo[mkey]
            return anomaly_cache[key]

        for i, row in enumerate(rows):
            ctx.progress(i / n_rows, f"text: aligned row {i + 1}/{len(rows)}")
            b0, c0 = row.baseline_page, row.candidate_page
            if b0 is None and c0 is None:
                continue
            if b0 is None or c0 is None:
                # Unmatched page: counts as 0 similarity, anomalies are one-sided.
                ld = ctx.candidate if b0 is None else ctx.baseline
                idx = c0 if b0 is None else b0
                words = cached_words(ld, idx)
                total_weight += len(words)
                diffs.extend(self._anomaly_diffs(ctx, b0, c0,
                                                 anomalies(ctx.baseline, b0) if b0 is not None else [],
                                                 anomalies(ctx.candidate, c0) if c0 is not None else []))
                continue

            bpage = ctx.baseline.fitz[b0]
            cpage = ctx.candidate.fitz[c0]
            wa = cached_words(ctx.baseline, b0)
            wb = cached_words(ctx.candidate, c0)
            a_img_only = self._image_only(ctx.baseline, b0, wa, wb)
            b_img_only = self._image_only(ctx.candidate, c0, wb, wa)
            confidence = 1.0
            if a_img_only or b_img_only:
                if ctx.options.ocr and ocr_available():
                    try:
                        # OCR words are merged with any native text (Bates
                        # numbers, stamps) present on the scanned page.
                        if a_img_only:
                            wa = _merge_ocr_words(ocr_words(ctx, ctx.baseline, b0), wa)
                        if b_img_only:
                            wb = _merge_ocr_words(ocr_words(ctx, ctx.candidate, c0), wb)
                        confidence = 0.7
                    except Exception as exc:  # OCR failure -> fallback
                        log.warning("OCR failed: %s", exc)
                        diffs.append(self._skipped_diff(ctx, b0, c0, f"OCR failed: {exc}"))
                        skipped_pages += 1
                        continue
                else:
                    if not ocr_warned:
                        reason = ("OCR disabled in options" if not ctx.options.ocr
                                  else "OCR unavailable (pytesseract/Tesseract not installed)")
                        ctx.warnings.append(f"text: image-only page(s) without text layer were not "
                                            f"compared textually ({reason}).")
                        ocr_warned = True
                    diffs.append(self._skipped_diff(ctx, b0, c0, "OCR disabled" if not ctx.options.ocr
                                                    else "OCR unavailable"))
                    skipped_pages += 1
                    continue

            ratio, page_diffs = self._diff_page(ctx, b0, c0, bpage, cpage, wa, wb, confidence)
            weight = max(len(wa), len(wb))
            total_weight += weight
            weighted_ratio += ratio * weight
            diffs.extend(page_diffs)
            diffs.extend(self._anomaly_diffs(ctx, b0, c0, anomalies(ctx.baseline, b0),
                                             anomalies(ctx.candidate, c0)))

        if total_weight > 0:
            ctx.metrics["text_similarity"] = round(weighted_ratio / total_weight, 6)
        elif skipped_pages == 0:
            ctx.metrics["text_similarity"] = 1.0
        ctx.progress(1.0, "text: done")
        return diffs

    # ------------------------------------------------------------------ #
    @staticmethod
    def _image_only(ld: Any, idx: int, words: list[Word], other_words: list[Word] | None = None) -> bool:
        """True when the page's text content is (essentially) only in raster form.

        A scanned page stays image-only when it carries a few digital words
        (Bates number, stamp, page number): the loader's ``is_scanned`` flag
        is trusted, and a page dominated by one large image whose native text
        is tiny compared with the other side is treated the same way.
        """
        try:
            if ld.info.pages and ld.info.pages[idx].is_scanned:
                return True
        except Exception:
            pass
        if not words:
            try:
                return bool(ld.fitz[idx].get_images(full=False))
            except Exception:
                return False
        other_n = len(other_words or [])
        if len(words) <= SCAN_MAX_NATIVE_WORDS and other_n >= 4 * len(words) and other_n >= 20:
            return _page_image_coverage(ld.fitz[idx]) >= 0.60
        return False

    def _skipped_diff(self, ctx: AnalyzerContext, b0: int, c0: int, reason: str) -> Difference:
        bp, cp = ctx.baseline.fitz[b0], ctx.candidate.fitz[c0]
        return make_diff(
            ctx, analyzer=self.name, category="text", change_type="modified", severity="info",
            title="Text comparison skipped: image-only page",
            description=(f"Baseline page {b0 + 1} / candidate page {c0 + 1} has no text layer; "
                         f"text was not compared ({reason}). Enable OCR (requires Tesseract) to compare."),
            details={"reason": reason},
            b_page0=b0, b_bbox=bp.rect, c_page0=c0, c_bbox=cp.rect, confidence=0.5,
        )

    # ------------------------------------------------------------------ #
    def _diff_page(self, ctx: AnalyzerContext, b0: int, c0: int, bpage: fitz.Page, cpage: fitz.Page,
                   wa: list[Word], wb: list[Word], confidence: float) -> tuple[float, list[Difference]]:
        ta = [w.text for w in wa]
        tb = [w.text for w in wb]
        if ta == tb:
            return 1.0, []
        if not ta and not tb:
            return 1.0, []

        out: list[Difference] = []
        if Counter(ta) == Counter(tb):
            if _same_positions(wa, wb, max(1.0, float(ctx.options.position_tolerance))):
                # Same words at the same places, only the content-stream
                # sequence differs -> reading order changed.
                out.append(self._reading_order_diff(ctx, b0, c0, wa, wb, confidence))
                return 1.0, out
            # Words physically moved (e.g. values swapped between lines): this
            # is a content change, diffed in visual (sorted) order below.
            wa = cached_words(ctx.baseline, b0, sort=True) if confidence == 1.0 else _sort_visual(wa)
            wb = cached_words(ctx.candidate, c0, sort=True) if confidence == 1.0 else _sort_visual(wb)
            ta, tb = [w.text for w in wa], [w.text for w in wb]
            sm = SequenceMatcher(None, ta, tb, autojunk=False)
            ratio = sm.ratio()
            order = "visual"
        else:
            sm = SequenceMatcher(None, ta, tb, autojunk=False)
            ratio = sm.ratio()
            order = "content-stream"
            if ratio < 0.9 and confidence == 1.0:
                # Content-stream order may differ although layout is the same:
                # try the visual order and keep whichever aligns better.
                sa, sb = cached_words(ctx.baseline, b0, sort=True), cached_words(ctx.candidate, c0, sort=True)
                sm2 = SequenceMatcher(None, [w.text for w in sa], [w.text for w in sb], autojunk=False)
                r2 = sm2.ratio()
                if r2 > ratio + 0.02:
                    wa, wb, sm, ratio, order = sa, sb, sm2, r2, "visual"

        for op, i1, i2, j1, j2 in sm.get_opcodes():
            if op == "equal":
                continue
            out.append(self._opcode_diff(ctx, b0, c0, op, wa, wb, i1, i2, j1, j2, order, confidence))
        return ratio, out

    def _opcode_diff(self, ctx: AnalyzerContext, b0: int, c0: int, op: str, wa: list[Word], wb: list[Word],
                     i1: int, i2: int, j1: int, j2: int, order: str, confidence: float) -> Difference:
        a_words, b_words = wa[i1:i2], wb[j1:j2]
        a_text = " ".join(w.raw for w in a_words)
        b_text = " ".join(w.raw for w in b_words)
        a_boxes = line_boxes(a_words)
        b_boxes = line_boxes(b_words)
        details: dict[str, Any] = {
            "word_count_before": len(a_words),
            "word_count_after": len(b_words),
            "token_range_before": [i1, i2],
            "token_range_after": [j1, j2],
            "order": order,
        }
        if b_boxes:
            details["boxes"] = [rect_list(r) for r in b_boxes[:MAX_BOXES]]
        if a_boxes:
            details["baseline_boxes"] = [rect_list(r) for r in a_boxes[:MAX_BOXES]]

        b_bbox = union_rects(a_boxes)
        c_bbox = union_rects(b_boxes)
        if b_bbox is None:
            b_bbox = _caret(wa, i1)
            details["baseline_anchor"] = True
        if c_bbox is None:
            c_bbox = _caret(wb, j1)
            details["candidate_anchor"] = True

        if op == "insert":
            change_type, title = "added", f'Text added: "{snippet(b_text)}"'
            description = f"{len(b_words)} word(s) added on candidate page {c0 + 1}."
        elif op == "delete":
            change_type, title = "removed", f'Text removed: "{snippet(a_text)}"'
            description = f"{len(a_words)} word(s) removed from baseline page {b0 + 1}."
        else:
            change_type = "modified"
            title = f'Text changed: "{snippet(a_text, 40)}" \u2192 "{snippet(b_text, 40)}"'
            description = (f"{len(a_words)} word(s) on baseline page {b0 + 1} replaced by "
                           f"{len(b_words)} word(s) on candidate page {c0 + 1}.")
            cd = char_diff(a_text, b_text)
            if cd is not None:
                details["char_diff"] = cd

        before, t1 = cap_text(a_text) if a_words else (None, False)
        after, t2 = cap_text(b_text) if b_words else (None, False)
        if t1 or t2:
            details["truncated"] = True
        return make_diff(
            ctx, analyzer=self.name, category="text", change_type=change_type, severity="critical",
            title=title, description=description, before=before, after=after, details=details,
            b_page0=b0, b_bbox=b_bbox, c_page0=c0, c_bbox=c_bbox, confidence=confidence,
        )

    def _reading_order_diff(self, ctx: AnalyzerContext, b0: int, c0: int, wa: list[Word], wb: list[Word],
                            confidence: float) -> Difference:
        ta = [w.text for w in wa]
        tb = [w.text for w in wb]
        sm = SequenceMatcher(None, ta, tb, autojunk=False)
        moved_a: list[Word] = []
        moved_b: list[Word] = []
        for op, i1, i2, j1, j2 in sm.get_opcodes():
            if op != "equal":
                moved_a.extend(wa[i1:i2])
                moved_b.extend(wb[j1:j2])
        a_text, _ = cap_text(" ".join(w.raw for w in wa), 2000)
        b_text, _ = cap_text(" ".join(w.raw for w in wb), 2000)
        details = {
            "word_count": len(ta),
            "moved_words": len(moved_b),
            "block_order_before": _block_sequence(wa),
            "block_order_after": _block_sequence(wb),
            "boxes": [rect_list(r) for r in line_boxes(moved_b)[:MAX_BOXES]],
            "baseline_boxes": [rect_list(r) for r in line_boxes(moved_a)[:MAX_BOXES]],
        }
        return make_diff(
            ctx, analyzer=self.name, category="text", change_type="modified", severity="major",
            title="Reading order changed",
            description=(f"Baseline page {b0 + 1} and candidate page {c0 + 1} contain the same words but "
                         f"the extraction (reading) order differs for {len(moved_b)} word(s)."),
            before=a_text, after=b_text, details=details,
            b_page0=b0, b_bbox=union_rects(w.bbox for w in moved_a) or ctx.baseline.fitz[b0].rect,
            c_page0=c0, c_bbox=union_rects(w.bbox for w in moved_b) or ctx.candidate.fitz[c0].rect,
            confidence=confidence,
        )

    # ------------------------------------------------------------------ #
    def _anomaly_diffs(self, ctx: AnalyzerContext, b0: int | None, c0: int | None,
                       a_items: list[AnomalyItem], b_items: list[AnomalyItem]) -> list[Difference]:
        out: list[Difference] = []
        a_keys = Counter((it.kind, normalize_token(it.text)) for it in a_items)
        b_keys = Counter((it.kind, normalize_token(it.text)) for it in b_items)
        only_b = _subtract_items(b_items, a_keys)
        only_a = _subtract_items(a_items, b_keys)
        for side, items in (("candidate", only_b), ("baseline", only_a)):
            by_kind: dict[str, list[AnomalyItem]] = defaultdict(list)
            for it in items:
                by_kind[it.kind].append(it)
            for kind, group in by_kind.items():
                out.append(self._make_anomaly(ctx, side, kind, group, b0, c0))
        return out

    def _make_anomaly(self, ctx: AnalyzerContext, side: str, kind: str, group: list[AnomalyItem],
                      b0: int | None, c0: int | None) -> Difference:
        label = ANOMALY_LABELS.get(kind, kind)
        texts = [it.text for it in group if it.text]
        joined, truncated = cap_text(" | ".join(texts), 2000)
        boxes = [it.bbox for it in group if it.bbox is not None]
        union = union_rects(boxes)
        details: dict[str, Any] = {
            "anomaly": kind,
            "present_in": side,
            "occurrences": len(group),
            "boxes": [rect_list(r) for r in boxes[:MAX_BOXES]],
            "items": [dict(it.info, text=snippet(it.text, 200)) for it in group[:50]],
        }
        if truncated:
            details["truncated"] = True
        kwargs: dict[str, Any] = {}
        if side == "candidate":
            title = f"{label} introduced"
            description = (f"{len(group)} occurrence(s) on candidate page {(c0 or 0) + 1} that do not exist "
                           f"in the baseline.")
            kwargs.update(c_page0=c0, c_bbox=_within_page(ctx.candidate.fitz[c0], union, details) if c0 is not None else union)
            if b0 is not None:
                kwargs.update(b_page0=b0, b_bbox=_borrow_box(ctx.candidate.fitz[c0], ctx.baseline.fitz[b0], union)
                              if (union is not None and c0 is not None) else union)
            before, after = None, joined or label
        else:
            title = f"{label} removed"
            description = (f"{len(group)} occurrence(s) on baseline page {(b0 or 0) + 1} that do not exist "
                           f"in the candidate.")
            kwargs.update(b_page0=b0, b_bbox=_within_page(ctx.baseline.fitz[b0], union, details) if b0 is not None else union)
            if c0 is not None:
                kwargs.update(c_page0=c0, c_bbox=_borrow_box(ctx.baseline.fitz[b0], ctx.candidate.fitz[c0], union)
                              if (union is not None and b0 is not None) else union)
            before, after = joined or label, None
        if union is None:
            # page-level anomaly: no box, keep page references
            kwargs = {k: v for k, v in kwargs.items() if not k.endswith("bbox")}
        return make_diff(
            ctx, analyzer=self.name, category="text", change_type="anomaly",
            severity=ANOMALY_SEVERITY.get(kind, "minor"), title=title, description=description,
            before=before, after=after, details=details, **kwargs,
        )


# --------------------------------------------------------------------------- #
# small private helpers


def _within_page(page: Any, rect: Any, details: dict[str, Any] | None = None) -> Any:
    """Clip a box to its page; boxes entirely off-page are clamped to the nearest edge.

    The unclipped rect is preserved in ``details["raw_bbox"]``.
    """
    if rect is None:
        return None
    try:
        page_r = page_display_rect(page)
        r = fitz.Rect(rect)
        clipped = r & page_r
        if not clipped.is_empty and clipped == r:
            return r
        if details is not None:
            details["raw_bbox"] = rect_list(r)
        return clipped if not clipped.is_empty else clamp_to_page_edge(r, page_r)
    except Exception:  # pragma: no cover - defensive
        return rect


def _borrow_box(src_page: Any, dst_page: Any, rect: Any) -> Any:
    """Other side's box mapped onto this side's page (handles /Rotate changes)."""
    try:
        return map_display_rect(src_page, dst_page, rect)
    except Exception:  # pragma: no cover - defensive
        return rect
# --------------------------------------------------------------------------- #
def _caret(words: list[Word], index: int) -> fitz.Rect | None:
    """Thin box marking the position between words[index-1] and words[index]."""
    if not words:
        return None
    if index > 0:
        r = words[min(index, len(words)) - 1].bbox
        return fitz.Rect(r.x1, r.y0, r.x1 + CARET_WIDTH, r.y1)
    r = words[0].bbox
    return fitz.Rect(r.x0 - CARET_WIDTH, r.y0, r.x0, r.y1)


#: A scanned page may carry at most this many native words (stamps, Bates
#: numbers) and still be treated as image-only.
SCAN_MAX_NATIVE_WORDS = 15


def _page_image_coverage(page: fitz.Page) -> float:
    """Largest fraction of the page covered by a single image."""
    try:
        unrot = fitz.Rect(0, 0, page.cropbox.width, page.cropbox.height)
        area = max(unrot.get_area(), 1e-6)
        best = 0.0
        for info in page.get_image_info():
            r = fitz.Rect(info.get("bbox", (0, 0, 0, 0))) & unrot
            if r.is_valid and not r.is_empty:
                best = max(best, r.get_area() / area)
        return best
    except Exception:
        return 0.0


def _merge_ocr_words(ocr: list[Word], native: list[Word]) -> list[Word]:
    """OCR words plus native words not already recognised at the same spot."""
    if not native:
        return ocr
    merged = list(ocr)
    for w in native:
        c = fitz.Point((w.bbox.x0 + w.bbox.x1) / 2, (w.bbox.y0 + w.bbox.y1) / 2)
        if any(o.text == w.text and o.bbox.contains(c) for o in ocr):
            continue
        merged.append(w)
    return _sort_visual(merged)


def _sort_visual(words: list[Word]) -> list[Word]:
    return sorted(words, key=lambda w: (round(w.bbox.y0 / 3), w.bbox.x0))


def _same_positions(wa: list[Word], wb: list[Word], tol: float = 1.5) -> bool:
    """True if every word of ``wa`` has a same-text counterpart in ``wb`` at ~the same place."""
    if len(wa) != len(wb):
        return False
    pool: dict[str, list[fitz.Rect]] = defaultdict(list)
    for w in wb:
        pool[w.text].append(w.bbox)
    for w in wa:
        cands = pool.get(w.text)
        if not cands:
            return False
        for k, r in enumerate(cands):
            if abs(r.x0 - w.bbox.x0) <= tol and abs(r.y0 - w.bbox.y0) <= tol:
                cands.pop(k)
                break
        else:
            return False
    return True


def _block_sequence(words: list[Word]) -> list[int]:
    seq: list[int] = []
    for w in words:
        blk = w.line_key[0] if w.line_key else -1
        if not seq or seq[-1] != blk:
            seq.append(blk)
    return seq[:200]


def _subtract_items(items: list[AnomalyItem], other: Counter) -> list[AnomalyItem]:
    remaining = Counter(other)
    out: list[AnomalyItem] = []
    for it in items:
        k = (it.kind, normalize_token(it.text))
        if remaining.get(k, 0) > 0:
            remaining[k] -= 1
        else:
            out.append(it)
    return out
