import React, { useCallback, useEffect, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import CloudscapeBox from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import CloudscapeHeader from '@cloudscape-design/components/header';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Table from '@cloudscape-design/components/table';
import Toggle from '@cloudscape-design/components/toggle';
import {
  BrandInfo,
  SkillItem,
  getUserSkillPolicy,
  listSkills,
  unlessForbidden,
  updateUserSkillPolicy,
} from '../../api/adminApi';
import { useI18n } from '../../i18n';
import { useResizableTables, WrapCell, TEXT_COL_MAX, W_NAME, W_WIDE } from '../tableColumns';

/**
 * Platform skills the brand switches off.
 *
 * Skills merge platform ∪ brand ∪ user, and the brand's and user's disabled lists
 * are both subtracted after the merge, so a skill off here is off for every user of
 * the brand and no user setting brings it back. Two platform skills carry tools
 * (browser-use, code-interpreter), so switching them off removes the tool too.
 * The brand's own skills are imported on the Skills page with the brand as the scope.
 */
export const BrandSkillPolicy: React.FC<{ brand: BrandInfo }> = ({ brand }) => {
  const { t } = useI18n();
  const resizable = useResizableTables();
  const [platformSkills, setPlatformSkills] = useState<SkillItem[]>([]);
  const [brandSkillCount, setBrandSkillCount] = useState(0);
  // A brand administrator may not be served the platform's skill list; the table is
  // then empty for a reason the page states, not because the platform has none.
  const [platformHidden, setPlatformHidden] = useState(false);
  const [disabled, setDisabled] = useState<string[]>([]);
  const [saved, setSaved] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [globals, own, policy] = await Promise.all([
        unlessForbidden(listSkills('__global__'), null),
        listSkills(brand.scope),
        getUserSkillPolicy(brand.scope),
      ]);
      setPlatformHidden(globals === null);
      setPlatformSkills([...(globals || [])].sort((a, b) => a.skillName.localeCompare(b.skillName)));
      setBrandSkillCount(own.length);
      setDisabled(policy.disabledSkills || []);
      setSaved(policy.disabledSkills || []);
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setLoading(false);
    }
  }, [brand.scope]);

  useEffect(() => { void load(); }, [load]);

  const dirty = JSON.stringify([...disabled].sort()) !== JSON.stringify([...saved].sort());

  const save = async () => {
    setSaving(true);
    setError('');
    setSuccess('');
    try {
      const result = await updateUserSkillPolicy(brand.scope, disabled);
      setDisabled(result.disabledSkills || []);
      setSaved(result.disabledSkills || []);
      setSuccess(t('skills.policySaved').replace('{user}', brand.displayName));
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setSaving(false);
    }
  };

  const enabledCount = platformSkills.filter((s) => !disabled.includes(s.skillName)).length;

  return (
    <Container
      header={
        <CloudscapeHeader
          variant="h2"
          description={t('brands.skills.hint')}
          counter={`(${enabledCount}/${platformSkills.length})`}
          actions={
            <Button variant="primary" loading={saving} disabled={!dirty} onClick={save}>
              {t('skills.savePolicy')}
            </Button>
          }
        >
          {t('brands.skills.title')}
        </CloudscapeHeader>
      }
    >
      <SpaceBetween size="m">
        {error && <Alert type="error" dismissible onDismiss={() => setError('')}>{error}</Alert>}
        {success && <Alert type="success" dismissible onDismiss={() => setSuccess('')}>{success}</Alert>}
        <CloudscapeBox color="text-body-secondary">
          {t('brands.skills.ownCount', { n: brandSkillCount, brand: brand.displayName })}
        </CloudscapeBox>
        {platformHidden && (
          <CloudscapeBox color="text-body-secondary">{t('roles.platformLayerHidden')}</CloudscapeBox>
        )}
        <Table
          variant="embedded"
          contentDensity="compact"
          loading={loading}
          loadingText={t('skills.loading')}
          items={platformSkills}
          trackBy="skillName"
          {...resizable<SkillItem>('brand-skill-policy', [
            { id: 'name', width: W_NAME, header: t('skills.colName'), cell: (s) => s.skillName },
            { id: 'description', width: TEXT_COL_MAX, header: t('skills.colDescription'),
              cell: (s) => <WrapCell>{s.description}</WrapCell> },
            { id: 'tools', width: W_WIDE, header: t('skills.colTools'),
              cell: (s) => (s.allowedTools || []).join(', ') || '-' },
            {
              id: 'enabled', header: t('skills.colEnabledForBrand'),
              cell: (s) => {
                const on = !disabled.includes(s.skillName);
                return (
                  <Toggle
                    checked={on}
                    onChange={({ detail }) => setDisabled((prev) => (detail.checked
                      ? prev.filter((n) => n !== s.skillName)
                      : [...prev, s.skillName]))}
                  >
                    {on ? t('skills.enabledForUser') : t('brands.skills.disabledForBrand')}
                  </Toggle>
                );
              },
            },
          ])}
          empty={<CloudscapeBox textAlign="center" padding="m">{t('skills.noGlobalSkills')}</CloudscapeBox>}
        />
      </SpaceBetween>
    </Container>
  );
};

export default BrandSkillPolicy;
