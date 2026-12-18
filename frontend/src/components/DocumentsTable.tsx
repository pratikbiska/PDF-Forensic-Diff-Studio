import { useState } from "react";
import { copyText, formatBytes, shortHash } from "../lib/format";
import type { DocumentInfo } from "../types/diff";

interface Props {
  documents: DocumentInfo[];
}

export default function DocumentsTable({ documents }: Props) {
  const [copied, setCopied] = useState<string | null>(null);
  const copy = async (hash: string) => {
    if (await copyText(hash)) {
      setCopied(hash);
      window.setTimeout(() => setCopied((c) => (c === hash ? null : c)), 1200);
    }
  };
  return (
    <div className="table-wrap">
      <table className="table">
        <thead>
          <tr>
            <th scope="col">ID</th>
            <th scope="col">File</th>
            <th scope="col">SHA-256</th>
            <th scope="col" className="num">
              Size
            </th>
            <th scope="col" className="num">
              Pages
            </th>
            <th scope="col">Version</th>
            <th scope="col">Flags</th>
          </tr>
        </thead>
        <tbody>
          {documents.map((d) => {
            const scanned = d.pages.filter((p) => p.is_scanned).length;
            return (
              <tr key={d.doc_id} className={d.is_baseline ? "row-baseline" : undefined}>
                <td className="mono">{d.doc_id}</td>
                <td className="cell-file" title={d.filename}>
                  {d.filename}
                </td>
                <td>
                  <button
                    type="button"
                    className="hash-btn mono"
                    title={`${d.sha256} — click to copy`}
                    onClick={() => void copy(d.sha256)}
                  >
                    {copied === d.sha256 ? "Copied ✓" : shortHash(d.sha256, 16)}
                  </button>
                </td>
                <td className="num">{formatBytes(d.size_bytes)}</td>
                <td className="num">{d.page_count}</td>
                <td>{d.pdf_version ?? "—"}</td>
                <td className="flags">
                  {d.is_baseline && <span className="badge badge-baseline">Baseline</span>}
                  {d.encrypted && <span className="badge badge-muted">Encrypted</span>}
                  {scanned > 0 && (
                    <span className="badge badge-muted" title="Pages detected as image-only">
                      {scanned} scanned
                    </span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
