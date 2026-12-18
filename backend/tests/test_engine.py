"""End-to-end engine: baseline + 3 candidates, matrix, shared_with, identical files."""
from __future__ import annotations

import itertools
import re

from app.core.engine import InputFile, run_comparison
from app.models.schema import SCHEMA_VERSION, CompareOptions, JobReport

from conftest import ENGINE_DOCS, TEST_DPI


def _norm(v) -> str:
    return re.sub(r"\W", "", str(v or "")).lower()


def test_report_shape(engine_run):
    report: JobReport = engine_run["report"]
    assert report.schema_version == SCHEMA_VERSION == "1.0"
    assert report.job_id == "job-e2e"
    assert report.mode == "baseline"
    assert report.baseline_id == "d0"
    assert [d.doc_id for d in report.documents] == list(ENGINE_DOCS)
    assert [d.is_baseline for d in report.documents] == [True, False, False, False]
    for doc in report.documents:
        assert len(doc.sha256) == 64
        assert doc.page_count == 3 == len(doc.pages)
        assert doc.size_bytes > 0
    assert report.completed_at


def test_full_and_lite_comparisons(engine_run):
    report: JobReport = engine_run["report"]
    full = {c.comparison_id: c for c in report.comparisons if c.detail_level == "full"}
    lite = {c.comparison_id: c for c in report.comparisons if c.detail_level == "lite"}
    assert set(full) == {"d0__d1", "d0__d2", "d0__d3"}
    cand_pairs = {frozenset(p) for p in itertools.combinations(["d1", "d2", "d3"], 2)}
    assert {frozenset((c.baseline_id, c.candidate_id)) for c in lite.values()} == cand_pairs
    for cid, c in full.items():
        assert c.baseline_id == "d0" and cid == f"{c.baseline_id}__{c.candidate_id}"
        assert not c.identical
        assert 0 < c.similarity < 100
        assert round(c.similarity, 2) == c.similarity
        assert c.summary.total == len(c.differences)
        assert sum(c.summary.by_category.values()) == c.summary.total
        assert sum(c.summary.by_severity.values()) == c.summary.total
        assert len(c.alignment) == 3
        assert all(d.comparison_id == cid for d in c.differences)
        assert len({d.id for d in c.differences}) == len(c.differences)
        assert all(0 <= v <= 1 for k, v in c.metrics.items() if k.endswith("similarity"))


def test_expected_findings_per_candidate(engine_run, ms):
    report: JobReport = engine_run["report"]
    comps = {c.comparison_id: c for c in report.comparisons}
    cats = lambda cid: {d.category for d in comps[cid].differences}  # noqa: E731
    assert {"text", "metadata"} <= cats("d0__d1")
    assert {"text", "visual", "assets"} <= cats("d0__d2")
    assert {"forms", "links", "annotations", "outline"} <= cats("d0__d3")
    # the only text change in d3 is the visible appearance of the edited form field
    for d in comps["d0__d3"].differences:
        if d.category == "text" and d.severity == "critical":
            assert ms.BASE_FORM_VALUE in str(d.evidence.before) or ms.EDIT_FORM_VALUE in str(d.evidence.after), d.title


def test_matrix_filled(engine_run):
    report: JobReport = engine_run["report"]
    ids = list(ENGINE_DOCS)
    pairs = {frozenset(p) for p in itertools.combinations(ids, 2)}
    assert len(report.matrix) == len(pairs) == 6
    assert {frozenset((m.doc_a, m.doc_b)) for m in report.matrix} == pairs
    comp_ids = {c.comparison_id for c in report.comparisons}
    for cell in report.matrix:
        assert 0 <= cell.similarity <= 100
        assert cell.diff_count >= 0 and cell.critical_count >= 0
        assert cell.critical_count <= cell.diff_count
        assert cell.comparison_id is None or cell.comparison_id in comp_ids


