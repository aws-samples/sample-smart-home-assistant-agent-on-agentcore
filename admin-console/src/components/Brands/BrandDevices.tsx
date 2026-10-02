import React, { useEffect, useMemo, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import CloudscapeBox from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Checkbox from '@cloudscape-design/components/checkbox';
import ColumnLayout from '@cloudscape-design/components/column-layout';
import Container from '@cloudscape-design/components/container';
import CloudscapeHeader from '@cloudscape-design/components/header';
import RadioGroup from '@cloudscape-design/components/radio-group';
import SpaceBetween from '@cloudscape-design/components/space-between';
import { BrandInfo, CatalogDevice, updateBrand } from '../../api/adminApi';
import { useI18n } from '../../i18n';
import { DeviceMode, buildDeviceUpdate, deviceDraftFrom, groupByRoom } from './brandForm';

/**
 * Brands → "Devices": which part of the device catalog the brand's users get
 * (the registry row's `deviceIds`, PUT /brands).
 *
 * "All catalog devices" REMOVES the field rather than listing every device, so a
 * device added to the catalog later reaches the brand too. A subset may be empty: a
 * brand that sells nothing yet. The device Lambdas, the agent's device brief and the
 * simulator all read the same row (shared/device_catalog.py `brand_device_ids`), so
 * a device left out here is refused like an unknown one.
 */
export const BrandDevices: React.FC<{
  brand: BrandInfo;
  catalog: CatalogDevice[];
  onSaved: () => void;
}> = ({ brand, catalog, onSaved }) => {
  const { t, language } = useI18n();
  const [mode, setMode] = useState<DeviceMode>(() => deviceDraftFrom(brand).mode);
  const [selected, setSelected] = useState<string[]>(() => deviceDraftFrom(brand).selected);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  useEffect(() => {
    const d = deviceDraftFrom(brand);
    setMode(d.mode);
    setSelected(d.selected);
  }, [brand]);

  const known = useMemo(() => new Set(catalog.map((d) => d.deviceId)), [catalog]);
  // Saved ids the catalog no longer has. The device Lambdas already ignore them and
  // PUT /brands refuses them, so a save drops them (said in the alert below). Kept
  // while the catalog is unknown, so a failed catalog load cannot empty the list.
  const stale = (brand.deviceIds ?? []).filter((d) => catalog.length > 0 && !known.has(d));
  const update = useMemo(() => buildDeviceUpdate(
    brand, mode, catalog.length ? selected.filter((d) => known.has(d)) : selected,
  ), [brand, mode, selected, catalog.length, known]);

  const name = (d: CatalogDevice) => (typeof d.displayName === 'string'
    ? d.displayName
    : (d.displayName?.[language] || d.displayName?.en || d.deviceId));
  const toggle = (id: string, on: boolean) =>
    setSelected((s) => (on ? Array.from(new Set([...s, id])) : s.filter((x) => x !== id)));

  const save = async () => {
    if (!update) return;
    setSaving(true);
    setError('');
    setSuccess('');
    try {
      await updateBrand(update);
      setSuccess(t('brands.devices.saved', { brand: brand.displayName }));
      onSaved();
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Container
      header={
        <CloudscapeHeader
          variant="h2"
          description={t('brands.devices.hint')}
          actions={
            <Button variant="primary" loading={saving} disabled={!update} onClick={() => void save()}>
              {t('models.save')}
            </Button>
          }
        >
          {t('brands.devices.title', { brand: brand.displayName })}
        </CloudscapeHeader>
      }
    >
      <SpaceBetween size="m">
        {error && <Alert type="error" dismissible onDismiss={() => setError('')}>{error}</Alert>}
        {success && <Alert type="success" dismissible onDismiss={() => setSuccess('')}>{success}</Alert>}
        <RadioGroup
          value={mode}
          onChange={({ detail }) => setMode(detail.value as DeviceMode)}
          items={[
            { value: 'all', label: t('brands.devices.all'), description: t('brands.devices.allHint') },
            { value: 'subset', label: t('brands.devices.subset'),
              description: t('brands.devices.subsetHint', { n: selected.length, total: catalog.length }) },
          ]}
        />
        {!catalog.length && (
          <CloudscapeBox color="text-body-secondary">{t('brands.devices.noCatalog')}</CloudscapeBox>
        )}
        {mode === 'subset' && catalog.length > 0 && (
          <ColumnLayout columns={3} variant="text-grid">
            {groupByRoom(catalog).map(([room, devices]) => (
              <SpaceBetween key={room} size="xxs">
                <CloudscapeBox variant="awsui-key-label">{room}</CloudscapeBox>
                {devices.map((d) => (
                  <Checkbox key={d.deviceId} checked={selected.includes(d.deviceId)}
                            onChange={({ detail }) => toggle(d.deviceId, detail.checked)}>
                    {name(d)} <CloudscapeBox variant="span" color="text-body-secondary"
                                             fontSize="body-s"><code>{d.deviceId}</code></CloudscapeBox>
                  </Checkbox>
                ))}
              </SpaceBetween>
            ))}
          </ColumnLayout>
        )}
        {mode === 'subset' && selected.length === 0 && catalog.length > 0 && (
          <Alert type="warning">{t('brands.devices.emptyWarning')}</Alert>
        )}
        {stale.length > 0 && (
          <Alert type="info">{t('brands.devices.stale', { list: stale.join(', ') })}</Alert>
        )}
      </SpaceBetween>
    </Container>
  );
};

export default BrandDevices;
