import {
  CognitoUserPool,
  CognitoUser,
  AuthenticationDetails,
  CognitoUserAttribute,
  CognitoUserSession,
} from 'amazon-cognito-identity-js';
import { getConfig } from '../config';
import { currentBrand } from './brand';
import { hostedLogoutUrl } from './HostedLogin';

/**
 * The platform pool, on the CURRENT BRAND's app client. Every brand shares the
 * pool; the client decides how the user signs in and which storage keys
 * amazon-cognito-identity-js keeps the session under, so it is the brand's
 * everywhere (sign in, getSession, refresh, sign out) and never
 * config.cognitoClientId directly.
 */
function getUserPool(): CognitoUserPool {
  const config = getConfig();
  return new CognitoUserPool({
    UserPoolId: config.cognitoUserPoolId,
    ClientId: currentBrand().clientId,
  });
}

export interface AuthTokens {
  idToken: string;
  accessToken: string;
  refreshToken: string;
}

function sessionToTokens(session: CognitoUserSession): AuthTokens {
  return {
    idToken: session.getIdToken().getJwtToken(),
    accessToken: session.getAccessToken().getJwtToken(),
    refreshToken: session.getRefreshToken().getToken(),
  };
}

export function signIn(username: string, password: string): Promise<AuthTokens> {
  return new Promise((resolve, reject) => {
    const userPool = getUserPool();
    const cognitoUser = new CognitoUser({
      Username: username,
      Pool: userPool,
    });

    const authDetails = new AuthenticationDetails({
      Username: username,
      Password: password,
    });

    cognitoUser.authenticateUser(authDetails, {
      onSuccess(session: CognitoUserSession) {
        resolve(sessionToTokens(session));
      },
      onFailure(err: Error) {
        reject(err);
      },
    });
  });
}

export function signUp(
  username: string,
  password: string,
  email: string
): Promise<void> {
  return new Promise((resolve, reject) => {
    const userPool = getUserPool();
    const attributes = [
      new CognitoUserAttribute({ Name: 'email', Value: email }),
    ];

    userPool.signUp(username, password, attributes, [], (err, result) => {
      if (err) {
        reject(err);
        return;
      }
      resolve();
    });
  });
}

export function confirmSignUp(username: string, code: string): Promise<void> {
  return new Promise((resolve, reject) => {
    const userPool = getUserPool();
    const cognitoUser = new CognitoUser({
      Username: username,
      Pool: userPool,
    });

    cognitoUser.confirmRegistration(code, true, (err, result) => {
      if (err) {
        reject(err);
        return;
      }
      resolve();
    });
  });
}

/**
 * Clears the local session. For an `oidc` brand it then also navigates to
 * managed login's /logout, which drops its cookie and returns to this origin —
 * otherwise the next "Sign in with ..." would silently sign the same person
 * back in.
 */
export function signOut(): void {
  const userPool = getUserPool();
  const currentUser = userPool.getCurrentUser();
  if (currentUser) {
    currentUser.signOut();
  }
  const logoutUrl = hostedLogoutUrl();
  if (logoutUrl) window.location.assign(logoutUrl);
}

export function getCurrentSession(): Promise<AuthTokens> {
  return new Promise((resolve, reject) => {
    const userPool = getUserPool();
    const currentUser = userPool.getCurrentUser();

    if (!currentUser) {
      reject(new Error('No current user'));
      return;
    }

    currentUser.getSession(
      (err: Error | null, session: CognitoUserSession | null) => {
        if (err || !session) {
          reject(err || new Error('No session'));
          return;
        }
        if (!session.isValid()) {
          reject(new Error('Session is not valid'));
          return;
        }
        resolve(sessionToTokens(session));
      }
    );
  });
}

export async function getIdToken(): Promise<string> {
  const tokens = await getCurrentSession();
  return tokens.idToken;
}

/**
 * Force a Cognito token refresh using the stored refresh token. Safe to call
 * on page load / reload so the rest of the session runs on a freshly-issued
 * idToken (1h TTL) instead of the tail end of a token that may be minutes
 * away from expiry — which previously caused "request failed" after the
 * first chat message when the token expired mid-turn.
 */
export function refreshSession(): Promise<AuthTokens> {
  return new Promise((resolve, reject) => {
    const userPool = getUserPool();
    const currentUser = userPool.getCurrentUser();
    if (!currentUser) {
      reject(new Error('No current user'));
      return;
    }
    currentUser.getSession((err: Error | null, session: CognitoUserSession | null) => {
      if (err || !session) {
        reject(err || new Error('No session'));
        return;
      }
      currentUser.refreshSession(session.getRefreshToken(), (rerr, rsession) => {
        if (rerr || !rsession) {
          reject(rerr || new Error('Refresh failed'));
          return;
        }
        resolve(sessionToTokens(rsession));
      });
    });
  });
}

// ---------------------------------------------------------------------------
// Cognito Identity Pool credentials (federated from the User Pool session).
// Used for SigV4-signing /invocations and /ws calls to the AgentCore Runtime.
// ---------------------------------------------------------------------------
import { fromCognitoIdentityPool } from '@aws-sdk/credential-providers';
import type { AwsCredentialIdentity, AwsCredentialIdentityProvider } from '@aws-sdk/types';

let cachedProvider: AwsCredentialIdentityProvider | null = null;
let providerIdToken: string = '';

/**
 * Returns a cached credential provider that resolves to temporary AWS creds
 * for the currently logged-in user (authenticated Cognito role).
 * Rebuilt if the idToken changes (e.g. after refresh).
 */
function getCredentialProvider(idToken: string): AwsCredentialIdentityProvider {
  if (cachedProvider && providerIdToken === idToken) return cachedProvider;
  const config = getConfig();
  const providerName = `cognito-idp.${config.region}.amazonaws.com/${config.cognitoUserPoolId}`;
  cachedProvider = fromCognitoIdentityPool({
    clientConfig: { region: config.region },
    identityPoolId: config.cognitoIdentityPoolId,
    logins: { [providerName]: idToken },
  });
  providerIdToken = idToken;
  return cachedProvider;
}

/**
 * Resolves authenticated AWS credentials for the current user.
 * The SDK handles caching + refresh under the hood via the provider closure,
 * but we also invalidate the cached provider whenever the idToken changes.
 */
export async function getAwsCredentials(): Promise<AwsCredentialIdentity> {
  const idToken = await getIdToken();
  const provider = getCredentialProvider(idToken);
  return provider();
}
