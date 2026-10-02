/**
 * Which brand this page signs in as.
 *
 * Several demo brands share the one platform user pool but sign in through
 * their own app client: a `password` brand uses the email/password form, an
 * `oidc` brand goes through Cognito managed login federated to its own IdP.
 * The backend tells brands apart from the verified token, so the brand is only
 * ever used here to pick the app client and the login screen.
 *
 * Dependency-free so `node --test` can load it.
 */

export type BrandLogin = 'password' | 'oidc';

export interface Brand {
  id: string;
  displayName: string;
  /** App client of the platform user pool this brand signs in through. */
  clientId: string;
  login: BrandLogin;
  /** Identity provider name in the platform pool (oidc brands). */
  idpName?: string;
  /** Accent colour, `#rgb` / `#rrggbb` / `#rrggbbaa` only. */
  color?: string;
  /**
   * The catalog devices this brand sells, as the device Lambdas serve them
   * (scripts/setup-brands.py publishes it). Absent: the whole catalog. `[]`: none.
   */
  deviceIds?: string[];
}

export const BRAND_STORAGE_KEY = 'smarthome.brand';
export const BRAND_QUERY_PARAM = 'brand';

/** The brand today's single-client deployment signs in as. */
export const DEFAULT_BRAND_ID = 'aws-a';
const DEFAULT_BRAND_NAME = 'AWS-A';

// Only hex: the colour lands in inline styles and an SVG data URL.
const HEX_COLOR = /^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$/;

function text(value: unknown): string {
  return typeof value === 'string' ? value.trim() : '';
}

/**
 * The usable brands from `window.__CONFIG__.brands`. An entry without an id or
 * a client id, or with a login mode this app does not know, is dropped. When
 * nothing usable is left, the single password brand on `fallbackClientId` is
 * returned, so a deployment that predates brands keeps working unchanged.
 */
export function normalizeBrands(raw: unknown, fallbackClientId: string): Brand[] {
  const out: Brand[] = [];
  const seen = new Set<string>();
  for (const item of Array.isArray(raw) ? raw : []) {
    if (!item || typeof item !== 'object') continue;
    const r = item as Record<string, unknown>;
    const id = text(r.id);
    const clientId = text(r.clientId);
    if (!id || !clientId || seen.has(id)) continue;
    if (r.login !== undefined && r.login !== 'password' && r.login !== 'oidc') continue;
    const brand: Brand = {
      id,
      displayName: text(r.displayName) || id,
      clientId,
      login: r.login === 'oidc' ? 'oidc' : 'password',
    };
    const idpName = text(r.idpName);
    if (idpName) brand.idpName = idpName;
    const color = text(r.color);
    if (HEX_COLOR.test(color)) brand.color = color;
    // Present but not a list reads as "none", not "all": the device Lambdas refuse
    // every device for a brand whose list is malformed, so rendering the whole
    // catalog would show controls the agent can neither see nor command.
    if (r.deviceIds !== undefined && r.deviceIds !== null) {
      brand.deviceIds = Array.isArray(r.deviceIds)
        ? r.deviceIds.filter((d): d is string => typeof d === 'string' && d !== '')
        : [];
    }
    seen.add(id);
    out.push(brand);
  }
  if (out.length === 0) {
    out.push({
      id: DEFAULT_BRAND_ID,
      displayName: DEFAULT_BRAND_NAME,
      clientId: fallbackClientId,
      login: 'password',
    });
  }
  return out;
}

/**
 * Picks the brand for this page load. `?brand=<id>` wins and is returned as
 * `persist` so the caller stores it; without it the stored id is used; without
 * that, the first brand. An id that names no brand selects the first brand and
 * is never persisted, so a mistyped link cannot overwrite a good stored choice.
 */
export function resolveBrand(
  list: Brand[],
  search: string,
  stored: string | null,
): { brand: Brand; persist: string | null } {
  const find = (id: string | null) => (id ? list.find((b) => b.id === id) : undefined);
  const requested = new URLSearchParams(search).get(BRAND_QUERY_PARAM);
  if (requested) {
    const hit = find(requested);
    return hit ? { brand: hit, persist: hit.id } : { brand: list[0], persist: null };
  }
  return { brand: find(stored) ?? list[0], persist: null };
}

/**
 * The text to show for a failed sign-in. A Lambda trigger's refusal reaches the
 * browser wrapped by Cognito as `PreAuthentication failed with error <msg>.`,
 * and `<msg>` already ends in a period — so the sign-in page used to show the
 * trigger's name and a double period (seen 2026-10-02 on the cross-brand
 * refusal). Only the trigger's own message is shown; any other error is kept.
 */
export function signInErrorText(message: string | undefined, fallback: string): string {
  const raw = (message || '').trim();
  const wrapped = /^\w+ failed with error (.+?)\.?$/s.exec(raw);
  return (wrapped ? wrapped[1].trim() : raw) || fallback;
}
