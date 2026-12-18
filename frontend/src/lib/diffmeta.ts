import type { Category, ChangeType, Severity } from "../types/diff";

export const CATEGORY_ORDER: Category[] = [
  "metadata",
  "text",
  "typography",
  "visual",
  "assets",
  "annotations",
  "links",
  "outline",
  "forms",
  "signatures",
  "layers",
  "container",
  "structure",
];

export const CATEGORY_LABELS: Record<Category, string> = {
  container: "Container",
  metadata: "Metadata",
  text: "Text",
  typography: "Typography",
  visual: "Visual",
  assets: "Assets",
  annotations: "Annotations",
  links: "Links",
  outline: "Outline",
  forms: "Forms",
  signatures: "Signatures",
  layers: "Layers",
  structure: "Structure",
};

export const SEVERITY_ORDER: Severity[] = ["critical", "major", "minor", "info"];

export const SEVERITY_LABELS: Record<Severity, string> = {
  critical: "Critical",
  major: "Major",
  minor: "Minor",
  info: "Info",
};

export const SEVERITY_DESCRIPTIONS: Record<Severity, string> = {
  critical: "Critical Content Change",
  major: "Visual/Structural Change",
  minor: "Layout/Style Shift",
  info: "Metadata Only",
};

export const SEVERITY_RANK: Record<Severity, number> = {
  critical: 0,
  major: 1,
  minor: 2,
  info: 3,
};

export const CHANGE_TYPES: ChangeType[] = ["added", "removed", "modified", "moved", "anomaly"];

export const CHANGE_LABELS: Record<ChangeType, string> = {
  added: "Added",
  removed: "Removed",
  modified: "Modified",
  moved: "Moved",
  anomaly: "Anomaly",
};

export function categoryLabel(c: string): string {
  return (CATEGORY_LABELS as Record<string, string>)[c] ?? c;
}

export function severityLabel(s: string): string {
  return (SEVERITY_LABELS as Record<string, string>)[s] ?? s;
}
