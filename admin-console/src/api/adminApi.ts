import { getIdToken } from '../auth/CognitoAuth';
import { AdminRole, NO_ROLE, brandAdminRefusal } from '../auth/roles';
import { getConfig } from '../config';
import { translate } from '../i18n';
import { brandScope, layerOf, Layer } from './configLayers';
import {
  SupportTicketList, parseTicketList, ticketQuery,
} from '../components/SupportTickets/supportTickets';

export interface SkillItem {
  userId: string;
  skillName: string;
  description: string;
  instructions: string;
  allowedTools: string[];
  license?: string;
  compatibility?: string;
  metadata?: Record<string, string>;
  createdAt?: string;
  updatedAt?: string;
}

export interface SkillInput {
  userId: string;
  skillName: string;
  description: string;
  instructions: string;
  allowedTools: string[];
  license?: string;
  compatibility?: string;
  metadata?: Record<string, string>;
}

export interface SkillFile {
  path: string;
  size: number;
  lastModified: string;
}

function getBaseUrl(): string {
  const url = getConfig().adminApiUrl;
  return url.endsWith('/') ? url.slice(0, -1) : url;
}

// ---------------------------------------------------------------------------
// A brand administrator's refusals
// ---------------------------------------------------------------------------

/** The caller's role, set by App once it has read the idToken. Only consulted to
 *  recognise a 403 the server sent without naming the role (roles.brandAdminRefusal). */
let callerRole: AdminRole = NO_ROLE;

export function setCallerRole(role: AdminRole): void {
  callerRole = role;
}

/** The admin API refused a brand administrator (403 with `role: "brand-admin"`).
 *
 *  Its message is the console's own sentence, "not permitted for a brand
 *  administrator", in the language on screen, so every page that shows `err.message`
 *  says the same thing; the server's words are kept in `detail`. */
export class AdminForbiddenError extends Error {
  constructor(message: string, readonly detail: string, readonly brands: string[]) {
    super(message);
    this.name = 'AdminForbiddenError';
  }
}

export function isForbidden(err: unknown): err is AdminForbiddenError {
  return err instanceof AdminForbiddenError;
}

/** `fallback` when the server refuses a brand administrator, else the result (or
 *  the error) as it is. For the reads a page only shows for context, such as the
 *  platform layer above a brand: a brand admin is not served that layer, and losing
 *  it must cost that one figure, not the page. */
export async function unlessForbidden<T>(p: Promise<T>, fallback: T): Promise<T> {
  try {
    return await p;
  } catch (err) {
    if (isForbidden(err)) return fallback;
    throw err;
  }
}

/** Every admin API request goes through here, so a brand administrator's 403 is one
 *  typed error with one message rather than whatever each caller's fallback text
 *  says. Anything else, including a 403 to a platform admin and every request that
 *  is not to the admin API (an S3 presigned upload), is returned untouched. */
async function apiFetch(url: string, init?: RequestInit): Promise<Response> {
  const res = await fetch(url, init);
  if (res.status !== 403 || !url.startsWith(getBaseUrl())) return res;
  const body = await res.clone().json().catch(() => ({}));
  const refusal = brandAdminRefusal(res.status, body, callerRole);
  if (!refusal) return res;
  const message = refusal.detail
    ? translate('roles.forbiddenDetail', { detail: refusal.detail })
    : translate('roles.forbidden');
  throw new AdminForbiddenError(message, refusal.detail, refusal.brands);
}

async function authHeaders(): Promise<Record<string, string>> {
  const token = await getIdToken();
  return {
    Authorization: `Bearer ${token}`,
    'Content-Type': 'application/json',
  };
}

export async function listSkills(userId: string = '__global__'): Promise<SkillItem[]> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills?userId=${encodeURIComponent(userId)}`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to list skills (${res.status})`);
  }
  const data = await res.json();
  return data.skills || [];
}

export async function getSkill(userId: string, skillName: string): Promise<SkillItem> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${encodeURIComponent(skillName)}`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to get skill (${res.status})`);
  }
  return res.json();
}

export async function createSkill(skill: SkillInput): Promise<void> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/skills`, {
    method: 'POST',
    headers,
    body: JSON.stringify(skill),
  });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to create skill (${res.status})`);
  }
}

export async function updateSkill(
  userId: string,
  skillName: string,
  updates: Partial<Pick<SkillInput, 'description' | 'instructions' | 'allowedTools' | 'license' | 'compatibility' | 'metadata'>>
): Promise<void> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${encodeURIComponent(skillName)}`,
    {
      method: 'PUT',
      headers,
      body: JSON.stringify(updates),
    }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to update skill (${res.status})`);
  }
}

export async function deleteSkill(userId: string, skillName: string): Promise<void> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${encodeURIComponent(skillName)}`,
    { method: 'DELETE', headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to delete skill (${res.status})`);
  }
}

export async function listUsers(): Promise<string[]> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/skills/users`, { headers });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to list users (${res.status})`);
  }
  const data = await res.json();
  return data.userIds || [];
}

// ---------------------------------------------------------------------------
// Brands
// ---------------------------------------------------------------------------

/** One ACTIVE brand from the registry (`("__brand__", <id>)` rows, shared/brands.py). */
export interface BrandInfo {
  id: string;
  displayName: string;
  /** `password` = platform accounts; `oidc` = a federated IdP (`idpName`). */
  login: string;
  color?: string;
  idpName?: string;
  appClientIds: string[];
  /** `__brand_<id>__`: the userId every brand-layer row is stored under, and the
   *  scope key the admin API takes wherever it takes `__global__`. */
  scope: string;
  /** Gateway request quotas (shared/brand_quotas.py). Absent = no limit of that kind. */
  quota?: BrandQuota;
  /** Tokens per calendar month (UTC), a reporting line for the dashboard. Absent = no budget. */
  tokenBudgetMonthly?: number;
  /** The brand's subset of the device catalog. Absent = the whole catalog; `[]` = none. */
  deviceIds?: string[];
}

export interface BrandQuota {
  requestsPerMinute?: number;
  perUserRequestsPerMinute?: number;
}

/** One catalog device, as GET /brands lists it for the Devices tab. */
export interface CatalogDevice {
  deviceId: string;
  deviceType: string;
  room: string;
  displayName: { en?: string; zh?: string } | string;
}

function toBrandInfo(b: any): BrandInfo {
  const quota: BrandQuota = {};
  if (b.quota && typeof b.quota === 'object') {
    if (Number.isFinite(b.quota.requestsPerMinute)) quota.requestsPerMinute = b.quota.requestsPerMinute;
    if (Number.isFinite(b.quota.perUserRequestsPerMinute)) {
      quota.perUserRequestsPerMinute = b.quota.perUserRequestsPerMinute;
    }
  }
  return {
    id: b.id,
    displayName: b.displayName || b.id,
    login: b.login || 'password',
    color: b.color || undefined,
    idpName: b.idpName || undefined,
    appClientIds: Array.isArray(b.appClientIds) ? b.appClientIds : [],
    // Derived when absent rather than trusted blindly: every write the console
    // makes at a brand scope goes to this key.
    scope: b.scope || brandScope(b.id),
    ...(Object.keys(quota).length ? { quota } : {}),
    ...(Number.isFinite(b.tokenBudgetMonthly) ? { tokenBudgetMonthly: b.tokenBudgetMonthly } : {}),
    // Kept distinct from "absent": [] is a brand with no devices, not the whole catalog.
    ...(Array.isArray(b.deviceIds) ? { deviceIds: b.deviceIds.map(String) } : {}),
  };
}

/** GET /brands: the brands, and the device catalog their `deviceIds` pick from. */
export async function getBrandsAndCatalog(): Promise<{ brands: BrandInfo[]; deviceCatalog: CatalogDevice[] }> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/brands`, { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to list brands (${res.status})`);
  }
  const data = await res.json();
  const brands = (Array.isArray(data.brands) ? data.brands : [])
    .filter((b: any) => b && typeof b.id === 'string' && brandScope(b.id))
    .map(toBrandInfo);
  const deviceCatalog = (Array.isArray(data.deviceCatalog) ? data.deviceCatalog : [])
    .filter((d: any) => d && typeof d.deviceId === 'string');
  return { brands, deviceCatalog };
}

export async function listBrands(): Promise<BrandInfo[]> {
  return (await getBrandsAndCatalog()).brands;
}

/** PUT /brands body. A field left out is unchanged; `null` removes it. */
export interface BrandUpdate {
  id: string;
  quota?: BrandQuota | null;
  tokenBudgetMonthly?: number | null;
  deviceIds?: string[] | null;
}

export interface RateLimitFailure {
  gateway: string;
  rateLimitId?: string;
  reason: string;
}

export interface RateLimitReport {
  ok: boolean;
  gateways: { gateway: string; gatewayId: string;
    rateLimits: { rateLimitId: string; action: string; status: string }[] }[];
  failed: RateLimitFailure[];
}

/** A quota save whose gateway rate limits did not all reach ACTIVE.
 *
 *  Thrown, never returned, like ToolPolicyFailedError: the registry row IS saved
 *  (`saved`), but the gateways may still enforce the old limits, and reporting that
 *  as success is the bug this exists to prevent. */
export class BrandRateLimitError extends Error {
  constructor(message: string, readonly failed: RateLimitFailure[], readonly saved: boolean) {
    super(message);
    this.name = 'BrandRateLimitError';
  }
}

