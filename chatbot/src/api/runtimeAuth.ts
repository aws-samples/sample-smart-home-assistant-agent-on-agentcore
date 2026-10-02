/**
 * Calling the agent runtimes with the user's own idToken.
 *
 * The text, bundles and voice runtimes are CUSTOM_JWT: AgentCore Identity
 * validates the bearer at the edge and the container reads that verified token
 * as its only source of identity (agent/caller.py). They used to be AWS_IAM, with
 * this app signing every call through Identity Pool credentials and passing the
 * token in a custom header the edge never checked.
 *
 * HTTP: `Authorization: Bearer <idToken>`.
 * WebSocket: browsers cannot set headers on the upgrade, so the token travels as
 * the subprotocol pair `["base64UrlBearerAuthorization.<b64url token>",
 * "base64UrlBearerAuthorization"]`; the edge turns it back into `Authorization`
 * before the container sees the request. Measured on a real Chromium, 2026-10-02.
 */
import { isSessionConflictResponse, retryOnSessionConflict } from './sessionConflict';

export { bearerSubprotocols, tokenExpiresSoon, voiceSocketTarget } from './wsBearer';

function runtimeUrl(region: string, agentRuntimeArn: string, suffix: 'invocations',
                    scheme: 'https'): string {
  return `${scheme}://bedrock-agentcore.${region}.amazonaws.com/runtimes/`
    + `${encodeURIComponent(agentRuntimeArn)}/${suffix}`;
}

async function bearerPost(url: string, idToken: string, sessionId: string, body: unknown,
                          extraHeaders: Record<string, string>): Promise<Response> {
  const bodyStr = JSON.stringify(body);
  return retryOnSessionConflict(() => fetch(url, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${idToken}`,
      'X-Amzn-Bedrock-AgentCore-Runtime-Session-Id': sessionId,
      ...extraHeaders,
    },
    body: bodyStr,
  }), isSessionConflictResponse);
}

/** POST /invocations on a runtime, authenticated as the signed-in user. */
export function runtimeInvocationsFetch(p: {
  agentRuntimeArn: string;
  region: string;
  idToken: string;
  sessionId: string;
  body: unknown;
  extraHeaders?: Record<string, string>;
}): Promise<Response> {
  return bearerPost(runtimeUrl(p.region, p.agentRuntimeArn, 'invocations', 'https'),
                    p.idToken, p.sessionId, p.body, p.extraHeaders ?? {});
}

/**
 * POST /{target}/invocations on the A/B (optimization) gateway. The gateway is
 * CUSTOM_JWT too and passes the same bearer through to the runtime target.
 */
export function gatewayInvocationsFetch(p: {
  gatewayUrl: string;
  targetName: string;
  idToken: string;
  sessionId: string;
  body: unknown;
  extraHeaders?: Record<string, string>;
}): Promise<Response> {
  const base = p.gatewayUrl.replace(/\/+$/, '');
  return bearerPost(`${base}/${p.targetName}/invocations`, p.idToken, p.sessionId,
                    p.body, p.extraHeaders ?? {});
}

/**
 * A bedrock-agentcore SDK client that authenticates as the signed-in user.
 *
 * For runtime operations the SDK has no bearer mode, so the request is signed as
 * usual and a finalize-step middleware then swaps the SigV4 headers for
 * `Authorization: Bearer <idToken>`. Measured 2026-10-02: a CUSTOM_JWT runtime
 * refuses SigV4 on every operation ("Authorization method mismatch"), including
 * InvokeAgentRuntimeCommand and StopRuntimeSession, and accepts this. The SDK's
 * event-stream parsing of the command output is kept intact.
 *
 * Only for runtime data-plane calls. The Browser tool (UpdateBrowserStream) is
 * not a runtime and stays on Identity Pool credentials.
 */
export async function bearerAgentCoreClient(region: string,
                                            getToken: () => Promise<string>) {
  const sdk = await import('@aws-sdk/client-bedrock-agentcore');
  const client = new sdk.BedrockAgentCoreClient({
    region,
    // Never used to authenticate: the middleware below replaces the signature.
    credentials: { accessKeyId: 'BEARER', secretAccessKey: 'BEARER' },
  });
  client.middlewareStack.add((next: any) => async (args: any) => {
    const headers = args.request.headers as Record<string, string>;
    for (const k of Object.keys(headers)) {
      if (/^(authorization|x-amz-date|x-amz-security-token|x-amz-content-sha256)$/i.test(k)) {
        delete headers[k];
      }
    }
    headers.authorization = `Bearer ${await getToken()}`;
    return next(args);
  }, { step: 'finalizeRequest', name: 'bearerAuth', priority: 'low' });
  return { sdk, client };
}
