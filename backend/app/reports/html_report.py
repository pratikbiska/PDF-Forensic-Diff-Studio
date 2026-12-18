"""Self-contained interactive HTML report.

Everything (CSS, JS, images) is inlined into one file: snapshots and heatmaps
are embedded as base64 data URIs, downscaled/re-encoded when large and subject
to a global size budget so the file stays openable in a browser.
"""
from __future__ import annotations

import base64
import html
import io
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from jinja2 import Environment, FileSystemLoader, select_autoescape
from markupsafe import Markup
from PIL import Image

from app.models.schema import ComparisonResult, Difference, DocumentInfo, JobReport, Location

log = logging.getLogger(__name__)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

SEVERITY_ORDER = ["critical", "major", "minor", "info"]
SEVERITY_LABELS = {
    "critical": "Critical Content Change",
    "major": "Visual/Structural Change",
    "minor": "Layout/Style Shift",
    "info": "Metadata Only",
}
SEVERITY_COLORS = {"critical": "#dc2626", "major": "#ea580c", "minor": "#ca8a04", "info": "#2563eb"}
CATEGORY_ORDER = [
    "container", "metadata", "text", "typography", "visual", "assets", "annotations",
    "links", "outline", "forms", "signatures", "layers", "structure",
]
CHANGE_COLORS = {
    "added": "#16a34a", "removed": "#dc2626", "modified": "#d97706", "moved": "#2563eb", "anomaly": "#9333ea",
}

MAX_VALUE_CHARS = 20_000
MAX_DETAILS_CHARS = 30_000
SNAPSHOT_MAX_W = 900
HEATMAP_MAX_W = 1100
IMAGE_BUDGET_BYTES = 90 * 1024 * 1024  # total base64 payload budget

# Control characters (except TAB/LF/CR) and lone surrogates are invalid in HTML / UTF-8.
_INVALID_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