export async function updateBrand(update: BrandUpdate): Promise<{ brand: BrandInfo; rateLimits?: RateLimitReport }> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/brands`, {
    method: 'PUT',
    headers: { ...headers, 'Content-Type': 'application/json' },
    body: JSON.stringify(update),
  });
  const body = await res.json().catch(() => ({} as any));
  if (res.status === 409) {
    throw new BrandRateLimitError(body.error || 'Rate limits did not apply',
      Array.isArray(body.failed) ? body.failed : [], Boolean(body.saved));
  }
  if (!res.ok) {
    throw new Error(body.error || body.message || `Failed to update brand (${res.status})`);
  }
  return { brand: toBrandInfo(body.brand || { id: update.id }), rateLimits: body.rateLimits };
}

export interface UserSettings {
  userId: string;
  modelId: string;
  /** Which Bedrock endpoint serves `modelId` — `runtime` (Converse) or `mantle`
   *  (OpenAI-compatible). Resolved from the live catalog when the model is
   *  chosen and stored alongside it, because the AGENT is the consumer and it
   *  cannot call the admin API. Empty means the agent works it out itself. */
  modelEndpoint?: string;
  /** Optional per-user Bedrock multimodal model used by the vision captioning
   *  pipeline. Empty string = use the global default. */
  visionModelId?: string;
  /** IANA name, e.g. `Asia/Shanghai`. Empty means UTC, which is what every
   *  time-triggered scene used before this field existed. Handed to EventBridge
   *  Scheduler as `ScheduleExpressionTimezone`, so DST is the service's problem
   *  rather than ours. */
  timezone?: string;
  /** Decimal degrees, or null when unset. Required together — the sunrise /
   *  sunset trigger cannot be computed from one of them. */
  latitude?: number | null;
  longitude?: number | null;
}

/** One selectable model, as the live catalog describes it. */
export interface CatalogModel {
  id: string;
  label: string;
  provider: string;
  /** `runtime` = bedrock-runtime / Converse. `mantle` = bedrock-mantle /
   *  OpenAI-compatible. A model served by both is reported as `runtime`. */
  endpoint: 'runtime' | 'mantle';
  /** Accepts image input. Always false for `mantle` models: that listing returns
   *  ids only and says nothing about modalities, so this is "not stated" rather
   *  than "not capable". The vision path runs on Converse regardless. */
  vision: boolean;
  deprecated: boolean;
}

export interface ModelCatalog {
  models: CatalogModel[];
  defaultModelId: string;
  /** Non-empty when a listing FAILED. An empty `models` with an empty
   *  `catalogError` means the account genuinely has nothing selectable; the two
   *  must not be rendered the same way, or an admin goes looking for models to
   *  enable when the real problem is a missing permission. */
  catalogError: string;
}

/** The model picker's catalog, merged live from both Bedrock endpoints.
 *
 *  Rides `GET /settings/{userId}?action=catalog` rather than a `/models/catalog`
 *  of its own: the admin Lambda's API Gateway resource policy is near its 20 KB
 *  cap (see cdk/lib/smarthome-stack.ts). `userId` is ignored by the handler, but
 *  the brand-admin route check reads any userId a request carries, so a brand
 *  administrator asks under their own brand's scope, which that check always
 *  accepts for them, rather than depend on `__global__` being readable. */
export async function getModelCatalog(refresh = false, scope = '__global__'): Promise<ModelCatalog> {
  const headers = await authHeaders();
  const qs = `action=catalog${refresh ? '&refresh=1' : ''}`;
  const res = await apiFetch(`${getBaseUrl()}/settings/${encodeURIComponent(scope || '__global__')}?${qs}`, { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.error || `Failed to load model catalog (${res.status})`);
  }
  return res.json();
}

export async function getSettings(userId: string): Promise<UserSettings> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/settings/${encodeURIComponent(userId)}`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to get settings (${res.status})`);
  }
  return res.json();
}

export async function updateSettings(
  userId: string,
  // Only the fields present are written; the rest keep their stored value. Pass
  // null for a coordinate to clear it.
  settings: {
    modelId?: string;
    modelEndpoint?: string;
    visionModelId?: string;
    timezone?: string;
    latitude?: number | null;
    longitude?: number | null;
  }
): Promise<void> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/settings/${encodeURIComponent(userId)}`,
    {
      method: 'PUT',
      headers,
      body: JSON.stringify(settings),
    }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to update settings (${res.status})`);
  }
}

export interface SessionInfo {
  /** The row key: the user's Cognito sub (an email on rows older than the sub
   *  keying). Never shown on its own when `email` is present. */
  userId: string;
  /** Display only — users of different brands can share one. */
  email?: string;
  sessionId: string;
  lastActiveAt: string;
  totalTokens7d?: number;
  /**
   * The 7-day total split by agent, keyed by the same `agentId` the fleet page
   * uses. Usually one entry: a sub-agent's runtime stamps its own session id
   * rather than inheriting the orchestrator's, so a delegated turn's tokens land
   * under a different session than the turn that caused them.
   */
  tokensByAgent?: Record<string, number>;
  // Which runtime the session lives on — the admin Lambda derives this from
  // the DynamoDB sort key (`__session_text__` vs `__session_voice__`) so the
  // stop-session call targets the correct runtime ARN.
  kind?: 'text' | 'voice';
}

// ---------------------------------------------------------------------------
// Agent System Prompts (text / voice)
// ---------------------------------------------------------------------------

/**
 * A prompt-governed agent.
 *
 * `text` and `voice` are the two runtimes whose prompts ship in the agent image.
 * Any other value is an A2A sub-agent's AgentCard name (`light-effect-agent`) —
 * a plain string rather than a union, because the roster is derived from the
 * Registry at runtime and a closed union here would mean editing the frontend
 * every time a specialist is deployed.
 */
export type AgentType = 'text' | 'voice' | (string & {});

export interface PromptRecord {
  // Saved row at the requested scope — "" when the scope has no override.
  body: string;
  updatedAt: string;
  updatedBy: string;
  // true iff `body` came from a persisted DynamoDB row (vs. empty default).
  isOverride: boolean;
  // Current Global-scope body. At Global scope equals `body`; at per-user
  // scope the UI displays it read-only as additive context.
  globalBody: string;
  // Hardcoded default shipped with the agent image. The Global editor's
  // "Revert to Default" button resets the textarea to this.
  builtinDefault: string;
  /** The brand layer's addendum: at a brand scope its own body, at a user scope the
   *  body of the brand the user is bound to. Absent on a backend without brands. */
  brandBody?: string;
  /** The composed less specific layers this scope's text is appended to (platform,
   *  then brand for a user). At the platform scope it is the shipped default, which
   *  the platform body replaces. Read-only context for the editor. */
  inheritedBody?: string;
}

export interface AgentPromptsResponse {
  userId: string;
  text: PromptRecord;
  voice: PromptRecord;
}

// Prompts are stored in the same DynamoDB skills table under reserved sort
// keys (`__prompt_text__` / `__prompt_voice__`, or `__prompt_<cardName>__` for a
// sub-agent) and served through the existing /skills endpoints to avoid adding
// Lambda resource-policy entries (admin Lambda's policy is already at the 20 KB
// cap).

const promptSk = (agentType: AgentType) => `__prompt_${agentType}__`;

/**
 * One prompt record. The bundle endpoint returns text+voice only, so a
 * sub-agent's prompt is fetched individually — bundling all eight would make the
 * Prompt tab pay for six reads it does not render.
 */
export async function getAgentPrompt(
  userId: string,
  agentType: AgentType
): Promise<PromptRecord & { userId: string; agentType: string }> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${promptSk(agentType)}`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to load prompt (${res.status})`);
  }
  return res.json();
}

export async function getAgentPrompts(userId: string): Promise<AgentPromptsResponse> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills?userId=${encodeURIComponent(userId)}&promptBundle=1`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to load prompts (${res.status})`);
  }
  return res.json();
}

export async function saveAgentPrompt(
  userId: string,
  agentType: AgentType,
  promptBody: string
): Promise<void> {
  const headers = await authHeaders();
  // Use PUT on the specific path so the Lambda receives both userId and
  // skillName in pathParameters — simpler routing than POST /skills.
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${promptSk(agentType)}`,
    {
      method: 'PUT',
      headers,
      body: JSON.stringify({ promptBody }),
    }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to save prompt (${res.status})`);
  }
}

export async function deleteAgentPrompt(
  userId: string,
  agentType: AgentType
): Promise<void> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${promptSk(agentType)}`,
    { method: 'DELETE', headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to delete prompt override (${res.status})`);
  }
}

// ---------------------------------------------------------------------------
// Cognito Users & Tool Permissions
// ---------------------------------------------------------------------------

export interface CognitoUserInfo {
  username: string;
  email: string;
  sub: string;
  status: string;
  createdAt: string;
  groups: string[];
  /** The brand the user is bound to (server-side binding, the source of the token's
   *  `brand` claim). "" when unbound, which reads only the platform layer. */
  brand?: string;
  /** "platform" (member of `admin`), "brand" (of `adminBrands`) or "". Absent on a
   *  backend that predates tiered administration; auth/roles.listedUserRole then
   *  reads `groups`. */
  adminRole?: 'platform' | 'brand' | '';
  /** The active brands whose `brand-admin-<id>` group the user is in. Listed for a
   *  platform admin too (their role stays "platform"), so the editor sees every
   *  membership it would replace. */
  adminBrands?: string[];
}

export interface GatewayTool {
  name: string;
  description: string;
  targetName: string;
  /** Tagged by the admin API so the UI can group and default-check built-ins. */
  source?: 'builtin' | 'gateway';
  /**
   * Agent ids that call this tool, derived from each agent's declared tool list.
   * Shown next to the checkbox so revoking a tool says who it breaks — the flat
   * list gave no hint that `control_device` also carries the scheduled scenes and
   * two specialists.
   */
  consumers?: string[];
}

/** One scope's tool grants and everything needed to preview the gateway's decision.
 *
 *  `allowedTools` permits at this layer; `deniedTools` forbids at this layer (brand and
 *  user only — there is no platform deny). Cedar permits a tool when ANY layer allows
 *  it and refuses it when any brand or user layer that applies denies it. */
export interface ToolPermissions {
  userId: string;
  layer: Layer;
  allowedTools: string[];
  deniedTools: string[];
  /** The less specific layers. For a user, `brand` is the brand they are bound to;
   *  null when unbound, and always null at the platform and brand scopes. */
  inherited: {
    platform: string[];
    brand: { id: string; allowedTools: string[]; deniedTools: string[] } | null;
  };
  /** Tools this scope ends up with as saved. For a brand: what a member of the brand
   *  with no grants of their own gets. Undefined when the API does not report it. */
  effective?: string[];
  /** Every tool name a grant can name. */
  available: string[];
  updatedAt?: string;
}

/** One tool policy that did not reach ACTIVE after a save. */
export interface FailedToolPolicy {
  tool: string;
  status: string;
  reason: string;
}

/** A tool-grant save whose Cedar policies did not all become ACTIVE.
 *
 *  Thrown, never returned: the grant row may be written while the gateway still
 *  enforces the old policy, and a save reported as success in that state is the bug
 *  this exists to prevent (the permissions API used to answer 200 while the attach
 *  failed). The page keeps the list on screen until the admin dismisses it. */
export class ToolPolicyFailedError extends Error {
  constructor(message: string, readonly failedPolicies: FailedToolPolicy[]) {
    super(message);
    this.name = 'ToolPolicyFailedError';
  }
}

export async function listSessions(): Promise<SessionInfo[]> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/sessions`, { headers });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to list sessions (${res.status})`);
  }
  const data = await res.json();
  return data.sessions || [];
}

// ---------------------------------------------------------------------------
// Skill File Management
// ---------------------------------------------------------------------------

export async function listSkillFiles(
  userId: string,
  skillName: string
): Promise<SkillFile[]> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${encodeURIComponent(skillName)}/files`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to list files (${res.status})`);
  }
  const data = await res.json();
  return data.files || [];
}

export async function getUploadUrl(
  userId: string,
  skillName: string,
  directory: string,
  filename: string,
  contentType: string = 'application/octet-stream'
): Promise<{ uploadUrl: string; key: string }> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${encodeURIComponent(skillName)}/files/upload-url`,
    {
      method: 'POST',
      headers,
      body: JSON.stringify({ directory, filename, contentType }),
    }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to get upload URL (${res.status})`);
  }
  return res.json();
}

export async function uploadSkillFile(uploadUrl: string, file: File): Promise<void> {
  const res = await fetch(uploadUrl, {
    method: 'PUT',
    headers: { 'Content-Type': file.type || 'application/octet-stream' },
    body: file,
  });
  if (!res.ok) {
    throw new Error(`Upload failed (${res.status})`);
  }
}

export async function getDownloadUrl(
  userId: string,
  skillName: string,
  filePath: string
): Promise<string> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${encodeURIComponent(skillName)}/files/download-url`,
    {
      method: 'POST',
      headers,
      body: JSON.stringify({ path: filePath }),
    }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to get download URL (${res.status})`);
  }
  const data = await res.json();
  return data.downloadUrl;
}

export async function deleteSkillFile(
  userId: string,
  skillName: string,
  filePath: string
): Promise<void> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/${encodeURIComponent(skillName)}/files?path=${encodeURIComponent(filePath)}`,
    { method: 'DELETE', headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to delete file (${res.status})`);
  }
}

// ---------------------------------------------------------------------------
// Cognito Users & Tool Permissions
// ---------------------------------------------------------------------------

export async function listCognitoUsers(): Promise<CognitoUserInfo[]> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/users`, { headers });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to list users (${res.status})`);
  }
  const data = await res.json();
  return data.users || [];
}

export interface CreatedCognitoUser {
  username: string;
  email: string;
  status: string;
  /** Permanent password generated server-side. Show to admin once; they
   *  hand it to the user out-of-band. */
  password: string;
}

/** Create a password user and bind them to `brand` (the API defaults to `aws-a`
 *  and rejects a brand the registry does not know). */
export async function createCognitoUser(email: string, brand?: string): Promise<CreatedCognitoUser> {
  const headers = { ...(await authHeaders()), 'Content-Type': 'application/json' };
  const res = await apiFetch(`${getBaseUrl()}/users`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ action: 'create', email, ...(brand ? { brand } : {}) }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.error || `Failed to create user (${res.status})`);
  }
  return res.json();
}

export async function addUserToAdminGroup(username: string): Promise<void> {
  const headers = { ...(await authHeaders()), 'Content-Type': 'application/json' };
  const res = await apiFetch(`${getBaseUrl()}/users`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ action: 'add-to-admin', username }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.error || `Failed to add user to admin (${res.status})`);
  }
}

export async function removeUserFromAdminGroup(username: string): Promise<void> {
  const headers = { ...(await authHeaders()), 'Content-Type': 'application/json' };
  const res = await apiFetch(`${getBaseUrl()}/users`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ action: 'remove-from-admin', username }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.error || `Failed to remove admin (${res.status})`);
  }
}

/** POST /users {action: "set-brand-admin", userId, brands}: the brands a user (by
 *  sub) administers, replaced whole; `[]` removes every one. Platform admins only:
 *  the server adds and removes the `brand-admin-<id>` groups. */
export async function setBrandAdmin(userId: string, brands: string[]): Promise<{ adminBrands?: string[] }> {
  const headers = { ...(await authHeaders()), 'Content-Type': 'application/json' };
  const res = await apiFetch(`${getBaseUrl()}/users`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ action: 'set-brand-admin', userId, brands }),
  });
  const body = await res.json().catch(() => ({} as any));
  if (!res.ok) {
    throw new Error(body.error || `Failed to set brand administrator (${res.status})`);
  }
  return body;
}

export async function deleteCognitoUser(username: string): Promise<void> {
  const headers = { ...(await authHeaders()), 'Content-Type': 'application/json' };
  const res = await apiFetch(`${getBaseUrl()}/users`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ action: 'delete', username }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.error || `Failed to delete user (${res.status})`);
  }
}

export async function listGatewayTools(): Promise<GatewayTool[]> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/tools`, { headers });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to list tools (${res.status})`);
  }
  const data = await res.json();
  return data.tools || [];
}

const strings = (v: unknown): string[] =>
  Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : [];

/** Tool grants at a scope: `__global__`, `__brand_<id>__` or a user's sub. */
export async function getUserPermissions(userId: string): Promise<ToolPermissions> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/users/${encodeURIComponent(userId)}/permissions`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to get permissions (${res.status})`);
  }
  const data = await res.json();
  const brand = data.inherited?.brand;
  return {
    userId: data.userId ?? userId,
    layer: (data.layer as Layer) || layerOf(userId),
    allowedTools: strings(data.allowedTools),
    deniedTools: strings(data.deniedTools),
    inherited: {
      platform: strings(data.inherited?.platform),
      brand: brand && typeof brand === 'object'
        ? { id: String(brand.id || ''), allowedTools: strings(brand.allowedTools),
            deniedTools: strings(brand.deniedTools) }
        : null,
    },
    effective: Array.isArray(data.effective) ? strings(data.effective) : undefined,
    available: strings(data.available),
    updatedAt: data.updatedAt,
  };
}

/** Per-user skill policy: the GLOBAL skills this user does NOT get.
 *
 *  Skills are global UNION per-user on the agent side, so this list is the only
 *  subtraction. Two global skills carry tools (browser-use -> browse_web,
 *  code-interpreter -> execute_python), so disabling them here removes the tool. */
export interface UserSkillPolicy {
  userId: string;
  disabledSkills: string[];
  updatedAt?: string;
}

export async function getUserSkillPolicy(userId: string): Promise<UserSkillPolicy> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/users/${encodeURIComponent(userId)}/permissions?action=skills`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to get skill policy (${res.status})`);
  }
  return res.json();
}

export async function updateUserSkillPolicy(
  userId: string,
  disabledSkills: string[]
): Promise<UserSkillPolicy> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/users/${encodeURIComponent(userId)}/permissions?action=skills`,
    { method: 'PUT', headers, body: JSON.stringify({ disabledSkills }) }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to update skill policy (${res.status})`);
  }
  return res.json();
}

/** Save one scope's tool grants. Resolves only when every affected Cedar policy is
 *  ACTIVE; otherwise throws `ToolPolicyFailedError` naming the tools that are not. */
export async function updateUserPermissions(
  userId: string,
  allowedTools: string[],
  deniedTools: string[] = [],
): Promise<{ effective?: string[] }> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/users/${encodeURIComponent(userId)}/permissions`,
    {
      method: 'PUT',
      headers,
      body: JSON.stringify({ allowedTools, deniedTools }),
    }
  );
  const body = await res.json().catch(() => ({} as any));
  if (res.status === 409 && Array.isArray(body.failedPolicies)) {
    throw new ToolPolicyFailedError(
      body.error || 'Tool policies did not become ACTIVE',
      body.failedPolicies.map((f: any) => ({
        tool: String(f?.tool ?? ''), status: String(f?.status ?? ''), reason: String(f?.reason ?? ''),
      })),
    );
  }
  if (!res.ok) {
    throw new Error(body.error || `Failed to update permissions (${res.status})`);
  }
  // An older backend answered 200 with `policyErrors` when the Cedar sync failed.
  // That is the same failure as the 409 and must not read as a success.
  if (Array.isArray(body.policyErrors) && body.policyErrors.length) {
    throw new ToolPolicyFailedError(
      body.message || 'Permissions saved with policy sync errors',
      body.policyErrors.map((e: unknown) => {
        const text = String(e);
        const at = text.indexOf(':');
        return at > 0
          ? { tool: text.slice(0, at).trim(), status: 'ERROR', reason: text.slice(at + 1).trim() }
          : { tool: '', status: 'ERROR', reason: text };
      }),
    );
  }
  return { effective: Array.isArray(body.effective) ? strings(body.effective) : undefined };
}

