<h1 align="center">
  <img src="docs/assets/logo.svg" alt="PDF Forensic Diff Studio" width="720">
</h1>

A **local-first forensic PDF comparison tool**. Upload two or more PDFs, pick a
baseline, and get an evidence-backed report of *every* difference between them —
from the bytes of the container down to a single recoloured pixel — plus a
real-time, scroll-locked side-by-side Compare View.

Nothing leaves your machine: the FastAPI backend and the React frontend both run
locally, and all uploads, renders and reports are stored under a local data
directory.

---

## Contents

1. [Features](#features)
2. [Requirement → implementation matrix](#requirement--implementation-matrix)
3. [Prerequisites](#prerequisites)
4. [Setup and run](#setup-and-run) (Windows PowerShell · macOS / Linux)
5. [Production / single-server mode](#production--single-server-mode)
6. [Generating demo samples](#generating-demo-samples)
7. [Running the tests](#running-the-tests)
8. [Using the app](#using-the-app)
9. [API reference](#api-reference)
10. [Report formats](#report-formats)
11. [Configuration](#configuration)
12. [Troubleshooting](#troubleshooting)

See [ARCHITECTURE.md](ARCHITECTURE.md) for the internal design, data schema,
algorithms and the analyzer extension guide.

---

## Features

* **2..N documents**, two comparison modes:
  * **baseline** – every candidate is compared against one chosen baseline
    (full detail); with 3+ documents, lightweight "lite" comparisons between
    candidates fill the similarity matrix.
  * **matrix** – full comparison of every unordered pair.
* **Seven analyzers** covering every layer of a PDF: container, metadata, text,
  typography, visual (pixel), embedded assets and interactive/structural
  elements (annotations, links, outline, forms, signatures, layers).
* **Page alignment** (Needleman-Wunsch over page fingerprints) so inserted or
  deleted pages do not cascade into hundreds of false differences.
* **Evidence for every finding**: before/after values, character-level diffs,
  bounding boxes in display coordinates, cropped before/after snapshots with
  highlights, SSIM heatmaps.
* **Cross-candidate agreement**: in baseline mode every difference lists which
  other candidates show the *same* change (`shared_with`).
* **Forensic anomalies**: invisible text (render modes 3 and 7, white-on-white,
  text covered by shapes or images, zero alpha, off-page, < 1pt),
  font-encoding tricks, documents modified after
  signing, incremental updates.
* **Encrypted PDFs** (password prompt in the UI, password passed to both the
  backend and PDF.js), **scanned PDFs** (optional OCR via Tesseract).
* **Reports**: JSON (machine-readable, schema-versioned), a single
  self-contained interactive HTML file, and a printable PDF.
* **Compare View**: synchronized panes (zoom/scroll lock), side-by-side with
  colour-coded overlays, onion-skin overlay with difference blending, heatmap
  mode, multi-pane (baseline + all candidates), keyboard navigation and an
  inspector drawer.

## Requirement → implementation matrix

| Requirement | Implementation |
|---|---|
| Upload 2+ PDFs, choose baseline & mode | `frontend/src/components` upload screen → `POST /api/jobs` (`app/main.py`, `app/core/jobs.py`) |
| Encrypted PDFs | `app/core/loader.py` (`inspect_pdf`, `PasswordRequiredError`), `POST /api/inspect`, per-file password prompt, PDF.js password |
| Container differences (size, hash, version, linearization, encryption, permissions, incremental updates, page geometry) | `app/analyzers/container.py` |
| Inserted / deleted pages | `app/core/alignment.py` + `structure` category diffs from `container.py` |
| Metadata (Info dict incl. custom keys, XMP) | `app/analyzers/metadata.py` |
| Text (word-level diff, reading order, hidden text, encoding tricks, scanned pages / OCR) | `app/analyzers/text.py` |
| Typography (fonts, embedding, subset, span font/size/colour/flags, moved text) | `app/analyzers/typography.py` |
| Visual / pixel (SSIM, diff regions, heatmaps) | `app/analyzers/visual.py`, `app/core/render.py` |
| Embedded assets (images, vector drawings, file attachments) | `app/analyzers/assets.py` |
| Annotations, links, outline, forms, signatures, layers | `app/analyzers/interactive.py` |
| Evidence snapshots | `app/reports/snapshots.py`, `app/core/artifacts.py` |
| Similarity scores & multi-file matrix, agreement | `app/core/engine.py` |
| JSON / HTML / PDF reports | `app/reports/json_report.py`, `html_report.py` (+ `templates/report.html.j2`), `pdf_report.py` |
| Real-time progress | `GET /api/jobs/{id}/events` (SSE) with polling fallback in `src/api/client.ts` |
| Side-by-side Compare View, sync scroll/zoom, overlay, heatmap, inspector | `frontend/src/components/*`, `src/hooks/useSyncViewport.ts`, `src/lib/pdf.ts` |
| Single source of truth for data | `app/models/schema.py` ⇄ `frontend/src/types/diff.ts` |
| Demo data & automated tests | `backend/scripts/make_samples.py`, `backend/tests/` |

## Prerequisites

| Tool | Version | Notes |
|---|---|---|
| Python | **3.10+** | 64-bit recommended (wheels for PyMuPDF, OpenCV, scikit-image) |
| Node.js | **18+** (npm 9+) | only needed for the frontend |
| Tesseract OCR | optional, 4.x/5.x | enables OCR of scanned pages (`pip install pytesseract` + the Tesseract binary on `PATH`) |

All Python dependencies are listed in `backend/requirements.txt`
(FastAPI, Uvicorn, PyMuPDF, pikepdf, pdfplumber, NumPy, OpenCV-headless,
Pillow, scikit-image, Jinja2, ReportLab, pytest, httpx).

## Setup and run

The app consists of two processes during development:

* **backend** – FastAPI on `http://127.0.0.1:8000`
* **frontend** – Vite dev server on `http://localhost:5173` (proxies `/api` to the backend)

### Windows (PowerShell)

```powershell
# 1. backend
cd "C:\path\to\PDF Comparator\backend"
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
python -m pip install --upgrade pip
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000

# 2. frontend (second terminal)
cd "C:\path\to\PDF Comparator\frontend"
npm install
npm run dev
```

### macOS / Linux

```bash
# 1. backend
cd "/path/to/PDF Comparator/backend"
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8000

# 2. frontend (second terminal)
cd "/path/to/PDF Comparator/frontend"
npm install
npm run dev
```

Open **http://localhost:5173**.

Optional OCR:

```bash
pip install "pytesseract>=0.3.10"
# Windows: install https://github.com/UB-Mannheim/tesseract/wiki and add it to PATH
# macOS:   brew install tesseract
# Debian:  sudo apt-get install tesseract-ocr
```

`GET /api/health` reports `"ocr_available": true` once both are found.

## Production / single-server mode

Build the frontend once; the backend then serves it from `frontend/dist` at `/`
(with SPA fallback), so only one process and one port are needed:

```bash
cd frontend
npm install
npm run build              # -> frontend/dist
cd ../backend
uvicorn app.main:app --host 127.0.0.1 --port 8000      # no --reload in production
```

Open **http://127.0.0.1:8000**. API routes stay under `/api`.

> The tool is designed for local use. If you expose it on a network, put it
> behind an authenticating reverse proxy — there is no built-in authentication.

## Generating demo samples

```bash
cd backend
python scripts/make_samples.py            # writes backend/samples/*.pdf
python scripts/make_samples.py --clean    # wipe and regenerate
python scripts/make_samples.py --out /tmp/pdfs
```

| File | Differences vs `base.pdf` |
|---|---|
| `base.pdf` | 3 pages: text in Helvetica + Times, raster image, vector chart & table, URI + internal link, text annotation, text + checkbox form fields, outline, Info (incl. custom `Department`/`Revision`) and XMP metadata |
| `v_text_edit.pdf` | word replacements (`approved→rejected` p.1, `48,500→84,500` p.3) + Title/Author/ModDate/custom Revision/XMP changes |
| `v_inserted_page.pdf` | extra "Addendum A" page inserted at position 2 |
| `v_visual.pdf` | chart moved 30pt down and recoloured, raster image swapped |
| `v_rotated.pdf` | page 1 rotated 90° |
| `v_encrypted.pdf` | AES-256, user password **`secret`** |
| `v_scanned.pdf` | every page rasterized (image-only, no text layer) |
| `v_invisible.pdf` | hidden render-mode-3 text added on page 1 |
| `v_forms_links.pdf` | form value, link URI, annotation text and outline title changed |

`build_samples(out_dir) -> dict[str, Path]` can be imported from the script for
your own experiments.

## Running the tests

```bash
cd backend
# (venv active)
pytest -q                     # whole suite
pytest tests/test_api.py -q   # API only
pytest -k text -q             # analyzer subset
```

The suite generates the sample corpus into a temporary directory, uses a
temporary `PDFCMP_DATA_DIR`, and runs jobs in-thread
(`PDFCMP_JOB_ISOLATION=thread`). It covers every analyzer, page alignment,
the engine end-to-end (baseline + 3 candidates, matrix, `shared_with`,
identical files), the three report exporters and the HTTP API (including
encrypted uploads and path-traversal protection).

Frontend type check: `cd frontend && npm run typecheck`.

## Using the app

1. **Upload** – drop 2+ PDFs. Page counts are shown after inspection; encrypted
   files ask for a password. Choose the baseline (radio), mode and options:
   * *DPI* (72–300) – render resolution for visual comparison and snapshots
   * *OCR* – OCR image-only pages (needs Tesseract)
   * *SSIM threshold*, *pixel threshold* (0–255), *position tolerance* (pt)
   * *Analyzers* – enable/disable individual analyzers
2. **Progress** – live progress bar and stage text; recent jobs can be reopened.
3. **Results**
   * **Summary** – similarity gauges, counts by category/severity, documents, warnings and analyzer errors.
   * **Evidence** – sortable/filterable table with snapshot thumbnails; click a row for the inspector.
   * **Matrix** (3+ documents) – similarity grid and signature agreement view.
   * **Compare View** – keyboard: `n`/`p` next/previous difference, `+`/`-` zoom, `1`/`2`/`3` side-by-side / overlay / heatmap; `Ctrl`+wheel zoom, space- or middle-drag to pan.
   * **Export** – JSON, HTML, PDF.

## API reference

Base URL `http://127.0.0.1:8000`. All payloads follow `backend/app/models/schema.py`
(interactive docs at `/docs`).

| Method & path | Description |
|---|---|
| `GET /api/health` | `{"status":"ok","ocr_available":bool,"version":"1.0.0"}` |
| `POST /api/inspect` | multipart `file` (+ optional form `password`) → `{"filename","encrypted","needs_password","page_count","pdf_version","valid","error"}` |
| `POST /api/jobs` | multipart `files` (2+), form `baseline_index` (int, default 0), `options` (JSON `CompareOptions`, default `{}`), `passwords` (JSON object keyed by file index string, default `{}`) → `JobStatus`, **201**. 400 for < 2 files, non-PDF, oversize, or `{"detail":{"error":"password_required","filename":…}}` for a missing/wrong password |
| `GET /api/jobs` | list of `JobStatus` |
| `GET /api/jobs/{job_id}` | `JobStatus` (404 if unknown) |
| `DELETE /api/jobs/{job_id}` | delete a job and its files |
| `GET /api/jobs/{job_id}/events` | `text/event-stream`, `data: <JobStatus JSON>` every ~0.5 s until completed/failed |
| `GET /api/jobs/{job_id}/result` | `JobReport` (409 while not completed) |
| `GET /api/jobs/{job_id}/documents/{doc_id}/file` | original upload (`application/pdf`) |
| `GET /api/jobs/{job_id}/artifacts/{name}` | snapshot / heatmap PNG (path traversal rejected) |
| `GET /api/jobs/{job_id}/report.json` | JSON report (attachment) |
| `GET /api/jobs/{job_id}/report.html` | self-contained HTML (inline; `?download=1` for attachment) |
| `GET /api/jobs/{job_id}/report.pdf` | PDF report (attachment) |

Example (curl):

```bash
curl -F files=@samples/base.pdf -F files=@samples/v_text_edit.pdf \
     -F baseline_index=0 -F 'options={"dpi":150,"mode":"baseline"}' \
     http://127.0.0.1:8000/api/jobs
curl http://127.0.0.1:8000/api/jobs/<job_id>/result | python -m json.tool
```

Example `CompareOptions`:

```json
{"mode":"baseline","dpi":150,"ocr":false,"ssim_threshold":0.995,"pixel_threshold":32,
 "position_tolerance":1.5,"analyzers":null,"max_snapshots":400}
```

## Report formats

| Format | Content |
|---|---|
| **JSON** | `JobReport` exactly as defined by the schema (`schema_version` `"1.0"`). Best for automation and archiving. |
| **HTML** | One self-contained file (inline CSS/JS, images as base64): documents table with SHA-256, executive summary per comparison with similarity gauge and severity legend, similarity matrix + agreement table (3+ docs), filterable evidence table (category, severity, comparison, search) with before/after, char-level `<ins>/<del>` and snapshots, page alignment, warnings/errors, footer with schema version and input hashes. |
| **PDF** | A4 landscape ReportLab document: cover and summary, documents, matrix, per-comparison summary and evidence tables with snapshot pairs. Unicode-safe (DejaVuSans/Arial when available). |

Severity legend: **critical** = Critical Content Change · **major** =
Visual/Structural Change · **minor** = Layout/Style Shift · **info** = Metadata Only.

Reports are generated lazily on first request into `<job_dir>/reports/` and cached.

## Configuration

Environment variables (read at backend start-up, `app/config.py`):

| Variable | Default | Meaning |
|---|---|---|
| `PDFCMP_DATA_DIR` | `backend/data` | where jobs (uploads, artifacts, results, reports) are stored |
| `PDFCMP_MAX_UPLOAD_MB` (or `MAX_UPLOAD_MB`) | `500` | per-file upload limit |
| `PDFCMP_WORKERS` | `2` | concurrently running comparison jobs |
| `PDFCMP_JOB_ISOLATION` | `process` | `process`: each job in a child process (MuPDF is not thread-safe); `thread`: in the worker thread (tests/debugging) |
| `PDFCMP_CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | comma-separated allowed origins |

Job layout on disk:

```
<DATA_DIR>/jobs/<job_id>/
  job.json          files meta + options
  status.json       last persisted JobStatus
  uploads/d0.pdf …  original uploads (doc_id = "d{index}")
  artifacts/*.png   snapshots + heatmaps
  result.json       JobReport
  reports/          report.json / report.html / report.pdf (lazy)
```

Delete a job via the UI/`DELETE /api/jobs/{id}` or simply remove its folder.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `ModuleNotFoundError: app` | run uvicorn/pytest from the `backend/` directory |
| `Activate.ps1 cannot be loaded` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` |
| `pip` fails building PyMuPDF/OpenCV/scikit-image | upgrade pip; use a 64-bit CPython (3.10+) for which binary wheels are published |
| Frontend shows network errors | backend not running on port 8000, or a different port without updating the Vite proxy |
| CORS errors when serving the UI from another origin | add it to `PDFCMP_CORS_ORIGINS` |
| `password_required` on upload | supply the correct password in the prompt (encrypted files are inspected before the job starts) |
| "Text comparison skipped: image-only page" | the page is scanned; enable OCR and install Tesseract + `pytesseract` |
| OCR option has no effect | `GET /api/health` → `ocr_available:false`; put `tesseract` on `PATH` |
| Very slow jobs / high memory | lower DPI (e.g. 100), disable `visual`/`typography`, reduce `max_snapshots` |
| Too many visual differences from anti-aliasing | raise `pixel_threshold` or lower `ssim_threshold` |
| Port 8000 in use | `uvicorn app.main:app --port 8010` and update `frontend/vite.config.ts` proxy |
| PDF report characters shown as `?` | no Unicode TTF found; install DejaVu fonts (Linux) — Windows Arial is used automatically |
| PDF.js worker error in the browser | run `npm install` again; the worker is loaded from `pdfjs-dist/build/pdf.worker.min.mjs` |

## License

Released under the [MIT License](LICENSE).
