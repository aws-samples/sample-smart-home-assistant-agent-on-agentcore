// Run with `node --test tests/*.test.ts` from admin-console (Node 22 strips the types).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { buildScopeOptions, scopeLabel } from '../src/components/scopeOptions.ts';

const labels = { platform: 'Global', brand: (name: string) => `Brand: ${name}` };
const brands = [
  { id: 'aws-a', displayName: 'AWS-A', scope: '__brand_aws-a__' },
  { id: 'aws-b', displayName: 'AWS-B', scope: '__brand_aws-b__' },
];
const users = [
  { sub: 'sub-b', email: 'same@example.com', username: 'u2', brand: 'aws-b' },
  { sub: 'sub-a', email: 'same@example.com', username: 'u1', brand: 'aws-a' },
  { sub: 'sub-c', email: 'alice@example.com', username: 'u3', brand: '' },
];

test('options run platform, then brands, then users', () => {
  const values = buildScopeOptions({ labels, brands, users }).map((o) => o.value);
  assert.deepEqual(values, ['__global__', '__brand_aws-a__', '__brand_aws-b__', 'sub-c', 'sub-a', 'sub-b']);
});

test('a user is offered by sub, with the brand beside the email to tell same-email users apart', () => {
  const opts = buildScopeOptions({ labels, brands, users }).filter((o) => o.label === 'same@example.com');
  assert.deepEqual(opts, [
    { value: 'sub-a', label: 'same@example.com', labelTag: 'AWS-A' },
    { value: 'sub-b', label: 'same@example.com', labelTag: 'AWS-B' },
  ]);
});

test('brand scopes can be left out, and a row key with no user is still offered raw', () => {
  const opts = buildScopeOptions({
    labels, brands, users, includeBrands: false,
    userKeys: ['__global__', 'sub-a', 'legacy@example.com', '__brand_aws-a__'],
  });
  assert.deepEqual(opts.map((o) => o.value), ['__global__', 'legacy@example.com', 'sub-a']);
});

test('a scope key in words', () => {
  assert.equal(scopeLabel('__global__', labels, brands, users), 'Global');
  assert.equal(scopeLabel('__brand_aws-b__', labels, brands, users), 'Brand: AWS-B');
  assert.equal(scopeLabel('sub-b', labels, brands, users), 'same@example.com (AWS-B)');
  assert.equal(scopeLabel('sub-c', labels, brands, users), 'alice@example.com');
  assert.equal(scopeLabel('nobody', labels, brands, users), 'nobody');
});

// --- A brand administrator's picker (auth/roles.ts) ---------------------------------

test('a brand admin is never offered the platform, nor another brand or its users', () => {
  const values = buildScopeOptions({ labels, brands, users, allowedBrands: ['aws-a'] }).map((o) => o.value);
  assert.deepEqual(values, ['__brand_aws-a__', 'sub-a']);
});

test('includePlatform cannot put the platform back for a brand admin', () => {
  const values = buildScopeOptions({
    labels, brands, users, includePlatform: true, includeBrands: false, allowedBrands: ['aws-b'],
  }).map((o) => o.value);
  assert.deepEqual(values, ['sub-b']);
});

test('a raw row key whose user (and so brand) is unknown is not offered to a brand admin', () => {
  const values = buildScopeOptions({
    labels, brands, users, allowedBrands: ['aws-a', 'aws-b'],
    userKeys: ['__global__', 'legacy@example.com', 'sub-a', 'sub-b', 'sub-c', '__brand_aws-a__'],
  }).map((o) => o.value);
  assert.deepEqual(values, ['__brand_aws-a__', '__brand_aws-b__', 'sub-a', 'sub-b']);
});
