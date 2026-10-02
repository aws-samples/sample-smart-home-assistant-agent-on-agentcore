/**
 * The three configuration layers, as the console addresses and previews them:
 * platform, then brand, then user.
 *
 * Every layered object in `smarthome-skills` is stored under one of three userIds,
 * and the admin API takes the same key wherever it used to take `__global__`:
 *
 *     platform   `__global__`
 *     brand      `__brand_<id>__`
 *     user       `<cognito sub>`   (never an email: two brands can share one)
 *
 * The key grammar restates shared/config_layers.py, and the merge rules restate what
 * the backend enforces (shared/subagent_policy.effective_grants for sub-agents, the
 * Cedar policies for tools, the agent's prompt loader for prompts). The console never
 * decides access with these; it uses them to show an admin, BEFORE saving, what a
 * change will do. A preview that disagrees with the enforcer is worse than none, so
 * tests/configLayers.test.ts pins each rule to the case that motivated it.
 *
 * No imports, so `node --test` can load this file without the bundler.
 */

export const PLATFORM_SCOPE = '__global__';
/** The brand a user is bound to when none is chosen. Mirrors shared/brands.DEFAULT_BRAND. */
export const DEFAULT_BRAND = 'aws-a';
const BRAND_PREFIX = '__brand_';
const BRAND_SUFFIX = '__';

// The brand registry's id shape: short, lower-case, hyphenated.
const BRAND_ID = /^[a-z0-9][a-z0-9-]{0,31}$/;

export type Layer = 'platform' | 'brand' | 'user';

export function validBrandId(brand: string): boolean {
  return BRAND_ID.test(brand || '');
}

/** The userId of a brand's layer, or "" for no (or a malformed) brand. */
export function brandScope(brand: string): string {
  const id = (brand || '').trim();
  return validBrandId(id) ? `${BRAND_PREFIX}${id}${BRAND_SUFFIX}` : '';
}

/** The brand id a `__brand_<id>__` key names, or "" when it is not one. */
export function brandOfScope(key: string): string {
  const k = key || '';
  if (!k.startsWith(BRAND_PREFIX) || !k.endsWith(BRAND_SUFFIX)) return '';
  const id = k.slice(BRAND_PREFIX.length, k.length - BRAND_SUFFIX.length);
  return validBrandId(id) ? id : '';
}

export function isBrandScope(key: string): boolean {
  return brandOfScope(key) !== '';
}

/** Which layer a scope key addresses. Anything that is not a scope is a user. */
export function layerOf(key: string): Layer {
  if (key === PLATFORM_SCOPE) return 'platform';
  if (isBrandScope(key)) return 'brand';
  return 'user';
}

// ---------------------------------------------------------------------------
// Sub-agent (A2A) grants: {recordId: [skillId]}
// ---------------------------------------------------------------------------

export type Grants = Record<string, string[]>;

/** One sub-agent's state at one layer, which is what the KEY encodes:
 *
 *    absent          inherit the less specific layers
 *    present, [...]  this layer's own list, REPLACING the less specific ones
 *    present, []     blocked at this layer, whatever the less specific ones grant
 */
export type AgentGrantState = 'inherit' | 'allow' | 'block';

export function agentGrantState(grants: Grants | null | undefined, recordId: string): AgentGrantState {
  if (!grants || !Object.prototype.hasOwnProperty.call(grants, recordId)) return 'inherit';
  return (grants[recordId] || []).length ? 'allow' : 'block';
}

/** The layers merged, least specific first. Per sub-agent, the most specific layer
 *  that HAS the key wins outright: a brand's entry replaces the platform's, a user's
 *  replaces both, and `[]` survives as a block.
 *
 *  Not a union. A union would make it impossible to narrow a brand or a user below
 *  the platform, and would silently widen anyone already relying on a narrowing. */
export function effectiveGrants(platform: Grants, ...moreSpecific: Array<Grants | null | undefined>): Grants {
  const merged: Grants = { ...platform };
  for (const layer of moreSpecific) Object.assign(merged, layer || {});
  return merged;
}

/** The layer an effective grant came from, or null when no layer mentions the agent. */
export function grantSource(
  recordId: string,
  platform: Grants | null | undefined,
  brand: Grants | null | undefined,
  user: Grants | null | undefined,
): Layer | null {
  const has = (g: Grants | null | undefined) =>
    !!g && Object.prototype.hasOwnProperty.call(g, recordId);
  if (has(user)) return 'user';
  if (has(brand)) return 'brand';
  if (has(platform)) return 'platform';
  return null;
}

/** Whether going from `before` to `after` takes any skill away from anyone.
 *
 *  Compared on EFFECTIVE grants, because that is what decides who gets signed out:
 *  blocking an inherited agent adds a key to the row, and the user still loses it. */
export function narrows(before: Grants, after: Grants): boolean {
  for (const [recordId, had] of Object.entries(before)) {
    const has = after[recordId] || [];
    if (had.some((s) => !has.includes(s))) return true;
  }
  return false;
}

/** A grants row in its canonical form, for dirty checks. At the platform an empty
 *  list grants nothing and is dropped; at a brand or a user it is a block and stays. */
export function canonicalGrants(grants: Grants, layer: Layer): string {
  return JSON.stringify(Object.fromEntries(
    Object.entries(grants)
      .filter(([, skills]) => layer !== 'platform' || skills.length > 0)
      .map(([recordId, skills]) => [recordId, [...skills].sort()] as const)
      .sort(([a], [b]) => a.localeCompare(b)),
  ));
}

