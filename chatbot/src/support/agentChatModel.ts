/**
 * The human-agent chat panel, as data: its states, and what each Amazon Connect
 * item means to it.
 *
 * Pure and dependency-free so `node --test` can load it: the panel component feeds
 * it events (the hand-off call, ChatJS callbacks, the user's sends) and renders the
 * state it returns. Nothing here knows about React, ChatJS or the network.
 *
 *   idle -> starting -> connecting -> waiting -> joined -> ended
 *                 \           \           \         \
 *                  `-----------`-----------`---------`--> error (start or connect failed)
 *
 *   starting    POST /sessions?action=support-handoff-start in flight
 *   connecting  ChatJS `connect()` in flight
 *   waiting     connected, in the brand's queue, no agent yet
 *   joined      an agent accepted the chat
 *   ended       the chat is over (agent, customer or Connect ended it)
 *
 * Connect delivers websocket items out of order and repeats them (the transcript
 * fetch after a reconnect returns what onMessage already gave), so messages are
 * kept by Id and sorted by their own timestamp, never appended blindly.
 */

export type AgentChatPhase =
  | 'idle' | 'starting' | 'connecting' | 'waiting' | 'joined' | 'ended' | 'error';

export type ChatRole = 'agent' | 'customer' | 'system';

export interface AgentChatMessage {
  /** Connect's item Id, or `local-<n>` until the send is acknowledged. */
  id: string;
  role: ChatRole;
  text: string;
  /** ISO time, Connect's AbsoluteTime when known. */
  at: string;
  displayName?: string;
  markdown?: boolean;
  /** A customer message sent but not yet acknowledged by Connect. */
  pending?: boolean;
  failed?: boolean;
  /** A line the panel wrote itself (agent joined / left), not a chat message. */
  notice?: 'joined' | 'left' | 'ended';
}

export interface AgentChatState {
  phase: AgentChatPhase;
  ticketId: string;
  contactId: string;
  /** Display name of the agent who joined, "" before one has. */
  agentName: string;
  /** When the agent last sent a typing event (ms), or 0. */
  agentTypingAt: number;
  messages: AgentChatMessage[];
  error: string;
  /** Websocket dropped; ChatJS is reconnecting. */
  reconnecting: boolean;
  endedBy: '' | 'agent' | 'customer' | 'system';
}

/** The subset of a Connect Participant Service `Item` (and ChatJS event data) used here. */
export interface ConnectItem {
  Id?: string;
  Type?: string;
  ContentType?: string;
  Content?: string;
  AbsoluteTime?: string;
  DisplayName?: string;
  ParticipantRole?: string;
  Attachments?: Array<{ AttachmentName?: string }>;
}

export type AgentChatEvent =
  | { type: 'start'; ticketId: string }
  | { type: 'started'; contactId: string }
  | { type: 'connected' }
  | { type: 'failed'; error: string }
  | { type: 'items'; items: ConnectItem[] }
  | { type: 'typing'; role?: string; now: number }
  | { type: 'typingExpired'; since: number }
  | { type: 'send'; localId: string; text: string; at: string }
  | { type: 'sent'; localId: string; id?: string; at?: string }
  | { type: 'sendFailed'; localId: string }
  | { type: 'connectionLost' }
  | { type: 'connectionRestored' }
  | { type: 'ended'; by?: 'agent' | 'customer' | 'system' }
  | { type: 'reset' };

export const CONTENT_TYPE = {
  TEXT: 'text/plain',
  MARKDOWN: 'text/markdown',
  JOINED: 'application/vnd.amazonaws.connect.event.participant.joined',
  LEFT: 'application/vnd.amazonaws.connect.event.participant.left',
  CHAT_ENDED: 'application/vnd.amazonaws.connect.event.chat.ended',
  TYPING: 'application/vnd.amazonaws.connect.event.typing',
} as const;

/** How long an agent's typing event keeps the indicator on, without a new one. */
export const TYPING_TTL_MS = 6000;

/** The customer-to-agent chat message limit is 16,384 bytes; a send box this long
 *  stays well inside it in any script (4 bytes per character at most). */
export const MAX_MESSAGE_CHARS = 4000;

export function initialState(): AgentChatState {
  return {
    phase: 'idle', ticketId: '', contactId: '', agentName: '', agentTypingAt: 0,
    messages: [], error: '', reconnecting: false, endedBy: '',
  };
}

/** Whether the chat is live: the user can type and the panel should not be closed
 *  without ending it. */
export function isLive(state: AgentChatState): boolean {
  return state.phase === 'connecting' || state.phase === 'waiting' || state.phase === 'joined';
}