def test_shared_with_computed(engine_run, ms):
    report: JobReport = engine_run["report"]
    comps = {c.comparison_id: c for c in report.comparisons}
    for cid, other in (("d0__d1", "d2"), ("d0__d2", "d1")):
        text_mods = [d for d in comps[cid].differences if d.category == "text"]
        for _, old, new in ms.TEXT_REPLACEMENTS:
            hits = [d for d in text_mods if _norm(old) in _norm(d.evidence.before) and _norm(new) in _norm(d.evidence.after)]
            assert hits
            assert other in hits[0].shared_with, hits[0].shared_with
            assert "d3" not in hits[0].shared_with
    # every shared_with entry references a real candidate and never itself
    for c in report.comparisons:
        if c.detail_level != "full":
            continue
        for d in c.differences:
            assert c.candidate_id not in d.shared_with
            assert set(d.shared_with) <= {"d1", "d2", "d3"}


def test_progress_and_result_json(engine_run):
    calls = engine_run["progress"]
    assert calls and all(0.0 <= f <= 1.0 for f, _ in calls)
    result = engine_run["job_dir"] / "result.json"
    assert result.exists()
    reloaded = JobReport.model_validate_json(result.read_text(encoding="utf-8"))
    assert reloaded.job_id == "job-e2e"
    assert len(reloaded.comparisons) == len(engine_run["report"].comparisons)


def test_snapshots_reference_existing_artifacts(engine_run):
    report: JobReport = engine_run["report"]
    art = engine_run["job_dir"] / "artifacts"
    names = [
        n
        for c in report.comparisons
        for d in c.differences
        for n in (d.evidence.snapshot_before, d.evidence.snapshot_after, d.evidence.snapshot_diff)
        if n
    ]
    assert names, "no snapshots generated"
    for n in names:
        assert "/" not in n and "\\" not in n
        assert (art / n).exists(), n
    for c in report.comparisons:
        for pv in c.page_visuals:
            if pv.heatmap:
                assert (art / pv.heatmap).exists()


def test_identical_files_similarity_100(tmp_path, samples):
    files = [
        InputFile(doc_id="d0", filename="base.pdf", path=samples["base"]),
        InputFile(doc_id="d1", filename="base_copy.pdf", path=samples["base_copy"]),
    ]
    report = run_comparison("job-ident", tmp_path, files, "d0", CompareOptions(dpi=TEST_DPI), lambda f, m: None)
    assert len(report.comparisons) == 1
    comp = report.comparisons[0]
    assert comp.comparison_id == "d0__d1"
    assert comp.identical is True
    assert comp.similarity == 100
    assert not [d for d in comp.differences if d.severity in ("critical", "major")]
    assert len(report.matrix) == 1 and report.matrix[0].similarity == 100


def test_matrix_mode_runs_every_pair_full(tmp_path, samples):
    files = [
        InputFile(doc_id="d0", filename="base.pdf", path=samples["base"]),
        InputFile(doc_id="d1", filename="v_text_edit.pdf", path=samples["v_text_edit"]),
        InputFile(doc_id="d2", filename="v_forms_links.pdf", path=samples["v_forms_links"]),
    ]
    opts = CompareOptions(mode="matrix", dpi=TEST_DPI, analyzers=["container", "metadata", "text"])
    report = run_comparison("job-matrix", tmp_path, files, "d0", opts, lambda f, m: None)
    assert report.mode == "matrix"
    assert {c.comparison_id for c in report.comparisons} == {"d0__d1", "d0__d2", "d1__d2"}
    assert all(c.detail_level == "full" for c in report.comparisons)
    assert len(report.matrix) == 3
    analyzers_used = {d.analyzer for c in report.comparisons for d in c.differences}
    assert analyzers_used <= {"container", "metadata", "text"}


def test_encrypted_candidate_with_password(tmp_path, samples, ms):
    files = [
        InputFile(doc_id="d0", filename="base.pdf", path=samples["base"]),
        InputFile(doc_id="d1", filename="v_encrypted.pdf", path=samples["v_encrypted"], password=ms.USER_PASSWORD),
    ]
    report = run_comparison("job-enc", tmp_path, files, "d0", CompareOptions(dpi=TEST_DPI), lambda f, m: None)
    assert report.documents[1].encrypted is True
    comp = report.comparisons[0]
    assert not comp.identical
    # content is identical: no text differences, high similarity
    assert not [d for d in comp.differences if d.category == "text"]
    assert comp.similarity > 80
