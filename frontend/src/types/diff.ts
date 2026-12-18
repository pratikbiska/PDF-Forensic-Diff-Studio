/**
 * Mirrors backend/app/models/schema.py (Pydantic v2). Field names are kept in
 * snake_case exactly as serialized by the backend. Optional fields (Python
 * `X | None = None`) are typed as `X | null` and marked optional so that the
 * client tolerates both omitted and explicit-null values.
 */

export const SCHEMA_VERSION = "1.0";

export type Severity = "critical" | "major" | "minor" | "info";

export type Category =
  | "container"
  | "metadata"
  | "text"
  | "typography"
  | "visual"
  | "assets"
  | "annotations"
  | "links"
  | "outline"
  | "forms"
  | "signatures"
  | "layers"
  | "structure";

export type ChangeType = "added" | "removed" | "modified" | "moved" | "anomaly";

/** PDF points, display space (top-left origin, rotation applied). */
export interface BBox {
  x0: number;
  y0: number;
  x1: number;
  y1: number;
}

export interface Location {
  /** 1-based page number. */
  page?: number | null;
  bbox?: BBox | null;
  path?: string | null;
}

export interface Evidence {
  before?: unknown;
  after?: unknown;
  details: Record<string, unknown>;
  /** Artifact file names (not URLs) inside the job's artifacts dir. */
  snapshot_before?: string | null;
  snapshot_after?: string | null;
  snapshot_diff?: string | null;
}

export interface Difference {
  id: string;
  signature: string;
  comparison_id: string;
  analyzer: string;
  category: Category;
  change_type: ChangeType;
  severity: Severity;
  title: string;
  description: string;
  baseline_location?: Location | null;
  candidate_location?: Location | null;
  evidence: Evidence;
  confidence: number;
  shared_with: string[];
}

export interface PageInfo {
  /** 0-based. */
  index: number;
  width: number;
  height: number;
  rotation: number;
  mediabox: number[];
  cropbox: number[];
  is_scanned: boolean;
  text_chars: number;
  image_count: number;
}

export interface DocumentInfo {
  doc_id: string;
  filename: string;
  sha256: string;
  size_bytes: number;
  page_count: number;
  pdf_version?: string | null;
  encrypted: boolean;
  is_baseline: boolean;
  pages: PageInfo[];
}

export type AlignmentKind = "match" | "modified" | "inserted" | "deleted";

export interface PageAlignment {
  /** 0-based. */
  baseline_page?: number | null;
  /** 0-based. */
  candidate_page?: number | null;
  kind: AlignmentKind;
  similarity: number;
}

export interface PageVisual {
  baseline_page: number;
  candidate_page: number;
  ssim: number;
  pixel_diff_ratio: number;
  heatmap?: string | null;
  diff_regions: number;
}

export interface Summary {
  total: number;
  by_category: Record<string, number>;
  by_severity: Record<string, number>;
}

export interface AnalyzerError {
  analyzer: string;
  message: string;
}

export interface ComparisonResult {
  comparison_id: string;
  baseline_id: string;
  candidate_id: string;
  /** 0-100 */
  similarity: number;
  identical: boolean;
  detail_level: "full" | "lite";
  alignment: PageAlignment[];
  page_visuals: PageVisual[];
  differences: Difference[];
  summary: Summary;
  metrics: Record<string, number>;
  analyzer_errors: AnalyzerError[];
}

export interface MatrixCell {
  doc_a: string;
  doc_b: string;
  similarity: number;
  diff_count: number;
  critical_count: number;
  comparison_id?: string | null;
}

export type CompareMode = "baseline" | "matrix";

export interface CompareOptions {
  mode: CompareMode;
  dpi: number;
  ocr: boolean;
  ssim_threshold: number;
  pixel_threshold: number;
  position_tolerance: number;
  analyzers?: string[] | null;
  max_snapshots: number;
}

export type JobState = "queued" | "running" | "completed" | "failed";

export interface JobStatus {
  job_id: string;
  status: JobState;
  progress: number;
  stage: string;
  message: string;
  error?: string | null;
  created_at: string;
  updated_at: string;
}

export interface JobReport {
  schema_version: string;
  job_id: string;
  created_at: string;
  completed_at?: string | null;
  mode: string;
  options: CompareOptions;
  documents: DocumentInfo[];
  baseline_id: string;
  comparisons: ComparisonResult[];
  matrix: MatrixCell[];
  warnings: string[];
}

/* ---- API-only shapes (not in schema.py) ---- */

export interface InspectResult {
  filename: string;
  encrypted: boolean;
  needs_password: boolean;
  page_count?: number | null;
  pdf_version?: string | null;
  valid: boolean;
  error?: string | null;
}

export interface HealthResponse {
  status: string;
  ocr_available: boolean;
  version: string;
}

export const DEFAULT_OPTIONS: CompareOptions = {
  mode: "baseline",
  dpi: 150,
  ocr: false,
  ssim_threshold: 0.995,
  pixel_threshold: 32,
  position_tolerance: 1.5,
  analyzers: null,
  max_snapshots: 400,
};

export const ANALYZER_NAMES = [
  "container",
  "metadata",
  "text",
  "typography",
  "visual",
  "assets",
  "interactive",
] as const;

export type AnalyzerName = (typeof ANALYZER_NAMES)[number];
