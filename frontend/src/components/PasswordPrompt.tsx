import { useEffect, useId, useRef, useState } from "react";
import type { FormEvent } from "react";

interface Props {
  label: string;
  busy?: boolean;
  error?: string | null;
  onSubmit: (password: string) => void;
  autoFocus?: boolean;
  submitLabel?: string;
}

export default function PasswordPrompt({ label, busy, error, onSubmit, autoFocus, submitLabel = "Unlock" }: Props) {
  const [value, setValue] = useState("");
  const [show, setShow] = useState(false);
  const ref = useRef<HTMLInputElement>(null);
  const inputId = useId();

  useEffect(() => {
    if (autoFocus) ref.current?.focus();
  }, [autoFocus]);

  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (value) onSubmit(value);
  };

  return (
    <form className="password-prompt" onSubmit={submit}>
      <label className="sr-only" htmlFor={inputId}>
        Password for {label}
      </label>
      <svg viewBox="0 0 20 20" className="icon lock-icon" aria-hidden="true">
        <rect x="4" y="9" width="12" height="8" rx="1.5" />
        <path d="M7 9V6.5a3 3 0 0 1 6 0V9" />
      </svg>
      <input
        id={inputId}
        ref={ref}
        type={show ? "text" : "password"}
        className="input input-sm"
        placeholder="Password required"
        value={value}
        autoComplete="off"
        onChange={(e) => setValue(e.target.value)}
        aria-invalid={!!error}
      />
      <button type="button" className="btn btn-ghost btn-xs" onClick={() => setShow((s) => !s)}>
        {show ? "Hide" : "Show"}
      </button>
      <button type="submit" className="btn btn-sm" disabled={!value || busy}>
        {busy ? "Checking…" : submitLabel}
      </button>
      {error && (
        <span className="form-error" role="alert">
          {error}
        </span>
      )}
    </form>
  );
}
