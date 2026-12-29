import assert from 'node:assert/strict';
import test from 'node:test';
import { batchCandidates } from '../src/gridWorldAdmission.ts';

const ids = ['coding-minimax-m2.7-free', 'coding-minimax-m3-free', 'coding-glm-5.3-free', 'coding-glm-5.3-flash-free'];
const models = ids.map(id => ({ id, provider: 'aihubmix' }));
const gallery = { suite: 'gridworld', id: 'key-door-002-v1', allowed_model_ids: ids };
const check = (candidates, task = gallery) => batchCandidates({ tasks: [task], models: candidates });

test('batch needs a known gallery, a task allowlist and the correct provider and ID', () => {
  assert.equal(batchCandidates(null).enabled, false);
  assert.equal(check(models, { ...gallery, id: 'other' }).enabled, false);
  assert.equal(check(models, { ...gallery, allowed_model_ids: undefined }).enabled, false);
  assert.equal(check(models, { ...gallery, allowed_model_ids: [] }).enabled, false);
  for (const provider of ['fake', 'deepseek', 'jdcloud']) {
    assert.equal(check([{ id: ids[0], provider }]).enabled, false);
  }
  assert.equal(check([{ id: 'other', provider: 'aihubmix' }]).enabled, false);
});

test('all 16 catalog subsets count fixed seats once and allow partial launches', () => {
  for (let mask = 0; mask < 16; mask++) {
    const subset = models.filter((_, i) => mask & (1 << i));
    const result = check([...subset, ...subset]);
    assert.equal(result.enabled, subset.length > 0);
    if (subset.length) assert.ok(result.message.includes(subset.length + '/4'));
  }
  const filtered = check(models, { ...gallery, allowed_model_ids: [ids[0]] });
  assert.match(filtered.message, /1\/4.*MiniMax M3、GLM 5.3、GLM 5.3 Flash/);
});
