/**
 * The Brands page's "Quota & budget" and "Devices" forms, as pure functions:
 * parsing what the admin typed, and the PUT /brands body it becomes. Pure so that
 * `node --test` can pin the rules the server enforces (shared/brand_quotas.py)
 * without a browser.
 *
 * Two rules matter most:
 *   - An EMPTY field means "no limit" / "no budget", and is sent as `null` so the
 *     server removes the field. It is never sent as 0: a gateway rate of 0 blocks
 *     every request, which is a suspension, not a quota.
 *   - Only what CHANGED is sent. A budget-only save must not carry `quota`, because
 *     a body with `quota` re-applies both gateways' rate limits.
 */

export const MAX_RATE = 10_000_000;
export const MAX_BUDGET = 10 ** 13;

export interface QuotaLike {
  requestsPerMinute?: number;
  perUserRequestsPerMinute?: number;
}

export interface BrandLike {
  id: string;
  quota?: QuotaLike;
  tokenBudgetMonthly?: number;
  deviceIds?: string[];
}

export interface QuotaDraft {
  requestsPerMinute: string;
  perUserRequestsPerMinute: string;
  tokenBudgetMonthly: string;
}

export type DraftField = keyof QuotaDraft;

/** An i18n key under `brands.quota.error.*`, so the message is localised. */
export type FieldError = 'notWhole' | 'tooSmall' | 'tooLarge';

export interface Parsed {
  value: number | null;
  error?: FieldError;
}

/** '' -> null (none); a whole number in [1, max] -> it; anything else -> an error. */
export function parseLimit(text: string, max: number): Parsed {
  const raw = (text ?? '').trim().replace(/[,_\s]/g, '');
  if (!raw) return { value: null };
  if (!/^\d+$/.test(raw)) return { value: null, error: 'notWhole' };
  const n = Number(raw);
  if (n < 1) return { value: null, error: 'tooSmall' };
  if (n > max) return { value: null, error: 'tooLarge' };
  return { value: n };
}

export function draftFrom(brand: BrandLike): QuotaDraft {
  const str = (n: number | undefined) => (n == null ? '' : String(n));
  return {
    requestsPerMinute: str(brand.quota?.requestsPerMinute),
    perUserRequestsPerMinute: str(brand.quota?.perUserRequestsPerMinute),
    tokenBudgetMonthly: str(brand.tokenBudgetMonthly),
  };
}

export interface QuotaUpdate {
  id: string;
  quota?: QuotaLike | null;
  tokenBudgetMonthly?: number | null;
}

/**
 * The PUT body for a quota/budget draft, or the field errors that block it.
 * `update` is null when nothing changed (the Save button stays disabled).
 */
export function buildQuotaUpdate(brand: BrandLike, draft: QuotaDraft): {
  update: QuotaUpdate | null;
  errors: Partial<Record<DraftField, FieldError>>;
} {
  const errors: Partial<Record<DraftField, FieldError>> = {};
  const rpm = parseLimit(draft.requestsPerMinute, MAX_RATE);
  const perUser = parseLimit(draft.perUserRequestsPerMinute, MAX_RATE);
  const budget = parseLimit(draft.tokenBudgetMonthly, MAX_BUDGET);
  if (rpm.error) errors.requestsPerMinute = rpm.error;
  if (perUser.error) errors.perUserRequestsPerMinute = perUser.error;
  if (budget.error) errors.tokenBudgetMonthly = budget.error;
  if (Object.keys(errors).length) return { update: null, errors };

  const update: QuotaUpdate = { id: brand.id };
  const savedRpm = brand.quota?.requestsPerMinute ?? null;
  const savedPerUser = brand.quota?.perUserRequestsPerMinute ?? null;
  if (rpm.value !== savedRpm || perUser.value !== savedPerUser) {
    const quota: QuotaLike = {};
    if (rpm.value != null) quota.requestsPerMinute = rpm.value;
    if (perUser.value != null) quota.perUserRequestsPerMinute = perUser.value;
    update.quota = Object.keys(quota).length ? quota : null;
  }
  if (budget.value !== (brand.tokenBudgetMonthly ?? null)) {
    update.tokenBudgetMonthly = budget.value;
  }
  return { update: Object.keys(update).length > 1 ? update : null, errors };
}

/** A per-user rate above the brand's pool can never bind; worth a warning, not a block. */
export function perUserExceedsPool(draft: QuotaDraft): boolean {
  const rpm = parseLimit(draft.requestsPerMinute, MAX_RATE).value;
  const perUser = parseLimit(draft.perUserRequestsPerMinute, MAX_RATE).value;
  return rpm != null && perUser != null && perUser > rpm;
}

export type DeviceMode = 'all' | 'subset';

/** How a brand's saved `deviceIds` reads in the Devices form. */
export function deviceDraftFrom(brand: BrandLike): { mode: DeviceMode; selected: string[] } {
  return Array.isArray(brand.deviceIds)
    ? { mode: 'subset', selected: [...brand.deviceIds].sort() }
    : { mode: 'all', selected: [] };
}

/**
 * The PUT body for a Devices draft, or null when it matches what is saved.
 * "All" is `deviceIds: null` (remove the field: the whole catalog, including
 * devices added to it later); a subset is the sorted list, possibly empty.
 */
export function buildDeviceUpdate(brand: BrandLike, mode: DeviceMode, selected: string[]):
  { id: string; deviceIds: string[] | null } | null {
  const next = mode === 'all' ? null : Array.from(new Set(selected)).sort();
  const saved = Array.isArray(brand.deviceIds) ? [...brand.deviceIds].sort() : null;
  const same = next === null ? saved === null
    : saved !== null && saved.length === next.length && saved.every((d, i) => d === next[i]);
  return same ? null : { id: brand.id, deviceIds: next };
}

/** Catalog devices grouped by room, in first-seen room order. */
export function groupByRoom<T extends { room: string }>(devices: T[]): Array<[string, T[]]> {
  const out = new Map<string, T[]>();
  for (const d of devices) {
    const list = out.get(d.room) ?? [];
    list.push(d);
    out.set(d.room, list);
  }
  return Array.from(out.entries());
}
