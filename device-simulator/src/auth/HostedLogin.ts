/**
 * Managed-login (hosted UI) sign-in for `oidc` brands: authorization code +
 * PKCE on the platform pool's domain, federated straight to the brand's IdP.
 *
 * The code exchange ends by writing the tokens in amazon-cognito-identity-js's
 * storage layout under the brand's app client, so from then on CognitoAuth.ts
 * (getIdToken, refreshSession, signOut) runs the session unchanged.
 */
import { getConfig } from '../config';
import { brands, currentBrand, setCurrentBrand } from './brand';
import type { Brand } from './brandConfig';
import {
  PENDING_SIGN_IN_KEY,
  OidcTokens,
  PendingSignIn,
  buildAuthorizeUrl,
  buildLogoutUrl,
  buildTokenRequestBody,
  codeChallengeS256,
  cognitoStorageEntries,
  cognitoUserKeys,
  createCodeVerifier,
  createState,
  lastAuthUserKey,
  parseOidcCallback,
  parsePendingSignIn,
  parseTokenResponse,
  redirectUriFor,
  stripOidcParams,
  tokenEndpoint,
  usernameFromTokens,
} from './oidc';

export type HostedSignInResult =
  | { status: 'none' }
  | { status: 'signedIn'; tokens: OidcTokens }
  | { status: 'error'; message: string };

function managedLoginDomain(): string {
  const domain = getConfig().cognitoDomain;
  if (!domain) throw new Error('Managed login is not configured (cognitoDomain is empty).');
  return domain;
}

/** Sends the browser to managed login for `brand`. Resolves only on failure. */
export async function beginHostedSignIn(brand: Brand = currentBrand()): Promise<void> {
  const domain = managedLoginDomain();
  const verifier = createCodeVerifier();
  const state = createState();
  const codeChallenge = await codeChallengeS256(verifier);
  const redirectUri = redirectUriFor(window.location.origin);
  const pending: PendingSignIn = { state, verifier, brandId: brand.id, redirectUri };
  sessionStorage.setItem(PENDING_SIGN_IN_KEY, JSON.stringify(pending));
  window.location.assign(buildAuthorizeUrl({
    domain, clientId: brand.clientId, redirectUri, idpName: brand.idpName, state, codeChallenge,
  }));
}

function takePendingSignIn(): PendingSignIn | null {
  try {
    const pending = parsePendingSignIn(sessionStorage.getItem(PENDING_SIGN_IN_KEY));
    sessionStorage.removeItem(PENDING_SIGN_IN_KEY);
    return pending;
  } catch {
    return null;
  }
}

function storeSession(clientId: string, tokens: OidcTokens): void {
  const username = usernameFromTokens(tokens);
  const previous = localStorage.getItem(lastAuthUserKey(clientId));
  if (previous && previous !== username) {
    for (const key of Object.values(cognitoUserKeys(clientId, previous))) localStorage.removeItem(key);
  }
  for (const [key, value] of cognitoStorageEntries(clientId, username, tokens)) {
    localStorage.setItem(key, value);
  }
}

async function finishFromUrl(): Promise<HostedSignInResult> {
  const callback = parseOidcCallback(window.location.search);
  if (callback.kind === 'none') return { status: 'none' };

  // The code and the verifier are single-use whatever happens next; take both
  // out of reach first so a reload cannot replay them.
  window.history.replaceState(window.history.state, '', stripOidcParams(window.location.href));
  const pending = takePendingSignIn();
  if (pending) setCurrentBrand(pending.brandId);

  if (callback.kind === 'error') {
    return { status: 'error', message: callback.description || callback.error };
  }
  if (!pending || pending.state !== callback.state) {
    return { status: 'error', message: 'The sign-in response does not match a sign-in started here. Please try again.' };
  }
  const brand = brands().find((b) => b.id === pending.brandId);
  if (!brand) return { status: 'error', message: `Unknown brand "${pending.brandId}".` };

  const res = await fetch(tokenEndpoint(managedLoginDomain()), {
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
    body: buildTokenRequestBody({
      clientId: brand.clientId,
      code: callback.code,
      redirectUri: pending.redirectUri,
      codeVerifier: pending.verifier,
    }),
  });
  let body: unknown = null;
  try { body = await res.json(); } catch { /* reported by parseTokenResponse */ }
  const tokens = parseTokenResponse(res.status, body);
  storeSession(brand.clientId, tokens);
  return { status: 'signedIn', tokens };
}

let completion: Promise<HostedSignInResult> | null = null;

/**
 * Completes a managed-login redirect if this page load is one (`?code=` /
 * `?error=`). Memoised, so StrictMode's double effect cannot spend the code
 * twice; never rejects.
 */
export function completeHostedSignIn(): Promise<HostedSignInResult> {
  if (!completion) {
    completion = finishFromUrl().catch((err: unknown): HostedSignInResult => ({
      status: 'error',
      message: err instanceof Error ? err.message : String(err),
    }));
  }
  return completion;
}

/** Managed-login sign-out URL for an `oidc` brand, null for a password brand. */
export function hostedLogoutUrl(brand: Brand = currentBrand()): string | null {
  const domain = getConfig().cognitoDomain;
  if (brand.login !== 'oidc' || !domain) return null;
  return buildLogoutUrl({
    domain, clientId: brand.clientId, logoutUri: redirectUriFor(window.location.origin),
  });
}
