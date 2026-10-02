/**
 * One scope's tool grants: the platform, a brand, or one user.
 *
 * The gateway decides with Cedar, layered: a tool is permitted when the platform, the
 * caller's brand OR the caller allows it, and refused when the caller's brand or the
 * caller denies it — a forbid wins, so a brand block cannot be undone by a user allow.
 * A tool nobody permits is denied by default. So below the platform each tool has three
 * states, and only three:
 *
 *     Inherit   no statement at this layer; whatever the layers above decide
 *     Allow     a permit at this layer
 *     Block     a forbid at this layer, which no allow anywhere can undo
 *
 * The platform has no Block (there is no less specific layer to override), so it is a
 * plain list of allowed tools.
 *
 * The Effective column is computed here from the same rule (api/configLayers.ts) so an
 * admin sees the result of a change before saving it. If the API's own `effective` for
 * the saved state disagrees with that computation, the page says so instead of trusting
 * either silently. A save whose Cedar policies do not all become ACTIVE is an error that
 * stays on screen with the failing tools, never a success.
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import Badge from '@cloudscape-design/components/badge';
import CloudscapeBox from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Checkbox from '@cloudscape-design/components/checkbox';
import Container from '@cloudscape-design/components/container';
import CloudscapeHeader from '@cloudscape-design/components/header';
import SegmentedControl from '@cloudscape-design/components/segmented-control';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import {
  BrandInfo,
  FailedToolPolicy,
  GatewayTool,
  ToolPermissions,
  ToolPolicyFailedError,
  getUserPermissions,
  updateUserPermissions,
} from '../../api/adminApi';
import {
  Layer,
  ToolGrantState,
  ToolLayerGrants,
  effectiveTools,
  layerOf,
  setToolGrantState,
  toolGrantState,
  toolVerdict,
} from '../../api/configLayers';
import { useI18n } from '../../i18n';
import { useResizableTables, WrapCell, TEXT_COL_MAX, W_BADGE, W_NAME, W_WIDE, W_XWIDE } from '../tableColumns';

interface Props {
  /** `__global__`, `__brand_<id>__` or a user's sub. */
  scope: string;
  title: React.ReactNode;
  description?: React.ReactNode;
  /** Tool metadata (description, source, consumers). Names the API lists that are
   *  missing here are still shown, with no description. */
  tools: GatewayTool[];
  brands: BrandInfo[];
  /** Shown as a Back button when the editor replaces a list. */
  onClose?: () => void;
  onSaved?: (message: string) => void;
}

interface Row {
  name: string;
  meta?: GatewayTool;
}

const EMPTY: ToolLayerGrants = { allowedTools: [], deniedTools: [] };

const sorted = (xs: string[]) => [...xs].sort();
const sameList = (a: string[], b: string[]) => JSON.stringify(sorted(a)) === JSON.stringify(sorted(b));

