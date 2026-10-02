/**
 * The user's idToken on a browser WebSocket upgrade, for a CUSTOM_JWT runtime.
 *
 * Browsers cannot set headers on the upgrade, so the token travels as the
 * subprotocol pair `["base64UrlBearerAuthorization.<b64url token>",
 * "base64UrlBearerAuthorization"]`; the AgentCore edge turns it back into
 * `Authorization` before the container sees the request. Measured on a real
 * Chromium, 2026-10-02. Dependency-free so `node --test` can load it.
 */

export const WS_BEARER_SENTINEL = 'base64UrlBearerAuthorization';

// The bedrock-agentcore SDK refuses an encoded subprotocol token over 4096
// characters. A refusal on the WebSocket upgrade reaches JavaScript only as close
// code 1006 with no status, so the limit is checked here where it can be said.
export const WS_TOKEN_LIMIT = 4096;

function base64Url(text: string): string {
  // idTokens are ASCII, so btoa is safe; the replacements make it URL-safe.
  return btoa(text).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

/** The subprotocol pair that carries `idToken` on a browser WebSocket upgrade. */
export function bearerSubprotocols(idToken: string): string[] {
  const encoded = base64Url(idToken);
  if (encoded.length > WS_TOKEN_LIMIT) {
    throw new Error(
      `Sign-in token is too large for a voice connection (${encoded.length} > `
      + `${WS_TOKEN_LIMIT} characters). Ask an administrator to reduce your grants.`);
  }
  return [`${WS_BEARER_SENTINEL}.${encoded}`, WS_BEARER_SENTINEL];
}

/** True when the token expires within `marginSeconds` (or cannot be read). */
export function tokenExpiresSoon(idToken: string, marginSeconds = 120): boolean {
  try {
    const payload = JSON.parse(atob(idToken.split('.')[1].replace(/-/g, '+').replace(/_/g, '/')));
    return typeof payload.exp !== 'number' || payload.exp * 1000 - Date.now() < marginSeconds * 1000;
  } catch {
    return true;
  }
}

/** URL + subprotocols for the voice runtime's /ws, authenticated as the user. */
export function voiceSocketTarget(p: {
  agentRuntimeArn: string;
  region: string;
  idToken: string;
  sessionId: string;
}): { url: string; protocols: string[] } {
  const qs = new URLSearchParams({
    qualifier: 'DEFAULT',
    'X-Amzn-Bedrock-AgentCore-Runtime-Session-Id': p.sessionId,
  });
  return {
    url: `wss://bedrock-agentcore.${p.region}.amazonaws.com/runtimes/`
      + `${encodeURIComponent(p.agentRuntimeArn)}/ws?${qs.toString()}`,
    protocols: bearerSubprotocols(p.idToken),
  };
}
