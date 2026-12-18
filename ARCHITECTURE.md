# Architecture

This document describes how the PDF Forensic Comparator is built: components,
the comparison pipeline, the data schema (the binding contract between backend,
frontend and reports), the core algorithms and how to add a new analyzer.

---

## 1. Overview

```
 ┌──────────────────────────── Browser (React 18 + TypeScript) ────────────────────────────┐
 │ Upload ─► Progress ─► Results: Summary · Evidence · Matrix · Compare View · Export       │
 │   │          ▲                  │                         │                              │
 │   │          │ SSE / polling    │ JobReport JSON          │ PDF.js renders originals,    │
 │   │          │                  │                         │ overlays bboxes, heatmaps    │
 │ src/api/client.ts ──────────────┴─────────────────────────┴─── src/lib/pdf.ts            │
 └──────┬───────────────────────────────────────────────────────────────────────────────────┘
        │ HTTP /api/*  (Vite proxy in dev, same origin in production)
 ┌──────▼──────────────────────────── FastAPI  (app/main.py) ───────────────────────────────┐
 │ /api/inspect   /api/jobs   /events   /result   /documents   /artifacts   /report.*       │
 │        │             │                                                    │              │
 │  core/loader   core/jobs.JobManager ── ThreadPoolExecutor ──┐      reports/json|html|pdf │
 │                      │ (status.json, job.json)              │                            │
 │                      ▼                                      ▼                            │
 │               core/engine.run_comparison ─────────────► result.json (JobReport)          │
 │                 │ load docs (loader)                                                      │
 │                 │ align pages (alignment)                                                 │
 │                 │ per comparison: AnalyzerContext                                         │
 │                 │   ├─ analyzers/container   ├─ analyzers/typography                      │
 │                 │   ├─ analyzers/metadata    ├─ analyzers/visual ── core/render (LRU)     │
 │                 │   ├─ analyzers/text        ├─ analyzers/assets                          │
 │                 │   └─ analyzers/interactive                                              │
 │                 │ reports/snapshots ── core/artifacts (PNG store)                         │
 │                 │ scoring, summary, shared_with, matrix                                   │
 └──────────────────────────────────────────────────────────────────────────────────────────┘
                         Local disk:  DATA_DIR/jobs/<job_id>/...
```

```mermaid
flowchart LR
  U[Upload] -->|POST /api/jobs| J[JobManager]
  J -->|thread / child process| E[engine.run_comparison]
  E --> L[loader.load_document]
  E --> A[alignment.align_pages]
  E --> AN{Analyzers}
  AN --> C[container] & M[metadata] & T[text] & TY[typography] & V[visual] & AS[assets] & I[interactive]
  E --> S[snapshots.generate_snapshots]
  E --> R[(result.json)]
  R -->|GET /result| FE[Frontend]
  R --> RP[json / html / pdf reports]
```

### Libraries and why

| Library | Used for |
|---|---|
| PyMuPDF (`fitz`) | parsing, text/words/spans, fonts, images, drawings, annotations, links, widgets, TOC, rendering |
| pikepdf (qpdf) | low-level objects: Info dict, XMP, linearization, encryption details, AcroForm/XFA, signature dictionaries |
| pdfplumber | optional cross-checks (character colours) |
| NumPy, OpenCV, scikit-image | SSIM, pixel diffs, morphology, contours, heatmaps |
| Jinja2 | HTML report template |
| ReportLab | PDF report |
| FastAPI / Uvicorn | HTTP API, SSE progress |
| React, Vite, pdfjs-dist | UI and in-browser rendering of the original PDFs |

## 2. Pipeline

1. **Upload** (`POST /api/jobs`). Each file is checked for the `%PDF` magic
   header and the size limit; encrypted files are inspected with
   `inspect_pdf(path, password)` *before* the job is queued, so a missing or
   wrong password returns 400 `{"error":"password_required","filename":…}`
   immediately. Files are stored as `uploads/d{index}.pdf`; `doc_id = "d{index}"`.
