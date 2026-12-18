import { useRef, useState } from "react";
import type { DragEvent, KeyboardEvent } from "react";

interface Props {
  onFiles: (files: File[]) => void;
  disabled?: boolean;
}

function isPdf(f: File): boolean {
  return f.type === "application/pdf" || f.name.toLowerCase().endsWith(".pdf");
}

export default function FileDropZone({ onFiles, disabled }: Props) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [over, setOver] = useState(false);
  const [rejected, setRejected] = useState<string[]>([]);

  const accept = (list: FileList | null) => {
    if (!list) return;
    const all = Array.from(list);
    const pdfs = all.filter(isPdf);
    setRejected(all.filter((f) => !isPdf(f)).map((f) => f.name));
    if (pdfs.length) onFiles(pdfs);
  };

  const onDrop = (e: DragEvent<HTMLDivElement>) => {
    e.preventDefault();
    setOver(false);
    if (!disabled) accept(e.dataTransfer.files);
  };

  const onKey = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      inputRef.current?.click();
    }
  };

  return (
    <div>
      <div
        className={`dropzone${over ? " dropzone-over" : ""}${disabled ? " dropzone-disabled" : ""}`}
        role="button"
        tabIndex={disabled ? -1 : 0}
        aria-disabled={disabled}
        aria-label="Add PDF files: drop here or press Enter to browse"
        onClick={() => !disabled && inputRef.current?.click()}
        onKeyDown={onKey}
        onDragEnter={(e) => {
          e.preventDefault();
          if (!disabled) setOver(true);
        }}
        onDragOver={(e) => {
          e.preventDefault();
          e.dataTransfer.dropEffect = disabled ? "none" : "copy";
        }}
        onDragLeave={(e) => {
          if (e.currentTarget.contains(e.relatedTarget as Node | null)) return;
          setOver(false);
        }}
        onDrop={onDrop}
      >
        <svg viewBox="0 0 48 48" className="dropzone-icon" aria-hidden="true">
          <path d="M14 6h14l10 10v26a2 2 0 0 1-2 2H14a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2z" />
          <path d="M28 6v10h10" />
          <path d="M25 37V24m-6 6 6-6 6 6" />
        </svg>
        <div className="dropzone-title">Drop PDF files here</div>
        <div className="dropzone-sub">or click to browse · two or more documents · processed locally</div>
        <input
          ref={inputRef}
          type="file"
          accept="application/pdf,.pdf"
          multiple
          hidden
          onChange={(e) => {
            accept(e.target.files);
            e.target.value = "";
          }}
        />
      </div>
      {rejected.length > 0 && (
        <p className="form-error" role="alert">
          Ignored non-PDF files: {rejected.join(", ")}
        </p>
      )}
    </div>
  );
}
