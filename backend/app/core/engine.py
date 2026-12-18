"""Comparison engine: orchestrates loading, alignment, analyzers, snapshots and scoring."""

from __future__ import annotations

import json
import logging
import os
import time
import traceback
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from app.analyzers.base import AnalyzerContext
from app.core.alignment import align_pages, identity_alignment
from app.core.artifacts import ArtifactStore
from app.core.loader import LoadedDocument, load_document
from app.core.render import PageRenderer
from app.models.schema import (
    SEVERITY_ORDER,
    AnalyzerError,
    CompareOptions,
    ComparisonResult,
    Difference,
    DocumentInfo,
    JobReport,
    MatrixCell,
    PageVisual,
    Summary,
)

log = logging.getLogger(__name__)

ProgressFn = Callable[[float, str], None]

#: Weighted count normalizer for the structure score.
_STRUCTURE_NORMALIZER = 40.0
_SEVERITY_WEIGHTS = {"critical": 3.0, "major": 2.0, "minor": 1.0, "info": 0.25}
_METRIC_WEIGHTS = {"text_similarity": 0.5, "visual_similarity": 0.35, "structure_score": 0.15}
#: Relative cost of a lite comparison vs a full one (for progress estimation).
_LITE_COST = 0.35


class JobCancelled(BaseException):
    """Raised from a progress callback to abort a job.

    Derives from BaseException so analyzer ``except Exception`` blocks cannot swallow it.
    """


@dataclass
class InputFile:
    doc_id: str
    filename: str
    path: Path
    password: Optional[str] = None


@dataclass
class _Plan:
    a: str
    b: str
    detail: str  # "full" | "lite"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# --------------------------------------------------------------------- scoring
def compute_structure_score(differences: list[Difference]) -> float:
    weighted = sum(
        _SEVERITY_WEIGHTS.get(d.severity, 1.0) for d in differences if d.category not in ("text", "visual")
    )
    return max(0.0, 1.0 - weighted / _STRUCTURE_NORMALIZER)


def compute_similarity(metrics: dict[str, float]) -> float:
    """100 * weighted mean of available metrics (weights renormalized when one is missing)."""
    num = 0.0
    den = 0.0
    for key, w in _METRIC_WEIGHTS.items():
        v = metrics.get(key)
        if v is None:
            continue
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if v != v:  # NaN
            continue
        num += w * min(1.0, max(0.0, v))
        den += w
    if den <= 0:
        return 0.0
    return round(100.0 * num / den, 2)


def summarize(differences: list[Difference]) -> Summary:
    return Summary(
        total=len(differences),
        by_category=dict(Counter(d.category for d in differences)),
        by_severity=dict(Counter(d.severity for d in differences)),
    )


# ------------------------------------------------------------------- helpers
def _plan_comparisons(doc_ids: list[str], baseline_id: str, mode: str) -> list[_Plan]:
    plans: list[_Plan] = []
    candidates = [d for d in doc_ids if d != baseline_id]
    if mode == "matrix":
        ordered = [baseline_id] + candidates  # baseline first whenever involved
        for i in range(len(ordered)):
            for j in range(i + 1, len(ordered)):
                plans.append(_Plan(ordered[i], ordered[j], "full"))
    else:
        for c in candidates:
            plans.append(_Plan(baseline_id, c, "full"))
        if len(doc_ids) >= 3:
            for i in range(len(candidates)):
                for j in range(i + 1, len(candidates)):
                    plans.append(_Plan(candidates[i], candidates[j], "lite"))
    return plans


def _selected_analyzers(options: CompareOptions, detail: str, warnings: list[str]) -> list[str]:
    from app.analyzers import ANALYZER_NAMES, LITE_ANALYZERS

    if options.analyzers is None:
        selected = list(ANALYZER_NAMES)
    else:
        requested = set(options.analyzers)
        unknown = sorted(requested - set(ANALYZER_NAMES))
        if unknown:
            msg = f"Unknown analyzers ignored: {', '.join(unknown)}"
            if msg not in warnings:
                warnings.append(msg)
        selected = [n for n in ANALYZER_NAMES if n in requested]
    if detail == "lite":
        selected = [n for n in selected if n in LITE_ANALYZERS]
    return selected


