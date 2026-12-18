import type { ReactNode } from "react";
import { CHANGE_LABELS, SEVERITY_DESCRIPTIONS, categoryLabel, severityLabel } from "../lib/diffmeta";
import type { Category, ChangeType, Severity } from "../types/diff";

interface BadgeProps {
  kind: "severity" | "category" | "change";
  value: Severity | Category | ChangeType;
  children?: ReactNode;
}

/** Color-coded pill for severity, category or change type. */
export default function Badge({ kind, value, children }: BadgeProps) {
  if (kind === "severity") {
    const s = value as Severity;
    return (
      <span className={`badge sev sev-${s}`} title={SEVERITY_DESCRIPTIONS[s] ?? s}>
        {children ?? severityLabel(s)}
      </span>
    );
  }
  if (kind === "change") {
    const c = value as ChangeType;
    return <span className={`badge chg chg-${c}`}>{children ?? CHANGE_LABELS[c] ?? c}</span>;
  }
  return <span className={`badge cat cat-${value}`}>{children ?? categoryLabel(value)}</span>;
}
