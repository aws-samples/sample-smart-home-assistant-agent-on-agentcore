/**
 * Reading A2A grant groups for display. Mirrors shared/a2a_groups.py.
 *
 * Three shapes start with the prefix:
 *
 *     a2a-<card>            the DOOR group: may this caller reach the agent at all
 *     a2a-<card>.<skill>    one granted skill
 *     a2a-<card>.*          every skill the card has (the pre-token claim compresses a
 *                           full grant to this; materialised memberships never do)
 *
 * `*` is a wildcard only as the WHOLE skill part. `a2a-x.foo*` is not "every skill
 * starting with foo", and is not a skill either (no card or skill id may contain
 * `*`), so it decodes to nothing rather than to a grant that matches nothing.
 *
 * Presentation only: a mismatch here mislabels a badge, it grants nothing. No
 * imports, so `node --test` can load it.
 */

export const A2A_GROUP_PREFIX = 'a2a-';
export const ALL_SKILLS = '*';
const SEPARATOR = '.';

// What shared/a2a_groups.py is willing to put in a group name.
const SAFE = /^[A-Za-z0-9][A-Za-z0-9_-]*$/;

/** `{agent, skill}` for a SKILL group (`skill` is `*` for all of them), else null.
 *
 *  Null for `admin`, for the door group (no skill part), and for anything malformed:
 *  a group must not decode to a grant on `""`. */
export function parseA2aGroup(name: string): { agent: string; skill: string } | null {
  if (!name || !name.startsWith(A2A_GROUP_PREFIX)) return null;
  const body = name.slice(A2A_GROUP_PREFIX.length);
  const at = body.indexOf(SEPARATOR);
  if (at <= 0) return null;
  const agent = body.slice(0, at);
  const skill = body.slice(at + 1);
  if (!SAFE.test(agent)) return null;
  if (skill !== ALL_SKILLS && !SAFE.test(skill)) return null;
  return { agent, skill };
}

/** The agent a group of either shape belongs to, or null when it is not ours. */
export function a2aAgentOfGroup(name: string): string | null {
  if (!name || !name.startsWith(A2A_GROUP_PREFIX)) return null;
  const body = name.slice(A2A_GROUP_PREFIX.length);
  if (!body.includes(SEPARATOR)) return SAFE.test(body) ? body : null;
  return parseA2aGroup(name)?.agent ?? null;
}

export interface A2aAgentGroups {
  agent: string;
  /** Explicitly granted skill ids, sorted. Empty for a door-only membership. */
  skills: string[];
  /** True when `a2a-<card>.*` is present: every skill the card has. */
  allSkills: boolean;
}

/** A user's groups split into role groups and per-agent A2A grants.
 *
 *  The door group folds into its agent rather than standing as a role badge: it is
 *  part of the same grant, and listing eight of them beside `admin` buried the one
 *  role an admin actually scans the column for. */
export function summariseGroups(groups: string[]): { roleGroups: string[]; agents: A2aAgentGroups[] } {
  const roleGroups: string[] = [];
  const byAgent = new Map<string, A2aAgentGroups>();
  const entry = (agent: string) => {
    let e = byAgent.get(agent);
    if (!e) {
      e = { agent, skills: [], allSkills: false };
      byAgent.set(agent, e);
    }
    return e;
  };
  for (const g of groups || []) {
    const parsed = parseA2aGroup(g);
    if (parsed) {
      const e = entry(parsed.agent);
      if (parsed.skill === ALL_SKILLS) e.allSkills = true;
      else if (!e.skills.includes(parsed.skill)) e.skills.push(parsed.skill);
      continue;
    }
    const door = a2aAgentOfGroup(g);
    if (door) {
      entry(door);
      continue;
    }
    roleGroups.push(g);
  }
  const agents = [...byAgent.values()]
    .map((e) => ({ ...e, skills: [...e.skills].sort() }))
    .sort((a, b) => a.agent.localeCompare(b.agent));
  return { roleGroups: roleGroups.sort(), agents };
}
