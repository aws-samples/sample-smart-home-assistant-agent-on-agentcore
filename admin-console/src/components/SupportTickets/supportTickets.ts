/**
 * The Support Tickets page, as data: the ticket shape GET /support/tickets returns,
 * and the derived views the page shows (sentiment trend, escalation timeline, the
 * brand filter a role may use).
 *
 * No runtime imports, so `node --test` can load it (admin-console/tests).
 */
import type { AdminRole } from '../../auth/roles';

export const TICKET_STATUSES = [
  'open', 'in_progress', 'awaiting_agent', 'with_agent', 'agent_closed', 'resolved',
] as const;
export type TicketStatus = (typeof TICKET_STATUSES)[number];

export const TICKET_CATEGORIES = ['fault', 'complaint', 'consultation', 'return'] as const;

export interface TicketNote {
  at?: string;
  text?: string;
  /** Comprehend's label of the USER's words that turn: POSITIVE/NEGATIVE/NEUTRAL/MIXED, or unknown. */
  sentiment?: string;
  score?: number | null;
}

export interface TicketEscalation {
  reason?: string;
  requestedAt?: string;
  sentiment?: string;
  score?: number | null;
  contactId?: string;
  connectedAt?: string;
  endedAt?: string;
}

export interface SupportTicket {
  ticketId: string;
  userId: string;
  /** For display only; "" when the directory had none. */
  email: string;
  brand: string;
  status: string;
  category?: string;
  deviceId?: string;
  summary?: string;
  notes: TicketNote[];
  escalation?: TicketEscalation | null;
  contactId?: string | null;
  createdAt?: string;
  updatedAt?: string;
}

export interface SupportTicketList {
  tickets: SupportTicket[];
  /** The brand listed, or null for every brand. */
  brand: string | null;
  brands: string[];
  status: string | null;
  limit: number;
  /** More tickets matched than `limit`. */
  truncated: boolean;
}

/** The body of GET /support/tickets, defensively: a field of the wrong shape is
 *  dropped rather than allowed to throw inside a table cell. */
export function parseTicketList(body: unknown): SupportTicketList {
  const b = (body && typeof body === 'object' ? body : {}) as Record<string, unknown>;
  const str = (v: unknown) => (typeof v === 'string' ? v : '');
  const tickets = (Array.isArray(b.tickets) ? b.tickets : [])
    .filter((x): x is Record<string, unknown> => !!x && typeof x === 'object'
      && typeof (x as Record<string, unknown>).ticketId === 'string')
    .map((x) => ({
      ticketId: str(x.ticketId),
      userId: str(x.userId),
      email: str(x.email),
      brand: str(x.brand),
      status: str(x.status),
      category: str(x.category) || undefined,
      deviceId: str(x.deviceId) || undefined,
      summary: str(x.summary) || undefined,
      notes: (Array.isArray(x.notes) ? x.notes : [])
        .filter((n): n is TicketNote => !!n && typeof n === 'object'),
      escalation: x.escalation && typeof x.escalation === 'object'
        ? (x.escalation as TicketEscalation) : null,
      contactId: str(x.contactId) || null,
      createdAt: str(x.createdAt) || undefined,
      updatedAt: str(x.updatedAt) || undefined,
    }));
  return {
    tickets,
    brand: typeof b.brand === 'string' ? b.brand : null,
    brands: Array.isArray(b.brands) ? b.brands.filter((x): x is string => typeof x === 'string') : [],
    status: typeof b.status === 'string' ? b.status : null,
    limit: typeof b.limit === 'number' ? b.limit : tickets.length,
    truncated: b.truncated === true,
  };
}

// ---------------------------------------------------------------------------
// Sentiment
// ---------------------------------------------------------------------------

export type BadgeColor = 'red' | 'green' | 'grey' | 'blue';

export function sentimentColor(label?: string): BadgeColor {
  switch ((label || '').toUpperCase()) {
    case 'NEGATIVE': return 'red';
    case 'POSITIVE': return 'green';
    case 'MIXED': return 'blue';
    default: return 'grey';
  }
}

