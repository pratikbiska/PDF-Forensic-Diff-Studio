"""PDF exporter (ReportLab platypus, A4 landscape).

Robustness rules:
* A Unicode TTF (DejaVuSans / Arial) is registered when available; otherwise
  Helvetica is used and text is reduced to Latin-1 with replacement characters.
* All text goes through ``_para`` which strips control characters, escapes
  markup and truncates long values (with a visible note), so neither odd
  characters nor huge values can break the layout.
* If the full build still fails (e.g. a LayoutError from an unforeseen value),
  the report is rebuilt in a degraded "safe" mode without images and with
  aggressive truncation, and finally as a minimal summary.
"""
from __future__ import annotations

import html
import importlib.util
import logging
import os
import re
import threading
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import (
    Image as RLImage,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from app.models.schema import ComparisonResult, Difference, JobReport
from app.reports.html_report import (
    CATEGORY_ORDER,
    SEVERITY_LABELS,
    SEVERITY_ORDER,
    bbox_str,
    format_value,
    human_size,
    normalize_char_diff,
    sim_fraction,
)

log = logging.getLogger(__name__)

PAGE = landscape(A4)
MARGIN = 1.4 * cm
CONTENT_W = PAGE[0] - 2 * MARGIN

SEV_COLORS = {
    "critical": colors.HexColor("#dc2626"),
    "major": colors.HexColor("#ea580c"),
    "minor": colors.HexColor("#ca8a04"),
    "info": colors.HexColor("#2563eb"),
}
HEADER_BG = colors.HexColor("#1f2a44")
ROW_ALT = colors.HexColor("#f4f6f9")
GRID = colors.HexColor("#c9d1dc")
MUTED = colors.HexColor("#5f6b7a")

MAX_EVIDENCE_ROWS_PER_COMPARISON = 5000
MAX_ALIGNMENT_ROWS = 300

_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ud800-\udfff\ufffe\uffff]")

# --------------------------------------------------------------------------- fonts
_FONT_LOCK = threading.Lock()
_FONT_STATE: dict[str, Any] = {}


