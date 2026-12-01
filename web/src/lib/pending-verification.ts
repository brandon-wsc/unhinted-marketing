import { safeInternalPath } from "@/lib/safe-internal-path";

const NEXT_KEY = "unhinted.postVerificationNext";

export function savePostVerificationNext(path: string | null): void {
  const safe = safeInternalPath(path);
  if (!safe || safe === "/") return;
  sessionStorage.setItem(NEXT_KEY, safe);
}

export function consumePostVerificationNext(): string | null {
  const value = sessionStorage.getItem(NEXT_KEY);
  if (!value) return null;
  sessionStorage.removeItem(NEXT_KEY);
  return safeInternalPath(value);
}
