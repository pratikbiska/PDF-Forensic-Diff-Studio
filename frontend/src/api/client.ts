import type {
  CompareOptions,
  HealthResponse,
  InspectResult,
  JobReport,
  JobStatus,
} from "../types/diff";

const BASE: string = (import.meta.env.VITE_API_BASE ?? "").replace(/\/+$/, "");

export type ReportFormat = "json" | "html" | "pdf";

/** Error thrown for non-2xx API responses; carries the parsed FastAPI `detail`. */
export class ApiError extends Error {
  readonly status: number;
  readonly detail: unknown;

  constructor(status: number, detail: unknown, fallback: string) {
    super(ApiError.describe(detail) ?? fallback);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
  }

  /** True when the backend rejected the upload because a password is missing/wrong. */
  get passwordRequired(): boolean {
    return isRecord(this.detail) && this.detail.error === "password_required";
  }

  get filename(): string | null {
    return isRecord(this.detail) && typeof this.detail.filename === "string"
      ? this.detail.filename
      : null;
  }

  private static describe(detail: unknown): string | null {
    if (detail == null) return null;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      const parts = detail.map((d) =>
        isRecord(d) && typeof d.msg === "string"
          ? `${Array.isArray(d.loc) ? d.loc.join(".") + ": " : ""}${d.msg}`
          : JSON.stringify(d),
      );
      return parts.join("; ");
    }
    if (isRecord(detail)) {
      if (detail.error === "password_required") {
        const name = typeof detail.filename === "string" ? detail.filename : "a file";
        return `Password required or incorrect for ${name}`;
      }
      if (typeof detail.message === "string") return detail.message;
      if (typeof detail.error === "string") return detail.error;
      return JSON.stringify(detail);
    }
    return String(detail);
  }
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

function url(path: string): string {
  return `${BASE}${path}`;
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let res: Response;
  try {
    res = await fetch(url(path), init);
  } catch (err) {
    throw new ApiError(0, null, `Network error: ${(err as Error).message || "backend unreachable"}`);
  }
  if (!res.ok) {
    let detail: unknown = null;
    const text = await res.text().catch(() => "");
    if (text) {
      try {
        const parsed: unknown = JSON.parse(text);
        detail = isRecord(parsed) && "detail" in parsed ? parsed.detail : parsed;
      } catch {
        detail = text;
      }
    }
    throw new ApiError(res.status, detail, `${res.status} ${res.statusText}`);
  }
  if (res.status === 204) return undefined as T;
  const ct = res.headers.get("content-type") ?? "";
  if (ct.includes("application/json")) return (await res.json()) as T;
  const text = await res.text();
  try {
    return JSON.parse(text) as T;
  } catch {
    return text as unknown as T;
  }
}

export function health(): Promise<HealthResponse> {
  return request<HealthResponse>("/api/health");
}

export function inspectFile(file: File, password?: string): Promise<InspectResult> {
  const fd = new FormData();
  fd.append("file", file, file.name);
  if (password) fd.append("password", password);
  return request<InspectResult>("/api/inspect", { method: "POST", body: fd });
}

/**
 * Create a comparison job.
 * @param passwords keyed by file index as string ("0", "1", ...).
 */
export function createJob(
  files: File[],
  baselineIndex: number,
  options: Partial<CompareOptions>,
  passwords: Record<string, string>,
): Promise<JobStatus> {
  const fd = new FormData();
  for (const f of files) fd.append("files", f, f.name);
  fd.append("baseline_index", String(baselineIndex));
  fd.append("options", JSON.stringify(options));
  fd.append("passwords", JSON.stringify(passwords));
  return request<JobStatus>("/api/jobs", { method: "POST", body: fd });
}

export function getStatus(jobId: string): Promise<JobStatus> {
  return request<JobStatus>(`/api/jobs/${encodeURIComponent(jobId)}`);
}

export function getResult(jobId: string): Promise<JobReport> {
  return request<JobReport>(`/api/jobs/${encodeURIComponent(jobId)}/result`);
}

export function listJobs(): Promise<JobStatus[]> {
  return request<JobStatus[]>("/api/jobs");
}

export async function deleteJob(jobId: string): Promise<void> {
  await request<unknown>(`/api/jobs/${encodeURIComponent(jobId)}`, { method: "DELETE" });
}

function isTerminal(s: JobStatus): boolean {
  return s.status === "completed" || s.status === "failed";
}

/**
 * Subscribe to job status updates. Uses Server-Sent Events and falls back to
 * polling when EventSource is unavailable or the stream errors out.
 * Returns an unsubscribe function.
 */
export function subscribe(
  jobId: string,
  onStatus: (status: JobStatus) => void,
  onError?: (err: Error) => void,
): () => void {
  let closed = false;
  let es: EventSource | null = null;
  let pollTimer: number | null = null;
  let pollFailures = 0;

  const emit = (s: JobStatus) => {
    if (closed) return;
    onStatus(s);
    if (isTerminal(s)) stop();
  };

  const stop = () => {
    closed = true;
    if (es) {
      es.close();
      es = null;
    }
    if (pollTimer !== null) {
      window.clearTimeout(pollTimer);
      pollTimer = null;
    }
  };

  const poll = async () => {
    if (closed) return;
    try {
      const s = await getStatus(jobId);
      pollFailures = 0;
      emit(s);
    } catch (err) {
      pollFailures += 1;
      if (err instanceof ApiError && err.status === 404) {
        onError?.(err);
        stop();
        return;
      }
      if (pollFailures >= 5) onError?.(err as Error);
    }
    if (!closed) pollTimer = window.setTimeout(poll, pollFailures > 0 ? 2000 : 1000);
  };

  const startPolling = () => {
    if (closed || pollTimer !== null) return;
    void poll();
  };

  if (typeof EventSource !== "undefined") {
    try {
      es = new EventSource(url(`/api/jobs/${encodeURIComponent(jobId)}/events`));
      es.onmessage = (ev: MessageEvent<string>) => {
        try {
          emit(JSON.parse(ev.data) as JobStatus);
        } catch {
          /* ignore malformed frames */
        }
      };
      es.onerror = () => {
        if (closed) return;
        es?.close();
        es = null;
        startPolling();
      };
    } catch {
      es = null;
      startPolling();
    }
  } else {
    startPolling();
  }

  return stop;
}

export function documentUrl(jobId: string, docId: string): string {
  return url(`/api/jobs/${encodeURIComponent(jobId)}/documents/${encodeURIComponent(docId)}/file`);
}

export function artifactUrl(jobId: string, name: string): string {
  return url(`/api/jobs/${encodeURIComponent(jobId)}/artifacts/${encodeURIComponent(name)}`);
}

export function reportUrl(jobId: string, format: ReportFormat, download = false): string {
  const base = url(`/api/jobs/${encodeURIComponent(jobId)}/report.${format}`);
  return download && format === "html" ? `${base}?download=1` : base;
}
