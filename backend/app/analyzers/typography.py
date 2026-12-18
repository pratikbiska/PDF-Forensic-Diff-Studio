"""Typography analyzer.

Two levels of comparison:

1. Document-level font inventory (``page.get_fonts(full=True)`` over all
   pages): fonts are keyed by their base font name with the subset prefix
   (``ABCDEF+``) stripped and reported as added / removed / modified (type,
   embedding, subsetting, encoding).  Embedding changes are ``major``.

2. Span-level styling: ``page.get_text("rawdict")`` is tokenised into words
   that carry their span attributes (font, size, color, flags) and a DISPLAY
   space bbox.  Words of aligned pages are matched through the ``equal``
   opcodes of a word diff; for every matched word, font family, size
   (> 0.1pt), color, bold/italic flags and position (> position_tolerance) are
   compared.  Identical changes are aggregated document-wide into a single
   Difference with ``details["occurrences"]`` and ``details["boxes"]`` (cap
   200) so that e.g. a font swap on 300 spans yields one row.
"""
from __future__ import annotations

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

try:
    import pymupdf as fitz  # type: ignore
except ImportError:  # pragma: no cover
    import fitz  # type: ignore

from app.analyzers.base import AnalyzerContext, BaseAnalyzer, contents_textpage, doc_cache, make_diff
from app.analyzers.text import (
    annotation_text_rects,
    display_rect,
    in_rects,
    line_boxes,
    normalize_token,
    rect_list,
    snippet,
    union_rects,
)
from app.models.schema import Difference

log = logging.getLogger(__name__)

ANALYZER_NAME = "typography"
MAX_BOXES = 200
MAX_PAGE_ENTRIES = 500
SIZE_TOLERANCE = 0.1
# When a page pair has more distinct move offsets than this, the moves are
# reported as a single "text reflowed" difference for that page pair.
MAX_DISTINCT_MOVES_PER_PAGE = 8

_SUBSET_RE = re.compile(r"^[A-Z]{6}\+")

FLAG_SUPERSCRIPT = 1
FLAG_ITALIC = 2
FLAG_BOLD = 16


def strip_subset(name: str) -> str:
    return _SUBSET_RE.sub("", name or "")


def is_subset(name: str) -> bool:
    return bool(_SUBSET_RE.match(name or ""))


def style_name(flags: int, font: str = "") -> str:
    bold = bool(flags & FLAG_BOLD)
    italic = bool(flags & FLAG_ITALIC)
    if bold and italic:
        return "bold italic"
    if bold:
        return "bold"
    if italic:
        return "italic"
    return "regular"


def color_hex(color: int | None) -> str:
    if color is None:
        return "#000000"
    return f"#{int(color) & 0xFFFFFF:06x}"


# --------------------------------------------------------------------------- #
# Token extraction
# --------------------------------------------------------------------------- #
@dataclass
class Token:
    text: str
    raw: str
    bbox: fitz.Rect  # display space
    line_key: tuple
    font: str
    size: float
    color: int
    flags: int
    urect: fitz.Rect = field(default_factory=fitz.Rect)  # unrotated page space


def cached_tokens(ld: Any, page_index: int) -> list[Token]:
    """``extract_tokens`` memoised per document (baseline extracted once per job)."""
    memo = doc_cache(ld, "typo_tokens")
    hit = memo.get(int(page_index))
    if hit is None:
        hit = memo[int(page_index)] = extract_tokens(ld.fitz[page_index])
    return hit