export function canSend(state: AgentChatState): boolean {
  return state.phase === 'waiting' || state.phase === 'joined';
}

export function isAgentTyping(state: AgentChatState, now: number): boolean {
  return state.phase === 'joined' && state.agentTypingAt > 0
    && now - state.agentTypingAt < TYPING_TTL_MS;
}

function role(raw?: string): ChatRole {
  if (raw === 'AGENT') return 'agent';
  if (raw === 'CUSTOMER') return 'customer';
  return 'system';
}

export type MappedItem =
  | { kind: 'message'; message: AgentChatMessage }
  | { kind: 'joined'; name: string; at: string; id: string }
  | { kind: 'left'; name: string; at: string; id: string }
  | { kind: 'ended'; at: string }
  | { kind: 'ignore' };

/** What one Connect item means to the panel. Only the agent's joins and leaves
 *  matter: the customer's own join, receipts and connection acks do not. */
export function mapItem(item: ConnectItem): MappedItem {
  const at = item.AbsoluteTime || '';
  const id = item.Id || '';
  const type = item.Type || '';
  const ct = item.ContentType || '';
  if (type === 'MESSAGE' && (ct === CONTENT_TYPE.TEXT || ct === CONTENT_TYPE.MARKDOWN)) {
    if (!id) return { kind: 'ignore' };
    return {
      kind: 'message',
      message: {
        id, role: role(item.ParticipantRole), text: item.Content || '', at,
        displayName: item.DisplayName, markdown: ct === CONTENT_TYPE.MARKDOWN,
      },
    };
  }
  if (type === 'ATTACHMENT' && id) {
    const names = (item.Attachments || []).map((a) => a.AttachmentName || '').filter(Boolean);
    return {
      kind: 'message',
      message: { id, role: role(item.ParticipantRole), text: `📎 ${names.join(', ') || 'attachment'}`,
                 at, displayName: item.DisplayName },
    };
  }
  if (type === 'EVENT') {
    if (ct === CONTENT_TYPE.CHAT_ENDED) return { kind: 'ended', at };
    if (item.ParticipantRole === 'AGENT' && ct === CONTENT_TYPE.JOINED) {
      return { kind: 'joined', name: item.DisplayName || '', at, id };
    }
    if (item.ParticipantRole === 'AGENT' && ct === CONTENT_TYPE.LEFT) {
      return { kind: 'left', name: item.DisplayName || '', at, id };
    }
  }
  return { kind: 'ignore' };
}

function byTime(a: AgentChatMessage, b: AgentChatMessage): number {
  // Pending sends carry the browser's clock; Connect's are authoritative. An
  // unparseable time sorts last rather than throwing the list out of order.
  const ta = Date.parse(a.at);
  const tb = Date.parse(b.at);
  return (Number.isNaN(ta) ? Infinity : ta) - (Number.isNaN(tb) ? Infinity : tb);
}

/** Add or confirm one message: by Id, else (for our own echo) the pending send with
 *  the same text, else append. Returns the same array when nothing changed. */
export function mergeMessage(list: AgentChatMessage[], msg: AgentChatMessage): AgentChatMessage[] {
  if (list.some((m) => m.id === msg.id)) return list;
  if (msg.role === 'customer') {
    const i = list.findIndex((m) => m.pending && m.role === 'customer' && m.text === msg.text);
    if (i >= 0) {
      const next = list.slice();
      next[i] = { ...msg, pending: false };
      return next.sort(byTime);
    }
  }
  return [...list, msg].sort(byTime);
}

function notice(id: string, kind: 'joined' | 'left' | 'ended', name: string, at: string): AgentChatMessage {
  return { id: `notice-${kind}-${id || at}`, role: 'system', text: name, at, notice: kind };
}

function applyItem(state: AgentChatState, item: ConnectItem): AgentChatState {
  const mapped = mapItem(item);
  switch (mapped.kind) {
    case 'message': {
      const messages = mergeMessage(state.messages, mapped.message);
      // A message from the agent ends their typing.
      const typing = mapped.message.role === 'agent' ? 0 : state.agentTypingAt;
      return messages === state.messages && typing === state.agentTypingAt
        ? state : { ...state, messages, agentTypingAt: typing };
    }
    case 'joined': {
      const messages = mergeMessage(state.messages, notice(mapped.id, 'joined', mapped.name, mapped.at));
      const phase = state.phase === 'ended' || state.phase === 'error' ? state.phase : 'joined';
      return { ...state, messages, phase, agentName: mapped.name || state.agentName };
    }
    case 'left': {
      const messages = mergeMessage(state.messages, notice(mapped.id, 'left', mapped.name, mapped.at));
      // Back to waiting: a transfer brings another agent; an agent ending the chat
      // is followed by chat.ended.
      const phase = state.phase === 'joined' ? 'waiting' : state.phase;
      return { ...state, messages, phase, agentName: '', agentTypingAt: 0 };
    }
    case 'ended':
      return endChat(state, 'system', mapped.at);
    default:
      return state;
  }
}