// ---------------------------------------------------------------------------
// Memories
// ---------------------------------------------------------------------------

export interface MemoryRecord {
  id: string;
  type: string;
  text: string;
  strategy: string;
  createdAt: string;
}

export async function listMemoryActors(): Promise<string[]> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/memories`, { headers });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to list memory actors (${res.status})`);
  }
  const data = await res.json();
  return data.actors || [];
}

export async function getMemoryRecords(actorId: string): Promise<MemoryRecord[]> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/memories/${encodeURIComponent(actorId)}`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to get memory records (${res.status})`);
  }
  const data = await res.json();
  return data.records || [];
}

// ---------------------------------------------------------------------------
// Knowledge Base
// ---------------------------------------------------------------------------

/** A document's scope as the admin API describes it (shared/kb_scopes.py):
 *  `platform`; `brand` + `brand`; `user` + `owner` (the SUB) + `ownerEmail` (display
 *  only); or `legacy` + `prefix` for a document not yet migrated, which no caller
 *  retrieves. On the wire a scope is `platform` | `brand:<id>` | `user:<sub>`. */
export interface KBScopeDesc {
  scope: 'platform' | 'brand' | 'user' | 'legacy' | string;
  brand?: string;
  owner?: string;
  ownerEmail?: string;
  prefix?: string;
}