def extract_tokens(page: fitz.Page) -> list[Token]:
    """Split rawdict spans into word tokens carrying their span style."""
    out: list[Token] = []
    excluded: list[fitz.Rect] = []
    try:
        # Page contents only: annotation/widget appearance text belongs to
        # "interactive" (and page text under a widget must not be dropped).
        tp = contents_textpage(page, fitz.TEXTFLAGS_RAWDICT)
        if tp is not None:
            data = page.get_text("rawdict", textpage=tp)
        else:  # pragma: no cover - low-level API unavailable
            data = page.get_text("rawdict")
            excluded = annotation_text_rects(page)
    except Exception:
        log.exception("rawdict extraction failed")
        return out
    rot = page.rotation % 360
    for bi, block in enumerate(data.get("blocks", [])):
        if block.get("type", 0) != 0:
            continue
        for li, line in enumerate(block.get("lines", [])):
            for span in line.get("spans", []):
                font = strip_subset(span.get("font", ""))
                size = float(span.get("size", 0) or 0)
                color = int(span.get("color", 0) or 0)
                flags = int(span.get("flags", 0) or 0)
                cur_chars: list[str] = []
                # Union of char boxes as plain floats (fitz.Rect arithmetic per
                # glyph dominated runtime); same semantics as fz_union_rect:
                # empty boxes never shrink/replace a non-empty union.
                cur: list[float] | None = None

                def flush() -> None:
                    nonlocal cur_chars, cur
                    if cur_chars and cur is not None:
                        raw = "".join(cur_chars)
                        tok = normalize_token(raw)
                        urect = fitz.Rect(cur)
                        if tok and not (excluded and in_rects(urect, excluded)):
                            drect = fitz.Rect(urect) if rot == 0 else display_rect(page, urect)
                            out.append(Token(tok, raw, drect, (bi, li),
                                             font, size, color, flags, urect))
                    cur_chars, cur = [], None

                for ch in span.get("chars", []):
                    c = ch.get("c", "")
                    if not c or c.isspace():
                        flush()
                        continue
                    x0, y0, x1, y1 = ch.get("bbox", (0.0, 0.0, 0.0, 0.0))
                    cur_chars.append(c)
                    if cur is None:
                        cur = [x0, y0, x1, y1]
                    elif x0 < x1 and y0 < y1:
                        if not (cur[0] < cur[2] and cur[1] < cur[3]):
                            cur = [x0, y0, x1, y1]
                        else:
                            if x0 < cur[0]:
                                cur[0] = x0
                            if y0 < cur[1]:
                                cur[1] = y0
                            if x1 > cur[2]:
                                cur[2] = x1
                            if y1 > cur[3]:
                                cur[3] = y1
                flush()
    return out


# --------------------------------------------------------------------------- #
# Aggregation structures
# --------------------------------------------------------------------------- #
@dataclass
class Occurrence:
    b0: int
    c0: int
    a: Token
    b: Token


@dataclass
class Group:
    kind: str
    before: Any
    after: Any
    occurrences: list[Occurrence] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass
class FontRecord:
    name: str
    basefonts: set[str] = field(default_factory=set)
    types: set[str] = field(default_factory=set)
    embedded: set[bool] = field(default_factory=set)
    subset: set[bool] = field(default_factory=set)
    encodings: set[str] = field(default_factory=set)
    pages: list[int] = field(default_factory=list)

    def props(self) -> dict[str, Any]:
        return {
            "type": sorted(self.types),
            "embedded": sorted(self.embedded),
            "subset": sorted(self.subset),
            "encoding": sorted(self.encodings),
        }


def collect_fonts(doc: fitz.Document) -> dict[str, FontRecord]:
    fonts: dict[str, FontRecord] = {}
    seen: set[tuple[int, str]] = set()
    for pno in range(doc.page_count):
        try:
            entries = doc[pno].get_fonts(full=True)
        except Exception:
            continue
        for entry in entries:
            xref, ext, ftype, basefont, name = entry[0], entry[1], entry[2], entry[3], entry[4]
            encoding = entry[5] if len(entry) > 5 else ""
            key = strip_subset(basefont) or strip_subset(name) or f"xref{xref}"
            rec = fonts.get(key)
            if rec is None:
                rec = fonts[key] = FontRecord(key)
            if (not rec.pages or rec.pages[-1] != pno) and len(rec.pages) < 1000:
                rec.pages.append(pno)
            if (xref, key) in seen:
                continue
            seen.add((xref, key))
            rec.basefonts.add(basefont or name)
            rec.types.add(str(ftype))
            rec.embedded.add(str(ext).lower() != "n/a")
            rec.subset.add(is_subset(basefont))
            rec.encodings.add(str(encoding or ""))
    return fonts


