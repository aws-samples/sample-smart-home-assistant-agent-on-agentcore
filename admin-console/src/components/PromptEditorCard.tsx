import React from 'react';
import Alert from '@cloudscape-design/components/alert';
import CloudscapeBox from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import CloudscapeHeader from '@cloudscape-design/components/header';
import Link from '@cloudscape-design/components/link';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Textarea from '@cloudscape-design/components/textarea';
import { AgentType, PromptRecord } from '../api/adminApi';
import { effectivePrompt, inheritedPrompt, layerOf } from '../api/configLayers';
import { useI18n } from '../i18n';

/**
 * One agent's prompt at one scope: platform, brand or user.
 *
 * Shared by the Prompt tab, the agent detail page and the Brands page, so the three
 * cannot drift on what a scope's text does. The rule they all show is the agent's:
 * the platform text REPLACES the shipped prompt, and a brand's then a user's text is
 * APPENDED to it. Below the platform the editor therefore shows, read-only, exactly
 * what the addendum is appended to — the composed layers above it, which for a user
 * includes their brand's persona.
 */
export interface PromptEditorCardProps {
  agentType: AgentType;
  title: string;
  hint: string;
  /**
   * Editor height. Defaulted from the agent's prompt size rather than fixed:
   * the voice prompt is a dozen lines and the orchestrator's is ten times that,
   * so one height is either cramped or mostly blank.
   */
  rows?: number;
  scope: string;
  record: PromptRecord;
  draft: string;
  onChangeDraft: (value: string) => void;
  onSave: () => void;
  onDiscard: () => void;
  onReset: () => void;
  saving: boolean;
  /** Hidden on the Brands page, which is not where an optimisation run starts. */
  showOptimizationLink?: boolean;
}

export const PROMPT_TEXTAREA_STYLE: React.CSSProperties = {
  width: '100%',
  fontFamily: 'ui-monospace, Menlo, Consolas, monospace',
  fontSize: '13px',
  lineHeight: '1.5',
  padding: '12px',
  background: '#151515',
  color: '#eaeaea',
  border: '1px solid #2a2a2a',
  borderRadius: '4px',
  resize: 'vertical',
  boxSizing: 'border-box',
};

/** The draft a scope's editor starts from: at the platform with no override, the
 *  shipped prompt (so an admin edits what actually runs); elsewhere the saved addendum. */
export function promptSeed(scope: string, record: PromptRecord): string {
  return layerOf(scope) === 'platform' && !record.isOverride ? record.builtinDefault : record.body;
}

export const PromptEditorCard: React.FC<PromptEditorCardProps> = ({
  agentType,
  title,
  hint,
  rows,
  scope,
  record,
  draft,
  onChangeDraft,
  onSave,
  onDiscard,
  onReset,
  saving,
  showOptimizationLink = true,
}) => {
  const { t } = useI18n();
  const layer = layerOf(scope);
  const isPlatform = layer === 'platform';
  // "Dirty" = the draft differs from what the admin was shown to start with.
  const dirty = draft !== promptSeed(scope, record);
  const inherited = isPlatform ? '' : inheritedPrompt(record, layer);

  const badge = isPlatform
    ? record.isOverride
      ? <StatusIndicator type="success">{t('prompts.badgeGlobalCustom')}</StatusIndicator>
      : <StatusIndicator type="stopped">{t('prompts.badgeGlobalDefault')}</StatusIndicator>
    : layer === 'brand'
      ? record.isOverride
        ? <StatusIndicator type="success">{t('prompts.badgeBrandSet')}</StatusIndicator>
        : <StatusIndicator type="stopped">{t('prompts.badgeBrandEmpty')}</StatusIndicator>
      : record.isOverride
        ? <StatusIndicator type="success">{t('prompts.badgeUserSet')}</StatusIndicator>
        : <StatusIndicator type="stopped">{t('prompts.badgeUserEmpty')}</StatusIndicator>;

  const editorRows = rows ?? (isPlatform
    ? agentType === 'voice' ? 12 : 18
    : agentType === 'voice' ? 8 : 10);

  return (
    <div style={{ flex: '1 1 0', minWidth: '320px' }}>
      <Container
        header={
          <CloudscapeHeader variant="h3" description={hint} actions={badge}>
            {title}
          </CloudscapeHeader>
        }
      >
        <SpaceBetween size="m">
          {!isPlatform && (
            <FormField
              label={layer === 'brand' ? t('prompts.inheritedLabelBrand') : t('prompts.inheritedLabelUser')}
              description={layer === 'brand' ? t('prompts.inheritedHintBrand') : t('prompts.inheritedHintUser')}
            >
              <Textarea
                value={inherited || t('prompts.globalBaseEmpty')}
                readOnly
                spellcheck={false}
                rows={6}
              />
            </FormField>
          )}
          <FormField
            label={isPlatform ? undefined
              : layer === 'brand' ? t('prompts.brandAddendumLabel') : t('prompts.userAddendumLabel')}
            description={isPlatform ? undefined
              : layer === 'brand' ? t('prompts.brandAddendumHint') : t('prompts.userAddendumHint')}
          >
            <Textarea
              value={draft}
              onChange={({ detail }) => onChangeDraft(detail.value)}
              spellcheck={false}
              rows={editorRows}
            />
          </FormField>

          <SpaceBetween direction="horizontal" size="xs">
            <Button
              variant="primary"
              onClick={onSave}
              disabled={!dirty || saving || !draft.trim()}
              loading={saving}
            >
              {t('prompts.save')}
            </Button>
            <Button onClick={onDiscard} disabled={!dirty}>
              {t('prompts.revert')}
            </Button>
            {record.isOverride && (
              <Button onClick={onReset} disabled={saving}>
                {isPlatform ? t('prompts.revertToDefault') : t('prompts.removeOverride')}
              </Button>
            )}
          </SpaceBetween>

          {record.updatedAt && record.isOverride && (
            <CloudscapeBox color="text-body-secondary" fontSize="body-s">
              {t('prompts.lastEdited')} {new Date(record.updatedAt).toLocaleString()}
              {record.updatedBy ? ` · ${t('prompts.lastEditedBy')} ${record.updatedBy}` : ''}
            </CloudscapeBox>
          )}

          {!isPlatform && (
            <details>
              <summary style={{ cursor: 'pointer', fontWeight: 600, fontSize: 13 }}>
                {t('prompts.effectivePreview')}
              </summary>
              <pre
                style={{
                  ...PROMPT_TEXTAREA_STYLE,
                  minHeight: '140px',
                  maxHeight: '300px',
                  overflow: 'auto',
                  whiteSpace: 'pre-wrap',
                  wordBreak: 'break-word',
                  marginTop: '6px',
                }}
              >
                {effectivePrompt(record, layer, draft)}
              </pre>
            </details>
          )}

          {showOptimizationLink && (
            <Alert type="info" header={t('prompts.optimizationCardTitle')}>
              {t('prompts.optimizationCardDesc')}{' '}
              <Link onFollow={(e) => {
                e.preventDefault();
                window.location.hash = '#/optimization';
              }} href="#/optimization">
                {t('prompts.optimizationCardLink')}
              </Link>
            </Alert>
          )}
        </SpaceBetween>
      </Container>
    </div>
  );
};

export default PromptEditorCard;