def _row_order(alignment, differences: list[Difference]) -> list[Difference]:
    """Sort: document-level first, then by aligned row, then severity, then analyzer."""
    from app.analyzers import ANALYZER_NAMES

    b_rows: dict[int, int] = {}
    c_rows: dict[int, int] = {}
    for idx, row in enumerate(alignment):
        if row.baseline_page is not None:
            b_rows[row.baseline_page] = idx
        if row.candidate_page is not None:
            c_rows[row.candidate_page] = idx
    an_order = {n: i for i, n in enumerate(ANALYZER_NAMES)}

    def key(d: Difference):
        row = -1
        if d.baseline_location and d.baseline_location.page:
            row = b_rows.get(d.baseline_location.page - 1, 10**6)
        elif d.candidate_location and d.candidate_location.page:
            row = c_rows.get(d.candidate_location.page - 1, 10**6)
        bbox = None
        if d.baseline_location and d.baseline_location.bbox:
            bbox = d.baseline_location.bbox
        elif d.candidate_location and d.candidate_location.bbox:
            bbox = d.candidate_location.bbox
        y = bbox.y0 if bbox else -1.0
        x = bbox.x0 if bbox else -1.0
        return (row, SEVERITY_ORDER.get(d.severity, 9), an_order.get(d.analyzer, 99), y, x)

    return sorted(differences, key=key)


def _dedupe_ids(differences: list[Difference]) -> None:
    seen: Counter = Counter()
    for d in differences:
        seen[d.id] += 1
        if seen[d.id] > 1:
            d.id = f"{d.id}-{seen[d.id]}"


def _created_at(job_dir: Path) -> str:
    meta = job_dir / "job.json"
    try:
        data = json.loads(meta.read_text(encoding="utf-8"))
        if data.get("created_at"):
            return str(data["created_at"])
    except Exception:
        pass
    return utc_now()


def _atomic_write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


