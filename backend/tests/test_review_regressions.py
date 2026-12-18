"""Regression tests for review findings (detection gaps, memory budget, geometry).

Every test builds its own small PDFs so it does not depend on the demo corpus.
"""
from __future__ import annotations

import io
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pikepdf
import pytest

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

LINES = [
    "Invoice number 2024-001 for consulting services.",
    "Amount payable: 100 USD within thirty days.",
    "Payment terms net 30 apply to this invoice.",
    "Contact accounts at example dot com for questions.",
]


# --------------------------------------------------------------------------- builders
def _text_doc(lines: list[str] = LINES, size=(595, 842), extra: Callable[[Any], None] | None = None) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=size[0], height=size[1])
    for i, line in enumerate(lines):
        page.insert_text((72, 100 + 30 * i), line, fontsize=12, fontname="helv")
    if extra:
        extra(page)
    data = doc.tobytes()
    doc.close()
    return data


def _write(tmp: Path, name: str, data: bytes) -> Path:
    p = tmp / name
    p.write_bytes(data)
    return p


def _append_content(data: bytes, ops: bytes) -> bytes:
    """Append raw content-stream operators to page 1 (uses the page's first font)."""
    doc = fitz.open("pdf", data)
    page = doc[0]
    font = page.get_fonts()[0][4]
    xref = page.get_contents()[0]
    doc.update_stream(xref, doc.xref_stream(xref) + b"\n" + ops.replace(b"/F", b"/" + font.encode()))
    out = doc.tobytes()
    doc.close()
    return out


def _pike_edit(data: bytes, fn: Callable[[pikepdf.Pdf], None]) -> bytes:
    with pikepdf.open(io.BytesIO(data)) as pdf:
        fn(pdf)
        buf = io.BytesIO()
        pdf.save(buf)
        return buf.getvalue()


@pytest.fixture
def run_pair(tmp_path) -> Callable[..., Any]:
    """Run one analyzer on two PDF files; returns (diffs, ctx)."""
    from app.analyzers import ANALYZERS
    from app.analyzers.base import AnalyzerContext
    from app.core.alignment import align_pages
    from app.core.artifacts import ArtifactStore
    from app.core.loader import load_document
    from app.core.render import PageRenderer
    from app.models.schema import CompareOptions

    opened: list[Any] = []

    def _run(analyzer: str, a: Path, b: Path, **opts: Any):
        opts.setdefault("dpi", 72)
        options = CompareOptions(**opts)
        da = load_document("d0", a, a.name, is_baseline=True)
        db = load_document("d1", b, b.name)
        opened.extend([da, db])
        renderer = PageRenderer(dpi=options.dpi)
        art = tmp_path / f"art_{analyzer}_{len(opened)}"
        art.mkdir()
        ctx = AnalyzerContext(
            comparison_id="d0__d1", baseline=da, candidate=db, alignment=align_pages(da, db, renderer),
            options=options, renderer=renderer, artifacts=ArtifactStore(art),
        )
        return ANALYZERS[analyzer]().analyze(ctx), ctx

    yield _run
    for d in opened:
        try:
            d.close()
        except Exception:
            pass


# --------------------------------------------------------------------------- interactive
def _xfa_array(template: bytes) -> Callable[[pikepdf.Pdf], None]:
    def fn(pdf: pikepdf.Pdf) -> None:
        parts = []
        for name, body in (("preamble", b"<xdp:xdp>"), ("template", template), ("postamble", b"</xdp:xdp>")):
            parts += [pikepdf.String(name), pikepdf.Stream(pdf, body)]
        pdf.Root.AcroForm = pdf.make_indirect(pikepdf.Dictionary(Fields=pikepdf.Array(), XFA=pikepdf.Array(parts)))
    return fn


def test_xfa_array_form_added_and_changed(tmp_path, run_pair):
    base = _text_doc()
    a = _write(tmp_path, "a.pdf", base)
    v1 = _write(tmp_path, "v1.pdf", _pike_edit(base, _xfa_array(b"<template>one</template>")))
    v2 = _write(tmp_path, "v2.pdf", _pike_edit(base, _xfa_array(b"<template>two</template>")))

    diffs, _ = run_pair("interactive", a, v1)
    assert any(d.category == "forms" and d.title == "XFA form added" for d in diffs), [d.title for d in diffs]
    diffs, _ = run_pair("interactive", v1, v2)
    assert any(d.category == "forms" and "XFA form definition changed" in d.title for d in diffs), [d.title for d in diffs]


