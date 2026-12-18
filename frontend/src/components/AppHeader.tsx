import type { HealthResponse } from "../types/diff";

interface Props {
  health: HealthResponse | null;
  healthError: string | null;
  onHome: () => void;
}

export default function AppHeader({ health, healthError, onHome }: Props) {
  const status = healthError ? "down" : health ? "up" : "pending";
  return (
    <header className="app-header">
      <button type="button" className="brand" onClick={onHome} title="New comparison">
        <svg className="brand-mark" viewBox="0 0 32 32" aria-hidden="true">
          <rect x="3" y="2" width="17" height="22" rx="2" className="brand-a" />
          <rect x="12" y="8" width="17" height="22" rx="2" className="brand-b" />
        </svg>
        <span className="brand-name">PDF Forensic Comparator</span>
      </button>
      <div className="header-right">
        <span
          className={`health-dot health-${status}`}
          role="status"
          title={
            healthError
              ? `Backend unreachable: ${healthError}`
              : health
                ? `Backend v${health.version} · OCR ${health.ocr_available ? "available" : "unavailable"}`
                : "Checking backend…"
          }
        >
          <span className="dot" aria-hidden="true" />
          {status === "up" ? "Backend online" : status === "down" ? "Backend offline" : "Connecting…"}
        </span>
        {health && (
          <span className={`chip ${health.ocr_available ? "chip-ok" : "chip-muted"}`}>
            OCR {health.ocr_available ? "on" : "off"}
          </span>
        )}
        <button type="button" className="btn btn-primary btn-sm" onClick={onHome}>
          New comparison
        </button>
      </div>
    </header>
  );
}