// ---------------------------------------------------------------------------
// Tool grants: Cedar permit at any layer, forbid at a brand or user layer wins
// ---------------------------------------------------------------------------

export interface ToolLayerGrants {
  allowedTools: string[];
  deniedTools: string[];
}

export type ToolGrantState = 'inherit' | 'allow' | 'block';

/** A tool's state at one layer. A tool named in both lists reads as blocked, because
 *  that is what Cedar does with it: the forbid wins over the permit. */
export function toolGrantState(layer: ToolLayerGrants | null | undefined, tool: string): ToolGrantState {
  if (!layer) return 'inherit';
  if ((layer.deniedTools || []).includes(tool)) return 'block';
  if ((layer.allowedTools || []).includes(tool)) return 'allow';
  return 'inherit';
}

/** The layer with one tool moved to `state`, every other tool untouched. */
export function setToolGrantState(layer: ToolLayerGrants, tool: string, state: ToolGrantState): ToolLayerGrants {
  const allowed = (layer.allowedTools || []).filter((n) => n !== tool);
  const denied = (layer.deniedTools || []).filter((n) => n !== tool);
  if (state === 'allow') allowed.push(tool);
  if (state === 'block') denied.push(tool);
  return { allowedTools: allowed.sort(), deniedTools: denied.sort() };
}

export interface ToolVerdict {
  allowed: boolean;
  /** Layers whose permit names this caller. */
  permittedBy: Layer[];
  /** Layers whose forbid names this caller. Any one of them decides. */
  forbiddenBy: Layer[];
}

/** What the gateway decides for one tool, given every layer that applies.
 *
 *  Mirrors the Cedar the admin API writes: one permit whose condition is the OR of
 *  "platform allows", "the caller's brand allows" and "the caller is a user who is
 *  allowed", plus a forbid naming every denying brand and user. Cedar's rule is that
 *  any matching forbid wins, so a brand block cannot be undone by a user allow, and a
 *  tool nobody permits is denied by default. There is no platform-level deny. */
export function toolVerdict(
  tool: string,
  platformAllowed: string[],
  brand: ToolLayerGrants | null | undefined,
  user: ToolLayerGrants | null | undefined,
): ToolVerdict {
  const permittedBy: Layer[] = [];
  const forbiddenBy: Layer[] = [];
  if ((platformAllowed || []).includes(tool)) permittedBy.push('platform');
  for (const [layer, grants] of [['brand', brand], ['user', user]] as const) {
    const state = toolGrantState(grants, tool);
    if (state === 'allow') permittedBy.push(layer);
    if (state === 'block') forbiddenBy.push(layer);
  }
  return { allowed: permittedBy.length > 0 && forbiddenBy.length === 0, permittedBy, forbiddenBy };
}

/** The tools a scope ends up with, which is what the API reports as `effective`. */
export function effectiveTools(
  tools: string[],
  platformAllowed: string[],
  brand: ToolLayerGrants | null | undefined,
  user: ToolLayerGrants | null | undefined,
): string[] {
  return tools.filter((tool) => toolVerdict(tool, platformAllowed, brand, user).allowed).sort();
}

// ---------------------------------------------------------------------------
// Prompts: the platform replaces the shipped prompt; brand, then user, append
// ---------------------------------------------------------------------------

export interface PromptLayers {
  /** The composed less specific layers this scope's addendum is appended to, as the
   *  API reports it. For the platform scope it is the shipped default. */
  inheritedBody?: string;
  globalBody: string;
  brandBody?: string;
  builtinDefault: string;
}

/** What this scope's text is appended to.
 *
 *  `inheritedBody` is the API's answer and wins. The fallback rebuilds it from the
 *  parts an older response carries, with the same rule: the platform body, or the
 *  shipped default when there is none, then the brand's addendum for a user. */
export function inheritedPrompt(record: PromptLayers, layer: Layer): string {
  if (typeof record.inheritedBody === 'string') return record.inheritedBody;
  if (layer === 'platform') return record.builtinDefault || '';
  const base = (record.globalBody || '').trim() || (record.builtinDefault || '');
  const brand = layer === 'user' ? (record.brandBody || '').trim() : '';
  return [base.trim(), brand].filter(Boolean).join('\n\n');
}

/** The prompt the agent will run, with `draft` as this scope's text.
 *
 *  At the platform the draft REPLACES the shipped prompt (an empty one falls back to
 *  it). Anywhere else it is appended: a brand or user row never replaces the shipped
 *  prompt, which is the bug the layering fixed. */
export function effectivePrompt(record: PromptLayers, layer: Layer, draft: string): string {
  if (layer === 'platform') return draft.trim() || record.builtinDefault || '';
  return [inheritedPrompt(record, layer).trim(), draft.trim()].filter(Boolean).join('\n\n');
}

// ---------------------------------------------------------------------------
// Model and entry environment: the most specific layer that sets one wins
// ---------------------------------------------------------------------------

/** The first non-empty value, most specific first, and the layer it came from. */
export function mostSpecific<T extends string>(
  layers: Array<[Layer, T | '' | null | undefined]>,
): { value: T | ''; from: Layer | null } {
  for (const [layer, value] of layers) {
    if (value) return { value, from: layer };
  }
  return { value: '', from: null };
}
