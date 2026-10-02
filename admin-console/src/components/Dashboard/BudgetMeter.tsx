import React from 'react';
import Box from '@cloudscape-design/components/box';
import SpaceBetween from '@cloudscape-design/components/space-between';
import ProgressBar from '@cloudscape-design/components/progress-bar';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Spinner from '@cloudscape-design/components/spinner';
import { DashboardBudget } from '../../api/adminApi';
import { compact } from './format';
import { budgetState, meterPercent, sortBudgetRows } from './budget';
import { useI18n } from '../../i18n';

interface Props {
  budget?: DashboardBudget;
  loading: boolean;
}

/**
 * #3 Budget consumption — REAL as of phase 4 (2026-10-02). Panel body.
 *
 * One row per brand: month-to-date tokens (UTC, whatever the page's range) against
 * the brand registry's `tokenBudgetMonthly` (dashboard.py `_fetch_budget`). It used
 * to be invented per tenant, because there was no budget anywhere to read.
 *
 * A meter per brand: a single ratio against a limit is a meter, not a two-slice
 * pie. Near-threshold rows escalate to ProgressBar's error status AND carry an icon
 * + text label, so severity never rests on colour alone. A brand with no budget
 * says so in words and still shows its usage; usage that could not be read says
 * "unknown", never a zero.
 *
 * A budget is a reporting line. Nothing enforces it; the enforced limit is the
 * brand's request quota on the gateways (Brands page, "Quota & budget").
 */
export function BudgetMeter({ budget, loading }: Props) {
  const { t } = useI18n();

  if (!budget) {
    return loading ? (
      <Box textAlign="center" padding="m"><Spinner /></Box>
    ) : (
      <Box color="text-body-secondary" textAlign="center" padding={{ vertical: 'l' }}>
        {t('dashboard.budget.unavailable')}
      </Box>
    );
  }

  const rows = sortBudgetRows(budget.brands ?? []);
  if (!rows.length) {
    return (
      <Box color="text-body-secondary" textAlign="center" padding={{ vertical: 'l' }}>
        {t('dashboard.budget.noBrands')}
      </Box>
    );
  }

  return (
    <SpaceBetween size="m">
      {rows.map((b) => {
        const state = budgetState(b);
        const used = b.usedTokens == null ? t('dashboard.budget.usageUnknown') : compact(b.usedTokens, 1);
        if (state === 'noBudget') {
          return (
            <SpaceBetween size="xxxs" key={b.brand}>
              <Box variant="awsui-key-label">{b.displayName || b.brand}</Box>
              <Box variant="small" color="text-body-secondary">
                {t('dashboard.budget.noBudget', { used })}
              </Box>
            </SpaceBetween>
          );
        }
        if (state === 'unknown') {
          return (
            <SpaceBetween size="xxxs" key={b.brand}>
              <Box variant="awsui-key-label">{b.displayName || b.brand}</Box>
              <StatusIndicator type="info">
                {t('dashboard.budget.unknownUsage', { total: compact(b.budgetTokens, 1) })}
              </StatusIndicator>
            </SpaceBetween>
          );
        }
        return (
          <SpaceBetween size="xxxs" key={b.brand}>
            <ProgressBar
              value={meterPercent(b)}
              status={state === 'over' ? 'error' : 'in-progress'}
              label={b.displayName || b.brand}
              description={t('dashboard.budget.usage', {
                used: compact(b.usedTokens, 1), total: compact(b.budgetTokens, 1),
              })}
            />
            {(state === 'near' || state === 'over') && (
              <StatusIndicator type={state === 'over' ? 'error' : 'warning'}>
                {t(state === 'over' ? 'dashboard.budget.overBudget' : 'dashboard.budget.nearThreshold')}
              </StatusIndicator>
            )}
          </SpaceBetween>
        );
      })}
      {budget.unattributedTokens ? (
        <Box variant="small" color="text-body-secondary">
          {t('dashboard.budget.unattributed', { n: compact(budget.unattributedTokens, 1) })}
        </Box>
      ) : null}
      <Box variant="small" color="text-body-secondary">
        {t('dashboard.budget.footnote', { month: budget.month })}
      </Box>
    </SpaceBetween>
  );
}
