interface Item {
  key: string;
  label: string;
  value: number;
  className?: string;
}

interface Props {
  title: string;
  items: Item[];
  emptyText?: string;
}

/** Horizontal bar breakdown (counts by category or severity). */
export default function BreakdownBars({ title, items, emptyText = "None" }: Props) {
  const max = Math.max(1, ...items.map((i) => i.value));
  const nonZero = items.filter((i) => i.value > 0);
  return (
    <div className="breakdown">
      <div className="breakdown-title">{title}</div>
      {nonZero.length === 0 ? (
        <div className="muted small">{emptyText}</div>
      ) : (
        <ul className="breakdown-list">
          {nonZero.map((i) => (
            <li key={i.key} className="breakdown-row">
              <span className="breakdown-label">{i.label}</span>
              <span className="breakdown-bar" aria-hidden="true">
                <span className={`breakdown-fill ${i.className ?? ""}`} style={{ width: `${(i.value / max) * 100}%` }} />
              </span>
              <span className="breakdown-value">{i.value}</span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}
