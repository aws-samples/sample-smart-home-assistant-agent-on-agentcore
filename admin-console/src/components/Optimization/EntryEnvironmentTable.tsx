import { useEffect, useMemo, useState } from 'react';
import Container from '@cloudscape-design/components/container';
import Header from '@cloudscape-design/components/header';
import Table from '@cloudscape-design/components/table';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Modal from '@cloudscape-design/components/modal';
import FormField from '@cloudscape-design/components/form-field';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Alert from '@cloudscape-design/components/alert';
import { useI18n } from '../../i18n';
import {
  listTenantEnvs, putTenantEnv, deleteTenantEnv, listCognitoUsers,
  TenantEnvOverride, BrandTenantEnv, BrandInfo, EntryEnvironmentMode,
  PerUserPromptWillBeMaskedError, CognitoUserInfo,
} from '../../api/adminApi';
import { brandScope } from '../../api/configLayers';
import { useResizableTables, W_STATUS, W_EMAIL, W_BADGE, W_NAME } from '../tableColumns';
import { useBrands } from '../Brands/useBrands';
import { BrandBadge } from '../Brands/BrandBadge';
import { buildScopeOptions } from '../scopeOptions';
import { ENTRY_MODES, INHERIT, entryModeLabelKey } from './entryModes';

/** What the modal is editing: one user's row (by sub), or one brand's row. */
type Target =
  | { kind: 'user'; key: string; label: string }
  | { kind: 'brand'; scope: string; label: string };

type ModeChoice = EntryEnvironmentMode | typeof INHERIT;

interface BrandRow {
  id: string;
  label: string;
  scope: string;
  row: BrandTenantEnv | null;
}

/**
 * Entry environments, resolved user row > brand row > `default`.
 *
 * Brand rows are listed for EVERY brand, set or not, because "AWS-B inherits the
 * default" is an answer an admin needs as much as "AWS-B is on A/B targets". Clearing
 * a brand row deletes it (the brand inherits again); it does not write `default`.
 */
