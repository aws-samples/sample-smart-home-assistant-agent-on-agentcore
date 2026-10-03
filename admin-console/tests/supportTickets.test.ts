// Run with `node --test tests/*.test.ts` from admin-console (Node 22 strips the types).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  ALL_BRANDS, brandFilterChoices, effectiveBrand, escalationTimeline, parseTicketList,
  sentimentColor, sentimentTrend, ticketQuery, userLabel,
} from '../src/components/SupportTickets/supportTickets.ts';
import type { SupportTicket } from '../src/components/SupportTickets/supportTickets.ts';

const PLATFORM = { kind: 'platform' as const, brands: [] };
const BRAND_A = { kind: 'brand' as const, brands: ['aws-a'] };
const BRAND_AB = { kind: 'brand' as const, brands: ['aws-a', 'aws-b'] };

function ticket(over: Partial<SupportTicket> = {}): SupportTicket {
  return { ticketId: 'TK-20261002-090000-AAA1', userId: 'sub-alice-123456', email: '',
           brand: 'aws-a', status: 'awaiting_agent', notes: [], ...over };
}

// --- The brand filter ------------------------------------------------------------

test('a platform admin may list every brand or one; a brand admin only their own', () => {
  assert.deepEqual(brandFilterChoices(PLATFORM, ['aws-a', 'aws-b']), [ALL_BRANDS, 'aws-a', 'aws-b']);
  assert.deepEqual(brandFilterChoices(BRAND_A, ['aws-a', 'aws-b']), ['aws-a']);
  assert.deepEqual(brandFilterChoices(BRAND_AB, []), ['aws-a', 'aws-b']);
});

test('a brand admin is locked to their brand whatever is chosen', () => {
  assert.equal(effectiveBrand(PLATFORM, ''), '');
  assert.equal(effectiveBrand(PLATFORM, 'aws-b'), 'aws-b');
  assert.equal(effectiveBrand(BRAND_A, ''), 'aws-a');
  assert.equal(effectiveBrand(BRAND_A, 'aws-b'), 'aws-a');
  assert.equal(effectiveBrand(BRAND_AB, 'aws-b'), 'aws-b');
});

test('the query names only what is set', () => {
  assert.equal(ticketQuery('', ''), '');
  assert.equal(ticketQuery('aws-a', 'with_agent', 50), '?brand=aws-a&status=with_agent&limit=50');
});

// --- Sentiment -------------------------------------------------------------------

test('the trend compares the first and last known sentiment', () => {
  const n = (s: string) => ({ sentiment: s });
  assert.equal(sentimentTrend([n('NEUTRAL'), n('NEGATIVE')]).direction, 'worsening');
  assert.equal(sentimentTrend([n('NEGATIVE'), n('unknown'), n('POSITIVE')]).direction, 'improving');
  assert.equal(sentimentTrend([n('NEGATIVE'), n('NEGATIVE')]).direction, 'steady');
  assert.equal(sentimentTrend([n('NEGATIVE')]).direction, 'steady');
  assert.equal(sentimentTrend([n('unknown')]).direction, 'unknown');
  assert.equal(sentimentTrend([]).direction, 'unknown');
  const tr = sentimentTrend([n('NEGATIVE'), n('NEUTRAL'), n('NEGATIVE')], 2);
  assert.deepEqual(tr.labels, ['NEUTRAL', 'NEGATIVE']);
  assert.equal(tr.negativeCount, 2);
  assert.equal(tr.latest, 'NEGATIVE');
});

test('sentiment colours', () => {
  assert.equal(sentimentColor('NEGATIVE'), 'red');
  assert.equal(sentimentColor('positive'), 'green');
  assert.equal(sentimentColor('MIXED'), 'blue');
  assert.equal(sentimentColor('unknown'), 'grey');
  assert.equal(sentimentColor(undefined), 'grey');
});

// --- Escalation timeline ---------------------------------------------------------

test('the timeline runs opened -> requested -> connected (with the contact) -> ended', () => {
  const steps = escalationTimeline(ticket({
    createdAt: '2026-10-02T09:00:00Z',
    escalation: { reason: 'angry', requestedAt: '2026-10-02T09:05:00Z', sentiment: 'NEGATIVE',
                  contactId: 'c-1', connectedAt: '2026-10-02T09:06:00Z',
                  endedAt: '2026-10-02T09:20:00Z' },
  }));
  assert.deepEqual(steps.map((s) => s.key), ['created', 'requested', 'connected', 'ended']);
  assert.equal(steps[1].detail, 'angry');
  assert.equal(steps[1].sentiment, 'NEGATIVE');
  assert.equal(steps[2].detail, 'c-1');
});

test('a ticket never escalated has only its opening', () => {
  assert.deepEqual(escalationTimeline(ticket({ createdAt: '2026-10-02T09:00:00Z' }))
    .map((s) => s.key), ['created']);
  // The top-level contactId stands in when the escalation lacks it.
  const steps = escalationTimeline(ticket({
    contactId: 'c-9', escalation: { connectedAt: '2026-10-02T09:06:00Z' } }));
  assert.equal(steps[0].detail, 'c-9');
});

// --- The response ----------------------------------------------------------------

test('the list body is read defensively', () => {
  const out = parseTicketList({
    tickets: [
      { ticketId: 'TK-1', userId: 's', email: 'a@x.com', brand: 'aws-a', status: 'open',
        notes: [{ at: 't', text: 'x', sentiment: 'NEGATIVE', score: 0.9 }, null],
        escalation: { requestedAt: 'r' }, contactId: 'c' },
      { userId: 'no ticket id' }, null, 'junk',
    ],
    brand: null, brands: ['aws-a', 7], status: 'open', limit: 50, truncated: true,
  });
  assert.equal(out.tickets.length, 1);
  assert.equal(out.tickets[0].notes.length, 1);
  assert.equal(out.tickets[0].contactId, 'c');
  assert.deepEqual(out.brands, ['aws-a']);
  assert.equal(out.brand, null);
  assert.equal(out.truncated, true);
  assert.deepEqual(parseTicketList(undefined).tickets, []);
});

test('a user is shown by email, else by the start of their sub', () => {
  assert.equal(userLabel({ email: 'a@x.com', userId: 's' }), 'a@x.com');
  assert.equal(userLabel({ email: '', userId: 'sub-alice-123456' }), 'sub-alic…');
  assert.equal(userLabel({ email: '', userId: '' }), '-');
});
