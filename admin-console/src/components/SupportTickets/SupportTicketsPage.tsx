/**
 * Assess → Support Tickets: the after-sales tickets the customer-service sub-agent
 * opened, read-only (spec 2026-10-02-customer-service-agent-design.md §2.5).
 *
 * A list (brand, user, status, category, device, updated, sentiment trend) and the
 * detail of one ticket: every description with the sentiment of the user's own
 * words, and the escalation timeline down to the Amazon Connect contact id — the
 * id an operator looks up in Connect to find the agent's side of the chat.
 *
 * A platform admin filters by brand or sees all of them; a brand admin is locked to
 * their own brand(s) (the server forces the same, roles.ts mirrors it).
 */
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import Alert from '@cloudscape-design/components/alert';
import Badge from '@cloudscape-design/components/badge';
import Box from '@cloudscape-design/components/box';
import Button from '@cloudscape-design/components/button';
import Container from '@cloudscape-design/components/container';
import FormField from '@cloudscape-design/components/form-field';
import Header from '@cloudscape-design/components/header';
import KeyValuePairs from '@cloudscape-design/components/key-value-pairs';
import Select from '@cloudscape-design/components/select';
import SpaceBetween from '@cloudscape-design/components/space-between';
import StatusIndicator, { StatusIndicatorProps } from '@cloudscape-design/components/status-indicator';
import Table from '@cloudscape-design/components/table';
import { listSupportTickets } from '../../api/adminApi';
import { useRole } from '../../auth/RoleContext';
import { isBrandAdmin } from '../../auth/roles';
import { useI18n } from '../../i18n';
import { BrandBadge } from '../Brands/BrandBadge';
import { useBrands } from '../Brands/useBrands';
import {
  ALL_BRANDS, SupportTicket, TICKET_STATUSES, brandFilterChoices, effectiveBrand,
  escalationTimeline, sentimentColor, sentimentTrend, userLabel,
} from './supportTickets';

const STATUS_TYPE: Record<string, StatusIndicatorProps.Type> = {
  open: 'pending',
  in_progress: 'in-progress',
  awaiting_agent: 'warning',
  with_agent: 'info',
  agent_closed: 'stopped',
  resolved: 'success',
};

