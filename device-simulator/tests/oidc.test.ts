// Run from device-simulator/ with `node --test tests/*.test.ts` (Node 22 strips the types itself).
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { CognitoUserPool } from 'amazon-cognito-identity-js';

import {
  buildAuthorizeUrl, buildLogoutUrl, buildTokenRequestBody, codeChallengeS256, cognitoStorageEntries,
  createCodeVerifier, createState, parseOidcCallback, parsePendingSignIn, parseTokenResponse,
  redirectUriFor, stripOidcParams, tokenEndpoint, usernameFromTokens, PENDING_SIGN_IN_KEY,
} from '../src/auth/oidc.ts';

const DOMAIN = 'smarthome-123.auth.us-west-2.amazoncognito.com';

function jwt(payload: object): string {
  const b = (o: object) => Buffer.from(JSON.stringify(o)).toString('base64url');
  return `${b({ alg: 'RS256', kid: 'k' })}.${b(payload)}.sig`;
}

test('the code verifier is 43-128 unreserved characters and fresh each time', () => {
  const a = createCodeVerifier();
  const b = createCodeVerifier();
  assert.match(a, /^[A-Za-z0-9\-._~]{43,128}$/);
  assert.notEqual(a, b);
  // 64 random bytes -> 86 base64url characters, from the injected source.
  assert.equal(createCodeVerifier((bytes) => bytes.fill(0)), 'A'.repeat(86));
});

test('the state is unguessable base64url', () => {
  assert.match(createState(), /^[A-Za-z0-9_-]{43}$/);
  assert.notEqual(createState(), createState());
});

test('the S256 challenge matches the RFC 7636 appendix B vector', async () => {
  assert.equal(
    await codeChallengeS256('dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk'),
    'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM',
  );
});

test('the authorize URL goes to the platform domain, straight to the brand IdP, with PKCE', () => {
  const redirectUri = redirectUriFor('https://chat.example.com');
  assert.equal(redirectUri, 'https://chat.example.com/');
  const url = buildAuthorizeUrl({
    domain: DOMAIN, clientId: 'client-b', redirectUri, idpName: 'AWS-B', state: 'st', codeChallenge: 'ch',
  });
  assert.equal(url,
    `https://${DOMAIN}/oauth2/authorize?response_type=code&client_id=client-b`
    + '&redirect_uri=https%3A%2F%2Fchat.example.com%2F&identity_provider=AWS-B'
    + '&scope=openid+email+profile&state=st&code_challenge=ch&code_challenge_method=S256');
});

test('a domain written as a URL is normalised, and no idpName means no identity_provider', () => {
  const url = new URL(buildAuthorizeUrl({
    domain: `https://${DOMAIN}/`, clientId: 'c', redirectUri: 'https://x/', state: 's', codeChallenge: 'h',
  }));
  assert.equal(url.origin, `https://${DOMAIN}`);
  assert.equal(url.pathname, '/oauth2/authorize');
  assert.equal(url.searchParams.has('identity_provider'), false);
  assert.equal(tokenEndpoint(`${DOMAIN}/`), `https://${DOMAIN}/oauth2/token`);
});

test('the token request is the authorization_code grant of a public client', () => {
  const body = buildTokenRequestBody({
    clientId: 'client-b', code: 'the-code', redirectUri: 'https://chat.example.com/', codeVerifier: 'v'.repeat(43),
  });
  assert.equal(body,
    'grant_type=authorization_code&client_id=client-b&code=the-code'
    + `&redirect_uri=https%3A%2F%2Fchat.example.com%2F&code_verifier=${'v'.repeat(43)}`);
  assert.ok(!body.includes('client_secret'));
});

test('the logout URL returns to the origin with a trailing slash', () => {
  assert.equal(
    buildLogoutUrl({ domain: DOMAIN, clientId: 'client-b', logoutUri: redirectUriFor('https://chat.example.com/') }),
    `https://${DOMAIN}/logout?client_id=client-b&logout_uri=https%3A%2F%2Fchat.example.com%2F`);
});