2. **Job scheduling** (`JobManager`). A `ThreadPoolExecutor(WORKERS)` runs
   `run_comparison`. By default every job runs in a child process
   (`PDFCMP_JOB_ISOLATION=process`) because MuPDF is not thread-safe; status
   is kept in memory and persisted (throttled) to `status.json`.
3. **Loading** (`load_document`). Opens each file with PyMuPDF and pikepdf,
   authenticates, computes SHA-256, version, `PageInfo` for every page
   (display size, rotation, boxes, `is_scanned` heuristic: little or no text
   and an image covering ≥ 60 % of the page).
4. **Comparison planning**.
   * `baseline` mode: *full* comparison baseline vs each candidate; with 3+
     documents also *lite* comparisons (`LITE_ANALYZERS` = container, metadata,
     text, visual) for every candidate pair to fill the matrix.
   * `matrix` mode: full comparison for every unordered pair (baseline first
     when involved).
   * `comparison_id = f"{a_doc_id}__{b_doc_id}"`.
   * Byte-identical files (equal SHA-256) short-circuit: `identical=True`,
     `similarity=100`, no analyzers except the container summary.
5. **Alignment** – `align_pages` (section 5).
6. **Analyzers** – each enabled analyzer runs inside `try/except`; a crash
   becomes an `AnalyzerError` entry, never a failed job. Progress is reported
   per analyzer.
7. **Snapshots** – `generate_snapshots(ctx, diffs)` crops the page renders of
   both documents around each difference (24 pt padding, minimum 120×60 pt,
   clamped to the page), draws a translucent highlight (red removed, green
   added, amber modified, blue moved), stores `snap_{id}_b.png` /
   `snap_{id}_a.png` (≤ 900 px wide). Capped by `options.max_snapshots`
   (a warning is emitted when the cap is hit).
8. **Scoring & aggregation** – similarity (section 8), `Summary` counts,
   `shared_with` agreement, `MatrixCell` per unordered pair.
9. **Persist** – `result.json` (`JobReport.model_dump_json()`); all documents
   are closed in a `finally` block.
10. **Reports** – generated lazily on first request into `reports/` and cached.

## 3. Data schema (field reference)

Source of truth: `backend/app/models/schema.py` (Pydantic v2), mirrored field
by field (snake_case) in `frontend/src/types/diff.ts`. `SCHEMA_VERSION = "1.0"`.

### Enumerations

| Type | Values |
|---|---|
| `Severity` | `critical`, `major`, `minor`, `info` |
| `Category` | `container`, `metadata`, `text`, `typography`, `visual`, `assets`, `annotations`, `links`, `outline`, `forms`, `signatures`, `layers`, `structure` |
| `ChangeType` | `added`, `removed`, `modified`, `moved`, `anomaly` |

### `BBox`
| Field | Type | Meaning |
|---|---|---|
| `x0, y0, x1, y1` | float | PDF points in **display space** (section 6) |

### `Location`
| Field | Type | Meaning |
|---|---|---|
| `page` | int \| null | **1-based** page number |
| `bbox` | BBox \| null | region on that page |
| `path` | str \| null | logical path, e.g. `/Info/Author`, `xmp:dc:title`, `AcroForm/name`, `outline/2/1` |

### `Evidence`
| Field | Type | Meaning |
|---|---|---|
| `before`, `after` | any (JSON-safe) | value in baseline / candidate |
| `details` | object | analyzer-specific: `char_diff` (`[[op, a_text, b_text], …]`), `boxes`, `occurrences`, `dx`/`dy`, `ssim`, `xmp_diff`, … |
| `snapshot_before`, `snapshot_after`, `snapshot_diff` | str \| null | artifact **file names** (not URLs) in the job's `artifacts/` dir |

