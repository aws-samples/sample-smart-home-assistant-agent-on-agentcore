// Run with `npm test` (node --test; Node 22 strips the types itself).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  CONTENT_TYPE, TYPING_TTL_MS, canSend, initialState, isAgentTyping, isLive, mapItem,
  mergeMessage, parseHandoffStart, pickHandoff, reduce,
} from '../src/support/agentChatModel.ts';
import type { AgentChatState, ConnectItem } from '../src/support/agentChatModel.ts';

const T0 = '2026-10-02T10:00:00.000Z';
const at = (s: number) => new Date(Date.parse(T0) + s * 1000).toISOString();

function msg(id: string, role: 'AGENT' | 'CUSTOMER' | 'SYSTEM', text: string, s: number,
             ct: string = CONTENT_TYPE.TEXT): ConnectItem {
  return { Id: id, Type: 'MESSAGE', ContentType: ct, Content: text, AbsoluteTime: at(s),
           ParticipantRole: role, DisplayName: role === 'AGENT' ? 'Lily' : 'alice' };
}

function evt(id: string, ct: string, role: string, s: number, name = 'Lily'): ConnectItem {
  return { Id: id, Type: 'EVENT', ContentType: ct, ParticipantRole: role, AbsoluteTime: at(s),
           DisplayName: name };
}

function connected(): AgentChatState {
  let s = reduce(initialState(), { type: 'start', ticketId: 'TK-1' });
  s = reduce(s, { type: 'started', contactId: 'c-1' });
  return reduce(s, { type: 'connected' });
}

function joined(): AgentChatState {
  return reduce(connected(), { type: 'items',
                               items: [evt('j1', CONTENT_TYPE.JOINED, 'AGENT', 5)] });
}

// --- The phases ----------------------------------------------------------------

test('a hand-off goes starting -> connecting -> waiting -> joined -> ended', () => {
  let s = reduce(initialState(), { type: 'start', ticketId: 'TK-1' });
  assert.equal(s.phase, 'starting');
  assert.equal(isLive(s), false, 'nothing to end before Connect answered');
  s = reduce(s, { type: 'started', contactId: 'c-1' });
  assert.equal(s.phase, 'connecting');
  assert.equal(s.contactId, 'c-1');
  assert.equal(canSend(s), false);
  s = reduce(s, { type: 'connected' });
  assert.equal(s.phase, 'waiting');
  assert.equal(canSend(s), true, 'the user can write while queued');
  s = reduce(s, { type: 'items', items: [evt('j1', CONTENT_TYPE.JOINED, 'AGENT', 5)] });
  assert.equal(s.phase, 'joined');
  assert.equal(s.agentName, 'Lily');
  s = reduce(s, { type: 'items', items: [evt('e1', CONTENT_TYPE.CHAT_ENDED, 'SYSTEM', 9)] });
  assert.equal(s.phase, 'ended');
  assert.equal(s.endedBy, 'agent');
  assert.equal(canSend(s), false);
  assert.equal(isLive(s), false);
});

test('the customer joining (that is us) is not an agent joining', () => {
  const s = reduce(connected(), { type: 'items',
                                  items: [evt('j0', CONTENT_TYPE.JOINED, 'CUSTOMER', 1, 'alice')] });
  assert.equal(s.phase, 'waiting');
  assert.equal(s.messages.length, 0);
});

test('an agent leaving puts the chat back to waiting, as a transfer does', () => {
  let s = reduce(joined(), { type: 'items', items: [evt('l1', CONTENT_TYPE.LEFT, 'AGENT', 7)] });
  assert.equal(s.phase, 'waiting');
  assert.equal(s.agentName, '');
  s = reduce(s, { type: 'items', items: [evt('j2', CONTENT_TYPE.JOINED, 'AGENT', 8, 'Max')] });
  assert.equal(s.phase, 'joined');
  assert.equal(s.agentName, 'Max');
  assert.deepEqual(s.messages.map((m) => m.notice), ['joined', 'left', 'joined']);
});

test('ending is idempotent and remembers who ended it', () => {
  let s = reduce(joined(), { type: 'ended', by: 'customer' });
  assert.equal(s.endedBy, 'customer');
  const again = reduce(s, { type: 'items', items: [evt('e1', CONTENT_TYPE.CHAT_ENDED, 'SYSTEM', 9)] });
  assert.equal(again, s);
  // Ended while still queued, by Connect (e.g. the flow found no queue).
  s = reduce(connected(), { type: 'ended' });
  assert.equal(s.endedBy, 'system');
});

test('a failure to connect is an error with the reason; nothing can be sent', () => {
  const s = reduce(reduce(initialState(), { type: 'start', ticketId: 'TK-1' }),
                   { type: 'failed', error: 'denied' });
  assert.equal(s.phase, 'error');
  assert.equal(s.error, 'denied');
  assert.equal(canSend(s), false);
});

test('a dropped socket shows reconnecting until it is back', () => {
  let s = reduce(joined(), { type: 'connectionLost' });
  assert.equal(s.reconnecting, true);
  s = reduce(s, { type: 'connectionRestored' });
  assert.equal(s.reconnecting, false);
  assert.equal(reduce(initialState(), { type: 'connectionLost' }).reconnecting, false);
});

// --- Messages ------------------------------------------------------------------

test('messages are kept by Id and ordered by their own time, not arrival', () => {
  const s = reduce(joined(), { type: 'items', items: [
    msg('m2', 'AGENT', 'second', 20), msg('m1', 'CUSTOMER', 'first', 10),
    msg('m2', 'AGENT', 'second', 20),   // the transcript repeats what the socket gave
  ] });
  assert.deepEqual(s.messages.filter((m) => !m.notice).map((m) => m.id), ['m1', 'm2']);
  assert.deepEqual(s.messages.map((m) => m.role), ['system', 'customer', 'agent']);
});

