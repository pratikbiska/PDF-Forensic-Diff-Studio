"""TypographyAnalyzer and VisualAnalyzer."""
from __future__ import annotations

from conftest import assert_locations_valid, diff_text

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz


def _intersects(bbox, rect) -> bool:
    return not (bbox.x1 < rect[0] or bbox.x0 > rect[2] or bbox.y1 < rect[1] or bbox.y0 > rect[3])


# ----------------------------------------------------------------- typography
def test_typography_font_swap(run_analyzer):
    run = run_analyzer("typography", "base", "v_typography")
    typo = run.of("typography")
    assert typo and all(d.analyzer == "typography" for d in typo)
    assert any(d.change_type == "added" and "cour" in diff_text(d) for d in typo), "new Courier font not reported"
    span_level = [d for d in typo if d.change_type in ("modified", "moved")]
    assert span_level, "span-level font change not reported"
    assert any(
        (d.candidate_location and d.candidate_location.page) or (d.baseline_location and d.baseline_location.page)
        for d in span_level
    )
    assert all(d.severity in ("minor", "major", "info") for d in typo)
    for d in typo:
        boxes = d.evidence.details.get("boxes")
        if boxes is not None:
            assert len(boxes) <= 200
    assert_locations_valid(run)


def test_typography_identical(run_analyzer):
    run = run_analyzer("typography", "base", "base_copy")
    assert run.diffs == []


# --------------------------------------------------------------------- visual
def test_visual_changes_detected(run_analyzer, ms):
    run = run_analyzer("visual", "base", "v_visual")
    vis = run.of("visual", "modified")
    assert vis
    assert all(d.severity in ("major", "minor") for d in vis)
    assert {d.baseline_location.page for d in vis} == {1}
    targets = [ms.IMAGE_RECT, ms.DRAWING_RECT]
    assert any(_intersects(d.baseline_location.bbox, t) for d in vis for t in targets)
    assert_locations_valid(run)

    pv = {(p.baseline_page, p.candidate_page): p for p in run.ctx.page_visuals}
    assert (0, 0) in pv
    assert pv[(0, 0)].ssim < 1.0 and pv[(0, 0)].pixel_diff_ratio > 0
    assert pv[(0, 0)].diff_regions >= 1
    assert pv[(0, 0)].heatmap and run.ctx.artifacts.exists(pv[(0, 0)].heatmap)
    for key in ((1, 1), (2, 2)):
        if key in pv:
            assert pv[key].ssim >= 0.99
    sim = run.ctx.metrics["visual_similarity"]
    assert 0.0 < sim < 1.0

    snaps = [d.evidence.snapshot_diff for d in vis if d.evidence.snapshot_diff]
    for name in snaps:
        assert run.ctx.artifacts.exists(name)


def test_visual_identical(run_analyzer):
    run = run_analyzer("visual", "base", "base_copy")
    assert run.diffs == []
    assert run.ctx.metrics["visual_similarity"] >= 0.999


def test_visual_rotated_page_boxes_in_display_space(run_analyzer):
    run = run_analyzer("visual", "base", "v_rotated")
    w, h = run.candidate_pages[0]
    assert abs(w - 792) < 1 and abs(h - 612) < 1
    assert_locations_valid(run)