# --------------------------------------------------------------------------- shared helpers
def human_size(n: int | float | None) -> str:
    if n is None:
        return "-"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def format_value(value: Any) -> str:
    """Human readable text for an evidence value (strings as-is, others as pretty JSON)."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return json.dumps(value)
    try:
        return _compact_json(value, 0, 0)
    except Exception:
        try:
            return json.dumps(value, indent=2, ensure_ascii=False, default=str)
        except Exception:
            return str(value)


def _compact_json(value: Any, indent: int, depth: int) -> str:
    """Pretty JSON that keeps short containers (e.g. bbox lists) on one line."""
    flat = json.dumps(value, ensure_ascii=False, default=str)
    if not isinstance(value, (dict, list, tuple)) or len(flat) + indent <= 76 or depth > 20 or not value:
        return flat
    pad = " " * (indent + 2)
    if isinstance(value, dict):
        items = [f"{pad}{json.dumps(str(k), ensure_ascii=False)}: {_compact_json(v, indent + 2, depth + 1)}" for k, v in value.items()]
        return "{\n" + ",\n".join(items) + "\n" + " " * indent + "}"
    items = [pad + _compact_json(v, indent + 2, depth + 1) for v in value]
    return "[\n" + ",\n".join(items) + "\n" + " " * indent + "]"


def truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def bbox_str(loc: Location | None) -> str:
    if loc is None or loc.bbox is None:
        return ""
    b = loc.bbox
    return f"[{b.x0:.1f}, {b.y0:.1f}, {b.x1:.1f}, {b.y1:.1f}]"


def location_str(loc: Location | None, filename: str) -> str:
    if loc is None:
        return ""
    parts = [filename] if filename else []
    if loc.page is not None:
        parts.append(f"p.{loc.page}")
    bb = bbox_str(loc)
    if bb:
        parts.append(bb)
    if loc.path:
        parts.append(loc.path)
    return " · ".join(parts)


def normalize_char_diff(raw: Any) -> list[tuple[str, str, str]] | None:
    """Return [(op, a, b)] with op in equal/delete/insert/replace, or None if unusable."""
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    out: list[tuple[str, str, str]] = []
    for item in raw:
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            return None
        op = str(item[0]).lower()
        a = "" if item[1] is None else str(item[1])
        b = "" if item[2] is None else str(item[2])
        if op.startswith("e") or op == "=":
            op = "equal"
        elif op.startswith("d") or op == "-":
            op = "delete"
        elif op.startswith("i") or op == "+":
            op = "insert"
        elif op.startswith("r") or op == "~":
            op = "replace"
        else:
            return None
        out.append((op, a, b))
    return out


def char_diff_html(ops: list[tuple[str, str, str]], side: str) -> Markup:
    parts: list[str] = []
    total = 0
    for op, a, b in ops:
        if total > MAX_VALUE_CHARS:
            parts.append('<span class="trunc">… (truncated)</span>')
            break
        if op == "equal":
            txt = a if side == "before" else b
            parts.append(html.escape(txt or a))
            total += len(txt)
        elif side == "before" and op in ("delete", "replace") and a:
            parts.append(f"<del>{html.escape(a)}</del>")
            total += len(a)
        elif side == "after" and op in ("insert", "replace") and b:
            parts.append(f"<ins>{html.escape(b)}</ins>")
            total += len(b)
    return Markup("".join(parts))


def value_html(value: Any, char_ops: list[tuple[str, str, str]] | None, side: str) -> Markup:
    if char_ops:
        return char_diff_html(char_ops, side)
    text = format_value(value)
    if not text:
        return Markup('<span class="muted">—</span>')
    text, cut = truncate(text, MAX_VALUE_CHARS)
    out = html.escape(text)
    if cut:
        out += f'<span class="trunc">… (truncated, {len(format_value(value)):,} chars total)</span>'
    return Markup(out)


# --------------------------------------------------------------------------- image embedding
class ImageEmbedder:
    """Turns artifact names into (possibly downscaled) data URIs within a byte budget."""

    def __init__(self, artifacts_dir: Path, budget: int = IMAGE_BUDGET_BYTES) -> None:
        self.dir = artifacts_dir
        self.budget = budget
        self.used = 0
        self.skipped = 0
        self._cache: dict[tuple[str, int], str | None] = {}

    def _path(self, name: str) -> Path | None:
        if not name or "/" in name or "\\" in name or ".." in name:
            return None
        p = self.dir / name
        return p if p.is_file() else None

    def uri(self, name: str | None, max_w: int = SNAPSHOT_MAX_W) -> str | None:
        if not name:
            return None
        key = (name, max_w)
        if key in self._cache:
            return self._cache[key]
        result = None
        path = self._path(name)
        if path is not None:
            try:
                result = self._encode(path, max_w)
            except Exception as exc:  # corrupt image etc.
                log.warning("cannot embed %s: %s", name, exc)
                result = None
        self._cache[key] = result
        return result

    def _encode(self, path: Path, max_w: int) -> str | None:
        raw = path.read_bytes()
        with Image.open(io.BytesIO(raw)) as im:
            im.load()
            w, h = im.size
            if w <= max_w and len(raw) <= 350_000:
                data, mime = raw, "image/png" if (im.format or "").upper() == "PNG" else f"image/{(im.format or 'png').lower()}"
            else:
                img = im.convert("RGB")
                if w > max_w:
                    img = img.resize((max_w, max(1, int(round(h * max_w / float(w))))), Image.LANCZOS)
                buf = io.BytesIO()
                png_buf = io.BytesIO()
                img.save(png_buf, format="PNG", optimize=True)
                img.save(buf, format="JPEG", quality=82, optimize=True)
                if png_buf.tell() <= buf.tell() * 1.2:
                    data, mime = png_buf.getvalue(), "image/png"
                else:
                    data, mime = buf.getvalue(), "image/jpeg"
        enc = base64.b64encode(data).decode("ascii")
        if self.used + len(enc) > self.budget:
            self.skipped += 1
            return None
        self.used += len(enc)
        return f"data:{mime};base64,{enc}"


# --------------------------------------------------------------------------- view model
def sim_fraction(sim: float) -> float:
    """Map a 0-100 similarity onto 0-1 for colouring.

    Forensic comparisons cluster near 100%, so the scale is stretched: <=85%
    is fully red, 100% fully green.
    """
    s = max(0.0, min(100.0, float(sim or 0.0)))
    return max(0.0, min(1.0, (s - 85.0) / 15.0))


def _sim_color(sim: float) -> str:
    hue = int(round(sim_fraction(sim) * 120))
    return f"hsl({hue}, 70%, 42%)"


def _sim_bg(sim: float) -> str:
    hue = int(round(sim_fraction(sim) * 120))
    return f"hsla({hue}, 75%, 45%, 0.28)"


def _ordered_counts(counts: dict[str, int], order: Iterable[str]) -> list[tuple[str, int]]:
    order = list(order)
    items = [(k, int(counts.get(k, 0))) for k in order if counts.get(k)]
    items += sorted((k, int(v)) for k, v in counts.items() if k not in order and v)
    return items


def _summary_counts(comp: ComparisonResult) -> tuple[dict[str, int], dict[str, int]]:
    by_sev = dict(comp.summary.by_severity or {})
    by_cat = dict(comp.summary.by_category or {})
    if not by_sev and comp.differences:
        by_sev = dict(Counter(d.severity for d in comp.differences))
    if not by_cat and comp.differences:
        by_cat = dict(Counter(d.category for d in comp.differences))
    return by_sev, by_cat


def _comparison_label(comp: ComparisonResult, names: dict[str, str]) -> str:
    return f"{names.get(comp.baseline_id, comp.baseline_id)} ↔ {names.get(comp.candidate_id, comp.candidate_id)}"


def _diff_row(d: Difference, comp: ComparisonResult, names: dict[str, str], emb: ImageEmbedder, label: str) -> dict[str, Any]:
    details = d.evidence.details or {}
    ops = normalize_char_diff(details.get("char_diff")) if isinstance(details, dict) else None
    b_name = names.get(comp.baseline_id, comp.baseline_id)
    c_name = names.get(comp.candidate_id, comp.candidate_id)
    details_text = ""
    if details:
        try:
            details_text = json.dumps(details, indent=2, ensure_ascii=False, default=str)
        except Exception:
            details_text = str(details)
    details_text, details_cut = truncate(details_text, MAX_DETAILS_CHARS)
    snaps = []
    for label_s, name in (("Baseline", d.evidence.snapshot_before), ("Candidate", d.evidence.snapshot_after), ("Diff", d.evidence.snapshot_diff)):
        if name:
            snaps.append({"label": label_s, "name": name, "uri": emb.uri(name, HEATMAP_MAX_W if label_s == "Diff" else SNAPSHOT_MAX_W)})
    search = " ".join(
        str(x)
        for x in (
            d.id, d.title, d.description, d.category, d.severity, d.change_type, d.analyzer,
            format_value(d.evidence.before)[:2000], format_value(d.evidence.after)[:2000],
            location_str(d.baseline_location, b_name), location_str(d.candidate_location, c_name),
        )
    ).lower()
    pages = []
    if d.baseline_location and d.baseline_location.page is not None:
        pages.append(d.baseline_location.page)
    if d.candidate_location and d.candidate_location.page is not None:
        pages.append(d.candidate_location.page)
    return {
        "id": d.id,
        "signature": d.signature,
        "comparison_id": comp.comparison_id,
        "comparison_label": label,
        "analyzer": d.analyzer,
        "category": d.category,
        "severity": d.severity,
        "severity_rank": SEVERITY_ORDER.index(d.severity) if d.severity in SEVERITY_ORDER else 9,
        "change_type": d.change_type,
        "title": d.title,
        "description": d.description,
        "b_loc": location_str(d.baseline_location, b_name),
        "c_loc": location_str(d.candidate_location, c_name),
        "page_sort": min(pages) if pages else 0,
        "before_html": value_html(d.evidence.before, ops, "before"),
        "after_html": value_html(d.evidence.after, ops, "after"),
        "has_values": d.evidence.before is not None or d.evidence.after is not None,
        "char_diff": bool(ops),
        "snapshots": snaps,
        "details": details_text,
        "details_cut": details_cut,
        "confidence": d.confidence,
        "shared_with": [names.get(s, s) for s in (d.shared_with or [])],
        "search": search,
    }


def _comparison_view(comp: ComparisonResult, names: dict[str, str], emb: ImageEmbedder) -> dict[str, Any]:
    by_sev, by_cat = _summary_counts(comp)
    total = comp.summary.total or len(comp.differences)
    cat_items = _ordered_counts(by_cat, CATEGORY_ORDER)
    max_cat = max([v for _, v in cat_items], default=0) or 1
    visuals = []
    for pv in comp.page_visuals:
        visuals.append({
            "b": pv.baseline_page + 1,
            "c": pv.candidate_page + 1,
            "ssim": pv.ssim,
            "ratio": pv.pixel_diff_ratio,
            "regions": pv.diff_regions,
            "heatmap": pv.heatmap,
            "uri": emb.uri(pv.heatmap, HEATMAP_MAX_W) if pv.heatmap else None,
        })
    align = [{
        "b": (a.baseline_page + 1) if a.baseline_page is not None else None,
        "c": (a.candidate_page + 1) if a.candidate_page is not None else None,
        "kind": a.kind,
        "similarity": a.similarity,
    } for a in comp.alignment]
    sim = float(comp.similarity or 0.0)
    return {
        "id": comp.comparison_id,
        "label": _comparison_label(comp, names),
        "baseline": names.get(comp.baseline_id, comp.baseline_id),
        "candidate": names.get(comp.candidate_id, comp.candidate_id),
        "similarity": sim,
        "sim_color": _sim_color(sim),
        "identical": comp.identical,
        "detail_level": comp.detail_level,
        "total": total,
        "sev_counts": [(s, int(by_sev.get(s, 0))) for s in SEVERITY_ORDER],
        "cat_counts": [(c, v, round(100.0 * v / max_cat, 1)) for c, v in cat_items],
        "metrics": sorted((k, v) for k, v in (comp.metrics or {}).items()),
        "alignment": align,
        "align_counts": dict(Counter(a.kind for a in comp.alignment)),
        "visuals": visuals,
        "errors": [{"analyzer": e.analyzer, "message": e.message} for e in comp.analyzer_errors],
    }


def _matrix_view(report: JobReport, names: dict[str, str]) -> dict[str, Any] | None:
    docs = report.documents
    if len(docs) < 3:
        return None
    cells: dict[tuple[str, str], Any] = {}
    for cell in report.matrix:
        cells[(cell.doc_a, cell.doc_b)] = cell
        cells[(cell.doc_b, cell.doc_a)] = cell
    rows = []
    for a in docs:
        row = []
        for b in docs:
            if a.doc_id == b.doc_id:
                row.append({"self": True})
                continue
            cell = cells.get((a.doc_id, b.doc_id))
            if cell is None:
                row.append({"missing": True})
            else:
                row.append({
                    "similarity": cell.similarity,
                    "bg": _sim_bg(cell.similarity),
                    "diff_count": cell.diff_count,
                    "critical": cell.critical_count,
                    "comparison_id": cell.comparison_id,
                })
        rows.append({"doc": a, "name": names.get(a.doc_id, a.doc_id), "cells": row})
    return {"docs": [{"id": d.doc_id, "name": names.get(d.doc_id, d.doc_id)} for d in docs], "rows": rows}


def _agreement_view(report: JobReport, names: dict[str, str], limit: int = 1500) -> dict[str, Any] | None:
    """Signatures of baseline-vs-candidate diffs and which candidates share them."""
    if len(report.documents) < 3:
        return None
    full = [c for c in report.comparisons if c.baseline_id == report.baseline_id and c.detail_level == "full"]
    if len(full) < 2:
        return None
    candidates = [c.candidate_id for c in full]
    sigs: dict[str, dict[str, Any]] = {}
    for comp in full:
        for d in comp.differences:
            entry = sigs.get(d.signature)
            if entry is None:
                entry = sigs[d.signature] = {
                    "signature": d.signature, "title": d.title, "category": d.category,
                    "severity": d.severity, "change_type": d.change_type, "docs": set(),
                }
            entry["docs"].add(comp.candidate_id)
    rows = sorted(
        sigs.values(),
        key=lambda e: (-len(e["docs"]), SEVERITY_ORDER.index(e["severity"]) if e["severity"] in SEVERITY_ORDER else 9, e["title"]),
    )
    total = len(rows)
    rows = rows[:limit]
    return {
        "candidates": [{"id": c, "name": names.get(c, c)} for c in candidates],
        "rows": [dict(r, present=[c in r["docs"] for c in candidates], count=len(r["docs"])) for r in rows],
        "total": total,
        "truncated": total > limit,
        "shared_all": sum(1 for r in sigs.values() if len(r["docs"]) == len(candidates)),
    }


def build_context(report: JobReport, job_dir: Path) -> dict[str, Any]:
    emb = ImageEmbedder(Path(job_dir) / "artifacts")
    names = {d.doc_id: d.filename for d in report.documents}
    docs = [{
        "id": d.doc_id, "filename": d.filename, "sha256": d.sha256, "size": human_size(d.size_bytes),
        "size_bytes": d.size_bytes, "pages": d.page_count, "version": d.pdf_version or "-",
        "encrypted": d.encrypted, "baseline": d.is_baseline or d.doc_id == report.baseline_id,
        "scanned_pages": sum(1 for p in d.pages if p.is_scanned),
    } for d in report.documents]

    comparisons = [_comparison_view(c, names, emb) for c in report.comparisons]
    rows: list[dict[str, Any]] = []
    for comp in report.comparisons:
        label = _comparison_label(comp, names)
        for d in comp.differences:
            rows.append(_diff_row(d, comp, names, emb, label))
    rows.sort(key=lambda r: (r["comparison_id"], r["severity_rank"], r["page_sort"]))

    categories = sorted({r["category"] for r in rows}, key=lambda c: CATEGORY_ORDER.index(c) if c in CATEGORY_ORDER else 99)
    change_types = sorted({r["change_type"] for r in rows})
    warnings = list(report.warnings)
    if emb.skipped:
        warnings.append(f"{emb.skipped} image(s) were not embedded because the report size budget was reached.")

    total_by_sev = Counter()
    for c in report.comparisons:
        bs, _ = _summary_counts(c)
        total_by_sev.update(bs)

    return {
        "report": report,
        "job_id": report.job_id,
        "schema_version": report.schema_version,
        "created_at": report.created_at,
        "completed_at": report.completed_at or "",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "mode": report.mode,
        "options_json": json.dumps(report.options.model_dump(), indent=2, default=str),
        "baseline_name": names.get(report.baseline_id, report.baseline_id),
        "docs": docs,
        "comparisons": comparisons,
        "rows": rows,
        "total_rows": len(rows),
        "total_by_sev": [(s, int(total_by_sev.get(s, 0))) for s in SEVERITY_ORDER],
        "categories": categories,
        "change_types": change_types,
        "severities": SEVERITY_ORDER,
        "severity_labels": SEVERITY_LABELS,
        "severity_colors": SEVERITY_COLORS,
        "change_colors": CHANGE_COLORS,
        "matrix": _matrix_view(report, names),
        "agreement": _agreement_view(report, names),
        "warnings": warnings,
        "has_errors": any(c["errors"] for c in comparisons),
    }


def _env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml", "j2", "html.j2"]),
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["pct"] = lambda v, d=1: f"{float(v or 0):.{d}f}"
    return env


def export_html(report: JobReport, job_dir: Path, out_path: Path) -> Path:
    """Render the single-file interactive HTML report to ``out_path``."""
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    ctx = build_context(report, Path(job_dir))
    html_text = _env().get_template("report.html.j2").render(**ctx)
    html_text = _INVALID_CHARS_RE.sub("\ufffd", html_text)
    tmp = out_path.with_name(out_path.name + ".tmp")
    tmp.write_text(html_text, encoding="utf-8")
    tmp.replace(out_path)
    return out_path
