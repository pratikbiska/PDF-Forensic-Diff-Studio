"""Job management: persistence, background execution and status tracking.

Layout of a job directory::

    jobs/<job_id>/
        job.json        files meta + options (never passwords)
        status.json     last persisted JobStatus (throttled)
        uploads/d0.pdf  original uploads (doc_id = "d{index}")
        artifacts/      snapshots / heatmaps
        result.json     JobReport (written by the engine)
        reports/        lazily generated exports

Execution: a ThreadPoolExecutor bounds the number of concurrent jobs.  With
``config.JOB_ISOLATION == "process"`` (default) each worker thread runs the
engine in a spawned child process, because MuPDF is not thread-safe; progress
is streamed back over a multiprocessing queue.  With "thread" the engine runs
directly in the worker thread.
"""

from __future__ import annotations

import hashlib
import json
import logging
import multiprocessing as mp
import os
import queue as queue_mod
import re
import shutil
import threading
import time
import traceback
import uuid
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Optional

from app import config
from app.models.schema import CompareOptions, JobReport, JobStatus

log = logging.getLogger(__name__)

_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
_PERSIST_INTERVAL = 1.0
_TERMINAL = ("completed", "failed")


def _now() -> str:
    from app.core.engine import utc_now

    return utc_now()


def _atomic_write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _describe_error(exc: BaseException) -> str:
    from app.core.loader import InvalidPdfError, PasswordRequiredError

    if isinstance(exc, PasswordRequiredError):
        return f"password_required: {exc.filename}"
    if isinstance(exc, InvalidPdfError):
        return f"invalid_pdf: {exc}"
    return f"{type(exc).__name__}: {exc}"


