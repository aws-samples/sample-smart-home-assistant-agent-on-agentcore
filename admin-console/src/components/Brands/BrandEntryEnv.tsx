import React, { useCallback, useEffect, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import CloudscapeBox from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import CloudscapeHeader from '@cloudscape-design/components/header';
import Modal from '@cloudscape-design/components/modal';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Spinner from '@cloudscape-design/components/spinner';
import {
  BrandInfo,
  BrandTenantEnv,
  EntryEnvironmentMode,
  PerUserPromptWillBeMaskedError,
  deleteTenantEnv,
  getTenantEnv,
  listCognitoUsers,
  listTenantEnvs,
  putTenantEnv,
  unlessForbidden,
} from '../../api/adminApi';
import { useI18n } from '../../i18n';
import { ENTRY_MODES, INHERIT, entryModeLabelKey } from '../Optimization/entryModes';

/**
 * Where the brand's chatbot traffic goes: user row > brand row > `default`.
 *
 * "Inherit default" deletes the brand row rather than writing `default`, so the brand
 * follows the platform default if that ever changes. The users of the brand who have
 * a row of their own are counted, because for them this setting does nothing.
 */
export const BrandEntryEnv: React.FC<{ brand: BrandInfo }> = ({ brand }) => {
  const { t } = useI18n();
  const [row, setRow] = useState<BrandTenantEnv | null>(null);
  const [draft, setDraft] = useState<EntryEnvironmentMode | typeof INHERIT>(INHERIT);
  const [ownRows, setOwnRows] = useState(0);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [confirmMask, setConfirmMask] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [envs, users] = await Promise.all([
        unlessForbidden(listTenantEnvs(), null),
        listCognitoUsers().catch(() => []),
      ]);
      let mine: BrandTenantEnv | null;
      if (envs) {
        mine = envs.brands.find((b) => b.brand === brand.id) || null;
        const members = new Set(users.filter((u) => u.brand === brand.id).map((u) => u.sub));
        setOwnRows(envs.users.filter((r) => r.userId && members.has(r.userId)).length);
      } else {
        // A brand administrator is not served the pool-wide list, only their brand's
        // own row. A stored row reports `updatedAt` (even when null); "default" with
        // no such key is no row at all, i.e. the brand inherits.
        const one = await getTenantEnv(brand.scope);
        mine = Object.prototype.hasOwnProperty.call(one, 'updatedAt')
          ? { brand: brand.id, mode: one.mode, updatedAt: one.updatedAt, updatedBy: one.updatedBy }
          : null;
        setOwnRows(0);
      }
      setRow(mine);
      setDraft(mine ? mine.mode : INHERIT);
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setLoading(false);
    }
  }, [brand.id]);

  useEffect(() => { void load(); }, [load]);

  const savedValue = row ? row.mode : INHERIT;

  const save = async (acknowledgeMask = false) => {
    setSaving(true);
    setError('');
    setSuccess('');
    try {
      if (draft === INHERIT) await deleteTenantEnv(brand.scope);
      else await putTenantEnv(brand.scope, draft, acknowledgeMask);
      setConfirmMask(false);
      setSuccess(t('brands.entry.saved', { brand: brand.displayName }));
      await load();
    } catch (err: any) {
      if (err instanceof PerUserPromptWillBeMaskedError) {
        setConfirmMask(true);
        return;
      }
      setError(err?.message || String(err));
    } finally {
      setSaving(false);
    }
  };

  const options = [
    { value: INHERIT, label: t('optimization.tenantEnv.inheritDefault') },
    ...ENTRY_MODES.map((m) => ({ value: m, label: t(entryModeLabelKey(m)) })),
  ];

  return (
    <Container
      header={
        <CloudscapeHeader
          variant="h2"
          description={t('brands.entry.hint')}
          actions={
            <Button variant="primary" loading={saving} disabled={draft === savedValue || loading}
                    onClick={() => save(false)}>
              {t('models.save')}
            </Button>
          }
        >
          {t('optimization.tenantEnv.sectionTitle')}
        </CloudscapeHeader>
      }
    >
      {loading ? (
        <CloudscapeBox textAlign="center" padding="m"><Spinner /></CloudscapeBox>
      ) : (
        <SpaceBetween size="m">
          {error && <Alert type="error" dismissible onDismiss={() => setError('')}>{error}</Alert>}
          {success && <Alert type="success" dismissible onDismiss={() => setSuccess('')}>{success}</Alert>}
          <FormField
            label={t('optimization.tenantEnv.modalModeLabel')}
            description={row?.updatedBy
              ? t('brands.entry.lastSet', { by: row.updatedBy, at: row.updatedAt ? new Date(row.updatedAt).toLocaleString() : '' })
              : undefined}
          >
            <div style={{ maxWidth: 320 }}>
              <Select
                selectedOption={options.find((o) => o.value === draft) ?? options[0]}
                onChange={({ detail }) => setDraft(detail.selectedOption.value as EntryEnvironmentMode | typeof INHERIT)}
                options={options}
              />
            </div>
          </FormField>
          {ownRows > 0 && (
            <Alert type="info">{t('brands.entry.userRows', { n: ownRows })}</Alert>
          )}
          <CloudscapeBox color="text-body-secondary">{t('optimization.tenantEnv.propagationNote')}</CloudscapeBox>
        </SpaceBetween>
      )}

      <Modal
        visible={confirmMask}
        onDismiss={() => setConfirmMask(false)}
        header={t('optimization.tenantEnv.confirmMaskTitle')}
        footer={
          <CloudscapeBox float="right">
            <SpaceBetween size="xs" direction="horizontal">
              <Button onClick={() => setConfirmMask(false)}>{t('optimization.tenantEnv.modalCancel')}</Button>
              <Button variant="primary" loading={saving} onClick={() => save(true)}>
                {t('optimization.tenantEnv.confirmMaskConfirm')}
              </Button>
            </SpaceBetween>
          </CloudscapeBox>
        }
      >
        <Alert type="warning">{t('optimization.tenantEnv.confirmMaskBody')}</Alert>
      </Modal>
    </Container>
  );
};

export default BrandEntryEnv;