# -------------------------------------------------------------- comparison
def _run_pair(
    plan: _Plan,
    docs: dict[str, LoadedDocument],
    options: CompareOptions,
    renderer: PageRenderer,
    artifacts: ArtifactStore,
    job_warnings: list[str],
    progress: ProgressFn,
) -> ComparisonResult:
    from app.analyzers import ANALYZER_IMPORT_ERRORS, ANALYZERS

    a, b = docs[plan.a], docs[plan.b]
    comparison_id = f"{a.doc_id}__{b.doc_id}"
    errors: list[AnalyzerError] = []
    identical = a.info.sha256 == b.info.sha256

    progress(0.0, f"{comparison_id}: aligning pages")
    if identical:
        alignment = identity_alignment(a.info.page_count)
    else:
        try:
            alignment = align_pages(a, b, renderer)
        except Exception as exc:
            log.exception("Alignment failed for %s", comparison_id)
            errors.append(AnalyzerError(analyzer="alignment", message=f"{type(exc).__name__}: {exc}"))
            n = min(a.info.page_count, b.info.page_count)
            from app.models.schema import PageAlignment

            alignment = [PageAlignment(baseline_page=i, candidate_page=i, kind="modified", similarity=0.0) for i in range(n)]
            alignment += [PageAlignment(baseline_page=i, candidate_page=None, kind="deleted", similarity=0.0) for i in range(n, a.info.page_count)]
            alignment += [PageAlignment(baseline_page=None, candidate_page=j, kind="inserted", similarity=0.0) for j in range(n, b.info.page_count)]

    names = _selected_analyzers(options, plan.detail, job_warnings)
    if identical:
        # Byte-identical files: only the container analyzer runs (it reports nothing
        # page-level but keeps the result shape consistent).
        names = [n for n in names if n == "container"]

    ctx = AnalyzerContext(
        comparison_id=comparison_id,
        baseline=a,
        candidate=b,
        alignment=alignment,
        options=options,
        renderer=renderer,
        artifacts=artifacts,
    )

    differences: list[Difference] = []
    total = max(len(names), 1)
    for idx, name in enumerate(names):
        base_f = 0.05 + 0.85 * idx / total
        span = 0.85 / total
        progress(base_f, f"{comparison_id}: {name} analysis")
        if name not in ANALYZERS:
            errors.append(
                AnalyzerError(analyzer=name, message=ANALYZER_IMPORT_ERRORS.get(name, "Analyzer not available"))
            )
            continue

        def sub_progress(f: float, m: str, _b=base_f, _s=span, _n=name) -> None:
            try:
                f = min(1.0, max(0.0, float(f)))
            except (TypeError, ValueError):
                f = 0.0
            progress(_b + _s * f, f"{comparison_id}: {_n} - {m}" if m else f"{comparison_id}: {_n} analysis")

        ctx.progress = sub_progress
        started = time.perf_counter()
        try:
            found = ANALYZERS[name]().analyze(ctx) or []
            good = [d for d in found if isinstance(d, Difference)]
            if len(good) != len(found):
                errors.append(AnalyzerError(analyzer=name, message="Analyzer returned non-Difference items (ignored)"))
            differences.extend(good)
        except JobCancelled:
            raise
        except Exception as exc:
            log.error("Analyzer %s failed on %s:\n%s", name, comparison_id, traceback.format_exc())
            errors.append(AnalyzerError(analyzer=name, message=f"{type(exc).__name__}: {exc}"))
        finally:
            log.info("%s: analyzer %s took %.2fs", comparison_id, name, time.perf_counter() - started)

    _dedupe_ids(differences)
    differences = _row_order(alignment, differences)

    if plan.detail == "full" and differences and options.max_snapshots > 0:
        progress(0.92, f"{comparison_id}: generating evidence snapshots")
        ctx.progress = lambda f, m: progress(0.92 + 0.07 * min(1.0, max(0.0, float(f))), f"{comparison_id}: snapshots")
        try:
            from app.reports.snapshots import generate_snapshots

            generate_snapshots(ctx, differences)
        except JobCancelled:
            raise
        except Exception as exc:
            log.error("Snapshot generation failed on %s:\n%s", comparison_id, traceback.format_exc())
            errors.append(AnalyzerError(analyzer="snapshots", message=f"{type(exc).__name__}: {exc}"))

    # ---- metrics & similarity
    metrics: dict[str, float] = {}
    for k, v in ctx.metrics.items():
        try:
            fv = float(v)
        except (TypeError, ValueError):
            continue
        if fv == fv:
            metrics[str(k)] = fv
    page_visuals = list(ctx.page_visuals)
    if identical:
        metrics["text_similarity"] = 1.0
        metrics["visual_similarity"] = 1.0
        if not page_visuals:
            page_visuals = [
                PageVisual(baseline_page=i, candidate_page=i, ssim=1.0, pixel_diff_ratio=0.0, heatmap=None, diff_regions=0)
                for i in range(a.info.page_count)
            ]
    metrics["structure_score"] = compute_structure_score(differences)
    similarity = 100.0 if identical else compute_similarity(metrics)

    for w in ctx.warnings:
        msg = f"[{comparison_id}] {w}"
        if msg not in job_warnings:
            job_warnings.append(msg)

    progress(1.0, f"{comparison_id}: done")
    return ComparisonResult(
        comparison_id=comparison_id,
        baseline_id=a.doc_id,
        candidate_id=b.doc_id,
        similarity=similarity,
        identical=identical,
        detail_level=plan.detail,  # type: ignore[arg-type]
        alignment=alignment,
        page_visuals=page_visuals,
        differences=differences,
        summary=summarize(differences),
        metrics=metrics,
        analyzer_errors=errors,
    )


def _apply_shared_with(comparisons: list[ComparisonResult], baseline_id: str) -> None:
    """Fill Difference.shared_with with other candidates whose baseline comparison has the same signature."""
    full = [c for c in comparisons if c.detail_level == "full" and c.baseline_id == baseline_id]
    if len(full) < 2:
        return
    sigs = {c.candidate_id: {d.signature for d in c.differences} for c in full}
    for c in full:
        others = [(cid, s) for cid, s in sigs.items() if cid != c.candidate_id]
        for d in c.differences:
            d.shared_with = [cid for cid, s in others if d.signature in s]