export interface KBScopeInfo extends KBScopeDesc {
  documentCount: number;
}

export interface KBStatus {
  initialized: boolean;
  knowledgeBaseId: string;
  dataSourceId: string;
  status: string;
  /** Only the scopes that hold documents. */
  scopes: KBScopeInfo[];
}

export interface KBDocument extends KBScopeDesc {
  name: string;
  key: string;
  size: number;
  lastModified: string;
}

/** The API's own words for a refusal: `error` is the message, `reason` the kind
 *  (`AmbiguousEmail`, ...), and the user-key resolver puts its text in `message`. */
function kbError(body: any, fallback: string): string {
  return (body && (body.message || body.error)) || fallback;
}

export interface KBSyncJob {
  ingestionJobId: string;
  status: string;
  startedAt: string;
  updatedAt: string;
  statistics: Record<string, any>;
}

export async function getKBStatus(): Promise<KBStatus> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/knowledge-bases?action=status`, { headers });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to get KB status (${res.status})`);
  }
  return res.json();
}

/** `scope` is `all`, `legacy`, or one wire scope (`platform`, `brand:<id>`,
 *  `user:<sub>`). Every document carries its own scope, so `all` is a real view. */
export async function listKBDocuments(scope: string): Promise<KBDocument[]> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/knowledge-bases?action=documents&scope=${encodeURIComponent(scope)}`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(kbError(body, `Failed to list KB documents (${res.status})`));
  }
  const data = await res.json();
  return data.documents || [];
}

/** `scope` must be one wire scope; the API refuses anything else (400), an email
 *  several users share (409) and a brand not in the registry (400). */
export async function getKBUploadUrl(
  scope: string,
  filename: string,
  contentType: string = 'application/octet-stream'
): Promise<{ uploadUrl: string; key: string } & KBScopeDesc> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/knowledge-bases`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ action: 'upload-url', scope, filename, contentType }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(kbError(body, `Failed to get upload URL (${res.status})`));
  }
  return res.json();
}

export async function uploadKBDocument(uploadUrl: string, file: File): Promise<void> {
  const res = await fetch(uploadUrl, {
    method: 'PUT',
    headers: { 'Content-Type': file.type || 'application/octet-stream' },
    body: file,
  });
  if (!res.ok) {
    throw new Error(`Upload failed (${res.status})`);
  }
}

export async function deleteKBDocument(key: string): Promise<void> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/knowledge-bases`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ action: 'delete', key }),
  });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to delete document (${res.status})`);
  }
}

export async function startKBSync(): Promise<{ ingestionJobId: string; status: string }> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/knowledge-bases`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ action: 'sync' }),
  });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to start sync (${res.status})`);
  }
  return res.json();
}

export async function getKBSyncStatus(): Promise<{ status: string; jobs: KBSyncJob[] }> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/knowledge-bases?action=sync-status`, { headers });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to get sync status (${res.status})`);
  }
  return res.json();
}

// ---------------------------------------------------------------------------
// AgentCore Registry
// ---------------------------------------------------------------------------

export interface RegistryRecord {
  recordId: string;
  name: string;
  description: string;
  status: string;
  recordVersion: string;
  createdAt: string;
  updatedAt: string;
}

export async function listRegistryRecords(status: string = 'APPROVED'): Promise<RegistryRecord[]> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/registry/records?status=${encodeURIComponent(status)}`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to list registry records (${res.status})`);
  }
  const data = await res.json();
  return data.records || [];
}

/**
 * Approve, reject or deprecate a published skill.
 *
 * The approval state machine is Registry-managed; until now nothing in this
 * product called it, so a skill published from the Skill ERP sat in
 * PENDING_APPROVAL and only the AWS console could move it.
 *
 * `reason` is stored as the record's `statusReason`, which is the only place the
 * Registry keeps *why* — and therefore the only feedback the skill's author gets.
 * The backend requires it for a rejection.
 */
/** A conformance verdict on one agent, as the approval gate returns it. */
export interface A2AConformanceGate {
  blocking: boolean;
  severity: string;
  conformant?: boolean;
  resolvedVia?: string;
  findings: Array<{ code: string; detail: string; severity?: string }>;
}

/** Thrown when the approval gate refuses an AGENT record.
 *
 *  Carries the findings rather than flattening them into a message, because the
 *  admin's next move depends on WHICH way the authorizer is wrong: `open` means the
 *  agent is unprotected and approving it publishes an open door, `closed` means
 *  nobody can call it. Both are silent in production, which is why this is a gate and
 *  not a warning. */
export class A2AConformanceBlocked extends Error {
  constructor(
    message: string,
    readonly conformance: A2AConformanceGate,
    readonly hint = '',
  ) {
    super(message);
    this.name = 'A2AConformanceBlocked';
  }
}

export async function reviewRegistryRecord(
  recordId: string,
  decision: 'approve' | 'reject' | 'deprecate',
  reason = '',
  /** Approve despite a blocking conformance verdict. The override is written into the
   *  record's own `statusReason` server-side, so it survives the Lambda log. */
  force = false,
): Promise<{
  status: string;
  previousStatus: string;
  reviewedBy: string;
  /** On a SKILL approval: what the scan said at the moment of the decision, or
   *  `{verdict: 'NOT_SCANNED'}`. Non-blocking — it is recorded, not enforced. */
  scan?: { verdict: string; score?: number; riskTier?: string; llmTier?: string;
           scannedAt?: string; scannedBy?: string } | null;
}> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/registry/records${force ? '?force=true' : ''}`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ recordId, decision, reason }),
  });
  const body = await res.json().catch(() => ({} as any));
  if (!res.ok) {
    if (res.status === 409 && body.conformance) {
      throw new A2AConformanceBlocked(
        body.error || 'blocked by the conformance gate', body.conformance, body.hint);
    }
    throw new Error(body.error || `Failed to review record (${res.status})`);
  }
  return body;
}

// ---------------------------------------------------------------------------
// Skill risk scanning
//
// What a reviewer had before this was a name, a description and a wall of SKILL.md.
// That is not enough to approve on: a Skill runs with the importing user's privileges,
// all of its content is instructions, and the dangerous parts are exactly the ones a
// human reading quickly does not see — an HTML comment, a zero-width character, a URL
// the agent is told to take its real orders from.
//
// The report is EVIDENCE, not a gate. Approve and Reject behave as they always did; a
// FAIL does not block. What the scan changes is that the decision is now recorded next
// to what the scan said at the time (server-side, in the record's `statusReason`).
// ---------------------------------------------------------------------------

export interface SkillScanFinding {
  /** Local rule id, e.g. `SS06`. */
  id: string;
  /** Short rule name, e.g. `external-instruction-source`. */
  rule: string;
  severity: 'critical' | 'high' | 'medium' | 'low' | 'info';
  /** The OWASP Agentic Skills Top 10 id this maps to, e.g. `AST05`. */
  ast: string;
  detail: string;
  remediation: string;
  /** Excerpt with invisible characters rendered as `<U+200B>` — printing the raw match
   *  would print nothing, which is precisely how that payload class hides. */
  evidence: string;
  /** `static`, `semantic`, or `static+semantic` when the semantic tier raised it. */
  source: string;
}

export interface SkillScanReport {
  recordId: string;
  recordVersion?: string;
  name?: string;
  verdict: 'PASS' | 'WARN' | 'FAIL';
  score: number;
  riskTier: 'L0' | 'L1' | 'L2' | 'L3';
  worstSeverity: string;
  findings: SkillScanFinding[];
  contentHash: string;
  scannerVersion: string;
  /** `ok`, `skipped`, or `unavailable: <reason>`. Surfaced in the UI rather than
   *  swallowed: "the model was unreachable" must not read as "nothing was found". */
  llmTier: string;
  scannedAt: string;
  scannedBy: string;
  /** False when the report could not be written to DynamoDB. The report is still the
   *  answer to the request; what is lost is the badge and the audit note. */
  persisted?: boolean;
  disclaimer?: string;
}

/** Scan one record. One per call: the semantic tier is a model round trip, and ten of
 *  them in one request would sit against API Gateway's hard 29s integration timeout. */
export async function scanSkillRecord(
  recordId: string,
  semantic = true,
): Promise<SkillScanReport> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/registry/records?action=skill-scan`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ recordId, semantic }),
  });
  const body = await res.json().catch(() => ({} as any));
  if (!res.ok) {
    throw new Error(body.error || `Failed to scan record (${res.status})`);
  }
  return body;
}

/** The latest stored report per record, so the queue can show a risk column without a
 *  request per row. */
export async function listSkillScans(): Promise<Record<string, SkillScanReport>> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/registry/records?action=skill-scan`, { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to load scan reports (${res.status})`);
  }
  const data = await res.json();
  return data.reports || {};
}

export interface ImportRegistryRecordsResult {
  imported: Array<{ recordId: string; skillName: string; userId: string }>;
  errors: string[];
}

export async function importRegistryRecords(
  recordIds: string[],
  userId: string
): Promise<ImportRegistryRecordsResult> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/registry/import`, {
    method: 'POST',
    headers,
    body: JSON.stringify({ recordIds, userId }),
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to import records (${res.status})`);
  }
  return res.json();
}

// ---------------------------------------------------------------------------
// Sessions
// ---------------------------------------------------------------------------

