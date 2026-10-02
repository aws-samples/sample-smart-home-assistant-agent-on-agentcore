// Run from device-simulator/ with `node --test tests/*.test.ts` (Node 22 strips the types itself).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import {
  normalizeBrands, resolveBrand, signInErrorText, BRAND_STORAGE_KEY, DEFAULT_BRAND_ID,
} from '../src/auth/brandConfig.ts';

const A = { id: 'aws-a', displayName: 'AWS-A', clientId: 'client-a', login: 'password' };
const B = { id: 'aws-b', displayName: 'AWS-B', clientId: 'client-b', login: 'oidc', idpName: 'AWS-B', color: '#ff9900' };

test('a config without brands signs in exactly as before: one password brand on cognitoClientId', () => {
  for (const raw of [undefined, null, [], 'nope', [{}]]) {
    assert.deepEqual(normalizeBrands(raw, 'legacy-client'), [
      { id: DEFAULT_BRAND_ID, displayName: 'AWS-A', clientId: 'legacy-client', login: 'password' },
    ]);
  }
  assert.equal(BRAND_STORAGE_KEY, 'smarthome.brand');
});

test('configured brands are kept, with defaults filled in', () => {
  assert.deepEqual(normalizeBrands([A, B], 'ignored'), [A, B]);
  assert.deepEqual(normalizeBrands([{ id: 'x', clientId: 'cx' }], 'ignored'), [
    { id: 'x', displayName: 'x', clientId: 'cx', login: 'password' },
  ]);
});

test('unusable entries are dropped rather than half-working', () => {
  const out = normalizeBrands([
    { id: '', clientId: 'c' },                      // no id
    { id: 'no-client' },                            // no client
    { id: 'saml', clientId: 'c', login: 'saml' },   // login this app cannot do
    A,
    { ...A, clientId: 'dup' },                      // duplicate id
  ], 'ignored');
  assert.deepEqual(out, [A]);
});

test('only a hex colour survives, since it lands in inline styles and an SVG data URL', () => {
  const colourOf = (color: unknown) => normalizeBrands([{ ...A, color }], '')[0].color;
  assert.equal(colourOf('#0af'), '#0af');
  assert.equal(colourOf('#00aaff'), '#00aaff');
  assert.equal(colourOf('#00aaff80'), '#00aaff80');
  assert.equal(colourOf('red'), undefined);
  assert.equal(colourOf('#fff"/><script>'), undefined);
  assert.equal(colourOf('#fff; background:url(x)'), undefined);
});

test('?brand= selects the brand and asks for it to be persisted', () => {
  const list = normalizeBrands([A, B], '');
  const r = resolveBrand(list, '?username=u&brand=aws-b', 'aws-a');
  assert.equal(r.brand.id, 'aws-b');
  assert.equal(r.persist, 'aws-b');
});

test('without ?brand= the stored brand is used, else the first one', () => {
  const list = normalizeBrands([A, B], '');
  assert.deepEqual(resolveBrand(list, '', 'aws-b'), { brand: list[1], persist: null });
  assert.deepEqual(resolveBrand(list, '', null), { brand: list[0], persist: null });
  assert.deepEqual(resolveBrand(list, '', 'gone'), { brand: list[0], persist: null });
});

test('an unknown ?brand= falls to the first brand and does not overwrite the stored choice', () => {
  const list = normalizeBrands([A, B], '');
  assert.deepEqual(resolveBrand(list, '?brand=aws-z', 'aws-b'), { brand: list[0], persist: null });
});

test('a trigger refusal shows only the trigger message, not Cognito\'s wrapper', () => {
  assert.equal(
    signInErrorText('PreAuthentication failed with error This account cannot sign in to this app..', 'x'),
    'This account cannot sign in to this app.',
  );
});

test('any other sign-in error is shown as is, and nothing falls back', () => {
  assert.equal(signInErrorText('Incorrect username or password.', 'x'), 'Incorrect username or password.');
  assert.equal(signInErrorText(undefined, 'Sign-in failed.'), 'Sign-in failed.');
});