def test_string_javascript_actions_detected(tmp_path, run_pair):
    base = _text_doc()

    def open_action(pdf: pikepdf.Pdf) -> None:
        pdf.Root.OpenAction = pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS=pikepdf.String("app.alert('hi')"))

    def names_tree(pdf: pikepdf.Pdf) -> None:
        action = pdf.make_indirect(pikepdf.Dictionary(S=pikepdf.Name.JavaScript, JS=pikepdf.String("this.print()")))
        pdf.Root.Names = pikepdf.Dictionary(JavaScript=pikepdf.Dictionary(Names=pikepdf.Array([pikepdf.String("doc"), action])))

    a = _write(tmp_path, "a.pdf", base)
    for name, fn, needle in (("oa.pdf", open_action, "app.alert"), ("nt.pdf", names_tree, "this.print")):
        b = _write(tmp_path, name, _pike_edit(base, fn))
        diffs, _ = run_pair("interactive", a, b)
        hits = [d for d in diffs if "JavaScript" in d.title or "action" in d.title.lower()]
        assert hits, f"{name}: no document action diff in {[d.title for d in diffs]}"
        assert any(needle in str(d.evidence.after) for d in hits), [d.evidence.after for d in hits]


# --------------------------------------------------------------------------- render budget
def test_render_pixel_budget_caps_large_pages(tmp_path):
    from app.core.loader import load_document
    from app.core.render import PageRenderer

    p = _write(tmp_path, "big.pdf", _text_doc(size=(4000, 4000)))
    doc = load_document("d0", p, p.name)
    try:
        r = PageRenderer(dpi=150, max_pixels=2_000_000)
        eff = r.effective_dpi(doc, 0)
        assert eff < 150
        img = r.render(doc, 0)
        assert img.shape[0] * img.shape[1] <= 2_000_000
        assert abs(img.shape[1] / 4000.0 - r.page_scale(doc, 0)) < 0.01
        assert r.notices and "render budget" in r.notices[0]
        # Small pages are untouched.
        assert r.effective_dpi(doc, 0, 10) == 10
        # copy=False returns the shared read-only cache entry.
        shared = r.render(doc, 0, copy=False)
        assert not shared.flags.writeable
    finally:
        doc.close()


# --------------------------------------------------------------------------- text
def test_widget_over_body_text_does_not_hide_edit(tmp_path, run_pair):
    def widget(page) -> None:
        w = fitz.Widget()
        w.field_type = fitz.PDF_WIDGET_TYPE_TEXT
        w.field_name = "cover"
        w.rect = fitz.Rect(60, 115, 400, 135)
        w.border_width = 0
        page.add_widget(w)

    a = _write(tmp_path, "a.pdf", _text_doc())
    edited = [l.replace("100", "900") for l in LINES]
    b = _write(tmp_path, "b.pdf", _text_doc(edited, extra=widget))
    diffs, _ = run_pair("text", a, b)
    changed = [d for d in diffs if d.change_type == "modified" and "900" in str(d.evidence.after)]
    assert changed, [d.title for d in diffs]
    assert not [d for d in diffs if d.change_type == "removed"], [d.title for d in diffs]
    assert not [d for d in diffs if d.change_type == "anomaly"], [d.title for d in diffs]


def test_widget_value_still_excluded_from_text(tmp_path, run_pair):
    def widget(value: str):
        def fn(page) -> None:
            w = fitz.Widget()
            w.field_type = fitz.PDF_WIDGET_TYPE_TEXT
            w.field_name = "name"
            w.field_value = value
            w.rect = fitz.Rect(72, 300, 300, 320)
            page.add_widget(w)
        return fn

    a = _write(tmp_path, "a.pdf", _text_doc(extra=widget("Alice")))
    b = _write(tmp_path, "b.pdf", _text_doc(extra=widget("Mallory")))
    diffs, _ = run_pair("text", a, b)
    assert not diffs, [d.title for d in diffs]


