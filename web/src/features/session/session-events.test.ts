import { describe, expect, it, vi } from "vitest";
import { applyTurnEvent, type SessionEventContext } from "./session-events";

function makeContext(): SessionEventContext {
  return {
    refs: {
      sessionIdRef: { current: "sess-1" },
      suppressLiveTurnEventsRef: { current: false },
      turnAnchorRef: { current: null },
      awaitingImageOkRef: { current: true },
      awaitingAnglePickRef: { current: true },
      messagesRef: { current: [] },
      stoppingRef: { current: false },
    },
    kernel: {
      bumpEpoch: vi.fn(() => 1),
      dropInFlight: vi.fn(),
      lastUserMessageId: vi.fn(() => "u-1"),
    },
    trail: {
      setAgentProgress: vi.fn(),
      setAgentActions: vi.fn(),
      finishRunningActions: vi.fn(),
      appendAgentAction: vi.fn(),
    },
    ui: {
      setMode: vi.fn(),
      setSession: vi.fn(),
      setMessages: vi.fn(),
      setStreamingText: vi.fn(),
      setBrief: vi.fn(),
      setBriefAfterMessageId: vi.fn(),
      setInterruptAfterMessageId: vi.fn(),
      setPreviewAfterMessageId: vi.fn(),
      setAwaitingImageOk: vi.fn(),
      setAwaitingAnglePick: vi.fn(),
      setAngleOptions: vi.fn(),
      setAnglePersonas: vi.fn(),
      setRecommendedPersona: vi.fn(),
      setRecommendedAngleIndex: vi.fn(),
      setRecommendedImageFormat: vi.fn(),
      setDraft: vi.fn(),
      setConfirmReceipt: vi.fn(),
      setLlmError: vi.fn(),
      setStopping: vi.fn(),
    },
  };
}

describe("applyTurnEvent", () => {
  it("clears both awaitingImageOkRef and awaitingAnglePickRef on draft.updated", () => {
    const ctx = makeContext();

    applyTurnEvent(ctx, "draft.updated", { image_url: "https://cdn.example/img.png" });

    expect(ctx.refs.awaitingImageOkRef.current).toBe(false);
    expect(ctx.refs.awaitingAnglePickRef.current).toBe(false);
    expect(ctx.ui.setAwaitingImageOk).toHaveBeenCalledWith(false);
    expect(ctx.ui.setAwaitingAnglePick).toHaveBeenCalledWith(false);
  });
});
