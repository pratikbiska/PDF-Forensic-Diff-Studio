"""HTTP API via fastapi.testclient (full stack: upload -> job -> result -> reports)."""
from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from app.models.schema import JobReport, JobStatus

from conftest import TEST_DPI

JOB_TIMEOUT_S = 300


@pytest.fixture(scope="module")
def client():
    from app.main import app

    with TestClient(app) as c:
        yield c


def _upload(samples, names):
    return [("files", (f"{n}.pdf", samples[n].read_bytes(), "application/pdf")) for n in names]


def _create(client, samples, names, *, options=None, passwords=None, baseline_index=0):
    return client.post(
        "/api/jobs",
        files=_upload(samples, names),
        data={
            "baseline_index": str(baseline_index),
            "options": json.dumps(options if options is not None else {"dpi": TEST_DPI}),
            "passwords": json.dumps(passwords or {}),
        },
    )


def _wait(client, job_id: str) -> JobStatus:
    deadline = time.time() + JOB_TIMEOUT_S
    while time.time() < deadline:
        r = client.get(f"/api/jobs/{job_id}")
        assert r.status_code == 200
        status = JobStatus.model_validate(r.json())
        if status.status in ("completed", "failed"):
            return status
        time.sleep(0.25)
    raise AssertionError(f"job {job_id} did not finish within {JOB_TIMEOUT_S}s")


@pytest.fixture(scope="module")
def completed_job(client, samples):
    r = _create(client, samples, ["base", "v_text_edit"])
    assert r.status_code == 201, r.text
    status = JobStatus.model_validate(r.json())
    assert status.status in ("queued", "running", "completed")
    final = _wait(client, status.job_id)
    assert final.status == "completed", final.error
    assert final.progress == pytest.approx(1.0)
    return status.job_id


def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert isinstance(body["ocr_available"], bool)
    assert body["version"] == "1.0.0"


def test_inspect_plain(client, samples):
    r = client.post("/api/inspect", files={"file": ("base.pdf", samples["base"].read_bytes(), "application/pdf")})
    assert r.status_code == 200
    body = r.json()
    assert body["filename"] == "base.pdf"
    assert body["valid"] is True and body["encrypted"] is False and body["needs_password"] is False
    assert body["page_count"] == 3


def test_inspect_encrypted_needs_password(client, samples, ms):
    content = samples["v_encrypted"].read_bytes()
    r = client.post("/api/inspect", files={"file": ("v_encrypted.pdf", content, "application/pdf")})
    assert r.status_code == 200
    body = r.json()
    assert body["encrypted"] is True
    assert body["needs_password"] is True
    r2 = client.post(
        "/api/inspect",
        files={"file": ("v_encrypted.pdf", content, "application/pdf")},
        data={"password": ms.USER_PASSWORD},
    )
    assert r2.status_code == 200
    assert r2.json()["needs_password"] is False
    assert r2.json()["page_count"] == 3


def test_job_status_and_listing(client, completed_job):
    r = client.get(f"/api/jobs/{completed_job}")
    assert r.status_code == 200
    st = JobStatus.model_validate(r.json())
    assert st.job_id == completed_job and st.status == "completed"
    listing = client.get("/api/jobs")
    assert listing.status_code == 200
    assert completed_job in [JobStatus.model_validate(j).job_id for j in listing.json()]


def test_result_schema(client, completed_job, ms):
    r = client.get(f"/api/jobs/{completed_job}/result")
    assert r.status_code == 200
    report = JobReport.model_validate(r.json())
    assert report.job_id == completed_job
    assert report.schema_version == "1.0"
    assert [d.doc_id for d in report.documents] == ["d0", "d1"]
    assert report.baseline_id == "d0"
    assert len(report.comparisons) == 1
    comp = report.comparisons[0]
    assert comp.comparison_id == "d0__d1"
    assert comp.differences and comp.summary.total == len(comp.differences)
    assert {"text", "metadata"} <= {d.category for d in comp.differences}
    assert len(report.matrix) == 1
    assert report.options.dpi == TEST_DPI


def test_document_download(client, completed_job, samples):
    r = client.get(f"/api/jobs/{completed_job}/documents/d1/file")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/pdf")
    assert r.content == samples["v_text_edit"].read_bytes()
    assert client.get(f"/api/jobs/{completed_job}/documents/d9/file").status_code == 404