def _scan(words_page: bytes, bates: str | None) -> bytes:
    src = fitz.open("pdf", words_page)
    pix = src[0].get_pixmap(dpi=100)
    doc = fitz.open()
    page = doc.new_page(width=src[0].rect.width, height=src[0].rect.height)
    page.insert_image(page.rect, pixmap=pix)
    if bates:
        page.insert_text((450, 820), bates, fontsize=8)
    data = doc.tobytes()
    doc.close()
    src.close()
    return data


def test_scanned_page_with_bates_number_is_image_only(tmp_path, run_pair):
    base = _text_doc(LINES * 3)
    a = _write(tmp_path, "a.pdf", base)
    b = _write(tmp_path, "b.pdf", _scan(base, "BATES-0001"))
    diffs, ctx = run_pair("text", a, b, ocr=False)
    assert any("image-only" in d.title for d in diffs), [d.title for d in diffs]
    assert not [d for d in diffs if d.severity == "critical"], [d.title for d in diffs]
    assert "text_similarity" not in ctx.metrics or ctx.metrics["text_similarity"] != 0.0


def test_hidden_text_render_mode_7_and_covered_text(tmp_path, run_pair):
    a_bytes = _text_doc()
    a = _write(tmp_path, "a.pdf", a_bytes)
    mode7 = _write(tmp_path, "m7.pdf", _append_content(
        a_bytes, b"q BT /F 12 Tf 7 Tr 72 250 Td (Hidden mode seven instruction) Tj ET Q"))
    covered = _write(tmp_path, "cov.pdf", _append_content(
        a_bytes,
        b"q BT /F 12 Tf 0 g 72 300 Td (Secret clause buyer waives rights) Tj ET Q\n"
        b"q 1 1 1 rg 66 293 290 22 re f Q",
    ))
    for path, kind in ((mode7, "render_invisible"), (covered, "not_visible")):
        diffs, _ = run_pair("text", a, path)
        anomalies = [d for d in diffs if d.change_type == "anomaly" and d.evidence.details.get("anomaly") == kind]
        assert anomalies, f"{path.name}: {[d.title for d in diffs]}"


def test_swapped_values_do_not_report_reading_order(tmp_path, run_pair):
    a = _write(tmp_path, "a.pdf", _text_doc(["Pay Alice 100", "Pay Bob 900"]))
    b = _write(tmp_path, "b.pdf", _text_doc(["Pay Alice 900", "Pay Bob 100"]))
    diffs, _ = run_pair("text", a, b)
    assert not [d for d in diffs if "Reading order" in d.title], [d.title for d in diffs]
    assert len([d for d in diffs if d.severity == "critical"]) == 2


def test_anomaly_boxes_stay_inside_page(tmp_path, run_pair):
    a_bytes = _text_doc()
    a = _write(tmp_path, "a.pdf", a_bytes)
    b = _write(tmp_path, "b.pdf", _append_content(
        a_bytes, b"q BT /F 12 Tf 700 300 Td (Text placed outside the page) Tj ET Q"))
    diffs, ctx = run_pair("text", a, b)
    outside = [d for d in diffs if d.evidence.details.get("anomaly") == "outside_page"]
    assert outside
    for d in outside:
        for loc in (d.baseline_location, d.candidate_location):
            assert loc and loc.bbox
            assert 0 <= loc.bbox.x0 <= loc.bbox.x1 <= 595 + 1e-6
            assert 0 <= loc.bbox.y0 <= loc.bbox.y1 <= 842 + 1e-6


# --------------------------------------------------------------------------- visual
def _rect_doc(rgb) -> bytes:
    def extra(page) -> None:
        page.draw_rect(fitz.Rect(72, 300, 272, 400), color=None, fill=rgb)
    return _text_doc(extra=extra)


