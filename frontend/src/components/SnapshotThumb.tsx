import { useState } from "react";
import { artifactUrl } from "../api/client";

interface Props {
  jobId: string;
  name: string | null | undefined;
  label: string;
  className?: string;
}

/** Lazy-loaded snapshot thumbnail; hides itself if the artifact is missing. */
export default function SnapshotThumb({ jobId, name, label, className }: Props) {
  const [failed, setFailed] = useState(false);
  if (!name || failed) return <span className={`snap-thumb snap-empty ${className ?? ""}`} aria-hidden="true" />;
  return (
    <img
      className={`snap-thumb ${className ?? ""}`}
      src={artifactUrl(jobId, name)}
      alt={label}
      title={label}
      loading="lazy"
      decoding="async"
      onError={() => setFailed(true)}
    />
  );
}
