// Run from device-simulator/ with `node --test tests/*.test.ts` (Node 22 strips the types itself).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { normalizeBrands } from '../src/auth/brandConfig.ts';
import { devicesForBrand } from '../src/devices/brandDevices.ts';

const CATALOG = [
  { deviceId: 'living-strip-1' },
  { deviceId: 'living-fan-1' },
  { deviceId: 'kitchen-oven-1' },
  { deviceId: 'living-tvlight-1' },
];
const A = { id: 'aws-a', displayName: 'AWS-A', clientId: 'client-a', login: 'password' };
const B = { id: 'aws-b', displayName: 'AWS-B', clientId: 'client-b', login: 'oidc',
  deviceIds: ['living-fan-1', 'living-strip-1'] };

const ids = (list: { deviceId: string }[]) => list.map((d) => d.deviceId);

test('a brand that lists no devices renders the whole catalog', () => {
  const [a] = normalizeBrands([A], '');
  assert.equal(a.deviceIds, undefined);
  assert.deepEqual(ids(devicesForBrand(CATALOG, a)), ids(CATALOG));
  // DynamoDB NULL arrives as null, which the Lambdas also read as "no list".
  assert.equal(normalizeBrands([{ ...A, deviceIds: null }], '')[0].deviceIds, undefined);
});

test('a brand with a subset renders only it, in catalog order', () => {
  const [b] = normalizeBrands([B], '');
  assert.deepEqual(ids(devicesForBrand(CATALOG, b)), ['living-strip-1', 'living-fan-1']);
});

test('an empty list renders nothing, because the Lambdas serve nothing', () => {
  const [b] = normalizeBrands([{ ...B, deviceIds: [] }], '');
  assert.deepEqual(devicesForBrand(CATALOG, b), []);
});

test('an id the catalog does not have renders nothing for it', () => {
  const [b] = normalizeBrands([{ ...B, deviceIds: ['living-fan-1', 'retired-9'] }], '');
  assert.deepEqual(ids(devicesForBrand(CATALOG, b)), ['living-fan-1']);
});

test('a malformed list reads as none, not as the whole catalog', () => {
  for (const bad of ['living-fan-1', 7, { 'living-fan-1': true }]) {
    const [b] = normalizeBrands([{ ...B, deviceIds: bad }], '');
    assert.deepEqual(b.deviceIds, [], `deviceIds=${JSON.stringify(bad)}`);
    assert.deepEqual(devicesForBrand(CATALOG, b), []);
  }
  const [mixed] = normalizeBrands([{ ...B, deviceIds: ['living-fan-1', 3, ''] }], '');
  assert.deepEqual(mixed.deviceIds, ['living-fan-1']);
});

test('the catalog itself is never mutated by filtering', () => {
  const before = ids(CATALOG);
  devicesForBrand(CATALOG, normalizeBrands([B], '')[0]).pop();
  assert.deepEqual(ids(CATALOG), before);
});