test('the opening message (the ticket summary) is the customer\'s, from the transcript', () => {
  const s = reduce(connected(), { type: 'items',
                                  items: [msg('m0', 'CUSTOMER', 'the fan grinds', 0)] });
  assert.equal(s.messages[0].role, 'customer');
  assert.equal(s.messages[0].text, 'the fan grinds');
});

test('a send is pending until acknowledged, and its echo does not duplicate it', () => {
  let s = reduce(joined(), { type: 'send', localId: 'local-1', text: 'hello', at: at(30) });
  assert.equal(s.messages.at(-1)!.pending, true);
  s = reduce(s, { type: 'sent', localId: 'local-1', id: 'm9', at: at(31) });
  s = reduce(s, { type: 'items', items: [msg('m9', 'CUSTOMER', 'hello', 31)] });
  const mine = s.messages.filter((m) => m.role === 'customer');
  assert.equal(mine.length, 1);
  assert.equal(mine[0].id, 'm9');
  assert.equal(mine[0].pending, false);
});

test('an echo that arrives before the acknowledgement confirms the pending send', () => {
  let s = reduce(joined(), { type: 'send', localId: 'local-1', text: 'hello', at: at(30) });
  s = reduce(s, { type: 'items', items: [msg('m9', 'CUSTOMER', 'hello', 31)] });
  s = reduce(s, { type: 'sent', localId: 'local-1', id: 'm9', at: at(31) });
  const mine = s.messages.filter((m) => m.role === 'customer');
  assert.deepEqual(mine.map((m) => [m.id, !!m.pending]), [['m9', false]]);
});

test('a failed send is marked, not dropped', () => {
  let s = reduce(joined(), { type: 'send', localId: 'local-1', text: 'hello', at: at(30) });
  s = reduce(s, { type: 'sendFailed', localId: 'local-1' });
  assert.equal(s.messages.at(-1)!.failed, true);
});

test('nothing can be sent before the chat is connected or after it ended', () => {
  const before = reduce(initialState(), { type: 'send', localId: 'l', text: 'x', at: T0 });
  assert.equal(before.messages.length, 0);
  const after = reduce(reduce(joined(), { type: 'ended' }),
                       { type: 'send', localId: 'l', text: 'x', at: T0 });
  assert.equal(after.messages.filter((m) => m.id === 'l').length, 0);
});

test('markdown from the agent is flagged; receipts and acks are ignored', () => {
  assert.equal((mapItem(msg('m', 'AGENT', '**hi**', 1, CONTENT_TYPE.MARKDOWN)) as any).message.markdown, true);
  for (const item of [
    { Id: 'r', Type: 'MESSAGE', ContentType: 'application/vnd.amazonaws.connect.event.message.read' },
    { Id: 'a', Type: 'CONNECTION_ACK', ContentType: 'application/vnd.amazonaws.connect.event.connection.acknowledged' },
    { Type: 'MESSAGE', ContentType: CONTENT_TYPE.TEXT, Content: 'no id' },
  ]) {
    assert.equal(mapItem(item).kind, 'ignore', JSON.stringify(item));
  }
});

test('mergeMessage returns the same list when it already has the message', () => {
  const list = [{ id: 'a', role: 'agent' as const, text: 'x', at: T0 }];
  assert.equal(mergeMessage(list, { ...list[0] }), list);
});

// --- Typing --------------------------------------------------------------------

test('the agent typing shows until their message or the timeout', () => {
  let s = reduce(joined(), { type: 'typing', role: 'AGENT', now: 1000 });
  assert.equal(isAgentTyping(s, 1500), true);
  assert.equal(isAgentTyping(s, 1000 + TYPING_TTL_MS), false);
  s = reduce(s, { type: 'items', items: [msg('m1', 'AGENT', 'hi', 40)] });
  assert.equal(isAgentTyping(s, 1500), false);
  // Our own typing is not shown, and a stale timer does not clear a newer event.
  assert.equal(reduce(joined(), { type: 'typing', role: 'CUSTOMER', now: 1 }).agentTypingAt, 0);
  s = reduce(joined(), { type: 'typing', role: 'AGENT', now: 2000 });
  assert.equal(reduce(s, { type: 'typingExpired', since: 1000 }).agentTypingAt, 2000);
  assert.equal(reduce(s, { type: 'typingExpired', since: 2000 }).agentTypingAt, 0);
});

// --- The hand-off answer -------------------------------------------------------

test('the hand-off answer becomes chat details only when complete', () => {
  const ok = { ticketId: 'TK-1', contactId: 'c', participantId: 'p', participantToken: 't',
               region: 'us-west-2' };
  assert.deepEqual(parseHandoffStart(ok), ok);
  for (const missing of ['contactId', 'participantId', 'participantToken', 'region']) {
    assert.equal(parseHandoffStart({ ...ok, [missing]: '' }), null, missing);
  }
  assert.equal(parseHandoffStart(null), null);
  assert.equal(parseHandoffStart('x'), null);
});

test('the banner offers the newest hand-off the panel is not already handling', () => {
  const list = [{ ticketId: 'TK-2' }, { ticketId: 'TK-1' }];
  assert.equal(pickHandoff(list, '')!.ticketId, 'TK-2');
  assert.equal(pickHandoff(list, 'TK-2')!.ticketId, 'TK-1');
  assert.equal(pickHandoff([], ''), null);
});
