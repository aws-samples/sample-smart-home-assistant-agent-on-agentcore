import React, { useCallback, useEffect, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import CloudscapeBox from '@cloudscape-design/components/box';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import {
  AgentPromptsResponse,
  AgentType,
  BrandInfo,
  deleteAgentPrompt,
  getAgentPrompts,
  saveAgentPrompt,
} from '../../api/adminApi';
import { useI18n } from '../../i18n';
import { PromptEditorCard, promptSeed } from '../PromptEditorCard';

/**
 * The brand's persona: an addendum to the text and voice prompts.
 *
 * Appended, never a replacement — the platform prompt (or the shipped one) still runs
 * first, and it is shown read-only above each editor so the admin writes the persona
 * against what it is appended to. Sub-agent prompts have a brand layer too; they are
 * edited from the Agent Prompt and Agents pages with the brand picked as the scope.
 */
export const BrandPersona: React.FC<{ brand: BrandInfo }> = ({ brand }) => {
  const { t } = useI18n();
  const [prompts, setPrompts] = useState<AgentPromptsResponse | null>(null);
  const [textDraft, setTextDraft] = useState('');
  const [voiceDraft, setVoiceDraft] = useState('');
  const [saving, setSaving] = useState<AgentType | null>(null);
  const [error, setError] = useState('');
  const [success, setSuccess] = useState('');

  const load = useCallback(async () => {
    try {
      const data = await getAgentPrompts(brand.scope);
      setPrompts(data);
      setTextDraft(promptSeed(brand.scope, data.text));
      setVoiceDraft(promptSeed(brand.scope, data.voice));
    } catch (err: any) {
      setError(err?.message || String(err));
    }
  }, [brand.scope]);

  useEffect(() => { void load(); }, [load]);

  const agentLabel = (a: AgentType) => (a === 'text' ? t('prompts.textAgent') : t('prompts.voiceAgent'));

  const save = async (agentType: AgentType) => {
    const draft = agentType === 'text' ? textDraft : voiceDraft;
    if (!draft.trim()) return;
    setSaving(agentType);
    setError('');
    setSuccess('');
    try {
      await saveAgentPrompt(brand.scope, agentType, draft);
      setSuccess(t('prompts.saveSuccess').replace('{agent}', agentLabel(agentType))
        .replace('{scope}', brand.displayName));
      await load();
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setSaving(null);
    }
  };

  const reset = async (agentType: AgentType) => {
    if (!window.confirm(t('prompts.confirmRemoveBrand'))) return;
    setSaving(agentType);
    setError('');
    setSuccess('');
    try {
      await deleteAgentPrompt(brand.scope, agentType);
      setSuccess(t('prompts.revertSuccess').replace('{agent}', agentLabel(agentType))
        .replace('{scope}', brand.displayName));
      await load();
    } catch (err: any) {
      setError(err?.message || String(err));
    } finally {
      setSaving(null);
    }
  };

  return (
    <SpaceBetween size="m">
      {error && <Alert type="error" dismissible onDismiss={() => setError('')}>{error}</Alert>}
      {success && <Alert type="success" dismissible onDismiss={() => setSuccess('')}>{success}</Alert>}
      <CloudscapeBox color="text-body-secondary">{t('brands.persona.hint')}</CloudscapeBox>
      {!prompts ? (
        !error && (
          <CloudscapeBox textAlign="center" padding="l">
            <StatusIndicator type="loading">{t('prompts.loading')}</StatusIndicator>
          </CloudscapeBox>
        )
      ) : (
        <div style={{ display: 'flex', gap: '16px', flexWrap: 'wrap' }}>
          <PromptEditorCard
            agentType="text"
            title={t('prompts.textAgent')}
            hint={t('prompts.textAgentHint')}
            scope={brand.scope}
            record={prompts.text}
            draft={textDraft}
            onChangeDraft={setTextDraft}
            onSave={() => save('text')}
            onDiscard={() => setTextDraft(promptSeed(brand.scope, prompts.text))}
            onReset={() => reset('text')}
            saving={saving === 'text'}
            showOptimizationLink={false}
          />
          <PromptEditorCard
            agentType="voice"
            title={t('prompts.voiceAgent')}
            hint={t('prompts.voiceAgentHint')}
            scope={brand.scope}
            record={prompts.voice}
            draft={voiceDraft}
            onChangeDraft={setVoiceDraft}
            onSave={() => save('voice')}
            onDiscard={() => setVoiceDraft(promptSeed(brand.scope, prompts.voice))}
            onReset={() => reset('voice')}
            saving={saving === 'voice'}
            showOptimizationLink={false}
          />
        </div>
      )}
    </SpaceBetween>
  );
};

export default BrandPersona;