export async function stopSession(sessionId: string, kind?: 'text' | 'voice'): Promise<void> {
  // Routed through the admin Lambda, which forwards the admin's own idToken as
  // the bearer: the runtimes are CUSTOM_JWT and refuse SigV4 on every operation,
  // StopRuntimeSession included (cdk/lambda/admin-api/runtime_bearer.py). Going
  // through the Lambda keeps the session-record cleanup next to the stop.
  //
  // `kind` selects which runtime ARN to target. Text and voice sessions share
  // the same sessionId (chatbot derives it from the Cognito sub) but live on
  // separate runtimes, so the caller must say which one to stop. Defaults to
  // text for backwards-compat if omitted.
  const headers = await authHeaders();
  const qs = kind ? `?kind=${encodeURIComponent(kind)}` : '';
  const res = await apiFetch(
    `${getBaseUrl()}/sessions/${encodeURIComponent(sessionId)}/stop${qs}`,
    { method: 'POST', headers },
  );
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to stop session (${res.status})`);
  }
}

// ---------------------------------------------------------------------------
// Registry event notifications (Integration Registry -> Overview)
// ---------------------------------------------------------------------------

/** One AWS Agent Registry record transition, as stored by the admin API after
 *  enrichment. `actionable` is computed server-side: true only when this is the
 *  record's newest event AND it is Pending Approval, so an approval on the same
 *  record retires the highlight without anyone marking it read. */
export interface RegistryEvent {
  eventId: string;
  eventKey: string;
  recordId: string;
  recordArn: string;
  transition: 'DRAFT' | 'PENDING_APPROVAL' | 'APPROVED' | 'REJECTED' | 'DEPRECATED';
  /** AGENT / SKILL / … from GetRegistryRecord; "" when the enrichment read failed. */
  recordType: string;
  name: string;
  recordVersion: string;
  description: string;
  statusReason: string;
  publishedBy: string;
  occurredAt: string;
  receivedAt: string;
  /** Set when the admin API could not read the record at ingest time. The row is
   *  still a notification; only its display fields are missing. */
  enrichError?: string;
  actionable: boolean;
}

export interface RegistryEventsResult {
  events: RegistryEvent[];
  pendingCount: number;
  generatedAt: string;
}

/** Recent Registry record transitions, newest first. Polled while the Integration
 *  Registry tab is open; a failure throws so the panel can say "could not read"
 *  rather than "nothing happened". */
export async function listRegistryEvents(): Promise<RegistryEventsResult> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/registry/records?action=events`, { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to list registry events (${res.status})`);
  }
  const data = await res.json();
  return {
    events: data.events || [],
    pendingCount: data.pendingCount || 0,
    generatedAt: data.generatedAt || '',
  };
}

// ---------------------------------------------------------------------------
// A2A Agents (Integration Registry)
// ---------------------------------------------------------------------------

/** One entry in an AgentCard's `securitySchemes` (A2A 0.3.0), loosely typed.
 *
 *  Only `type` is read, and only to label the row. Anything more would be this
 *  console re-implementing an OpenAPI security object it has no decision to make
 *  from — the decision belongs to the sub-agent's Runtime authorizer. */
export interface A2ASecurityScheme {
  type?: string;
  scheme?: string;
  description?: string;
  flows?: Record<string, { tokenUrl?: string; scopes?: Record<string, string> }>;
  [key: string]: unknown;
}

export interface A2AAgentCard {
  name: string;
  description: string;
  url: string;
  version: string;
  /** `0.3.0` for anything this deployment registers. Worth showing: it is what
   *  decides whether `securitySchemes` or the 0.2.x `authentication` is populated. */
  protocolVersion?: string;
  provider?: { organization?: string };
  capabilities: {
    streaming?: boolean;
    pushNotifications?: boolean;
    stateTransitionHistory?: boolean;
  };
  /** A2A 0.3.0: named schemes, plus `security` naming which ones apply and with
   *  what scopes. */
  securitySchemes?: Record<string, A2ASecurityScheme>;
  security?: Array<Record<string, string[]>>;
  /** A2A 0.2.x, renamed to the two fields above in 0.3.0. Kept because a card
   *  registered before the rename still carries it, and reading ONLY this is why
   *  the Auth column showed `none` for every agent — every card here is 0.3.0. */
  authentication?: { schemes: string[] };
  skills: Array<{ id: string; name: string; description: string; examples: string[] }>;
  tags?: string[];
}

/** The auth scheme names an AgentCard declares, across both A2A spec versions.
 *
 *  Declarative only. This is what a caller should SEND; it is not what the agent
 *  enforces, which lives in its Runtime authorizer and is what the Authorizer column
 *  reports. A card claiming `oauth2` proves nothing about the door. */
export function cardAuthSchemes(card: A2AAgentCard | undefined): string[] {
  if (!card) return [];
  const declared = Object.keys(card.securitySchemes || {});
  if (declared.length > 0) {
    // `security` is the subset actually required. Prefer it when present, so a card
    // that DEFINES a scheme without requiring it does not read as protected.
    const required = (card.security || []).flatMap((entry) => Object.keys(entry));
    return required.length > 0 ? [...new Set(required)] : declared;
  }
  return card.authentication?.schemes || [];
}

export interface A2AAgentRecord {
  recordId: string;
  name: string;
  description: string;
  status: string;
  /** Why the record is at that status — the Registry's `statusReason`, which is the
   *  only place a rejection's explanation is kept. */
  statusReason?: string;
  /** The Registry's own version for this record, bumped in place on an upgrade.
   *  Without it a version bump is invisible on this page. */
  recordVersion?: string;
  createdAt: string;
  updatedAt: string;
  card: A2AAgentCard;
  publishedBy: string;
  /** Whether a user may hold this agent's skills right now.
   *
   *  Deliberately separate from `status`, because the two genuinely differ: a
   *  record knocked back to DRAFT by an edit is not approved and IS still
   *  grantable, for the length of its re-approval window. */
  grantable: boolean;
  /** Why, in words, for the column an admin reads when access disappears. */
  grantableReason: string;
  /** Seconds until an in-flight record loses its grants; null when nothing is on
   *  the clock. Lets a revocation be seen coming rather than discovered. */
  graceRemainingSeconds: number | null;
}

/** One entry in the agent fleet. */
export interface FleetAgent {
  agentId: string;
  displayName: string;
  displayNameZh?: string;
  runtimeName: string;
  runtimeArn: string;
  runtimeId: string;
  /** orchestrator | specialist | voice | tool */
  kind: string;
  description: string;
  version?: string;
  skills: { id: string; name: string; description: string }[];
  recordId: string;
  registryStatus?: string;
  invocationUrl?: string;
  orchestrator?: string;
  targetName?: string;
  /** False for an approved Registry record with no live runtime behind it. */
  live: boolean;
  /** 24h CloudWatch totals; null when the metric had no datapoints. */
  invocations: number | null;
  errors: number | null;
  throttles?: number | null;
  latencyP95Ms: number | null;
}

/** The whole fleet: runtimes joined with their Registry records and metadata. */
export async function listAgentFleet(): Promise<FleetAgent[]> {
  const headers = await authHeaders();
  // Same consolidated resource as the A2A actions — a new API Gateway path would
  // push the admin Lambda's resource policy past its 20KB cap.
  const res = await apiFetch(`${getBaseUrl()}/registry/records?action=fleet`, {
    headers,
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to list the agent fleet (${res.status})`);
  }
  const data = await res.json();
  return data.agents || [];
}

// ---------------------------------------------------------------------------
// Scenarios (saved automations, across users)
// ---------------------------------------------------------------------------

/** One saved automation, as the operator view needs it. */
export interface ScenarioRow {
  userId: string;
  scenarioId: string;
  name: string;
  description: string;
  /** Plain-language rendering of the trigger, built by shared/scenarios.py so the
   *  console and the agent describe a trigger identically. */
  triggerDescription: string;
  trigger: { sceneType?: string; subject?: string; conditionValue?: unknown };
  actionCount: number;
  isActive: boolean;
  isTemplate: boolean;
  /** True when this scene owns a schedule of its own (time and solar do). */
  scheduled: boolean;
  cron: string;
  /** The zone the cron is evaluated in. "UTC" for solar, since a sunrise time is
   *  already absolute. Empty for a scene with no schedule. */
  timezone: string;
  /** From the runner. The only way to answer "did it fire?" for something that
   *  runs at 07:30 when nobody is watching. */
  lastRunAt: string;
  lastRunOk?: boolean | null;
  lastRunDetail: string;
  updatedAt: string;
  /** Which agent wrote it. Rows created before the agent was renamed carry the
   *  old name, and that is left as it is rather than rewritten. */
  source: string;
}

export async function listScenarios(): Promise<ScenarioRow[]> {
  const headers = await authHeaders();
  // Same consolidated resource as the fleet and A2A actions — a new API Gateway
  // path would push the admin Lambda's resource policy past its 20KB cap.
  const res = await apiFetch(`${getBaseUrl()}/registry/records?action=scenarios`, {
    headers,
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to list scenarios (${res.status})`);
  }
  const data = await res.json();
  return data.scenarios || [];
}

export interface SyncSchedulesResult {
  synced: boolean;
  created?: string[];
  updated?: string[];
  deleted?: string[];
  failed?: Array<{ name: string; error: string }>;
  reason?: string;
}

/**
 * Reconcile EventBridge Scheduler against the saved scenes.
 *
 * Runs on every scene save too; exposed here because reconciliation is
 * self-healing and an operator who suspects a schedule has drifted should be able
 * to say so. `failed` includes scenes that CANNOT be scheduled (a sunrise trigger
 * whose owner has no coordinates) as well as API errors — from the user's side
 * both mean the same thing: it will not fire.
 */
export async function syncScenarioSchedules(): Promise<SyncSchedulesResult> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/registry/records?action=sync-schedules`,
    { method: 'POST', headers, body: JSON.stringify({}) }
  );
  const body = await res.json().catch(() => ({} as any));
  if (!res.ok) {
    throw new Error(body.error || `Failed to reconcile schedules (${res.status})`);
  }
  return body;
}

/** A scene in its portable form — what export emits and import accepts. */
export interface PortableScene {
  name: string;
  description?: string;
  trigger: Record<string, unknown>;
  deviceActions: Array<Record<string, unknown>>;
  isActive?: boolean;
  isTemplate?: boolean;
}

export interface SceneExport {
  version: number;
  exportedFor: string;
  count: number;
  scenes: PortableScene[];
}

export interface SceneImportResult {
  created: Array<{ scenarioId: string; name: string; trigger: string;
                   warnings?: string[] }>;
  failed: Array<{ index: number; name?: string; error: string }>;
  createdCount: number;
  failedCount: number;
  note?: string;
}

/**
 * One user's scenes as portable JSON (spec 5 S6, "scenes as code").
 *
 * `userId` is required by the API rather than defaulting to everyone: a scene
 * carries device ids and daily routines, so a fleet-wide dump would be a
 * disclosure bug dressed as convenience.
 */
export async function exportScenes(userId: string): Promise<SceneExport> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/registry/records?action=export-scenes&userId=${encodeURIComponent(userId)}`,
    { headers }
  );
  const body = await res.json().catch(() => ({} as any));
  if (!res.ok) throw new Error(body.error || `Export failed (${res.status})`);
  return body;
}

/**
 * Create scenes from a JSON document.
 *
 * Per-scene outcomes, not all-or-nothing: one bad trigger must not cost the user
 * their other five scenes, so the result names which entries failed and why.
 * Imported scenes are stored but NOT scheduled — Reconcile does that, so parsing a
 * document can never start firing automations as a side effect.
 */
export async function importScenes(
  userId: string, scenes: PortableScene[]
): Promise<SceneImportResult> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/registry/records?action=import-scenes`,
    { method: 'POST', headers, body: JSON.stringify({ userId, scenes }) }
  );
  const body = await res.json().catch(() => ({} as any));
  if (!res.ok) throw new Error(body.error || `Import failed (${res.status})`);
  return body;
}

