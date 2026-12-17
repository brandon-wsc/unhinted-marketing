import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { Session, SessionListItem } from "@/features/session/types";

const {
  apiListSessions,
  apiGetSessionMessages,
  apiCreateSession,
  apiPostSessionMessage,
  apiChooseSessionAngle,
  apiResumeSessionImage,
  apiStopSessionTurn,
  apiUpdateSession,
  apiDeleteSession,
  apiUpdateSessionDraft,
  apiConfirmSession,
  apiListSessionAttachments,
  apiUploadSessionAttachment,
  apiSaveAttachment,
  apiDownloadAttachment,
  apiPostAttachmentTranscript,
  ocrMakeEngine,
  ocrMakeRenderer,
  getRememberedSessionId,
  setRememberedSessionId,
  subscribeSessionEvents,
  refreshAccessToken,
} = vi.hoisted(() => ({
  apiListSessions: vi.fn(),
  apiGetSessionMessages: vi.fn(),
  apiCreateSession: vi.fn(),
  apiPostSessionMessage: vi.fn(),
  apiChooseSessionAngle: vi.fn(),
  apiResumeSessionImage: vi.fn(),
  apiStopSessionTurn: vi.fn(),
  apiUpdateSession: vi.fn(),
  apiDeleteSession: vi.fn(),
  apiUpdateSessionDraft: vi.fn(),
  apiConfirmSession: vi.fn(),
  apiListSessionAttachments: vi.fn(),
  apiUploadSessionAttachment: vi.fn(),
  apiSaveAttachment: vi.fn(),
  apiDownloadAttachment: vi.fn(),
  apiPostAttachmentTranscript: vi.fn(),
  ocrMakeEngine: vi.fn(),
  ocrMakeRenderer: vi.fn(),
  getRememberedSessionId: vi.fn(),
  setRememberedSessionId: vi.fn(),
  subscribeSessionEvents: vi.fn(),
  refreshAccessToken: vi.fn(),
}));

vi.mock("@/context/auth-context", () => ({
  useAuth: () => ({
    accessToken: "tok",
    refreshAccessToken,
  }),
}));

vi.mock("@/features/session/api", () => ({
  apiListSessions,
  apiGetSessionMessages,
  apiCreateSession,
  apiPostSessionMessage,
  apiChooseSessionAngle,
  apiResumeSessionImage,
  apiStopSessionTurn,
  apiUpdateSession,
  apiDeleteSession,
  apiUpdateSessionDraft,
  apiConfirmSession,
  apiListSessionAttachments,
  apiUploadSessionAttachment,
  apiSaveAttachment,
  apiDownloadAttachment,
  apiPostAttachmentTranscript,
}));

vi.mock("@/features/session/ocr/runtime", () => ({
  defaultOcrDeps: { makeEngine: ocrMakeEngine, makeRenderer: ocrMakeRenderer },
}));

vi.mock("@/features/session/session-storage", () => ({
  getRememberedSessionId,
  setRememberedSessionId,
}));

vi.mock("@/features/session/sse", () => ({
  SseAuthError: class SseAuthError extends Error {
    constructor() {
      super("sse-unauthorized");
      this.name = "SseAuthError";
    }
  },
  subscribeSessionEvents,
}));

import { useSession } from "@/features/session/use-session";

