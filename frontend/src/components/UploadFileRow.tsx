import { formatBytes } from "../lib/format";
import type { InspectResult } from "../types/diff";
import PasswordPrompt from "./PasswordPrompt";

export type UploadStatus = "inspecting" | "ready" | "needs_password" | "invalid" | "error";

export interface UploadItem {
  key: string;
  file: File;
  status: UploadStatus;
  inspect: InspectResult | null;
  password: string;
  error: string | null;
  checkingPassword: boolean;
}

interface Props {
  item: UploadItem;
  index: number;
  isBaseline: boolean;
  showBaseline: boolean;
  onBaseline: () => void;
  onRemove: () => void;
  onPassword: (pw: string) => void;
  onMove: (delta: -1 | 1) => void;
  isFirst: boolean;
  isLast: boolean;
  disabled?: boolean;
}

export default function UploadFileRow({
  item,
  index,
  isBaseline,
  showBaseline,
  onBaseline,
  onRemove,
  onPassword,
  onMove,
  isFirst,
  isLast,
  disabled,
}: Props) {
  const pages = item.inspect?.page_count;
  return (
    <li className={`file-row${isBaseline ? " file-row-baseline" : ""} file-${item.status}`}>
      <div className="file-main">
        {showBaseline && (
          <label className="baseline-radio" title="Use as baseline">
            <input
              type="radio"
              name="baseline"
              checked={isBaseline}
              onChange={onBaseline}
              disabled={disabled}
            />
            <span className="sr-only">Use {item.file.name} as baseline</span>
          </label>
        )}
        <div className="file-index" aria-hidden="true">
          {index + 1}
        </div>
        <div className="file-info">
          <div className="file-name" title={item.file.name}>
            {item.file.name}
            {isBaseline && showBaseline && <span className="badge badge-baseline">Baseline</span>}
            {item.inspect?.encrypted && <span className="badge badge-muted">Encrypted</span>}
          </div>
          <div className="file-meta">
            <span>{formatBytes(item.file.size)}</span>
            <span>{pages != null ? `${pages} page${pages === 1 ? "" : "s"}` : "— pages"}</span>
            {item.inspect?.pdf_version && <span>PDF {item.inspect.pdf_version}</span>}
            <span className={`file-status status-${item.status}`}>
              {item.status === "inspecting" && "Inspecting…"}
              {item.status === "ready" && "Ready"}
              {item.status === "needs_password" && "Locked"}
              {item.status === "invalid" && "Invalid PDF"}
              {item.status === "error" && "Error"}
            </span>
          </div>
        </div>
        <div className="file-actions">
          <button
            type="button"
            className="btn btn-ghost btn-icon"
            onClick={() => onMove(-1)}
            disabled={disabled || isFirst}
            aria-label={`Move ${item.file.name} up`}
            title="Move up"
          >
            ↑
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-icon"
            onClick={() => onMove(1)}
            disabled={disabled || isLast}
            aria-label={`Move ${item.file.name} down`}
            title="Move down"
          >
            ↓
          </button>
          <button
            type="button"
            className="btn btn-ghost btn-icon btn-danger-ghost"
            onClick={onRemove}
            disabled={disabled}
            aria-label={`Remove ${item.file.name}`}
            title="Remove"
          >
            ✕
          </button>
        </div>
      </div>
      {item.status === "needs_password" && (
        <PasswordPrompt
          label={item.file.name}
          busy={item.checkingPassword}
          error={item.error}
          onSubmit={onPassword}
          autoFocus
        />
      )}
      {(item.status === "invalid" || item.status === "error") && item.error && (
        <p className="form-error file-error" role="alert">
          {item.error}
        </p>
      )}
    </li>
  );
}
