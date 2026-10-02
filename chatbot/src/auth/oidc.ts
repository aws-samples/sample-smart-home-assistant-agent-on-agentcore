/**
 * Authorization code + PKCE against the platform pool's Cognito managed login,
 * for brands that sign in through their own identity provider.
 *
 * The tokens that come back are written in amazon-cognito-identity-js's own
 * localStorage layout, so the session code in CognitoAuth.ts (getSession, and
 * refreshSession over REFRESH_TOKEN_AUTH) treats a federated user exactly like
 * a password one.
 *
 * Dependency-free so `node --test` can load it.
 */

export const OIDC_SCOPE = 'openid email profile';

/** sessionStorage key of the in-flight sign-in (state + verifier). */
export const PENDING_SIGN_IN_KEY = 'smarthome.oidc.pending';

/** Query parameters managed login appends to the redirect URI. */
const CALLBACK_PARAMS = ['code', 'state', 'error', 'error_description', 'error_uri'];

export interface OidcTokens {
  idToken: string;
  accessToken: string;
  refreshToken: string;
}

export interface PendingSignIn {
  state: string;
  verifier: string;
  brandId: string;
  redirectUri: string;
}

export type OidcCallback =
  | { kind: 'none' }
  | { kind: 'code'; code: string; state: string }
  | { kind: 'error'; error: string; description: string; state: string };

export function base64UrlEncode(bytes: Uint8Array): string {
  let binary = '';
  for (let i = 0; i < bytes.length; i++) binary += String.fromCharCode(bytes[i]);
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

type RandomFill = (bytes: Uint8Array) => Uint8Array;
const cryptoFill: RandomFill = (bytes) => crypto.getRandomValues(bytes);

/** RFC 7636 code verifier: 64 random bytes, base64url, so 86 unreserved chars. */
export function createCodeVerifier(fill: RandomFill = cryptoFill): string {
  return base64UrlEncode(fill(new Uint8Array(64)));
}

/** The CSRF `state`: 32 random bytes, base64url. */
export function createState(fill: RandomFill = cryptoFill): string {
  return base64UrlEncode(fill(new Uint8Array(32)));
}

/** S256 code challenge: base64url(SHA-256(ascii(verifier))), unpadded. */
export async function codeChallengeS256(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier));
  return base64UrlEncode(new Uint8Array(digest));
}

