"""TextAnalyzer: word diffs, display-space boxes, anomalies, scanned pages."""
from __future__ import annotations

import re

from conftest import assert_bbox_in_page, assert_locations_valid, diff_text

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz


def _norm(value) -> str:
    return re.sub(r"\W", "", str(value or "")).lower()


def _find(diffs, old: str, new: str):
    return [d for d in diffs if _norm(old) in _norm(d.evidence.before) and _norm(new) in _norm(d.evidence.after)]


def _word_rect(path, page0: int, word: str) -> "fitz.Rect":
    with fitz.open(path) as doc:
        for w in doc[page0].get_text("words"):
            if w[4].strip(".,;:") == word:
                return fitz.Rect(w[:4])
    raise AssertionError(f"{word!r} not found")


def _center_in(bbox, rect: "fitz.Rect", tol: float = 4.0) -> bool:
    cx, cy = (bbox.x0 + bbox.x1) / 2, (bbox.y0 + bbox.y1) / 2
    return rect.x0 - tol <= cx <= rect.x1 + tol and rect.y0 - tol <= cy <= rect.y1 + tol


def test_text_word_replacements(run_analyzer, samples, ms):
    run = run_analyzer("text", "base", "v_text_edit")
    modified = run.of("text", "modified")
    for page0, old, new in ms.TEXT_REPLACEMENTS:
        hits = _find(modified, old, new)
        assert hits, f"replacement {old!r}->{new!r} not reported"
        d = hits[0]
        assert d.analyzer == "text"
        assert d.severity == "critical"
        assert d.baseline_location.page == page0 + 1
        assert d.candidate_location.page == page0 + 1
        assert d.baseline_location.bbox is not None and d.candidate_location.bbox is not None
        assert _center_in(d.baseline_location.bbox, _word_rect(samples["base"], page0, old))
        assert _center_in(d.candidate_location.bbox, _word_rect(samples["v_text_edit"], page0, new))
        char_diff = d.evidence.details.get("char_diff")
        assert isinstance(char_diff, list) and char_diff
        assert all(isinstance(op, (list, tuple)) and len(op) == 3 for op in char_diff)
    # unedited page 2 has no text diffs
    assert not [d for d in run.diffs if d.baseline_location and d.baseline_location.page == 2]
    sim = run.ctx.metrics["text_similarity"]
    assert 0.5 < sim < 1.0
    assert_locations_valid(run)


def test_text_identical(run_analyzer):
    run = run_analyzer("text", "base", "base_copy")
    assert run.diffs == []
    assert abs(run.ctx.metrics["text_similarity"] - 1.0) < 1e-6


def test_text_bbox_in_display_space_for_rotated_page(run_analyzer, samples, ms):
    run = run_analyzer("text", "base", "v_text_edit_rotated")
    page0, old, new = ms.TEXT_REPLACEMENTS[0]
    hits = _find(run.of("text", "modified"), old, new)
    assert hits
    d = hits[0]
    # candidate page 1 is displayed rotated: 792 wide x 612 high
    w, h = run.candidate_pages[0]
    assert abs(w - 792) < 1 and abs(h - 612) < 1
    cb = d.candidate_location.bbox
    assert_bbox_in_page(cb, (w, h))
    # expected display rect = unrotated word rect mapped through the rotation matrix
    with fitz.open(samples["v_text_edit_rotated"]) as doc:
        page = doc[page0]
        unrot = _word_rect(samples["v_text_edit"], page0, new)
        expected = unrot * page.rotation_matrix
    assert _center_in(cb, expected), f"candidate bbox {cb} not near display rect {expected}"
    # baseline side (unrotated) stays in its own space
    assert _center_in(d.baseline_location.bbox, _word_rect(samples["base"], page0, old))
    assert_locations_valid(run)


def test_text_invisible_text_anomaly(run_analyzer):
    run = run_analyzer("text", "base", "v_invisible")
    anomalies = run.of("text", "anomaly")
    assert anomalies, "hidden render-mode-3 text not flagged"
    hit = [d for d in anomalies if d.candidate_location is not None and d.candidate_location.page == 1]
    assert hit
    assert any(
        any(k in diff_text(d) for k in ("invisible", "hidden", "render")) for d in hit
    )
    assert_locations_valid(run)


def test_text_scanned_page_skipped_without_ocr(run_analyzer):
    run = run_analyzer("text", "base", "v_scanned", ocr=False)
    skipped = [d for d in run.of("text") if d.severity == "info" and "skip" in d.title.lower()]
    assert skipped, "image-only pages should yield an info 'skipped' difference"
    assert run.ctx.warnings
    assert not [d for d in run.of("text") if d.severity == "critical"]