/** One authorizer-conformance finding for a registered sub-agent. */
export interface A2AConformanceFinding {
  code: string;
  /** `open` = someone can reach the agent who should not (worse).
   *  `closed` = granted users are refused. `info` = neither. */
  severity: 'open' | 'closed' | 'info';
  detail: string;
}

export interface A2AConformanceRow {
  recordId: string;
  name: string;
  status: string;
  runtimeId: string;
  resolvedVia: string;
  conformant: boolean;
  severity: '' | 'open' | 'closed' | 'info';
  findings: A2AConformanceFinding[];
}

/** Is each registered agent actually callable, and by whom?
 *
 *  Registering a card makes an agent DISCOVERABLE — this console lists it and the
 *  orchestrator offers it as a tool. Whether it is CALLABLE is decided by the
 *  sub-agent's own Runtime authorizer, which lives with whoever deployed it. Both
 *  ways of getting that wrong are silent, and the Integration Registry page shows
 *  `approved` either way, so it is fetched and rendered separately.
 *
 *  A separate call from `listA2aAgents` on purpose: this reads a runtime per record
 *  and the inventory should not get slower waiting for it. */
export async function checkA2aConformance(): Promise<A2AConformanceRow[]> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/registry/records?action=a2a-conformance`, { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to check A2A conformance (${res.status})`);
  }
  const data = await res.json();
  return data.records || [];
}

/** The machine-readable contract published to third-party A2A agent teams.
 *
 *  Deliberately typed loosely. The document is GENERATED server-side from the modules
 *  that enforce each rule (`shared/a2a_manifest.py`), and the console's only job is to
 *  show and copy it verbatim. A mirrored interface here would be a second definition
 *  that could disagree with what is actually published — and it would tempt someone to
 *  render selected fields, which is how a copied manifest ends up incomplete. */
export type A2aManifest = Record<string, unknown> & { manifestVersion: string };

export async function getA2aManifest(): Promise<A2aManifest> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/registry/records?action=a2a-manifest`, { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to load the platform manifest (${res.status})`);
  }
  return res.json();
}

export async function listA2aAgents(): Promise<A2AAgentRecord[]> {
  const headers = await authHeaders();
  // Reuses /registry/records?action=a2a-list — consolidated on a single API
  // Gateway resource to stay under the admin Lambda's 20KB policy cap.
  const res = await apiFetch(`${getBaseUrl()}/registry/records?action=a2a-list`, {
    headers,
  });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to list A2A agents (${res.status})`);
  }
  const data = await res.json();
  return data.records || [];
}

// ---------------------------------------------------------------------------
// A2A Permissions (per-user grants: recordId → [skillId, ...])
//
// The server reuses /users/{userId}/permissions with ?action=a2a to keep the
// admin Lambda's resource policy under the 20KB cap.
// ---------------------------------------------------------------------------

export interface A2AAvailableAgent {
  recordId: string;
  name: string;
  description: string;
  skills: Array<{ id: string; name: string; description: string }>;
}

export interface UserA2APermissions {
  userId: string;
  /** Which layer this scope is. */
  layer?: Layer;
  a2aGrants: { [recordId: string]: string[] };
  /** At a brand scope: the platform's grants, which the brand's entries replace. */
  globalGrants?: { [recordId: string]: string[] };
  /** At a user scope: the brand they are bound to ("" when unbound) and that
   *  brand's grants, which sit between the platform's and the user's own. */
  brand?: string;
  brandGrants?: { [recordId: string]: string[] };
  availableAgents: A2AAvailableAgent[];
  /** Grants whose Registry record no longer exists — already filtered out of
   *  `a2aGrants` by the API, because PUT validates every recordId and one dead
   *  entry would make every save fail with a 400. Reported so an admin asking
   *  "why did this user lose access" can see the record was replaced. */
  staleGrants?: string[];
  /** Set when `availableAgents` is empty because the Registry lookup FAILED
   *  rather than because there is nothing to grant. Without it the two cases are
   *  the same empty list, and the console showed "no agents available" for a
   *  wrong registryId, a missing IAM action and a genuinely empty registry
   *  alike. */
  catalogError?: string;
  updatedAt?: string;
}

export interface A2AGrantSummary {
  userId: string;
  skillIds: string[];
  updatedAt: string;
}

export async function getUserA2APermissions(
  userId: string
): Promise<UserA2APermissions> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/users/${encodeURIComponent(userId)}/permissions?action=a2a`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(
      body.error || `Failed to get A2A permissions (${res.status})`
    );
  }
  const data = await res.json();
  return {
    userId: data.userId,
    layer: (data.layer as Layer) || layerOf(userId),
    a2aGrants: data.a2aGrants || {},
    globalGrants: data.globalGrants,
    brand: typeof data.brand === 'string' ? data.brand : undefined,
    brandGrants: data.brandGrants,
    availableAgents: data.availableAgents || [],
    staleGrants: data.staleGrants || [],
    catalogError: data.catalogError || '',
    updatedAt: data.updatedAt,
  };
}

/** What materialising grant intent into Cognito groups actually did.
 *
 *  Returned by the save so the page can show that the two stores agree. A save can
 *  succeed at writing intent and fail at writing membership, and only the second one
 *  is what the sub-agents enforce on — so "saved" alone is not enough to report. */
export interface A2AGroupSync {
  ok: boolean;
  error?: string;
  users?: Array<{
    username: string;
    added: string[];
    removed: string[];
    narrowed: boolean;
  }>;
  /** Users signed out because their grants narrowed. Group membership is baked into
   *  a token at issue, so without this a revoke does nothing until it expires. */
  signedOut?: string[];
  errors?: string[];
}

export async function updateUserA2APermissions(
  userId: string,
  a2aGrants: { [recordId: string]: string[] }
): Promise<A2AGroupSync | undefined> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/users/${encodeURIComponent(userId)}/permissions?action=a2a`,
    {
      method: 'PUT',
      headers,
      body: JSON.stringify({ a2aGrants }),
    }
  );
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    const detail = body.details ? `: ${(body.details as string[]).join('; ')}` : '';
    throw new Error(
      (body.error || `Failed to update A2A permissions (${res.status})`) + detail
    );
  }
  const data = await res.json().catch(() => ({} as any));
  return data.groupSync as A2AGroupSync | undefined;
}

/** One approved SKILL record, as the Integration Registry's Skills sub-tab shows it. */
export interface RegistrySkill {
  recordId: string;
  name: string;
  /** The registry dedup key, which may carry a collision suffix. Shown in the
   *  drawer because it is what the API takes, while `name` is what humans read. */
  dedupName: string;
  description: string;
  version: string;
  status: string;
  updatedAt: string;
  publishedBy: string;
  /** Scopes (`__global__` or a user id) that already imported this record. Answers
   *  "is this live for anyone", which the record itself cannot. */
  importedBy: string[];
  license: string;
  compatibility: string;
  skillMd: string;
  /** Set when the record exists but its descriptors could not be read. The row is
   *  still listed: a malformed skill is something a curator needs to see, and
   *  dropping it looks identical to it not existing. */
  readError?: string;
}

/** Approved SKILL records from AWS Agent Registry.
 *
 *  `catalogError` non-empty means the LOOKUP failed — distinct from an empty
 *  registry, and the two must not render alike. */
export async function listRegistrySkills(): Promise<{
  skills: RegistrySkill[];
  catalogError: string;
}> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/registry/records?action=skill-list`, { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to list registry skills (${res.status})`);
  }
  const data = await res.json();
  return { skills: data.skills || [], catalogError: data.catalogError || '' };
}

export interface A2AReconcileRow {
  username: string;
  missing?: string[];
  extra?: string[];
  inSync: boolean;
  error?: string;
}

export interface A2AReconcileResult {
  ok: boolean;
  catalogError?: string;
  users: A2AReconcileRow[];
  outOfSync?: string[];
  /** Groups every user holds through the `cognito:groups` claim, with NO Cognito
   *  membership behind them — the global grants the pre-token trigger injects at
   *  token issue.
   *
   *  Surfaced because `AdminListGroupsForUser` cannot see them, so a page that
   *  rendered memberships alone would show every user as having lost every global
   *  grant. They are not drift and the repair must not try to "fix" them. */
  claimInjectedGroups?: string[];
}

/** Compare grant intent against the Cognito groups that actually enforce it.
 *
 *  Read-only. Called on `__global__` it walks every user. A one-way materialisation
 *  drifts, and a sync with no way to see the drift is not a sync — same reasoning as
 *  `sync-schedules` for scenes. */
export async function reconcileA2AGrants(
  userId = '__global__'
): Promise<A2AReconcileResult> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/users/${encodeURIComponent(userId)}/permissions?action=a2a-reconcile`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to reconcile grants (${res.status})`);
  }
  return res.json();
}

/** Apply the reconcile: re-materialise intent for every affected user. */
export async function repairA2AGrants(
  userId = '__global__'
): Promise<A2AGroupSync> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/users/${encodeURIComponent(userId)}/permissions?action=a2a-reconcile`,
    { method: 'PUT', headers }
  );
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to repair grants (${res.status})`);
  }
  return res.json();
}

export async function listA2aGrantsForRecord(
  recordId: string
): Promise<A2AGrantSummary[]> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/registry/records?action=a2a-grants&recordId=${encodeURIComponent(recordId)}`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json().catch(() => ({} as any));
    throw new Error(body.error || `Failed to list A2A grants (${res.status})`);
  }
  const data = await res.json();
  return data.grants || [];
}

