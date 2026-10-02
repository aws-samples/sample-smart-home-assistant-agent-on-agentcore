import { getIdToken } from '../auth/CognitoAuth';
import { getConfig } from '../config';

export type EntryEnvironmentMode = 'default' | 'ab-bundles' | 'ab-targets';

interface CacheEntry {
  mode: EntryEnvironmentMode;
  fetchedAt: number;
}

const TTL_MS = 60_000;
const cache = new Map<string, CacheEntry>();

function adminApiBase(): string {
  const url = getConfig().adminApiUrl;
  return url.endsWith('/') ? url.slice(0, -1) : url;
}

// The caller's OWN mode. The server keys it by the verified `sub` in the token
// and takes no user id from us: the old admin route took an email, which users of
// different brands can share, and answered 403 to every non-admin anyway.
async function fetchMode(): Promise<EntryEnvironmentMode> {
  const token = await getIdToken();
  const res = await fetch(
    `${adminApiBase()}/sessions?action=tenant-env`,
    { headers: { Authorization: `Bearer ${token}` } },
  );
  if (!res.ok) {
    throw new Error(`tenantEnv fetch failed: ${res.status}`);
  }
  const data = await res.json();
  return (data.mode || 'default') as EntryEnvironmentMode;
}

/** `cacheKey` only partitions the client-side cache (pass the user's sub); the
 *  server decides whose mode it is from the token. */
export async function getTenantMode(cacheKey: string): Promise<EntryEnvironmentMode> {
  const now = Date.now();
  const cached = cache.get(cacheKey);
  if (cached && now - cached.fetchedAt < TTL_MS) {
    return cached.mode;
  }
  try {
    const mode = await fetchMode();
    cache.set(cacheKey, { mode, fetchedAt: now });
    return mode;
  } catch (e) {
    console.warn('tenantEnv fetch failed, falling back to default:', e);
    return 'default';
  }
}

export function clearTenantModeCache(cacheKey?: string) {
  if (cacheKey) cache.delete(cacheKey);
  else cache.clear();
}
