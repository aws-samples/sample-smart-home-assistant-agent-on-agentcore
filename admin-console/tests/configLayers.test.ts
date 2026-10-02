// Run with `node --test tests/*.test.ts` from admin-console (Node 22 strips the types).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  PLATFORM_SCOPE, DEFAULT_BRAND, brandScope, brandOfScope, isBrandScope, layerOf,
  agentGrantState, effectiveGrants, grantSource, narrows, canonicalGrants,
  toolGrantState, setToolGrantState, toolVerdict, effectiveTools,
  inheritedPrompt, effectivePrompt, mostSpecific,
} from '../src/api/configLayers.ts';

test('scope keys follow shared/config_layers.py: __global__, __brand_<id>__, or a sub', () => {
  assert.equal(PLATFORM_SCOPE, '__global__');
  assert.equal(DEFAULT_BRAND, 'aws-a');
  assert.equal(brandScope('aws-b'), '__brand_aws-b__');
  assert.equal(brandOfScope('__brand_aws-b__'), 'aws-b');
  assert.equal(layerOf('__global__'), 'platform');
  assert.equal(layerOf('__brand_aws-a__'), 'brand');
  assert.equal(layerOf('8f0c5a1e-1111-2222-3333-444455556666'), 'user');
});

test('a malformed brand id is no brand scope at all, never a key the API would 400 on', () => {
  for (const bad of ['', 'AWS-A', '-aws', 'aws_a', 'a'.repeat(33), 'aws a']) {
    assert.equal(brandScope(bad), '', bad);
  }
  assert.equal(brandOfScope('__brand_AWS__'), '');
  assert.equal(brandOfScope('__global__'), '');
  assert.equal(isBrandScope('__brand___'), false);
});

test('per sub-agent the most specific layer that HAS the key wins outright, not a union', () => {
  const platform = { light: ['a', 'b', 'c'], energy: ['x'] };
  const brand = { light: ['a'] };
  const user = { energy: ['x', 'y'] };
  assert.deepEqual(effectiveGrants(platform, brand, user), { light: ['a'], energy: ['x', 'y'] });
  // The brand narrowed light to one skill; nothing re-adds b and c.
  assert.deepEqual(effectiveGrants(platform, brand).light, ['a']);
});

test('an empty list is a block that survives the merge, not an absent entry', () => {
  const merged = effectiveGrants({ light: ['a'] }, { light: [] }, {});
  assert.deepEqual(merged, { light: [] });
  assert.equal(agentGrantState({ light: [] }, 'light'), 'block');
  assert.equal(agentGrantState({ light: ['a'] }, 'light'), 'allow');
  assert.equal(agentGrantState({}, 'light'), 'inherit');
  // A user entry still replaces a brand block.
  assert.deepEqual(effectiveGrants({}, { light: [] }, { light: ['a'] }), { light: ['a'] });
});

test('the preview names the layer an effective grant came from', () => {
  assert.equal(grantSource('light', { light: ['a'] }, { light: [] }, {}), 'brand');
  assert.equal(grantSource('light', { light: ['a'] }, {}, { light: ['a'] }), 'user');
  assert.equal(grantSource('light', { light: ['a'] }, null, null), 'platform');
  assert.equal(grantSource('light', {}, {}, {}), null);
});

test('blocking an inherited agent narrows access even though it ADDS a key', () => {
  const platform = { light: ['a'] };
  assert.equal(narrows(effectiveGrants(platform, {}), effectiveGrants(platform, { light: [] })), true);
  assert.equal(narrows(effectiveGrants(platform, {}), effectiveGrants(platform, { light: ['a', 'b'] })), false);
});

test('an empty list is dropped at the platform but kept as a block at a brand or user', () => {
  assert.equal(canonicalGrants({ light: [] }, 'platform'), canonicalGrants({}, 'platform'));
  assert.notEqual(canonicalGrants({ light: [] }, 'brand'), canonicalGrants({}, 'brand'));
  assert.equal(canonicalGrants({ a: ['y', 'x'], b: ['z'] }, 'user'), canonicalGrants({ b: ['z'], a: ['x', 'y'] }, 'user'));
});

