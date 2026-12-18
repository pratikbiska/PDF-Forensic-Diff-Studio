import { useCallback, useRef, useState } from "react";
import { ApiError, createJob, inspectFile } from "../api/client";
import { setJobPasswords } from "../lib/passwords";
import { DEFAULT_OPTIONS } from "../types/diff";
import type { CompareOptions, HealthResponse } from "../types/diff";
import FileDropZone from "./FileDropZone";
import OptionsPanel from "./OptionsPanel";
import RecentJobs from "./RecentJobs";
import UploadFileRow from "./UploadFileRow";
import type { UploadItem } from "./UploadFileRow";

interface Props {
  health: HealthResponse | null;
  onJobCreated: (jobId: string) => void;
  onOpenJob: (jobId: string) => void;
}

let keySeq = 0;

export default function UploadScreen({ health, onJobCreated, onOpenJob }: Props) {
  const [items, setItems] = useState<UploadItem[]>([]);
  const [baselineKey, setBaselineKey] = useState<string | null>(null);
  const [options, setOptions] = useState<CompareOptions>(DEFAULT_OPTIONS);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const itemsRef = useRef(items);
  itemsRef.current = items;

  const patch = useCallback((key: string, p: Partial<UploadItem>) => {
    setItems((list) => list.map((it) => (it.key === key ? { ...it, ...p } : it)));
  }, []);

  const runInspect = useCallback(
    async (key: string, file: File, password?: string) => {
      try {
        const res = await inspectFile(file, password);
        if (res.needs_password) {
          patch(key, {
            status: "needs_password",
            inspect: res,
            checkingPassword: false,
            error: password ? "Incorrect password" : null,
          });
        } else if (!res.valid) {
          patch(key, {
            status: "invalid",
            inspect: res,
            checkingPassword: false,
            error: res.error ?? "The file could not be parsed as a PDF.",
          });
        } else {
          patch(key, {
            status: "ready",
            inspect: res,
            password: password ?? "",
            checkingPassword: false,
            error: null,
          });
        }
      } catch (err) {
        patch(key, {
          status: password ? "needs_password" : "error",
          checkingPassword: false,
          error: (err as Error).message,
        });
      }
    },
    [patch],
  );

  const addFiles = useCallback(
    (files: File[]) => {
      const fresh: UploadItem[] = files.map((file) => ({
        key: `f${(keySeq += 1)}`,
        file,
        status: "inspecting",
        inspect: null,
        password: "",
        error: null,
        checkingPassword: false,
      }));
      setItems((list) => [...list, ...fresh]);
      setBaselineKey((b) => b ?? fresh[0]?.key ?? null);
      setSubmitError(null);
      for (const it of fresh) void runInspect(it.key, it.file);
    },
    [runInspect],
  );

  const remove = (key: string) => {
    const next = itemsRef.current.filter((it) => it.key !== key);
    setItems(next);
    if (baselineKey === key) setBaselineKey(next[0]?.key ?? null);
  };

  const move = (key: string, delta: -1 | 1) => {
    setItems((list) => {
      const i = list.findIndex((it) => it.key === key);
      const j = i + delta;
      if (i < 0 || j < 0 || j >= list.length) return list;
      const next = list.slice();
      [next[i], next[j]] = [next[j], next[i]];
      return next;
    });
  };

  const submitPassword = (key: string, pw: string) => {
    const it = itemsRef.current.find((x) => x.key === key);
    if (!it) return;
    patch(key, { checkingPassword: true, error: null });
    void runInspect(key, it.file, pw);
  };

  const allReady = items.length >= 2 && items.every((it) => it.status === "ready");
  const analyzersOk = options.analyzers == null || options.analyzers.length > 0;
  const baselineIndex = Math.max(
    0,
    items.findIndex((it) => it.key === baselineKey),
  );

  const start = async () => {
    if (!allReady || !analyzersOk || submitting) return;
    setSubmitting(true);
    setSubmitError(null);
    const passwords: Record<string, string> = {};
    const byDoc: Record<string, string> = {};
    items.forEach((it, i) => {
      if (it.password) {
        passwords[String(i)] = it.password;
        byDoc[`d${i}`] = it.password;
      }
    });
    const opts: CompareOptions = {
      ...options,
      dpi: Math.min(300, Math.max(72, Math.round(options.dpi))),
      pixel_threshold: Math.min(255, Math.max(0, Math.round(options.pixel_threshold))),
    };
    try {
      const status = await createJob(
        items.map((it) => it.file),
        baselineIndex,
        opts,
        passwords,
      );
      setJobPasswords(status.job_id, byDoc);
      onJobCreated(status.job_id);
    } catch (err) {
      if (err instanceof ApiError && err.passwordRequired) {
        const name = err.filename;
        setItems((list) =>
          list.map((it) =>
            it.file.name === name ? { ...it, status: "needs_password", error: "Password rejected by server" } : it,
          ),
        );
      }
      setSubmitError((err as Error).message);
    } finally {
      setSubmitting(false);
    }
  };

  const blocking = items.filter((it) => it.status !== "ready").length;
  const totalPages = items.reduce((s, it) => s + (it.inspect?.page_count ?? 0), 0);

  return (
    <div className="upload-screen">
      <section className="hero">
        <h1>Forensic PDF comparison</h1>
        <p>
          Detect every difference across container, metadata, text, typography, rendered pixels, embedded assets and
          interactive structure — with evidence for each finding.
        </p>
      </section>

      <div className="upload-grid">
        <section className="card upload-files" aria-labelledby="files-title">
          <div className="card-head">
            <h2 id="files-title" className="panel-title">
              Documents
            </h2>
            {items.length > 0 && (
              <span className="muted small">
                {items.length} file{items.length === 1 ? "" : "s"} · {totalPages} pages
              </span>
            )}
          </div>
          <FileDropZone onFiles={addFiles} disabled={submitting} />
          {items.length > 0 && (
            <>
              <p className="field-hint">
                {options.mode === "baseline"
                  ? "Select the baseline (reference) document with the radio button."
                  : "In matrix mode the selected document is listed first in the report."}
              </p>
              <ul className="file-list">
                {items.map((it, i) => (
                  <UploadFileRow
                    key={it.key}
                    item={it}
                    index={i}
                    isBaseline={it.key === baselineKey}
                    showBaseline
                    onBaseline={() => setBaselineKey(it.key)}
                    onRemove={() => remove(it.key)}
                    onPassword={(pw) => submitPassword(it.key, pw)}
                    onMove={(d) => move(it.key, d)}
                    isFirst={i === 0}
                    isLast={i === items.length - 1}
                    disabled={submitting}
                  />
                ))}
              </ul>
            </>
          )}
        </section>

        <section className="card">
          <OptionsPanel
            options={options}
            onChange={setOptions}
            ocrAvailable={health ? health.ocr_available : null}
            fileCount={items.length}
            disabled={submitting}
          />
          <div className="start-bar">
            <div className="start-hint" aria-live="polite">
              {items.length < 2
                ? "Add at least two PDFs to compare."
                : blocking > 0
                  ? `${blocking} file${blocking === 1 ? "" : "s"} not ready.`
                  : !analyzersOk
                    ? "Select at least one analyzer."
                    : "Ready to compare."}
            </div>
            <button
              type="button"
              className="btn btn-primary btn-lg"
              disabled={!allReady || !analyzersOk || submitting}
              onClick={() => void start()}
            >
              {submitting ? "Uploading…" : "Start comparison"}
            </button>
          </div>
          {submitError && (
            <p className="form-error" role="alert">
              {submitError}
            </p>
          )}
        </section>
      </div>

      <RecentJobs onOpen={onOpenJob} />
    </div>
  );
}
