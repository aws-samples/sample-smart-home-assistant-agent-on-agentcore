// Run with `node --test tests/*.test.ts` from admin-console (Node 22 strips the types).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  NO_ROLE, PLATFORM_ROLE, BRAND_ADMIN_TABS,
  allowedBrandsFor, allowedTab, brandAdminGroup, brandAdminRefusal, brandOfAdminGroup,
  claimGroups, dashboardBrand, defaultScopeFor, filterNav, isBrandAdmin, isConsoleRole,
  listedAdminBrands, listedUserRole, normaliseBrandList, roleBrandsOf, roleFromClaims, roleFromGroups,
  roleUsersOf, sameBrandList, tabAllowed,
} from '../src/auth/roles.ts';

const brandA = { kind: 'brand' as const, brands: ['aws-a'] };
const brandAB = { kind: 'brand' as const, brands: ['aws-a', 'aws-b'] };

// --- Role from the idToken -----------------------------------------------------

test('the admin group is a platform admin, matched exactly', () => {
  assert.deepEqual(roleFromGroups(['admin']), PLATFORM_ROLE);
  assert.deepEqual(roleFromGroups(['administrators', 'Admin', 'admin-x']), NO_ROLE);
});

test('brand-admin-<id> groups make a brand admin of those ids, sorted and deduplicated', () => {
  assert.deepEqual(
    roleFromGroups(['brand-admin-aws-b', 'a2a-weather', 'brand-admin-aws-a', 'brand-admin-aws-b']),
    { kind: 'brand', brands: ['aws-a', 'aws-b'] },
  );
});

test('a platform admin who is also a brand admin is a platform admin', () => {
  assert.deepEqual(roleFromGroups(['brand-admin-aws-a', 'admin']), PLATFORM_ROLE);
});

test('a malformed brand id grants nothing; neither do a2a grants', () => {
  assert.deepEqual(roleFromGroups(['brand-admin-', 'brand-admin-AWS_A', 'brand-admin-x/y']), NO_ROLE);
  assert.deepEqual(roleFromGroups(['a2a-weather.forecast', 'a2a-brand-admin-aws-a']), NO_ROLE);
  assert.deepEqual(roleFromGroups([]), NO_ROLE);
  assert.deepEqual(roleFromGroups(undefined), NO_ROLE);
});

test('the claim is read as the idToken array or as the authorizer-flattened string', () => {
  assert.deepEqual(claimGroups({ 'cognito:groups': ['admin', 'brand-admin-aws-a'] }), ['admin', 'brand-admin-aws-a']);
  assert.deepEqual(claimGroups({ 'cognito:groups': '[brand-admin-aws-a brand-admin-aws-b]' }),
    ['brand-admin-aws-a', 'brand-admin-aws-b']);
  assert.deepEqual(claimGroups({ 'cognito:groups': 'admin,brand-admin-aws-a' }), ['admin', 'brand-admin-aws-a']);
  assert.deepEqual(claimGroups({}), []);
  assert.deepEqual(claimGroups(null), []);
  assert.deepEqual(roleFromClaims({ 'cognito:groups': ['brand-admin-aws-b'] }), { kind: 'brand', brands: ['aws-b'] });
  assert.deepEqual(roleFromClaims({ sub: 'x' }), NO_ROLE);
});

test('both admin kinds are admitted to the console; anyone else is not', () => {
  assert.equal(isConsoleRole(PLATFORM_ROLE), true);
  assert.equal(isConsoleRole(brandA), true);
  assert.equal(isConsoleRole(NO_ROLE), false);
  assert.equal(isBrandAdmin(brandA), true);
  assert.equal(isBrandAdmin(PLATFORM_ROLE), false);
});

test('a group name round-trips through its brand id', () => {
  assert.equal(brandAdminGroup('aws-a'), 'brand-admin-aws-a');
  assert.equal(brandAdminGroup('Not Valid'), '');
  assert.equal(brandOfAdminGroup('brand-admin-aws-a'), 'aws-a');
  assert.equal(brandOfAdminGroup('admin'), '');
});

// --- Navigation ----------------------------------------------------------------