const sessionFixture: Session = {
  id: "sess-1",
  company_id: "co-1",
  user_id: "u-1",
  mode: "CHAT",
  status: "active",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

const historyItem: SessionListItem = {
  ...sessionFixture,
  title: "Hello",
  pinned: false,
};

const sessionB: Session = {
  ...sessionFixture,
  id: "sess-2",
  created_at: "2026-01-02T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
};

const sessionC: Session = {
  ...sessionFixture,
  id: "sess-3",
  created_at: "2026-01-03T00:00:00Z",
  updated_at: "2026-01-03T00:00:00Z",
};

const msgA = {
  id: "u-a",
  session_id: "sess-1",
  role: "user",
  content: "from A",
  created_at: "2026-01-01T00:00:01Z",
};

const msgB = {
  id: "u-b",
  session_id: "sess-2",
  role: "user",
  content: "from B",
  created_at: "2026-01-02T00:00:01Z",
};

const msgC = {
  id: "u-c",
  session_id: "sess-3",
  role: "user",
  content: "from C",
  created_at: "2026-01-03T00:00:01Z",
};

const idleTurn = {
  interrupted: false,
  mode: "CHAT",
  revision: null,
  pending_confirm: false,
  approval_token: null,
  events: [] as { type: string; data?: Record<string, unknown> }[],
};

describe("useSession", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    getRememberedSessionId.mockReturnValue(null);
    apiListSessions.mockResolvedValue([historyItem]);
    subscribeSessionEvents.mockImplementation(({ onOpen }: { onOpen?: () => void }) => {
      onOpen?.();
      return new Promise<void>(() => {});
    });
  });

  it("skips restore and loads history when no remembered session", async () => {
    const { result } = renderHook(() => useSession("co-1"));

    await waitFor(() => expect(result.current.restoring).toBe(false));
    await waitFor(() => expect(result.current.history).toEqual([historyItem]));
    expect(apiGetSessionMessages).not.toHaveBeenCalled();
  });

  it("searchHistory queries the server and restores the list on clear", async () => {
    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.history).toEqual([historyItem]));

    const hit: SessionListItem = {
      ...historyItem,
      id: "sess-hit",
      matched_snippet: "…中秋月餅禮盒…",
    };
    apiListSessions.mockResolvedValue([hit]);
    await act(async () => {
      await result.current.searchHistory("月餅");
    });
    expect(apiListSessions).toHaveBeenLastCalledWith("tok", "co-1", "月餅");
    expect(result.current.history).toEqual([hit]);

    apiListSessions.mockResolvedValue([historyItem]);
    await act(async () => {
      await result.current.searchHistory("   ");
    });
    expect(apiListSessions).toHaveBeenLastCalledWith("tok", "co-1");
    expect(result.current.history).toEqual([historyItem]);
  });

  it("refreshHistory re-applies the active search query", async () => {
    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.history).toEqual([historyItem]));

    const hit: SessionListItem = { ...historyItem, id: "sess-hit" };
    apiListSessions.mockResolvedValue([hit]);
    await act(async () => {
      await result.current.searchHistory("月餅");
    });
    // Opening a session triggers refreshHistory — results must stay filtered.
    await act(async () => {
      await result.current.refreshHistory();
    });
    expect(apiListSessions).toHaveBeenLastCalledWith("tok", "co-1", "月餅");
    expect(result.current.history).toEqual([hit]);
  });

  it("ignores out-of-order search responses", async () => {
    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.history).toEqual([historyItem]));

    let resolveSlow: ((rows: SessionListItem[]) => void) | undefined;
    const slow = new Promise<SessionListItem[]>((res) => {
      resolveSlow = res;
    });
    const fast: SessionListItem = { ...historyItem, id: "sess-fast" };
    apiListSessions.mockImplementation((_tok: string | null, _co: string, q?: string) =>
      q === "slow" ? slow : Promise.resolve([fast]),
    );

    await act(async () => {
      void result.current.searchHistory("slow");
      await result.current.searchHistory("fast");
    });
    expect(result.current.history).toEqual([fast]);

    await act(async () => {
      resolveSlow?.([{ ...historyItem, id: "sess-slow" }]);
      await slow;
    });
    expect(result.current.history).toEqual([fast]);
  });

  it("restores a remembered session and rebuilds agent actions", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "hi",
          created_at: "2026-01-01T00:00:00Z",
          metadata: {
            agent_actions: [{ node: "brainstormer", model_tier: "fast", model: "m1" }],
          },
        },
      ],
    });

    const { result } = renderHook(() => useSession("co-1"));

    await waitFor(() => expect(result.current.restoring).toBe(false));
    expect(result.current.session?.id).toBe("sess-1");
    expect(result.current.messages).toHaveLength(1);
    expect(result.current.agentActions).toEqual([
      expect.objectContaining({
        node: "brainstormer",
        status: "done",
        afterMessageId: "u1",
      }),
    ]);
    // No sessions.state.brief on hydrate → no BriefCard anchor.
    expect(result.current.brief).toBeNull();
    expect(result.current.briefAfterMessageId).toBeNull();
    expect(setRememberedSessionId).toHaveBeenCalledWith("co-1", "sess-1");
  });

  it("clears remembered id and starts fresh when restore fails", async () => {
    getRememberedSessionId.mockReturnValue("sess-gone");
    apiGetSessionMessages.mockRejectedValue(new Error("not found"));
    const fresh = {
      ...sessionFixture,
      id: "sess-fresh",
      created_at: "2026-01-02T00:00:00Z",
      updated_at: "2026-01-02T00:00:00Z",
    };
    apiCreateSession.mockResolvedValue(fresh);

    const { result } = renderHook(() => useSession("co-1"));

    await waitFor(() => expect(result.current.restoring).toBe(false));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-fresh"));
    expect(setRememberedSessionId).toHaveBeenCalledWith("co-1", null);
    expect(apiCreateSession).toHaveBeenCalledWith("tok", "co-1");
    expect(setRememberedSessionId).toHaveBeenCalledWith("co-1", "sess-fresh");
  });

  it("startNewChat creates a backend session immediately", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "hi",
          created_at: "2026-01-01T00:00:00Z",
        },
      ],
    });
    const fresh = {
      ...sessionFixture,
      id: "sess-new",
      created_at: "2026-01-02T00:00:00Z",
      updated_at: "2026-01-02T00:00:00Z",
    };
    apiCreateSession.mockResolvedValue(fresh);
    apiListSessions.mockResolvedValue([
      {
        ...historyItem,
        id: "sess-new",
        title: null,
        created_at: fresh.created_at,
        updated_at: fresh.updated_at,
      },
      historyItem,
    ]);

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      await result.current.startNewChat();
    });

    expect(apiCreateSession).toHaveBeenCalledWith("tok", "co-1");
    expect(result.current.session?.id).toBe("sess-new");
    expect(result.current.messages).toEqual([]);
    expect(setRememberedSessionId).toHaveBeenCalledWith("co-1", "sess-new");
    expect(result.current.history.some((s) => s.id === "sess-new")).toBe(true);
  });

  it("startNewChat on empty session does not create another row", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [],
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      await result.current.startNewChat();
    });

    expect(apiCreateSession).not.toHaveBeenCalled();
    expect(result.current.session?.id).toBe("sess-1");
  });

  it("sendMessage creates a session, posts, and applies brief events", async () => {
    apiCreateSession.mockResolvedValue(sessionFixture);
    apiPostSessionMessage.mockResolvedValue({
      session: { ...sessionFixture, mode: "AGENT" },
      messages: [
        {
          id: "u-server",
          session_id: "sess-1",
          role: "user",
          content: "plan a post",
          created_at: "2026-01-01T00:00:01Z",
        },
        {
          id: "a1",
          session_id: "sess-1",
          role: "assistant",
          content: "ok",
          created_at: "2026-01-01T00:00:02Z",
        },
      ],
      interrupted: false,
      mode: "AGENT",
      revision: null,
      pending_confirm: false,
      approval_token: null,
      events: [
        {
          type: "brief.updated",
          data: { summary: "Brief", can_do: ["post"], cannot_do: [], angles: [] },
        },
        { type: "agent.progress", data: { node: "brainstormer", model_tier: "fast" } },
        { type: "message.assistant", data: { id: "a1", content: "ok" } },
      ],
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    await act(async () => {
      await result.current.sendMessage("plan a post");
    });

    expect(apiCreateSession).toHaveBeenCalledWith("tok", "co-1");
    expect(apiPostSessionMessage).toHaveBeenCalledWith(
      "tok",
      "sess-1",
      "plan a post",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(result.current.session?.id).toBe("sess-1");
    expect(result.current.mode).toBe("AGENT");
    expect(result.current.brief?.summary).toBe("Brief");
    expect(result.current.briefAfterMessageId).toBe("u-server");
    expect(result.current.agentActions.some((a) => a.node === "brainstormer")).toBe(true);
    expect(result.current.sending).toBe(false);
  });

  it("shows optimistic route progress while the turn POST is in flight", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [],
    });
    let resolvePost: (value: unknown) => void = () => {};
    apiPostSessionMessage.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    let sendPromise: Promise<void> = Promise.resolve();
    act(() => {
      sendPromise = result.current.sendMessage("plan a post");
    });

    await waitFor(() => {
      expect(
        result.current.agentActions.some(
          (a) => a.node === "route_intent" && a.status === "running",
        ),
      ).toBe(true);
    });

    await act(async () => {
      resolvePost({
        session: { ...sessionFixture, mode: "CHAT" },
        messages: [
          {
            id: "u-server",
            session_id: "sess-1",
            role: "user",
            content: "plan a post",
            created_at: "2026-01-01T00:00:01Z",
          },
        ],
        interrupted: false,
        mode: "CHAT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [
          { type: "agent.progress", data: { node: "fast_rule_checker" } },
          { type: "agent.progress", data: { node: "route_intent", model_tier: "cheap" } },
        ],
      });
      await sendPromise;
    });

    expect(result.current.agentActions.some((a) => a.node === "fast_rule_checker")).toBe(false);
    expect(
      result.current.agentActions.some((a) => a.node === "route_intent" && a.status === "done"),
    ).toBe(true);
  });

  it("bumps an old session to the top of history as soon as you send", async () => {
    const newer: SessionListItem = {
      ...historyItem,
      id: "sess-new",
      title: "Newer",
      created_at: "2026-08-01T00:00:00Z",
      updated_at: "2026-08-01T00:00:00Z",
    };
    getRememberedSessionId.mockReturnValue("sess-1");
    apiListSessions.mockResolvedValue([newer, historyItem]);
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [],
    });
    let resolvePost: (value: unknown) => void = () => {};
    apiPostSessionMessage.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() =>
      expect(result.current.history.map((s) => s.id)).toEqual(["sess-new", "sess-1"]),
    );

    act(() => {
      void result.current.sendMessage("hello again");
    });

    await waitFor(() => {
      expect(result.current.history[0]?.id).toBe("sess-1");
    });

    await act(async () => {
      resolvePost({
        session: sessionFixture,
        messages: [
          {
            id: "u-server",
            session_id: "sess-1",
            role: "user",
            content: "hello again",
            created_at: "2026-08-23T00:00:01Z",
          },
        ],
        ...idleTurn,
      });
    });
  });

  it("queues a follow-up send until the in-flight turn finishes", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [],
    });
    let resolveFirst: (value: unknown) => void = () => {};
    apiPostSessionMessage
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirst = resolve;
          }),
      )
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [
          {
            id: "u-b",
            session_id: "sess-1",
            role: "user",
            content: "follow up",
            created_at: "2026-01-01T00:00:03Z",
          },
        ],
        interrupted: false,
        mode: "CHAT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [],
      });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    act(() => {
      void result.current.sendMessage("first");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));
    expect(result.current.composerLocked).toBe(false);

    await act(async () => {
      await result.current.sendMessage("follow up");
    });
    expect(apiPostSessionMessage).toHaveBeenCalledTimes(1);
    expect(result.current.queuedMessages.map((q) => q.content)).toEqual(["follow up"]);

    await act(async () => {
      resolveFirst({
        session: sessionFixture,
        messages: [
          {
            id: "u-a",
            session_id: "sess-1",
            role: "user",
            content: "first",
            created_at: "2026-01-01T00:00:01Z",
          },
        ],
        interrupted: false,
        mode: "CHAT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [],
      });
    });

    await waitFor(() => expect(apiPostSessionMessage).toHaveBeenCalledTimes(2));
    expect(apiPostSessionMessage.mock.calls[1]?.[2]).toBe("follow up");
    await waitFor(() => expect(result.current.queuedMessages).toEqual([]));
  });

  it("inserts a follow-up at queueIndex instead of appending", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [],
    });
    apiPostSessionMessage.mockImplementation(() => new Promise(() => {}));

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    act(() => {
      void result.current.sendMessage("first");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    await act(async () => {
      await result.current.sendMessage("tail");
      await result.current.sendMessage("head", { queueIndex: 0 });
    });

    expect(result.current.queuedMessages.map((q) => q.content)).toEqual(["head", "tail"]);
  });

  it("drops an identical repeat send inside the double-submit window", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [],
    });
    apiPostSessionMessage.mockImplementation(() => new Promise(() => {}));

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    await act(async () => {
      void result.current.sendMessage("plan a post");
      await result.current.sendMessage("plan a post");
    });

    expect(apiPostSessionMessage).toHaveBeenCalledTimes(1);
    expect(result.current.queuedMessages).toEqual([]);
  });

  it("queues a send fired while the first is still creating the session", async () => {
    let resolveCreate: (value: Session) => void = () => {};
    apiCreateSession.mockImplementation(
      () =>
        new Promise<Session>((resolve) => {
          resolveCreate = resolve;
        }),
    );
    apiPostSessionMessage.mockImplementation(() => new Promise(() => {}));

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    act(() => {
      void result.current.sendMessage("first");
    });
    await act(async () => {
      await result.current.sendMessage("follow up");
    });

    // The second send lands inside the create-session await — it must queue
    // rather than race a second session + POST.
    expect(apiCreateSession).toHaveBeenCalledTimes(1);
    expect(apiPostSessionMessage).not.toHaveBeenCalled();
    expect(result.current.queuedMessages.map((q) => q.content)).toEqual(["follow up"]);

    await act(async () => {
      resolveCreate(sessionFixture);
    });

    await waitFor(() => expect(apiPostSessionMessage).toHaveBeenCalledTimes(1));
    expect(apiPostSessionMessage.mock.calls[0]?.[2]).toBe("first");
  });

  it("enqueueQueuedMessage inserts at an index", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [],
    });
    apiPostSessionMessage.mockImplementation(() => new Promise(() => {}));

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    act(() => {
      void result.current.sendMessage("first");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    await act(async () => {
      await result.current.sendMessage("b");
      expect(result.current.enqueueQueuedMessage("a", 0)).toBe(true);
    });

    expect(result.current.queuedMessages.map((q) => q.content)).toEqual(["a", "b"]);
  });

  it("drains a queued line into a direction change when the image park lands", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [],
    });
    let resolveFirst: (value: unknown) => void = () => {};
    apiPostSessionMessage
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirst = resolve;
          }),
      )
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [
          {
            id: "u-b",
            session_id: "sess-1",
            role: "user",
            content: "queued while running",
            created_at: "2026-01-01T00:00:02Z",
          },
        ],
        interrupted: true,
        mode: "PREVIEW",
        revision: 2,
        pending_confirm: false,
        approval_token: "tok",
        events: [
          { type: "draft.awaiting_image_ok", data: { awaiting: true } },
          {
            type: "preview.updated",
            data: { copy: { caption: "queued while running", hashtags: [], cta: "" } },
          },
        ],
      });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    act(() => {
      void result.current.sendMessage("first");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));
    await act(async () => {
      await result.current.sendMessage("queued while running");
    });

    await act(async () => {
      resolveFirst({
        session: sessionFixture,
        messages: [
          {
            id: "u-a",
            session_id: "sess-1",
            role: "user",
            content: "first",
            created_at: "2026-01-01T00:00:01Z",
          },
        ],
        interrupted: true,
        mode: "AGENT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [{ type: "draft.awaiting_image_ok", data: { awaiting: true } }],
      });
    });

    await waitFor(() => expect(apiPostSessionMessage).toHaveBeenCalledTimes(2));
    expect(apiPostSessionMessage.mock.calls[1]?.[2]).toBe("queued while running");
    expect(result.current.queuedMessages).toEqual([]);
    expect(result.current.awaitingImageOk).toBe(true);
  });

  it("sends a direction change while parked at image OK without Stop", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: { ...sessionFixture, mode: "AGENT" },
      messages: [msgA],
      awaiting_image_ok: true,
    });
    apiPostSessionMessage.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [
        msgA,
        {
          id: "u-dir",
          session_id: "sess-1",
          role: "user",
          content: "想睇 4格漫畫",
          created_at: "2026-01-01T00:00:02Z",
        },
      ],
      interrupted: true,
      mode: "PREVIEW",
      revision: 2,
      pending_confirm: false,
      approval_token: "tok",
      events: [{ type: "draft.awaiting_image_ok", data: { awaiting: true } }],
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.awaitingImageOk).toBe(true));

    await act(async () => {
      await result.current.sendMessage("想睇 4格漫畫");
    });

    expect(apiStopSessionTurn).not.toHaveBeenCalled();
    expect(apiPostSessionMessage).toHaveBeenCalledTimes(1);
    expect(apiPostSessionMessage.mock.calls[0]?.[2]).toBe("想睇 4格漫畫");
    expect(result.current.awaitingImageOk).toBe(true);
    expect(result.current.queuedMessages).toEqual([]);
  });

  it("keeps the queue across Stop and drains after unlock", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [],
    });
    let resolveFirst: (value: unknown) => void = () => {};
    apiPostSessionMessage
      .mockImplementationOnce(
        () =>
          new Promise((resolve) => {
            resolveFirst = resolve;
          }),
      )
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [
          {
            id: "u-b",
            session_id: "sess-1",
            role: "user",
            content: "after stop",
            created_at: "2026-01-01T00:00:04Z",
          },
        ],
        interrupted: false,
        mode: "CHAT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [],
      });
    apiStopSessionTurn.mockResolvedValue({
      status: "cancelled",
      interrupted: false,
      awaiting_image_ok: false,
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    act(() => {
      void result.current.sendMessage("first");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));
    await act(async () => {
      await result.current.sendMessage("after stop");
    });

    await act(async () => {
      await result.current.stopTurn();
      resolveFirst({
        session: sessionFixture,
        messages: [],
        interrupted: false,
        mode: "CHAT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [],
      });
    });

    await waitFor(() => expect(apiPostSessionMessage).toHaveBeenCalledTimes(2));
    expect(apiPostSessionMessage.mock.calls[1]?.[2]).toBe("after stop");
  });

  it("sendMessage rolls back optimistic user message on failure", async () => {
    apiCreateSession.mockResolvedValue(sessionFixture);
    apiPostSessionMessage.mockRejectedValue(new Error("boom"));

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    await act(async () => {
      await expect(result.current.sendMessage("fail me")).rejects.toThrow("boom");
    });

    expect(result.current.messages).toEqual([]);
    expect(result.current.sending).toBe(false);
  });

  it("confirmPost auto-saves dirty copy then confirms", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [],
    });
    apiUpdateSessionDraft.mockResolvedValue({
      revision: 2,
      approval_token: "tok-new",
      copy: { caption: "edited", hashtags: ["#hk"], cta: "cta" },
      image_url: null,
      platform: "instagram",
      mode: "PREVIEW",
    });
    apiConfirmSession.mockResolvedValue({
      receipt_id: "r1",
      status: "stubbed",
      tool_name: "publish_social_post",
      idempotency_key: "idem-1",
    });

    // Seed draft via sendMessage preview path first is heavy; open then updateDraft.
    apiUpdateSessionDraft
      .mockResolvedValueOnce({
        revision: 1,
        approval_token: "tok-old",
        copy: { caption: "old", hashtags: [], cta: "" },
        image_url: null,
        platform: "instagram",
        mode: "PREVIEW",
      })
      .mockResolvedValueOnce({
        revision: 2,
        approval_token: "tok-new",
        copy: { caption: "edited", hashtags: ["#hk"], cta: "cta" },
        image_url: null,
        platform: "instagram",
        mode: "PREVIEW",
      });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      await result.current.updateDraft({ caption: "old", hashtags: [], cta: "" });
    });
    expect(result.current.draft?.approval_token).toBe("tok-old");

    await act(async () => {
      await result.current.confirmPost({
        caption: "edited",
        hashtags: ["#hk"],
        cta: "cta",
      });
    });

    expect(apiUpdateSessionDraft).toHaveBeenCalledTimes(2);
    expect(apiConfirmSession).toHaveBeenCalledWith(
      "tok",
      "sess-1",
      expect.objectContaining({
        approval_token: "tok-new",
        platform: "instagram",
      }),
    );
    expect(result.current.confirmReceipt?.receipt_id).toBe("r1");
    expect(result.current.session?.status).toBe("confirmed");
  });

  it("confirmPost reuses idempotency_key after timeout and rotates after failed receipt", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [],
    });
    apiUpdateSessionDraft.mockResolvedValue({
      revision: 3,
      approval_token: "tok-stable",
      copy: { caption: "ready", hashtags: [], cta: "" },
      image_url: null,
      platform: "instagram",
      mode: "PREVIEW",
    });
    apiConfirmSession
      .mockRejectedValueOnce(new Error("network timeout"))
      .mockResolvedValueOnce({
        receipt_id: "r-fail",
        status: "failed",
        tool_name: "publish_social_post",
        idempotency_key: "ignored-in-mock",
      })
      .mockResolvedValueOnce({
        receipt_id: "r-ok",
        status: "published",
        tool_name: "publish_social_post",
        idempotency_key: "ignored-in-mock",
      });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      await result.current.updateDraft({ caption: "ready", hashtags: [], cta: "" });
    });

    await act(async () => {
      await expect(result.current.confirmPost()).rejects.toThrow("network timeout");
    });

    await act(async () => {
      await result.current.confirmPost();
    });

    await act(async () => {
      await result.current.confirmPost();
    });

    const firstKey = apiConfirmSession.mock.calls[0]?.[2]?.idempotency_key;
    const secondKey = apiConfirmSession.mock.calls[1]?.[2]?.idempotency_key;
    const thirdKey = apiConfirmSession.mock.calls[2]?.[2]?.idempotency_key;
    expect(firstKey).toBeTruthy();
    expect(secondKey).toBe(firstKey);
    expect(thirdKey).toBeTruthy();
    expect(thirdKey).not.toBe(firstKey);
  });

  it("does not mark the session confirmed when confirm returns failed", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [],
    });
    apiUpdateSessionDraft.mockResolvedValue({
      revision: 1,
      approval_token: "tok-fail",
      copy: { caption: "hi", hashtags: [], cta: "" },
      image_url: "https://cdn.example/a.png",
      platform: "instagram",
      mode: "PREVIEW",
    });
    apiConfirmSession.mockResolvedValue({
      receipt_id: "r-fail",
      status: "failed",
      tool_name: "publish_social_post",
      idempotency_key: "idem-fail",
      error_kind: "platform_error",
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));
    expect(result.current.session?.status).toBe("active");

    await act(async () => {
      await result.current.updateDraft({ caption: "hi", hashtags: [], cta: "" });
    });
    await act(async () => {
      await result.current.confirmPost();
    });

    expect(result.current.confirmReceipt?.status).toBe("failed");
    expect(result.current.confirmReceipt?.error_kind).toBe("platform_error");
    expect(result.current.session?.status).toBe("active");
  });

  it("hydrates confirm receipt permalink from session.snapshot", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW", status: "confirmed" },
      messages: [],
    });
    const handlers = new Map<string, (type: string, data: Record<string, unknown>) => void>();
    subscribeSessionEvents.mockImplementation(
      (opts: {
        sessionId: string;
        onOpen?: () => void;
        onEvent: (type: string, data: Record<string, unknown>) => void;
      }) => {
        handlers.set(opts.sessionId, opts.onEvent);
        opts.onOpen?.();
        return new Promise<void>(() => {});
      },
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      handlers.get("sess-1")?.("session.snapshot", {
        status: "confirmed",
        confirm_receipt: {
          receipt_id: "r-pub",
          status: "published",
          permalink: "https://www.instagram.com/p/ABC/",
        },
      });
    });

    expect(result.current.session?.status).toBe("confirmed");
    expect(result.current.confirmReceipt).toEqual(
      expect.objectContaining({
        receipt_id: "r-pub",
        status: "published",
        permalink: "https://www.instagram.com/p/ABC/",
      }),
    );
  });

  it("hydrates source signals from session.snapshot and preview.updated", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [],
    });
    const handlers = new Map<string, (type: string, data: Record<string, unknown>) => void>();
    subscribeSessionEvents.mockImplementation(
      (opts: {
        sessionId: string;
        onOpen?: () => void;
        onEvent: (type: string, data: Record<string, unknown>) => void;
      }) => {
        handlers.set(opts.sessionId, opts.onEvent);
        opts.onOpen?.();
        return new Promise<void>(() => {});
      },
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      handlers.get("sess-1")?.("session.snapshot", {
        mode: "PREVIEW",
        revision: 3,
        approval_token: "tok",
        copy: { caption: "cap", hashtags: [], cta: "" },
        source_signals: [
          {
            signal_id: "sig_a",
            source: "Google Trends",
            title: "trend",
            url: "https://example.com/a",
            excerpt: "e",
          },
        ],
      });
    });
    expect(result.current.draft?.source_signals).toEqual([
      {
        signal_id: "sig_a",
        source: "Google Trends",
        title: "trend",
        url: "https://example.com/a",
        excerpt: "e",
      },
    ]);

    await act(async () => {
      handlers.get("sess-1")?.("preview.updated", {
        revision: 4,
        approval_token: "tok2",
        copy: { caption: "cap2", hashtags: [], cta: "" },
        image_url: null,
        media: [],
        platform: "instagram",
        source_signals: [
          { signal_id: "sig_b", source: "RSS", title: "news", url: null, excerpt: null },
        ],
      });
    });
    expect(result.current.draft?.source_signals).toEqual([
      { signal_id: "sig_b", source: "RSS", title: "news", url: null, excerpt: null },
    ]);
  });

  it("parses permalink and error_kind from confirm.completed without treating failed as confirmed", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [],
    });
    const handlers = new Map<string, (type: string, data: Record<string, unknown>) => void>();
    subscribeSessionEvents.mockImplementation(
      (opts: {
        sessionId: string;
        onOpen?: () => void;
        onEvent: (type: string, data: Record<string, unknown>) => void;
      }) => {
        handlers.set(opts.sessionId, opts.onEvent);
        opts.onOpen?.();
        return new Promise<void>(() => {});
      },
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      handlers.get("sess-1")?.("confirm.completed", {
        receipt_id: "r-fail",
        status: "failed",
        error_kind: "token_expired",
      });
    });
    expect(result.current.confirmReceipt?.error_kind).toBe("token_expired");
    expect(result.current.session?.status).toBe("active");

    await act(async () => {
      handlers.get("sess-1")?.("confirm.completed", {
        receipt_id: "r-pub",
        status: "published",
        permalink: "https://www.instagram.com/p/XYZ/",
      });
    });
    expect(result.current.confirmReceipt?.permalink).toBe("https://www.instagram.com/p/XYZ/");
    expect(result.current.session?.status).toBe("confirmed");
  });

  it("renameSession / pinSession / deleteSession update history", async () => {
    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.history).toHaveLength(1));

    apiUpdateSession.mockResolvedValueOnce({
      ...historyItem,
      title: "Renamed",
    });
    await act(async () => {
      await result.current.renameSession("sess-1", "Renamed");
    });
    expect(result.current.history[0]?.title).toBe("Renamed");

    apiUpdateSession.mockResolvedValueOnce({
      ...historyItem,
      title: "Renamed",
      pinned: true,
    });
    await act(async () => {
      await result.current.pinSession("sess-1", true);
    });
    expect(result.current.history[0]?.pinned).toBe(true);

    apiDeleteSession.mockResolvedValueOnce(undefined);
    await act(async () => {
      await result.current.deleteSession("sess-1");
    });
    expect(result.current.history).toEqual([]);
  });

  it("applies SSE message.delta and brief.updated while connected", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "hi",
          created_at: "2026-01-01T00:00:00Z",
        },
      ],
    });

    let onEvent: ((type: string, data: Record<string, unknown>) => void) | undefined;
    subscribeSessionEvents.mockImplementation(
      (opts: {
        onOpen?: () => void;
        onEvent: (type: string, data: Record<string, unknown>) => void;
      }) => {
        onEvent = opts.onEvent;
        opts.onOpen?.();
        return new Promise<void>(() => {});
      },
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.sseConnected).toBe(true));

    act(() => {
      onEvent?.("message.delta", { content: "Hel" });
      onEvent?.("message.delta", { content: "lo" });
      onEvent?.("brief.updated", {
        summary: "Live brief",
        can_do: ["x"],
        cannot_do: [],
        angles: [],
      });
      onEvent?.("message.assistant", { id: "a-live", content: "Hello" });
    });

    expect(result.current.streamingText).toBeNull();
    expect(result.current.messages.some((m) => m.id === "a-live")).toBe(true);
    expect(result.current.brief?.summary).toBe("Live brief");
  });

  it("hydrates lastImageFormatPick from recommended_image_format at the image park", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [msgA],
      awaiting_image_ok: true,
      recommended_image_format: "comic_4panel",
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.awaitingImageOk).toBe(true));
    expect(result.current.lastImageFormatPick).toBe("comic_4panel");
  });

  it("stopTurn at the image park restores lastImageFormatPick from hydrate", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [msgA],
        awaiting_image_ok: true,
        recommended_image_format: "comic_4panel",
      })
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [msgA],
        awaiting_image_ok: true,
        recommended_image_format: "comic_4panel",
      });
    apiResumeSessionImage.mockImplementation(
      () =>
        new Promise(() => {
          /* hang until stop */
        }),
    );
    apiStopSessionTurn.mockResolvedValue({
      status: "cancelled",
      interrupted: true,
      awaiting_image_ok: true,
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.lastImageFormatPick).toBe("comic_4panel"));

    await act(async () => {
      void result.current.resumeImage("comic_4panel");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));
    expect(result.current.imageGenerating).toBe(true);

    await act(async () => {
      await result.current.stopTurn();
    });

    expect(result.current.awaitingImageOk).toBe(true);
    expect(result.current.imageGenerating).toBe(false);
    expect(result.current.lastImageFormatPick).toBe("comic_4panel");
  });

  it("resumeImage calls resume-image and clears awaiting when done", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "make a post",
          created_at: "2026-01-01T00:00:01Z",
        },
      ],
    });
    apiPostSessionMessage.mockResolvedValue({
      session: { ...sessionFixture, mode: "AGENT" },
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "make a post",
          created_at: "2026-01-01T00:00:01Z",
        },
      ],
      interrupted: true,
      mode: "AGENT",
      revision: null,
      pending_confirm: false,
      approval_token: null,
      events: [{ type: "draft.awaiting_image_ok", data: { awaiting: true } }],
    });
    apiResumeSessionImage.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "make a post",
          created_at: "2026-01-01T00:00:01Z",
        },
      ],
      interrupted: false,
      mode: "PREVIEW",
      revision: 1,
      pending_confirm: false,
      approval_token: "tok-1",
      events: [
        {
          type: "preview.updated",
          data: {
            revision: 1,
            approval_token: "tok-1",
            copy: { caption: "hi", hashtags: [], cta: "" },
            image_url: "https://example.com/x.png",
            platform: "instagram",
          },
        },
      ],
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    await act(async () => {
      await result.current.sendMessage("park me");
    });
    expect(result.current.awaitingImageOk).toBe(true);
    // Parked image-OK keeps the composer editable — only a running turn locks it.
    expect(result.current.composerLocked).toBe(false);

    await act(async () => {
      await result.current.resumeImage();
    });

    expect(apiResumeSessionImage).toHaveBeenCalledWith(
      "tok",
      "sess-1",
      expect.objectContaining({ signal: expect.any(AbortSignal) }),
    );
    expect(result.current.awaitingImageOk).toBe(false);
    expect(result.current.imageGenerating).toBe(false);
    expect(result.current.mode).toBe("PREVIEW");
    expect(result.current.previewAfterMessageId).toBe("u1");
  });

  it("parked revise sets sending without the image-generating spinner", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "make a post",
          created_at: "2026-01-01T00:00:01Z",
        },
      ],
      awaiting_image_ok: true,
    });
    let resolveSend: (value: unknown) => void = () => {};
    apiPostSessionMessage.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSend = resolve;
        }),
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.awaitingImageOk).toBe(true));

    await act(async () => {
      void result.current.sendMessage("短啲");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));
    expect(result.current.imageGenerating).toBe(false);

    await act(async () => {
      resolveSend({
        session: { ...sessionFixture, mode: "PREVIEW" },
        messages: [
          {
            id: "u1",
            session_id: "sess-1",
            role: "user",
            content: "make a post",
            created_at: "2026-01-01T00:00:01Z",
          },
          {
            id: "u2",
            session_id: "sess-1",
            role: "user",
            content: "短啲",
            created_at: "2026-01-01T00:00:02Z",
          },
        ],
        interrupted: true,
        mode: "PREVIEW",
        revision: 2,
        pending_confirm: false,
        approval_token: "pend",
        events: [{ type: "draft.awaiting_image_ok", data: { awaiting: true } }],
      });
    });
    await waitFor(() => expect(result.current.sending).toBe(false));
    expect(result.current.imageGenerating).toBe(false);
    expect(result.current.awaitingImageOk).toBe(true);
  });

  it("keeps previewAfterMessageId on the preview turn after a later send", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "make a post",
          created_at: "2026-01-01T00:00:01Z",
          metadata: {
            agent_actions: [{ node: "executor_image_gen", model: "img" }],
          },
        },
      ],
    });
    apiPostSessionMessage
      .mockResolvedValueOnce({
        session: { ...sessionFixture, mode: "PREVIEW" },
        messages: [
          {
            id: "u1",
            session_id: "sess-1",
            role: "user",
            content: "make a post",
            created_at: "2026-01-01T00:00:01Z",
            metadata: {
              agent_actions: [{ node: "executor_image_gen", model: "img" }],
            },
          },
        ],
        interrupted: false,
        mode: "PREVIEW",
        revision: 1,
        pending_confirm: false,
        approval_token: "tok-1",
        events: [
          {
            type: "preview.updated",
            data: {
              revision: 1,
              approval_token: "tok-1",
              copy: { caption: "hi", hashtags: [], cta: "" },
              image_url: "https://example.com/x.png",
              platform: "instagram",
            },
          },
        ],
      })
      .mockResolvedValueOnce({
        session: { ...sessionFixture, mode: "PREVIEW" },
        messages: [
          {
            id: "u1",
            session_id: "sess-1",
            role: "user",
            content: "make a post",
            created_at: "2026-01-01T00:00:01Z",
            metadata: {
              agent_actions: [{ node: "executor_image_gen", model: "img" }],
            },
          },
          {
            id: "u2",
            session_id: "sess-1",
            role: "user",
            content: "tweak caption",
            created_at: "2026-01-01T00:00:02Z",
          },
        ],
        interrupted: false,
        mode: "PREVIEW",
        revision: 1,
        pending_confirm: false,
        approval_token: "tok-1",
        events: [
          {
            type: "agent.progress",
            data: { node: "brainstormer", model_tier: "cheap", model: "m" },
          },
        ],
      });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));
    // openSession with PREVIEW + executor_image_gen metadata
    expect(result.current.previewAfterMessageId).toBe("u1");

    await act(async () => {
      await result.current.sendMessage("seed preview");
    });
    expect(result.current.previewAfterMessageId).toBe("u1");

    await act(async () => {
      await result.current.sendMessage("tweak caption");
    });
    expect(result.current.previewAfterMessageId).toBe("u1");
    expect(result.current.messages.some((m) => m.id === "u2")).toBe(true);
  });

  it("stopTurn discards parked turn and reloads messages", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [
          {
            id: "u1",
            session_id: "sess-1",
            role: "user",
            content: "make a post",
            created_at: "2026-01-01T00:00:01Z",
          },
        ],
      })
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [],
      });
    apiPostSessionMessage.mockResolvedValue({
      session: sessionFixture,
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "make a post",
          created_at: "2026-01-01T00:00:01Z",
        },
      ],
      interrupted: true,
      mode: "AGENT",
      revision: null,
      pending_confirm: false,
      approval_token: null,
      events: [{ type: "draft.awaiting_image_ok", data: { awaiting: true } }],
    });
    apiStopSessionTurn.mockResolvedValue({
      status: "cancelled",
      interrupted: false,
      awaiting_image_ok: false,
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    await act(async () => {
      await result.current.sendMessage("make a post");
    });
    expect(result.current.awaitingImageOk).toBe(true);

    await act(async () => {
      await result.current.stopTurn();
    });

    expect(apiStopSessionTurn).toHaveBeenCalledWith("tok", "sess-1", "discard");
    expect(result.current.awaitingImageOk).toBe(false);
    expect(result.current.messages).toEqual([]);
    expect(result.current.composerLocked).toBe(false);
  });

  it("stopTurn paints the accepted preview when discard rolls back a pending revision", async () => {
    const user = {
      id: "u1",
      session_id: "sess-1",
      role: "user",
      content: "改成霓虹",
      created_at: "2026-01-01T00:00:01Z",
    };
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages
      .mockResolvedValueOnce({
        session: { ...sessionFixture, mode: "PREVIEW" },
        messages: [user],
        awaiting_image_ok: true,
      })
      .mockResolvedValueOnce({
        session: { ...sessionFixture, mode: "PREVIEW" },
        messages: [],
        awaiting_image_ok: false,
      });
    apiPostSessionMessage.mockResolvedValue({
      session: { ...sessionFixture, mode: "PREVIEW" },
      messages: [user],
      interrupted: true,
      mode: "PREVIEW",
      revision: 5,
      pending_confirm: false,
      approval_token: "pend",
      events: [
        {
          type: "preview.updated",
          data: {
            revision: 5,
            approval_token: "pend",
            copy: { caption: "收咗工，霓虹燈一盞一盞咁亮起", hashtags: [], cta: "" },
            image_url: null,
            media: [
              {
                id: "img-pending",
                url: null,
                plan: {},
                format: "single",
                role: "primary",
                seq: 0,
                status: "pending",
              },
            ],
            platform: "instagram",
          },
        },
        { type: "draft.awaiting_image_ok", data: { awaiting: true } },
      ],
    });
    apiStopSessionTurn.mockResolvedValue({
      status: "cancelled",
      interrupted: false,
      awaiting_image_ok: false,
      preview: {
        revision: 4,
        approval_token: "accepted",
        copy: { caption: "星期六朝早，藍天、綠樹", hashtags: [], cta: "" },
        image_url: "https://cdn.example/outdoor.png",
        media: [
          {
            id: "img-accepted",
            url: "https://cdn.example/outdoor.png",
            plan: { prompt: "outdoor" },
            format: "single",
            role: "primary",
            seq: 0,
            status: "ready",
          },
        ],
        platform: "instagram",
      },
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    await act(async () => {
      await result.current.sendMessage("改成霓虹");
    });
    expect(result.current.awaitingImageOk).toBe(true);
    expect(result.current.draft?.revision).toBe(5);
    expect(result.current.draft?.copy.caption).toContain("霓虹");

    await act(async () => {
      await result.current.stopTurn();
    });

    expect(result.current.awaitingImageOk).toBe(false);
    expect(result.current.draft?.revision).toBe(4);
    expect(result.current.draft?.copy.caption).toBe("星期六朝早，藍天、綠樹");
    expect(result.current.draft?.image_url).toBe("https://cdn.example/outdoor.png");
    expect(result.current.draft?.media[0]?.url).toBe("https://cdn.example/outdoor.png");
  });

  it("stopTurn restores BriefCard from hydrated session brief", async () => {
    const brief = {
      summary: "Keep this brief",
      can_do: ["a"],
      cannot_do: [],
      angles: [],
      persona: null,
    };
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [
          {
            id: "u1",
            session_id: "sess-1",
            role: "user",
            content: "make a post",
            created_at: "2026-01-01T00:00:01Z",
          },
        ],
        brief,
        awaiting_image_ok: true,
      })
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [
          {
            id: "u1",
            session_id: "sess-1",
            role: "user",
            content: "make a post",
            created_at: "2026-01-01T00:00:01Z",
          },
        ],
        brief,
        awaiting_image_ok: true,
      });
    apiResumeSessionImage.mockImplementation(
      () =>
        new Promise(() => {
          /* hang until stop */
        }),
    );
    apiStopSessionTurn.mockResolvedValue({
      status: "cancelled",
      interrupted: true,
      awaiting_image_ok: true,
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));
    expect(result.current.brief?.summary).toBe("Keep this brief");
    expect(result.current.awaitingImageOk).toBe(true);

    await act(async () => {
      void result.current.resumeImage();
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    await act(async () => {
      await result.current.stopTurn();
    });

    expect(result.current.awaitingImageOk).toBe(true);
    expect(result.current.brief?.summary).toBe("Keep this brief");
    expect(result.current.briefAfterMessageId).toBe("u1");
    expect(result.current.sending).toBe(false);
  });

  it("stopTurn mid resume-image keeps Generate-image CTA", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "make a post",
          created_at: "2026-01-01T00:00:01Z",
        },
      ],
    });
    apiPostSessionMessage.mockResolvedValue({
      session: sessionFixture,
      messages: [
        {
          id: "u1",
          session_id: "sess-1",
          role: "user",
          content: "make a post",
          created_at: "2026-01-01T00:00:01Z",
        },
      ],
      interrupted: true,
      mode: "AGENT",
      revision: null,
      pending_confirm: false,
      approval_token: null,
      events: [{ type: "draft.awaiting_image_ok", data: { awaiting: true } }],
    });

    let resolveResume: (value: unknown) => void = () => {};
    apiResumeSessionImage.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveResume = resolve;
        }),
    );
    apiStopSessionTurn.mockResolvedValue({
      status: "cancelled",
      interrupted: true,
      awaiting_image_ok: true,
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    await act(async () => {
      await result.current.sendMessage("park me");
    });
    expect(result.current.awaitingImageOk).toBe(true);

    let resumePromise: Promise<void>;
    await act(async () => {
      resumePromise = result.current.resumeImage();
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    await act(async () => {
      await result.current.stopTurn();
    });

    // Unblock stalled resume (aborted / discarded).
    await act(async () => {
      resolveResume({
        session: sessionFixture,
        messages: [
          {
            id: "u1",
            session_id: "sess-1",
            role: "user",
            content: "make a post",
            created_at: "2026-01-01T00:00:01Z",
          },
        ],
        interrupted: true,
        mode: "AGENT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [],
      });
      await resumePromise!;
    });

    expect(result.current.awaitingImageOk).toBe(true);
    // Parked image-OK no longer locks the composer — Send stays available.
    expect(result.current.composerLocked).toBe(false);
    expect(result.current.sending).toBe(false);
  });

  it("ignores late sendMessage response after stop", async () => {
    const priorAssistant = {
      id: "a1",
      session_id: "sess-1",
      role: "assistant",
      content: "prior reply",
      created_at: "2026-01-01T00:00:00Z",
    };
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [priorAssistant],
      })
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [priorAssistant],
      });

    let resolveSend: (value: unknown) => void = () => {};
    apiPostSessionMessage.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveSend = resolve;
        }),
    );
    apiStopSessionTurn.mockResolvedValue({
      status: "cancelled",
      interrupted: false,
      awaiting_image_ok: false,
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));
    expect(result.current.messages).toEqual([priorAssistant]);

    let sendPromise: Promise<void>;
    await act(async () => {
      sendPromise = result.current.sendMessage("OK，幫我生成圖片。");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    await act(async () => {
      await result.current.stopTurn();
    });
    expect(result.current.messages).toEqual([priorAssistant]);
    expect(result.current.sending).toBe(false);

    // Late POST /messages resolve must not resurrect the discarded turn.
    await act(async () => {
      resolveSend({
        session: sessionFixture,
        messages: [
          priorAssistant,
          {
            id: "u-discarded",
            session_id: "sess-1",
            role: "user",
            content: "OK，幫我生成圖片。",
            created_at: "2026-01-01T00:00:02Z",
          },
        ],
        interrupted: false,
        mode: "AGENT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [
          {
            type: "agent.progress",
            data: {
              node: "executor_image_gen",
              model_tier: null,
              model: "x",
            },
          },
        ],
      });
      await sendPromise!;
    });

    expect(result.current.messages).toEqual([priorAssistant]);
    expect(result.current.agentActions).toEqual([]);
    expect(result.current.composerLocked).toBe(false);
  });

  it("drains the queue head after stopTurn discards an in-flight turn", async () => {
    const priorAssistant = {
      id: "a1",
      session_id: "sess-1",
      role: "assistant",
      content: "prior reply",
      created_at: "2026-01-01T00:00:00Z",
    };
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [priorAssistant],
    });

    let posts = 0;
    apiPostSessionMessage.mockImplementation(() => {
      posts += 1;
      if (posts === 1) return new Promise(() => {});
      return Promise.resolve({
        session: sessionFixture,
        messages: [priorAssistant],
        ...idleTurn,
      });
    });
    apiStopSessionTurn.mockResolvedValue({
      status: "cancelled",
      interrupted: false,
      awaiting_image_ok: false,
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    act(() => {
      void result.current.sendMessage("先出一版");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    act(() => {
      expect(result.current.enqueueQueuedMessage("跟住改 caption")).toBe(true);
    });

    await act(async () => {
      await result.current.stopTurn();
    });

    await waitFor(() =>
      expect(apiPostSessionMessage).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        "跟住改 caption",
        expect.anything(),
      ),
    );
    expect(result.current.queuedMessages).toHaveLength(0);
  });

  it("interrupt stop keeps the in-flight turn's messages, then drains", async () => {
    const priorAssistant = {
      id: "a1",
      session_id: "sess-1",
      role: "assistant",
      content: "prior reply",
      created_at: "2026-01-01T00:00:00Z",
    };
    const inFlightUser = {
      id: "u1",
      session_id: "sess-1",
      role: "user",
      content: "先出一版",
      created_at: "2026-01-01T00:00:01Z",
      metadata: { interrupted: true },
    };
    const partialAssistant = {
      id: "a2",
      session_id: "sess-1",
      role: "assistant",
      content: "寫到一半…",
      created_at: "2026-01-01T00:00:02Z",
    };
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages
      .mockResolvedValueOnce({
        session: sessionFixture,
        messages: [priorAssistant],
      })
      .mockResolvedValue({
        session: sessionFixture,
        messages: [priorAssistant, inFlightUser, partialAssistant],
      });

    let posts = 0;
    apiPostSessionMessage.mockImplementation(() => {
      posts += 1;
      if (posts === 1) return new Promise(() => {});
      return Promise.resolve({
        session: sessionFixture,
        messages: [priorAssistant, inFlightUser, partialAssistant],
        ...idleTurn,
      });
    });
    apiStopSessionTurn.mockResolvedValue({
      status: "cancelled",
      interrupted: false,
      kept: true,
      awaiting_image_ok: false,
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.restoring).toBe(false));

    act(() => {
      void result.current.sendMessage("先出一版");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    act(() => {
      expect(result.current.enqueueQueuedMessage("跟住改 caption")).toBe(true);
    });

    await act(async () => {
      await result.current.stopTurn("interrupt");
    });

    expect(apiStopSessionTurn).toHaveBeenCalledWith("tok", "sess-1", "interrupt");
    // Interrupted turn's rows stay — the queued message appends, not replaces.
    await waitFor(() =>
      expect(apiPostSessionMessage).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        "跟住改 caption",
        expect.anything(),
      ),
    );
    expect(result.current.messages.map((m) => m.id)).toEqual(
      expect.arrayContaining(["a1", "u1", "a2"]),
    );
    expect(result.current.queuedMessages).toHaveLength(0);
  });

  it("turn.cancelled with kept:true does not prune the turn's messages", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [msgA],
    });
    let onEvent: ((type: string, data: Record<string, unknown>) => void) | undefined;
    subscribeSessionEvents.mockImplementation(
      (opts: { onEvent: (type: string, data: Record<string, unknown>) => void }) => {
        onEvent = opts.onEvent;
        return Promise.resolve();
      },
    );
    apiPostSessionMessage.mockReturnValue(new Promise(() => {}));

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));
    await waitFor(() => expect(onEvent).toBeDefined());

    act(() => {
      void result.current.sendMessage("先出一版");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));
    const before = result.current.messages.length;

    act(() => {
      onEvent?.("turn.cancelled", {
        reason: "interrupt",
        kept: true,
        awaiting_image_ok: false,
        awaiting_angle_pick: false,
      });
    });

    expect(result.current.messages).toHaveLength(before);
    expect(result.current.messages.some((m) => m.content === "先出一版")).toBe(true);
  });

  it("does not paint an in-flight turn onto another session", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockImplementation((_tok: string | null, id: string) =>
      Promise.resolve(
        id === "sess-2"
          ? { session: sessionB, messages: [msgB] }
          : { session: sessionFixture, messages: [msgA] },
      ),
    );
    let resolvePost: (value: unknown) => void = () => {};
    apiPostSessionMessage.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    act(() => {
      void result.current.sendMessage("first");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    await act(async () => {
      await result.current.openSession("sess-2");
    });
    expect(result.current.session?.id).toBe("sess-2");
    expect(result.current.sending).toBe(false);
    expect(result.current.messages).toEqual([msgB]);

    await act(async () => {
      resolvePost({
        session: sessionFixture,
        messages: [
          msgA,
          {
            id: "u-a2",
            session_id: "sess-1",
            role: "user",
            content: "first",
            created_at: "2026-01-01T00:00:02Z",
          },
        ],
        ...idleTurn,
      });
    });

    expect(result.current.session?.id).toBe("sess-2");
    expect(result.current.messages).toEqual([msgB]);
    expect(result.current.sending).toBe(false);
  });

  it("restores sending when returning to a session with a live POST", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockImplementation((_tok: string | null, id: string) =>
      Promise.resolve(
        id === "sess-2"
          ? { session: sessionB, messages: [msgB] }
          : { session: sessionFixture, messages: [msgA] },
      ),
    );
    let resolvePost: (value: unknown) => void = () => {};
    apiPostSessionMessage.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    act(() => {
      void result.current.sendMessage("first");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    await act(async () => {
      await result.current.openSession("sess-2");
    });
    expect(result.current.sending).toBe(false);

    await act(async () => {
      await result.current.openSession("sess-1");
    });
    expect(result.current.session?.id).toBe("sess-1");
    expect(result.current.sending).toBe(true);
    expect(result.current.messages.some((m) => m.content === "first")).toBe(true);

    await act(async () => {
      resolvePost({
        session: sessionFixture,
        messages: [
          msgA,
          {
            id: "u-a2",
            session_id: "sess-1",
            role: "user",
            content: "first",
            created_at: "2026-01-01T00:00:02Z",
          },
        ],
        ...idleTurn,
      });
    });

    await waitFor(() => expect(result.current.sending).toBe(false));
    expect(result.current.messages.some((m) => m.content === "first")).toBe(true);
  });

  it("saves and restores queue plus textarea across session switch", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockImplementation((_tok: string | null, id: string) =>
      Promise.resolve(
        id === "sess-2"
          ? { session: sessionB, messages: [msgB] }
          : { session: sessionFixture, messages: [msgA] },
      ),
    );
    apiPostSessionMessage.mockImplementation(() => new Promise(() => {}));

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    act(() => {
      result.current.setComposerInput("half typed");
      void result.current.sendMessage("first");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));
    await act(async () => {
      await result.current.sendMessage("queued on A");
    });

    await act(async () => {
      await result.current.openSession("sess-2");
    });
    expect(result.current.queuedMessages).toEqual([]);
    expect(result.current.composerInput).toBe("");

    act(() => {
      result.current.setComposerInput("from B");
    });

    await act(async () => {
      await result.current.openSession("sess-1");
    });
    expect(result.current.composerInput).toBe("half typed");
    expect(result.current.queuedMessages.map((q) => q.content)).toEqual(["queued on A"]);
  });

  it("ignores a slower openSession hydrate", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    let resolveB: ((value: unknown) => void) | undefined;
    apiGetSessionMessages.mockImplementation((_tok: string | null, id: string) => {
      if (id === "sess-2") {
        return new Promise((resolve) => {
          resolveB = resolve;
        });
      }
      if (id === "sess-3") {
        return Promise.resolve({ session: sessionC, messages: [msgC] });
      }
      return Promise.resolve({ session: sessionFixture, messages: [msgA] });
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      void result.current.openSession("sess-2");
      await result.current.openSession("sess-3");
    });
    expect(result.current.session?.id).toBe("sess-3");
    expect(result.current.messages).toEqual([msgC]);

    await act(async () => {
      resolveB?.({ session: sessionB, messages: [msgB] });
    });
    expect(result.current.session?.id).toBe("sess-3");
    expect(result.current.messages).toEqual([msgC]);
  });

  it("startNewChat stashes the previous session composer draft", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockImplementation((_tok: string | null, id: string) =>
      Promise.resolve(
        id === "sess-new"
          ? { session: { ...sessionFixture, id: "sess-new" }, messages: [] }
          : { session: sessionFixture, messages: [msgA] },
      ),
    );
    const fresh = {
      ...sessionFixture,
      id: "sess-new",
      created_at: "2026-01-02T00:00:00Z",
      updated_at: "2026-01-02T00:00:00Z",
    };
    apiCreateSession.mockResolvedValue(fresh);

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    act(() => {
      result.current.setComposerInput("keep me");
    });

    await act(async () => {
      await result.current.startNewChat();
    });
    expect(result.current.session?.id).toBe("sess-new");
    expect(result.current.composerInput).toBe("");
    expect(result.current.messages).toEqual([]);

    await act(async () => {
      await result.current.openSession("sess-1");
    });
    expect(result.current.session?.id).toBe("sess-1");
    expect(result.current.composerInput).toBe("keep me");
  });

  it("does not apply the previous session SSE onto the chat after switch", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockImplementation((_tok: string | null, id: string) =>
      Promise.resolve(
        id === "sess-2"
          ? { session: sessionB, messages: [msgB] }
          : { session: sessionFixture, messages: [msgA] },
      ),
    );
    const handlers = new Map<string, (type: string, data: Record<string, unknown>) => void>();
    subscribeSessionEvents.mockImplementation(
      (opts: {
        sessionId: string;
        onOpen?: () => void;
        onEvent: (type: string, data: Record<string, unknown>) => void;
      }) => {
        handlers.set(opts.sessionId, opts.onEvent);
        opts.onOpen?.();
        return new Promise<void>(() => {});
      },
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      await result.current.openSession("sess-2");
    });
    expect(result.current.messages).toEqual([msgB]);

    await act(async () => {
      handlers.get("sess-1")?.("message.delta", { content: "leak from A" });
      handlers.get("sess-1")?.("message.assistant", {
        id: "a-leak",
        content: "leak from A",
      });
    });

    expect(result.current.session?.id).toBe("sess-2");
    expect(result.current.messages).toEqual([msgB]);
    expect(result.current.streamingText).toBeNull();
    expect(result.current.messages.some((m) => m.id === "a-leak")).toBe(false);
  });

  it("does not show the Generate-image card when snapshot interrupted is only an in-flight graph", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockImplementation((_tok: string | null, id: string) =>
      Promise.resolve(
        id === "sess-2"
          ? { session: sessionB, messages: [msgB], awaiting_image_ok: false }
          : { session: sessionFixture, messages: [msgA], awaiting_image_ok: false },
      ),
    );
    const handlers = new Map<string, (type: string, data: Record<string, unknown>) => void>();
    subscribeSessionEvents.mockImplementation(
      (opts: {
        sessionId: string;
        onOpen?: () => void;
        onEvent: (type: string, data: Record<string, unknown>) => void;
      }) => {
        handlers.set(opts.sessionId, opts.onEvent);
        opts.onOpen?.();
        return new Promise<void>(() => {});
      },
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    await act(async () => {
      await result.current.openSession("sess-2");
    });
    expect(result.current.awaitingImageOk).toBe(false);

    await act(async () => {
      handlers.get("sess-2")?.("session.snapshot", {
        interrupted: true,
        state: {},
        mode: "AGENT",
      });
    });
    expect(result.current.awaitingImageOk).toBe(false);

    await act(async () => {
      handlers.get("sess-2")?.("session.snapshot", {
        interrupted: true,
        state: { awaiting_image_ok: true },
        mode: "AGENT",
      });
    });
    expect(result.current.awaitingImageOk).toBe(true);
    expect(result.current.interruptAfterMessageId).toBe("u-b");
  });

  it("reconnects and resyncs when the tab becomes visible after the stream died", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages
      .mockResolvedValueOnce({ session: sessionFixture, messages: [msgA] })
      .mockResolvedValue({
        session: sessionFixture,
        messages: [
          msgA,
          {
            id: "a-1",
            session_id: "sess-1",
            role: "assistant",
            content: "late reply",
            created_at: "2026-01-01T00:00:02Z",
          },
        ],
      });
    subscribeSessionEvents
      .mockRejectedValueOnce(new Error("net down"))
      .mockImplementation(({ onOpen }: { onOpen?: () => void }) => {
        onOpen?.();
        return new Promise<void>(() => {});
      });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));
    await waitFor(() => expect(subscribeSessionEvents).toHaveBeenCalledTimes(1));

    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });

    await waitFor(() => expect(subscribeSessionEvents).toHaveBeenCalledTimes(2));
    expect(subscribeSessionEvents.mock.calls[1]?.[0]).toMatchObject({ sessionId: "sess-1" });
    await waitFor(() => expect(result.current.messages.some((m) => m.id === "a-1")).toBe(true));
    expect(result.current.sseConnected).toBe(true);
  });

  it("does not retry while hidden, then reconnects on return", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({ session: sessionFixture, messages: [] });
    const vis = vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    subscribeSessionEvents.mockRejectedValue(new Error("net down"));

    const { result } = renderHook(() => useSession("co-1"));
    try {
      await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));
      await waitFor(() => expect(subscribeSessionEvents).toHaveBeenCalledTimes(1));

      // Hidden tab: give the rejection a beat to process — no retry scheduled.
      await act(async () => {
        await new Promise((r) => setTimeout(r, 50));
      });
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(1);

      vis.mockReturnValue("visible");
      await act(async () => {
        document.dispatchEvent(new Event("visibilitychange"));
      });
      await waitFor(() => expect(subscribeSessionEvents).toHaveBeenCalledTimes(2));
    } finally {
      vis.mockRestore();
    }
  });

  it("retries a dead stream with backoff while the tab is visible", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({ session: sessionFixture, messages: [] });
    subscribeSessionEvents.mockRejectedValue(new Error("net down"));

    vi.useFakeTimers();
    try {
      const { result } = renderHook(() => useSession("co-1"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10);
      });
      expect(result.current.session?.id).toBe("sess-1");
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(1);

      // First retry after ~2s.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2100);
      });
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(2);

      // Second failure backs off to ~4s — nothing at +3.9s, retry by +4.1s.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(3900);
      });
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(2);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(300);
      });
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("restores the running turn (Stop + queue) after a reload", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [msgA],
      turn_in_flight: true,
    });
    subscribeSessionEvents.mockImplementation(({ onOpen }: { onOpen?: () => void }) => {
      onOpen?.();
      return new Promise<void>(() => {});
    });

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));
    expect(result.current.sending).toBe(true);

    act(() => {
      void result.current.sendMessage("next instruction");
    });
    await waitFor(() => expect(result.current.queuedMessages).toHaveLength(1));
    expect(apiPostSessionMessage).not.toHaveBeenCalled();
  });

  it("clears the restored running turn when a snapshot says it finished", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({
      session: sessionFixture,
      messages: [msgA],
      turn_in_flight: true,
    });
    const handlers = new Map<string, (type: string, data: Record<string, unknown>) => void>();
    subscribeSessionEvents.mockImplementation(
      (opts: {
        sessionId: string;
        onOpen?: () => void;
        onEvent: (t: string, d: Record<string, unknown>) => void;
      }) => {
        handlers.set(opts.sessionId, opts.onEvent);
        opts.onOpen?.();
        return new Promise<void>(() => {});
      },
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));
    expect(result.current.sending).toBe(true);

    await act(async () => {
      handlers.get("sess-1")?.("session.snapshot", { turn_in_flight: false, state: {} });
    });
    expect(result.current.sending).toBe(false);
  });

  it("reconnects and resyncs when the stream goes silent past the heartbeat window", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages.mockResolvedValue({ session: sessionFixture, messages: [msgA] });
    subscribeSessionEvents.mockImplementation(({ onOpen }: { onOpen?: () => void }) => {
      onOpen?.();
      return new Promise<void>(() => {});
    });

    vi.useFakeTimers();
    try {
      const { result } = renderHook(() => useSession("co-1"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10);
      });
      expect(result.current.session?.id).toBe("sess-1");
      expect(result.current.sseConnected).toBe(true);
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(40_000);
      });
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000);
      });
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(2);
      expect(apiGetSessionMessages).toHaveBeenCalledTimes(2);
      expect(result.current.sseConnected).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("resync keeps the optimistic message while a send is in flight", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    apiGetSessionMessages
      .mockResolvedValueOnce({ session: sessionFixture, messages: [] })
      .mockResolvedValue({ session: sessionFixture, messages: [] });
    const rejects: ((err: unknown) => void)[] = [];
    subscribeSessionEvents.mockImplementation(({ onOpen }: { onOpen?: () => void }) => {
      onOpen?.();
      return new Promise<void>((_res, rej) => rejects.push(rej));
    });
    let resolvePost: (value: unknown) => void = () => {};
    apiPostSessionMessage.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolvePost = resolve;
        }),
    );

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    act(() => {
      void result.current.sendMessage("still typing");
    });
    await waitFor(() =>
      expect(result.current.messages.some((m) => m.id.startsWith("local-"))).toBe(true),
    );
    expect(result.current.sending).toBe(true);

    // Stream dies mid-send; flush the rejection so the catch has run.
    await act(async () => {
      rejects[0]?.(new Error("net down"));
      await Promise.resolve();
    });
    expect(result.current.sseConnected).toBe(false);

    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() => expect(apiGetSessionMessages).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(subscribeSessionEvents).toHaveBeenCalledTimes(2));

    // In-flight send owns the transcript — optimistic message must survive.
    expect(result.current.messages.some((m) => m.id.startsWith("local-"))).toBe(true);
    expect(result.current.sending).toBe(true);

    await act(async () => {
      resolvePost({
        session: sessionFixture,
        messages: [msgA],
        ...idleTurn,
      });
    });
    expect(result.current.messages).toEqual([msgA]);
  });

  it("resyncs the transcript when a retried stream reconnects", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    const lateAssistant = {
      id: "a-late",
      session_id: "sess-1",
      role: "assistant",
      content: "late reply",
      created_at: "2026-01-01T00:00:02Z",
    };
    apiGetSessionMessages
      .mockResolvedValueOnce({ session: sessionFixture, messages: [msgA] })
      .mockResolvedValue({ session: sessionFixture, messages: [msgA, lateAssistant] });
    subscribeSessionEvents
      .mockRejectedValueOnce(new Error("h2 reset"))
      .mockImplementation(({ onOpen }: { onOpen?: () => void }) => {
        onOpen?.();
        return new Promise<void>(() => {});
      });

    vi.useFakeTimers();
    try {
      const { result } = renderHook(() => useSession("co-1"));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10);
      });
      expect(result.current.session?.id).toBe("sess-1");
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(1);

      // First failure backs off ~2s; the reconnect resyncs missed turns.
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2100);
      });
      expect(subscribeSessionEvents).toHaveBeenCalledTimes(2);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(apiGetSessionMessages).toHaveBeenCalledTimes(2);
      expect(result.current.messages.some((m) => m.id === "a-late")).toBe(true);
      expect(result.current.sseConnected).toBe(true);
    } finally {
      vi.useRealTimers();
    }
  });

  it("finishes a stuck turn when resync shows it committed server-side", async () => {
    getRememberedSessionId.mockReturnValue("sess-1");
    const committedAssistant = {
      id: "a-committed",
      session_id: "sess-1",
      role: "assistant",
      content: "drafted",
      created_at: "2026-01-01T00:00:02Z",
    };
    apiGetSessionMessages
      .mockResolvedValueOnce({ session: sessionFixture, messages: [msgA] })
      .mockResolvedValue({ session: sessionFixture, messages: [msgA, committedAssistant] });
    const rejects: ((err: unknown) => void)[] = [];
    subscribeSessionEvents.mockImplementation(({ onOpen }: { onOpen?: () => void }) => {
      onOpen?.();
      return new Promise<void>((_res, rej) => rejects.push(rej));
    });
    // The turn POST never resolves — the wedge this guards against.
    apiPostSessionMessage.mockImplementation(() => new Promise(() => {}));

    const { result } = renderHook(() => useSession("co-1"));
    await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

    act(() => {
      void result.current.sendMessage("寫個帖");
    });
    await waitFor(() => expect(result.current.sending).toBe(true));

    await act(async () => {
      rejects[0]?.(new Error("h2 reset"));
      await Promise.resolve();
    });
    expect(result.current.sseConnected).toBe(false);

    await act(async () => {
      document.dispatchEvent(new Event("visibilitychange"));
    });
    await waitFor(() => expect(subscribeSessionEvents).toHaveBeenCalledTimes(2));
    // REST shows the turn committed — zombie POST aborted, state healed.
    await waitFor(() => expect(result.current.sending).toBe(false));
    expect(result.current.messages.some((m) => m.id === "a-committed")).toBe(true);
  });

  describe("angle pick gate (ADR 0029)", () => {
    it("sendMessage response parked at angle_gate sets awaitingAnglePick", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue({
        session: sessionFixture,
        messages: [msgA],
      });
      apiPostSessionMessage.mockResolvedValue({
        session: sessionFixture,
        messages: [msgA],
        interrupted: true,
        mode: "AGENT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [
          { type: "brief.updated", data: { angles: ["甲", "乙"] } },
          {
            type: "draft.awaiting_angle_pick",
            data: { awaiting: true, angles: ["甲", "乙"] },
          },
        ],
      });

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

      await act(async () => {
        await result.current.sendMessage("寫個帖");
      });

      expect(result.current.awaitingAnglePick).toBe(true);
      expect(result.current.awaitingImageOk).toBe(false);
      expect(result.current.angleOptions).toEqual(["甲", "乙"]);
      expect(result.current.anglePersonas).toEqual([]);
      expect(result.current.interruptAfterMessageId).toBe("u-a");
    });

    it("chooseAngle posts the pick and clears the card when the run proceeds", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue({
        session: { ...sessionFixture, mode: "AGENT" },
        messages: [msgA],
        awaiting_angle_pick: true,
        brief: { angles: ["甲", "乙"], can_do: [], cannot_do: [], summary: "s" },
      });
      apiChooseSessionAngle.mockResolvedValue({
        session: sessionFixture,
        messages: [msgA],
        interrupted: true,
        mode: "AGENT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [{ type: "draft.awaiting_image_ok", data: { awaiting: true } }],
      });

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));
      expect(result.current.angleOptions).toEqual(["甲", "乙"]);

      await act(async () => {
        await result.current.chooseAngle(1);
      });

      expect(apiChooseSessionAngle).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        expect.objectContaining({ angleIndex: 1 }),
      );
      expect(result.current.awaitingAnglePick).toBe(false);
      expect(result.current.awaitingImageOk).toBe(true);
    });

    it("chooseAngle is a no-op when not parked at the gate", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue({
        session: sessionFixture,
        messages: [msgA],
      });

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));

      await act(async () => {
        await result.current.chooseAngle(0);
      });
      expect(apiChooseSessionAngle).not.toHaveBeenCalled();
    });

    it("turn.cancelled with awaiting_angle_pick re-parks the angle card", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue({
        session: sessionFixture,
        messages: [msgA],
      });
      let onEvent: ((type: string, data: Record<string, unknown>) => void) | undefined;
      subscribeSessionEvents.mockImplementation(
        (opts: { onEvent: (type: string, data: Record<string, unknown>) => void }) => {
          onEvent = opts.onEvent;
          return Promise.resolve();
        },
      );

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.session?.id).toBe("sess-1"));
      await waitFor(() => expect(onEvent).toBeDefined());

      act(() => {
        onEvent?.("draft.awaiting_angle_pick", {
          awaiting: true,
          angles: ["甲", "乙"],
        });
      });
      expect(result.current.awaitingAnglePick).toBe(true);

      act(() => {
        onEvent?.("turn.cancelled", { reason: "stop", awaiting_angle_pick: true });
      });
      expect(result.current.awaitingAnglePick).toBe(true);
      expect(result.current.awaitingImageOk).toBe(false);
    });

    const ANGLE_PARKED_HYDRATE = {
      session: { ...sessionFixture, mode: "AGENT" },
      messages: [msgA],
      awaiting_angle_pick: true,
      brief: { angles: ["甲", "乙"], can_do: [], cannot_do: [], summary: "s" },
    };

    const ANGLE_REPARK_RESPONSE = {
      session: sessionFixture,
      messages: [msgA],
      interrupted: true,
      mode: "AGENT",
      revision: null,
      pending_confirm: false,
      approval_token: null,
      events: [
        {
          type: "draft.awaiting_angle_pick",
          data: { awaiting: true, angles: ["甲", "乙"] },
        },
      ],
    };

    it("holds the queue when a pick re-parks at the gate", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue(ANGLE_PARKED_HYDRATE);
      apiChooseSessionAngle.mockResolvedValue(ANGLE_REPARK_RESPONSE);

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));

      act(() => {
        result.current.enqueueQueuedMessage("遲啲先傾");
      });
      await act(async () => {
        await result.current.chooseAngle(0);
      });

      // Still parked — queued text must not drain into the gate as a pick.
      expect(result.current.awaitingAnglePick).toBe(true);
      expect(apiPostSessionMessage).not.toHaveBeenCalled();
      expect(result.current.queuedMessages).toHaveLength(1);
    });

    it("holds the queue after Stop mid-choose-angle re-parks", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue(ANGLE_PARKED_HYDRATE);
      apiChooseSessionAngle.mockReturnValue(new Promise(() => {}));
      apiStopSessionTurn.mockResolvedValue({
        status: "cancelled",
        interrupted: true,
        awaiting_angle_pick: true,
      });

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));

      act(() => {
        result.current.enqueueQueuedMessage("遲啲先傾");
      });
      act(() => {
        void result.current.chooseAngle(0);
      });
      await waitFor(() => expect(result.current.sending).toBe(true));

      await act(async () => {
        await result.current.stopTurn();
      });

      expect(result.current.awaitingAnglePick).toBe(true);
      expect(apiPostSessionMessage).not.toHaveBeenCalled();
      expect(result.current.queuedMessages).toHaveLength(1);
    });

    it("drains the queue once the angle pick unparks", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue(ANGLE_PARKED_HYDRATE);
      apiChooseSessionAngle.mockResolvedValue({
        session: sessionFixture,
        messages: [msgA],
        interrupted: false,
        mode: "CHAT",
        revision: null,
        pending_confirm: false,
        approval_token: null,
        events: [],
      });
      apiPostSessionMessage.mockResolvedValue({
        session: sessionFixture,
        messages: [msgA],
        ...idleTurn,
      });

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));

      act(() => {
        result.current.enqueueQueuedMessage("遲啲先傾");
      });
      await act(async () => {
        await result.current.chooseAngle(0);
      });

      expect(result.current.awaitingAnglePick).toBe(false);
      await waitFor(() =>
        expect(apiPostSessionMessage).toHaveBeenCalledWith(
          "tok",
          "sess-1",
          "遲啲先傾",
          expect.anything(),
        ),
      );
    });

    it("typed send while angle-parked posts without a route_intent trail row", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue(ANGLE_PARKED_HYDRATE);
      apiPostSessionMessage.mockResolvedValue(ANGLE_REPARK_RESPONSE);

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));

      await act(async () => {
        await result.current.sendMessage("第二個");
      });

      expect(apiPostSessionMessage).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        "第二個",
        expect.anything(),
      );
      // route_intent is not consulted on resume turns (ADR 0029 §7).
      expect(result.current.agentActions.some((a) => a.node === "route_intent")).toBe(false);
      expect(result.current.awaitingAnglePick).toBe(true);
    });

    it("retryAnglePick re-issues the last card pick via choose-angle", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue(ANGLE_PARKED_HYDRATE);
      apiChooseSessionAngle.mockResolvedValue(ANGLE_REPARK_RESPONSE);

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));

      await act(async () => {
        await result.current.chooseAngle(1);
      });
      expect(result.current.canRetryAnglePick).toBe(true);

      await act(async () => {
        await result.current.retryAnglePick();
      });

      expect(apiChooseSessionAngle).toHaveBeenCalledTimes(2);
      expect(apiChooseSessionAngle).toHaveBeenLastCalledWith(
        "tok",
        "sess-1",
        expect.objectContaining({ angleIndex: 1 }),
      );
      expect(apiPostSessionMessage).not.toHaveBeenCalled();
    });

    it("typed pick is remembered — retryAnglePick re-issues it via choose-angle", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue(ANGLE_PARKED_HYDRATE);
      apiPostSessionMessage.mockResolvedValue(ANGLE_REPARK_RESPONSE);
      apiChooseSessionAngle.mockResolvedValue(ANGLE_REPARK_RESPONSE);

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));

      await act(async () => {
        await result.current.sendMessage("第二個");
      });
      await act(async () => {
        await result.current.retryAnglePick();
      });

      expect(apiChooseSessionAngle).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        expect.objectContaining({ angle: "第二個" }),
      );
    });

    it("hydrates personas and forwards a card persona on chooseAngle", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue({
        ...ANGLE_PARKED_HYDRATE,
        personas: [
          { slug: "hk_youth", label: "年輕人", hook: "brunch" },
          { slug: "hk_parents", label: "家長", hook: "school run" },
        ],
        recommended_persona: "hk_youth",
      });
      apiChooseSessionAngle.mockResolvedValue(ANGLE_REPARK_RESPONSE);

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));
      expect(result.current.anglePersonas.map((p) => p.slug)).toEqual(["hk_youth", "hk_parents"]);
      expect(result.current.recommendedPersona).toBe("hk_youth");

      await act(async () => {
        await result.current.chooseAngle(1, "hk_parents");
      });
      expect(apiChooseSessionAngle).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        expect.objectContaining({ angleIndex: 1, persona: "hk_parents" }),
      );
    });

    it("hydrates recommended image format and forwards it on chooseAngle", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue({
        ...ANGLE_PARKED_HYDRATE,
        recommended_image_format: "comic_4panel",
      });
      apiChooseSessionAngle.mockResolvedValue(ANGLE_REPARK_RESPONSE);

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));
      expect(result.current.recommendedImageFormat).toBe("comic_4panel");

      await act(async () => {
        await result.current.chooseAngle(1, undefined, "comic_4panel");
      });
      expect(apiChooseSessionAngle).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        expect.objectContaining({ angleIndex: 1, imageFormat: "comic_4panel" }),
      );
    });

    it("omits image_format on typed retry when the card never sent a format", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue(ANGLE_PARKED_HYDRATE);
      apiPostSessionMessage.mockResolvedValue(ANGLE_REPARK_RESPONSE);
      apiChooseSessionAngle.mockResolvedValue(ANGLE_REPARK_RESPONSE);

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));

      await act(async () => {
        await result.current.sendMessage("第二個");
      });
      await act(async () => {
        await result.current.retryAnglePick();
      });

      expect(apiChooseSessionAngle).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        expect.objectContaining({ angle: "第二個" }),
      );
      const lastCall = apiChooseSessionAngle.mock.calls.at(-1)?.[2] as {
        imageFormat?: string | null;
      };
      expect(lastCall.imageFormat).toBeUndefined();
    });

    it("retries a card format pick via choose-angle", async () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue(ANGLE_PARKED_HYDRATE);
      apiChooseSessionAngle.mockResolvedValue(ANGLE_REPARK_RESPONSE);

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.awaitingAnglePick).toBe(true));

      await act(async () => {
        await result.current.chooseAngle(1, undefined, "comic_4panel");
      });
      await act(async () => {
        await result.current.retryAnglePick();
      });

      expect(apiChooseSessionAngle).toHaveBeenLastCalledWith(
        "tok",
        "sess-1",
        expect.objectContaining({ angleIndex: 1, imageFormat: "comic_4panel" }),
      );
    });
  });

  describe("attachments (ADR 0047)", () => {
    const attachmentOut = (over: Record<string, unknown> = {}) => ({
      id: "att-1",
      session_id: "sess-1",
      filename: "notes.pdf",
      content_type: "application/pdf",
      status: "pending",
      owner_scope: "session",
      created_at: "2026-01-01T00:00:03Z",
      ...over,
    });
    const digest = {
      id: "att-1",
      filename: "notes.pdf",
      status: "ready" as const,
    };
    const hydrateEmpty = () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue({ session: sessionFixture, messages: [] });
    };
    const turnWith = (content: string) => ({
      session: sessionFixture,
      messages: [
        {
          id: "u-a",
          session_id: "sess-1",
          role: "user",
          content,
          created_at: "2026-01-01T00:00:01Z",
          attachments: [digest],
        },
      ],
      ...idleTurn,
    });

    it("uploadAttachment stages the file and polls it to ready", async () => {
      hydrateEmpty();
      apiUploadSessionAttachment.mockResolvedValue(attachmentOut());
      apiListSessionAttachments.mockResolvedValue({
        attachments: [attachmentOut({ status: "ready" })],
      });

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      const file = new File(["pdf"], "notes.pdf", { type: "application/pdf" });
      await act(async () => {
        await result.current.uploadAttachment(file);
      });

      expect(apiUploadSessionAttachment).toHaveBeenCalledWith("tok", "sess-1", file);
      expect(result.current.stagedAttachments[0]?.attachmentId).toBe("att-1");
      expect(result.current.stagedAttachments[0]?.status).toBe("pending");

      await waitFor(() => expect(result.current.stagedAttachments[0]?.status).toBe("ready"), {
        timeout: 3000,
      });
      expect(apiListSessionAttachments).toHaveBeenCalledWith("tok", "sess-1");
    });

    it("sendMessage posts attachment_ids and renders server digests", async () => {
      hydrateEmpty();
      apiPostSessionMessage.mockResolvedValue(turnWith("睇吓呢份"));

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      await act(async () => {
        await result.current.sendMessage("睇吓呢份", {
          attachmentIds: ["att-1"],
          attachmentDigests: [digest],
        });
      });

      expect(apiPostSessionMessage).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        "睇吓呢份",
        expect.objectContaining({ attachmentIds: ["att-1"] }),
      );
      expect(result.current.messages[0]?.attachments?.[0]?.id).toBe("att-1");
    });

    it("sends an attachment-only message with empty content", async () => {
      hydrateEmpty();
      apiPostSessionMessage.mockResolvedValue(turnWith(""));

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      await act(async () => {
        await result.current.sendMessage("");
        await result.current.sendMessage("   ");
      });
      expect(apiPostSessionMessage).not.toHaveBeenCalled();

      await act(async () => {
        await result.current.sendMessage("", {
          attachmentIds: ["att-1"],
          attachmentDigests: [digest],
        });
      });
      expect(apiPostSessionMessage).toHaveBeenCalledWith(
        "tok",
        "sess-1",
        "",
        expect.objectContaining({ attachmentIds: ["att-1"] }),
      );
    });

    it("queues attachment sends in flight and drains them with the ids", async () => {
      hydrateEmpty();
      let resolveFirst: (value: unknown) => void = () => {};
      apiPostSessionMessage
        .mockImplementationOnce(
          () =>
            new Promise((resolve) => {
              resolveFirst = resolve;
            }),
        )
        .mockResolvedValueOnce(turnWith(""));

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      act(() => {
        void result.current.sendMessage("first");
      });
      await waitFor(() => expect(result.current.sending).toBe(true));

      await act(async () => {
        await result.current.sendMessage("", {
          attachmentIds: ["att-1"],
          attachmentDigests: [digest],
        });
      });
      expect(result.current.queuedMessages[0]?.attachmentIds).toEqual(["att-1"]);

      await act(async () => {
        resolveFirst(turnWith("first"));
      });
      await waitFor(() => expect(apiPostSessionMessage).toHaveBeenCalledTimes(2));
      expect(apiPostSessionMessage.mock.calls[1]?.[2]).toBe("");
      expect(apiPostSessionMessage.mock.calls[1]?.[3]).toEqual(
        expect.objectContaining({ attachmentIds: ["att-1"] }),
      );
    });

    it("retryAttachment re-uploads the same file after a failure", async () => {
      hydrateEmpty();
      apiUploadSessionAttachment
        .mockRejectedValueOnce(new Error("boom"))
        .mockResolvedValueOnce(attachmentOut({ status: "ready" }));

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      const file = new File(["pdf"], "notes.pdf", { type: "application/pdf" });
      await act(async () => {
        await expect(result.current.uploadAttachment(file)).rejects.toThrow("boom");
      });
      expect(result.current.stagedAttachments[0]?.status).toBe("failed");

      const localId = result.current.stagedAttachments[0]?.localId ?? "";
      await act(async () => {
        await result.current.retryAttachment(localId);
      });
      expect(apiUploadSessionAttachment).toHaveBeenLastCalledWith("tok", "sess-1", file);
      expect(result.current.stagedAttachments[0]?.status).toBe("ready");
      expect(result.current.stagedAttachments[0]?.attachmentId).toBe("att-1");
    });

    it("unstageAttachment drops a staged row", async () => {
      hydrateEmpty();
      apiUploadSessionAttachment.mockResolvedValue(attachmentOut({ status: "ready" }));

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      const file = new File(["pdf"], "notes.pdf", { type: "application/pdf" });
      await act(async () => {
        await result.current.uploadAttachment(file);
      });
      const localId = result.current.stagedAttachments[0]?.localId ?? "";
      act(() => {
        result.current.unstageAttachment(localId);
      });
      expect(result.current.stagedAttachments).toEqual([]);
    });
  });

  describe("attachment OCR (ADR 0049)", () => {
    const attachmentOut = (over: Record<string, unknown> = {}) => ({
      id: "att-1",
      session_id: "sess-1",
      filename: "scan.pdf",
      content_type: "application/pdf",
      status: "pending",
      owner_scope: "session",
      created_at: "2026-01-01T00:00:03Z",
      ...over,
    });
    const hydrateEmpty = () => {
      getRememberedSessionId.mockReturnValue("sess-1");
      apiGetSessionMessages.mockResolvedValue({ session: sessionFixture, messages: [] });
    };
    const fakeRenderer = {
      totalPages: 2,
      renderPage: vi.fn(async (page: number) => ({ page })),
      close: vi.fn(async () => {}),
    };

    it("ocrAttachment downloads, transcribes and posts the transcript", async () => {
      hydrateEmpty();
      apiUploadSessionAttachment.mockResolvedValue(
        attachmentOut({ status: "needs_ocr", error: "PDF has no extractable text" }),
      );
      apiDownloadAttachment.mockResolvedValue({
        blob: new Blob(["pdf"]),
        filename: "scan.pdf",
      });
      ocrMakeEngine.mockResolvedValue({
        id: "fake-engine/1",
        recognize: vi.fn(async () => "認識したテキスト"),
        terminate: vi.fn(async () => {}),
      });
      ocrMakeRenderer.mockResolvedValue({
        totalPages: 2,
        renderPage: vi.fn(async (page: number) => ({ page })),
        close: vi.fn(async () => {}),
      });
      apiPostAttachmentTranscript.mockResolvedValue(attachmentOut({ status: "pending" }));
      apiListSessionAttachments.mockResolvedValue({
        attachments: [attachmentOut({ status: "ready" })],
      });

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      const file = new File(["pdf"], "scan.pdf", { type: "application/pdf" });
      await act(async () => {
        await result.current.uploadAttachment(file);
      });
      const localId = result.current.stagedAttachments[0]?.localId ?? "";
      expect(result.current.stagedAttachments[0]?.status).toBe("needs_ocr");

      await act(async () => {
        await result.current.ocrAttachment(localId);
      });

      expect(apiDownloadAttachment).toHaveBeenCalledWith("tok", "att-1");
      expect(apiPostAttachmentTranscript).toHaveBeenCalledWith("tok", "att-1", {
        engine: "fake-engine/1",
        pages: [
          { page: 1, text: "認識したテキスト" },
          { page: 2, text: "認識したテキスト" },
        ],
      });
      expect(result.current.stagedAttachments[0]?.status).toBe("pending");
      expect(result.current.ocrProgress[localId]).toBeUndefined();

      // The transcript POST re-parks the row at pending; the existing ingest poll
      // resumes and carries it to ready without a second status loop.
      await waitFor(() => expect(result.current.stagedAttachments[0]?.status).toBe("ready"), {
        timeout: 3000,
      });
    });

    it("ignores a stale needs_ocr poll after the transcript is accepted", async () => {
      hydrateEmpty();
      apiUploadSessionAttachment.mockResolvedValue(
        attachmentOut({ status: "needs_ocr", error: "PDF has no extractable text" }),
      );
      apiDownloadAttachment.mockResolvedValue({
        blob: new Blob(["pdf"]),
        filename: "scan.pdf",
      });
      ocrMakeEngine.mockResolvedValue({
        id: "fake-engine/1",
        recognize: vi.fn(async () => "認識したテキスト"),
        terminate: vi.fn(async () => {}),
      });
      ocrMakeRenderer.mockResolvedValue(fakeRenderer);
      apiPostAttachmentTranscript.mockResolvedValue(attachmentOut({ status: "pending" }));
      // A GET issued before the transcript commit still reports needs_ocr —
      // it must not regress the row's pending patch and kill the ingest poll.
      apiListSessionAttachments.mockResolvedValue({
        attachments: [attachmentOut({ status: "needs_ocr" })],
      });

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      const file = new File(["pdf"], "scan.pdf", { type: "application/pdf" });
      await act(async () => {
        await result.current.uploadAttachment(file);
      });
      const localId = result.current.stagedAttachments[0]?.localId ?? "";

      await act(async () => {
        await result.current.ocrAttachment(localId);
      });
      expect(result.current.stagedAttachments[0]?.status).toBe("pending");

      await waitFor(() => expect(apiListSessionAttachments).toHaveBeenCalled(), {
        timeout: 3000,
      });
      expect(result.current.stagedAttachments[0]?.status).toBe("pending");

      // The guard is a bounded post-submit window, not a permanent pin —
      // a truthful later status still applies normally.
      apiListSessionAttachments.mockResolvedValue({
        attachments: [attachmentOut({ status: "ready" })],
      });
      await waitFor(() => expect(result.current.stagedAttachments[0]?.status).toBe("ready"), {
        timeout: 3000,
      });
    });

    it("does not offer OCR for rows that are not needs_ocr", async () => {
      hydrateEmpty();
      apiUploadSessionAttachment.mockResolvedValue(attachmentOut({ status: "ready" }));

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      const file = new File(["pdf"], "notes.pdf", { type: "application/pdf" });
      await act(async () => {
        await result.current.uploadAttachment(file);
      });
      const localId = result.current.stagedAttachments[0]?.localId ?? "";
      await act(async () => {
        await result.current.ocrAttachment(localId);
      });
      expect(apiDownloadAttachment).not.toHaveBeenCalled();
      expect(apiPostAttachmentTranscript).not.toHaveBeenCalled();
    });

    it("clears progress and keeps the row parked when the transcript POST fails", async () => {
      hydrateEmpty();
      apiUploadSessionAttachment.mockResolvedValue(
        attachmentOut({ status: "needs_ocr", error: "PDF has no extractable text" }),
      );
      apiDownloadAttachment.mockResolvedValue({
        blob: new Blob(["pdf"]),
        filename: "scan.pdf",
      });
      ocrMakeEngine.mockResolvedValue({
        id: "fake-engine/1",
        recognize: vi.fn(async () => "認識したテキスト"),
        terminate: vi.fn(async () => {}),
      });
      ocrMakeRenderer.mockResolvedValue(fakeRenderer);
      apiPostAttachmentTranscript.mockRejectedValue(new Error("transcript rejected"));

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      const file = new File(["pdf"], "scan.pdf", { type: "application/pdf" });
      await act(async () => {
        await result.current.uploadAttachment(file);
      });
      const localId = result.current.stagedAttachments[0]?.localId ?? "";

      await act(async () => {
        await expect(result.current.ocrAttachment(localId)).rejects.toThrow("transcript rejected");
      });
      expect(result.current.stagedAttachments[0]?.status).toBe("needs_ocr");
      expect(result.current.ocrProgress[localId]).toBeUndefined();
    });

    it("cancelAttachmentOcr aborts the run without posting a transcript", async () => {
      hydrateEmpty();
      apiUploadSessionAttachment.mockResolvedValue(
        attachmentOut({ status: "needs_ocr", error: "PDF has no extractable text" }),
      );
      apiDownloadAttachment.mockResolvedValue({
        blob: new Blob(["pdf"]),
        filename: "scan.pdf",
      });
      let releasePage: () => void = () => {};
      const gate = new Promise<void>((resolve) => {
        releasePage = resolve;
      });
      ocrMakeEngine.mockResolvedValue({
        id: "fake-engine/1",
        recognize: vi.fn(async () => {
          await gate;
          return "認識したテキスト";
        }),
        terminate: vi.fn(async () => {}),
      });
      ocrMakeRenderer.mockResolvedValue({
        totalPages: 2,
        renderPage: vi.fn(async (page: number) => ({ page })),
        close: vi.fn(async () => {}),
      });

      const { result } = renderHook(() => useSession("co-1"));
      await waitFor(() => expect(result.current.restoring).toBe(false));

      const file = new File(["pdf"], "scan.pdf", { type: "application/pdf" });
      await act(async () => {
        await result.current.uploadAttachment(file);
      });
      const localId = result.current.stagedAttachments[0]?.localId ?? "";

      let runPromise: Promise<void> = Promise.resolve();
      await act(async () => {
        runPromise = result.current.ocrAttachment(localId);
        await Promise.resolve();
      });
      expect(result.current.ocrProgress[localId]).toBeDefined();

      act(() => {
        result.current.cancelAttachmentOcr(localId);
        releasePage();
      });
      await act(async () => {
        await runPromise;
      });

      expect(apiPostAttachmentTranscript).not.toHaveBeenCalled();
      expect(result.current.stagedAttachments[0]?.status).toBe("needs_ocr");
      expect(result.current.ocrProgress[localId]).toBeUndefined();
    });
  });
});