### `Difference`
| Field | Type | Meaning |
|---|---|---|
| `id` | str | 16-hex id, unique within a comparison (location-dependent hash) |
| `signature` | str | 16-hex, **location-free** hash used for cross-candidate agreement |
| `comparison_id` | str | owning comparison |
| `analyzer` | str | analyzer name (`text`, `visual`, …) |
| `category` | Category | |
| `change_type` | ChangeType | |
| `severity` | Severity | |
| `title`, `description` | str | human readable |
| `baseline_location`, `candidate_location` | Location \| null | where it is on each side |
| `evidence` | Evidence | |
| `confidence` | float | 0–1 |
| `shared_with` | list[str] | other candidate doc_ids with the same signature (baseline mode, full comparisons) |

### `PageInfo` / `DocumentInfo`
| Field | Type | Meaning |
|---|---|---|
| `PageInfo.index` | int | **0-based** |
| `width`, `height` | float | display size in points (rotation applied) |
| `rotation` | int | 0/90/180/270 |
| `mediabox`, `cropbox` | list[float] | raw boxes `[x0,y0,x1,y1]` (PDF user space) |
| `is_scanned` | bool | image-only heuristic |
| `text_chars`, `image_count` | int | |
| `DocumentInfo.doc_id` | str | `d0`, `d1`, … |
| `filename`, `sha256`, `size_bytes`, `page_count`, `pdf_version`, `encrypted`, `is_baseline`, `pages` | | |

### `PageAlignment`
| Field | Type | Meaning |
|---|---|---|
| `baseline_page`, `candidate_page` | int \| null | **0-based**; null on the missing side |
| `kind` | `match` \| `modified` \| `inserted` \| `deleted` | inserted = only in candidate, deleted = only in baseline |
| `similarity` | float | 0–1 fingerprint similarity |

### `PageVisual`
`baseline_page`, `candidate_page` (0-based), `ssim`, `pixel_diff_ratio`,
`heatmap` (artifact name or null), `diff_regions`.

### `Summary`, `AnalyzerError`
`Summary{total, by_category{cat:n}, by_severity{sev:n}}`;
`AnalyzerError{analyzer, message}`.

### `ComparisonResult`
| Field | Meaning |
|---|---|
| `comparison_id`, `baseline_id`, `candidate_id` | ids |
| `similarity` | 0–100, 2 decimals |
| `identical` | byte-identical inputs |
| `detail_level` | `full` or `lite` |
| `alignment` | list[PageAlignment] |
| `page_visuals` | list[PageVisual] |
| `differences` | list[Difference] |
| `summary` | Summary |
| `metrics` | e.g. `text_similarity`, `visual_similarity`, `structure_score` (0–1) |
| `analyzer_errors` | list[AnalyzerError] |

### `MatrixCell`
`doc_a`, `doc_b`, `similarity` (0–100), `diff_count`, `critical_count`,
`comparison_id` (null when no comparison exists for the pair).

### `CompareOptions`
| Field | Default | Notes |
|---|---|---|
| `mode` | `baseline` | or `matrix` |
| `dpi` | 150 | clamped 72..300 |
| `ocr` | false | needs Tesseract + pytesseract |
| `ssim_threshold` | 0.995 | pages with SSIM ≥ threshold only report pixels whose delta exceeds `pixel_threshold` (the SSIM-map signal is disabled); set 1.0 to always use the SSIM map |
| `pixel_threshold` | 32 | 0–255 per-pixel colour delta (max RGB channel difference, so hue-only edits count) |
| `position_tolerance` | 1.5 | points; smaller shifts are ignored |
| `analyzers` | null | null = all |
| `max_snapshots` | 400 | per job comparison |

### `JobStatus` / `JobReport`
`JobStatus{job_id, status (queued|running|completed|failed), progress 0–1, stage, message, error, created_at, updated_at}`.

`JobReport{schema_version, job_id, created_at, completed_at, mode, options,
documents, baseline_id, comparisons, matrix, warnings}`.

## 4. Analyzer contract

