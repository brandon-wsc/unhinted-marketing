import { act, renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthProvider, fetchWithAuth, useAuth } from "./auth-context";

const apiRefresh = vi.fn();

vi.mock("@/lib/api", () => ({
  apiLogin: vi.fn(),
  apiLogout: vi.fn(),
  apiRefresh: () => apiRefresh(),
  apiRegister: vi.fn(),
  apiVerifyEmail: vi.fn(),
  isTokenResponse: () => true,
}));

const userFixture = {
  id: "u-1",
  email: "owner@example.com",
  display_name: "Owner",
  is_active: true,
  platform_level: 0,
  created_at: "2026-01-01T00:00:00Z",
  organizations: [],
};

describe("AuthProvider + fetchWithAuth", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("syncs refreshed accessToken back into AuthContext after a 401 retry", async () => {
    apiRefresh
      .mockResolvedValueOnce({
        access_token: "tok-initial",
        token_type: "bearer",
        expires_in: 900,
        user: userFixture,
      })
      .mockResolvedValueOnce({
        access_token: "tok-refreshed",
        token_type: "bearer",
        expires_in: 900,
        user: userFixture,
      });

    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(new Response(null, { status: 401 }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal("fetch", fetchMock);

    const wrapper = ({ children }: { children: ReactNode }) => (
      <AuthProvider>{children}</AuthProvider>
    );
    const { result } = renderHook(() => useAuth(), { wrapper });
    await waitFor(() => expect(result.current.accessToken).toBe("tok-initial"));

    await act(async () => {
      const res = await fetchWithAuth(result.current.accessToken, "/api/companies");
      expect(res.status).toBe(200);
    });

    await waitFor(() => expect(result.current.accessToken).toBe("tok-refreshed"));
    expect(apiRefresh).toHaveBeenCalledTimes(2);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const retryHeaders = new Headers(fetchMock.mock.calls[1]?.[1]?.headers);
    expect(retryHeaders.get("Authorization")).toBe("Bearer tok-refreshed");
  });
});