function endChat(state: AgentChatState, by: 'agent' | 'customer' | 'system', at?: string): AgentChatState {
  if (state.phase === 'ended') return state;
  // Who ended it: the customer if they pressed End; else the agent, if one ever
  // joined (an agent ending the chat leaves first, then the chat ends); else Connect.
  const agentWasThere = state.messages.some((m) => m.notice === 'joined');
  const endedBy = by === 'customer' ? 'customer' : (agentWasThere ? 'agent' : by);
  const when = at || new Date().toISOString();
  return {
    ...state, phase: 'ended', endedBy, agentTypingAt: 0, reconnecting: false,
    messages: mergeMessage(state.messages, notice('chat', 'ended', '', when)),
  };
}

export function reduce(state: AgentChatState, event: AgentChatEvent): AgentChatState {
  switch (event.type) {
    case 'start':
      return { ...initialState(), phase: 'starting', ticketId: event.ticketId };
    case 'started':
      return state.phase === 'starting'
        ? { ...state, phase: 'connecting', contactId: event.contactId } : state;
    case 'connected':
      return state.phase === 'connecting' ? { ...state, phase: 'waiting', reconnecting: false } : state;
    case 'failed':
      return state.phase === 'ended' ? state : { ...state, phase: 'error', error: event.error };
    case 'items': {
      let next = state;
      for (const item of event.items) next = applyItem(next, item);
      return next;
    }
    case 'typing':
      if (event.role !== 'AGENT' || state.phase !== 'joined') return state;
      return { ...state, agentTypingAt: event.now };
    case 'typingExpired':
      return state.agentTypingAt === event.since ? { ...state, agentTypingAt: 0 } : state;
    case 'send':
      if (!canSend(state)) return state;
      return {
        ...state,
        messages: [...state.messages, {
          id: event.localId, role: 'customer', text: event.text, at: event.at, pending: true,
        }],
      };
    case 'sent': {
      const i = state.messages.findIndex((m) => m.id === event.localId);
      if (i < 0) return state; // the echo already confirmed it
      if (event.id && state.messages.some((m) => m.id === event.id)) {
        // The echo arrived under the real id first: drop the local copy.
        return { ...state, messages: state.messages.filter((m) => m.id !== event.localId) };
      }
      const next = state.messages.slice();
      next[i] = { ...next[i], id: event.id || next[i].id, at: event.at || next[i].at, pending: false };
      return { ...state, messages: next.sort(byTime) };
    }
    case 'sendFailed':
      return {
        ...state,
        messages: state.messages.map((m) => (m.id === event.localId
          ? { ...m, pending: false, failed: true } : m)),
      };
    case 'connectionLost':
      return isLive(state) ? { ...state, reconnecting: true } : state;
    case 'connectionRestored':
      return { ...state, reconnecting: false };
    case 'ended':
      return endChat(state, event.by || 'system');
    case 'reset':
      return initialState();
    default:
      return state;
  }
}

// ---------------------------------------------------------------------------
// The hand-off answer, and what survives a page reload
// ---------------------------------------------------------------------------

export interface ChatDetails {
  ticketId: string;
  contactId: string;
  participantId: string;
  participantToken: string;
  region: string;
}

/** The hand-off route's 200 body as chat details, or null when it is not one. */
export function parseHandoffStart(body: unknown): ChatDetails | null {
  if (!body || typeof body !== 'object') return null;
  const b = body as Record<string, unknown>;
  const str = (k: string) => (typeof b[k] === 'string' ? (b[k] as string) : '');
  const out = {
    ticketId: str('ticketId'), contactId: str('contactId'), participantId: str('participantId'),
    participantToken: str('participantToken'), region: str('region'),
  };
  return out.contactId && out.participantId && out.participantToken && out.region ? out : null;
}

/** The newest hand-off the server offers that the panel is not already handling. */
export function pickHandoff<T extends { ticketId: string }>(
  handoffs: readonly T[], activeTicketId: string,
): T | null {
  return handoffs.find((h) => h.ticketId && h.ticketId !== activeTicketId) || null;
}
