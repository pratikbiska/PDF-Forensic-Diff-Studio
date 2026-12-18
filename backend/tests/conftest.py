"""Shared pytest fixtures.

* Makes the ``backend`` directory importable (``from app... import ...``).
* Points the application data dir at a throw-away temp directory BEFORE any
  ``app`` module is imported (config reads env vars at import time).
* Builds the demo corpus once per session with ``scripts/make_samples.py``.
* Offers ``run_analyzer`` to execute a single analyzer on a document pair.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import sys
import tempfile
import warnings
from pathlib import Path
from typing import Any, Callable

import pytest

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

_DATA_DIR = Path(tempfile.mkdtemp(prefix="pdfcmp_test_data_"))
os.environ.setdefault("PDFCMP_DATA_DIR", str(_DATA_DIR))
os.environ.setdefault("PDFCMP_WORKERS", "1")
# Run jobs inside the worker thread (no child processes) for fast, debuggable tests.
os.environ.setdefault("PDFCMP_JOB_ISOLATION", "thread")

warnings.filterwarnings("ignore", category=DeprecationWarning)
warnings.filterwarnings("ignore", message=".*fitz.*", category=FutureWarning)


def _load_make_samples():
    path = BACKEND_DIR / "scripts" / "make_samples.py"
    spec = importlib.util.spec_from_file_location("make_samples", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["make_samples"] = module
    spec.loader.exec_module(module)
    return module


make_samples = _load_make_samples()

# Fast but still meaningful rendering resolution for the test-suite.
TEST_DPI = 72


# ---------------------------------------------------------------------------
# Sample corpus
# ---------------------------------------------------------------------------
@pytest.fixture(scope="session")
def ms():
    """The make_samples module (constants + builders)."""
    return make_samples


@pytest.fixture(scope="session")
def samples(tmp_path_factory) -> dict[str, Path]:
    """Spec corpus plus a few derived documents used by specific tests."""
    out = tmp_path_factory.mktemp("samples")
    paths = make_samples.build_samples(out)

    # Byte-identical copy of the baseline (identical-file short circuit).
    copy = out / "base_copy.pdf"
    shutil.copyfile(paths["base"], copy)
    paths["base_copy"] = copy

    # Text edits on a page displayed rotated by 90 degrees (display-space bbox check).
    paths["v_text_edit_rotated"] = make_samples.build_custom(
        out / "v_text_edit_rotated.pdf",
        make_samples.text_edit_variant(),
        make_samples.rotate_first_page,
    )

    # Same text edits + visual edits: shares text-diff signatures with v_text_edit.
    combo = make_samples.text_edit_variant()
    vis = make_samples.visual_variant()
    combo.drawing_offset = vis.drawing_offset
    combo.drawing_fill = vis.drawing_fill
    combo.drawing_stroke = vis.drawing_stroke
    combo.image_pattern = vis.image_pattern
    paths["v_text_visual"] = make_samples.build_custom(out / "v_text_visual.pdf", combo)

    # Typography change: second paragraph switches Times-Roman 12 -> Courier 11.
    typo = make_samples.Variant(body_font_2="cour", body_size_2=11.0)
    paths["v_typography"] = make_samples.build_custom(out / "v_typography.pdf", typo)
    return paths


# ---------------------------------------------------------------------------
# Analyzer harness
# ---------------------------------------------------------------------------
class AnalyzerRun:
    """Result of running one analyzer on a (baseline, candidate) pair."""

    def __init__(self, diffs, ctx):
        self.diffs = diffs
        self.ctx = ctx
        self.baseline_pages = [(p.width, p.height) for p in ctx.baseline.info.pages]
        self.candidate_pages = [(p.width, p.height) for p in ctx.candidate.info.pages]

    def of(self, category: str | None = None, change_type: str | None = None):
        return [
            d
            for d in self.diffs
            if (category is None or d.category == category) and (change_type is None or d.change_type == change_type)
        ]


@pytest.fixture
def run_analyzer(tmp_path, samples) -> Callable[..., AnalyzerRun]:
    """``run_analyzer("text", "base", "v_text_edit", **options)``."""
    from app.analyzers import ANALYZERS
    from app.analyzers.base import AnalyzerContext
    from app.core.alignment import align_pages
    from app.core.artifacts import ArtifactStore
    from app.core.loader import load_document
    from app.core.render import PageRenderer
    from app.models.schema import CompareOptions

    opened: list[Any] = []

    def _run(
        analyzer: str,
        baseline: str,
        candidate: str,
        *,
        baseline_password: str | None = None,
        candidate_password: str | None = None,
        **opts: Any,
    ) -> AnalyzerRun:
        opts.setdefault("dpi", TEST_DPI)
        options = CompareOptions(**opts)
        b = load_document("d0", samples[baseline], samples[baseline].name, password=baseline_password, is_baseline=True)
        opened.append(b)
        c = load_document("d1", samples[candidate], samples[candidate].name, password=candidate_password)
        opened.append(c)
        renderer = PageRenderer(dpi=options.dpi)
        alignment = align_pages(b, c, renderer)
        art_dir = tmp_path / f"artifacts_{analyzer}_{len(opened)}"
        art_dir.mkdir(parents=True, exist_ok=True)
        ctx = AnalyzerContext(
            comparison_id="d0__d1",
            baseline=b,
            candidate=c,
            alignment=alignment,
            options=options,
            renderer=renderer,
            artifacts=ArtifactStore(art_dir),
        )
        diffs = ANALYZERS[analyzer]().analyze(ctx)
        return AnalyzerRun(diffs, ctx)

    yield _run
    for doc in opened:
        try:
            doc.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Assertion helpers (importable from tests via ``from conftest import ...``)
# ---------------------------------------------------------------------------
def diff_text(d) -> str:
    """Lower-cased JSON dump of a Difference for loose content matching."""
    return json.dumps(d.model_dump(mode="json"), default=str).lower()


def assert_bbox_in_page(bbox, size: tuple[float, float], tol: float = 2.0) -> None:
    w, h = size
    assert bbox.x0 <= bbox.x1 + 1e-6 and bbox.y0 <= bbox.y1 + 1e-6, f"degenerate bbox {bbox}"
    assert -tol <= bbox.x0 and bbox.x1 <= w + tol, f"bbox {bbox} outside page width {w}"
    assert -tol <= bbox.y0 and bbox.y1 <= h + tol, f"bbox {bbox} outside page height {h}"


def assert_locations_valid(run: AnalyzerRun) -> None:
    """Every page/bbox of every difference must be within its page (display space)."""
    for d in run.diffs:
        for loc, pages in ((d.baseline_location, run.baseline_pages), (d.candidate_location, run.candidate_pages)):
            if loc is None or loc.page is None:
                continue
            assert 1 <= loc.page <= len(pages), f"{d.title}: page {loc.page} out of range"
            if loc.bbox is not None:
                assert_bbox_in_page(loc.bbox, pages[loc.page - 1])


# ---------------------------------------------------------------------------
# End-to-end engine run shared by engine + report tests
# ---------------------------------------------------------------------------
ENGINE_DOCS = {
    "d0": "base",  # baseline
    "d1": "v_text_edit",
    "d2": "v_text_visual",  # same text edits as d1 + visual edits
    "d3": "v_forms_links",
}


@pytest.fixture(scope="session")
def engine_run(tmp_path_factory, samples):
    """Run the full engine once: baseline + 3 candidates, baseline mode."""
    from app.core.engine import InputFile, run_comparison
    from app.models.schema import CompareOptions

    job_dir = tmp_path_factory.mktemp("engine_job")
    files = [InputFile(doc_id=doc_id, filename=f"{name}.pdf", path=samples[name]) for doc_id, name in ENGINE_DOCS.items()]
    progress_calls: list[tuple[float, str]] = []
    report = run_comparison(
        "job-e2e",
        job_dir,
        files,
        "d0",
        CompareOptions(mode="baseline", dpi=TEST_DPI),
        lambda f, m: progress_calls.append((f, m)),
    )
    return {"report": report, "job_dir": job_dir, "progress": progress_calls}
