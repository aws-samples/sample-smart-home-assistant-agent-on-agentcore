/**
 * Who the signed-in caller is, as the console shows it: a platform administrator, a
 * brand administrator of some brands, or neither.
 *
 * Read from the idToken's `cognito:groups` claim, the same claim the admin API's
 * authorizer hands `check_admin` and the brand-admin route allowlist
 * (cdk/lambda/admin-api/admin_roles.py). DISPLAY ONLY: the server enforces every
 * route, so a role this file gets wrong costs a page the server then refuses, never
 * access the server would not grant.
 *
 *   platform   member of `admin`, matched exactly. Wins when also a brand admin.
 *   brand      member of one or more `brand-admin-<id>` groups.
 *   none       anyone else: the console shows its access-denied page.
 *
 * Whether `<id>` names an ACTIVE brand is the server's call (it drops the rest); the
 * console only checks the id's shape, and the Brands list it gets back from
 * GET /brands is already narrowed to the caller's brands.
 *
 * No imports, so `node --test` can load it.
 */

export const PLATFORM_ADMIN_GROUP = 'admin';
export const BRAND_ADMIN_GROUP_PREFIX = 'brand-admin-';
const PLATFORM_SCOPE = '__global__';

// The brand registry's id shape (shared/config_layers.py `_BRAND_ID`).
const BRAND_ID = /^[a-z0-9][a-z0-9-]{0,31}$/;

export type RoleKind = 'platform' | 'brand' | 'none';

export interface AdminRole {
  kind: RoleKind;
  /** The brands a brand admin administers, sorted. Always [] for the other kinds. */
  brands: string[];
}

export const NO_ROLE: AdminRole = { kind: 'none', brands: [] };
export const PLATFORM_ROLE: AdminRole = { kind: 'platform', brands: [] };

/** `brand-admin-<id>`, or "" for a malformed id. */
export function brandAdminGroup(brandId: string): string {
  const id = (brandId || '').trim();
  return BRAND_ID.test(id) ? `${BRAND_ADMIN_GROUP_PREFIX}${id}` : '';
}

/** The brand a `brand-admin-<id>` group names, or "" when it is not one. */
export function brandOfAdminGroup(group: string): string {
  const g = group || '';
  if (!g.startsWith(BRAND_ADMIN_GROUP_PREFIX)) return '';
  const id = g.slice(BRAND_ADMIN_GROUP_PREFIX.length);
  return BRAND_ID.test(id) ? id : '';
}

/** The `cognito:groups` claim as a list.
 *
 *  The idToken carries a JSON array. API Gateway's authorizer flattens the same claim
 *  into one string (`[admin brand-admin-aws-a]`), so that form is read too: one
 *  function for either source. */
export function claimGroups(claims: unknown): string[] {
  if (!claims || typeof claims !== 'object') return [];
  const raw = (claims as Record<string, unknown>)['cognito:groups'];
  if (Array.isArray(raw)) return raw.filter((g): g is string => typeof g === 'string' && g !== '');
  if (typeof raw === 'string') {
    return raw.replace(/^\[|\]$/g, '').split(/[\s,]+/).filter(Boolean);
  }
  return [];
}

export function roleFromGroups(groups: readonly string[] | null | undefined): AdminRole {
  const list = Array.isArray(groups) ? groups : [];
  if (list.includes(PLATFORM_ADMIN_GROUP)) return PLATFORM_ROLE;
  const brands = [...new Set(list.map(brandOfAdminGroup).filter(Boolean))].sort();
  return brands.length ? { kind: 'brand', brands } : NO_ROLE;
}

export function roleFromClaims(claims: unknown): AdminRole {
  return roleFromGroups(claimGroups(claims));
}

/** Whether the console opens at all: platform and brand admins do. */
export function isConsoleRole(role: AdminRole): boolean {
  return role.kind === 'platform' || role.kind === 'brand';
}

export function isBrandAdmin(role: AdminRole): boolean {
  return role.kind === 'brand';
}

// ---------------------------------------------------------------------------
// Navigation
// ---------------------------------------------------------------------------

/**
 * The tabs a brand administrator is shown: the pages whose routes the server's
 * brand-admin allowlist serves, for that admin's brands. Everything else is a
 * platform decision (registry and integrations, optimization and A/B, guardrails,
 * scenarios, instance types, the agent fleet, observability, evaluations) and is
 * hidden rather than shown and refused.
 *
 * `users` is Tool Policy; `agentPrompts` is Prompt.
 */
export const BRAND_ADMIN_TABS: readonly string[] = [
  'overview',
  'models',
  'skills',
  'agentPrompts',
  'users',
  'subAgentPolicy',
  'brands',
  'memories',
  'knowledgeBase',
  'identity',
  'sessions',
  'supportTickets',
];

export function tabAllowed(role: AdminRole, tab: string): boolean {
  if (role.kind === 'platform') return true;
  if (role.kind === 'brand') return BRAND_ADMIN_TABS.includes(tab);
  return false;
}

/** `tab` when the role may see it, else the overview (which every console role has). */
export function allowedTab<T extends string>(role: AdminRole, tab: T, fallback: T): T {
  return tabAllowed(role, tab) ? tab : fallback;
}

/** The SideNavigation item shape, as far as filtering needs it. */
export interface NavItemLike {
  type: string;
  href?: string;
  items?: readonly NavItemLike[];
}

/** The navigation a role is shown.
 *
 *  An in-console link (`#/<tab>`) stays when the role may see the tab; a section
 *  keeps the links that survive and goes when none do; external links (docs, the
 *  demo apps) stay, they are not console pages. Dividers are kept only between two
 *  surviving items, so hiding a whole group never leaves a double rule. */