test('a brand admin is shown only the allowlisted pages; a platform admin every page', () => {
  for (const tab of ['brands', 'identity', 'users', 'subAgentPolicy', 'skills', 'agentPrompts',
    'models', 'memories', 'knowledgeBase', 'overview', 'sessions', 'supportTickets']) {
    assert.equal(tabAllowed(brandA, tab), true, tab);
  }
  for (const tab of ['agents', 'integrations', 'instanceType', 'guardrails', 'scenarios',
    'observability', 'evaluations', 'optimization']) {
    assert.equal(tabAllowed(brandA, tab), false, tab);
    assert.equal(tabAllowed(PLATFORM_ROLE, tab), true, tab);
  }
  assert.equal(tabAllowed(NO_ROLE, 'overview'), false);
  assert.equal(BRAND_ADMIN_TABS.includes('overview'), true);
});

test('a refused tab falls back to the overview', () => {
  assert.equal(allowedTab(brandA, 'optimization', 'overview'), 'overview');
  assert.equal(allowedTab(brandA, 'brands', 'overview'), 'brands');
  assert.equal(allowedTab(PLATFORM_ROLE, 'optimization', 'overview'), 'optimization');
});

const NAV = [
  { type: 'section', text: 'Discover', items: [
    { type: 'link', text: 'Overview', href: '#/overview' },
    { type: 'link', text: 'Agents', href: '#/agents' },
    { type: 'link', text: 'Integrations', href: '#/integrations' },
  ] },
  { type: 'section', text: 'Build', items: [
    { type: 'link', text: 'Models', href: '#/models' },
    { type: 'link', text: 'Brands', href: '#/brands' },
  ] },
  { type: 'section', text: 'Assess', items: [
    { type: 'link', text: 'Guardrails', href: '#/guardrails' },
    { type: 'link', text: 'Optimization', href: '#/optimization' },
  ] },
  { type: 'divider' },
  { type: 'section', text: 'Demos', items: [
    { type: 'link', text: 'Chatbot', href: 'https://chat.example.com/', external: true },
  ] },
  { type: 'link', text: 'Docs', href: 'https://github.com/x', external: true },
];

test('the nav keeps a brand admin\'s pages, drops emptied sections, and keeps external links', () => {
  const out = filterNav(NAV, brandA) as any[];
  assert.deepEqual(out.map((i) => i.text ?? i.type), ['Discover', 'Build', 'divider', 'Demos', 'Docs']);
  assert.deepEqual(out[0].items.map((i: any) => i.href), ['#/overview']);
  assert.deepEqual(out[1].items.map((i: any) => i.href), ['#/models', '#/brands']);
  // A platform admin's nav is untouched.
  assert.deepEqual(filterNav(NAV, PLATFORM_ROLE), NAV);
});

test('hiding a whole group never leaves a leading, doubled or trailing divider', () => {
  const nav = [
    { type: 'divider' },
    { type: 'section', items: [{ type: 'link', href: '#/optimization' }] },
    { type: 'divider' },
    { type: 'divider' },
    { type: 'link', href: '#/overview' },
    { type: 'divider' },
  ];
  assert.deepEqual(filterNav(nav, brandA), [{ type: 'link', href: '#/overview' }]);
});

// --- Scope pickers and the dashboard filter -----------------------------------------

const BRANDS = [{ id: 'aws-a', displayName: 'AWS-A' }, { id: 'aws-b', displayName: 'AWS-B' }];
const USERS = [
  { sub: 's1', brand: 'aws-a' }, { sub: 's2', brand: 'aws-b' }, { sub: 's3', brand: '' }, { sub: 's4' },
];

test('a brand admin is offered their brands and their brands\' users only', () => {
  assert.deepEqual(roleBrandsOf(brandA, BRANDS).map((b) => b.id), ['aws-a']);
  assert.deepEqual(roleUsersOf(brandA, USERS).map((u) => u.sub), ['s1']);
  assert.deepEqual(roleUsersOf(brandAB, USERS).map((u) => u.sub), ['s1', 's2']);
  // Unbound users are never a brand admin's: they read the platform layer only.
  assert.deepEqual(roleBrandsOf(PLATFORM_ROLE, BRANDS).map((b) => b.id), ['aws-a', 'aws-b']);
  assert.deepEqual(roleUsersOf(PLATFORM_ROLE, USERS).map((u) => u.sub), ['s1', 's2', 's3', 's4']);
  assert.equal(allowedBrandsFor(PLATFORM_ROLE), undefined);
  assert.deepEqual(allowedBrandsFor(brandAB), ['aws-a', 'aws-b']);
});

test('a page opens on the platform for a platform admin and on the first brand for a brand admin', () => {
  assert.equal(defaultScopeFor(PLATFORM_ROLE), '__global__');
  assert.equal(defaultScopeFor(brandAB), '__brand_aws-a__');
  assert.equal(defaultScopeFor(NO_ROLE), '');
});

