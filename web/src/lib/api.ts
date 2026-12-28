import { API_BASE } from "@/lib/api-base";
import { apiJson } from "@/lib/api-fetch";
import { STANDARD_FETCH_TIMEOUT_MS } from "@/lib/fetch-timeout";
import { parseApiErrorResponse } from "@/lib/parse-api-error";

export type Organization = {
  id: string;
  name: string;
  slug: string;
  role: string;
};

export type User = {
  id: string;
  email: string;
  display_name: string;
  is_active: boolean;
  platform_level: number;
  created_at: string;
  organizations: Organization[];
};

export type TokenResponse = {
  access_token: string;
  token_type: string;
  expires_in: number;
  user: User;
};

export type RegisterPendingResponse = {
  status: "pending_verification";
  email: string;
};

export type RegisterResponse = TokenResponse | RegisterPendingResponse;

export type AlreadyVerifiedResponse = {
  status: "already_verified";
};

export type VerifyEmailResponse = TokenResponse | AlreadyVerifiedResponse;

export function isTokenResponse(
  data: RegisterResponse | VerifyEmailResponse,
): data is TokenResponse {
  return "access_token" in data;
}

export async function apiRegister(input: {
  email: string;
  password: string;
  display_name: string;
  organization_name?: string;
  invite_token?: string;
}): Promise<RegisterResponse> {
  const res = await fetch(`${API_BASE}/auth/register`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify(input),
    signal: AbortSignal.timeout(STANDARD_FETCH_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(await parseApiErrorResponse(res));
  return res.json();
}

export async function apiLogin(input: { email: string; password: string }): Promise<TokenResponse> {
  const res = await fetch(`${API_BASE}/auth/login`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify(input),
    signal: AbortSignal.timeout(STANDARD_FETCH_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(await parseApiErrorResponse(res));
  return res.json();
}

export async function apiVerifyEmail(token: string): Promise<VerifyEmailResponse> {
  const res = await fetch(`${API_BASE}/auth/verify-email`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify({ token }),
    signal: AbortSignal.timeout(STANDARD_FETCH_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(await parseApiErrorResponse(res));
  return res.json();
}

export async function apiResendVerification(
  input: { email: string; token?: never } | { token: string; email?: never },
): Promise<void> {
  const res = await fetch(`${API_BASE}/auth/verify-email/resend`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    credentials: "include",
    body: JSON.stringify(input),
    signal: AbortSignal.timeout(STANDARD_FETCH_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(await parseApiErrorResponse(res));
}

let refreshInflight: Promise<TokenResponse> | null = null;

export function apiRefresh(): Promise<TokenResponse> {
  // Refresh tokens are single-use — the backend revokes each on use, so
  // concurrent refreshes race (e.g. a panel firing parallel calls that all
  // 401 on a stale access token): the loser's token is already revoked and
  // the user sees a spurious "Invalid or expired token". Share one flight.
  refreshInflight ??= doRefresh().finally(() => {
    refreshInflight = null;
  });
  return refreshInflight;
}

async function doRefresh(): Promise<TokenResponse> {
  const res = await fetch(`${API_BASE}/auth/refresh`, {
    method: "POST",
    credentials: "include",
    signal: AbortSignal.timeout(STANDARD_FETCH_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(await parseApiErrorResponse(res));
  return res.json();
}

export async function apiLogout(): Promise<void> {
  await fetch(`${API_BASE}/auth/logout`, {
    method: "POST",
    credentials: "include",
    signal: AbortSignal.timeout(STANDARD_FETCH_TIMEOUT_MS),
  });
}

export async function apiMe(accessToken: string): Promise<User> {
  const res = await fetch(`${API_BASE}/auth/me`, {
    headers: { Authorization: `Bearer ${accessToken}` },
    credentials: "include",
    signal: AbortSignal.timeout(STANDARD_FETCH_TIMEOUT_MS),
  });
  if (!res.ok) throw new Error(await parseApiErrorResponse(res));
  return res.json();
}

/** ADR 0055 step 1 — prove the current password before unlocking step 2. */
export async function apiVerifyPassword(
  accessToken: string | null,
  password: string,
): Promise<void> {
  await apiJson(accessToken, `${API_BASE}/auth/me/verify-password`, {
    method: "POST",
    json: { password },
  });
}

/** ADR 0055 step 2 — the server re-checks current_password before saving. */
export async function apiChangePassword(
  accessToken: string | null,
  input: { current_password: string; new_password: string },
): Promise<void> {
  await apiJson(accessToken, `${API_BASE}/auth/me/password`, {
    method: "POST",
    json: input,
  });
}
