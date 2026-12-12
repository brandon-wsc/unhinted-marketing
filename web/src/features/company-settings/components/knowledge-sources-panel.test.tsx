import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { KnowledgeSourcesPanel } from "./knowledge-sources-panel";

const mocks = vi.hoisted(() => ({
  listGrants: vi.fn(),
  listSources: vi.fn(),
  discover: vi.fn(),
  create: vi.fn(),
  update: vi.fn(),
  reapprove: vi.fn(),
  remove: vi.fn(),
  startOAuth: vi.fn(),
  deleteGrant: vi.fn(),
}));

vi.mock("@/context/auth-context", () => ({
  useAuth: () => ({ accessToken: "tok-test" }),
}));

vi.mock("@/features/company-settings/api", () => ({
  apiListKnowledgeGrants: mocks.listGrants,
  apiListKnowledgeSources: mocks.listSources,
  apiDiscoverKnowledgeSource: mocks.discover,
  apiCreateKnowledgeSource: mocks.create,
  apiUpdateKnowledgeSource: mocks.update,
  apiReapproveKnowledgeSourceTools: mocks.reapprove,
  apiDeleteKnowledgeSource: mocks.remove,
  apiStartKnowledgeOAuth: mocks.startOAuth,
  apiDeleteKnowledgeGrant: mocks.deleteGrant,
}));

describe("KnowledgeSourcesPanel", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.listGrants.mockResolvedValue({
      items: [
        {
          source_id: "src-1",
          source_slug: "acme-kb",
          source_name: "Acme KB",
          auth_mode: "user_oauth",
          status: "auth_required",
          expires_at: null,
          scopes: null,
        },
      ],
    });
    mocks.listSources.mockResolvedValue({
      items: [
        {
          id: "src-1",
          company_id: "co-1",
          slug: "acme-kb",
          name: "Acme KB",
          endpoint_url: "https://kb.acme.example/mcp",
          transport: "streamable_http",
          usage_hint: "Store promos",
          auth_mode: "user_oauth",
          oauth_metadata: null,
          has_oauth_client_secret: false,
          has_shared_token: false,
          shared_token_last4: null,
          status: "needs_reapproval",
          tools: [
            {
              id: "t-1",
              tool_name: "search_docs",
              pinned_schema_hash: "a".repeat(64),
              pinned_input_schema: {},
              pinned_output_schema: null,
              enabled: true,
              status: "drift_suspended",
              approved_at: "2026-01-01T00:00:00Z",
            },
          ],
          created_at: "2026-01-01T00:00:00Z",
          updated_at: "2026-01-01T00:00:00Z",
        },
      ],
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("renders member grants without admin management when canEdit is false", async () => {
    render(<KnowledgeSourcesPanel companyId="co-1" canEdit={false} connectedSlug="acme-kb" />);

    await waitFor(() => {
      expect(screen.getByText("Acme KB")).toBeInTheDocument();
    });
    expect(mocks.listSources).not.toHaveBeenCalled();
    expect(screen.queryByText("https://kb.acme.example/mcp")).not.toBeInTheDocument();
  });

  it("renders drifted tools and triggers re-approval in admin view", async () => {
    mocks.reapprove.mockResolvedValue({});
    render(<KnowledgeSourcesPanel companyId="co-1" canEdit />);

    await waitFor(() => {
      expect(screen.getByText("https://kb.acme.example/mcp")).toBeInTheDocument();
    });
    const reapproveBtn = screen.getByRole("button", {
      name: "settings.knowledgeSources.admin.reapprove",
    });
    fireEvent.click(reapproveBtn);

    await waitFor(() => {
      expect(mocks.reapprove).toHaveBeenCalledWith("tok-test", "co-1", "src-1", {
        tool_names: ["search_docs"],
      });
    });
  });
});
