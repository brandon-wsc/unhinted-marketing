export const STANDARD_FETCH_TIMEOUT_MS = 30_000;
export const API_FETCH_TIMEOUT_MS = 120_000;

export function withTimeoutSignal(
  signal: AbortSignal | null | undefined,
  timeoutMs: number,
): AbortSignal {
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  if (!signal) return timeoutSignal;
  if (typeof AbortSignal.any === "function") {
    return AbortSignal.any([signal, timeoutSignal]);
  }
  const controller = new AbortController();
  if (signal.aborted) {
    controller.abort(signal.reason);
    return controller.signal;
  }
  if (timeoutSignal.aborted) {
    controller.abort(timeoutSignal.reason);
    return controller.signal;
  }
  const onCallerAbort = () => {
    timeoutSignal.removeEventListener("abort", onTimeoutAbort);
    controller.abort(signal.reason);
  };
  const onTimeoutAbort = () => {
    signal.removeEventListener("abort", onCallerAbort);
    controller.abort(timeoutSignal.reason);
  };
  signal.addEventListener("abort", onCallerAbort, { once: true });
  timeoutSignal.addEventListener("abort", onTimeoutAbort, { once: true });
  return controller.signal;
}