// ---------------------------------------------------------------------------
// AgentCore Optimization (recommendations, configuration bundles, A/B tests).
// See docs/superpowers/specs/2026-05-14-agentcore-optimization-design.md.
// ---------------------------------------------------------------------------
/**
 * An optimisation target. The three built-ins, plus any deployed agent's id —
 * the backend resolves an unrecognised value against the fleet and analyses THAT
 * agent's traces. A closed union would have to be edited for every new
 * specialist, which is the drift this page exists to avoid.
 */
export type OptAgentType = 'text' | 'voice' | 'tool_desc' | (string & {});
export type OptRecStatus = 'PENDING' | 'IN_PROGRESS' | 'COMPLETED' | 'FAILED' | 'DELETING';
export type OptABExecutionStatus = 'NOT_STARTED' | 'PAUSED' | 'RUNNING' | 'STOPPED';
export type OptABStatus =
  | 'CREATING'
  | 'ACTIVE'
  | 'CREATE_FAILED'
  | 'UPDATING'
  | 'UPDATE_FAILED'
  | 'DELETING'
  | 'DELETE_FAILED'
  | 'FAILED';

export interface OptBundleRef {
  bundleArn: string;
  bundleVersion: string;
}

export interface OptRecommendation {
  recommendationId: string;
  recommendationArn?: string;
  agentType: OptAgentType;
  status: OptRecStatus;
  evaluatorArn: string;
  createdAt: string;
  appliedAt?: string;
  recommendedSystemPrompt?: string;
  tools?: { toolName: string; recommendedToolDescription: string }[];
  errorCode?: string;
  errorMessage?: string;
}

export interface OptBundle {
  bundleArn: string;
  bundleName: string;
  latestVersionId: string;
  agentType: OptAgentType;
  sourceRecommendationId?: string;
  createdAt: string;
}

export interface OptABTestSummary {
  testId: string;
  testArn?: string;
  agentType: OptAgentType;
  status?: OptABStatus;
  executionStatus: OptABExecutionStatus;
  createdAt: string;
  autoStopAt: string;
  winner?: string;
}

export interface OptABTestDetail {
  testId: string;
  status: OptABStatus;
  executionStatus: OptABExecutionStatus;
  perVariant: { variantName: string; meanScore: number | null; sampleCount: number | null }[];
  pValue: number | null;
  significant: boolean | null;
  winner: string | null;
  cloudwatchDashboardUrl: string;
  routingMode?: 'target-based';
  controlEndpoint?: string;
  treatmentEndpoint?: string;
}

export interface StartRecommendationInput {
  scope: string;
  agentType: OptAgentType;
  evaluatorArn: string;
  logGroupArn?: string;
  startTime: string;
  endTime: string;
  ruleFilter?: unknown;
  name?: string;
}

export interface StartABTestInput {
  // Target-based A/B routing (text agent only). Variants reference runtime
  // endpoint qualifiers ("control" / "treatment") via gateway targets, not
  // configuration bundle versions. See spec
  // 2026-05-17-agentcore-optimization-target-based-design.md §4.2.
  agentType: 'text';
  controlEndpoint: string;
  treatmentEndpoint: string;
  variantWeights: { control: number; treatment: number };
  durationDays: 1 | 3 | 7 | 14;
  name?: string;
  scope?: string;  // server enforces __global__; included for explicit error visibility
  roleArn?: string;
}

export interface OptABToggle {
  enabled: boolean;
  updatedAt?: string;
  updatedBy?: string;
}

async function optFetch<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}${path}`, {
    method,
    headers: { ...headers, 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) {
    const errBody = await res.json().catch(() => ({} as any));
    const code = errBody.error || `HTTP_${res.status}`;
    const msg = errBody.message || `${method} ${path} failed (${res.status})`;
    throw new Error(`${code}: ${msg}`);
  }
  if (res.status === 204) return undefined as unknown as T;
  return (await res.json()) as T;
}

export const startRecommendation = (input: StartRecommendationInput) =>
  optFetch<{ recommendationId: string; recommendationArn: string; status: OptRecStatus }>(
    'POST', '/optimization/recommendations', input,
  );

export const listRecommendations = (scope: string) =>
  optFetch<OptRecommendation[]>(
    'GET', `/optimization/recommendations?scope=${encodeURIComponent(scope)}`,
  );

export const getRecommendation = (recId: string) =>
  optFetch<OptRecommendation>('GET', `/optimization/recommendations/${encodeURIComponent(recId)}`);

export const deleteRecommendation = (recId: string) =>
  optFetch<void>('DELETE', `/optimization/recommendations/${encodeURIComponent(recId)}`);

export interface ApplyRecommendationResponse {
  // text/voice apply: just confirms the prompt row was written. Bundle
  // fields are absent for prompt agentTypes (target-based redesign).
  applied?: boolean;
  agentType?: OptAgentType;
  scope?: string;
  // tool_desc apply: still creates a configuration bundle for rollback.
  appliedBundleArn?: string;
  appliedBundleVersionId?: string;
}

export const applyRecommendation = (recId: string) =>
  optFetch<ApplyRecommendationResponse>(
    'POST', `/optimization/recommendations/${encodeURIComponent(recId)}/apply`,
  );

export const getABToggle = () =>
  optFetch<OptABToggle>('GET', '/optimization/ab-toggle');

export const setABToggle = (enabled: boolean) =>
  optFetch<{ enabled: boolean; stoppedTestId?: string }>(
    'PUT', '/optimization/ab-toggle', { enabled },
  );

export const listBundles = (scope: string, agentType?: OptAgentType) => {
  const qs = new URLSearchParams({ scope });
  if (agentType) qs.set('agentType', agentType);
  return optFetch<OptBundle[]>('GET', `/optimization/bundles?${qs.toString()}`);
};

export const getBundleVersions = (bundleArn: string) =>
  optFetch<{ versions: { versionId: string; createdAt?: string; parentVersionId?: string; branch?: string }[] }>(
    'GET', `/optimization/bundles/${encodeURIComponent(bundleArn)}`,
  );

export const deleteBundle = (bundleArn: string) =>
  optFetch<void>('DELETE', `/optimization/bundles/${encodeURIComponent(bundleArn)}`);

export const listABTests = () =>
  optFetch<OptABTestSummary[]>('GET', '/optimization/ab-tests');

export const startABTest = (input: StartABTestInput) =>
  optFetch<{ testId: string; testArn: string; status: OptABStatus; executionStatus: OptABExecutionStatus; autoStopAt: string }>(
    'POST', '/optimization/ab-tests', input,
  );

export const getABTest = (testId: string) =>
  optFetch<OptABTestDetail>('GET', `/optimization/ab-tests/${encodeURIComponent(testId)}`);

export const stopABTest = (testId: string) =>
  optFetch<{ executionStatus: OptABExecutionStatus; winner?: string }>(
    'POST', `/optimization/ab-tests/${encodeURIComponent(testId)}/stop`,
  );

export type EntryEnvironmentMode = 'default' | 'ab-bundles' | 'ab-targets';

export interface TenantEnvOverride {
  /** Display email (the row is keyed by `userId`, the user's sub). */
  email: string;
  userId?: string;
  mode: EntryEnvironmentMode;
  updatedAt?: string;
  updatedBy?: string;
}

/** A brand's entry environment: what its users get when they have no row of their
 *  own. Stored at `(__brand_<id>__, __tenant_env__)`. */
export interface BrandTenantEnv {
  brand: string;
  mode: EntryEnvironmentMode;
  updatedAt?: string;
  updatedBy?: string;
  /** False when the brand has no row and `mode` is the `default` it falls back to. */
  isOverride?: boolean;
}

/** Every entry-environment row: per user, and per brand. Resolution is user, then
 *  brand, then `default`. */
export async function listTenantEnvs(): Promise<{ users: TenantEnvOverride[]; brands: BrandTenantEnv[] }> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/skills?tenantEnv=1`, { headers });
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to list tenant environments (${res.status})`);
  }
  const data = await res.json();
  // The API lists every active brand, including those with no row (`isOverride:
  // false`, mode "default"). Only real rows are returned here, so "inherits the
  // default" and "explicitly set to default" stay two different things on screen.
  const brands: BrandTenantEnv[] = (Array.isArray(data.brands) ? data.brands : [])
    .filter((b: any) => b && typeof b.brand === 'string' && b.isOverride !== false);
  return { users: data.overrides || [], brands };
}

export async function getTenantEnv(userId: string): Promise<{ mode: EntryEnvironmentMode; updatedAt?: string; updatedBy?: string }> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills?tenantEnv=1&userId=${encodeURIComponent(userId)}`,
    { headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to get tenant environment (${res.status})`);
  }
  return res.json();
}

export class PerUserPromptWillBeMaskedError extends Error {
  constructor(public email: string, message: string) {
    super(message);
    this.name = 'PerUserPromptWillBeMaskedError';
  }
}

/** Set the entry environment of a user (by sub) or a brand (`__brand_<id>__`). */
export async function putTenantEnv(
  userId: string,
  mode: EntryEnvironmentMode,
  acknowledgeMaskedOverride = false,
): Promise<void> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/__tenant_env__`,
    {
      method: 'PUT',
      headers,
      body: JSON.stringify({ mode, acknowledgeMaskedOverride }),
    }
  );
  if (res.status === 409) {
    const body = await res.json();
    if (body.error === 'PerUserPromptWillBeMasked') {
      throw new PerUserPromptWillBeMaskedError(userId, body.message);
    }
  }
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to set tenant environment (${res.status})`);
  }
}