def test_hue_only_change_is_visual_difference(tmp_path, run_pair):
    a = _write(tmp_path, "a.pdf", _rect_doc((1, 0, 0)))
    b = _write(tmp_path, "b.pdf", _rect_doc((0, 0.5094, 0)))  # ~equal luma
    diffs, ctx = run_pair("visual", a, b)
    assert diffs, "hue-only change not detected"
    assert ctx.page_visuals[0].heatmap
    assert ctx.page_visuals[0].pixel_diff_ratio > 0


def test_ssim_threshold_option_is_used(tmp_path, run_pair):
    a = _write(tmp_path, "a.pdf", _rect_doc((0.5, 0.5, 0.5)))
    b = _write(tmp_path, "b.pdf", _rect_doc((0.52, 0.52, 0.52)))  # tiny delta (< pixel_threshold)
    diffs_low, _ = run_pair("visual", a, b, ssim_threshold=0.0)
    assert not diffs_low  # page SSIM above gate: only hard pixel deltas count
    diffs_high, _ = run_pair("visual", a, b, ssim_threshold=1.0, pixel_threshold=2)
    assert diffs_high and all(d.evidence.details["ssim_map_used"] for d in diffs_high)


def test_cropped_page_is_not_stretched(tmp_path, run_pair):
    a_bytes = _text_doc()
    a = _write(tmp_path, "a.pdf", a_bytes)

    def crop(pdf: pikepdf.Pdf) -> None:
        pdf.pages[0].CropBox = pikepdf.Array([0, 842 - 140, 595, 842])

    b = _write(tmp_path, "b.pdf", _pike_edit(a_bytes, crop))
    diffs, ctx = run_pair("visual", a, b)
    # Unchanged content in the shared top area must not produce regions.
    assert not diffs, [(d.baseline_location.bbox, d.candidate_location.bbox) for d in diffs]
    assert any("overlapping" in w for w in ctx.warnings)


# --------------------------------------------------------------------------- geometry helpers
def test_map_display_rect_clamps_to_destination_page():
    from app.analyzers.base import map_display_rect

    doc = fitz.open()
    doc.new_page(width=800, height=842)
    doc.new_page(width=595, height=842)
    p1, p2 = doc[0], doc[1]
    r = map_display_rect(p1, p2, (700, 531, 790, 543))
    assert 0 <= r.x0 <= r.x1 <= 595 and 0 <= r.y0 <= r.y1 <= 842
    assert r.x1 == 595 and r.y0 == 531
    doc.close()


# --------------------------------------------------------------------------- alignment
def test_vectorized_similarity_matches_pairwise():
    import random
    from collections import Counter

    from app.core import alignment as al

    rng = random.Random(7)
    vocab = [f"w{i}" for i in range(80)]

    def fp(tokens):
        return al.PageFingerprint(
            tokens=len(tokens), shingles=al._shingles(tokens), bag=Counter(tokens),
            text_digest=str(hash(tuple(tokens))), render_digest="r",
            thumb=np.random.RandomState(len(tokens)).rand(al._THUMB * al._THUMB).astype(np.float32),
            thumb_mean=200.0, flat=False, aspect=0.7,
        )

    fa = [fp(rng.choices(vocab, k=rng.choice([0, 1, 2, 5, 40]))) for _ in range(25)]
    fb = [fa[i] if i % 3 == 0 else fp(rng.choices(vocab, k=rng.choice([0, 2, 5, 40]))) for i in range(22)]
    th = al._thumb_similarity_matrix(fa, fb)
    vec = al._vectorized_similarity(fa, fb, th)
    loop = np.array([[al._pair_similarity(a, b, float(th[i, j])) for j, b in enumerate(fb)] for i, a in enumerate(fa)])
    assert np.allclose(vec, loop, atol=1e-12)


# --------------------------------------------------------------------------- reports
def test_pdf_report_renders_cjk(tmp_path):
    from reportlab.platypus import SimpleDocTemplate

    from app.reports.pdf_report import _Ctx

    c = _Ctx()
    out = tmp_path / "cjk.pdf"
    SimpleDocTemplate(str(out)).build([c.para('Text changed: "原始" -> "变更" かな 한국어 <b>&')])
    with fitz.open(out) as d:
        text = d[0].get_text()
    assert "变更" in text and "原始" in text and "かな" in text and "한국어" in text
    assert "<b>&" in text