# --------------------------------------------------------------------------- #
# Analyzer
# --------------------------------------------------------------------------- #
class TypographyAnalyzer(BaseAnalyzer):
    name = ANALYZER_NAME

    def analyze(self, ctx: AnalyzerContext) -> list[Difference]:
        diffs: list[Difference] = []
        ctx.progress(0.0, "typography: fonts")
        try:
            diffs.extend(self._font_inventory(ctx))
        except Exception:
            log.exception("font inventory comparison failed")
            ctx.warnings.append("typography: font inventory comparison failed")
        diffs.extend(self._span_level(ctx))
        ctx.progress(1.0, "typography: done")
        return diffs

    # ------------------------------------------------------------------ #
    def _font_inventory(self, ctx: AnalyzerContext) -> list[Difference]:
        fa = collect_fonts(ctx.baseline.fitz)
        fb = collect_fonts(ctx.candidate.fitz)
        out: list[Difference] = []
        for key in sorted(set(fa) | set(fb)):
            a, b = fa.get(key), fb.get(key)
            path = f"fonts/{key}"
            if a and not b:
                out.append(make_diff(
                    ctx, analyzer=self.name, category="typography", change_type="removed", severity="minor",
                    title=f"Font removed: {key}",
                    description=f"Font '{key}' is used in the baseline but not in the candidate.",
                    before=dict(a.props(), name=key, basefont=sorted(a.basefonts)), after=None,
                    details={"pages": [p + 1 for p in a.pages[:200]]},
                    b_page0=a.pages[0] if a.pages else None, b_path=path,
                ))
            elif b and not a:
                out.append(make_diff(
                    ctx, analyzer=self.name, category="typography", change_type="added", severity="minor",
                    title=f"Font added: {key}",
                    description=f"Font '{key}' is used in the candidate but not in the baseline.",
                    before=None, after=dict(b.props(), name=key, basefont=sorted(b.basefonts)),
                    details={"pages": [p + 1 for p in b.pages[:200]]},
                    c_page0=b.pages[0] if b.pages else None, c_path=path,
                ))
            elif a and b:
                pa, pb = a.props(), b.props()
                changed = [k for k in pa if pa[k] != pb[k]]
                if not changed:
                    continue
                severity = "major" if "embedded" in changed else "minor"
                if "embedded" in changed:
                    title = f"Font embedding changed: {key}"
                else:
                    title = f"Font properties changed: {key} ({', '.join(changed)})"
                out.append(make_diff(
                    ctx, analyzer=self.name, category="typography", change_type="modified", severity=severity,
                    title=title,
                    description=f"Font '{key}' differs in: {', '.join(changed)}.",
                    before={k: pa[k] for k in changed}, after={k: pb[k] for k in changed},
                    details={"changed": changed, "baseline": pa, "candidate": pb,
                             "baseline_basefont": sorted(a.basefonts), "candidate_basefont": sorted(b.basefonts)},
                    b_page0=a.pages[0] if a.pages else None, c_page0=b.pages[0] if b.pages else None,
                    b_path=path, c_path=path,
                ))
        return out

    # ------------------------------------------------------------------ #
    def _span_level(self, ctx: AnalyzerContext) -> list[Difference]:
        groups: dict[tuple, Group] = {}
        tol = float(ctx.options.position_tolerance)
        pairs = ctx.matched_pairs()
        n = max(1, len(pairs))

        def add(kind: str, before: Any, after: Any, occ: Occurrence, extra: dict | None = None,
                key_extra: tuple = ()) -> None:
            key = (kind, repr(before), repr(after)) + key_extra
            g = groups.get(key)
            if g is None:
                g = groups[key] = Group(kind, before, after, extra=dict(extra or {}))
            g.occurrences.append(occ)

        for idx, (b0, c0, _row) in enumerate(pairs):
            ctx.progress(0.05 + 0.85 * idx / n, f"typography: page {b0 + 1}/{c0 + 1}")
            bpage, cpage = ctx.baseline.fitz[b0], ctx.candidate.fitz[c0]
            try:
                ta = cached_tokens(ctx.baseline, b0)
                tb = cached_tokens(ctx.candidate, c0)
            except Exception:
                log.exception("token extraction failed")
                continue
            if not ta or not tb:
                continue
            # A pure /Rotate change is reported by the container analyzer; compare
            # positions in unrotated space then, so it does not show up as "moved".
            unrotated = (bpage.rotation % 360) != (cpage.rotation % 360)
            sm = SequenceMatcher(None, [t.text for t in ta], [t.text for t in tb], autojunk=False)
            opcodes = sm.get_opcodes()
            # Lines touched by text edits: horizontal shifts there are a mere
            # consequence of the edit (already reported by the text analyzer).
            edited_a: set[tuple] = set()
            edited_b: set[tuple] = set()
            for op, i1, i2, j1, j2 in opcodes:
                if op != "equal":
                    edited_a.update(t.line_key for t in ta[i1:i2])
                    edited_b.update(t.line_key for t in tb[j1:j2])
            # (line key, dx, dy, occurrence) of every matched token, in order
            deltas: list[tuple[tuple, float, float, Occurrence]] = []
            width_changed_lines: set[tuple] = set()
            for op, i1, i2, j1, j2 in opcodes:
                if op != "equal":
                    continue
                for a, b in zip(ta[i1:i2], tb[j1:j2]):
                    occ = Occurrence(b0, c0, a, b)
                    if a.font != b.font:
                        add("font", a.font, b.font, occ)
                        width_changed_lines.add(a.line_key)
                    if abs(a.size - b.size) > SIZE_TOLERANCE:
                        add("size", round(a.size, 2), round(b.size, 2), occ)
                        width_changed_lines.add(a.line_key)
                    if (a.color & 0xFFFFFF) != (b.color & 0xFFFFFF):
                        add("color", color_hex(a.color), color_hex(b.color), occ)
                    sa, sb = style_name(a.flags), style_name(b.flags)
                    if sa != sb:
                        add("style", sa, sb, occ)
                        width_changed_lines.add(a.line_key)
                    if bool(a.flags & FLAG_SUPERSCRIPT) != bool(b.flags & FLAG_SUPERSCRIPT):
                        add("superscript", bool(a.flags & FLAG_SUPERSCRIPT), bool(b.flags & FLAG_SUPERSCRIPT), occ)
                    ga, gb = (a.urect, b.urect) if unrotated else (a.bbox, b.bbox)
                    deltas.append((a.line_key, gb.x0 - ga.x0, gb.y0 - ga.y0, occ))
            moves = _line_moves(deltas, tol, edited_a | edited_b | width_changed_lines, edited_b)
            if moves:
                rounded = {(_round_half(dx), _round_half(dy)) for dx, dy, _ in moves}
                if len(rounded) > MAX_DISTINCT_MOVES_PER_PAGE:
                    for dx, dy, occ in moves:
                        add("reflow", None, None, occ, key_extra=(b0, c0))
                else:
                    for dx, dy, occ in moves:
                        rdx, rdy = _round_half(dx), _round_half(dy)
                        add("moved", None, None, occ, extra={"dx": rdx, "dy": rdy}, key_extra=(rdx, rdy))

        out: list[Difference] = []
        for g in groups.values():
            try:
                out.append(self._group_diff(ctx, g))
            except Exception:
                log.exception("failed to build typography difference")
        return out

    def _group_diff(self, ctx: AnalyzerContext, g: Group) -> Difference:
        occ = g.occurrences
        first = occ[0]
        b0, c0 = first.b0, first.c0
        first_page = [o for o in occ if o.b0 == b0 and o.c0 == c0]
        c_boxes = line_boxes([o.b for o in first_page])
        b_boxes = line_boxes([o.a for o in first_page])
        per_page: dict[tuple[int, int], int] = defaultdict(int)
        for o in occ:
            per_page[(o.b0, o.c0)] += 1
        sample = snippet(" ".join(o.b.raw for o in occ[:30]), 160)
        details: dict[str, Any] = {
            "occurrences": len(occ),
            "boxes": [rect_list(r) for r in c_boxes[:MAX_BOXES]],
            "baseline_boxes": [rect_list(r) for r in b_boxes[:MAX_BOXES]],
            "pages": [{"baseline_page": b + 1, "candidate_page": c + 1, "count": n}
                      for (b, c), n in list(per_page.items())[:MAX_PAGE_ENTRIES]],
            "page_count": len(per_page),
            "sample_text": sample,
            "property": g.kind,
        }
        details.update(g.extra)
        n_pages = len(per_page)
        where = f"{len(occ)} word(s) on {n_pages} page(s)"
        change_type = "modified"
        before, after = g.before, g.after
        if g.kind == "font":
            title = f"Font changed: {g.before} \u2192 {g.after}"
            details["font_before"], details["font_after"] = g.before, g.after
        elif g.kind == "size":
            title = f"Font size changed: {g.before}pt \u2192 {g.after}pt"
        elif g.kind == "color":
            title = f"Text color changed: {g.before} \u2192 {g.after}"
        elif g.kind == "style":
            title = f"Text style changed: {g.before} \u2192 {g.after}"
        elif g.kind == "superscript":
            title = "Superscript formatting changed"
        elif g.kind == "moved":
            change_type = "moved"
            dx, dy = g.extra.get("dx", 0.0), g.extra.get("dy", 0.0)
            title = f"Text moved (dx={dx:+.1f}pt, dy={dy:+.1f}pt)"
            before = {"x": round(first.a.bbox.x0, 2), "y": round(first.a.bbox.y0, 2)}
            after = {"x": round(first.b.bbox.x0, 2), "y": round(first.b.bbox.y0, 2)}
        else:  # reflow
            change_type = "moved"
            dxs = [o.b.bbox.x0 - o.a.bbox.x0 for o in occ]
            dys = [o.b.bbox.y0 - o.a.bbox.y0 for o in occ]
            details["dx_range"] = [round(min(dxs), 2), round(max(dxs), 2)]
            details["dy_range"] = [round(min(dys), 2), round(max(dys), 2)]
            title = "Text reflowed / repositioned"
            before = {"x": round(first.a.bbox.x0, 2), "y": round(first.a.bbox.y0, 2)}
            after = {"x": round(first.b.bbox.x0, 2), "y": round(first.b.bbox.y0, 2)}
        description = f"{title}: {where} (first on baseline page {b0 + 1} / candidate page {c0 + 1})."
        if len(c_boxes) > MAX_BOXES:
            details["boxes_truncated"] = True
        return make_diff(
            ctx, analyzer=self.name, category="typography", change_type=change_type, severity="minor",
            title=title, description=description, before=before, after=after, details=details,
            b_page0=b0, b_bbox=union_rects(b_boxes), c_page0=c0, c_bbox=union_rects(c_boxes),
        )