```python
@dataclass
class AnalyzerContext:
    comparison_id: str
    baseline: LoadedDocument
    candidate: LoadedDocument
    alignment: list[PageAlignment]
    options: CompareOptions
    renderer: PageRenderer
    artifacts: ArtifactStore
    metrics: dict[str, float]
    page_visuals: list[PageVisual]
    warnings: list[str]
    progress: Callable[[float, str], None]
    def matched_pairs(self) -> list[tuple[int, int, PageAlignment]]: ...

class BaseAnalyzer(ABC):
    name: str
    def analyze(self, ctx: AnalyzerContext) -> list[Difference]: ...
```

`make_diff(ctx, analyzer=…, category=…, change_type=…, severity=…, title=…,
before=…, after=…, details=…, b_page0=…, b_bbox=…, c_page0=…, c_bbox=…,
b_path=…, c_path=…)` builds a `Difference`: page indices are given 0-based and
stored 1-based, bboxes accept `BBox`/`fitz.Rect`/4-tuples, values are made
JSON-safe (bytes → hex preview, datetimes → ISO, pikepdf objects → str), and
`id`/`signature` are computed:

```
id        = sha1(comparison_id|analyzer|category|change_type|title|locations|repr(before)[:500]|repr(after)[:500])[:16]
signature = sha1(analyzer|category|change_type|title|repr(before)[:500]|repr(after)[:500])[:16]
```

| Analyzer | Categories | Highlights |
|---|---|---|
| `container` | container, structure | size, SHA-256, header & catalog version, linearization, encryption/permissions, incremental update count, page count, page geometry; one critical `structure` diff per inserted/deleted page |
| `metadata` | metadata | Info dict (standard + custom keys), XMP flattened per key + raw unified diff |
| `text` | text | word diff per aligned page (SequenceMatcher opcodes → added/removed/modified, char diffs), reading order, hidden/encoded text anomalies, scanned-page handling/OCR, `text_similarity` |
| `typography` | typography | font inventory (embedding, subset), span font/size/colour/flags, moved spans; repetitive changes aggregated (`occurrences`, `boxes` ≤ 200) |
| `visual` | visual | SSIM + thresholded diff → contour regions, heatmaps, `page_visuals`, `visual_similarity` |
| `assets` | assets | images (hash, size, colourspace, placement), vector drawing summaries & regions, embedded files |
| `interactive` | annotations, links, outline, forms, signatures, layers | stable-key matching, `moved` for rect-only changes, signature ByteRange coverage |

## 5. Page alignment algorithm

Implemented in `app/core/alignment.py`.

1. **Fingerprints** per page (cached per document): normalized tokens
   (NFKC, case-folded `\w+`), word 3-gram shingles, a token multiset, a 32×32
   grayscale thumbnail (zero-mean, unit-norm) and exact digests of text and a
   small render.
2. **Similarity matrix** `S[i,j] ∈ [0,1]`:
   * both pages have text: `0.8·text + 0.2·thumb`, `text = ½·J(shingles) + ½·J(bag)`;
   * neither has text: thumbnail correlation (damped by brightness and aspect differences);
   * only one has text: `0.5·thumb` (scanned vs born-digital);
   * identical digests → exactly 1.0, otherwise capped at 0.998.
3. **Needleman-Wunsch** (global alignment, maximize): pairing `i`,`j` scores
   `S[i,j] − τ` with `τ ≈ 0.15`; a gap scores 0.
   * A pair with `S < τ` is never chosen → dissimilar pages become *deleted +
     inserted* instead of a forced match.
   * One inserted page → exactly one `inserted` row; shifting the rest would
     trade near-1.0 pairs for poor ones.
   * Ties are broken towards the diagonal; the DP row update is vectorized with NumPy.
4. **Classification**: `match` if `S ≥ 0.999`, otherwise `modified`; gap runs
   emitted deletions-first for deterministic output.

Example (`base` 3 pages vs `v_inserted_page` 4 pages):

| baseline_page | candidate_page | kind |
|---|---|---|
| 0 | 0 | match |
| – | 1 | inserted |
| 1 | 2 | match |
| 2 | 3 | match |

