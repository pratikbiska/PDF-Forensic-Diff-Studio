"""Report exporters: JSON, self-contained HTML, PDF."""
from __future__ import annotations

import json

from app.reports.html_report import export_html
from app.reports.json_report import export_json
from app.reports.pdf_report import export_pdf

try:
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz


def test_export_json(engine_run, tmp_path):
    report = engine_run["report"]
    out = export_json(report, tmp_path / "report.json")
    assert out.exists()
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["job_id"] == report.job_id
    assert data["schema_version"] == "1.0"
    assert len(data["comparisons"]) == len(report.comparisons)


def test_export_html_contains_evidence(engine_run, tmp_path):
    report = engine_run["report"]
    out = export_html(report, engine_run["job_dir"], tmp_path / "report.html")
    assert out.exists()
    html = out.read_text(encoding="utf-8")
    assert "<html" in html.lower() and "</html>" in html.lower()
    full = [c for c in report.comparisons if c.detail_level == "full"]
    diffs = [d for c in full for d in c.differences]
    assert diffs
    # each evidence row shows its difference id
    for d in diffs[:25]:
        assert d.id in html, f"difference {d.id} missing from HTML"
    # self-contained: snapshots embedded as data URIs, no references to artifact files
    if any(d.evidence.snapshot_before or d.evidence.snapshot_after for d in diffs):
        assert "data:image/png;base64," in html or "data:image/jpeg;base64," in html
    for doc in report.documents:
        assert doc.sha256 in html


def test_export_pdf_opens(engine_run, tmp_path):
    report = engine_run["report"]
    out = export_pdf(report, engine_run["job_dir"], tmp_path / "report.pdf")
    assert out.exists()
    assert out.read_bytes()[:5] == b"%PDF-"
    with fitz.open(out) as doc:
        assert doc.page_count >= 1
        text = "".join(p.get_text() for p in doc)
    assert report.documents[0].filename in text or report.documents[0].sha256[:16] in text
