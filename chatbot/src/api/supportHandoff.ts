import { getIdToken } from '../auth/CognitoAuth';
import { getConfig } from '../config';
import { ChatDetails, parseHandoffStart } from '../support/agentChatModel';

/**
 * The hand-off from the AI to a human agent (spec 2026-10-02-customer-service-agent
 * §2.4-2.5).
 *
 * The customer-service sub-agent only marks a ticket `awaiting_agent`. The chatbot
 * asks, after every turn, whether the user has one; the user presses "connect"; and
 * THIS call asks the admin API to start the Amazon Connect chat. The participant
 * token comes back to the browser and goes nowhere else — never through a model.
 *
 * Both ride `/sessions?action=…`, the admin API's user-facing routes ahead of its
 * admin gate, and send no user id: the server reads the caller and their brand from
 * the verified token.
 */

export interface SupportHandoff {
  ticketId: string;
  category?: string;
  deviceId?: string;
  summary?: string;
  requestedAt?: string;
}

/** A refusal from the hand-off route, with the server's code (`ContactCenterNotConfigured`…). */
export class HandoffError extends Error {
  constructor(message: string, readonly status: number, readonly code: string) {
    super(message);
    this.name = 'HandoffError';
  }
}

function adminApiBase(): string {
  const url = getConfig().adminApiUrl;
  return url.endsWith('/') ? url.slice(0, -1) : url;
}

export async function fetchSupportHandoffs(): Promise<SupportHandoff[]> {
  const base = adminApiBase();
  if (!base) return [];
  const token = await getIdToken();
  const res = await fetch(`${base}/sessions?action=support-handoffs`, {
    headers: { Authorization: `Bearer ${token}` },
  });
  if (!res.ok) throw new Error(`support hand-offs unavailable (${res.status})`);
  const body = await res.json();
  return Array.isArray(body.handoffs)
    ? body.handoffs.filter((h: any) => h && typeof h.ticketId === 'string')
    : [];
}

export async function startSupportHandoff(ticketId: string): Promise<ChatDetails> {
  const token = await getIdToken();
  const res = await fetch(`${adminApiBase()}/sessions?action=support-handoff-start`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json' },
    body: JSON.stringify({ ticketId }),
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new HandoffError(body.message || body.error || `hand-off failed (${res.status})`,
                           res.status, body.error || '');
  }
  const details = parseHandoffStart(body);
  if (!details) throw new HandoffError('the hand-off answered no chat details', 502, '');
  return details;
}