/** `https://<domain>` whether the config gives a bare host or a URL. */
export function hostedUiBase(domain: string): string {
  const host = domain.trim().replace(/^https?:\/\//i, '').replace(/\/+$/, '');
  return `https://${host}`;
}

/**
 * The redirect (and logout) URI: the page origin with a trailing slash. It must
 * match a callback / sign-out URL registered on the app client exactly.
 */
export function redirectUriFor(origin: string): string {
  return `${origin.replace(/\/+$/, '')}/`;
}

export function buildAuthorizeUrl(p: {
  domain: string;
  clientId: string;
  redirectUri: string;
  state: string;
  codeChallenge: string;
  idpName?: string;
}): string {
  const qs = new URLSearchParams();
  qs.set('response_type', 'code');
  qs.set('client_id', p.clientId);
  qs.set('redirect_uri', p.redirectUri);
  // Without it managed login shows its own provider chooser instead of going
  // straight to the brand's IdP.
  if (p.idpName) qs.set('identity_provider', p.idpName);
  qs.set('scope', OIDC_SCOPE);
  qs.set('state', p.state);
  qs.set('code_challenge', p.codeChallenge);
  qs.set('code_challenge_method', 'S256');
  return `${hostedUiBase(p.domain)}/oauth2/authorize?${qs.toString()}`;
}

export function tokenEndpoint(domain: string): string {
  return `${hostedUiBase(domain)}/oauth2/token`;
}

/** application/x-www-form-urlencoded body of the code exchange (public client). */
export function buildTokenRequestBody(p: {
  clientId: string;
  code: string;
  redirectUri: string;
  codeVerifier: string;
}): string {
  return new URLSearchParams({
    grant_type: 'authorization_code',
    client_id: p.clientId,
    code: p.code,
    redirect_uri: p.redirectUri,
    code_verifier: p.codeVerifier,
  }).toString();
}

/** Managed-login sign-out, so its cookie cannot sign the same person back in. */
export function buildLogoutUrl(p: { domain: string; clientId: string; logoutUri: string }): string {
  const qs = new URLSearchParams({ client_id: p.clientId, logout_uri: p.logoutUri });
  return `${hostedUiBase(p.domain)}/logout?${qs.toString()}`;
}

/** What managed login sent back on the redirect, if anything. */
export function parseOidcCallback(search: string): OidcCallback {
  const qs = new URLSearchParams(search);
  const error = qs.get('error');
  if (error) {
    return {
      kind: 'error',
      error,
      description: qs.get('error_description') ?? '',
      state: qs.get('state') ?? '',
    };
  }
  const code = qs.get('code');
  if (code) return { kind: 'code', code, state: qs.get('state') ?? '' };
  return { kind: 'none' };
}

/**
 * `href` without the callback parameters, as a path + query + hash for
 * history.replaceState. Every other parameter (`?brand=` included) is kept.
 */
export function stripOidcParams(href: string): string {
  const url = new URL(href);
  for (const name of CALLBACK_PARAMS) url.searchParams.delete(name);
  return `${url.pathname}${url.search}${url.hash}`;
}

export function parsePendingSignIn(raw: string | null): PendingSignIn | null {
  if (!raw) return null;
  try {
    const p = JSON.parse(raw);
    const ok = p && ['state', 'verifier', 'brandId', 'redirectUri']
      .every((k) => typeof p[k] === 'string' && p[k] !== '');
    return ok ? { state: p.state, verifier: p.verifier, brandId: p.brandId, redirectUri: p.redirectUri } : null;
  } catch {
    return null;
  }
}

/** The tokens of a /oauth2/token response, or an Error carrying what went wrong. */
export function parseTokenResponse(status: number, body: unknown): OidcTokens {
  const b = (body && typeof body === 'object' ? body : {}) as Record<string, unknown>;
  if (status < 200 || status >= 300 || typeof b.error === 'string') {
    const error = typeof b.error === 'string' ? b.error : `HTTP ${status}`;
    const description = typeof b.error_description === 'string' ? `: ${b.error_description}` : '';
    throw new Error(`Token exchange failed (${error}${description})`);
  }
  if (typeof b.id_token !== 'string' || typeof b.access_token !== 'string') {
    throw new Error('Token exchange returned no id_token / access_token');
  }
  return {
    idToken: b.id_token,
    accessToken: b.access_token,
    refreshToken: typeof b.refresh_token === 'string' ? b.refresh_token : '',
  };
}

export function decodeJwtPayload(token: string): Record<string, unknown> | null {
  try {
    const part = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    const padded = part + '='.repeat((4 - (part.length % 4)) % 4);
    const bytes = Uint8Array.from(atob(padded), (c) => c.charCodeAt(0));
    const payload = JSON.parse(new TextDecoder().decode(bytes));
    return payload && typeof payload === 'object' ? payload : null;
  } catch {
    return null;
  }
}

/**
 * The pool username the tokens belong to (`AWS-B_abc123` for a federated user),
 * which is what amazon-cognito-identity-js keys its storage on.
 */
export function usernameFromTokens(tokens: { idToken: string; accessToken?: string }): string {
  const fromId = decodeJwtPayload(tokens.idToken)?.['cognito:username'];
  if (typeof fromId === 'string' && fromId) return fromId;
  const fromAccess = tokens.accessToken ? decodeJwtPayload(tokens.accessToken)?.username : undefined;
  if (typeof fromAccess === 'string' && fromAccess) return fromAccess;
  throw new Error('The sign-in token carries no cognito:username');
}

/** amazon-cognito-identity-js's key for the signed-in user of an app client. */
export function lastAuthUserKey(clientId: string): string {
  return `CognitoIdentityServiceProvider.${clientId}.LastAuthUser`;
}

/** amazon-cognito-identity-js's per-user session keys. */
export function cognitoUserKeys(clientId: string, username: string): {
  idToken: string; accessToken: string; refreshToken: string; clockDrift: string;
} {
  const prefix = `CognitoIdentityServiceProvider.${clientId}.${username}`;
  return {
    idToken: `${prefix}.idToken`,
    accessToken: `${prefix}.accessToken`,
    refreshToken: `${prefix}.refreshToken`,
    clockDrift: `${prefix}.clockDrift`,
  };
}

/**
 * The localStorage entries amazon-cognito-identity-js would have written after
 * signing `username` in on `clientId`; LastAuthUser last, as the library does.
 */
export function cognitoStorageEntries(
  clientId: string,
  username: string,
  tokens: OidcTokens,
): Array<[string, string]> {
  const k = cognitoUserKeys(clientId, username);
  return [
    [k.idToken, tokens.idToken],
    [k.accessToken, tokens.accessToken],
    [k.refreshToken, tokens.refreshToken],
    [k.clockDrift, '0'],
    [lastAuthUserKey(clientId), username],
  ];
}
