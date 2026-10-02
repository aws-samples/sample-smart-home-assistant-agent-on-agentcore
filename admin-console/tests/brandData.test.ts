// Run with `node --test tests/*.test.ts` from admin-console (Node 22 strips the types).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  parseLimit, draftFrom, buildQuotaUpdate, perUserExceedsPool,
  deviceDraftFrom, buildDeviceUpdate, groupByRoom, MAX_RATE,
} from '../src/components/Brands/brandForm.ts';
import { budgetState, meterPercent, sortBudgetRows } from '../src/components/Dashboard/budget.ts';

// --- Quota & budget form -------------------------------------------------------

test('an empty field is no limit, never 0: a gateway rate of 0 blocks everything', () => {
  assert.deepEqual(parseLimit('', MAX_RATE), { value: null });
  assert.deepEqual(parseLimit('  ', MAX_RATE), { value: null });
  assert.equal(parseLimit('0', MAX_RATE).error, 'tooSmall');
});

test('a limit is a whole number up to the service cap', () => {
  assert.deepEqual(parseLimit('1,200', MAX_RATE), { value: 1200 });
  assert.equal(parseLimit('1.5', MAX_RATE).error, 'notWhole');
  assert.equal(parseLimit('-3', MAX_RATE).error, 'notWhole');
  assert.equal(parseLimit('10000001', MAX_RATE).error, 'tooLarge');
});

test('a budget-only change does not send quota, which would re-apply the gateways', () => {
  const brand = { id: 'aws-b', quota: { requestsPerMinute: 300 } };
  const draft = { ...draftFrom(brand), tokenBudgetMonthly: '5000000' };
  const { update } = buildQuotaUpdate(brand, draft);
  assert.deepEqual(update, { id: 'aws-b', tokenBudgetMonthly: 5000000 });
});

test('clearing every quota field removes the quota (null), not an empty object', () => {
  const brand = { id: 'aws-b', quota: { requestsPerMinute: 300, perUserRequestsPerMinute: 30 } };
  const draft = { ...draftFrom(brand), requestsPerMinute: '', perUserRequestsPerMinute: '' };
  assert.deepEqual(buildQuotaUpdate(brand, draft).update, { id: 'aws-b', quota: null });
});

test('a quota change sends the whole quota, since the server replaces it whole', () => {
  const brand = { id: 'aws-a', quota: { requestsPerMinute: 600, perUserRequestsPerMinute: 60 } };
  const draft = { ...draftFrom(brand), perUserRequestsPerMinute: '90' };
  assert.deepEqual(buildQuotaUpdate(brand, draft).update,
    { id: 'aws-a', quota: { requestsPerMinute: 600, perUserRequestsPerMinute: 90 } });
});

test('an unchanged draft has nothing to save, and a bad field blocks the save', () => {
  const brand = { id: 'aws-a', tokenBudgetMonthly: 10 };
  assert.equal(buildQuotaUpdate(brand, draftFrom(brand)).update, null);
  const bad = buildQuotaUpdate(brand, { ...draftFrom(brand), requestsPerMinute: 'ten' });
  assert.equal(bad.update, null);
  assert.equal(bad.errors.requestsPerMinute, 'notWhole');
});

test('a per-user rate above the pool is flagged: it can never be the one that binds', () => {
  assert.equal(perUserExceedsPool({ requestsPerMinute: '100', perUserRequestsPerMinute: '200', tokenBudgetMonthly: '' }), true);
  assert.equal(perUserExceedsPool({ requestsPerMinute: '', perUserRequestsPerMinute: '200', tokenBudgetMonthly: '' }), false);
});

// --- Devices form ----------------------------------------------------------------

test('absent deviceIds is the whole catalog; [] is a brand with no devices', () => {
  assert.deepEqual(deviceDraftFrom({ id: 'aws-a' }), { mode: 'all', selected: [] });
  assert.deepEqual(deviceDraftFrom({ id: 'aws-b', deviceIds: [] }), { mode: 'subset', selected: [] });
});

test('"all devices" saves as null so devices added to the catalog later are included', () => {
  const brand = { id: 'aws-b', deviceIds: ['living-fan-1'] };
  assert.deepEqual(buildDeviceUpdate(brand, 'all', ['living-fan-1']), { id: 'aws-b', deviceIds: null });
});

test('a subset is sent sorted and de-duplicated, and an unchanged one is not sent', () => {
  const brand = { id: 'aws-b', deviceIds: ['living-fan-1', 'bedroom-light-1'] };
  assert.equal(buildDeviceUpdate(brand, 'subset', ['bedroom-light-1', 'living-fan-1']), null);
  assert.deepEqual(buildDeviceUpdate(brand, 'subset', ['living-plug-1', 'living-fan-1', 'living-fan-1']),
    { id: 'aws-b', deviceIds: ['living-fan-1', 'living-plug-1'] });
  assert.deepEqual(buildDeviceUpdate({ id: 'aws-a' }, 'subset', []), { id: 'aws-a', deviceIds: [] });
});

test('catalog devices group by room in catalog order', () => {
  const groups = groupByRoom([
    { deviceId: 'a', room: 'living' }, { deviceId: 'b', room: 'bedroom' }, { deviceId: 'c', room: 'living' },
  ]);
  assert.deepEqual(groups.map(([room, ds]) => [room, ds.map((d) => d.deviceId)]),
    [['living', ['a', 'c']], ['bedroom', ['b']]]);
});

// --- Budget card -----------------------------------------------------------------

test('no budget, unknown usage and a ratio are three different states', () => {
  assert.equal(budgetState({ brand: 'a', budgetTokens: null, usedTokens: 500 }), 'noBudget');
  assert.equal(budgetState({ brand: 'a', budgetTokens: 1000, usedTokens: null }), 'unknown');
  assert.equal(budgetState({ brand: 'a', budgetTokens: 1000, usedTokens: 100 }), 'ok');
  assert.equal(budgetState({ brand: 'a', budgetTokens: 1000, usedTokens: 850 }), 'near');
  assert.equal(budgetState({ brand: 'a', budgetTokens: 1000, usedTokens: 1000 }), 'over');
});

test('the meter fills to 100 at most and is empty without a ratio', () => {
  assert.equal(meterPercent({ brand: 'a', budgetTokens: 1000, usedTokens: 2500 }), 100);
  assert.equal(meterPercent({ brand: 'a', budgetTokens: 1000, usedTokens: 250 }), 25);
  assert.equal(meterPercent({ brand: 'a', budgetTokens: null, usedTokens: 250 }), 0);
});

test('budgeted brands come first, nearest the ceiling first', () => {
  const rows = sortBudgetRows([
    { brand: 'free', budgetTokens: null, usedTokens: 9e9 },
    { brand: 'calm', budgetTokens: 1000, usedTokens: 100 },
    { brand: 'hot', budgetTokens: 1000, usedTokens: 990 },
  ]);
  assert.deepEqual(rows.map((r) => r.brand), ['hot', 'calm', 'free']);
});
