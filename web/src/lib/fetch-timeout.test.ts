import { afterEach, describe, expect, it, vi } from "vitest";
import { withTimeoutSignal } from "@/lib/fetch-timeout";

describe("withTimeoutSignal", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("returns an AbortSignal that aborts after the timeout when no caller signal is passed", async () => {
    const signal = withTimeoutSignal(undefined, 10);
    expect(signal.aborted).toBe(false);
    await new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    });
    expect(signal.aborted).toBe(true);
  });

  it("propagates caller abort when composed with AbortSignal.any", () => {
    const caller = new AbortController();
    const signal = withTimeoutSignal(caller.signal, 30_000);
    expect(signal.aborted).toBe(false);
    caller.abort("cancelled");
    expect(signal.aborted).toBe(true);
    expect(signal.reason).toBe("cancelled");
  });

  it("falls back cleanly when AbortSignal.any is unavailable", () => {
    const origAny = AbortSignal.any;
    Object.defineProperty(AbortSignal, "any", {
      value: undefined,
      configurable: true,
      writable: true,
    });
    try {
      const caller = new AbortController();
      const signal = withTimeoutSignal(caller.signal, 30_000);
      expect(signal.aborted).toBe(false);
      caller.abort("fallback-abort");
      expect(signal.aborted).toBe(true);
      expect(signal.reason).toBe("fallback-abort");

      const alreadyAborted = new AbortController();
      alreadyAborted.abort("pre-aborted");
      const immediate = withTimeoutSignal(alreadyAborted.signal, 30_000);
      expect(immediate.aborted).toBe(true);
      expect(immediate.reason).toBe("pre-aborted");
    } finally {
      Object.defineProperty(AbortSignal, "any", {
        value: origAny,
        configurable: true,
        writable: true,
      });
    }
  });
});