/** Clear a user's or a brand's entry environment, so it inherits again. */
export async function deleteTenantEnv(userId: string): Promise<void> {
  const headers = await authHeaders();
  const res = await apiFetch(
    `${getBaseUrl()}/skills/${encodeURIComponent(userId)}/__tenant_env__`,
    { method: 'DELETE', headers }
  );
  if (!res.ok) {
    const body = await res.json();
    throw new Error(body.error || `Failed to delete tenant environment (${res.status})`);
  }
}

// ---------------------------------------------------------------------------
// Overview ops dashboard — GET /dashboard
// Two-stage: the fast part is CloudWatch + control-plane reads; the spans part
// runs Logs Insights over aws/spans and takes ~5-20s, so the UI requests it
// separately and fills those cards in when it lands. See dashboard.py.
// ---------------------------------------------------------------------------

// Widened to 90d on 2026-08-11. Measured first: one 90d Logs Insights query runs
// in 3.2s against a 22s budget, so the longer windows cost nothing. See
// dashboard.py's RANGES comment for why the query is NOT chunked.
export type DashboardRange = '24h' | '7d' | '30d' | '60d' | '90d';
export type DashboardDim = 'user' | 'tenant' | 'agent' | 'brand';

export interface MetricSeries {
  timestamps: string[];
  values: number[];
}

/**
 * One agent runtime's slice of the fleet-wide health totals.
 *
 * The dashboard aggregates every registered runtime (text, voice, bundles, and
 * each A2A specialist), so the top-line numbers alone can't say which agent
 * produced them. `latencyP95` is null when that runtime emitted no latency
 * samples in the window.
 */
export interface RuntimeBreakdown {
  name: string;
  invocations?: number;
  sessions?: number;
  userErrors?: number;
  systemErrors?: number;
  throttles?: number;
  latencyP95?: number | null;
}

export interface DashboardHealth {
  available: boolean;
  reason?: string;
  invocations: number;
  sessions: number;
  userErrors: number;
  systemErrors: number;
  throttles: number;
  /** null when there was no traffic — 0/0 would render a misleading 0%. */
  errorRate: number | null;
  qps: number;
  latencyP95Ms: number | null;
  /** ActiveSessionCount only exists account-wide, not per runtime. */
  activeSessionsAccount: number | null;
  series: Record<string, MetricSeries>;
  /** Per-runtime split of the totals above. Absent on older backends. */
  runtimes?: RuntimeBreakdown[];
}

export interface EvaluatorScore {
  name: string;
  average: number;
  latest: number;
  drift: number | null;
  /** false for Numerical scales (e.g. smarthome_SmartHomeQuality) — not a %. */
  isRatio: boolean;
  timestamps: string[];
  values: number[];
}

export interface DashboardEvaluations {
  available: boolean;
  reason?: string;
  evaluators: EvaluatorScore[];
}

export interface DashboardAbComparison {
  available: boolean;
  reason?: string;
  rows?: { variant: string; evaluator: string; average: number; n: number }[];
}

export interface RuntimeEndpointInfo {
  name: string;
  liveVersion: string;
  status: string;
  description: string;
  lastUpdatedAt: string;
}

export interface DashboardRelease {
  available: boolean;
  reason?: string;
  runtimeId: string;
  latestVersion: string | null;
  endpoints: RuntimeEndpointInfo[];
  abTests: { name: string; status: string; executionStatus: string; updatedAt: string }[];
  abRunning: boolean;
  tenantOverrides: number;
  /** {brand: mode} for brands whose whole user base is on a non-default entry env. */
  brandOverrides?: Record<string, string>;
  /** The brand the counts above are scoped to, or null for all brands. */
  brand?: string | null;
  /** Derived, not a native AgentCore field — see dashboard.py _rollout_stage. */
  rolloutStage: string;
  rollbackHistory: {
    eventTime: string; username: string; endpointName: string; targetVersion: string;
  }[];
  historyRetentionDays: number;
}

export interface SpanTrendPoint {
  day: string;
  n: number;
  // null in a brand administrator's response: a percentile cannot be split per
  // brand, so the server takes the platform-wide figure out rather than mislabel it.
  ttftP95: number | null;
  ttftP99: number | null;
  inputTokens: number;
  outputTokens: number;
}

export interface AttributionRow {
  /** The bucket: a sub (dim=user), a mode, a brand id or a service name. */
  key: string;
  /** What to show for it: the email for a user, the display name for a brand. */
  label?: string;
  /** dim=user: the user's brand, when known. */
  brand?: string | null;
  inputTokens: number;
  outputTokens: number;
  sessions: number;
}

export interface DashboardSpans {
  available: boolean;
  reason?: string;
  trend: SpanTrendPoint[];
  attribution: AttributionRow[];
  dim: DashboardDim;
  /** The brand the token figures are scoped to, or null for all brands. */
  brand?: string | null;
  /** True under a brand filter: TTFT percentiles cannot be split per brand. */
  ttftAllBrands?: boolean;
  // Where span history actually begins: the oldest instant any span log group can
  // still answer for. Probed per request because it MOVES — `aws/spans` keeps 30
  // rolling days while the per-runtime groups never expire. Null when it could not
  // be determined, which the UI must report as unknown rather than as "today".
  dataFrom?: string | null;
  totals: {
    inputTokens: number;
    outputTokens: number;
    spans: number;
    ttftP95Ms: number | null;
    ttftP99Ms: number | null;
  };
}

/** Real thumbs up/down, replacing the hardcoded MOCK_SATISFACTION block. */
export interface DashboardSatisfaction {
  available: boolean;
  reason?: string;
  thumbsUp?: number;
  thumbsDown?: number;
  /** 1-5, derived from the up/down split. Null only when nothing has been voted. */
  csat?: number | null;
  csatScale?: number;
  /** Fraction of votes filed by the simulator, so the card can say so. */
  simulatedShare?: number;
  trend?: Array<{ day: string; up: number; down: number; downRate: number }>;
  byAgent?: Array<{ agent: string; up: number; down: number }>;
  /** Votes per brand ("(unattributed)" for rows whose brand cannot be resolved). */
  byBrand?: Array<{ brand: string; up: number; down: number }>;
  brand?: string | null;
  recentReasons?: Array<{ ts: string; vote: string; reason: string; source: string }>;
}

/** One brand's month-to-date tokens against its registry budget. */
export interface BudgetRow {
  brand: string;
  displayName: string;
  /** null = the brand has no budget set. */
  budgetTokens: number | null;
  /** null = usage could not be read (the spans query failed), NOT zero. */
  usedTokens: number | null;
  inputTokens: number | null;
  outputTokens: number | null;
  ratio: number | null;
}

export interface DashboardBudget {
  available: boolean;
  reason?: string;
  /** `YYYY-MM`, UTC: budgets are read against the calendar month, not the range. */
  month: string;
  from: string;
  brand?: string | null;
  brands: BudgetRow[];
  unattributedTokens?: number | null;
}

/** What a brand filter scoped and what it could not (and why). */
export interface DashboardBrandFilter {
  brand: string;
  filtered: string[];
  notFiltered: Record<string, string>;
}

export interface DashboardFastResponse {
  range: DashboardRange;
  part: 'fast';
  generatedAt: string;
  cached: boolean;
  cachedAt?: string;
  // The four panels below cover every brand by nature, so the server leaves them out
  // of a brand administrator's response rather than leak platform-wide numbers.
  health?: DashboardHealth;
  evaluations?: DashboardEvaluations;
  abComparison?: DashboardAbComparison;
  satisfaction: DashboardSatisfaction;
  release?: DashboardRelease;
  brand?: string | null;
  brandFilter?: DashboardBrandFilter | null;
}

export interface DashboardSpansResponse {
  range: DashboardRange;
  part: 'spans';
  generatedAt: string;
  cached: boolean;
  cachedAt?: string;
  spans: DashboardSpans;
  /** Absent on a backend that predates brand budgets. */
  budget?: DashboardBudget;
  brand?: string | null;
  brandFilter?: DashboardBrandFilter | null;
}

export async function getDashboardFast(
  range: DashboardRange,
  refresh = false,
  brand = '',
): Promise<DashboardFastResponse> {
  const headers = await authHeaders();
  const qs = new URLSearchParams({ range });
  if (refresh) qs.set('refresh', '1');
  if (brand) qs.set('brand', brand);
  const res = await apiFetch(`${getBaseUrl()}/dashboard?${qs}`, { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.error || `Failed to load dashboard (${res.status})`);
  }
  return res.json();
}

export async function getDashboardSpans(
  range: DashboardRange,
  dim: DashboardDim,
  refresh = false,
  brand = '',
): Promise<DashboardSpansResponse> {
  const headers = await authHeaders();
  const qs = new URLSearchParams({ range, part: 'spans', dim });
  if (refresh) qs.set('refresh', '1');
  if (brand) qs.set('brand', brand);
  const res = await apiFetch(`${getBaseUrl()}/dashboard?${qs}`, { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.error || `Failed to load token metrics (${res.status})`);
  }
  return res.json();
}

// ---------------------------------------------------------------------------
// Support tickets — GET /support/tickets (spec 2026-10-02 customer-service §2.5)
// ---------------------------------------------------------------------------

/** One brand's tickets, or every brand's ('' — platform admins only), newest first.
 *  A brand admin is served their own brand whatever is asked; another brand named
 *  outright is a 403 (AdminForbiddenError). */
export async function listSupportTickets(
  brand = '',
  status = '',
  limit = 100,
): Promise<SupportTicketList> {
  const headers = await authHeaders();
  const res = await apiFetch(`${getBaseUrl()}/support/tickets${ticketQuery(brand, status, limit)}`,
                             { headers });
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body.message || body.error || `Failed to load support tickets (${res.status})`);
  }
  return parseTicketList(await res.json());
}
