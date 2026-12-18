import { ANALYZER_NAMES } from "../types/diff";
import type { AnalyzerName, CompareOptions } from "../types/diff";

interface Props {
  options: CompareOptions;
  onChange: (next: CompareOptions) => void;
  ocrAvailable: boolean | null;
  fileCount: number;
  disabled?: boolean;
}

const ANALYZER_HINTS: Record<AnalyzerName, string> = {
  container: "File size, hash, version, encryption, revisions, page geometry",
  metadata: "Info dictionary and XMP metadata",
  text: "Word-level text diff, reading order, hidden-text anomalies",
  typography: "Fonts, sizes, colors, styles and positional shifts",
  visual: "Rendered pixel/SSIM comparison and heatmaps",
  assets: "Images, vector graphics and embedded files",
  interactive: "Annotations, links, outline, forms, signatures, layers",
};

export default function OptionsPanel({ options, onChange, ocrAvailable, fileCount, disabled }: Props) {
  const set = <K extends keyof CompareOptions>(key: K, value: CompareOptions[K]) =>
    onChange({ ...options, [key]: value });

  const selected = new Set<string>(options.analyzers ?? ANALYZER_NAMES);
  const toggleAnalyzer = (name: AnalyzerName) => {
    const next = new Set(selected);
    if (next.has(name)) next.delete(name);
    else next.add(name);
    const list = ANALYZER_NAMES.filter((a) => next.has(a));
    set("analyzers", list.length === ANALYZER_NAMES.length ? null : list);
  };

  const num = (v: string, fallback: number) => {
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  };

  return (
    <fieldset className="options-panel" disabled={disabled}>
      <legend className="panel-title">Comparison options</legend>

      <div className="field">
        <span className="field-label" id="mode-label">
          Mode
        </span>
        <div className="segmented" role="radiogroup" aria-labelledby="mode-label">
          <label className={options.mode === "baseline" ? "active" : ""}>
            <input
              type="radio"
              name="mode"
              value="baseline"
              checked={options.mode === "baseline"}
              onChange={() => set("mode", "baseline")}
            />
            Baseline vs each
          </label>
          <label className={options.mode === "matrix" ? "active" : ""}>
            <input
              type="radio"
              name="mode"
              value="matrix"
              checked={options.mode === "matrix"}
              onChange={() => set("mode", "matrix")}
            />
            All pairs (matrix)
          </label>
        </div>
        <p className="field-hint">
          {options.mode === "baseline"
            ? "Every candidate is compared in full against the chosen baseline."
            : `Full comparison of every pair (${(fileCount * (fileCount - 1)) / 2} comparisons).`}
        </p>
      </div>

      <div className="field-grid">
        <label className="field">
          <span className="field-label">Render DPI</span>
          <input
            type="number"
            className="input"
            min={72}
            max={300}
            step={6}
            value={options.dpi}
            onChange={(e) => set("dpi", Math.round(num(e.target.value, 150)))}
            onBlur={() => set("dpi", Math.min(300, Math.max(72, options.dpi)))}
          />
        </label>
        <label className="field">
          <span className="field-label">SSIM threshold</span>
          <input
            type="number"
            className="input"
            min={0.5}
            max={1}
            step={0.001}
            value={options.ssim_threshold}
            onChange={(e) => set("ssim_threshold", num(e.target.value, 0.995))}
          />
        </label>
        <label className="field">
          <span className="field-label">Pixel threshold (0–255)</span>
          <input
            type="number"
            className="input"
            min={0}
            max={255}
            step={1}
            value={options.pixel_threshold}
            onChange={(e) => set("pixel_threshold", Math.round(num(e.target.value, 32)))}
          />
        </label>
        <label className="field">
          <span className="field-label">Position tolerance (pt)</span>
          <input
            type="number"
            className="input"
            min={0}
            max={50}
            step={0.1}
            value={options.position_tolerance}
            onChange={(e) => set("position_tolerance", num(e.target.value, 1.5))}
          />
        </label>
        <label className="field">
          <span className="field-label">Max snapshots</span>
          <input
            type="number"
            className="input"
            min={0}
            max={5000}
            step={50}
            value={options.max_snapshots}
            onChange={(e) => set("max_snapshots", Math.round(num(e.target.value, 400)))}
          />
        </label>
        <label className="field field-check">
          <input
            type="checkbox"
            checked={options.ocr}
            disabled={ocrAvailable === false}
            onChange={(e) => set("ocr", e.target.checked)}
          />
          <span>
            OCR image-only pages
            {ocrAvailable === false && <span className="field-hint"> (Tesseract not available)</span>}
          </span>
        </label>
      </div>

      <div className="field">
        <span className="field-label">Analyzers</span>
        <div className="analyzer-grid">
          {ANALYZER_NAMES.map((name) => (
            <label key={name} className="analyzer-option" title={ANALYZER_HINTS[name]}>
              <input type="checkbox" checked={selected.has(name)} onChange={() => toggleAnalyzer(name)} />
              <span className="analyzer-name">{name}</span>
              <span className="analyzer-hint">{ANALYZER_HINTS[name]}</span>
            </label>
          ))}
        </div>
        {selected.size === 0 && <p className="form-error">Select at least one analyzer.</p>}
      </div>
    </fieldset>
  );
}
