// Run with `node --test tests/*.test.ts` from admin-console (Node 22 strips the types).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  buildKBScopeOptions, isUploadScope, kbScopeCounts, kbScopeLabel, kbScopeToken, kbTokenLabel,
} from '../src/components/kbScopes.ts';

const labels = {
  all: 'All documents',
  platform: 'Platform',
  brand: (name: string) => `Brand: ${name}`,
  legacy: 'Not migrated',
};
const brands = [
  { id: 'aws-a', displayName: 'AWS-A' },
  { id: 'aws-b', displayName: 'AWS-B' },
];
const users = [
  { sub: 'sub-b', email: 'same@example.com', username: 'u2', brand: 'aws-b' },
  { sub: 'sub-a', email: 'same@example.com', username: 'u1', brand: 'aws-a' },
  { sub: 'sub-c', email: 'alice@example.com', username: 'u3', brand: '' },
];

test('options run all, platform, brands, then users by sub', () => {
  const values = buildKBScopeOptions({ labels, brands, users }).map((o) => o.value);
  assert.deepEqual(values, ['all', 'platform', 'brand:aws-a', 'brand:aws-b', 'user:sub-c', 'user:sub-a', 'user:sub-b']);
});

test('two users with one email are two options, told apart by brand', () => {
  const opts = buildKBScopeOptions({ labels, brands, users }).filter((o) => o.label === 'same@example.com');
  assert.deepEqual(opts, [
    { value: 'user:sub-a', label: 'same@example.com', labelTag: 'AWS-A' },
    { value: 'user:sub-b', label: 'same@example.com', labelTag: 'AWS-B' },
  ]);
});

test('scopes the bucket holds that no list knows are still offered, legacy last', () => {
  const opts = buildKBScopeOptions({
    labels, brands, users, present: [
      { scope: 'platform' },
      { scope: 'brand', brand: 'aws-z' },
      { scope: 'user', owner: 'sub-gone', ownerEmail: 'gone@example.com' },
      { scope: 'legacy', prefix: '__shared__' },
      { scope: 'legacy', prefix: 'zihang@example.com' },
    ],
  });
  assert.deepEqual(opts.slice(-3), [
    { value: 'brand:aws-z', label: 'Brand: aws-z' },
    { value: 'user:sub-gone', label: 'gone@example.com' },
    { value: 'legacy', label: 'Not migrated' },
  ]);
  assert.equal(opts.filter((o) => o.value === 'platform').length, 1);
});

test('a described scope round-trips to the token the API takes', () => {
  assert.equal(kbScopeToken({ scope: 'platform' }), 'platform');
  assert.equal(kbScopeToken({ scope: 'brand', brand: 'aws-b' }), 'brand:aws-b');
  assert.equal(kbScopeToken({ scope: 'user', owner: 'sub-a', ownerEmail: 'same@example.com' }), 'user:sub-a');
  assert.equal(kbScopeToken({ scope: 'legacy', prefix: '__shared__' }), 'legacy');
});

test('only a real scope can be uploaded to, never a view and never an email', () => {
  for (const t of ['platform', 'brand:aws-a', 'user:sub-a']) assert.equal(isUploadScope(t), true, t);
  for (const t of ['all', 'legacy', '__shared__', 'alice@example.com', 'brand:', 'user:']) {
    assert.equal(isUploadScope(t), false, t);
  }
});

test('the scope column in words', () => {
  assert.equal(kbScopeLabel({ scope: 'platform' }, labels, brands, users), 'Platform');
  assert.equal(kbScopeLabel({ scope: 'brand', brand: 'aws-b' }, labels, brands, users), 'Brand: AWS-B');
  assert.equal(kbScopeLabel({ scope: 'user', owner: 'sub-a' }, labels, brands, users), 'same@example.com (AWS-A)');
  assert.equal(kbScopeLabel({ scope: 'user', owner: 'sub-c' }, labels, brands, users), 'alice@example.com');
  assert.equal(kbScopeLabel({ scope: 'user', owner: 'sub-x', ownerEmail: 'x@example.com' }, labels, brands, users), 'x@example.com');
  assert.equal(kbScopeLabel({ scope: 'legacy', prefix: '__shared__' }, labels, brands, users), 'Not migrated: __shared__');
  assert.equal(kbTokenLabel('user:sub-b', labels, brands, users), 'same@example.com (AWS-B)');
  assert.equal(kbTokenLabel('all', labels, brands, users), 'All documents');
});

test('counts per token, legacy folders summed', () => {
  assert.deepEqual(kbScopeCounts([
    { scope: 'platform', documentCount: 2 },
    { scope: 'user', owner: 'sub-a', documentCount: 1 },
    { scope: 'legacy', prefix: '__shared__', documentCount: 2 },
    { scope: 'legacy', prefix: 'a@b.c', documentCount: 1 },
  ]), { platform: 2, 'user:sub-a': 1, legacy: 3 });
});

// --- A brand administrator's picker (auth/roles.ts) ---------------------------------

test('a brand admin is offered their brand and its users only: no All, Platform or legacy', () => {
  const opts = buildKBScopeOptions({
    labels, brands, users, allowedBrands: ['aws-b'],
    present: [
      { scope: 'platform' },
      { scope: 'brand', brand: 'aws-a' },
      { scope: 'user', owner: 'sub-a' },
      { scope: 'user', owner: 'gone-sub' },
      { scope: 'legacy', prefix: '__shared__' },
    ],
  });
  assert.deepEqual(opts.map((o) => o.value), ['brand:aws-b', 'user:sub-b']);
});