test('the dashboard brand filter is locked to the brand admin\'s brands', () => {
  // No brand ("all brands") or another brand becomes their first.
  assert.equal(dashboardBrand(brandA, ''), 'aws-a');
  assert.equal(dashboardBrand(brandA, 'aws-b'), 'aws-a');
  // One of theirs is kept.
  assert.equal(dashboardBrand(brandAB, 'aws-b'), 'aws-b');
  // A platform admin's choice is theirs, including all brands.
  assert.equal(dashboardBrand(PLATFORM_ROLE, ''), '');
  assert.equal(dashboardBrand(PLATFORM_ROLE, 'aws-b'), 'aws-b');
});

// --- 403 ---------------------------------------------------------------------------

test('a 403 naming the brand-admin role is a brand-admin refusal, with the server\'s words', () => {
  const body = { error: 'scope __global__ is platform-only', role: 'brand-admin', brands: ['aws-a'] };
  assert.deepEqual(brandAdminRefusal(403, body, PLATFORM_ROLE),
    { detail: 'scope __global__ is platform-only', brands: ['aws-a'] });
});

test('the server\'s "Forbidden for a brand administrator:" opener is not repeated', () => {
  const body = {
    error: 'Forbidden for a brand administrator: POST /users body.action=set-brand-admin is for platform administrators',
    role: 'brand-admin', brands: ['aws-a'],
  };
  assert.equal(brandAdminRefusal(403, body, brandA)?.detail,
    'POST /users body.action=set-brand-admin is for platform administrators');
});

test('a bare 403 to a brand admin is the same refusal; to a platform admin it is left alone', () => {
  const body = { error: 'Forbidden: admin group required' };
  assert.deepEqual(brandAdminRefusal(403, body, brandA),
    { detail: 'Forbidden: admin group required', brands: ['aws-a'] });
  assert.equal(brandAdminRefusal(403, body, PLATFORM_ROLE), null);
  assert.deepEqual(brandAdminRefusal(403, 'not json', brandA), { detail: '', brands: ['aws-a'] });
});

test('only a 403 is a refusal', () => {
  for (const status of [200, 400, 401, 404, 409, 500]) {
    assert.equal(brandAdminRefusal(status, { role: 'brand-admin' }, brandA), null, String(status));
  }
});

// --- Identity: "Brand admin of" -------------------------------------------------------

test('a listed user\'s role comes from adminRole/adminBrands, else from their groups', () => {
  assert.deepEqual(listedUserRole({ adminRole: 'platform', adminBrands: [] }), PLATFORM_ROLE);
  assert.deepEqual(listedUserRole({ adminRole: 'brand', adminBrands: ['aws-b', 'aws-a', 'aws-b'] }),
    { kind: 'brand', brands: ['aws-a', 'aws-b'] });
  assert.deepEqual(listedUserRole({ adminRole: '', groups: ['admin'] }), NO_ROLE);
  // A backend that predates the fields: read the groups.
  assert.deepEqual(listedUserRole({ groups: ['brand-admin-aws-a'] }), brandA);
  assert.deepEqual(listedUserRole({}), NO_ROLE);
});

test('a platform admin\'s brand memberships are still listed, so the editor does not drop them', () => {
  const u = { adminRole: 'platform', adminBrands: ['aws-b'], groups: ['admin', 'brand-admin-aws-b'] };
  assert.deepEqual(listedUserRole(u), PLATFORM_ROLE);
  assert.deepEqual(listedAdminBrands(u), ['aws-b']);
  // The server's list wins over the groups (it leaves out inactive brands).
  assert.deepEqual(listedAdminBrands({ adminBrands: [], groups: ['brand-admin-retired'] }), []);
  assert.deepEqual(listedAdminBrands({ groups: ['brand-admin-aws-a', 'admin'] }), ['aws-a']);
});

test('the brands a set-brand-admin call sends are valid, unique and sorted', () => {
  assert.deepEqual(normaliseBrandList(['aws-b', ' aws-a ', 'aws-b', '', 'BAD ID']), ['aws-a', 'aws-b']);
  assert.equal(sameBrandList(['aws-b', 'aws-a'], ['aws-a', 'aws-b']), true);
  assert.equal(sameBrandList(['aws-a'], []), false);
  assert.equal(sameBrandList([], []), true);
});
