import { GlobalWorkerOptions, getDocument } from "pdfjs-dist";

GlobalWorkerOptions.workerSrc = new URL(
  "pdfjs-dist/build/pdf.worker.min.mjs",
  import.meta.url,
).toString();

/** Types derived from the runtime API so they stay correct across pdfjs-dist 4.x minors. */
export type PdfDocument = Awaited<ReturnType<typeof getDocument>["promise"]>;
export type PdfPage = Awaited<ReturnType<PdfDocument["getPage"]>>;
export type PdfRenderTask = ReturnType<PdfPage["render"]>;

const cache = new Map<string, Promise<PdfDocument>>();

/**
 * CMaps (predefined CJK encodings) and standard font data (non-embedded
 * base-14 fonts) are copied next to the app by the `pdfjs-assets` Vite plugin.
 */
const ASSET_BASE = `${import.meta.env.BASE_URL.replace(/\/?$/, "/")}pdfjs/`;
const CMAP_URL = `${ASSET_BASE}cmaps/`;
const STANDARD_FONT_DATA_URL = `${ASSET_BASE}standard_fonts/`;

function cacheKey(url: string, password?: string | null): string {
  return password ? `${url}\u0000${password}` : url;
}

/**
 * Load (and cache) a PDF document. Passing a password unlocks encrypted docs.
 * Failed loads are evicted so a retry (e.g. with a corrected password) works.
 */
export function loadPdf(url: string, password?: string | null): Promise<PdfDocument> {
  const key = cacheKey(url, password);
  const hit = cache.get(key);
  if (hit) return hit;
  const task = getDocument({
    url,
    password: password ?? undefined,
    isEvalSupported: false,
    cMapUrl: CMAP_URL,
    cMapPacked: true,
    standardFontDataUrl: STANDARD_FONT_DATA_URL,
  });
  const promise = task.promise.catch((err: unknown) => {
    cache.delete(key);
    throw err;
  });
  cache.set(key, promise);
  return promise;
}

/** Drop cached documents whose URL starts with the prefix (e.g. a deleted job). */
export function evictPdfs(urlPrefix: string): void {
  for (const [key, promise] of cache) {
    if (key.startsWith(urlPrefix)) {
      cache.delete(key);
      promise.then((d) => d.destroy()).catch(() => undefined);
    }
  }
}

/** Drop (and destroy) every cached document of a job, e.g. on close or delete. */
export function evictJobPdfs(jobId: string): void {
  const marker = `/api/jobs/${encodeURIComponent(jobId)}/`;
  for (const [key, promise] of cache) {
    if (key.includes(marker)) {
      cache.delete(key);
      promise.then((d) => d.destroy()).catch(() => undefined);
    }
  }
}

export function isPasswordError(err: unknown): boolean {
  return typeof err === "object" && err !== null && (err as { name?: string }).name === "PasswordException";
}

export function isCancelError(err: unknown): boolean {
  return (
    typeof err === "object" &&
    err !== null &&
    (err as { name?: string }).name === "RenderingCancelledException"
  );
}