def _line_moves(deltas: list[tuple[tuple, float, float, Occurrence]], tol: float,
                skip_intra_lines: set[tuple], edited_b: set[tuple]) -> list[tuple[float, float, Occurrence]]:
    """Decide which matched tokens moved.

    A line moves as a whole by the delta of its first matched token.  Within a
    line, additional per-word shifts are only reported when they cannot be
    explained by a text edit or a font/size/style change on that line (glyph
    width changes shift the following words naturally).
    """
    by_line: dict[tuple, list[tuple[float, float, Occurrence]]] = {}
    for key, dx, dy, occ in deltas:
        by_line.setdefault(key, []).append((dx, dy, occ))
    moves: list[tuple[float, float, Occurrence]] = []
    for key, items in by_line.items():
        ldx, ldy, _ = items[0]
        line_moved = max(abs(ldx), abs(ldy)) > tol
        skip_intra = key in skip_intra_lines or any(o.b.line_key in edited_b for _, _, o in items)
        for dx, dy, occ in items:
            if line_moved:
                if skip_intra or (abs(dx - ldx) <= tol and abs(dy - ldy) <= tol):
                    moves.append((ldx, ldy, occ))
                    continue
                moves.append((dx, dy, occ))
            elif not skip_intra and max(abs(dx), abs(dy)) > tol:
                moves.append((dx, dy, occ))
            elif skip_intra and abs(dy) > tol:
                # vertical displacement is never explained by glyph widths
                moves.append((dx, dy, occ))
    return moves


def _round_half(v: float) -> float:
    return round(v * 2) / 2