function when(iso?: string): string {
  if (!iso) return '-';
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

const SentimentDots: React.FC<{ labels: string[] }> = ({ labels }) => (
  <span style={{ display: 'inline-flex', gap: 3, alignItems: 'center' }} aria-hidden>
    {labels.map((l, i) => {
      const c = sentimentColor(l);
      const bg = c === 'red' ? '#d91515' : c === 'green' ? '#037f0c' : c === 'blue' ? '#0972d3' : '#8d99a8';
      return <span key={i} title={l} style={{ width: 9, height: 9, borderRadius: '50%', background: bg, display: 'inline-block' }} />;
    })}
  </span>
);

const SupportTicketsPage: React.FC = () => {
  const { t } = useI18n();
  const role = useRole();
  const brandAdmin = isBrandAdmin(role);
  const { brands } = useBrands();
  const [chosenBrand, setChosenBrand] = useState<string>(ALL_BRANDS);
  const [status, setStatus] = useState('');
  const [tickets, setTickets] = useState<SupportTicket[]>([]);
  const [truncated, setTruncated] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [selectedId, setSelectedId] = useState('');

  const brand = effectiveBrand(role, chosenBrand);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const out = await listSupportTickets(brand, status);
      setTickets(out.tickets);
      setTruncated(out.truncated);
      setError('');
    } catch (err: any) {
      setError(err?.message || String(err));
      setTickets([]);
    } finally {
      setLoading(false);
    }
  }, [brand, status]);

  useEffect(() => { void load(); }, [load]);

  const brandOptions = useMemo(() => brandFilterChoices(role, brands.map((b) => b.id)).map((id) => ({
    value: id,
    label: id === ALL_BRANDS ? t('support.allBrands') : (brands.find((b) => b.id === id)?.displayName || id),
  })), [role, brands, t]);
  const statusOptions = [{ value: '', label: t('support.allStatuses') },
    ...TICKET_STATUSES.map((s) => ({ value: s, label: t(`support.status.${s}`) }))];

  const selected = tickets.find((x) => x.ticketId === selectedId) || null;

  const statusCell = (s: string) => (
    <StatusIndicator type={STATUS_TYPE[s] || 'info'}>{t(`support.status.${s}`)}</StatusIndicator>
  );

  return (
    <SpaceBetween size="l">
      <Table
        variant="full-page"
        loading={loading}
        loadingText={t('support.loading')}
        items={tickets}
        trackBy="ticketId"
        selectionType="single"
        selectedItems={selected ? [selected] : []}
        onSelectionChange={({ detail }) => setSelectedId(detail.selectedItems[0]?.ticketId || '')}
        header={
          <Header
            variant="h1"
            counter={`(${tickets.length}${truncated ? '+' : ''})`}
            description={t('support.desc')}
            actions={<Button iconName="refresh" loading={loading} onClick={() => void load()}>{t('common.refresh')}</Button>}
          >
            {t('support.title')}
          </Header>
        }
        filter={
          <SpaceBetween direction="horizontal" size="s">
            <FormField label={t('support.brand')}>
              <div style={{ minWidth: 200 }}>
                <Select
                  selectedOption={brandOptions.find((o) => o.value === brand) ?? brandOptions[0] ?? null}
                  onChange={({ detail }) => setChosenBrand((detail.selectedOption.value as string) ?? '')}
                  options={brandOptions}
                  disabled={brandAdmin && brandOptions.length <= 1}
                />
              </div>
            </FormField>
            <FormField label={t('support.statusFilter')}>
              <div style={{ minWidth: 200 }}>
                <Select
                  selectedOption={statusOptions.find((o) => o.value === status) ?? statusOptions[0]}
                  onChange={({ detail }) => setStatus((detail.selectedOption.value as string) ?? '')}
                  options={statusOptions}
                />
              </div>
            </FormField>
          </SpaceBetween>
        }
        empty={
          error ? <Alert type="error" header={t('support.loadFailed')}>{error}</Alert>
            : <Box textAlign="center" color="text-body-secondary">{t('support.none')}</Box>
        }
        columnDefinitions={[
          { id: 'ticket', header: t('support.colTicket'), cell: (x) => <code>{x.ticketId}</code> },
          { id: 'brand', header: t('support.colBrand'), cell: (x) => <BrandBadge brand={x.brand} brands={brands} /> },
          { id: 'user', header: t('support.colUser'), cell: (x) => <span title={x.userId}>{userLabel(x)}</span> },
          { id: 'status', header: t('support.colStatus'), cell: (x) => statusCell(x.status) },
          { id: 'category', header: t('support.colCategory'), cell: (x) => (x.category ? t(`support.category.${x.category}`) : '-') },
          { id: 'device', header: t('support.colDevice'), cell: (x) => x.deviceId || '-' },
          { id: 'updated', header: t('support.colUpdated'), cell: (x) => when(x.updatedAt) },
          {
            id: 'sentiment', header: t('support.colSentiment'), cell: (x) => {
              const tr = sentimentTrend(x.notes);
              return (
                <SpaceBetween direction="horizontal" size="xxs" alignItems="center">
                  <SentimentDots labels={tr.labels} />
                  <Box variant="small" color="text-body-secondary">{t(`support.trend.${tr.direction}`)}</Box>
                </SpaceBetween>
              );
            },
          },
        ]}
      />

      {selected && (
        <Container header={
          <Header variant="h2" description={selected.summary}
                  actions={<Button variant="icon" iconName="close" ariaLabel={t('support.closeDetail')}
                                   onClick={() => setSelectedId('')} />}>
            {t('support.detailTitle', { id: selected.ticketId })}
          </Header>
        }>
          <SpaceBetween size="l">
            <KeyValuePairs columns={4} items={[
              { label: t('support.colBrand'), value: <BrandBadge brand={selected.brand} brands={brands} /> },
              { label: t('support.colUser'), value: <span title={selected.userId}>{userLabel(selected)}</span> },
              { label: t('support.colStatus'), value: statusCell(selected.status) },
              { label: t('support.colCategory'), value: selected.category ? t(`support.category.${selected.category}`) : '-' },
              { label: t('support.colDevice'), value: selected.deviceId || '-' },
              { label: t('support.created'), value: when(selected.createdAt) },
              { label: t('support.colUpdated'), value: when(selected.updatedAt) },
              { label: t('support.contactId'), value: selected.contactId ? <code>{selected.contactId}</code> : '-' },
            ]} />

            <SpaceBetween size="xs">
              <Box variant="h3">{t('support.notesTitle')}</Box>
              {selected.notes.length === 0 ? (
                <Box color="text-body-secondary">{t('support.noNotes')}</Box>
              ) : selected.notes.map((n, i) => (
                <div key={i} style={{ display: 'flex', gap: 12, alignItems: 'flex-start' }}>
                  <div style={{ minWidth: 150 }}>
                    <Box variant="small" color="text-body-secondary">{when(n.at)}</Box>
                  </div>
                  <Badge color={sentimentColor(n.sentiment)}>
                    {(n.sentiment || 'unknown').toUpperCase()}
                    {typeof n.score === 'number' ? ` ${n.score.toFixed(2)}` : ''}
                  </Badge>
                  <div style={{ flex: 1, whiteSpace: 'pre-wrap' }}>{n.text}</div>
                </div>
              ))}
            </SpaceBetween>

            <SpaceBetween size="xs">
              <Box variant="h3">{t('support.timelineTitle')}</Box>
              {escalationTimeline(selected).map((step) => (
                <div key={step.key} style={{ display: 'flex', gap: 12, alignItems: 'baseline' }}>
                  <div style={{ minWidth: 150 }}>
                    <Box variant="small" color="text-body-secondary">{when(step.at)}</Box>
                  </div>
                  <b>{t(`support.timeline.${step.key}`)}</b>
                  {step.sentiment && <Badge color={sentimentColor(step.sentiment)}>{step.sentiment}</Badge>}
                  {step.detail && (step.key === 'requested'
                    ? <span>{step.detail}</span>
                    : <span>{t('support.contactId')}: <code>{step.detail}</code></span>)}
                </div>
              ))}
              {!selected.escalation && <Box color="text-body-secondary">{t('support.notEscalated')}</Box>}
            </SpaceBetween>
          </SpaceBetween>
        </Container>
      )}
    </SpaceBetween>
  );
};

export default SupportTicketsPage;
