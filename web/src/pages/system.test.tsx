import { render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { SystemPage } from "@/pages/system";

const auth = vi.hoisted(() => ({
  user: null as {
    id: string;
    email: string;
    display_name: string;
    is_active: boolean;
    platform_level: number;
    created_at: string;
    organizations: { id: string; name: string; role: string }[];
  } | null,
  loading: false,
}));

vi.mock("react-i18next", () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

vi.mock("@/components/app-header", () => ({
  AppShell: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));

vi.mock("@/context/auth-context", () => ({
  useAuth: () => ({ user: auth.user, loading: auth.loading }),
}));

vi.mock("@/features/admin/components/llm-call-records", () => ({
  LlmCallRecords: () => <div>llm-panel</div>,
}));
vi.mock("@/features/admin/components/node-steps", () => ({
  NodeStepsPanel: () => <div>steps-panel</div>,
}));
vi.mock("@/features/admin/components/research-panel", () => ({
  ResearchPanel: () => <div>research-panel</div>,
}));
vi.mock("@/features/admin/components/session-trace", () => ({
  SessionTracePanel: () => <div>trace-panel</div>,
}));
vi.mock("@/features/admin/components/instance-panel", () => ({
  InstancePanel: () => <div>instance-panel</div>,
}));
vi.mock("@/features/admin/components/storage-panel", () => ({
  StoragePanel: () => <div>storage-panel</div>,
}));

function renderSystem(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/system" element={<SystemPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

function platformUser(level: number) {
  return {
    id: "u1",
    email: "ada@example.com",
    display_name: "Ada",
    is_active: true,
    platform_level: level,
    created_at: "",
    organizations: [],
  };
}

describe("SystemPage storage tab", () => {
  beforeEach(() => {
    auth.loading = false;
  });

  it("shows the Storage tab and panel to superadmin", () => {
    auth.user = platformUser(9);
    renderSystem("/system?tab=storage");
    expect(screen.getByRole("tab", { name: "admin.tabs.storage" })).toBeInTheDocument();
    expect(screen.getByText("storage-panel")).toBeInTheDocument();
  });

  it("hides Storage from platform admin and falls back to LLM tab", () => {
    auth.user = platformUser(6);
    renderSystem("/system?tab=storage");
    expect(screen.queryByRole("tab", { name: "admin.tabs.storage" })).not.toBeInTheDocument();
    expect(screen.queryByText("storage-panel")).not.toBeInTheDocument();
    expect(screen.getByText("llm-panel")).toBeInTheDocument();
  });
});
