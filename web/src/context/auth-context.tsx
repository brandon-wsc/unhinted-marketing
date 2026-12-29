import {
  createContext,
  type ReactNode,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useState,
} from "react";
import { useAsyncData } from "@/hooks/use-async-data";
import {
  apiLogin,
  apiLogout,
  apiRefresh,
  apiRegister,
  apiVerifyEmail,
  isTokenResponse,
  type RegisterResponse,
  type TokenResponse,
  type User,
  type VerifyEmailResponse,
} from "@/lib/api";
import { API_BASE } from "@/lib/api-base";
import { API_FETCH_TIMEOUT_MS, withTimeoutSignal } from "@/lib/fetch-timeout";
import { parseApiErrorResponse } from "@/lib/parse-api-error";
import { rememberFromAuthUser } from "@/lib/remembered-user";

type AuthContextValue = {
  user: User | null;
  accessToken: string | null;
  loading: boolean;
  login: (email: string, password: string) => Promise<void>;
  register: (input: {
    email: string;
    password: string;
    display_name: string;
    organization_name?: string;
    invite_token?: string;
  }) => Promise<RegisterResponse>;
  verifyEmail: (token: string) => Promise<VerifyEmailResponse>;
  logout: () => Promise<void>;
  refreshAccessToken: () => Promise<string | null>;
  updateDisplayName: (displayName: string) => Promise<void>;
};

const AuthContext = createContext<AuthContextValue | null>(null);

let onTokenRefreshed: ((data: TokenResponse) => void) | null = null;

function applySession(
  setAccessToken: (t: string | null) => void,
  setUser: (u: User | null) => void,
  data: TokenResponse,
) {
  setAccessToken(data.access_token);
  setUser(data.user);
  rememberFromAuthUser(data.user);
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [accessToken, setAccessToken] = useState<string | null>(null);

  useEffect(() => {
    const syncRefreshed = (data: TokenResponse) => {
      applySession(setAccessToken, setUser, data);
    };
    onTokenRefreshed = syncRefreshed;
    return () => {
      if (onTokenRefreshed === syncRefreshed) {
        onTokenRefreshed = null;
      }
    };
  }, []);

  const { loading } = useAsyncData(
    apiRefresh,
    (data) => applySession(setAccessToken, setUser, data),
    [],
    {
      onError: () => {
        setAccessToken(null);
        setUser(null);
      },
    },
  );

  const login = useCallback(async (email: string, password: string) => {
    const data = await apiLogin({ email, password });
    applySession(setAccessToken, setUser, data);
  }, []);

  const register = useCallback(
    async (input: {
      email: string;
      password: string;
      display_name: string;
      organization_name?: string;
      invite_token?: string;
    }) => {
      const data = await apiRegister(input);
      if (isTokenResponse(data)) {
        applySession(setAccessToken, setUser, data);
      }
      return data;
    },
    [],
  );

  const verifyEmail = useCallback(async (token: string) => {
    const data = await apiVerifyEmail(token);
    if (isTokenResponse(data)) {
      applySession(setAccessToken, setUser, data);
    }
    return data;
  }, []);

  const logout = useCallback(async () => {
    await apiLogout();
    setAccessToken(null);
    setUser(null);
  }, []);

  const updateDisplayName = useCallback(
    async (displayName: string) => {
      const res = await fetchWithAuth(accessToken, `${API_BASE}/auth/me`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ display_name: displayName }),
      });
      if (!res.ok) throw new Error(await parseApiErrorResponse(res));
      const updated = (await res.json()) as User;
      setUser(updated);
      rememberFromAuthUser(updated);
    },
    [accessToken],
  );

  const refreshAccessToken = useCallback(async (): Promise<string | null> => {
    try {
      const data = await apiRefresh();
      applySession(setAccessToken, setUser, data);
      return data.access_token;
    } catch {
      return null;
    }
  }, []);

  const value = useMemo(
    () => ({
      user,
      accessToken,
      loading,
      login,
      register,
      verifyEmail,
      logout,
      refreshAccessToken,
      updateDisplayName,
    }),
    [
      user,
      accessToken,
      loading,
      login,
      register,
      verifyEmail,
      logout,
      refreshAccessToken,
      updateDisplayName,
    ],
  );

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within AuthProvider");
  return ctx;
}

export async function fetchWithAuth(
  accessToken: string | null,
  input: RequestInfo,
  init?: RequestInit,
): Promise<Response> {
  const headers = new Headers(init?.headers);
  if (accessToken) headers.set("Authorization", `Bearer ${accessToken}`);
  const res = await fetch(input, {
    ...init,
    headers,
    credentials: "include",
    signal: withTimeoutSignal(init?.signal, API_FETCH_TIMEOUT_MS),
  });
  if (res.status === 401 && accessToken) {
    try {
      const refreshed = await apiRefresh();
      onTokenRefreshed?.(refreshed);
      headers.set("Authorization", `Bearer ${refreshed.access_token}`);
      return fetch(input, {
        ...init,
        headers,
        credentials: "include",
        signal: withTimeoutSignal(init?.signal, API_FETCH_TIMEOUT_MS),
      });
    } catch {
      return res;
    }
  }
  return res;
}
