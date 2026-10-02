// Run with `npm test` (node --test; Node 22 strips the types itself).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  bearerSubprotocols, voiceSocketTarget, tokenExpiresSoon, WS_BEARER_SENTINEL, WS_TOKEN_LIMIT,
} from '../src/api/wsBearer.ts';

function jwt(payload: object): string {
  const b = (o: object) => Buffer.from(JSON.stringify(o)).toString('base64url');
  return `${b({ alg: 'RS256', kid: 'k' })}.${b(payload)}.sig`;
}

test('the subprotocol pair carries the base64url token and the sentinel', () => {
  const token = jwt({ sub: 's', exp: 9999999999 });
  const [carrier, sentinel] = bearerSubprotocols(token);
  assert.equal(sentinel, WS_BEARER_SENTINEL);
  assert.ok(carrier.startsWith(`${WS_BEARER_SENTINEL}.`));
  const encoded = carrier.slice(WS_BEARER_SENTINEL.length + 1);
  assert.match(encoded, /^[A-Za-z0-9_-]+$/);
  assert.equal(Buffer.from(encoded, 'base64url').toString(), token);
});

test('an oversize token fails loudly instead of as a silent close 1006', () => {
  const huge = jwt({ sub: 's', groups: 'x'.repeat(WS_TOKEN_LIMIT) });
  assert.throws(() => bearerSubprotocols(huge), /too large/);
});

test('the voice target puts the session id in the query and the token in protocols', () => {
  const t = voiceSocketTarget({
    agentRuntimeArn: 'arn:aws:bedrock-agentcore:us-west-2:1:runtime/v-1',
    region: 'us-west-2', idToken: jwt({ sub: 's' }), sessionId: 'sess-123',
  });
  assert.ok(t.url.startsWith('wss://bedrock-agentcore.us-west-2.amazonaws.com/runtimes/arn%3Aaws'));
  assert.ok(t.url.includes('X-Amzn-Bedrock-AgentCore-Runtime-Session-Id=sess-123'));
  assert.ok(!t.url.includes('eyJ'), 'the token must not ride in the URL');
  assert.equal(t.protocols.length, 2);
});

test('expiry check', () => {
  const now = Math.floor(Date.now() / 1000);
  assert.equal(tokenExpiresSoon(jwt({ exp: now + 3600 })), false);
  assert.equal(tokenExpiresSoon(jwt({ exp: now + 30 })), true);
  assert.equal(tokenExpiresSoon('garbage'), true);
});