def _build_matrix(doc_ids: list[str], comparisons: list[ComparisonResult]) -> list[MatrixCell]:
    by_pair = {frozenset((c.baseline_id, c.candidate_id)): c for c in comparisons}
    cells: list[MatrixCell] = []
    for i in range(len(doc_ids)):
        for j in range(i + 1, len(doc_ids)):
            c = by_pair.get(frozenset((doc_ids[i], doc_ids[j])))
            if c is None:
                cells.append(MatrixCell(doc_a=doc_ids[i], doc_b=doc_ids[j], similarity=0.0, diff_count=0, critical_count=0, comparison_id=None))
                continue
            cells.append(
                MatrixCell(
                    doc_a=c.baseline_id,
                    doc_b=c.candidate_id,
                    similarity=c.similarity,
                    diff_count=c.summary.total,
                    critical_count=c.summary.by_severity.get("critical", 0),
                    comparison_id=c.comparison_id,
                )
            )
    return cells


# ------------------------------------------------------------------ public
def run_comparison(
    job_id: str,
    job_dir: Path,
    files: list[InputFile],
    baseline_id: str,
    options: CompareOptions,
    progress: ProgressFn,
) -> JobReport:
    """Run a full comparison job and write ``job_dir/result.json``.

    Raises PasswordRequiredError / InvalidPdfError when a document cannot be loaded,
    JobCancelled when the progress callback aborts the job.
    """
    job_dir = Path(job_dir)
    job_dir.mkdir(parents=True, exist_ok=True)
    if len(files) < 2:
        raise ValueError("At least two documents are required")
    doc_ids = [f.doc_id for f in files]
    if len(set(doc_ids)) != len(doc_ids):
        raise ValueError("Duplicate document ids")
    if baseline_id not in doc_ids:
        raise ValueError(f"Unknown baseline id {baseline_id!r}")

    created_at = _created_at(job_dir)
    warnings: list[str] = []
    artifacts = ArtifactStore(job_dir / "artifacts")
    renderer = PageRenderer(dpi=options.dpi)
    docs: dict[str, LoadedDocument] = {}

    def report(f: float, m: str) -> None:
        progress(min(1.0, max(0.0, f)), m)

    try:
        # ---- load
        for idx, f in enumerate(files):
            report(0.08 * idx / len(files), f"Loading {f.filename}")
            docs[f.doc_id] = load_document(f.doc_id, f.path, f.filename, f.password, is_baseline=(f.doc_id == baseline_id))
            for p in docs[f.doc_id].info.pages:
                if p.is_scanned and not options.ocr:
                    warnings.append(
                        f"{f.filename}: page {p.index + 1} appears to be scanned/image-only; "
                        "enable OCR for text comparison"
                    )
                    break
        if options.analyzers is not None and not options.analyzers:
            warnings.append("No analyzers selected: only page alignment was computed")

        # ---- compare
        plans = _plan_comparisons(doc_ids, baseline_id, options.mode)
        costs = [1.0 if p.detail == "full" else _LITE_COST for p in plans]
        total_cost = sum(costs) or 1.0
        done_cost = 0.0
        comparisons: list[ComparisonResult] = []
        for plan, cost in zip(plans, costs):
            start = 0.08 + 0.87 * done_cost / total_cost
            span = 0.87 * cost / total_cost

            def pair_progress(f: float, m: str, _s=start, _w=span) -> None:
                report(_s + _w * min(1.0, max(0.0, f)), m)

            comparisons.append(_run_pair(plan, docs, options, renderer, artifacts, warnings, pair_progress))
            done_cost += cost

        # ---- finalize
        report(0.96, "Finalizing report")
        for note in renderer.notices:
            if note not in warnings:
                warnings.append(note)
        _apply_shared_with(comparisons, baseline_id)
        documents: list[DocumentInfo] = [docs[d].info for d in doc_ids]
        result = JobReport(
            job_id=job_id,
            created_at=created_at,
            completed_at=utc_now(),
            mode=options.mode,
            options=options,
            documents=documents,
            baseline_id=baseline_id,
            comparisons=comparisons,
            matrix=_build_matrix(doc_ids, comparisons),
            warnings=warnings,
        )
        _atomic_write(job_dir / "result.json", result.model_dump_json())
        report(1.0, "Completed")
        return result
    finally:
        for d in docs.values():
            d.close()
        renderer.clear()

