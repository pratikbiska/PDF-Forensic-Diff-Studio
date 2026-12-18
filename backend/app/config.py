"""Runtime configuration (environment driven)."""

from __future__ import annotations

import os
from pathlib import Path

#: backend/ directory (the Python package root).
BASE_DIR: Path = Path(__file__).resolve().parent.parent
#: Repository root (contains backend/ and frontend/).
PROJECT_DIR: Path = BASE_DIR.parent


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


DATA_DIR: Path = Path(os.environ.get("PDFCMP_DATA_DIR") or (BASE_DIR / "data")).resolve()
JOBS_DIR: Path = DATA_DIR / "jobs"

#: Per-file upload limit in megabytes (PDFCMP_MAX_UPLOAD_MB, MAX_UPLOAD_MB accepted).
MAX_UPLOAD_MB: int = _env_int("PDFCMP_MAX_UPLOAD_MB", _env_int("MAX_UPLOAD_MB", 500))

#: Number of comparison jobs executed concurrently.
WORKERS: int = _env_int("PDFCMP_WORKERS", 2)

#: "process" (default): every job runs in a spawned child process. MuPDF is not
#: thread-safe, so this is the only safe way to run several jobs at once.
#: "thread": run in the worker thread itself (simpler, used by tests / debugging).
JOB_ISOLATION: str = (os.environ.get("PDFCMP_JOB_ISOLATION") or "process").strip().lower()
if JOB_ISOLATION not in ("process", "thread"):
    JOB_ISOLATION = "process"

_cors = os.environ.get("PDFCMP_CORS_ORIGINS")
CORS_ORIGINS: list[str] = (
    [o.strip() for o in _cors.split(",") if o.strip()]
    if _cors
    else ["http://localhost:5173", "http://127.0.0.1:5173"]
)

#: Built frontend served at "/" when present.
FRONTEND_DIST: Path = PROJECT_DIR / "frontend" / "dist"

APP_VERSION = "1.0.0"
