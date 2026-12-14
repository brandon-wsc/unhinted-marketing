import { describe, expect, it, vi } from "vitest";
import { applySessionSseEvent, applyTurnEvent, type SessionEventContext } from "./session-events";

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
      setServerTurnInFlight: vi.fn(),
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

  it("clears the server in-flight flag when the turn ends", () => {
    const ctx = makeContext();

    applyTurnEvent(ctx, "message.assistant", { id: "a-1", content: "done" });

    expect(ctx.ui.setServerTurnInFlight).toHaveBeenCalledWith(false);
  });

  it("clears the server in-flight flag when the turn parks", () => {
    const ctx = makeContext();

    applyTurnEvent(ctx, "draft.awaiting_image_ok", { awaiting: true });

    expect(ctx.ui.setServerTurnInFlight).toHaveBeenCalledWith(false);
  });

  it("clears the server in-flight flag on a Tx3 content event", () => {
    const ctx = makeContext();

    applyTurnEvent(ctx, "preview.updated", { revision: 2, approval_token: "tok" });

    expect(ctx.ui.setServerTurnInFlight).toHaveBeenCalledWith(false);
  });

  it("sets the park refs before a snapshot clears the in-flight flag", () => {
    const ctx = makeContext();
    ctx.refs.awaitingAnglePickRef.current = false;
    ctx.refs.awaitingImageOkRef.current = false;
    let parkedOnClear: boolean | null = null;
    (ctx.ui.setServerTurnInFlight as ReturnType<typeof vi.fn>).mockImplementation(() => {
      parkedOnClear = ctx.refs.awaitingAnglePickRef.current;
    });

    applySessionSseEvent(ctx, "sess-1", "session.snapshot", {
      turn_in_flight: false,
      state: { awaiting_angle_pick: true, brief: { angles: ["a", "b"] } },
    });

    expect(parkedOnClear).toBe(true);
  });
});
