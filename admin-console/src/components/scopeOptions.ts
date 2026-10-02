/**
 * The scope picker's contents: platform first, then each brand, then users.
 *
 * Every page that edits a layered object used to build its own `<Select>`, and most
 * of them keyed a user by email. Two users of different brands may share an email,
 * so the API now refuses an email it cannot resolve to one user (409). The value of
 * a user option is therefore always the Cognito sub; the email is only the label,
 * with the user's brand beside it so two same-email users can be told apart.
 *
 * No imports, so `node --test` can load it.
 */

const PLATFORM = '__global__';

export interface ScopeBrand {
  id: string;
  displayName?: string;
  /** `__brand_<id>__`. */
  scope: string;
}

export interface ScopeUser {
  sub: string;
  email?: string;
  username?: string;
  /** The user's bound brand id; "" or absent when unbound. */
  brand?: string;
}

export interface ScopeOption {
  value: string;
  label: string;
  /** Shown to the right of the label: the user's brand, or "brand" on a brand row. */
  labelTag?: string;
}

export interface ScopeLabels {
  platform: string;
  /** `Brand: AWS-A` — receives the brand's display name. */
  brand: (displayName: string) => string;
}

export function userLabel(u: ScopeUser): string {
  return u.email || u.username || u.sub;
}

function brandName(brands: ScopeBrand[], id: string | undefined): string {
  if (!id) return '';
  return brands.find((b) => b.id === id)?.displayName || id;
}

/** Options in layer order: platform, brands, users.
 *
 *  `userKeys`, when given, lists the user scopes to offer (the Skills page offers the
 *  keys that have rows); otherwise every user is offered, keyed by sub. A key with no
 *  matching user is still offered under its raw value: it is a row that exists, and
 *  hiding it would hide data from the admin who came to clean it up.
 *
 *  `allowedBrands`, when given, is a brand administrator's brands (auth/roles.ts):
 *  the platform scope is never offered, only those brands are, and only users bound
 *  to one of them, so a raw key whose user is unknown is left out too (its brand
 *  cannot be told). The server refuses anything else; this keeps the picker from
 *  offering what it would refuse. */
export function buildScopeOptions(opts: {
  labels: ScopeLabels;
  brands: ScopeBrand[];
  users: ScopeUser[];
  includePlatform?: boolean;
  includeBrands?: boolean;
  userKeys?: string[];
  allowedBrands?: string[];
}): ScopeOption[] {
  const { labels, users, includeBrands = true, userKeys, allowedBrands } = opts;
  const includePlatform = (opts.includePlatform ?? true) && !allowedBrands;
  const brands = allowedBrands ? opts.brands.filter((b) => allowedBrands.includes(b.id)) : opts.brands;
  const out: ScopeOption[] = [];
  if (includePlatform) out.push({ value: PLATFORM, label: labels.platform });
  if (includeBrands) {
    for (const b of brands) {
      out.push({ value: b.scope, label: labels.brand(b.displayName || b.id) });
    }
  }
  const keys = userKeys
    ? userKeys.filter((k) => k && k !== PLATFORM && !k.startsWith('__'))
    : users.map((u) => u.sub).filter(Boolean);
  const seen = new Set<string>();
  const userOptions: ScopeOption[] = [];
  for (const key of keys) {
    if (seen.has(key)) continue;
    seen.add(key);
    const u = users.find((x) => x.sub === key || x.email === key || x.username === key);
    if (allowedBrands && !(u?.brand && allowedBrands.includes(u.brand))) continue;
    const tag = brandName(brands, u?.brand);
    userOptions.push(u
      ? { value: key, label: userLabel(u), ...(tag ? { labelTag: tag } : {}) }
      : { value: key, label: key });
  }
  userOptions.sort((a, b) => a.label.localeCompare(b.label) || (a.labelTag || '').localeCompare(b.labelTag || ''));
  return [...out, ...userOptions];
}

/** A scope key in words, for success messages and headers. */
export function scopeLabel(key: string, labels: ScopeLabels, brands: ScopeBrand[], users: ScopeUser[]): string {
  if (key === PLATFORM) return labels.platform;
  const brand = brands.find((b) => b.scope === key);
  if (brand) return labels.brand(brand.displayName || brand.id);
  const u = users.find((x) => x.sub === key || x.email === key || x.username === key);
  if (!u) return key;
  const tag = brandName(brands, u.brand);
  return tag ? `${userLabel(u)} (${tag})` : userLabel(u);
}
