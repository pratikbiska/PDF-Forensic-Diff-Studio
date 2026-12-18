"""AssetsAnalyzer and InteractiveAnalyzer."""
from __future__ import annotations

from conftest import assert_locations_valid, diff_text


# --------------------------------------------------------------------- assets
def test_assets_swapped_image_and_moved_drawing(run_analyzer):
    run = run_analyzer("assets", "base", "v_visual")
    assets = run.of("assets")
    assert assets and all(d.analyzer == "assets" for d in assets)
    image_diffs = [d for d in assets if "image" in diff_text(d)]
    assert image_diffs, "swapped raster image not reported"
    assert any(
        (d.baseline_location and d.baseline_location.page == 1) or (d.candidate_location and d.candidate_location.page == 1)
        for d in image_diffs
    )
    assert any(any(k in diff_text(d) for k in ("draw", "vector", "path")) for d in assets), "vector drawing change not reported"
    assert_locations_valid(run)


def test_assets_identical(run_analyzer):
    run = run_analyzer("assets", "base", "base_copy")
    assert run.diffs == []


# ---------------------------------------------------------------- interactive
def test_interactive_forms_links_annotations_outline(run_analyzer, ms):
    run = run_analyzer("interactive", "base", "v_forms_links")
    cats = {d.category for d in run.diffs}
    assert {"forms", "links", "annotations", "outline"} <= cats, cats

    forms = [
        d
        for d in run.of("forms")
        if ms.BASE_FORM_VALUE in str(d.evidence.before) and ms.EDIT_FORM_VALUE in str(d.evidence.after)
    ]
    assert forms, "form value change not reported"
    assert forms[0].severity == "critical"
    assert forms[0].change_type == "modified"
    assert any(loc and loc.page == 1 for loc in (forms[0].baseline_location, forms[0].candidate_location))

    links = run.of("links")
    assert any(ms.BASE_LINK_URI in diff_text(d) and ms.EDIT_LINK_URI in diff_text(d) for d in links) or (
        any(ms.BASE_LINK_URI in diff_text(d) for d in links) and any(ms.EDIT_LINK_URI in diff_text(d) for d in links)
    )

    annots = run.of("annotations")
    assert any(ms.EDIT_ANNOT_TEXT.lower() in diff_text(d) for d in annots)

    outline = run.of("outline")
    assert any(ms.EDIT_OUTLINE_TITLE.lower() in diff_text(d) for d in outline)
    assert_locations_valid(run)


def test_interactive_identical(run_analyzer):
    run = run_analyzer("interactive", "base", "base_copy")
    assert run.diffs == []
