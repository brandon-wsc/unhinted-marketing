import { API_BASE } from "@/lib/api-base";
import { STANDARD_FETCH_TIMEOUT_MS } from "@/lib/fetch-timeout";

export type InstanceMeta = {
  web_base_url?: string;
};

/** GET /api/meta — public instance meta; missing/unreachable → null. */
export async function fetchInstanceMeta(): Promise<InstanceMeta | null> {
  const res = await fetch(`${API_BASE}/meta`, {
    signal: AbortSignal.timeout(STANDARD_FETCH_TIMEOUT_MS),
  });
  return res.ok ? res.json() : null;
}