# ------------------------------------------------------- child process entry
def _child_entry(
    job_id: str,
    job_dir: str,
    files: list[dict],
    baseline_id: str,
    options_json: str,
    q: "mp.Queue",
) -> None:  # pragma: no cover - runs in a subprocess
    """Entry point of the isolated worker process."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [job %(process)d] %(name)s: %(message)s")
    try:
        from app.core.engine import InputFile, run_comparison

        last = [0.0]

        def progress(f: float, m: str) -> None:
            now = time.monotonic()
            if now - last[0] >= 0.2 or f >= 1.0:
                last[0] = now
                q.put(("progress", float(f), str(m)))

        run_comparison(
            job_id,
            Path(job_dir),
            [InputFile(doc_id=f["doc_id"], filename=f["filename"], path=Path(f["path"]), password=f.get("password")) for f in files],
            baseline_id,
            CompareOptions.model_validate_json(options_json),
            progress,
        )
        q.put(("done", 1.0, ""))
    except BaseException as exc:  # noqa: BLE001 - report everything to the parent
        log.error("Job %s failed:\n%s", job_id, traceback.format_exc())
        q.put(("error", 0.0, _describe_error(exc)))


class _JobRuntime:
    """In-memory bookkeeping for an active job."""

    def __init__(self) -> None:
        self.future: Optional[Future] = None
        self.cancel = threading.Event()
        self.process: Optional[Any] = None
        self.passwords: dict[str, Optional[str]] = {}
        self.last_persist = 0.0


class JobManager:
    def __init__(self, jobs_dir: Path, workers: int):
        self.jobs_dir = Path(jobs_dir)
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.workers = max(1, int(workers))
        self._executor = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="pdfcmp-job")
        self._lock = threading.RLock()
        self._status: dict[str, JobStatus] = {}
        self._runtime: dict[str, _JobRuntime] = {}
        self._reports: "OrderedDict[str, JobReport]" = OrderedDict()
        self._recover_interrupted()

    # ----------------------------------------------------------- utilities
    def job_dir(self, job_id: str) -> Path:
        if not isinstance(job_id, str) or not _JOB_ID_RE.match(job_id):
            raise ValueError(f"Invalid job id: {job_id!r}")
        return self.jobs_dir / job_id

    def _recover_interrupted(self) -> None:
        """Jobs left queued/running by a previous server process can never finish: mark them failed."""
        for d in self.jobs_dir.iterdir() if self.jobs_dir.exists() else []:
            sf = d / "status.json"
            if not d.is_dir() or not sf.is_file():
                continue
            try:
                st = JobStatus.model_validate_json(sf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if st.status not in _TERMINAL:
                if (d / "result.json").is_file():
                    st = st.model_copy(update={"status": "completed", "progress": 1.0, "stage": "completed", "updated_at": _now()})
                else:
                    st = st.model_copy(
                        update={
                            "status": "failed",
                            "error": "Interrupted: the server stopped before the job finished",
                            "stage": "failed",
                            "updated_at": _now(),
                        }
                    )
                try:
                    _atomic_write_json(sf, st.model_dump(mode="json"))
                except OSError:
                    pass

    def _persist(self, job_id: str, st: JobStatus) -> None:
        try:
            d = self.job_dir(job_id)
            if d.is_dir():
                _atomic_write_json(d / "status.json", st.model_dump(mode="json"))
        except OSError as exc:  # pragma: no cover
            log.warning("Could not persist status of %s: %s", job_id, exc)

    def _update(self, job_id: str, force: bool = False, **fields: Any) -> Optional[JobStatus]:
        with self._lock:
            cur = self._status.get(job_id)
            if cur is None:
                return None
            fields["updated_at"] = _now()
            if "progress" in fields:
                fields["progress"] = round(min(1.0, max(0.0, float(fields["progress"]))), 4)
            new = cur.model_copy(update=fields)
            self._status[job_id] = new
            rt = self._runtime.get(job_id)
            now = time.monotonic()
            due = rt is None or now - rt.last_persist >= _PERSIST_INTERVAL
            if force or new.status != cur.status or due:
                if rt is not None:
                    rt.last_persist = now
                self._persist(job_id, new)
            return new

    # ----------------------------------------------------------------- API
    def create_job(
        self,
        files: list[tuple[str, bytes]],
        baseline_index: int,
        options: CompareOptions,
        passwords: Optional[dict[str, str]] = None,
    ) -> JobStatus:
        if len(files) < 2:
            raise ValueError("At least two PDF files are required")
        if not 0 <= int(baseline_index) < len(files):
            raise ValueError(f"baseline_index {baseline_index} out of range")
        passwords = dict(passwords or {})
        job_id = uuid.uuid4().hex
        job_dir = self.job_dir(job_id)
        uploads = job_dir / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        (job_dir / "artifacts").mkdir(exist_ok=True)

        created = _now()
        rt = _JobRuntime()
        meta_files = []
        for idx, (filename, data) in enumerate(files):
            doc_id = f"d{idx}"
            (uploads / f"{doc_id}.pdf").write_bytes(data)
            pw = passwords.get(str(idx))
            if pw is None:
                pw = passwords.get(filename)
            rt.passwords[doc_id] = pw or None
            meta_files.append(
                {
                    "doc_id": doc_id,
                    "filename": filename,
                    "size_bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "password_supplied": bool(pw),
                }
            )
        baseline_id = f"d{int(baseline_index)}"
        _atomic_write_json(
            job_dir / "job.json",
            {
                "job_id": job_id,
                "created_at": created,
                "baseline_index": int(baseline_index),
                "baseline_id": baseline_id,
                "options": options.model_dump(mode="json"),
                "files": meta_files,
            },
        )
        status = JobStatus(
            job_id=job_id,
            status="queued",
            progress=0.0,
            stage="queued",
            message="Waiting for a worker",
            created_at=created,
            updated_at=created,
        )
        with self._lock:
            self._status[job_id] = status
            self._runtime[job_id] = rt
            self._persist(job_id, status)
            rt.future = self._executor.submit(self._execute, job_id)
        return status

    def get_status(self, job_id: str) -> Optional[JobStatus]:
        with self._lock:
            st = self._status.get(job_id)
            if st is not None:
                return st
        try:
            d = self.job_dir(job_id)
        except ValueError:
            return None
        sf = d / "status.json"
        if sf.is_file():
            try:
                st = JobStatus.model_validate_json(sf.read_text(encoding="utf-8"))
            except Exception:
                st = None
            if st is not None:
                if st.status not in _TERMINAL:  # orphaned (no runtime in this process)
                    if (d / "result.json").is_file():
                        st = st.model_copy(update={"status": "completed", "progress": 1.0, "stage": "completed"})
                    else:
                        st = st.model_copy(update={"status": "failed", "stage": "failed", "error": "Interrupted: the job is no longer running"})
                return st
        if (d / "result.json").is_file():
            ts = _now()
            return JobStatus(job_id=job_id, status="completed", progress=1.0, stage="completed", created_at=ts, updated_at=ts)
        return None

    def get_report(self, job_id: str) -> Optional[JobReport]:
        with self._lock:
            rep = self._reports.get(job_id)
            if rep is not None:
                self._reports.move_to_end(job_id)
                return rep
        try:
            path = self.job_dir(job_id) / "result.json"
        except ValueError:
            return None
        if not path.is_file():
            return None
        try:
            rep = JobReport.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception as exc:
            log.error("Corrupt result.json for %s: %s", job_id, exc)
            return None
        with self._lock:
            self._reports[job_id] = rep
            while len(self._reports) > 8:
                self._reports.popitem(last=False)
        return rep

    def get_job_meta(self, job_id: str) -> Optional[dict]:
        try:
            p = self.job_dir(job_id) / "job.json"
            return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else None
        except (ValueError, OSError, json.JSONDecodeError):
            return None

    def list_jobs(self) -> list[JobStatus]:
        out: list[JobStatus] = []
        if not self.jobs_dir.exists():
            return out
        for d in self.jobs_dir.iterdir():
            if d.is_dir() and _JOB_ID_RE.match(d.name):
                st = self.get_status(d.name)
                if st is not None:
                    out.append(st)
        out.sort(key=lambda s: s.created_at, reverse=True)
        return out

    def delete_job(self, job_id: str) -> bool:
        try:
            d = self.job_dir(job_id)
        except ValueError:
            return False
        with self._lock:
            rt = self._runtime.get(job_id)
            known = job_id in self._status or d.exists()
            if not known:
                return False
            self._status.pop(job_id, None)
            self._reports.pop(job_id, None)
            if rt is not None:
                rt.cancel.set()
                if rt.future is not None and rt.future.cancel():
                    self._runtime.pop(job_id, None)
                    rt = None
                elif rt.process is not None:
                    try:
                        rt.process.terminate()
                    except Exception:
                        pass
        if rt is not None and rt.future is not None:
            try:  # give the worker a moment to notice the cancellation and release files
                rt.future.result(timeout=15)
            except Exception:
                pass
        self._rmtree(d)
        return True

    def shutdown(self, wait: bool = False) -> None:
        with self._lock:
            for rt in self._runtime.values():
                rt.cancel.set()
                if rt.process is not None:
                    try:
                        rt.process.terminate()
                    except Exception:
                        pass
        self._executor.shutdown(wait=wait, cancel_futures=True)

    # ----------------------------------------------------------- execution
    @staticmethod
    def _rmtree(d: Path) -> None:
        for _ in range(5):
            shutil.rmtree(d, ignore_errors=True)
            if not d.exists():
                return
            time.sleep(0.3)

    def _execute(self, job_id: str) -> None:
        rt = self._runtime.get(job_id)
        if rt is None or rt.cancel.is_set():
            return
        try:
            job_dir = self.job_dir(job_id)
            meta = json.loads((job_dir / "job.json").read_text(encoding="utf-8"))
            options = CompareOptions.model_validate(meta.get("options") or {})
            files = [
                {
                    "doc_id": f["doc_id"],
                    "filename": f["filename"],
                    "path": str(job_dir / "uploads" / f"{f['doc_id']}.pdf"),
                    "password": rt.passwords.get(f["doc_id"]),
                }
                for f in meta["files"]
            ]
            baseline_id = meta["baseline_id"]
            self._update(job_id, status="running", stage="starting", message="Starting comparison", progress=0.0)
            if config.JOB_ISOLATION == "process":
                self._run_in_process(job_id, job_dir, files, baseline_id, options, rt)
            else:
                self._run_in_thread(job_id, job_dir, files, baseline_id, options, rt)
        except BaseException as exc:  # noqa: BLE001
            from app.core.engine import JobCancelled

            if isinstance(exc, JobCancelled) or rt.cancel.is_set():
                log.info("Job %s cancelled", job_id)
            else:
                log.error("Job %s failed:\n%s", job_id, traceback.format_exc())
                self._update(job_id, force=True, status="failed", stage="failed", message="Comparison failed", error=_describe_error(exc))
        finally:
            rt.passwords.clear()
            with self._lock:
                self._runtime.pop(job_id, None)

    def _finish_ok(self, job_id: str) -> None:
        rep = self.get_report(job_id)
        msg = "Comparison completed"
        if rep is not None:
            n = sum(c.summary.total for c in rep.comparisons)
            msg = f"{len(rep.comparisons)} comparison(s), {n} difference(s)"
        self._update(job_id, force=True, status="completed", stage="completed", message=msg, progress=1.0, error=None)

    def _progress_cb(self, job_id: str, rt: _JobRuntime):
        def cb(fraction: float, message: str) -> None:
            if rt.cancel.is_set():
                from app.core.engine import JobCancelled

                raise JobCancelled()
            stage = message.split(":", 1)[0] if ":" in message else message
            self._update(job_id, progress=fraction, stage=stage[:80], message=message[:300])

        return cb

    def _run_in_thread(self, job_id, job_dir, files, baseline_id, options, rt) -> None:
        from app.core.engine import InputFile, run_comparison

        run_comparison(
            job_id,
            job_dir,
            [InputFile(doc_id=f["doc_id"], filename=f["filename"], path=Path(f["path"]), password=f["password"]) for f in files],
            baseline_id,
            options,
            self._progress_cb(job_id, rt),
        )
        self._finish_ok(job_id)

    def _run_in_process(self, job_id, job_dir, files, baseline_id, options, rt) -> None:
        ctx = mp.get_context("spawn")
        q = ctx.Queue()
        proc = ctx.Process(
            target=_child_entry,
            args=(job_id, str(job_dir), files, baseline_id, options.model_dump_json(), q),
            name=f"pdfcmp-{job_id[:8]}",
            daemon=True,
        )
        with self._lock:
            rt.process = proc
        proc.start()
        cb = self._progress_cb(job_id, rt)
        outcome: Optional[tuple[str, float, str]] = None
        try:
            while True:
                try:
                    kind, f, m = q.get(timeout=0.5)
                except queue_mod.Empty:
                    if rt.cancel.is_set():
                        from app.core.engine import JobCancelled

                        raise JobCancelled()
                    if not proc.is_alive():
                        # drain anything that arrived just before exit
                        try:
                            kind, f, m = q.get(timeout=0.5)
                        except queue_mod.Empty:
                            break
                    else:
                        continue
                if kind == "progress":
                    cb(f, m)
                else:
                    outcome = (kind, f, m)
                    break
        finally:
            if rt.cancel.is_set() and proc.is_alive():
                proc.terminate()
            proc.join(timeout=30)
            if proc.is_alive():  # pragma: no cover
                proc.kill()
                proc.join(timeout=5)
            q.close()
        if outcome is None:
            raise RuntimeError(f"Worker process exited unexpectedly (exit code {proc.exitcode})")
        if outcome[0] == "error":
            self._update(job_id, force=True, status="failed", stage="failed", message="Comparison failed", error=outcome[2])
            return
        self._finish_ok(job_id)
