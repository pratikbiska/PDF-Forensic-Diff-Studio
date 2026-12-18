"""Pydantic v2 data model -- the SINGLE SOURCE OF TRUTH for the result format.

Coordinate convention: every ``BBox`` is expressed in PDF points in DISPLAY
space, i.e. top-left origin of the page *as rendered* (``/Rotate`` applied,
cropbox-relative).  This is the same space as PyMuPDF ``page.rect`` and a
PDF.js viewport at scale 1, so the frontend can draw boxes directly.
"""

from __future__ import annotations

from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

SCHEMA_VERSION = "1.0"

Severity = Literal["critical", "major", "minor", "info"]
Category = Literal[
    "container",
    "metadata",
    "text",
    "typography",
    "visual",
    "assets",
    "annotations",
    "links",
    "outline",
    "forms",
    "signatures",
    "layers",
    "structure",
]
ChangeType = Literal["added", "removed", "modified", "moved", "anomaly"]

SEVERITY_ORDER: dict[str, int] = {"critical": 0, "major": 1, "minor": 2, "info": 3}


class BBox(BaseModel):
    """Rectangle in PDF points, display space (top-left origin, rotation applied)."""

    x0: float
    y0: float
    x1: float
    y1: float


class Location(BaseModel):
    page: Optional[int] = None  # 1-based
    bbox: Optional[BBox] = None
    path: Optional[str] = None  # e.g. "/Info/Author", "xmp:dc:title", "AcroForm/name", "outline/2/1"


class Evidence(BaseModel):
    before: Any = None
    after: Any = None
    details: dict[str, Any] = Field(default_factory=dict)
    # Artifact FILE NAMES (not URLs) inside the job's artifacts dir.
    snapshot_before: Optional[str] = None
    snapshot_after: Optional[str] = None
    snapshot_diff: Optional[str] = None


class Difference(BaseModel):
    id: str
    signature: str
    comparison_id: str
    analyzer: str
    category: Category
    change_type: ChangeType
    severity: Severity
    title: str
    description: str = ""
    baseline_location: Optional[Location] = None
    candidate_location: Optional[Location] = None
    evidence: Evidence = Field(default_factory=Evidence)
    confidence: float = 1.0
    shared_with: list[str] = Field(default_factory=list)


class PageInfo(BaseModel):
    index: int  # 0-based
    width: float  # display space, points
    height: float
    rotation: int
    mediabox: list[float]
    cropbox: list[float]
    is_scanned: bool = False
    text_chars: int = 0
    image_count: int = 0


class DocumentInfo(BaseModel):
    doc_id: str
    filename: str
    sha256: str
    size_bytes: int
    page_count: int
    pdf_version: Optional[str] = None
    encrypted: bool = False
    is_baseline: bool = False
    pages: list[PageInfo] = Field(default_factory=list)


class PageAlignment(BaseModel):
    """One aligned row. inserted = page only in candidate; deleted = only in baseline."""

    baseline_page: Optional[int] = None  # 0-based
    candidate_page: Optional[int] = None  # 0-based
    kind: Literal["match", "modified", "inserted", "deleted"]
    similarity: float  # 0-1


class PageVisual(BaseModel):
    baseline_page: int  # 0-based
    candidate_page: int  # 0-based
    ssim: float
    pixel_diff_ratio: float
    heatmap: Optional[str] = None  # artifact name
    diff_regions: int = 0


class Summary(BaseModel):
    total: int = 0
    by_category: dict[str, int] = Field(default_factory=dict)
    by_severity: dict[str, int] = Field(default_factory=dict)


class AnalyzerError(BaseModel):
    analyzer: str
    message: str


class ComparisonResult(BaseModel):
    comparison_id: str
    baseline_id: str
    candidate_id: str
    similarity: float  # 0-100
    identical: bool = False
    detail_level: Literal["full", "lite"] = "full"
    alignment: list[PageAlignment] = Field(default_factory=list)
    page_visuals: list[PageVisual] = Field(default_factory=list)
    differences: list[Difference] = Field(default_factory=list)
    summary: Summary = Field(default_factory=Summary)
    metrics: dict[str, float] = Field(default_factory=dict)
    analyzer_errors: list[AnalyzerError] = Field(default_factory=list)


class MatrixCell(BaseModel):
    doc_a: str
    doc_b: str
    similarity: float
    diff_count: int
    critical_count: int
    comparison_id: Optional[str] = None


class CompareOptions(BaseModel):
    mode: Literal["baseline", "matrix"] = "baseline"
    dpi: int = 150  # clamped to 72..300
    ocr: bool = False
    ssim_threshold: float = 0.995
    pixel_threshold: int = 32  # 0-255 grayscale delta
    position_tolerance: float = 1.5  # points
    analyzers: Optional[list[str]] = None  # None = all
    max_snapshots: int = 400

    @field_validator("dpi", mode="before")
    @classmethod
    def _clamp_dpi(cls, v: Any) -> int:
        try:
            v = int(round(float(v)))
        except (TypeError, ValueError):
            return 150
        return max(72, min(300, v))

    @field_validator("ssim_threshold", mode="before")
    @classmethod
    def _clamp_ssim(cls, v: Any) -> float:
        try:
            v = float(v)
        except (TypeError, ValueError):
            return 0.995
        return max(0.0, min(1.0, v))

    @field_validator("pixel_threshold", mode="before")
    @classmethod
    def _clamp_pixel(cls, v: Any) -> int:
        try:
            v = int(round(float(v)))
        except (TypeError, ValueError):
            return 32
        return max(0, min(255, v))

    @field_validator("position_tolerance", mode="before")
    @classmethod
    def _clamp_tol(cls, v: Any) -> float:
        try:
            v = float(v)
        except (TypeError, ValueError):
            return 1.5
        return max(0.0, v)

    @field_validator("max_snapshots", mode="before")
    @classmethod
    def _clamp_snaps(cls, v: Any) -> int:
        try:
            v = int(v)
        except (TypeError, ValueError):
            return 400
        return max(0, v)

    @field_validator("analyzers", mode="before")
    @classmethod
    def _norm_analyzers(cls, v: Any) -> Optional[list[str]]:
        if v is None:
            return None
        if isinstance(v, str):
            v = [s for s in (p.strip() for p in v.split(",")) if s]
        return [str(x).strip().lower() for x in v if str(x).strip()]


class JobStatus(BaseModel):
    job_id: str
    status: Literal["queued", "running", "completed", "failed"]
    progress: float  # 0-1
    stage: str = ""
    message: str = ""
    error: Optional[str] = None
    created_at: str
    updated_at: str


class JobReport(BaseModel):
    schema_version: str = SCHEMA_VERSION
    job_id: str
    created_at: str
    completed_at: Optional[str] = None
    mode: str
    options: CompareOptions
    documents: list[DocumentInfo]
    baseline_id: str
    comparisons: list[ComparisonResult]
    matrix: list[MatrixCell]
    warnings: list[str] = Field(default_factory=list)


__all__ = [
    "SCHEMA_VERSION",
    "SEVERITY_ORDER",
    "Severity",
    "Category",
    "ChangeType",
    "BBox",
    "Location",
    "Evidence",
    "Difference",
    "PageInfo",
    "DocumentInfo",
    "PageAlignment",
    "PageVisual",
    "Summary",
    "AnalyzerError",
    "ComparisonResult",
    "MatrixCell",
    "CompareOptions",
    "JobStatus",
    "JobReport",
]
