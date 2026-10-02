/**
 * The Knowledge Base page's scopes: Platform, then each brand, then users (by sub).
 *
 * A knowledge-base document is in one of three scopes (shared/kb_scopes.py): the
 * platform (every caller), a brand (that brand's users), or a user (that user only,
 * owned by their Cognito SUB). The admin API takes a scope as one string,
 * `platform` | `brand:<id>` | `user:<sub>`, and describes one as
 * `{scope, brand?, owner?, ownerEmail?}`. Documents written before scopes knew
 * brands (`__shared__/`, `<email>/`) come back as `{scope: "legacy", prefix}`: no
 * caller retrieves them until scripts/migrate-kb-docs-to-scopes.py moves them.
 *
 * A user option's value is the sub, never the email: two brands can each have a user
 * with the same email, and the API refuses an email it cannot resolve to one user.
 *
 * No imports, so `node --test` can load it.
 */

export const KB_ALL = 'all';
export const KB_PLATFORM = 'platform';
export const KB_LEGACY = 'legacy';

export interface KBScopeDesc {
  scope: string;
  brand?: string;
  owner?: string;
  ownerEmail?: string;
  /** Legacy documents only: the top-level folder they are under. */
  prefix?: string;
}

export interface KBScopeBrand {
  id: string;
  displayName?: string;
}

export interface KBScopeUser {
  sub: string;
  email?: string;
  username?: string;
  brand?: string;
}

export interface KBScopeLabels {
  all: string;
  platform: string;
  brand: (displayName: string) => string;
  legacy: string;
}

export interface KBScopeOption {
  value: string;
  label: string;
  labelTag?: string;
}

/** The wire form of a described scope; `legacy` for every legacy folder. */
export function kbScopeToken(d: KBScopeDesc): string {
  if (d.scope === 'brand' && d.brand) return `brand:${d.brand}`;
  if (d.scope === 'user' && d.owner) return `user:${d.owner}`;
  if (d.scope === KB_PLATFORM) return KB_PLATFORM;
  return KB_LEGACY;
}

/** Whether a document can be uploaded to this token: one real scope, not a view. */
export function isUploadScope(token: string): boolean {
  return token === KB_PLATFORM || /^brand:.+/.test(token) || /^user:.+/.test(token);
}

function brandName(brands: KBScopeBrand[], id: string | undefined): string {
  if (!id) return '';
  return brands.find((b) => b.id === id)?.displayName || id;
}

function userFor(users: KBScopeUser[], sub: string | undefined): KBScopeUser | undefined {
  return sub ? users.find((u) => u.sub === sub) : undefined;
}

/** A described scope in words, for the table's Scope column and messages. */
export function kbScopeLabel(
  d: KBScopeDesc, labels: KBScopeLabels, brands: KBScopeBrand[], users: KBScopeUser[],
): string {
  if (d.scope === KB_PLATFORM) return labels.platform;
  if (d.scope === 'brand') return labels.brand(brandName(brands, d.brand));
  if (d.scope === 'user') {
    const u = userFor(users, d.owner);
    const name = u?.email || u?.username || d.ownerEmail || d.owner || '';
    const tag = brandName(brands, u?.brand);
    return tag ? `${name} (${tag})` : name;
  }
  return d.prefix ? `${labels.legacy}: ${d.prefix}` : labels.legacy;
}

/** The label of a token, for messages: same words as `kbScopeLabel`. */
export function kbTokenLabel(
  token: string, labels: KBScopeLabels, brands: KBScopeBrand[], users: KBScopeUser[],
): string {
  if (token === KB_ALL) return labels.all;
  if (token === KB_LEGACY) return labels.legacy;
  if (token.startsWith('brand:')) return kbScopeLabel({ scope: 'brand', brand: token.slice(6) }, labels, brands, users);
  if (token.startsWith('user:')) return kbScopeLabel({ scope: 'user', owner: token.slice(5) }, labels, brands, users);
  return labels.platform;
}

/** Options in layer order: All, Platform, each brand, each user, then whatever the
 *  bucket holds that neither list knows (a removed brand, a deleted user's sub), then
 *  the legacy view if any legacy document exists. Hiding a scope that holds
 *  documents would hide data from the admin who came to clean it up.
 *
 *  `allowedBrands`, when given, is a brand administrator's brands (auth/roles.ts).
 *  The server serves such an admin only `brand:<own id>` and `user:<user of own
 *  brand>`, so only those are offered: no All, no Platform, no legacy view, and no
 *  scope the lists do not place in one of the admin's brands. */
export function buildKBScopeOptions(opts: {
  labels: KBScopeLabels;
  brands: KBScopeBrand[];
  users: KBScopeUser[];
  present?: KBScopeDesc[];
  allowedBrands?: string[];
}): KBScopeOption[] {
  const { labels, present = [], allowedBrands } = opts;
  const brands = allowedBrands ? opts.brands.filter((b) => allowedBrands.includes(b.id)) : opts.brands;
  const users = allowedBrands
    ? opts.users.filter((u) => !!u.brand && allowedBrands.includes(u.brand))
    : opts.users;
  const out: KBScopeOption[] = allowedBrands ? [] : [
    { value: KB_ALL, label: labels.all },
    { value: KB_PLATFORM, label: labels.platform },
  ];
  for (const b of brands) out.push({ value: `brand:${b.id}`, label: labels.brand(b.displayName || b.id) });
  const userOptions: KBScopeOption[] = [];
  for (const u of users) {
    if (!u.sub) continue;
    const tag = brandName(brands, u.brand);
    userOptions.push({ value: `user:${u.sub}`, label: u.email || u.username || u.sub, ...(tag ? { labelTag: tag } : {}) });
  }
  userOptions.sort((a, b) => a.label.localeCompare(b.label) || (a.labelTag || '').localeCompare(b.labelTag || ''));
  out.push(...userOptions);
  const seen = new Set(out.map((o) => o.value));
  // A brand admin is offered only what the lists above place in their brands.
  if (allowedBrands) return out;
  let legacy = false;
  for (const d of present) {
    const token = kbScopeToken(d);
    if (token === KB_LEGACY) { legacy = true; continue; }
    if (seen.has(token)) continue;
    seen.add(token);
    out.push({ value: token, label: kbScopeLabel(d, labels, brands, users) });
  }
  if (legacy) out.push({ value: KB_LEGACY, label: labels.legacy });
  return out;
}

/** {token: document count} from the status `scopes`; legacy folders are summed. */
export function kbScopeCounts(present: (KBScopeDesc & { documentCount?: number })[]): Record<string, number> {
  const counts: Record<string, number> = {};
  for (const d of present) {
    const token = kbScopeToken(d);
    counts[token] = (counts[token] || 0) + (d.documentCount || 0);
  }
  return counts;
}