def _font_candidates() -> list[tuple[str, str | None]]:
    """(regular, bold) TTF path pairs, most preferred first."""
    cands: list[tuple[str, str | None]] = []
    env = os.environ.get("PDFCMP_REPORT_FONT")
    if env:
        cands.append((env, os.environ.get("PDFCMP_REPORT_FONT_BOLD")))
    try:
        spec = importlib.util.find_spec("matplotlib")
        if spec and spec.origin:
            ttf = Path(spec.origin).parent / "mpl-data" / "fonts" / "ttf"
            cands.append((str(ttf / "DejaVuSans.ttf"), str(ttf / "DejaVuSans-Bold.ttf")))
    except Exception:
        pass
    try:
        import reportlab

        rl_fonts = Path(reportlab.__file__).parent / "fonts"
        cands.append((str(rl_fonts / "DejaVuSans.ttf"), str(rl_fonts / "DejaVuSans-Bold.ttf")))
    except Exception:
        pass
    win = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    cands += [
        (str(win / "DejaVuSans.ttf"), str(win / "DejaVuSans-Bold.ttf")),
        (str(win / "arial.ttf"), str(win / "arialbd.ttf")),
        (str(win / "segoeui.ttf"), str(win / "segoeuib.ttf")),
        ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/arialbd.ttf"),
        ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
        ("/usr/share/fonts/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf"),
        ("/usr/share/fonts/TTF/DejaVuSans.ttf", "/usr/share/fonts/TTF/DejaVuSans-Bold.ttf"),
        ("/Library/Fonts/Arial Unicode.ttf", None),
        ("/System/Library/Fonts/Supplemental/Arial.ttf", "/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    ]
    return cands


def _fonts() -> tuple[str, str, bool]:
    """Register (once) and return (regular, bold, unicode_capable)."""
    with _FONT_LOCK:
        if _FONT_STATE:
            return _FONT_STATE["regular"], _FONT_STATE["bold"], _FONT_STATE["unicode"]
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from reportlab.lib.fonts import addMapping

        regular, bold, uni = "Helvetica", "Helvetica-Bold", False
        for reg_path, bold_path in _font_candidates():
            try:
                if not reg_path or not Path(reg_path).is_file():
                    continue
                pdfmetrics.registerFont(TTFont("PdfCmpSans", reg_path))
                bold_name = "PdfCmpSans"
                if bold_path and Path(bold_path).is_file():
                    try:
                        pdfmetrics.registerFont(TTFont("PdfCmpSans-Bold", bold_path))
                        bold_name = "PdfCmpSans-Bold"
                    except Exception:
                        bold_name = "PdfCmpSans"
                for b in (0, 1):
                    for i in (0, 1):
                        addMapping("PdfCmpSans", b, i, bold_name if b else "PdfCmpSans")
                regular, bold, uni = "PdfCmpSans", bold_name, True
                break
            except Exception as exc:  # broken/unsupported font file: try next
                log.debug("font %s unusable: %s", reg_path, exc)
                continue
        _FONT_STATE.update(regular=regular, bold=bold, unicode=uni)
        return regular, bold, uni


# --------------------------------------------------------------------------- CJK fallback
# The main TTF (DejaVuSans / Arial) has no CJK glyphs, so Chinese, Japanese and
# Korean evidence would render as blank .notdef boxes.  Runs of CJK characters
# are wrapped in <font name=...> using ReportLab's built-in Adobe CID fonts
# (no font files needed), or an explicit TTF/TTC from PDFCMP_REPORT_CJK_FONT.
_CJK_SCRIPTS: list[tuple[str, str]] = [
    # (script, default CID font)
    ("hangul", "HYSMyeongJo-Medium"),
    ("kana", "HeiseiMin-W3"),
    ("han", "STSong-Light"),
]
_CJK_RUN_RE = re.compile(
    "([\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]+)"  # Hangul
    "|([\u3040-\u30ff\u31f0-\u31ff]+)"  # Kana
    "|([\u2e80-\u2fdf\u3000-\u303f\u3100-\u312f\u31c0-\u31ef\u3200-\u33ff\u3400-\u4dbf"
    "\u4e00-\u9fff\uf900-\ufaff\ufe30-\ufe4f\uff00-\uffef]+)"  # Han, CJK punctuation, fullwidth
)
_CJK_LOCK = threading.Lock()
_CJK_STATE: dict[str, str | None] = {}


def _cjk_fonts() -> dict[str, str | None]:
    """Register (once) and return {script: font name or None}."""
    with _CJK_LOCK:
        if _CJK_STATE:
            return dict(_CJK_STATE)
        from reportlab.pdfbase import pdfmetrics

        custom = os.environ.get("PDFCMP_REPORT_CJK_FONT")
        custom_name = None
        if custom and Path(custom).is_file():
            try:
                from reportlab.pdfbase.ttfonts import TTFont

                idx = int(os.environ.get("PDFCMP_REPORT_CJK_FONT_INDEX", "0") or 0)
                pdfmetrics.registerFont(TTFont("PdfCmpCJK", custom, subfontIndex=idx))
                custom_name = "PdfCmpCJK"
            except Exception as exc:  # noqa: BLE001
                log.debug("CJK font %s unusable: %s", custom, exc)
        for script, cid in _CJK_SCRIPTS:
            if custom_name:
                _CJK_STATE[script] = custom_name
                continue
            try:
                from reportlab.pdfbase.cidfonts import UnicodeCIDFont

                pdfmetrics.registerFont(UnicodeCIDFont(cid))
                _CJK_STATE[script] = cid
            except Exception as exc:  # noqa: BLE001
                log.debug("CID font %s unavailable: %s", cid, exc)
                _CJK_STATE[script] = None
        return dict(_CJK_STATE)


# --------------------------------------------------------------------------- text helpers
class _Ctx:
    """Per-build rendering settings (fonts, limits, safe mode)."""

    def __init__(self, safe: bool = False) -> None:
        self.font, self.bold, self.unicode = _fonts()
        self.safe = safe
        self.value_limit = 300 if safe else 1200
        self.value_lines = 8 if safe else 30
        self.images = not safe
        ss = getSampleStyleSheet()
        f, b = self.font, self.bold
        self.title = ParagraphStyle("t", parent=ss["Title"], fontName=b, fontSize=22, leading=26, spaceAfter=6, alignment=0)
        self.h1 = ParagraphStyle("h1", parent=ss["Heading1"], fontName=b, fontSize=16, leading=20, spaceBefore=4, spaceAfter=8)
        self.h2 = ParagraphStyle("h2", parent=ss["Heading2"], fontName=b, fontSize=12, leading=15, spaceBefore=10, spaceAfter=6)
        self.body = ParagraphStyle("b", parent=ss["BodyText"], fontName=f, fontSize=9, leading=11.5)
        self.small = ParagraphStyle("s", parent=self.body, fontSize=7.5, leading=9.5)
        self.muted = ParagraphStyle("m", parent=self.small, textColor=MUTED)
        self.cell = ParagraphStyle("c", parent=self.body, fontSize=7.5, leading=9.3)
        self.cellb = ParagraphStyle("cb", parent=self.cell, fontName=b)
        self.head = ParagraphStyle("hd", parent=self.cell, fontName=b, textColor=colors.white)
        # Values/hashes may contain unbreakable tokens: allow breaking anywhere.
        self.mono = ParagraphStyle("mo", parent=self.cell, fontSize=7, leading=8.8, wordWrap="CJK")
        self.center = ParagraphStyle("ce", parent=self.cell, alignment=TA_CENTER)

    def clean(self, text: Any) -> str:
        s = "" if text is None else str(text)
        s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
        s = _CTRL_RE.sub("\ufffd" if self.unicode else "?", s)
        if self.unicode:
            # Astral-plane characters (emoji etc.) are mostly missing from the
            # TTF; keep them visible as a code point instead of a blank glyph.
            s = "".join(c if ord(c) <= 0xFFFF else f"[U+{ord(c):X}]" for c in s)
        else:
            s = s.encode("latin-1", "replace").decode("latin-1")
        return s

    def _esc_plain(self, text: str) -> str:
        return html.escape(self.clean(text), quote=False).replace("\n", "<br/>")

    def esc(self, text: Any) -> str:
        s = "" if text is None else str(text)
        if not _CJK_RUN_RE.search(s):
            return self._esc_plain(s)
        fonts = _cjk_fonts()
        out: list[str] = []
        pos = 0
        for m in _CJK_RUN_RE.finditer(s):
            if m.start() > pos:
                out.append(self._esc_plain(s[pos:m.start()]))
            script = "hangul" if m.group(1) else ("kana" if m.group(2) else "han")
            font = fonts.get(script) or fonts.get("han")
            run = m.group(0)
            if font:
                out.append(f'<font name="{font}">{html.escape(run, quote=False)}</font>')
            else:
                out.append(self._esc_plain(run))
            pos = m.end()
        if pos < len(s):
            out.append(self._esc_plain(s[pos:]))
        return "".join(out)

    def para(self, text: Any, style: ParagraphStyle | None = None) -> Paragraph:
        return Paragraph(self.esc(text), style or self.cell)

    def value_para(self, value: Any) -> Paragraph:
        text = format_value(value)
        if text == "":
            return Paragraph('<font color="#8a94a3">—</font>', self.mono)
        cut_text, note = self._truncate(text)
        out = self.esc(cut_text)
        if note:
            out += f'<br/><font color="#8a94a3"><i>{html.escape(note)}</i></font>'
        return Paragraph(out, self.mono)

    def _truncate(self, text: str) -> tuple[str, str]:
        total = len(text)
        lines = text.split("\n")
        cut = False
        if len(lines) > self.value_lines:
            text = "\n".join(lines[: self.value_lines])
            cut = True
        if len(text) > self.value_limit:
            text = text[: self.value_limit]
            cut = True
        return text, (f"[truncated — {total:,} characters in full value; see JSON/HTML report]" if cut else "")

    def char_diff_paras(self, ops: list[tuple[str, str, str]]) -> tuple[Paragraph, Paragraph]:
        before: list[str] = []
        after: list[str] = []
        used_b = used_a = 0
        limit = self.value_limit
        cut = False
        for op, a, b in ops:
            if used_b > limit or used_a > limit:
                cut = True
                break
            if op == "equal":
                before.append(self.esc(a))
                after.append(self.esc(b or a))
                used_b += len(a)
                used_a += len(b or a)
            else:
                if op in ("delete", "replace") and a:
                    before.append(f'<font color="#b91c1c"><strike>{self.esc(a)}</strike></font>')
                    used_b += len(a)
                if op in ("insert", "replace") and b:
                    after.append(f'<font color="#15803d"><u>{self.esc(b)}</u></font>')
                    used_a += len(b)
        note = '<br/><font color="#8a94a3"><i>[truncated]</i></font>' if cut else ""
        return Paragraph("".join(before) + note or "—", self.mono), Paragraph("".join(after) + note or "—", self.mono)


# --------------------------------------------------------------------------- building blocks
def _table(data: list[list[Any]], widths: list[float], c: _Ctx, header: bool = True, extra: list | None = None,
           zebra: bool = True) -> Table:
    t = Table(data, colWidths=widths, repeatRows=1 if header else 0, hAlign="LEFT")
    style = [
        ("FONTNAME", (0, 0), (-1, -1), c.font),
        ("FONTSIZE", (0, 0), (-1, -1), 7.5),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("GRID", (0, 0), (-1, -1), 0.4, GRID),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]
    if header:
        style += [("BACKGROUND", (0, 0), (-1, 0), HEADER_BG), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                  ("FONTNAME", (0, 0), (-1, 0), c.bold)]
    if zebra:
        for i in range(1 if header else 0, len(data)):
            if i % 2 == 0:
                style.append(("BACKGROUND", (0, i), (-1, i), ROW_ALT))
    if extra:
        style += extra
    t.setStyle(TableStyle(style))
    return t


def _hrow(labels: list[str], c: _Ctx) -> list[Paragraph]:
    return [Paragraph(c.esc(x), c.head) for x in labels]


def _sev_cell(sev: str, c: _Ctx) -> Paragraph:
    col = SEV_COLORS.get(sev, MUTED).hexval()[2:]
    return Paragraph(f'<font color="#{col}"><b>{c.esc(sev.upper())}</b></font>', c.cell)


def _sim_color(sim: float) -> colors.Color:
    s = sim_fraction(sim)
    # red -> amber -> green, pastel for readability
    if s < 0.5:
        r, g, b = 1.0, 0.55 + 0.35 * (s / 0.5), 0.55
    else:
        r, g, b = 1.0 - 0.45 * ((s - 0.5) / 0.5), 0.9, 0.55 + 0.05 * ((s - 0.5) / 0.5)
    return colors.Color(r, g, b)


def _image(path: Path, max_w: float, max_h: float) -> RLImage | None:
    try:
        from PIL import Image as PILImage

        with PILImage.open(path) as im:
            w, h = im.size
        if w <= 0 or h <= 0:
            return None
        scale = min(max_w / w, max_h / h, 1.0 if w > 200 else 2.0)
        img = RLImage(str(path), width=w * scale, height=h * scale)
        img.hAlign = "CENTER"
        return img
    except Exception as exc:
        log.debug("cannot load image %s: %s", path, exc)
        return None


def _safe_artifact(job_dir: Path, name: str | None) -> Path | None:
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    p = Path(job_dir) / "artifacts" / name
    return p if p.is_file() else None


# --------------------------------------------------------------------------- sections
def _cover(report: JobReport, names: dict[str, str], c: _Ctx) -> list:
    story: list = [Paragraph("PDF Forensic Comparison Report", c.title)]
    story.append(Paragraph(c.esc(f"Job {report.job_id} · mode {report.mode} · baseline {names.get(report.baseline_id, report.baseline_id)}"), c.muted))
    story.append(Spacer(1, 10))
    total_sev: Counter = Counter()
    total = 0
    for comp in report.comparisons:
        sev = comp.summary.by_severity or Counter(d.severity for d in comp.differences)
        total_sev.update(sev)
        total += comp.summary.total or len(comp.differences)
    meta = [
        [c.para("Created", c.cellb), c.para(report.created_at), c.para("Completed", c.cellb), c.para(report.completed_at or "—")],
        [c.para("Documents", c.cellb), c.para(len(report.documents)), c.para("Comparisons", c.cellb), c.para(len(report.comparisons))],
        [c.para("Total differences", c.cellb), c.para(total), c.para("Schema version", c.cellb), c.para(report.schema_version)],
        [c.para("Generated", c.cellb), c.para(datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")),
         c.para("Options", c.cellb),
         c.para(f"dpi {report.options.dpi}, ssim≥{report.options.ssim_threshold}, pixel Δ>{report.options.pixel_threshold}, "
                f"tolerance {report.options.position_tolerance}pt, OCR {'on' if report.options.ocr else 'off'}")],
    ]
    w = CONTENT_W / 4
    story.append(_table(meta, [w * 0.6, w * 1.4, w * 0.6, w * 1.4], c, header=False, zebra=False))
    story.append(Spacer(1, 12))
    story.append(Paragraph("Severity overview", c.h2))
    rows = [_hrow(["Severity", "Meaning", "Count"], c)]
    for s in SEVERITY_ORDER:
        rows.append([_sev_cell(s, c), c.para(SEVERITY_LABELS[s]), c.para(int(total_sev.get(s, 0)))])
    story.append(_table(rows, [100, 300, 80], c))
    story.append(Spacer(1, 12))
    story.append(Paragraph("Comparisons", c.h2))
    rows = [_hrow(["Comparison", "Baseline", "Candidate", "Similarity", "Detail", "Critical", "Major", "Minor", "Info", "Total"], c)]
    extra = []
    for i, comp in enumerate(report.comparisons, start=1):
        sev = comp.summary.by_severity or Counter(d.severity for d in comp.differences)
        rows.append([
            c.para(comp.comparison_id, c.mono), c.para(names.get(comp.baseline_id, comp.baseline_id)),
            c.para(names.get(comp.candidate_id, comp.candidate_id)),
            c.para(f"{comp.similarity:.2f}%" + (" (identical)" if comp.identical else ""), c.cellb), c.para(comp.detail_level),
            c.para(sev.get("critical", 0)), c.para(sev.get("major", 0)), c.para(sev.get("minor", 0)), c.para(sev.get("info", 0)),
            c.para(comp.summary.total or len(comp.differences)),
        ])
        extra.append(("BACKGROUND", (3, i), (3, i), _sim_color(comp.similarity)))
    fixed = [70, 50, 40, 40, 40, 40, 40]
    rest = CONTENT_W - sum(fixed)
    story.append(_table(rows, [rest * 0.3, rest * 0.35, rest * 0.35, 70, 50, 40, 40, 40, 40, 40], c, extra=extra, zebra=False))
    return story


def _documents(report: JobReport, c: _Ctx) -> list:
    story: list = [Paragraph("Documents", c.h1)]
    rows = [_hrow(["ID", "File", "Baseline", "Pages", "Size", "Version", "Encrypted", "SHA-256"], c)]
    for d in report.documents:
        rows.append([
            c.para(d.doc_id, c.mono), c.para(d.filename), c.para("yes" if d.is_baseline or d.doc_id == report.baseline_id else ""),
            c.para(d.page_count), c.para(human_size(d.size_bytes)), c.para(d.pdf_version or "—"),
            c.para("yes" if d.encrypted else "no"), c.para(d.sha256, c.mono),
        ])
    fixed = [40, 45, 35, 55, 45, 50]
    rest = CONTENT_W - sum(fixed)
    story.append(_table(rows, [40, rest * 0.45, 45, 35, 55, 45, 50, rest * 0.55], c))
    return story


def _matrix(report: JobReport, names: dict[str, str], c: _Ctx) -> list:
    docs = report.documents
    if len(docs) < 3 or not report.matrix:
        return []
    cells = {}
    for m in report.matrix:
        cells[(m.doc_a, m.doc_b)] = m
        cells[(m.doc_b, m.doc_a)] = m
    story: list = [Spacer(1, 10), Paragraph("Similarity matrix", c.h1)]
    head = [Paragraph("", c.head)] + [Paragraph(c.esc(names.get(d.doc_id, d.doc_id)[:30]), c.head) for d in docs]
    rows = [head]
    extra = []
    for i, a in enumerate(docs, start=1):
        row: list[Any] = [c.para(names.get(a.doc_id, a.doc_id)[:40], c.cellb)]
        for j, b in enumerate(docs, start=1):
            if a.doc_id == b.doc_id:
                row.append(c.para("—", c.center))
                extra.append(("BACKGROUND", (j, i), (j, i), colors.HexColor("#e5e7eb")))
                continue
            m = cells.get((a.doc_id, b.doc_id))
            if m is None:
                row.append(c.para("n/a", c.center))
                continue
            row.append(Paragraph(f"<b>{m.similarity:.1f}%</b><br/>{m.diff_count} diffs · {m.critical_count} crit", c.center))
            extra.append(("BACKGROUND", (j, i), (j, i), _sim_color(m.similarity)))
        rows.append(row)
    n = len(docs)
    first = min(160.0, CONTENT_W * 0.25)
    w = (CONTENT_W - first) / n
    story.append(_table(rows, [first] + [w] * n, c, extra=extra, zebra=False))
    return story


def _comparison_section(comp: ComparisonResult, names: dict[str, str], job_dir: Path, c: _Ctx) -> list:
    b_name = names.get(comp.baseline_id, comp.baseline_id)
    c_name = names.get(comp.candidate_id, comp.candidate_id)
    story: list = [PageBreak(), Paragraph(c.esc(f"Comparison: {b_name}  vs  {c_name}"), c.h1)]
    story.append(Paragraph(c.esc(f"{comp.comparison_id} · detail level {comp.detail_level}"), c.muted))
    story.append(Spacer(1, 6))

    by_sev = comp.summary.by_severity or dict(Counter(d.severity for d in comp.differences))
    by_cat = comp.summary.by_category or dict(Counter(d.category for d in comp.differences))
    summary = [
        _hrow(["Similarity", "Identical", "Differences"] + [s.capitalize() for s in SEVERITY_ORDER], c),
        [Paragraph(f"<b>{comp.similarity:.2f}%</b>", c.cell), c.para("yes" if comp.identical else "no"),
         c.para(comp.summary.total or len(comp.differences))] + [c.para(by_sev.get(s, 0)) for s in SEVERITY_ORDER],
    ]
    story.append(_table(summary, [CONTENT_W / 7] * 7, c,
                        extra=[("BACKGROUND", (0, 1), (0, 1), _sim_color(comp.similarity))], zebra=False))

    side: list = []
    if by_cat:
        cats = sorted(by_cat.items(), key=lambda kv: CATEGORY_ORDER.index(kv[0]) if kv[0] in CATEGORY_ORDER else 99)
        rows = [_hrow(["Category", "Count"], c)] + [[c.para(k), c.para(v)] for k, v in cats if v]
        side.append(_table(rows, [120, 50], c))
    if comp.metrics:
        rows = [_hrow(["Metric", "Value"], c)] + [
            [c.para(k), c.para(f"{v:.4f}" if isinstance(v, (int, float)) else v)] for k, v in sorted(comp.metrics.items())
        ]
        side.append(_table(rows, [140, 70], c))
    if comp.alignment:
        kinds = Counter(a.kind for a in comp.alignment)
        rows = [_hrow(["Alignment", "Pages"], c)] + [[c.para(k), c.para(v)] for k, v in sorted(kinds.items())]
        side.append(_table(rows, [90, 50], c))
    if side:
        story.append(Spacer(1, 8))
        widths = [t._colWidths and sum(t._colWidths) + 14 for t in side]
        holder = Table([side], colWidths=widths, hAlign="LEFT")
        holder.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
        story.append(holder)

    non_match = [a for a in comp.alignment if a.kind != "match"]
    if non_match:
        story.append(Paragraph("Page alignment (non-identical rows)", c.h2))
        rows = [_hrow(["Baseline page", "Candidate page", "Kind", "Similarity"], c)]
        for a in non_match[:MAX_ALIGNMENT_ROWS]:
            rows.append([
                c.para(a.baseline_page + 1 if a.baseline_page is not None else "—"),
                c.para(a.candidate_page + 1 if a.candidate_page is not None else "—"),
                c.para(a.kind), c.para(f"{a.similarity:.4f}"),
            ])
        story.append(_table(rows, [90, 90, 90, 90], c))
        if len(non_match) > MAX_ALIGNMENT_ROWS:
            story.append(Paragraph(f"… {len(non_match) - MAX_ALIGNMENT_ROWS} more rows omitted.", c.muted))

    if comp.page_visuals:
        changed = [pv for pv in comp.page_visuals if pv.diff_regions or pv.ssim < 1.0]
        if changed:
            story.append(Paragraph("Visual similarity (pages with pixel differences)", c.h2))
            rows = [_hrow(["Baseline page", "Candidate page", "SSIM", "Changed pixels", "Regions"], c)]
            for pv in changed[:MAX_ALIGNMENT_ROWS]:
                rows.append([c.para(pv.baseline_page + 1), c.para(pv.candidate_page + 1), c.para(f"{pv.ssim:.5f}"),
                             c.para(f"{pv.pixel_diff_ratio * 100:.4f}%"), c.para(pv.diff_regions)])
            story.append(_table(rows, [90, 90, 90, 100, 70], c))

    if comp.analyzer_errors:
        story.append(Paragraph("Analyzer errors", c.h2))
        rows = [_hrow(["Analyzer", "Message"], c)] + [[c.para(e.analyzer), c.para(e.message, c.mono)] for e in comp.analyzer_errors]
        story.append(_table(rows, [100, CONTENT_W - 100], c))

    story.append(Paragraph(f"Evidence ({len(comp.differences)} item(s))", c.h2))
    if not comp.differences:
        story.append(Paragraph("No differences detected.", c.body))
        return story
    story += _evidence_table(comp, names, job_dir, c)
    return story


def _location_text(diff: Difference, b_name: str, c_name: str) -> str:
    parts = []
    for label, loc, name in (("Baseline", diff.baseline_location, b_name), ("Candidate", diff.candidate_location, c_name)):
        if loc is None:
            continue
        bits = [name]
        if loc.page is not None:
            bits.append(f"p.{loc.page}")
        bb = bbox_str(loc)
        if bb:
            bits.append(bb)
        if loc.path:
            bits.append(loc.path)
        parts.append(f"{label}: " + " · ".join(bits))
    return "\n".join(parts)


def _evidence_block(rows: list[list[Any]], widths: list[float], c: _Ctx, style: list) -> Table:
    t = Table(rows, colWidths=widths, hAlign="LEFT")
    t.setStyle(TableStyle([
        ("FONTNAME", (0, 0), (-1, -1), c.font),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, -1), (-1, -1), 0.3, GRID),
        ("LINEBEFORE", (0, 0), (0, -1), 0.4, GRID),
        ("LINEAFTER", (-1, 0), (-1, -1), 0.4, GRID),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ] + style))
    return t


def _evidence_table(comp: ComparisonResult, names: dict[str, str], job_dir: Path, c: _Ctx) -> list:
    b_name = names.get(comp.baseline_id, comp.baseline_id)
    c_name = names.get(comp.candidate_id, comp.candidate_id)
    w_meta, w_title = 105.0, 215.0
    w_val = (CONTENT_W - w_meta - w_title) / 2
    widths = [w_meta, w_title, w_val, w_val]
    diffs = sorted(comp.differences, key=lambda d: (SEVERITY_ORDER.index(d.severity) if d.severity in SEVERITY_ORDER else 9,
                                                     (d.baseline_location.page if d.baseline_location and d.baseline_location.page else 0)))
    omitted = 0
    if len(diffs) > MAX_EVIDENCE_ROWS_PER_COMPARISON:
        omitted = len(diffs) - MAX_EVIDENCE_ROWS_PER_COMPARISON
        diffs = diffs[:MAX_EVIDENCE_ROWS_PER_COMPARISON]
    img_w = (CONTENT_W - 30) / 2
    img_h = 170.0
    out: list = [_evidence_block([_hrow(["ID / classification", "Title & location", "Before (baseline)", "After (candidate)"], c)],
                                 widths, c, [("BACKGROUND", (0, 0), (-1, 0), HEADER_BG)])]
    band = False
    for d in diffs:
        rows: list[list[Any]] = []
        style: list = []
        col = SEV_COLORS.get(d.severity, MUTED).hexval()[2:]
        meta = Paragraph(
            f'<font name="{c.bold}" size="7">{c.esc(d.id)}</font><br/>'
            f'<font color="#{col}"><b>{c.esc(d.severity.upper())}</b></font><br/>'
            f"{c.esc(d.category)} · {c.esc(d.change_type)}<br/>"
            f'<font color="#8a94a3">{c.esc(d.analyzer)}{" · conf %.2f" % d.confidence if d.confidence < 1 else ""}</font>',
            c.mono,
        )
        title_bits = f"<b>{c.esc(d.title)}</b>"
        if d.description:
            desc, note = c._truncate(d.description)
            title_bits += f"<br/>{c.esc(desc)}" + (f' <font color="#8a94a3"><i>{c.esc(note)}</i></font>' if note else "")
        loc = _location_text(d, b_name, c_name)
        if loc:
            title_bits += f'<br/><font color="#5f6b7a" size="6.5">{c.esc(loc)}</font>'
        if d.shared_with:
            title_bits += f'<br/><font color="#5f6b7a" size="6.5">Also in: {c.esc(", ".join(names.get(s, s) for s in d.shared_with))}</font>'
        title = Paragraph(title_bits, c.mono)
        ops = normalize_char_diff((d.evidence.details or {}).get("char_diff")) if isinstance(d.evidence.details, dict) else None
        if ops:
            before, after = c.char_diff_paras(ops)
        else:
            before, after = c.value_para(d.evidence.before), c.value_para(d.evidence.after)
        rows.append([meta, title, before, after])
        style.append(("LINEBEFORE", (0, 0), (0, 0), 3, SEV_COLORS.get(d.severity, MUTED)))

        if c.images:
            pics: list[Any] = []
            captions: list[str] = []
            for label, name in (("Baseline", d.evidence.snapshot_before), ("Candidate", d.evidence.snapshot_after)):
                p = _safe_artifact(job_dir, name)
                img = _image(p, img_w, img_h) if p else None
                if img is not None:
                    pics.append(img)
                    captions.append(label)
            if not pics:
                p = _safe_artifact(job_dir, d.evidence.snapshot_diff)
                img = _image(p, img_w, img_h) if p else None
                if img is not None:
                    pics.append(img)
                    captions.append("Diff overlay")
            if pics:
                inner = Table([[Paragraph(c.esc(x), c.muted) for x in captions], pics],
                              colWidths=[img_w + 10] * len(pics), hAlign="LEFT")
                inner.setStyle(TableStyle([("ALIGN", (0, 0), (-1, -1), "CENTER"), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                                           ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 1)]))
                rows.append([inner, "", "", ""])
                style.append(("SPAN", (0, 1), (-1, 1)))
                style.append(("LINEBEFORE", (0, 1), (0, 1), 3, SEV_COLORS.get(d.severity, MUTED)))
        if band:
            style.append(("BACKGROUND", (0, 0), (-1, -1), ROW_ALT))
        band = not band
        # One small table per difference so its snapshot row never gets separated from it.
        out.append(KeepTogether([_evidence_block(rows, widths, c, style)]))

    if omitted:
        out.append(Paragraph(f"{omitted} further differences omitted from the PDF; see the JSON or HTML report.", c.muted))
    return out


