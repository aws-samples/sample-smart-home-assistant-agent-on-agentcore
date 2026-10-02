// Run with `node --test tests/*.test.ts` from admin-console (Node 22 strips the types).
import { test } from 'node:test';
import assert from 'node:assert/strict';

import { parseA2aGroup, a2aAgentOfGroup, summariseGroups } from '../src/api/a2aGroups.ts';

test('a skill group decodes to its card and skill', () => {
  assert.deepEqual(parseA2aGroup('a2a-light-effect-agent.compose_effect'),
    { agent: 'light-effect-agent', skill: 'compose_effect' });
});

test('a2a-<card>.* decodes as every skill of that card', () => {
  assert.deepEqual(parseA2aGroup('a2a-energy-agent.*'), { agent: 'energy-agent', skill: '*' });
});

test('* is a wildcard only as the whole skill part; any other * decodes to nothing', () => {
  for (const bad of ['a2a-energy-agent.report*', 'a2a-energy-agent.*x', 'a2a-*.report', 'a2a-*.*', 'a2a-energy*.report']) {
    assert.equal(parseA2aGroup(bad), null, bad);
  }
});

test('the door group, other groups and empty halves are not skill grants', () => {
  for (const g of ['a2a-energy-agent', 'admin', 'a2a-.x', 'a2a-x.', '', 'b2b-x.y']) {
    assert.equal(parseA2aGroup(g), null, g);
  }
});

test('the agent of a group of either shape, and of the wildcard', () => {
  assert.equal(a2aAgentOfGroup('a2a-energy-agent'), 'energy-agent');
  assert.equal(a2aAgentOfGroup('a2a-energy-agent.report'), 'energy-agent');
  assert.equal(a2aAgentOfGroup('a2a-energy-agent.*'), 'energy-agent');
  assert.equal(a2aAgentOfGroup('admin'), null);
  assert.equal(a2aAgentOfGroup('a2a-energy-agent.report*'), null);
});

test('the groups cell folds the door group into its agent and keeps role groups apart', () => {
  const out = summariseGroups([
    'admin', 'a2a-light.b', 'a2a-light', 'a2a-light.a', 'a2a-energy.*', 'a2a-energy', 'beta',
  ]);
  assert.deepEqual(out.roleGroups, ['admin', 'beta']);
  assert.deepEqual(out.agents, [
    { agent: 'energy', skills: [], allSkills: true },
    { agent: 'light', skills: ['a', 'b'], allSkills: false },
  ]);
});