test('the redirect is read as a code, an error, or nothing', () => {
  assert.deepEqual(parseOidcCallback(''), { kind: 'none' });
  assert.deepEqual(parseOidcCallback('?brand=aws-b'), { kind: 'none' });
  assert.deepEqual(parseOidcCallback('?code=c1&state=s1'), { kind: 'code', code: 'c1', state: 's1' });
  assert.deepEqual(
    parseOidcCallback('?error=access_denied&error_description=User+cancelled&state=s1'),
    { kind: 'error', error: 'access_denied', description: 'User cancelled', state: 's1' });
});

test('cleaning the callback URL drops only the OAuth parameters', () => {
  assert.equal(stripOidcParams('https://chat.example.com/?code=c&state=s'), '/');
  assert.equal(stripOidcParams('https://chat.example.com/?brand=aws-b&code=c&state=s#x'), '/?brand=aws-b#x');
  assert.equal(
    stripOidcParams('https://chat.example.com/?error=e&error_description=d&state=s&brand=aws-b'),
    '/?brand=aws-b');
});

test('a pending sign-in is only trusted when every field is there', () => {
  assert.equal(PENDING_SIGN_IN_KEY, 'smarthome.oidc.pending');
  const ok = { state: 's', verifier: 'v', brandId: 'aws-b', redirectUri: 'https://x/' };
  assert.deepEqual(parsePendingSignIn(JSON.stringify(ok)), ok);
  assert.equal(parsePendingSignIn(null), null);
  assert.equal(parsePendingSignIn('{not json'), null);
  assert.equal(parsePendingSignIn(JSON.stringify({ ...ok, verifier: '' })), null);
});

test('the token response is read, and a refused exchange says why', () => {
  assert.deepEqual(
    parseTokenResponse(200, { id_token: 'i', access_token: 'a', refresh_token: 'r', expires_in: 3600 }),
    { idToken: 'i', accessToken: 'a', refreshToken: 'r' });
  assert.deepEqual(parseTokenResponse(200, { id_token: 'i', access_token: 'a' }),
    { idToken: 'i', accessToken: 'a', refreshToken: '' });
  assert.throws(() => parseTokenResponse(400, { error: 'invalid_grant' }), /invalid_grant/);
  assert.throws(() => parseTokenResponse(500, null), /HTTP 500/);
  assert.throws(() => parseTokenResponse(200, { access_token: 'a' }), /no id_token/);
});

test('the storage username is the federated cognito:username', () => {
  const idToken = jwt({ sub: 'sub-1', 'cognito:username': 'AWS-B_abc123', name: '张三' });
  assert.equal(usernameFromTokens({ idToken }), 'AWS-B_abc123');
  assert.equal(usernameFromTokens({ idToken: jwt({ sub: 's' }), accessToken: jwt({ username: 'u-2' }) }), 'u-2');
  assert.throws(() => usernameFromTokens({ idToken: 'garbage' }), /cognito:username/);
});

test('the storage entries use the amazon-cognito-identity-js key layout', () => {
  assert.deepEqual(
    cognitoStorageEntries('client-b', 'AWS-B_abc123', { idToken: 'I', accessToken: 'A', refreshToken: 'R' }),
    [
      ['CognitoIdentityServiceProvider.client-b.AWS-B_abc123.idToken', 'I'],
      ['CognitoIdentityServiceProvider.client-b.AWS-B_abc123.accessToken', 'A'],
      ['CognitoIdentityServiceProvider.client-b.AWS-B_abc123.refreshToken', 'R'],
      ['CognitoIdentityServiceProvider.client-b.AWS-B_abc123.clockDrift', '0'],
      ['CognitoIdentityServiceProvider.client-b.LastAuthUser', 'AWS-B_abc123'],
    ]);
});

