"""ContainerAnalyzer and MetadataAnalyzer."""
from __future__ import annotations

from conftest import assert_locations_valid, diff_text


def _paths(d) -> set[str]:
    return {loc.path for loc in (d.baseline_location, d.candidate_location) if loc is not None and loc.path}


# ------------------------------------------------------------------ container
def test_container_inserted_page_structure_diff(run_analyzer):
    run = run_analyzer("container", "base", "v_inserted_page")
    structure = run.of("structure", "added")
    assert len(structure) == 1
    d = structure[0]
    assert d.analyzer == "container"
    assert d.severity == "critical"
    assert d.candidate_location is not None and d.candidate_location.page == 2
    bbox = d.candidate_location.bbox
    assert bbox is not None
    assert abs(bbox.x1 - bbox.x0 - 612) < 1 and abs(bbox.y1 - bbox.y0 - 792) < 1
    assert not run.of("structure", "removed")
    # page count change 3 -> 4 is reported at container level
    assert any(d.evidence.before == 3 and d.evidence.after == 4 for d in run.of("container"))
    assert_locations_valid(run)


def test_container_deleted_page_when_reversed(run_analyzer):
    run = run_analyzer("container", "v_inserted_page", "base")
    removed = run.of("structure", "removed")
    assert len(removed) == 1
    assert removed[0].baseline_location.page == 2
    assert removed[0].severity == "critical"


def test_container_rotation_change(run_analyzer):
    run = run_analyzer("container", "base", "v_rotated")
    rot = [d for d in run.of("container") if "rotat" in diff_text(d)]
    assert rot, "rotation change not reported"
    pages = {loc.page for d in rot for loc in (d.baseline_location, d.candidate_location) if loc is not None}
    assert 1 in pages
    assert any(d.evidence.before in (0, "0") and d.evidence.after in (90, "90") for d in rot) or any(
        "90" in diff_text(d) for d in rot
    )
    # the rotated page bboxes must be expressed in display (rotated) space: 792 x 612
    assert run.candidate_pages[0] == (792.0, 612.0) or (
        abs(run.candidate_pages[0][0] - 792) < 1 and abs(run.candidate_pages[0][1] - 612) < 1
    )
    assert_locations_valid(run)


def test_container_encryption_reported(run_analyzer, ms):
    run = run_analyzer("container", "base", "v_encrypted", candidate_password=ms.USER_PASSWORD)
    assert run.ctx.candidate.info.encrypted is True
    assert any("encrypt" in diff_text(d) for d in run.diffs)


def test_container_identical_copy_has_no_significant_diffs(run_analyzer):
    run = run_analyzer("container", "base", "base_copy")
    assert not [d for d in run.diffs if d.severity in ("critical", "major")]


def test_container_hash_and_size_changes(run_analyzer):
    run = run_analyzer("container", "base", "v_visual")
    assert any("sha" in diff_text(d) or "hash" in diff_text(d) for d in run.of("container"))


# ------------------------------------------------------------------- metadata
def test_metadata_info_changes(run_analyzer, ms):
    run = run_analyzer("metadata", "base", "v_text_edit")
    diffs = run.of("metadata")
    assert diffs and all(d.analyzer == "metadata" for d in diffs)

    by_path: dict[str, list] = {}
    for d in diffs:
        for p in _paths(d):
            by_path.setdefault(p, []).append(d)

    title = by_path.get("/Info/Title")
    assert title, f"no /Info/Title diff in {sorted(by_path)}"
    assert title[0].change_type == "modified"
    assert title[0].evidence.before == ms.BASE_METADATA["title"]
    assert title[0].evidence.after == ms.EDIT_METADATA["title"]
    assert title[0].severity == "minor"

    author = by_path.get("/Info/Author")
    assert author and author[0].severity == "minor"
    assert author[0].evidence.after == ms.EDIT_METADATA["author"]

    assert "/Info/ModDate" in by_path
    revision = by_path.get("/Info/Revision")
    assert revision, "custom Info key change not reported"
    assert str(revision[0].evidence.before) == "1" and str(revision[0].evidence.after) == "2"
    assert "/Info/Department" not in by_path  # unchanged custom key

    assert any(p.startswith("xmp") for p in by_path), "XMP changes not reported"
    assert all(d.severity in ("minor", "info") for d in diffs)
    assert all(d.baseline_location is None or d.baseline_location.page is None for d in diffs)


def test_metadata_unchanged(run_analyzer):
    run = run_analyzer("metadata", "base", "v_forms_links")
    assert run.of("metadata") == []
