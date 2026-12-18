interface Props {
  width: number;
  height: number;
  title: string;
  subtitle?: string;
  tone?: "inserted" | "deleted" | "neutral";
}

/** Hatched stand-in for a page that exists only on the other side of an alignment row. */
export default function PagePlaceholder({ width, height, title, subtitle, tone = "neutral" }: Props) {
  return (
    <div className={`page-placeholder ph-${tone}`} style={{ width, height }} role="note" aria-label={title}>
      <div className="ph-text">
        <strong>{title}</strong>
        {subtitle && <span>{subtitle}</span>}
      </div>
    </div>
  );
}
