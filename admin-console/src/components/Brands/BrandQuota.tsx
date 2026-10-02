import React, { useEffect, useMemo, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import CloudscapeBox from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import CloudscapeHeader from '@cloudscape-design/components/header';
import Input from '@cloudscape-design/components/input';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import {
  BrandInfo, BrandRateLimitError, RateLimitFailure, RateLimitReport, updateBrand,
} from '../../api/adminApi';
import { useI18n } from '../../i18n';
import {
  DraftField, QuotaDraft, buildQuotaUpdate, draftFrom, perUserExceedsPool,
} from './brandForm';

/**
 * Brands → "Quota & budget": the brand's gateway request quotas and its monthly
 * token budget (PUT /brands).
 *
 * The two are different kinds of number and the page says so. The QUOTA is
 * enforced: it becomes rate limits on the tool gateway and the A2A gateway, keyed
 * on the `brand` claim (shared/brand_quotas.py), and a save is only reported as done
 * when both gateways' limits are ACTIVE — anything else shows the failures, with
 * the note that the value itself was saved. The BUDGET is a reporting line for the
 * dashboard's budget card; nothing blocks a brand that passes it.
 *
 * Empty means none. It is never sent as 0, which on a gateway blocks every request.
 */
export const BrandQuota: React.FC<{ brand: BrandInfo; onSaved: () => void; readOnly?: boolean }> = ({
  brand, onSaved, readOnly = false,
}) => {
  const { t } = useI18n();
  const [draft, setDraft] = useState<QuotaDraft>(() => draftFrom(brand));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [failed, setFailed] = useState<RateLimitFailure[]>([]);
  const [saved, setSaved] = useState('');
  const [report, setReport] = useState<RateLimitReport | undefined>();

  useEffect(() => { setDraft(draftFrom(brand)); }, [brand]);

  const { update, errors } = useMemo(() => buildQuotaUpdate(brand, draft), [brand, draft]);
  const fieldError = (f: DraftField) => (errors[f] ? t(`brands.quota.error.${errors[f]}`) : undefined);
  const set = (f: DraftField) => ({ detail }: { detail: { value: string } }) =>
    setDraft((d) => ({ ...d, [f]: detail.value }));

  const save = async () => {
    if (!update) return;
    setSaving(true);
    setError('');
    setFailed([]);
    setSaved('');
    setReport(undefined);
    try {
      const res = await updateBrand(update);
      setReport(res.rateLimits);
      setSaved(t('brands.quota.saved', { brand: brand.displayName }));
      onSaved();
    } catch (err: any) {
      if (err instanceof BrandRateLimitError) {
        setFailed(err.failed);
        setError(err.saved ? t('brands.quota.savedNotApplied') : err.message);
        if (err.saved) onSaved();
      } else {
        setError(err?.message || String(err));
      }
    } finally {
      setSaving(false);
    }
  };

  const current = (n?: number) => (n == null ? t('brands.quota.none') : n.toLocaleString());

  return (
    <Container
      header={
        <CloudscapeHeader
          variant="h2"
          description={t('brands.quota.hint')}
          actions={readOnly ? undefined : (
            <Button variant="primary" loading={saving} disabled={!update} onClick={() => void save()}>
              {t('models.save')}
            </Button>
          )}
        >
          {t('brands.quota.title', { brand: brand.displayName })}
        </CloudscapeHeader>
      }
    >
      <SpaceBetween size="l">
        {readOnly && <Alert type="info">{t('brands.quota.readOnly')}</Alert>}
        {saved && <Alert type="success" dismissible onDismiss={() => setSaved('')}>{saved}</Alert>}
        {error && (
          <Alert type="error" dismissible onDismiss={() => { setError(''); setFailed([]); }}
                 header={failed.length ? t('brands.quota.applyFailed') : undefined}>
            <SpaceBetween size="xxs">
              <span>{error}</span>
              {failed.map((f, i) => (
                <CloudscapeBox key={i} variant="small">
                  {`${f.gateway}${f.rateLimitId ? ` / ${f.rateLimitId}` : ''}: ${f.reason}`}
                </CloudscapeBox>
              ))}
            </SpaceBetween>
          </Alert>
        )}

        <SpaceBetween size="m">
          <CloudscapeBox variant="h3">{t('brands.quota.quotaHeading')}</CloudscapeBox>
          <ColumnLayout columns={2}>
            <FormField
              label={t('brands.quota.rpm')}
              description={t('brands.quota.rpmHint', { current: current(brand.quota?.requestsPerMinute) })}
              errorText={fieldError('requestsPerMinute')}
            >
              <Input inputMode="numeric" value={draft.requestsPerMinute} readOnly={readOnly}
                     placeholder={t('brands.quota.nonePlaceholder')}
                     onChange={set('requestsPerMinute')} />
            </FormField>
            <FormField
              label={t('brands.quota.perUserRpm')}
              description={t('brands.quota.perUserRpmHint', {
                current: current(brand.quota?.perUserRequestsPerMinute),
              })}
              errorText={fieldError('perUserRequestsPerMinute')}
              warningText={!fieldError('perUserRequestsPerMinute') && perUserExceedsPool(draft)
                ? t('brands.quota.perUserAbovePool') : undefined}
            >
              <Input inputMode="numeric" value={draft.perUserRequestsPerMinute} readOnly={readOnly}
                     placeholder={t('brands.quota.nonePlaceholder')}
                     onChange={set('perUserRequestsPerMinute')} />
            </FormField>
          </ColumnLayout>
          <CloudscapeBox variant="small" color="text-body-secondary">{t('brands.quota.semantics')}</CloudscapeBox>
        </SpaceBetween>

        <SpaceBetween size="m">
          <CloudscapeBox variant="h3">{t('brands.quota.budgetHeading')}</CloudscapeBox>
          <div style={{ maxWidth: 420 }}>
            <FormField
              label={t('brands.quota.budget')}
              description={t('brands.quota.budgetHint', { current: current(brand.tokenBudgetMonthly) })}
              errorText={fieldError('tokenBudgetMonthly')}
            >
              <Input inputMode="numeric" value={draft.tokenBudgetMonthly} readOnly={readOnly}
                     placeholder={t('brands.quota.nonePlaceholder')}
                     onChange={set('tokenBudgetMonthly')} />
            </FormField>
          </div>
        </SpaceBetween>

        {report && report.gateways.length > 0 && (
          <SpaceBetween size="xxs">
            <CloudscapeBox variant="awsui-key-label">{t('brands.quota.applied')}</CloudscapeBox>
            {report.gateways.map((g) => (
              <SpaceBetween key={g.gatewayId} direction="horizontal" size="s">
                <CloudscapeBox variant="small"><code>{g.gateway}</code></CloudscapeBox>
                {g.rateLimits.map((r) => (
                  <StatusIndicator key={r.rateLimitId}
                                   type={r.status === 'ACTIVE' || r.status === 'DELETED' || r.status === 'ABSENT'
                                     ? 'success' : 'pending'}>
                    {`${r.rateLimitId}: ${r.status || r.action}`}
                  </StatusIndicator>
                ))}
              </SpaceBetween>
            ))}
          </SpaceBetween>
        )}
      </SpaceBetween>
    </Container>
  );
};

export default BrandQuota;
