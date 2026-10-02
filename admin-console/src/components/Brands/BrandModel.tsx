import React, { useCallback, useEffect, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import CloudscapeBox from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import CloudscapeHeader from '@cloudscape-design/components/header';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Spinner from '@cloudscape-design/components/spinner';
import {
  BrandInfo,
  CatalogModel,
  getModelCatalog,
  getSettings,
  unlessForbidden,
  updateSettings,
} from '../../api/adminApi';
import { mostSpecific } from '../../api/configLayers';
import { useI18n } from '../../i18n';
import { catalogOptions, endpointFor, findCatalogOption } from '../modelOptions';

/**
 * The brand's text model: user > brand > platform > the agent's configured default.
 *
 * "Inherit platform" is an explicit choice rather than an empty dropdown, and the
 * page says what that currently resolves to — "not set" says nothing about which model
 * the brand's users are actually talking to.
 */
export const BrandModel: React.FC<{ brand: BrandInfo }> = ({ brand }) => {
  const { t } = useI18n();
  const [catalog, setCatalog] = useState<CatalogModel[]>([]);
  const [catalogDefault, setCatalogDefault] = useState('');
  const [catalogError, setCatalogError] = useState('');
  const [platformModel, setPlatformModel] = useState('');
  // A brand administrator is not served the platform's settings; the page then says
  // the platform layer is hidden instead of claiming it is "not set".
  const [platformHidden, setPlatformHidden] = useState(false);
  const [draft, setDraft] = useState('');
  const [saved, setSaved] = useState('');
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      // The catalog first: a save must carry the endpoint that serves the model.
      try {
        // Under the brand's own scope: the handler ignores it, and the brand-admin
        // route check always accepts a brand admin's own brand.
        const cat = await getModelCatalog(false, brand.scope);
        setCatalog(cat.models || []);
        setCatalogDefault(cat.defaultModelId || '');
        setCatalogError(cat.catalogError || '');
      } catch (err: any) {
        setCatalog([]);
        setCatalogError(err?.message || String(err));
      }
      const [platform, own] = await Promise.all([
        unlessForbidden(getSettings('__global__'), null),
        getSettings(brand.scope),
      ]);
      setPlatformHidden(platform === null);
      setPlatformModel(platform?.modelId || '');
      setDraft(own.modelId || '');
      setSaved(own.modelId || '');
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setLoading(false);
    }
  }, [brand.scope]);

  useEffect(() => { void load(); }, [load]);

  const save = async () => {
    setSaving(true);
    setError('');
    setSuccess('');
    try {
      // "" clears the brand's model, so its users inherit the platform's again.
      await updateSettings(brand.scope, { modelId: draft, modelEndpoint: endpointFor(catalog, draft) });
      setSaved(draft);
      setSuccess(t('brands.model.saved', { brand: brand.displayName }));
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setSaving(false);
    }
  };

  const options = catalogOptions(catalog, () => true, t('brands.model.inheritPlatform'), t('models.deprecated'));
  const resolved = mostSpecific([['brand', draft], ['platform', platformModel]]);
  const effective = resolved.value || catalogDefault;

  return (
    <Container
      header={
        <CloudscapeHeader
          variant="h2"
          description={t('brands.model.hint')}
          actions={
            <Button variant="primary" loading={saving} disabled={draft === saved || loading} onClick={save}>
              {t('models.save')}
            </Button>
          }
        >
          {t('brands.model.title')}
        </CloudscapeHeader>
      }
    >
      {loading ? (
        <CloudscapeBox textAlign="center" padding="m"><Spinner /></CloudscapeBox>
      ) : (
        <SpaceBetween size="m">
          {error && <Alert type="error" dismissible onDismiss={() => setError('')}>{error}</Alert>}
          {success && <Alert type="success" dismissible onDismiss={() => setSuccess('')}>{success}</Alert>}
          {catalogError && (
            <Alert type="warning" header={t('models.catalogFailedHeader')}>
              {t('models.catalogFailed').replace('{error}', catalogError)}
            </Alert>
          )}
          <FormField
            label={t('models.textModelLabel')}
            description={platformHidden ? t('roles.platformLayerHidden') : t('brands.model.platformIs', {
              model: platformModel || (catalogDefault
                ? t('brands.model.envDefault', { model: catalogDefault })
                : t('models.notSet')),
            })}
          >
            <div style={{ minWidth: 320, maxWidth: 520 }}>
              <Select
                selectedOption={findCatalogOption(options, draft, t('models.notInCatalog'))}
                onChange={({ detail }) => setDraft((detail.selectedOption.value as string) || '')}
                options={options}
                filteringType="auto"
              />
            </div>
          </FormField>
          <CloudscapeBox>
            {t('brands.model.effective', {
              model: effective || t('models.notSet'),
              from: resolved.from === 'brand' ? t('tools.layerBrand')
                : resolved.from === 'platform' ? t('tools.layerPlatform') : t('brands.model.fromEnv'),
            })}
          </CloudscapeBox>
        </SpaceBetween>
      )}
    </Container>
  );
};

export default BrandModel;
