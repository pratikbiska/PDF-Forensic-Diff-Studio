"""FastAPI application: REST + SSE API and (optional) static frontend."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import ValidationError

from app import config
from app.core.jobs import JobManager
from app.core.loader import inspect_bytes, looks_like_pdf
from app.models.schema import CompareOptions, JobReport, JobStatus

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("app")

_ARTIFACT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
_DOC_ID_RE = re.compile(r"^d\d{1,4}$")
_CHUNK = 1024 * 1024

# ------------------------------------------------------------ job manager
_manager: Optional[JobManager] = None
_manager_lock = threading.Lock()


def get_manager() -> JobManager:
    """Lazily created singleton (works with and without the lifespan running)."""
    global _manager
    if _manager is None:
        with _manager_lock:
            if _manager is None:
                _manager = JobManager(config.JOBS_DIR, config.WORKERS)
    return _manager


@asynccontextmanager
async def lifespan(_: FastAPI):
    get_manager()
    yield
    global _manager
    if _manager is not None:
        _manager.shutdown(wait=False)
        _manager = None


app = FastAPI(title="PDF Forensic Comparator", version=config.APP_VERSION, lifespan=lifespan)
# No implicit trailing-slash redirects: "/artifacts/.." style URLs must not resolve to another resource.
app.router.redirect_slashes = False
app.add_middleware(
    CORSMiddleware,
    allow_origins=config.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)


# --------------------------------------------------------------- helpers
_ocr_cache: Optional[bool] = None


def ocr_available() -> bool:
    global _ocr_cache
    if _ocr_cache is None:
        try:
            import pytesseract  # type: ignore

            try:
                pytesseract.get_tesseract_version()
                _ocr_cache = True
            except Exception:
                _ocr_cache = False
        except Exception:
            _ocr_cache = False
    return _ocr_cache


def _err(code: int, error: str, message: str = "", **extra: Any) -> HTTPException:
    detail: dict[str, Any] = {"error": error}
    if message:
        detail["message"] = message
    detail.update(extra)
    return HTTPException(status_code=code, detail=detail)


async def _read_upload(upload: UploadFile) -> bytes:
    """Read an upload enforcing MAX_UPLOAD_MB."""
    limit = config.MAX_UPLOAD_MB * 1024 * 1024
    parts: list[bytes] = []
    size = 0
    while True:
        chunk = await upload.read(_CHUNK)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise _err(413, "file_too_large", f"File exceeds {config.MAX_UPLOAD_MB} MB", filename=upload.filename)
        parts.append(chunk)
    return b"".join(parts)


def _safe_filename(name: Optional[str], fallback: str) -> str:
    base = Path((name or "").replace("\\", "/")).name.strip()
    return base or fallback


def _job_dir_or_404(job_id: str) -> Path:
    mgr = get_manager()
    try:
        d = mgr.job_dir(job_id)
    except ValueError:
        raise _err(404, "not_found", "Unknown job")
    if not d.is_dir():
        raise _err(404, "not_found", "Unknown job")
    return d


def _status_or_404(job_id: str) -> JobStatus:
    _job_dir_or_404(job_id)
    st = get_manager().get_status(job_id)
    if st is None:
        raise _err(404, "not_found", "Unknown job")
    return st


# ------------------------------------------------------------------ API
@app.get("/api/health")
def health() -> dict:
    return {"status": "ok", "ocr_available": ocr_available(), "version": config.APP_VERSION}


@app.post("/api/inspect")
async def inspect(file: UploadFile = File(...), password: Optional[str] = Form(None)) -> dict:
    raw = await _read_upload(file)
    result = await run_in_threadpool(inspect_bytes, raw, password or None)
    result["filename"] = _safe_filename(file.filename, "document.pdf")
    result["size_bytes"] = len(raw)
    return result


@app.post("/api/jobs", status_code=201, response_model=JobStatus)
async def create_job(
    files: list[UploadFile] = File(...),
    baseline_index: int = Form(0),
    options: str = Form("{}"),
    passwords: str = Form("{}"),
) -> JobStatus:
    if len(files) < 2:
        raise _err(400, "too_few_files", "Upload at least two PDF files")
    try:
        opts = CompareOptions.model_validate(json.loads(options or "{}"))
    except (json.JSONDecodeError, ValidationError, TypeError) as exc:
        raise _err(400, "invalid_options", str(exc))
    try:
        pw_raw = json.loads(passwords or "{}")
        if not isinstance(pw_raw, dict):
            raise TypeError("passwords must be a JSON object")
        pw_map = {str(k): str(v) for k, v in pw_raw.items() if v is not None and str(v) != ""}
    except (json.JSONDecodeError, TypeError) as exc:
        raise _err(400, "invalid_passwords", str(exc))
    if not 0 <= baseline_index < len(files):
        raise _err(400, "invalid_baseline", f"baseline_index must be between 0 and {len(files) - 1}")

    payload: list[tuple[str, bytes]] = []
    for idx, up in enumerate(files):
        name = _safe_filename(up.filename, f"document_{idx + 1}.pdf")
        raw = await _read_upload(up)
        if not raw:
            raise _err(400, "empty_file", "File is empty", filename=name)
        if not looks_like_pdf(raw):
            raise _err(400, "not_a_pdf", "File is not a PDF (missing %PDF- header)", filename=name)
        pw = pw_map.get(str(idx)) or pw_map.get(name)
        info = await run_in_threadpool(inspect_bytes, raw, pw)
        if info.get("needs_password"):
            raise _err(400, "password_required", info.get("error") or "Password required", filename=name, index=idx)
        if not info.get("valid"):
            raise _err(400, "invalid_pdf", info.get("error") or "Unreadable PDF", filename=name, index=idx)
        payload.append((name, raw))

    passwords_by_index = {str(i): pw_map.get(str(i)) or pw_map.get(n) for i, (n, _) in enumerate(payload)}
    passwords_by_index = {k: v for k, v in passwords_by_index.items() if v}
    try:
        return await run_in_threadpool(get_manager().create_job, payload, baseline_index, opts, passwords_by_index)
    except ValueError as exc:
        raise _err(400, "invalid_request", str(exc))


@app.get("/api/jobs", response_model=list[JobStatus])
def list_jobs() -> list[JobStatus]:
    return get_manager().list_jobs()


@app.get("/api/jobs/{job_id}", response_model=JobStatus)
def get_job(job_id: str) -> JobStatus:
    return _status_or_404(job_id)


@app.delete("/api/jobs/{job_id}")
def delete_job(job_id: str) -> dict:
    _job_dir_or_404(job_id)
    if not get_manager().delete_job(job_id):
        raise _err(404, "not_found", "Unknown job")
    return {"deleted": True, "job_id": job_id}


@app.get("/api/jobs/{job_id}/events")
async def job_events(job_id: str, request: Request) -> StreamingResponse:
    _status_or_404(job_id)
    mgr = get_manager()

    async def stream():
        last_payload = None
        idle = 0
        while True:
            if await request.is_disconnected():
                return
            st = mgr.get_status(job_id)
            if st is None:
                yield 'event: error\ndata: {"error":"not_found"}\n\n'
                return
            payload = st.model_dump_json()
            if payload != last_payload or idle >= 30:  # heartbeat every ~15 s when unchanged
                yield f"data: {payload}\n\n"
                last_payload = payload
                idle = 0
            else:
                idle += 1
            if st.status in ("completed", "failed"):
                return
            await asyncio.sleep(0.5)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no", "Connection": "keep-alive"},
    )


def _completed_report(job_id: str) -> JobReport:
    st = _status_or_404(job_id)
    if st.status != "completed":
        raise _err(409, "not_completed", f"Job is {st.status}", status=st.status)
    rep = get_manager().get_report(job_id)
    if rep is None:
        raise _err(409, "not_completed", "Result is not available")
    return rep


@app.get("/api/jobs/{job_id}/result", response_model=JobReport)
def get_result(job_id: str) -> Response:
    _completed_report(job_id)
    path = get_manager().job_dir(job_id) / "result.json"
    # result.json is already a serialized JobReport: stream it without re-validation.
    return FileResponse(path, media_type="application/json")


@app.get("/api/jobs/{job_id}/documents/{doc_id}/file")
def get_document(job_id: str, doc_id: str) -> FileResponse:
    d = _job_dir_or_404(job_id)
    if not _DOC_ID_RE.match(doc_id):
        raise _err(404, "not_found", "Unknown document")
    path = d / "uploads" / f"{doc_id}.pdf"
    if not path.is_file():
        raise _err(404, "not_found", "Unknown document")
    filename = f"{doc_id}.pdf"
    meta = get_manager().get_job_meta(job_id) or {}
    for f in meta.get("files", []):
        if f.get("doc_id") == doc_id and f.get("filename"):
            filename = f["filename"]
    return FileResponse(path, media_type="application/pdf", filename=filename, content_disposition_type="inline")


_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp", ".svg": "image/svg+xml"}


@app.get("/api/jobs/{job_id}/artifacts/{name}")
def get_artifact(job_id: str, name: str) -> FileResponse:
    d = _job_dir_or_404(job_id)
    if not _ARTIFACT_RE.match(name) or ".." in name:
        raise _err(400, "invalid_name", "Invalid artifact name")
    root = (d / "artifacts").resolve()
    path = (root / name).resolve()
    if path.parent != root or not path.is_file():
        raise _err(404, "not_found", "Unknown artifact")
    media = _IMAGE_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media, headers={"Cache-Control": "private, max-age=86400"})


# ------------------------------------------------------------- exports
_report_locks: dict[tuple[str, str], threading.Lock] = {}
_report_locks_guard = threading.Lock()


def _report_lock(job_id: str, fmt: str) -> threading.Lock:
    with _report_locks_guard:
        return _report_locks.setdefault((job_id, fmt), threading.Lock())


def _generate_report(job_id: str, fmt: str, report: JobReport) -> Path:
    job_dir = get_manager().job_dir(job_id)
    out_dir = job_dir / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / f"report.{fmt}"
    with _report_lock(job_id, fmt):
        if out.is_file() and out.stat().st_size > 0:
            return out
        tmp = out_dir / f".report.{fmt}.tmp"
        if fmt == "json":
            from app.reports.json_report import export_json

            produced = export_json(report, tmp)
        elif fmt == "html":
            from app.reports.html_report import export_html

            produced = export_html(report, job_dir, tmp)
        else:
            from app.reports.pdf_report import export_pdf

            produced = export_pdf(report, job_dir, tmp)
        produced = Path(produced) if produced else tmp
        shutil.move(str(produced), str(out))
        return out


async def _serve_report(job_id: str, fmt: str, download: bool) -> FileResponse:
    report = _completed_report(job_id)
    try:
        path = await run_in_threadpool(_generate_report, job_id, fmt, report)
    except Exception as exc:
        log.exception("Report generation (%s) failed for %s", fmt, job_id)
        raise _err(500, "report_failed", f"{type(exc).__name__}: {exc}")
    media = {"json": "application/json", "html": "text/html; charset=utf-8", "pdf": "application/pdf"}[fmt]
    filename = f"pdf-comparison-{job_id[:8]}.{fmt}"
    disposition = "attachment" if (fmt != "html" or download) else "inline"
    return FileResponse(path, media_type=media, filename=filename, content_disposition_type=disposition)


@app.get("/api/jobs/{job_id}/report.json")
async def report_json(job_id: str) -> FileResponse:
    return await _serve_report(job_id, "json", True)


@app.get("/api/jobs/{job_id}/report.html")
async def report_html(job_id: str, download: int = 0) -> FileResponse:
    return await _serve_report(job_id, "html", bool(download))


@app.get("/api/jobs/{job_id}/report.pdf")
async def report_pdf(job_id: str) -> FileResponse:
    return await _serve_report(job_id, "pdf", True)


@app.api_route("/api/{rest:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"], include_in_schema=False)
def api_not_found(rest: str) -> JSONResponse:
    return JSONResponse({"detail": {"error": "not_found", "message": f"Unknown API route /api/{rest}"}}, status_code=404)


# ------------------------------------------------- static frontend (SPA)
_DIST = config.FRONTEND_DIST
if _DIST.is_dir() and (_DIST / "index.html").is_file():
    _DIST_RESOLVED = _DIST.resolve()

    @app.get("/{full_path:path}", include_in_schema=False)
    def spa(full_path: str) -> FileResponse:
        if full_path:
            candidate = (_DIST_RESOLVED / full_path).resolve()
            try:
                candidate.relative_to(_DIST_RESOLVED)
                if candidate.is_file():
                    return FileResponse(candidate)
            except ValueError:
                pass
        return FileResponse(_DIST_RESOLVED / "index.html", headers={"Cache-Control": "no-cache"})
