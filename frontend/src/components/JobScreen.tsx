import { useCallback, useEffect, useState } from "react";
import { getResult, subscribe } from "../api/client";
import { evictJobPdfs } from "../lib/pdf";
import type { JobReport, JobStatus } from "../types/diff";
import ProgressScreen from "./ProgressScreen";
import ResultsScreen from "./ResultsScreen";

interface Props {
  jobId: string;
  onBack: () => void;
  onOpenJob: (jobId: string) => void;
}

export default function JobScreen({ jobId, onBack, onOpenJob }: Props) {
  const [status, setStatus] = useState<JobStatus | null>(null);
  const [report, setReport] = useState<JobReport | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let alive = true;
    let fetching = false;
    setError(null);
    const unsubscribe = subscribe(
      jobId,
      (s) => {
        if (!alive) return;
        setStatus(s);
        if (s.status === "completed" && !fetching) {
          fetching = true;
          getResult(jobId)
            .then((r) => alive && setReport(r))
            .catch((e: Error) => alive && setError(`Could not load result: ${e.message}`));
        }
      },
      (err) => alive && setError(err.message),
    );
    return () => {
      alive = false;
      unsubscribe();
    };
  }, [jobId, attempt]);

  // pdf.js documents are cached across renders; free them when the job closes.
  useEffect(() => () => evictJobPdfs(jobId), [jobId]);

  const retry = useCallback(() => setAttempt((a) => a + 1), []);

  if (report) return <ResultsScreen report={report} onBack={onBack} />;
  return (
    <ProgressScreen
      jobId={jobId}
      status={status}
      error={error}
      onBack={onBack}
      onOpenJob={onOpenJob}
      onRetry={retry}
    />
  );
}