// ---------------------------------------------------------------------------
// The stored session against the real library, so a layout drift shows here
// rather than as a federated user bounced back to the login page.
// ---------------------------------------------------------------------------

class MemoryStorage {
  data = new Map<string, string>();
  getItem(k: string) { return this.data.has(k) ? this.data.get(k)! : null; }
  setItem(k: string, v: string) { this.data.set(k, String(v)); }
  removeItem(k: string) { this.data.delete(k); }
  clear() { this.data.clear(); }
}

function storedPool(tokens: { idToken: string; accessToken: string; refreshToken: string }) {
  const storage = new MemoryStorage();
  const username = usernameFromTokens(tokens);
  for (const [k, v] of cognitoStorageEntries('client-b', username, tokens)) storage.setItem(k, v);
  const pool = new CognitoUserPool({ UserPoolId: 'us-west-2_Pool1', ClientId: 'client-b', Storage: storage });
  return { pool, storage };
}

function getSession(user: any): Promise<any> {
  return new Promise((resolve, reject) => user.getSession((err: any, s: any) => (err ? reject(err) : resolve(s))));
}

test('amazon-cognito-identity-js picks the stored federated session up as the current user', async () => {
  const now = Math.floor(Date.now() / 1000);
  const idToken = jwt({ 'cognito:username': 'AWS-B_abc123', iat: now, exp: now + 3600 });
  const accessToken = jwt({ username: 'AWS-B_abc123', iat: now, exp: now + 3600 });
  const { pool } = storedPool({ idToken, accessToken, refreshToken: 'refresh-1' });

  const user = pool.getCurrentUser();
  assert.ok(user);
  assert.equal(user.getUsername(), 'AWS-B_abc123');
  const session = await getSession(user);
  assert.equal(session.isValid(), true);
  assert.equal(session.getIdToken().getJwtToken(), idToken);
  assert.equal(session.getRefreshToken().getToken(), 'refresh-1');
});

test('an expired stored session refreshes over REFRESH_TOKEN_AUTH on the brand client', async (t) => {
  const now = Math.floor(Date.now() / 1000);
  const stale = { iat: now - 7200, exp: now - 3600 };
  const { pool, storage } = storedPool({
    idToken: jwt({ 'cognito:username': 'AWS-B_abc123', ...stale }),
    accessToken: jwt({ username: 'AWS-B_abc123', ...stale }),
    refreshToken: 'refresh-1',
  });
  const freshId = jwt({ 'cognito:username': 'AWS-B_abc123', iat: now, exp: now + 3600 });
  const freshAccess = jwt({ username: 'AWS-B_abc123', iat: now, exp: now + 3600 });

  const requests: Array<{ target: string; body: any }> = [];
  t.mock.method(globalThis, 'fetch', async (_url: string, init: any) => {
    requests.push({ target: init.headers['X-Amz-Target'], body: JSON.parse(init.body) });
    return new Response(JSON.stringify({
      AuthenticationResult: { IdToken: freshId, AccessToken: freshAccess, ExpiresIn: 3600, TokenType: 'Bearer' },
    }), { status: 200 });
  });

  const session = await getSession(pool.getCurrentUser());
  assert.equal(requests.length, 1);
  assert.equal(requests[0].target, 'AWSCognitoIdentityProviderService.InitiateAuth');
  assert.equal(requests[0].body.AuthFlow, 'REFRESH_TOKEN_AUTH');
  assert.equal(requests[0].body.ClientId, 'client-b');
  assert.equal(requests[0].body.AuthParameters.REFRESH_TOKEN, 'refresh-1');
  assert.equal(session.getIdToken().getJwtToken(), freshId);
  // Cached back under the same keys, the refresh token kept.
  assert.equal(storage.getItem('CognitoIdentityServiceProvider.client-b.AWS-B_abc123.idToken'), freshId);
  assert.equal(storage.getItem('CognitoIdentityServiceProvider.client-b.AWS-B_abc123.refreshToken'), 'refresh-1');
});
