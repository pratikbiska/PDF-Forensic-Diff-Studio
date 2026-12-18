import { similarityColor } from "../lib/format";

interface Props {
  value: number;
  size?: number;
  label?: string;
}

/** Semicircular similarity gauge (0–100). */
export default function SimilarityGauge({ value, size = 140, label = "Similarity" }: Props) {
  const v = Math.max(0, Math.min(100, Number.isFinite(value) ? value : 0));
  const r = 52;
  const cx = 60;
  const cy = 60;
  const len = Math.PI * r;
  const filled = (v / 100) * len;
  const d = `M ${cx - r} ${cy} A ${r} ${r} 0 0 1 ${cx + r} ${cy}`;
  return (
    <figure className="gauge" style={{ width: size }} role="img" aria-label={`${label}: ${v.toFixed(2)}%`}>
      <svg viewBox="0 0 120 70" width={size} height={(size * 70) / 120} aria-hidden="true">
        <path d={d} className="gauge-track" />
        <path
          d={d}
          className="gauge-fill"
          style={{ stroke: similarityColor(v), strokeDasharray: `${filled} ${len}` }}
        />
        <text x={cx} y={cy - 6} textAnchor="middle" className="gauge-value">
          {v.toFixed(v === 100 ? 0 : 1)}%
        </text>
      </svg>
      <figcaption className="gauge-label">{label}</figcaption>
    </figure>
  );
}
