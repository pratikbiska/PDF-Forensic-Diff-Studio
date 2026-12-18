import { useCallback, useEffect, useState } from "react";
import { deleteJob, listJobs } from "../api/client";
import { evictJobPdfs } from "../lib/pdf";
import { formatDate } from "../lib/format";
import type { JobStatus } from "../types/diff";

interface Props {
  onOpen: (jobId: string) => void;
  excludeId?: string;
  limit?: number;
}

export default function RecentJobs({ onOpen, excludeId, limit = 12 }: Props) {
  const [jobs, setJobs] = useState<JobStatus[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const refresh = useCallback(async () => {
    try {
      const list = await listJobs();
      list.sort((a, b) => (a.created_at < b.created_at ? 1 : -1));
      setJobs(list);
      setError(null);
    } catch (err) {
      setError((err as Error).message);
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  const remove = async (id: string) => {
    if (!window.confirm("Delete this job and all of its artifacts?")) return;
    setBusy(id);
    try {
      await deleteJob(id);
      evictJobPdfs(id);
      await refresh();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  };

  const visible = (jobs ?? []).filter((j) => j.job_id !== excludeId).slice(0, limit);

  return (
    <section className="card recent-jobs" aria-labelledby="recent-title">
      <div className="card-head">
        <h2 id="recent-title" className="panel-title">
          Recent jobs
        </h2>
        <button type="button" className="btn btn-ghost btn-sm" onClick={() => void refresh()}>
          Refresh
        </button>
      </div>
      {error && <p className="form-error">{error}</p>}
      {jobs === null && !error && <p className="muted">Loading…</p>}
      {jobs !== null && visible.length === 0 && <p className="muted">No previous jobs.</p>}
      {visible.length > 0 && (
        <table className="table table-compact">
          <thead>
            <tr>
              <th scope="col">Job</th>
              <th scope="col">Created</th>
              <th scope="col">Status</th>
              <th scope="col">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {visible.map((j) => (
              <tr key={j.job_id}>
                <td className="mono">{j.job_id}</td>
                <td>{formatDate(j.created_at)}</td>
                <td>
                  <span className={`status-pill status-${j.status}`}>{j.status}</span>
                  {j.status === "running" && <span className="muted small"> {Math.round(j.progress * 100)}%</span>}
                </td>
                <td className="row-actions">
                  <button type="button" className="btn btn-sm" onClick={() => onOpen(j.job_id)}>
                    Open
                  </button>
                  <button
                    type="button"
                    className="btn btn-ghost btn-sm btn-danger-ghost"
                    disabled={busy === j.job_id}
                    onClick={() => void remove(j.job_id)}
                  >
                    Delete
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}
