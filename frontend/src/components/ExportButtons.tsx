import { reportUrl } from "../api/client";

interface Props {
  jobId: string;
}

export default function ExportButtons({ jobId }: Props) {
  return (
    <div className="export-buttons" role="group" aria-label="Export report">
      <span className="muted small">Export</span>
      <a className="btn btn-sm" href={reportUrl(jobId, "json")} download>
        JSON
      </a>
      <a className="btn btn-sm" href={reportUrl(jobId, "html")} target="_blank" rel="noreferrer">
        HTML
      </a>
      <a className="btn btn-sm btn-ghost" href={reportUrl(jobId, "html", true)} download title="Download HTML report">
        ⤓
      </a>
      <a className="btn btn-sm" href={reportUrl(jobId, "pdf")} download>
        PDF
      </a>
    </div>
  );
}
