import { neededPasswords, setPassword, usePasswordVersion } from "../lib/passwords";
import type { ReportIndex } from "../lib/report";
import PasswordPrompt from "./PasswordPrompt";

interface Props {
  index: ReportIndex;
}

/** Asks for passwords of encrypted documents that PDF.js could not open. */
export default function PasswordBanner({ index }: Props) {
  usePasswordVersion();
  const jobId = index.report.job_id;
  const needed = neededPasswords(jobId);
  if (needed.length === 0) return null;
  return (
    <div className="alert alert-warn password-banner" role="alert">
      <strong>Encrypted documents need a password to display.</strong>
      {needed.map((docId) => (
        <div key={docId} className="password-banner-row">
          <span className="password-banner-name">{index.docName(docId)}</span>
          <PasswordPrompt label={index.docName(docId)} onSubmit={(pw) => setPassword(jobId, docId, pw)} />
        </div>
      ))}
    </div>
  );
}