test('Cedar: a tool is permitted when any layer allows it', () => {
  assert.equal(toolVerdict('calc', ['calc'], null, null).allowed, true);
  assert.equal(toolVerdict('calc', [], { allowedTools: ['calc'], deniedTools: [] }, null).allowed, true);
  assert.equal(toolVerdict('calc', [], null, { allowedTools: ['calc'], deniedTools: [] }).allowed, true);
});

test('Cedar: a tool no layer permits is denied by default', () => {
  const v = toolVerdict('calc', [], { allowedTools: [], deniedTools: [] }, { allowedTools: [], deniedTools: [] });
  assert.deepEqual(v, { allowed: false, permittedBy: [], forbiddenBy: [] });
});

test('Cedar: a brand block wins over a user allow, and a user block over a platform allow', () => {
  const brandBlocks = toolVerdict('http', ['http'], { allowedTools: [], deniedTools: ['http'] },
    { allowedTools: ['http'], deniedTools: [] });
  assert.equal(brandBlocks.allowed, false);
  assert.deepEqual(brandBlocks.forbiddenBy, ['brand']);
  assert.deepEqual(brandBlocks.permittedBy, ['platform', 'user']);
  assert.equal(toolVerdict('http', ['http'], null, { allowedTools: [], deniedTools: ['http'] }).allowed, false);
});

test('a tool named in both lists reads as blocked, because the forbid wins', () => {
  assert.equal(toolGrantState({ allowedTools: ['t'], deniedTools: ['t'] }, 't'), 'block');
  assert.equal(toolGrantState(null, 't'), 'inherit');
});

test('moving one tool between states leaves every other tool untouched', () => {
  const start = { allowedTools: ['a', 'b'], deniedTools: ['c'] };
  assert.deepEqual(setToolGrantState(start, 'b', 'block'), { allowedTools: ['a'], deniedTools: ['b', 'c'] });
  assert.deepEqual(setToolGrantState(start, 'c', 'inherit'), { allowedTools: ['a', 'b'], deniedTools: [] });
  assert.deepEqual(setToolGrantState(start, 'c', 'allow'), { allowedTools: ['a', 'b', 'c'], deniedTools: [] });
});

test('effective tools are the ones whose verdict is allowed, sorted', () => {
  const tools = ['z', 'calc', 'http'];
  assert.deepEqual(
    effectiveTools(tools, ['calc', 'http'], { allowedTools: ['z'], deniedTools: ['http'] }, null),
    ['calc', 'z'],
  );
});

const record = {
  globalBody: 'PLATFORM',
  brandBody: 'BRAND',
  builtinDefault: 'SHIPPED',
};

test('the platform prompt REPLACES the shipped one; an empty platform falls back to it', () => {
  assert.equal(effectivePrompt(record, 'platform', 'NEW'), 'NEW');
  assert.equal(effectivePrompt(record, 'platform', '  '), 'SHIPPED');
});

test('a brand or user prompt is APPENDED and never replaces the shipped prompt', () => {
  assert.equal(effectivePrompt(record, 'brand', 'PERSONA'), 'PLATFORM\n\nPERSONA');
  assert.equal(effectivePrompt(record, 'user', 'ME'), 'PLATFORM\n\nBRAND\n\nME');
  const noPlatform = { ...record, globalBody: '' };
  assert.equal(effectivePrompt(noPlatform, 'brand', 'PERSONA'), 'SHIPPED\n\nPERSONA');
});

test('the API\'s inheritedBody is what an addendum is appended to, when it is given', () => {
  const withInherited = { ...record, inheritedBody: 'COMPOSED' };
  assert.equal(inheritedPrompt(withInherited, 'user'), 'COMPOSED');
  assert.equal(effectivePrompt(withInherited, 'user', 'ME'), 'COMPOSED\n\nME');
  assert.equal(inheritedPrompt(record, 'platform'), 'SHIPPED');
});

test('model and entry environment take the most specific layer that sets one', () => {
  assert.deepEqual(mostSpecific([['user', ''], ['brand', 'm-brand'], ['platform', 'm-plat']]),
    { value: 'm-brand', from: 'brand' });
  assert.deepEqual(mostSpecific([['brand', ''], ['platform', '']]), { value: '', from: null });
});
