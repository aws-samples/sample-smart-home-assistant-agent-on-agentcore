/**
 * How one brand's budget row reads on the budget card. Pure, so it is testable
 * under `node --test` without React.
 *
 * Three states are easy to conflate and must not be:
 *   - `noBudget`  the brand has no `tokenBudgetMonthly`; its usage is still shown
 *   - `unknown`   the usage query failed; "usage unknown" is not "nothing used"
 *   - a ratio     used / budget, month-to-date (UTC)
 *
 * The card's earlier mock invented both the ceiling and the split per tenant; these
 * rows come from the brand registry and the spans (dashboard.py `_fetch_budget`).
 */

export interface BudgetRowLike {
  brand: string;
  budgetTokens: number | null;
  usedTokens: number | null;
}

export type BudgetState = 'noBudget' | 'unknown' | 'ok' | 'near' | 'over';

/** From this share of the budget the row is flagged; at 1.0 it is over. */
export const NEAR_BUDGET = 0.8;

export function budgetState(row: BudgetRowLike): BudgetState {
  if (row.budgetTokens == null || !(row.budgetTokens > 0)) return 'noBudget';
  if (row.usedTokens == null || !Number.isFinite(row.usedTokens)) return 'unknown';
  const ratio = row.usedTokens / row.budgetTokens;
  if (ratio >= 1) return 'over';
  if (ratio >= NEAR_BUDGET) return 'near';
  return 'ok';
}

/** The meter fill, 0..100. Over budget still fills to 100 rather than past it. */
export function meterPercent(row: BudgetRowLike): number {
  if (budgetState(row) === 'noBudget' || budgetState(row) === 'unknown') return 0;
  // One decimal: the ProgressBar prints the value in its accessible label, where
  // the raw share read "2.0604999999999998%".
  const pct = Math.max(0, Math.min(100, (row.usedTokens! / row.budgetTokens!) * 100));
  return Math.round(pct * 10) / 10;
}

/**
 * Budgeted brands first, most consumed share first, so the brand nearest its
 * ceiling is the first row an operator reads; then brands with no budget, by usage.
 */
export function sortBudgetRows<T extends BudgetRowLike>(rows: T[]): T[] {
  const share = (r: T) => (r.budgetTokens && r.usedTokens != null ? r.usedTokens / r.budgetTokens : -1);
  return [...rows].sort((a, b) => {
    const aBudget = budgetState(a) !== 'noBudget';
    const bBudget = budgetState(b) !== 'noBudget';
    if (aBudget !== bBudget) return aBudget ? -1 : 1;
    if (aBudget) return share(b) - share(a) || a.brand.localeCompare(b.brand);
    return (b.usedTokens ?? -1) - (a.usedTokens ?? -1) || a.brand.localeCompare(b.brand);
  });
}