Only rows with both pages (`ctx.matched_pairs()`) are compared by the
per-page analyzers; inserted/deleted pages are reported once by `container`.

## 6. Coordinate conventions

* **All bboxes are PDF points in display space**: origin at the top-left of
  the page *as rendered* (rotation applied, relative to the CropBox), x to the
  right, y down. This equals PyMuPDF `page.rect` space and a PDF.js viewport at
  `scale = 1`, so the frontend draws overlays with `bbox * zoom` and no further
  transformation.
* PyMuPDF returns most geometry (`get_text("words"|"dict")`, `search_for`,
  `get_drawings`, `annot.rect`, `link["from"]`, `widget.rect`) in the
  **unrotated** page space. Analyzers convert via
  `to_display(page, rect) = rect * page.rotation_matrix` (normalized). Example
  from the test-suite: the word "rejected" at `(261.5, 156.9, 307.4, 172.0)`
  on an unrotated Letter page maps to `(620.0, 261.5, 635.1, 307.4)` once the
  page is rotated 90° (display size 792 × 612).
* Page numbers: `Location.page` is **1-based**; `PageInfo.index`,
  `PageAlignment.*_page`, `PageVisual.*_page` and `make_diff(b_page0/c_page0)`
  are **0-based**.
* Raster ↔ points: `scale = dpi / 72` pixels per point (`PageRenderer.scale`);
  visual regions are converted with `px / scale`. Renders have a pixel budget
  (`PageRenderer.max_pixels`, default 32 MP, env `PDFCMP_MAX_RENDER_PIXELS`):
  very large pages are rendered at a reduced effective DPI
  (`PageRenderer.effective_dpi` / `page_scale`, job warning). When two pages
  differ in size they are compared over their common top-left anchored area
  (never stretched; warning).
* Text analysis (words, texttrace, rawdict) runs on the page *contents only*
  (`contents_textpage` / `contents_texttrace` in `analyzers/base.py`), so
  annotation/widget appearance text is excluded without hiding page text that
  lies under an annotation.
* `mediabox`/`cropbox` in `PageInfo` are raw PDF user-space boxes (bottom-left origin).

## 7. Severity model

| Severity | Label | Typical findings |
|---|---|---|
| **critical** | Critical Content Change | text added/removed/replaced, inserted/deleted pages, form value changes, hidden text, document modified after signing |
| **major** | Visual/Structural Change | visual regions, reading order, encryption/version/page geometry changes, image replaced, font embedding changes |
| **minor** | Layout/Style Shift | moved text, font/size/colour changes, small visual regions (< 0.05 % of page), Title/Subject/Author edits |
| **info** | Metadata Only | dates, producer, XMP noise, skipped comparisons |

Severity drives sorting, filter chips, colours in the UI/report and the
structure score below.

## 8. Similarity scoring

Per comparison (`engine.py`):

```
text_similarity    ∈ [0,1]  word-weighted SequenceMatcher ratio over all pages
                            (unmatched pages count 0)              — text analyzer
visual_similarity  ∈ [0,1]  mean SSIM over matched page pairs       — visual analyzer
weighted_count     = Σ w(severity) over differences NOT in categories {text, visual}
                     w: critical 3, major 2, minor 1, info 0.25
structure_score    = max(0, 1 − weighted_count / 40)

similarity = 100 · (0.50·text + 0.35·visual + 0.15·structure)
```

If a metric is missing (analyzer disabled or failed) its weight is dropped and
the remaining weights are renormalized, e.g. without `visual`:
`100 · (0.50·text + 0.15·structure) / 0.65`. The result is rounded to two
decimals. Byte-identical inputs are always `100`.

**Agreement (`shared_with`)**: in baseline mode, for every full comparison,
each difference lists the other candidates whose comparison contains a
difference with the same `signature` (location-free), revealing changes that
were applied consistently across versions.

**Matrix**: one `MatrixCell` per unordered document pair, from the full or
lite comparison of that pair.

## 9. Storage & artifacts