const RANK: Record<string, number> = { NEGATIVE: -1, MIXED: 0, NEUTRAL: 0, POSITIVE: 1 };

export type TrendDirection = 'worsening' | 'improving' | 'steady' | 'unknown';

export interface SentimentTrend {
  /** The last `max` notes' labels, oldest first (unknown kept, so gaps show). */
  labels: string[];
  /** First known vs last known label of the whole history. */
  direction: TrendDirection;
  negativeCount: number;
  latest: string;
}

export function sentimentTrend(notes: readonly TicketNote[], max = 8): SentimentTrend {
  const labels = notes.map((n) => (n.sentiment || 'unknown').toUpperCase());
  const known = labels.filter((l) => l in RANK);
  let direction: TrendDirection = 'unknown';
  if (known.length === 1) direction = 'steady';
  if (known.length >= 2) {
    const delta = RANK[known[known.length - 1]] - RANK[known[0]];
    direction = delta < 0 ? 'worsening' : delta > 0 ? 'improving' : 'steady';
  }
  return {
    labels: labels.slice(-max),
    direction,
    negativeCount: labels.filter((l) => l === 'NEGATIVE').length,
    latest: known.length ? known[known.length - 1] : 'UNKNOWN',
  };
}

// ---------------------------------------------------------------------------
// Escalation timeline
// ---------------------------------------------------------------------------

export interface TimelineStep {
  key: 'created' | 'requested' | 'connected' | 'ended';
  at: string;
  /** The escalation reason (requested), or the Connect contact id (connected). */
  detail?: string;
  sentiment?: string;
}

/** The ticket's life as dated steps, in time order: opened, hand-off requested,
 *  agent chat connected (with its Connect contactId), chat ended. */
export function escalationTimeline(ticket: SupportTicket): TimelineStep[] {
  const esc = ticket.escalation || {};
  const steps: TimelineStep[] = [];
  if (ticket.createdAt) steps.push({ key: 'created', at: ticket.createdAt });
  if (esc.requestedAt) {
    steps.push({ key: 'requested', at: esc.requestedAt, detail: esc.reason, sentiment: esc.sentiment });
  }
  const contactId = esc.contactId || ticket.contactId || undefined;
  if (esc.connectedAt) steps.push({ key: 'connected', at: esc.connectedAt, detail: contactId });
  if (esc.endedAt) steps.push({ key: 'ended', at: esc.endedAt, detail: contactId });
  return steps.sort((a, b) => Date.parse(a.at) - Date.parse(b.at));
}

// ---------------------------------------------------------------------------
// Filters
// ---------------------------------------------------------------------------

/** '' = every brand, which only a platform admin may ask for. */
export const ALL_BRANDS = '';

/** The brands the filter offers: every brand plus "all" for a platform admin; only
 *  their own (never "all") for a brand admin — the server refuses any other. */
export function brandFilterChoices(role: AdminRole, brandIds: readonly string[]): string[] {
  if (role.kind === 'platform') return [ALL_BRANDS, ...brandIds];
  return [...role.brands];
}

/** The brand actually requested: as chosen for a platform admin; for a brand admin
 *  the chosen one when it is theirs, else their first. */
export function effectiveBrand(role: AdminRole, chosen: string): string {
  if (role.kind === 'platform') return chosen;
  return role.brands.includes(chosen) ? chosen : (role.brands[0] || '');
}

export function ticketQuery(brand: string, status: string, limit?: number): string {
  const qs = new URLSearchParams();
  if (brand) qs.set('brand', brand);
  if (status) qs.set('status', status);
  if (limit) qs.set('limit', String(limit));
  const s = qs.toString();
  return s ? `?${s}` : '';
}

/** A short label for a user: their email, else the start of their sub. */
export function userLabel(t: Pick<SupportTicket, 'email' | 'userId'>): string {
  return t.email || (t.userId ? `${t.userId.slice(0, 8)}…` : '-');
}
