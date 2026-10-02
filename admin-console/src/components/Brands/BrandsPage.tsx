/**
 * Build → Brands: the brand layer of every configurable object, one brand at a time.
 *
 * Two brands share one platform, and every object the agent reads is layered
 * platform → brand → user (api/configLayers.ts). The other pages edit one object
 * across scopes; this page edits one scope — a brand — across objects, because
 * "what does AWS-B get" is the question a brand owner actually asks, and answering it
 * by visiting six pages with the right scope picked on each is how a brand ends up
 * half-configured.
 *
 * Every section saves at `__brand_<id>__` and shows, beside the brand's own setting,
 * what the platform provides — a brand setting is only meaningful relative to what it
 * inherits or replaces.
 */
import React, { useEffect, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import Badge from '@cloudscape-design/components/badge';
import CloudscapeBox from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import CloudscapeHeader from '@cloudscape-design/components/header';
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Spinner from '@cloudscape-design/components/spinner';
import Tabs from '@cloudscape-design/components/tabs';
import { GatewayTool, listGatewayTools } from '../../api/adminApi';
import { useI18n } from '../../i18n';
import { useRole } from '../../auth/RoleContext';
import { isBrandAdmin, roleBrandsOf } from '../../auth/roles';
import { useBrands } from './useBrands';
import { BrandPersona } from './BrandPersona';
import { BrandModel } from './BrandModel';
import { BrandSubAgents } from './BrandSubAgents';
import { BrandSkillPolicy } from './BrandSkillPolicy';
import { BrandEntryEnv } from './BrandEntryEnv';
import { BrandQuota } from './BrandQuota';
import { BrandDevices } from './BrandDevices';
import ToolGrantsEditor from './ToolGrantsEditor';

const BrandsPage: React.FC = () => {
  const { t } = useI18n();
  const { brands: listed, deviceCatalog, error, loading, reload } = useBrands();
  // GET /brands already returns only a brand admin's own brands; narrowing here too
  // keeps an older backend from offering the others.
  const role = useRole();
  const brandAdmin = isBrandAdmin(role);
  const brands = roleBrandsOf(role, listed);
  const [selectedId, setSelectedId] = useState('');
  const [tab, setTab] = useState('persona');
  const [tools, setTools] = useState<GatewayTool[]>([]);
  const [toolsMessage, setToolsMessage] = useState('');

  useEffect(() => {
    if (brands.length && !brands.some((b) => b.id === selectedId)) setSelectedId(brands[0].id);
  }, [brands, selectedId]);

  // Tool metadata (descriptions, who calls each tool) for the Tools section. Only
  // decoration: the editor lists every tool the permissions API names regardless.
  useEffect(() => {
    listGatewayTools().then(setTools).catch(() => setTools([]));
  }, []);

  const brand = brands.find((b) => b.id === selectedId);
  const options = brands.map((b) => ({
    value: b.id,
    label: b.displayName || b.id,
    description: b.scope,
  }));

  return (
    <SpaceBetween size="l">
      <Container
        header={
          <CloudscapeHeader
            variant="h1"
            description={t('brands.desc')}
            actions={<Button iconName="refresh" loading={loading} onClick={() => void reload()}>{t('common.refresh')}</Button>}
          >
            {t('brands.title')}
          </CloudscapeHeader>
        }
      >
        <SpaceBetween size="m">
          {error && (
            <Alert type="error" header={t('brands.loadFailed')}>{error}</Alert>
          )}
          {loading && !brands.length ? (
            <CloudscapeBox textAlign="center" padding="m"><Spinner /></CloudscapeBox>
          ) : !brands.length && !error ? (
            <CloudscapeBox color="text-body-secondary">{t('brands.none')}</CloudscapeBox>
          ) : (
            <FormField label={t('brands.select')}>
              <div style={{ maxWidth: 360 }}>
                <Select
                  selectedOption={options.find((o) => o.value === selectedId) ?? null}
                  onChange={({ detail }) => setSelectedId((detail.selectedOption.value as string) || '')}
                  options={options}
                />
              </div>
            </FormField>
          )}
          {brand && (
            <KeyValuePairs
              columns={4}
              items={[
                {
                  label: t('brands.colName'),
                  value: (
                    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                      <span aria-hidden style={{
                        width: 12, height: 12, borderRadius: '50%', display: 'inline-block',
                        background: brand.color || '#8d99a8',
                      }} />
                      {brand.displayName} <code>{brand.id}</code>
                    </span>
                  ),
                },
                { label: t('brands.colScope'), value: <code>{brand.scope}</code> },
                {
                  label: t('brands.colLogin'),
                  value: brand.login === 'oidc'
                    ? <>{t('brands.loginOidc')} {brand.idpName && <Badge>{brand.idpName}</Badge>}</>
                    : t('brands.loginPassword'),
                },
                {
                  label: t('brands.colClients'),
                  value: brand.appClientIds.length
                    ? <SpaceBetween size="xxs">{brand.appClientIds.map((c) => <code key={c}>{c}</code>)}</SpaceBetween>
                    : '-',
                },
              ]}
            />
          )}
        </SpaceBetween>
      </Container>

      {brand && (
        <Tabs
          activeTabId={tab}
          onChange={({ detail }) => setTab(detail.activeTabId)}
          tabs={[
            {
              id: 'persona',
              label: t('brands.tab.persona'),
              content: <BrandPersona key={brand.id} brand={brand} />,
            },
            {
              id: 'model',
              label: t('brands.tab.model'),
              content: <BrandModel key={brand.id} brand={brand} />,
            },
            {
              id: 'subagents',
              label: t('brands.tab.subAgents'),
              content: <BrandSubAgents key={brand.id} brand={brand} />,
            },
            {
              id: 'tools',
              label: t('brands.tab.tools'),
              content: (
                <SpaceBetween size="m">
                  {toolsMessage && (
                    <Alert type="success" dismissible onDismiss={() => setToolsMessage('')}>{toolsMessage}</Alert>
                  )}
                  <ToolGrantsEditor
                    key={brand.id}
                    scope={brand.scope}
                    tools={tools}
                    brands={brands}
                    title={t('brands.tools.title', { brand: brand.displayName })}
                    description={t('brands.tools.hint')}
                    onSaved={setToolsMessage}
                  />
                </SpaceBetween>
              ),
            },
            {
              id: 'skills',
              label: t('brands.tab.skills'),
              content: <BrandSkillPolicy key={brand.id} brand={brand} />,
            },
            {
              id: 'entry',
              label: t('brands.tab.entryEnv'),
              content: <BrandEntryEnv key={brand.id} brand={brand} />,
            },
            {
              id: 'devices',
              label: t('brands.tab.devices'),
              content: (
                <BrandDevices key={brand.id} brand={brand} catalog={deviceCatalog}
                              onSaved={() => void reload()} />
              ),
            },
            {
              id: 'quota',
              label: t('brands.tab.quota'),
              // Quota and budget are platform decisions: a brand admin sees them, and
              // the server refuses a PUT that carries them.
              content: <BrandQuota key={brand.id} brand={brand} readOnly={brandAdmin}
                                   onSaved={() => void reload()} />,
            },
          ]}
        />
      )}
    </SpaceBetween>
  );
};

export default BrandsPage;
