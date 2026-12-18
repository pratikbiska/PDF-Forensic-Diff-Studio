import { useSyncExternalStore } from "react";

/**
 * In-memory store for user-supplied PDF passwords, keyed by job + doc_id.
 * Never persisted. Components subscribe via usePasswordVersion().
 */
const passwords = new Map<string, string>();
const needed = new Set<string>();
const listeners = new Set<() => void>();
let version = 0;

const k = (jobId: string, docId: string) => `${jobId}/${docId}`;

function notify(): void {
  version += 1;
  for (const l of listeners) l();
}

export function setPassword(jobId: string, docId: string, password: string): void {
  passwords.set(k(jobId, docId), password);
  needed.delete(k(jobId, docId));
  notify();
}

export function setJobPasswords(jobId: string, byDocId: Record<string, string>): void {
  for (const [docId, pw] of Object.entries(byDocId)) {
    if (pw) passwords.set(k(jobId, docId), pw);
  }
  notify();
}

export function getPassword(jobId: string, docId: string): string | undefined {
  return passwords.get(k(jobId, docId));
}

export function markPasswordNeeded(jobId: string, docId: string): void {
  const key = k(jobId, docId);
  if (needed.has(key)) return;
  needed.add(key);
  notify();
}

export function neededPasswords(jobId: string): string[] {
  const prefix = `${jobId}/`;
  return [...needed].filter((x) => x.startsWith(prefix)).map((x) => x.slice(prefix.length));
}

function subscribe(cb: () => void): () => void {
  listeners.add(cb);
  return () => listeners.delete(cb);
}

function getVersion(): number {
  return version;
}

/** Re-render the caller whenever the password store changes. */
export function usePasswordVersion(): number {
  return useSyncExternalStore(subscribe, getVersion, getVersion);
}