def _warnings(report: JobReport, c: _Ctx) -> list:
    if not report.warnings:
        return []
    story: list = [PageBreak(), Paragraph("Warnings", c.h1)]
    rows = [_hrow(["#", "Warning"], c)]
    for i, w in enumerate(report.warnings[:2000], start=1):
        rows.append([c.para(i), c.value_para(w)])
    story.append(_table(rows, [30, CONTENT_W - 30], c))
    return story


def _footer_hashes(report: JobReport, c: _Ctx) -> list:
    story: list = [Spacer(1, 14), Paragraph("Input integrity (SHA-256)", c.h2)]
    rows = [_hrow(["File", "SHA-256"], c)] + [[c.para(d.filename), c.para(d.sha256, c.mono)] for d in report.documents]
    story.append(_table(rows, [CONTENT_W * 0.4, CONTENT_W * 0.6], c))
    return story


# --------------------------------------------------------------------------- build
def _story(report: JobReport, job_dir: Path, c: _Ctx) -> list:
    names = {d.doc_id: d.filename for d in report.documents}
    story: list = []
    story += _cover(report, names, c)
    story += _footer_hashes(report, c)
    story.append(PageBreak())
    story += _documents(report, c)
    story += _matrix(report, names, c)
    for comp in report.comparisons:
        story += _comparison_section(comp, names, job_dir, c)
    story += _warnings(report, c)
    return story


