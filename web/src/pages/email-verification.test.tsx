import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { MemoryRouter, Route, Routes, useNavigate } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { RegisterPage } from "@/pages/register";
import { VerifyEmailPage } from "@/pages/verify-email";

const { registerMock, verifyEmailMock, apiResendVerification } = vi.hoisted(() => ({
  registerMock: vi.fn(),
  verifyEmailMock: vi.fn(),
  apiResendVerification: vi.fn(),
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
    register: registerMock,
    verifyEmail: verifyEmailMock,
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

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return { ...actual, apiResendVerification };
});

function ReplacementTokenLink() {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate("/verify-email/replacement-token")}>
      open replacement link
    </button>
  );
}

describe("email verification frontend", () => {
  beforeEach(() => {
    sessionStorage.clear();
    registerMock.mockReset();
    verifyEmailMock.mockReset();
    apiResendVerification.mockReset();
    apiResendVerification.mockResolvedValue(undefined);
  });

  it("replaces the register form with the pending inbox state and stores next", async () => {
    registerMock.mockResolvedValue({ status: "pending_verification", email: "ada@example.com" });
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={["/register?next=%2Fsessions%2Fabc"]}>
        <Routes>
          <Route path="/register" element={<RegisterPage />} />
        </Routes>
      </MemoryRouter>,
    );

    await user.type(screen.getByLabelText("auth.register.displayName"), "Ada");
    await user.type(screen.getByLabelText("common.email"), "ada@example.com");
    await user.type(screen.getByLabelText("auth.register.passwordHint"), "password123");
    await user.type(screen.getByLabelText("auth.register.confirmPassword"), "password123");
    await user.click(screen.getByRole("button", { name: "auth.register.submit" }));

    expect(await screen.findByText("auth.register.pendingBody")).toBeInTheDocument();
    expect(screen.queryByLabelText("common.email")).not.toBeInTheDocument();
    expect(sessionStorage.getItem("unhinted.postVerificationNext")).toBe("/sessions/abc");

    await user.click(screen.getByRole("button", { name: "auth.register.resend" }));
    await waitFor(() =>
      expect(apiResendVerification).toHaveBeenCalledWith({ email: "ada@example.com" }),
    );
  });

  it("does not store post-verification next when register returns a session", async () => {
    registerMock.mockResolvedValue({ access_token: "access", user: { id: "u" } });
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={["/register?next=%2Fsessions%2Fabc"]}>
        <Routes>
          <Route path="/register" element={<RegisterPage />} />
          <Route path="/sessions/:id" element={<div>session-target</div>} />
        </Routes>
      </MemoryRouter>,
    );

    await user.type(screen.getByLabelText("auth.register.displayName"), "Ada");
    await user.type(screen.getByLabelText("common.email"), "ada@example.com");
    await user.type(screen.getByLabelText("auth.register.passwordHint"), "password123");
    await user.type(screen.getByLabelText("auth.register.confirmPassword"), "password123");
    await user.click(screen.getByRole("button", { name: "auth.register.submit" }));

    expect(await screen.findByText("session-target")).toBeInTheDocument();
    expect(sessionStorage.getItem("unhinted.postVerificationNext")).toBeNull();
  });

  it("verifies once and follows the safe query next path", async () => {
    verifyEmailMock.mockResolvedValue({ access_token: "access", user: { id: "u" } });
    render(
      <MemoryRouter initialEntries={["/verify-email/raw-token?next=%2Finvite%2Fabc"]}>
        <Routes>
          <Route path="/verify-email/:token" element={<VerifyEmailPage />} />
          <Route path="/invite/:token" element={<div>invite-target</div>} />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByText("invite-target")).toBeInTheDocument();
    expect(verifyEmailMock).toHaveBeenCalledTimes(1);
    expect(verifyEmailMock).toHaveBeenCalledWith("raw-token");
  });

  it("shows the expired state and resends by token", async () => {
    verifyEmailMock.mockRejectedValue(new Error("verification_token_expired"));
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={["/verify-email/expired-token"]}>
        <Routes>
          <Route path="/verify-email/:token" element={<VerifyEmailPage />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByText("auth.verifyEmail.expiredTitle")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "auth.verifyEmail.resend" }));
    await waitFor(() =>
      expect(apiResendVerification).toHaveBeenCalledWith({ token: "expired-token" }),
    );
    expect(await screen.findByText("auth.verifyEmail.resentTitle")).toBeInTheDocument();
  });

  it("verifies a replacement token when the route param changes", async () => {
    verifyEmailMock
      .mockRejectedValueOnce(new Error("verification_token_expired"))
      .mockResolvedValueOnce({ status: "already_verified" });
    const user = userEvent.setup();
    render(
      <MemoryRouter initialEntries={["/verify-email/expired-token"]}>
        <ReplacementTokenLink />
        <Routes>
          <Route path="/verify-email/:token" element={<VerifyEmailPage />} />
        </Routes>
      </MemoryRouter>,
    );

    expect(await screen.findByText("auth.verifyEmail.expiredTitle")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "open replacement link" }));

    expect(await screen.findByText("auth.verifyEmail.alreadyTitle")).toBeInTheDocument();
    expect(verifyEmailMock).toHaveBeenNthCalledWith(1, "expired-token");
    expect(verifyEmailMock).toHaveBeenNthCalledWith(2, "replacement-token");
  });

  it("shows invalid and already-verified states", async () => {
    verifyEmailMock.mockRejectedValueOnce(new Error("verification_token_invalid"));
    const invalid = render(
      <MemoryRouter initialEntries={["/verify-email/bad-token"]}>
        <Routes>
          <Route path="/verify-email/:token" element={<VerifyEmailPage />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText("auth.verifyEmail.invalidTitle")).toBeInTheDocument();
    invalid.unmount();

    verifyEmailMock.mockResolvedValueOnce({ status: "already_verified" });
    render(
      <MemoryRouter initialEntries={["/verify-email/replayed-token"]}>
        <Routes>
          <Route path="/verify-email/:token" element={<VerifyEmailPage />} />
        </Routes>
      </MemoryRouter>,
    );
    expect(await screen.findByText("auth.verifyEmail.alreadyTitle")).toBeInTheDocument();
  });
});
