import React, { useCallback, useEffect, useMemo, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import Badge from '@cloudscape-design/components/badge';
import CloudscapeBox from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Checkbox from '@cloudscape-design/components/checkbox';
import Container from '@cloudscape-design/components/container';
import CloudscapeHeader from '@cloudscape-design/components/header';
import Modal from '@cloudscape-design/components/modal';
import SegmentedControl from '@cloudscape-design/components/segmented-control';
import SpaceBetween from '@cloudscape-design/components/space-between';
import Spinner from '@cloudscape-design/components/spinner';
import {
  A2AAvailableAgent,
  BrandInfo,
  getUserA2APermissions,
  unlessForbidden,
  updateUserA2APermissions,
} from '../../api/adminApi';
import {
  AgentGrantState,
  Grants,
  agentGrantState,
  canonicalGrants,
  effectiveGrants,
  narrows,
} from '../../api/configLayers';
import { useI18n } from '../../i18n';

/**
 * Which sub-agents a brand's users may reach, per sub-agent:
 *
 *     Inherit platform   no key: whatever the platform grants, now or later
 *     Allow              the brand's own skill list, REPLACING the platform's
 *     Block              `[]`: nobody in the brand, whatever the platform grants
 *
 * A user's own entry still replaces the brand's (SubAgent Policy page). Granted
 * through the token claim, so a change reaches a user at their next sign-in; a save
 * that narrows access is confirmed first, as on the SubAgent Policy page.
 */
export const BrandSubAgents: React.FC<{ brand: BrandInfo }> = ({ brand }) => {
  const { t } = useI18n();
  const [agents, setAgents] = useState<A2AAvailableAgent[]>([]);
  const [catalogError, setCatalogError] = useState('');
  const [platform, setPlatform] = useState<Grants>({});
  const [draft, setDraft] = useState<Grants>({});
  const [saved, setSaved] = useState<Grants>({});
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const own = await getUserA2APermissions(brand.scope);
      setAgents(own.availableAgents || []);
      setCatalogError(own.catalogError || '');
      setDraft(own.a2aGrants || {});
      setSaved(own.a2aGrants || {});
      // The brand response carries the platform's grants; read them separately only
      // from a backend that does not.
      // A brand administrator is not served `__global__`; without the platform layer
      // the preview treats it as empty rather than failing the section.
      setPlatform(own.globalGrants
        ?? (await unlessForbidden(getUserA2APermissions('__global__'), null))?.a2aGrants
        ?? {});
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setLoading(false);
    }
  }, [brand.scope]);

  useEffect(() => { void load(); }, [load]);

  const dirty = canonicalGrants(draft, 'brand') !== canonicalGrants(saved, 'brand');
  const narrowing = useMemo(
    () => narrows(effectiveGrants(platform, saved), effectiveGrants(platform, draft)),
    [platform, saved, draft],
  );

  const setState = (agent: A2AAvailableAgent, state: AgentGrantState) => {
    setDraft((prev) => {
      const next = { ...prev };
      if (state === 'inherit') {
        delete next[agent.recordId];
      } else if (state === 'block') {
        next[agent.recordId] = [];
      } else {
        // Start an Allow from what the brand had, else what it inherited, else every
        // skill — so switching to Allow never silently means "nothing".
        const current = prev[agent.recordId] || [];
        const inherited = platform[agent.recordId] || [];
        next[agent.recordId] = current.length ? current
          : inherited.length ? [...inherited] : agent.skills.map((s) => s.id);
      }
      return next;
    });
  };

  const toggleSkill = (recordId: string, skillId: string, on: boolean) => {
    setDraft((prev) => {
      const current = prev[recordId] || [];
      // Unticking the last skill leaves `[]`, which is a block — the same thing the
      // key means everywhere else, rather than a fourth state.
      const next = on ? [...new Set([...current, skillId])].sort() : current.filter((s) => s !== skillId);
      return { ...prev, [recordId]: next };
    });
  };

  const doSave = async () => {
    setConfirm(false);
    setSaving(true);
    setError('');
    setSuccess('');
    try {
      // Sent as-is: at a brand `[]` is a block and must survive the save.
      const sync = await updateUserA2APermissions(brand.scope, draft);
      setSaved(draft);
      if (sync && !sync.ok) {
        setError(t('subagent.syncFailed').replace('{error}', sync.error || (sync.errors || []).join('; ')));
      } else {
        const out = (sync?.signedOut || []).length;
        setSuccess(out
          ? t('subagent.savedAndSignedOut').replace('{n}', String(out))
          : t('brands.subAgents.saved', { brand: brand.displayName }));
      }
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setSaving(false);
    }
  };

  const effective = effectiveGrants(platform, draft);

  return (
    <Container
      header={
        <CloudscapeHeader
          variant="h2"
          description={t('brands.subAgents.hint')}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              <Button disabled={!dirty} onClick={() => setDraft(saved)}>{t('tools.discard')}</Button>
              <Button variant="primary" loading={saving} disabled={!dirty}
                      onClick={() => (narrowing ? setConfirm(true) : doSave())}>
                {t('subagent.save')}
              </Button>
            </SpaceBetween>
          }
        >
          {t('brands.subAgents.title')}
        </CloudscapeHeader>
      }
    >
      <SpaceBetween size="m">
        {error && <Alert type="error" dismissible onDismiss={() => setError('')}>{error}</Alert>}
        {success && <Alert type="success" dismissible onDismiss={() => setSuccess('')}>{success}</Alert>}
        {catalogError && (
          <Alert type="warning" header={t('subagent.catalogFailedTitle')}>
            {t('subagent.catalogFailed').replace('{error}', catalogError)}
          </Alert>
        )}
        {loading ? (
          <CloudscapeBox textAlign="center" padding="l"><Spinner /></CloudscapeBox>
        ) : agents.length === 0 ? (
          <CloudscapeBox color="text-body-secondary">
            {catalogError ? t('subagent.noneBecauseError') : t('subagent.none')}
          </CloudscapeBox>
        ) : (
          <div className="perm-a2a-list">
            {agents.map((agent) => {
              const state = agentGrantState(draft, agent.recordId);
              const platformSkills = platform[agent.recordId];
              const result = effective[agent.recordId] || [];
              return (
                <div key={agent.recordId} className="perm-a2a-agent">
                  <div className="perm-a2a-agent-header" style={{ cursor: 'default', flexWrap: 'wrap', gap: 8 }}>
                    <span className="perm-a2a-name">{agent.name}</span>
                    <span className="perm-a2a-count">
                      {platformSkills === undefined
                        ? t('brands.subAgents.platformNone')
                        : platformSkills.length === 0
                          ? t('brands.subAgents.platformBlocked')
                          : t('brands.subAgents.platformGrants', {
                              n: platformSkills.length, total: agent.skills.length,
                            })}
                    </span>
                    <SegmentedControl
                      selectedId={state}
                      label={agent.name}
                      onChange={({ detail }) => setState(agent, detail.selectedId as AgentGrantState)}
                      options={[
                        { id: 'inherit', text: t('brands.subAgents.inherit') },
                        { id: 'allow', text: t('tools.stateAllow') },
                        { id: 'block', text: t('tools.stateBlock') },
                      ]}
                    />
                    {result.length === 0
                      ? <Badge color={state === 'block' ? 'red' : 'grey'}>{t('brands.subAgents.noAccess')}</Badge>
                      : <Badge color="green">
                          {t('brands.subAgents.effective', { n: result.length, total: agent.skills.length })}
                        </Badge>}
                  </div>
                  {state === 'allow' && (
                    <div className="perm-a2a-skills">
                      <SpaceBetween size="xs">
                        <Button
                          variant="inline-link"
                          onClick={() => setDraft((prev) => ({
                            ...prev, [agent.recordId]: agent.skills.map((s) => s.id).sort(),
                          }))}
                        >
                          {t('brands.subAgents.allSkills')}
                        </Button>
                        {agent.skills.map((skill) => (
                          <Checkbox
                            key={skill.id}
                            checked={(draft[agent.recordId] || []).includes(skill.id)}
                            onChange={({ detail }) => toggleSkill(agent.recordId, skill.id, detail.checked)}
                            description={skill.description}
                          >
                            <code>{skill.id}</code>
                          </Checkbox>
                        ))}
                      </SpaceBetween>
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </SpaceBetween>

      <Modal
        visible={confirm}
        onDismiss={() => setConfirm(false)}
        header={t('subagent.confirmTitle')}
        footer={
          <CloudscapeBox float="right">
            <SpaceBetween direction="horizontal" size="xs">
              <Button onClick={() => setConfirm(false)}>{t('subagent.cancel')}</Button>
              <Button variant="primary" loading={saving} onClick={doSave}>{t('subagent.confirmSave')}</Button>
            </SpaceBetween>
          </CloudscapeBox>
        }
      >
        {t('brands.subAgents.confirm', { brand: brand.displayName })}
      </Modal>
    </Container>
  );
};

export default BrandSubAgents;