def _minimal_story(report: JobReport, c: _Ctx, error: str) -> list:
    names = {d.doc_id: d.filename for d in report.documents}
    story: list = [Paragraph("PDF Forensic Comparison Report (summary only)", c.title),
                   Paragraph(c.esc(f"The detailed report could not be laid out ({error[:300]}). "
                                   "Use the JSON or HTML export for the full evidence."), c.body), Spacer(1, 10)]
    for comp in report.comparisons:
        story.append(Paragraph(c.esc(f"{names.get(comp.baseline_id, comp.baseline_id)} vs {names.get(comp.candidate_id, comp.candidate_id)}: "
                                     f"similarity {comp.similarity:.2f}%, {len(comp.differences)} differences"), c.body))
    return story


def _build(story: list, out_path: Path, report: JobReport, c: _Ctx) -> None:
    def on_page(canvas, doc):
        canvas.saveState()
        canvas.setFont(c.font, 7)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 0.8 * cm, c.clean(f"PDF Forensic Comparison Report · job {report.job_id} · schema {report.schema_version}"))
        canvas.drawRightString(PAGE[0] - MARGIN, 0.8 * cm, f"Page {doc.page}")
        canvas.restoreState()

    doc = SimpleDocTemplate(
        str(out_path), pagesize=PAGE, leftMargin=MARGIN, rightMargin=MARGIN, topMargin=MARGIN, bottomMargin=MARGIN + 0.2 * cm,
        title="PDF Forensic Comparison Report", author="PDF Forensic Comparator", subject=f"Job {report.job_id}",
    )
    doc.build(story, onFirstPage=on_page, onLaterPages=on_page)


def export_pdf(report: JobReport, job_dir: Path, out_path: Path) -> Path:
    """Render the PDF report; degrades gracefully instead of failing."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    last_error = ""
    for safe in (False, True):
        c = _Ctx(safe=safe)
        try:
            _build(_story(report, Path(job_dir), c), tmp, report, c)
            tmp.replace(out_path)
            return out_path
        except Exception as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            log.exception("PDF report build failed (safe=%s)", safe)
    c = _Ctx(safe=True)
    _build(_minimal_story(report, c, last_error), tmp, report, c)
    tmp.replace(out_path)
    return out_path
