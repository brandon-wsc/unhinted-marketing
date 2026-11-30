import { render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { LoginPage } from "@/pages/login";
import { RegisterPage } from "@/pages/register";

const { apiGetInvitePreview } = vi.hoisted(() => ({
  apiGetInvitePreview: vi.fn(),
}));

vi.mock("react-i18next", () => ({
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

vi.mock("@/components/auth-layout", () => ({
  AuthLayout: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));

vi.mock("@/context/auth-context", () => ({
  useAuth: () => ({
    user: null,
    loading: false,
    login: vi.fn(),
    register: vi.fn(),
  }),
}));

vi.mock("@/context/setup-context", () => ({
  useSetup: () => ({
    status: { setup_required: false },
    loading: false,
    deploymentMode: "cloud",
    refresh: vi.fn(),
  }),
}));

vi.mock("@/context/toast-context", () => ({
  useToast: () => ({ showError: vi.fn() }),
}));

vi.mock("@/features/company-settings/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/features/company-settings/api")>();
  return { ...actual, apiGetInvitePreview };
});

describe("login/register invite flow", () => {
  beforeEach(() => {
    apiGetInvitePreview.mockReset();
    apiGetInvitePreview.mockResolvedValue({
      email: "a***@example.com",
      company_name: "Test Co",
    });
  });

  it("login email stays editable and is never prefilled from the preview", async () => {
    render(
      <MemoryRouter initialEntries={["/login?next=%2Finvite%2Ftok-1"]}>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
        </Routes>
      </MemoryRouter>,
    );
    const email = await screen.findByLabelText("common.email");
    await waitFor(() => expect(email).not.toHaveAttribute("readOnly"));
    expect(email).toHaveValue("");
    expect(screen.queryByDisplayValue("ada@example.com")).not.toBeInTheDocument();
  });

  it("register email stays editable while company name stays hidden", async () => {
    render(
      <MemoryRouter initialEntries={["/register?next=%2Finvite%2Ftok-1"]}>
        <Routes>
          <Route path="/register" element={<RegisterPage />} />
        </Routes>
      </MemoryRouter>,
    );
    const email = await screen.findByLabelText("common.email");
    await waitFor(() => expect(email).not.toHaveAttribute("readOnly"));
    expect(email).toHaveValue("");
    expect(screen.queryByDisplayValue("ada@example.com")).not.toBeInTheDocument();
    expect(screen.queryByLabelText("auth.register.organizationName")).not.toBeInTheDocument();
  });

  it("holds login submit until invite preview resolves", async () => {
    apiGetInvitePreview.mockReturnValue(new Promise(() => undefined));
    render(
      <MemoryRouter initialEntries={["/login?next=%2Finvite%2Ftok-1"]}>
        <Routes>
          <Route path="/login" element={<LoginPage />} />
        </Routes>
      </MemoryRouter>,
    );
    const email = screen.getByLabelText("common.email");
    expect(email).toHaveAttribute("readOnly");
    expect(screen.getByRole("button", { name: "auth.login.submit" })).toBeDisabled();
  });

  it("holds register submit until invite preview resolves", async () => {
    apiGetInvitePreview.mockReturnValue(new Promise(() => undefined));
    render(
      <MemoryRouter initialEntries={["/register?next=%2Finvite%2Ftok-1"]}>
        <Routes>
          <Route path="/register" element={<RegisterPage />} />
        </Routes>
      </MemoryRouter>,
    );
    const email = screen.getByLabelText("common.email");
    expect(email).toHaveAttribute("readOnly");
    expect(screen.getByRole("button", { name: "auth.register.submit" })).toBeDisabled();
    expect(screen.queryByLabelText("auth.register.organizationName")).not.toBeInTheDocument();
  });
});
