"""Sanity checks of the generated demo corpus (independent of the app)."""
from __future__ import annotations

from conftest import make_samples as ms

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz


def test_all_spec_samples_generated(samples):
    for name in ms.SAMPLE_NAMES:
        p = samples[name]
        assert p.exists() and p.stat().st_size > 1000
        assert p.read_bytes()[:5] == b"%PDF-"


def test_base_contains_all_feature_kinds(samples):
    doc = fitz.open(samples["base"])
    try:
        assert doc.page_count == 3
        p0 = doc[0]
        fonts = {f[3] for pg in doc for f in pg.get_fonts(full=True)}
        assert len(fonts) >= 2
        assert p0.get_images(full=True)
        assert p0.get_drawings()
        assert any(l.get("uri") == ms.BASE_LINK_URI for l in p0.get_links())
        assert any(a.info.get("content") == ms.BASE_ANNOT_TEXT for a in p0.annots())
        assert any(w.field_name == ms.FORM_FIELD_NAME and w.field_value == ms.BASE_FORM_VALUE for w in p0.widgets())
        assert [t[1] for t in doc.get_toc()].count(ms.BASE_OUTLINE_TITLE) == 1
        assert doc.metadata["title"] == ms.BASE_METADATA["title"]
        info_xref = int(doc.xref_get_key(-1, "Info")[1].split()[0])
        assert doc.xref_get_key(info_xref, "Department")[1] == "Forensics"
        assert "dc:title" in doc.get_xml_metadata()
    finally:
        doc.close()


def test_variants_have_intended_properties(samples):
    with fitz.open(samples["v_inserted_page"]) as d:
        assert d.page_count == 4
        assert ms.INSERTED_PAGE_TEXT in d[1].get_text()
    with fitz.open(samples["v_rotated"]) as d:
        assert d[0].rotation == 90 and d[1].rotation == 0
    with fitz.open(samples["v_encrypted"]) as d:
        assert d.needs_pass
        assert d.authenticate(ms.USER_PASSWORD)
        assert d.page_count == 3
    with fitz.open(samples["v_scanned"]) as d:
        assert all(not pg.get_text().strip() for pg in d)
        assert all(pg.get_images() for pg in d)
    with fitz.open(samples["v_invisible"]) as d:
        assert any(t["type"] == 3 for t in d[0].get_texttrace())
    with fitz.open(samples["v_text_edit"]) as d:
        text = "".join(pg.get_text() for pg in d)
        for _, old, new in ms.TEXT_REPLACEMENTS:
            assert new in text and old not in text
    with fitz.open(samples["v_forms_links"]) as d:
        p0 = d[0]
        assert any(w.field_value == ms.EDIT_FORM_VALUE for w in p0.widgets())
        assert any(l.get("uri") == ms.EDIT_LINK_URI for l in p0.get_links())


def test_build_samples_returns_paths(tmp_path):
    out = ms.build_samples(tmp_path / "x")
    assert set(out) == set(ms.SAMPLE_NAMES)
    assert all(p.parent == tmp_path / "x" for p in out.values())