export function EntryEnvironmentTable() {
  const resizable = useResizableTables();
  const { t } = useI18n();
  const { brands } = useBrands();
  const [items, setItems] = useState<TenantEnvOverride[]>([]);
  const [brandEnvs, setBrandEnvs] = useState<BrandTenantEnv[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [modalOpen, setModalOpen] = useState(false);
  const [target, setTarget] = useState<Target | null>(null);
  const [userInput, setUserInput] = useState('');
  const [modeInput, setModeInput] = useState<ModeChoice>('default');
  const [saving, setSaving] = useState(false);
  const [maskConfirmOpen, setMaskConfirmOpen] = useState(false);
  const [users, setUsers] = useState<CognitoUserInfo[]>([]);

  const refresh = async () => {
    setLoading(true);
    try {
      const [envs, allUsers] = await Promise.all([
        listTenantEnvs(),
        listCognitoUsers().catch(() => [] as CognitoUserInfo[]),
      ]);
      setItems(envs.users);
      setBrandEnvs(envs.brands);
      setUsers(allUsers);
      setError(null);
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'failed');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { refresh(); }, []);

  // Add mode offers users with no row yet, by sub: an email can belong to users of
  // more than one brand, and the API refuses to guess between them.
  const userOptions = useMemo(() => {
    const taken = new Set(items.map((i) => i.userId || i.email));
    return buildScopeOptions({
      labels: { platform: '', brand: (name) => name },
      brands,
      users: users.filter((u) => !taken.has(u.sub)),
      includePlatform: false,
      includeBrands: false,
    });
  }, [users, items, brands]);

  const brandRows: BrandRow[] = useMemo(() => {
    const rows: BrandRow[] = brands.map((b: BrandInfo) => ({
      id: b.id, label: b.displayName || b.id, scope: b.scope,
      row: brandEnvs.find((r) => r.brand === b.id) || null,
    }));
    // A row for a brand the registry no longer lists still routes nobody, but it
    // exists and should be clearable rather than invisible.
    for (const r of brandEnvs) {
      if (!rows.some((x) => x.id === r.brand)) {
        rows.push({ id: r.brand, label: r.brand, scope: brandScope(r.brand), row: r });
      }
    }
    return rows;
  }, [brands, brandEnvs]);

  const brandOf = (row: TenantEnvOverride) =>
    users.find((u) => u.sub === row.userId || (!row.userId && u.email === row.email))?.brand;

  const openAdd = () => {
    setTarget(null);
    setUserInput('');
    setModeInput('default');
    setModalOpen(true);
  };

  const openEditUser = (row: TenantEnvOverride) => {
    setTarget({ kind: 'user', key: row.userId || row.email, label: row.email });
    setModeInput(row.mode);
    setModalOpen(true);
  };

  const openEditBrand = (row: BrandRow) => {
    setTarget({ kind: 'brand', scope: row.scope, label: row.label });
    setModeInput(row.row ? row.row.mode : INHERIT);
    setModalOpen(true);
  };

  const submit = async (acknowledgeMask = false) => {
    setSaving(true);
    try {
      if (target?.kind === 'brand') {
        if (modeInput === INHERIT) await deleteTenantEnv(target.scope);
        else await putTenantEnv(target.scope, modeInput, acknowledgeMask);
      } else {
        // An existing row is addressed by its key (the sub); a new one by the sub
        // chosen in the picker.
        const key = target?.kind === 'user' ? target.key : userInput;
        if (modeInput !== INHERIT) await putTenantEnv(key, modeInput, acknowledgeMask);
      }
      setModalOpen(false);
      setMaskConfirmOpen(false);
      await refresh();
    } catch (e: unknown) {
      if (e instanceof PerUserPromptWillBeMaskedError) {
        setMaskConfirmOpen(true);
        return;
      }
      setError(e instanceof Error ? e.message : 'failed');
    } finally {
      setSaving(false);
    }
  };

  const removeKey = async (key: string) => {
    try {
      await deleteTenantEnv(key);
      await refresh();
    } catch (e: unknown) {
      setError(e instanceof Error ? e.message : 'failed');
    }
  };

  const modeOptions = [
    ...(target?.kind === 'brand' ? [{ value: INHERIT, label: t('optimization.tenantEnv.inheritDefault') }] : []),
    ...ENTRY_MODES.map((m) => ({ value: m, label: t(entryModeLabelKey(m)) })),
  ];
  const modalTitle = target?.kind === 'brand'
    ? t('optimization.tenantEnv.modalBrandTitle', { brand: target.label })
    : target ? t('optimization.tenantEnv.modalEditTitle') : t('optimization.tenantEnv.modalAddTitle');
  const canSave = target ? true : !!userInput;

  return (
    <Container
      header={
        <Header variant="h2" description={t('optimization.tenantEnv.description')}>
          {t('optimization.tenantEnv.sectionTitle')}
        </Header>
      }
    >
      {error && <Alert type="error" dismissible onDismiss={() => setError(null)}>{error}</Alert>}
      <Box variant="p">
        {t('optimization.tenantEnv.defaultLabel')}{' '}
        <strong>{t('optimization.tenantEnv.defaultValueRuntime')}</strong>
      </Box>
      <Box margin={{ top: 's' }}>{t('optimization.tenantEnv.propagationNote')}</Box>
      <Box margin={{ top: 's' }} color="text-body-secondary">{t('optimization.tenantEnv.resolutionNote')}</Box>

      <Box margin={{ top: 'm' }}>
        <Table
          variant="embedded"
          loading={loading}
          items={brandRows}
          trackBy="id"
          header={<Header variant="h3">{t('optimization.tenantEnv.brandRowsTitle')}</Header>}
          {...resizable<BrandRow>('entry-environments-brands', [
            { id: 'brand', width: W_NAME, header: t('optimization.tenantEnv.columnBrand'),
              cell: (r) => <BrandBadge brand={r.id} brands={brands} /> },
            { id: 'mode', width: W_STATUS, header: t('optimization.tenantEnv.columnMode'),
              cell: (r) => (r.row ? t(entryModeLabelKey(r.row.mode)) : (
                <Box color="text-body-secondary" display="inline">{t('optimization.tenantEnv.inheritDefault')}</Box>
              )) },
            { id: 'updatedBy', width: W_EMAIL, header: t('optimization.tenantEnv.columnUpdatedBy'),
              cell: (r) => r.row?.updatedBy || '—' },
            { id: 'actions', header: t('optimization.tenantEnv.columnActions'),
              cell: (r) => (
                <SpaceBetween size="xs" direction="horizontal">
                  <Button variant="inline-link" disabled={!r.scope} onClick={() => openEditBrand(r)}>
                    {t('optimization.tenantEnv.edit')}
                  </Button>
                  <Button variant="inline-link" disabled={!r.row || !r.scope} onClick={() => removeKey(r.scope)}>
                    {t('optimization.tenantEnv.clear')}
                  </Button>
                </SpaceBetween>
              ) },
          ])}
          empty={<Box textAlign="center" padding="s">{t('brands.none')}</Box>}
        />
      </Box>

      <Box margin={{ top: 'm' }}>
        <Button onClick={openAdd}>{t('optimization.tenantEnv.addOverride')}</Button>
      </Box>
      <Table
        loading={loading}
        items={items}
        header={<Header variant="h3">{t('optimization.tenantEnv.userRowsTitle')}</Header>}
        {...resizable('entry-environments', [
          { id: 'email', width: W_EMAIL, header: t('optimization.tenantEnv.columnEmail'),
            cell: (i: TenantEnvOverride) => i.email },
          { id: 'brand', width: W_BADGE, header: t('optimization.tenantEnv.columnBrand'),
            cell: (i: TenantEnvOverride) => <BrandBadge brand={brandOf(i)} brands={brands} /> },
          { id: 'mode', width: W_STATUS, header: t('optimization.tenantEnv.columnMode'),
            cell: (i: TenantEnvOverride) => t(entryModeLabelKey(i.mode)) },
          { id: 'updatedBy', width: W_EMAIL, header: t('optimization.tenantEnv.columnUpdatedBy'),
            cell: (i: TenantEnvOverride) => i.updatedBy || '—' },
          { id: 'actions', header: t('optimization.tenantEnv.columnActions'),
            cell: (i: TenantEnvOverride) => (
              <SpaceBetween size="xs" direction="horizontal">
                <Button variant="inline-link" onClick={() => openEditUser(i)}>
                  {t('optimization.tenantEnv.edit')}
                </Button>
                <Button variant="inline-link" onClick={() => removeKey(i.userId || i.email)}>
                  {t('optimization.tenantEnv.remove')}
                </Button>
              </SpaceBetween>
            ) },
        ])}
      />

      <Modal
        visible={modalOpen}
        onDismiss={() => setModalOpen(false)}
        header={modalTitle}
        footer={
          <Box float="right">
            <SpaceBetween size="xs" direction="horizontal">
              <Button onClick={() => setModalOpen(false)}>
                {t('optimization.tenantEnv.modalCancel')}
              </Button>
              <Button variant="primary" loading={saving} disabled={!canSave}
                      onClick={() => submit(false)}>
                {t('optimization.tenantEnv.modalSave')}
              </Button>
            </SpaceBetween>
          </Box>
        }
      >
        <SpaceBetween size="m">
          {target?.kind !== 'brand' && (
            <FormField label={t('optimization.tenantEnv.modalEmailLabel')}>
              <Select
                disabled={!!target}
                placeholder={t('optimization.tenantEnv.modalEmailPlaceholder')}
                selectedOption={target?.kind === 'user'
                  ? { value: target.key, label: target.label }
                  : userOptions.find((o) => o.value === userInput) ?? null}
                options={userOptions}
                empty={t('optimization.tenantEnv.noUsers')}
                filteringType="auto"
                onChange={({ detail }) =>
                  setUserInput(detail.selectedOption?.value || '')}
              />
            </FormField>
          )}
          <FormField label={t('optimization.tenantEnv.modalModeLabel')}>
            <Select
              selectedOption={modeOptions.find((o) => o.value === modeInput) ?? modeOptions[0]}
              options={modeOptions}
              onChange={({ detail }) =>
                setModeInput(detail.selectedOption.value as ModeChoice)}
            />
          </FormField>
        </SpaceBetween>
      </Modal>

      {maskConfirmOpen && (
        <Modal
          visible={true}
          onDismiss={() => setMaskConfirmOpen(false)}
          header={t('optimization.tenantEnv.confirmMaskTitle')}
          footer={
            <Box float="right">
              <SpaceBetween size="xs" direction="horizontal">
                <Button onClick={() => setMaskConfirmOpen(false)}>
                  {t('optimization.tenantEnv.modalCancel')}
                </Button>
                <Button variant="primary" loading={saving}
                        onClick={() => submit(true)}>
                  {t('optimization.tenantEnv.confirmMaskConfirm')}
                </Button>
              </SpaceBetween>
            </Box>
          }
        >
          <Alert type="warning">
            {t('optimization.tenantEnv.confirmMaskBody')}
          </Alert>
        </Modal>
      )}
    </Container>
  );
}