```
DATA_DIR/jobs/<job_id>/
  job.json  status.json  result.json
  uploads/d{n}.pdf
  artifacts/heatmap_{comparison_id}_{b}_{c}.png  snap_{diff_id}_b.png  snap_{diff_id}_a.png  …
  reports/report.json  report.html  report.pdf
```

`ArtifactStore.save_png` sanitizes names; the artifacts endpoint resolves the
path and rejects anything escaping the artifacts directory (path traversal).

## 10. Frontend

* `src/types/diff.ts` – TypeScript mirror of the schema.
* `src/api/client.ts` – typed API calls; `subscribe()` uses `EventSource` and
  falls back to polling.
* `src/lib/pdf.ts` – pdfjs-dist setup (module worker), cached `loadPdf(url, password)`.
* `src/hooks/useSyncViewport.ts` – shared `{zoom, scrollTop, scrollLeft}` with
  lock toggle, ctrl-wheel zoom, drag-to-pan, fit width/page.
* Compare View rows follow `ComparisonResult.alignment`: each row is an
  aligned pair, missing sides are hatched placeholders of equal height, so
  scroll lock survives differing page counts. Pages render lazily
  (IntersectionObserver) at `devicePixelRatio`. Modes: side-by-side with
  colour-coded overlays (added green, removed red, modified amber, moved blue,
  anomaly purple), onion-skin overlay with `mix-blend-mode: difference`, and
  heatmap.

## 11. Extension guide: adding an analyzer

1. **Create** `backend/app/analyzers/<name>.py`:

```python
from __future__ import annotations

from app.analyzers.base import AnalyzerContext, BaseAnalyzer, make_diff, to_display
from app.models.schema import Difference


class PageLabelsAnalyzer(BaseAnalyzer):
    name = "page_labels"

    def analyze(self, ctx: AnalyzerContext) -> list[Difference]:
        diffs: list[Difference] = []
        pairs = ctx.matched_pairs()
        for n, (b0, c0, _row) in enumerate(pairs):
            ctx.progress(n / max(1, len(pairs)), f"page labels {b0 + 1}")
            before = ctx.baseline.fitz[b0].get_label()
            after = ctx.candidate.fitz[c0].get_label()
            if before != after:
                diffs.append(make_diff(
                    ctx, analyzer=self.name, category="structure", change_type="modified",
                    severity="minor", title="Page label changed",
                    before=before, after=after, b_page0=b0, c_page0=c0,
                ))
        return diffs
```

2. **Rules**
   * Use only the schema's `Category`/`ChangeType`/`Severity` values (adding a
     category means updating `schema.py`, `frontend/src/types/diff.ts`, the
     filter chips and the report legend).
   * Always build differences with `make_diff` so `id`/`signature` and JSON
     safety are consistent; keep `title` stable (no page numbers or
     coordinates inside it) so signatures agree across candidates.
   * Convert every rect to display space (`to_display`) before passing it.
   * Iterate `ctx.matched_pairs()`; inserted/deleted pages are owned by
     `container`.
   * Aggregate repetitive findings (`details["occurrences"]`, `details["boxes"]` ≤ 200).
   * Put metrics in `ctx.metrics`, user-facing caveats in `ctx.warnings`;
     raise freely — the engine turns exceptions into `AnalyzerError`.
   * Reuse `ctx.renderer` (cached) and `ctx.artifacts` for images.
3. **Register** it in `app/analyzers/__init__.py`:
   `ANALYZERS["page_labels"] = PageLabelsAnalyzer` (optionally add it to
   `LITE_ANALYZERS`). It then appears in `CompareOptions.analyzers` and should
   be added to the analyzer checkboxes in the upload screen.
4. **Test** it: add a variant to `backend/scripts/make_samples.py` (`Variant`
   field or post-processing transform) and a `backend/tests/test_<name>.py`
   using the `run_analyzer` fixture:

```python
def test_page_labels(run_analyzer):
    run = run_analyzer("page_labels", "base", "v_my_variant")
    assert run.of("structure", "modified")
```