def test_artifacts_served(client, completed_job):
    report = JobReport.model_validate(client.get(f"/api/jobs/{completed_job}/result").json())
    names = [
        n
        for c in report.comparisons
        for d in c.differences
        for n in (d.evidence.snapshot_before, d.evidence.snapshot_after, d.evidence.snapshot_diff)
        if n
    ] + [pv.heatmap for c in report.comparisons for pv in c.page_visuals if pv.heatmap]
    assert names, "expected at least one artifact"
    r = client.get(f"/api/jobs/{completed_job}/artifacts/{names[0]}")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("image/")
    assert r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert client.get(f"/api/jobs/{completed_job}/artifacts/does_not_exist.png").status_code == 404


@pytest.mark.parametrize(
    "name",
    [
        "..%2Fjob.json",
        "..%2F..%2Fjob.json",
        "..%5Cjob.json",
        "%2E%2E%2Fresult.json",
        "%2E%2E",  # (a literal ".." would be normalized away by the HTTP client itself)
        "....%2F%2Fjob.json",
    ],
)
def test_artifact_path_traversal_rejected(client, completed_job, name):
    r = client.get(f"/api/jobs/{completed_job}/artifacts/{name}")
    assert r.status_code in (400, 403, 404, 422)
    assert '"options"' not in r.text and '"comparisons"' not in r.text


def test_reports_endpoints(client, completed_job):
    rj = client.get(f"/api/jobs/{completed_job}/report.json")
    assert rj.status_code == 200
    assert "attachment" in rj.headers.get("content-disposition", "")
    assert json.loads(rj.content)["job_id"] == completed_job

    rh = client.get(f"/api/jobs/{completed_job}/report.html")
    assert rh.status_code == 200
    assert rh.headers["content-type"].startswith("text/html")
    assert "attachment" not in rh.headers.get("content-disposition", "")
    assert "<html" in rh.text.lower()
    rhd = client.get(f"/api/jobs/{completed_job}/report.html", params={"download": 1})
    assert rhd.status_code == 200 and "attachment" in rhd.headers.get("content-disposition", "")

    rp = client.get(f"/api/jobs/{completed_job}/report.pdf")
    assert rp.status_code == 200
    assert "attachment" in rp.headers.get("content-disposition", "")
    assert rp.content[:5] == b"%PDF-"
    # cached: second request returns the same bytes
    assert client.get(f"/api/jobs/{completed_job}/report.pdf").content == rp.content


def test_events_stream_terminates_for_completed_job(client, completed_job):
    with client.stream("GET", f"/api/jobs/{completed_job}/events") as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        body = "".join(r.iter_text())
    events = [line[5:].strip() for line in body.splitlines() if line.startswith("data:")]
    assert events
    assert JobStatus.model_validate(json.loads(events[-1])).status == "completed"


def test_unknown_job(client):
    assert client.get("/api/jobs/nope-does-not-exist").status_code == 404
    assert client.get("/api/jobs/nope-does-not-exist/result").status_code == 404


def test_create_job_requires_two_files(client, samples):
    r = _create(client, samples, ["base"])
    assert r.status_code in (400, 422)


def test_create_job_rejects_non_pdf(client, samples):
    files = _upload(samples, ["base"]) + [("files", ("notes.pdf", b"hello world, not a pdf", "application/pdf"))]
    r = client.post("/api/jobs", files=files, data={"options": "{}", "passwords": "{}"})
    assert r.status_code == 400


def test_create_job_missing_password(client, samples):
    r = _create(client, samples, ["base", "v_encrypted"])
    assert r.status_code == 400
    detail = r.json()["detail"]
    assert detail["error"] == "password_required"
    assert detail["filename"] == "v_encrypted.pdf"


def test_create_job_wrong_password(client, samples):
    r = _create(client, samples, ["base", "v_encrypted"], passwords={"1": "definitely-wrong"})
    assert r.status_code == 400
    assert r.json()["detail"]["error"] == "password_required"


def test_result_conflict_until_completed_then_delete(client, samples, ms):
    r = _create(client, samples, ["base", "v_encrypted"], passwords={"1": ms.USER_PASSWORD})
    assert r.status_code == 201, r.text
    job_id = r.json()["job_id"]
    early = client.get(f"/api/jobs/{job_id}/result")
    if early.status_code != 200:
        assert early.status_code == 409
    final = _wait(client, job_id)
    assert final.status == "completed", final.error
    report = JobReport.model_validate(client.get(f"/api/jobs/{job_id}/result").json())
    assert report.documents[1].encrypted is True

    d = client.delete(f"/api/jobs/{job_id}")
    assert d.status_code in (200, 204)
    assert client.get(f"/api/jobs/{job_id}").status_code == 404