export const ToolGrantsEditor: React.FC<Props> = ({
  scope, title, description, tools, brands, onClose, onSaved,
}) => {
  const { t } = useI18n();
  const resizable = useResizableTables();
  const layer: Layer = layerOf(scope);
  const [perms, setPerms] = useState<ToolPermissions | null>(null);
  const [draft, setDraft] = useState<ToolLayerGrants>(EMPTY);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [failed, setFailed] = useState<FailedToolPolicy[]>([]);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const p = await getUserPermissions(scope);
      setPerms(p);
      setDraft({ allowedTools: sorted(p.allowedTools), deniedTools: sorted(p.deniedTools) });
      setError('');
    } catch (err: any) {
      setError(err?.message || String(err));
      setPerms(null);
    } finally {
      setLoading(false);
    }
  }, [scope]);

  useEffect(() => { void load(); }, [load]);

  const rows: Row[] = useMemo(() => {
    const names = new Set<string>();
    const out: Row[] = [];
    for (const meta of tools) {
      // Built-in tools are not Cedar-governed: they come and go with the skill
      // that declares them (Skills page), and the API refuses to save a grant for
      // a name no gateway exposes.
      if (meta.source === 'builtin') continue;
      if (names.has(meta.name)) continue;
      names.add(meta.name);
      out.push({ name: meta.name, meta });
    }
    for (const name of perms?.available || []) {
      if (names.has(name)) continue;
      names.add(name);
      out.push({ name });
    }
    return out;
  }, [tools, perms]);

  const platformAllowed = perms?.inherited.platform || [];
  const brandLayer = perms?.inherited.brand || null;
  const brandName = (id: string) => brands.find((b) => b.id === id)?.displayName || id;

  /** The verdict for one tool with `grants` as this scope's layer. */
  const verdictWith = useCallback((tool: string, grants: ToolLayerGrants) => {
    if (layer === 'platform') return toolVerdict(tool, grants.allowedTools, null, null);
    if (layer === 'brand') return toolVerdict(tool, platformAllowed, grants, null);
    return toolVerdict(tool, platformAllowed, brandLayer, grants);
  }, [layer, platformAllowed, brandLayer]);

  const saved: ToolLayerGrants = perms
    ? { allowedTools: perms.allowedTools, deniedTools: perms.deniedTools }
    : EMPTY;
  const dirty = !sameList(draft.allowedTools, saved.allowedTools)
    || !sameList(draft.deniedTools, saved.deniedTools);

  const names = rows.map((r) => r.name);
  const effectiveDraft = names.filter((n) => verdictWith(n, draft).allowed);
  // The console's reading of the SAVED state, against the API's own. They agree when
  // both implement the same Cedar rule; a disagreement means one of them is wrong,
  // and that is worth a warning rather than a silent preference for either.
  const localSaved = layer === 'platform'
    ? effectiveTools(names, saved.allowedTools, null, null)
    : layer === 'brand'
      ? effectiveTools(names, platformAllowed, saved, null)
      : effectiveTools(names, platformAllowed, brandLayer, saved);
  const apiSaved = perms?.effective;
  const disagrees = !!perms && apiSaved !== undefined
    && !sameList(apiSaved.filter((n) => names.includes(n)), localSaved);

  const setState = (tool: string, state: ToolGrantState) =>
    setDraft((prev) => setToolGrantState(prev, tool, state));

  const handleSave = async () => {
    setSaving(true);
    setError('');
    setFailed([]);
    try {
      await updateUserPermissions(
        scope,
        draft.allowedTools,
        layer === 'platform' ? [] : draft.deniedTools,
      );
      onSaved?.(t('tools.saved'));
      await load();
    } catch (err: any) {
      if (err instanceof ToolPolicyFailedError) {
        setFailed(err.failedPolicies);
        // The row may be written while Cedar still enforces the old policy, so the
        // page reloads what was stored rather than keeping the draft as if saved.
        await load();
      }
      setError(err?.message || String(err));
    } finally {
      setSaving(false);
    }
  };

  const stateLabel = (state: ToolGrantState) =>
    state === 'allow' ? t('tools.stateAllow') : state === 'block' ? t('tools.stateBlock') : t('tools.stateInherit');

  const layerLabel = (l: Layer) =>
    l === 'platform' ? t('tools.layerPlatform')
      : l === 'brand' ? (brandLayer?.id ? brandName(brandLayer.id) : t('tools.layerBrand'))
        : t('tools.layerUser');

  const inheritedCell = (tool: string) => {
    const platform = platformAllowed.includes(tool);
    return (
      <SpaceBetween direction="horizontal" size="xxs">
        <Badge color={platform ? 'green' : 'grey'}>
          {t('tools.layerPlatform')}: {platform ? t('tools.stateAllow') : '—'}
        </Badge>
        {layer === 'user' && (brandLayer ? (() => {
          const st = toolGrantState(brandLayer, tool);
          return (
            <Badge color={st === 'allow' ? 'green' : st === 'block' ? 'red' : 'grey'}>
              {brandName(brandLayer.id)}: {st === 'inherit' ? '—' : stateLabel(st)}
            </Badge>
          );
        })() : <Badge color="grey">{t('tools.noBrand')}</Badge>)}
      </SpaceBetween>
    );
  };

  const effectiveCell = (tool: string) => {
    const now = verdictWith(tool, draft);
    const before = verdictWith(tool, saved);
    const changed = !!perms && now.allowed !== before.allowed;
    const why = now.forbiddenBy.length
      ? t('tools.blockedBy', { layers: now.forbiddenBy.map(layerLabel).join(', ') })
      : now.permittedBy.length
        ? t('tools.allowedBy', { layers: now.permittedBy.map(layerLabel).join(', ') })
        : t('tools.nobodyAllows');
    return (
      <SpaceBetween direction="horizontal" size="xxs">
        {now.allowed
          ? <StatusIndicator type="success">{t('tools.effectiveAllowed')}</StatusIndicator>
          : <StatusIndicator type="stopped">{t('tools.effectiveDenied')}</StatusIndicator>}
        <CloudscapeBox variant="small" color="text-body-secondary">{why}</CloudscapeBox>
        {changed && <Badge color="blue">{t('tools.changed')}</Badge>}
      </SpaceBetween>
    );
  };

  const toolCell = (row: Row) => (
    <SpaceBetween size="xxs">
      <SpaceBetween direction="horizontal" size="xxs">
        <b>{row.name}</b>
        {row.meta?.source === 'builtin'
          ? <Badge color="green">{t('users.toolSourceBuiltin')}</Badge>
          : row.meta ? <Badge color="blue">{t('users.toolSourceGateway')}</Badge> : null}
      </SpaceBetween>
      {row.meta?.description && (
        <CloudscapeBox variant="small" color="text-body-secondary">
          <WrapCell>{row.meta.description}</WrapCell>
        </CloudscapeBox>
      )}
    </SpaceBetween>
  );

  const columns = layer === 'platform'
    ? [
        { id: 'tool', width: W_XWIDE, header: t('tools.colTool'), cell: toolCell },
        {
          id: 'allowed', width: W_NAME, header: t('tools.colPlatformAllowed'),
          cell: (row: Row) => (
            <Checkbox
              checked={draft.allowedTools.includes(row.name)}
              onChange={({ detail }) => setState(row.name, detail.checked ? 'allow' : 'inherit')}
            >
              {draft.allowedTools.includes(row.name) ? t('tools.stateAllow') : t('tools.notAllowed')}
            </Checkbox>
          ),
        },
        {
          id: 'consumers', header: t('tools.colConsumers'), width: TEXT_COL_MAX,
          cell: (row: Row) => <WrapCell>{(row.meta?.consumers || []).join(', ') || '-'}</WrapCell>,
        },
      ]
    : [
        { id: 'tool', width: W_XWIDE, header: t('tools.colTool'), cell: toolCell },
        { id: 'inherited', width: W_WIDE, header: t('tools.colInherited'), cell: (row: Row) => inheritedCell(row.name) },
        {
          id: 'state', width: W_WIDE,
          header: layer === 'brand' ? t('tools.colThisBrand') : t('tools.colThisUser'),
          cell: (row: Row) => (
            <SegmentedControl
              selectedId={toolGrantState(draft, row.name)}
              onChange={({ detail }) => setState(row.name, detail.selectedId as ToolGrantState)}
              label={row.name}
              options={[
                { id: 'inherit', text: t('tools.stateInherit') },
                { id: 'allow', text: t('tools.stateAllow') },
                { id: 'block', text: t('tools.stateBlock') },
              ]}
            />
          ),
        },
        { id: 'effective', width: W_WIDE, header: t('tools.colEffective'), cell: (row: Row) => effectiveCell(row.name) },
        {
          id: 'consumers', header: t('tools.colConsumers'), width: W_BADGE,
          cell: (row: Row) => <WrapCell>{(row.meta?.consumers || []).join(', ') || '-'}</WrapCell>,
        },
      ];

  return (
    <Container
      header={
        <CloudscapeHeader
          variant="h2"
          description={description}
          counter={perms ? `(${effectiveDraft.length}/${rows.length})` : undefined}
          actions={
            <SpaceBetween direction="horizontal" size="xs">
              {onClose && <Button onClick={onClose}>{t('tools.back')}</Button>}
              {layer === 'platform' ? (
                <>
                  <Button disabled={!perms}
                          onClick={() => setDraft({ allowedTools: sorted(names), deniedTools: [] })}>
                    {t('users.selectAll')}
                  </Button>
                  <Button disabled={!perms} onClick={() => setDraft(EMPTY)}>
                    {t('users.deselectAll')}
                  </Button>
                </>
              ) : (
                <Button disabled={!perms} onClick={() => setDraft(EMPTY)}>
                  {t('tools.inheritAll')}
                </Button>
              )}
              <Button onClick={() => perms && setDraft({
                allowedTools: sorted(perms.allowedTools), deniedTools: sorted(perms.deniedTools),
              })} disabled={!dirty}>
                {t('tools.discard')}
              </Button>
              <Button variant="primary" loading={saving} disabled={!dirty || !perms} onClick={handleSave}>
                {t('users.savePermissions')}
              </Button>
            </SpaceBetween>
          }
        >
          {title}
        </CloudscapeHeader>
      }
    >
      <SpaceBetween size="m">
        {error && (
          <Alert type="error" dismissible onDismiss={() => { setError(''); setFailed([]); }}
                 header={failed.length ? t('tools.policyFailedHeader') : undefined}>
            <SpaceBetween size="xs">
              <span>{error}</span>
              {failed.length > 0 && (
                <ul style={{ margin: 0, paddingLeft: 18 }}>
                  {failed.map((f, i) => (
                    <li key={`${f.tool}-${i}`}>
                      <code>{f.tool || '?'}</code> {f.status ? <b>{f.status}</b> : null} {f.reason}
                    </li>
                  ))}
                </ul>
              )}
              {failed.length > 0 && <span>{t('tools.policyFailedHint')}</span>}
            </SpaceBetween>
          </Alert>
        )}
        {disagrees && (
          <Alert type="warning" header={t('tools.disagreeHeader')}>
            {t('tools.disagree', {
              api: (apiSaved || []).join(', ') || '—',
              local: localSaved.join(', ') || '—',
            })}
          </Alert>
        )}
        {perms && layer === 'user' && effectiveDraft.length === 0 && (
          <Alert type="warning">{t('tools.noEffectiveTools')}</Alert>
        )}
        {perms && layer === 'user' && !brandLayer && (
          <Alert type="info">{t('tools.unboundUser')}</Alert>
        )}
        <Table
          variant="embedded"
          loading={loading}
          loadingText={t('common.loading')}
          items={perms ? rows : []}
          trackBy="name"
          {...resizable<Row>(`tool-grants-${layer}`, columns)}
          empty={
            <CloudscapeBox textAlign="center" padding="m">
              <b>{t('users.noTools')}</b>
            </CloudscapeBox>
          }
        />
      </SpaceBetween>
    </Container>
  );
};

export default ToolGrantsEditor;
