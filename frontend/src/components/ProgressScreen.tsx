import { formatDate } from "../lib/format";
import type { JobStatus } from "../types/diff";
import RecentJobs from "./RecentJobs";

interface Props {
  jobId: string;
  status: JobStatus | null;
  error: string | null;
  onBack: () => void;
  onOpenJob: (jobId: string) => void;
  onRetry?: () => void;
}

export default function ProgressScreen({ jobId, status, error, onBack, onOpenJob, onRetry }: Props) {
  const pct = Math.round((status?.progress ?? 0) * 100);
  const failed = status?.status === "failed";
  return (
    <div className="progress-screen">
      <section className="card progress-card" aria-live="polite">
        <div className="card-head">
          <h1 className="panel-title">
            {failed ? "Comparison failed" : status?.status === "completed" ? "Loading results…" : "Comparing documents…"}
          </h1>
          <span className="mono muted small">{jobId}</span>
        </div>
        <div
          className={`progress${failed ? " progress-failed" : ""}`}
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={pct}
          aria-label="Job progress"
        >
          <div className="progress-fill" style={{ width: `${pct}%` }} />
        </div>
        <div className="progress-meta">
          <span className="progress-stage">{status?.stage || (status ? status.status : "Connecting…")}</span>
          <span className="progress-pct">{pct}%</span>
        </div>
        {status?.message && <p className="muted">{status.message}</p>}
        {status && (
          <p className="muted small">
            Started {formatDate(status.created_at)} · updated {formatDate(status.updated_at)}
          </p>
        )}
        {(failed || error) && (
          <div className="alert alert-error" role="alert">
            {status?.error || error}
          </div>
        )}
        <div className="row-actions">
          <button type="button" className="btn" onClick={onBack}>
            New comparison
          </button>
          {error && onRetry && (
            <button type="button" className="btn btn-primary" onClick={onRetry}>
              Retry
            </button>
          )}
        </div>
      </section>
      <RecentJobs onOpen={onOpenJob} excludeId={jobId} limit={8} />
    </div>
  );
}
