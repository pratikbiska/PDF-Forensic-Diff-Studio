"""Page alignment (Needleman-Wunsch over page fingerprints)."""
from __future__ import annotations

import pytest

from app.core.alignment import align_pages
from app.core.loader import load_document
from app.core.render import PageRenderer

from conftest import TEST_DPI


@pytest.fixture
def align(samples):
    opened = []

    def _align(a: str, b: str):
        da = load_document("d0", samples[a], samples[a].name, is_baseline=True)
        db = load_document("d1", samples[b], samples[b].name)
        opened.extend([da, db])
        return align_pages(da, db, PageRenderer(dpi=TEST_DPI))

    yield _align
    for d in opened:
        d.close()


def test_identical_documents_all_match(align):
    rows = align("base", "base_copy")
    assert [(r.baseline_page, r.candidate_page) for r in rows] == [(0, 0), (1, 1), (2, 2)]
    assert all(r.kind == "match" for r in rows)
    assert all(r.similarity >= 0.999 for r in rows)


def test_inserted_page_yields_exactly_one_inserted_row(align):
    rows = align("base", "v_inserted_page")
    inserted = [r for r in rows if r.kind == "inserted"]
    assert len(inserted) == 1
    assert inserted[0].baseline_page is None and inserted[0].candidate_page == 1
    others = [r for r in rows if r.kind != "inserted"]
    assert all(r.kind == "match" for r in others)
    assert [(r.baseline_page, r.candidate_page) for r in others] == [(0, 0), (1, 2), (2, 3)]
    assert not [r for r in rows if r.kind == "deleted"]


def test_reverse_direction_yields_exactly_one_deleted_row(align):
    rows = align("v_inserted_page", "base")
    deleted = [r for r in rows if r.kind == "deleted"]
    assert len(deleted) == 1
    assert deleted[0].baseline_page == 1 and deleted[0].candidate_page is None
    assert all(r.kind == "match" for r in rows if r.kind != "deleted")
    assert not [r for r in rows if r.kind == "inserted"]


def test_text_edit_pages_are_modified_not_reordered(align, ms):
    rows = align("base", "v_text_edit")
    assert [(r.baseline_page, r.candidate_page) for r in rows] == [(0, 0), (1, 1), (2, 2)]
    edited = {p for p, _, _ in ms.TEXT_REPLACEMENTS}
    for r in rows:
        assert 0.0 <= r.similarity <= 1.0
        if r.baseline_page in edited:
            assert r.kind == "modified" and r.similarity < 0.999
        else:
            assert r.kind == "match"