export function filterNav<T extends NavItemLike>(items: readonly T[], role: AdminRole): T[] {
  const out: T[] = [];
  for (const item of items) {
    if (item.type === 'link' && item.href && item.href.startsWith('#/')) {
      if (tabAllowed(role, item.href.slice(2))) out.push(item);
      continue;
    }
    if (Array.isArray(item.items)) {
      const kept = filterNav(item.items, role);
      if (kept.length) out.push({ ...item, items: kept });
      continue;
    }
    if (item.type === 'divider') {
      if (out.length && out[out.length - 1].type !== 'divider') out.push(item);
      continue;
    }
    out.push(item);
  }
  while (out.length && out[out.length - 1].type === 'divider') out.pop();
  return out;
}

// ---------------------------------------------------------------------------
// Scope pickers
// ---------------------------------------------------------------------------

/** The brands a scope picker may offer: every brand for a platform admin, the
 *  admin's own for a brand admin. `undefined` means "no restriction". */
export function allowedBrandsFor(role: AdminRole): string[] | undefined {
  if (role.kind === 'platform') return undefined;
  return role.brands;
}

/** The scope a page opens on: the platform for a platform admin, the first brand
 *  for a brand admin (a brand admin has no platform scope to open on). */
export function defaultScopeFor(role: AdminRole): string {
  if (role.kind === 'platform') return PLATFORM_SCOPE;
  const first = role.brands[0];
  return first && BRAND_ID.test(first) ? `__brand_${first}__` : '';
}

export function roleBrandsOf<T extends { id: string }>(role: AdminRole, brands: readonly T[]): T[] {
  const allowed = allowedBrandsFor(role);
  return allowed ? brands.filter((b) => allowed.includes(b.id)) : [...brands];
}

export function roleUsersOf<T extends { brand?: string }>(role: AdminRole, users: readonly T[]): T[] {
  const allowed = allowedBrandsFor(role);
  return allowed ? users.filter((u) => !!u.brand && allowed.includes(u.brand)) : [...users];
}

/** The dashboard's brand filter, locked for a brand admin: the brand asked for when
 *  it is theirs, else their first. "" (every brand) only for a platform admin. */
export function dashboardBrand(role: AdminRole, requested: string): string {
  if (role.kind === 'platform') return requested;
  return role.brands.includes(requested) ? requested : (role.brands[0] || '');
}

// ---------------------------------------------------------------------------
// A 403 from the admin API
// ---------------------------------------------------------------------------

export interface BrandAdminRefusal {
  /** The server's own words, for the detail line. */
  detail: string;
  /** The brands the server says the caller holds. */
  brands: string[];
}

/** Whether a response is the server refusing a brand administrator.
 *
 *  The API's refusal names the role (`{error, role: "brand-admin", brands}`); a 403
 *  without it, to a caller the token says is a brand admin, is the same refusal from
 *  a gate that does not say so (e.g. the older `admin group required`). A 403 to a
 *  platform admin is left alone: it is some other refusal with its own message. */
export function brandAdminRefusal(status: number, body: unknown, role: AdminRole): BrandAdminRefusal | null {
  if (status !== 403) return null;
  const b = (body && typeof body === 'object' ? body : {}) as Record<string, unknown>;
  const named = b.role === 'brand-admin';
  if (!named && role.kind !== 'brand') return null;
  const raw = typeof b.error === 'string' ? b.error
    : typeof b.message === 'string' ? b.message : '';
  // The server's sentence opens with what the console already says.
  const detail = raw.replace(/^forbidden for a brand administrator:\s*/i, '');
  const brands = Array.isArray(b.brands)
    ? b.brands.filter((x): x is string => typeof x === 'string')
    : role.brands;
  return { detail, brands };
}

// ---------------------------------------------------------------------------
// Identity page: "Brand admin of"
// ---------------------------------------------------------------------------

interface ListedUser {
  adminRole?: string;
  adminBrands?: readonly string[];
  groups?: readonly string[];
}

/** The brands a listed user administers: the listing's `adminBrands` (the server's
 *  answer, active brands only), else their `brand-admin-<id>` groups when a backend
 *  predates the field. A platform admin can hold some too: the role is still
 *  platform, but these are what the "Brand admin of" editor starts from and
 *  replaces, so dropping them would remove memberships nobody unticked. */
export function listedAdminBrands(u: ListedUser): string[] {
  if (Array.isArray(u.adminBrands)) return normaliseBrandList(u.adminBrands);
  return [...new Set((u.groups || []).map(brandOfAdminGroup).filter(Boolean))].sort();
}

/** A listed user's admin role, from `adminRole` when the listing has it. */
export function listedUserRole(u: ListedUser): AdminRole {
  if (u.adminRole === 'platform') return PLATFORM_ROLE;
  if (u.adminRole === 'brand') {
    const brands = listedAdminBrands(u);
    return brands.length ? { kind: 'brand', brands } : NO_ROLE;
  }
  if (u.adminRole === '') return NO_ROLE;
  return roleFromGroups(u.groups || []);
}

/** The `brands` a set-brand-admin call sends: valid ids, deduplicated, sorted, so an
 *  unchanged selection compares equal to the current one. */
export function normaliseBrandList(brands: readonly string[]): string[] {
  return [...new Set(brands.map((b) => (b || '').trim()).filter((b) => BRAND_ID.test(b)))].sort();
}

export function sameBrandList(a: readonly string[], b: readonly string[]): boolean {
  const x = normaliseBrandList(a);
  const y = normaliseBrandList(b);
  return x.length === y.length && x.every((v, i) => v === y[i]);
}
