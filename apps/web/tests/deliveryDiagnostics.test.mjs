import { test } from 'node:test';
import assert from 'node:assert/strict';
import { deliveryChecks, deliveryFailure } from '../src/deliveryDiagnostics.ts';

const event = (event_type, payload = {}) => ({ event_type, step_index: 1, payload });
const start = event('EPISODE_STARTED');
const finish = event('EPISODE_FINISHED');
const invalid = event('TOOL_CALL_VALIDATED', { arguments_valid: false, error_code: 'INVALID_ARGUMENTS' });
const request = event('MODEL_REQUESTED');
const checks = (events, strategy = 'handwritten_recovery') =>
  deliveryChecks(events, 'tool-lab-mcp-v1', strategy);

test('only a matching successful read or query before submission can locate a citation', () => {
  const call = (name, id, result, outcome = 'TOOL_SUCCEEDED') => [
    event('TOOL_CALL_PROPOSED', { name, call_id: id, arguments: { document_id: 'doc' } }),
    event('TOOL_STARTED', { name, call_id: id }),
    event(outcome, { call_id: id, observation: { result } }),
  ];
  const doc = { document: { document_id: 'doc', evidence_id: 'ref' } };
  const read = call('read_document', 'first', doc);
  const query = call('query_records', 'query', { records: [{ evidence_id: 'order' }] });
  const submit = call('submit_answer', 'submit', {});
  const events = [start, ...read, ...query, ...call('read_document', 'second', doc), ...submit, finish];
  const sources = checks(events).sources;
  assert.deepEqual(sources.get('ref'), { eventIndex: 3, step: 1, action: '阅读' });
  assert.deepEqual(sources.get('order'), { eventIndex: 6, step: 1, action: '查询' });
  for (const unconfirmed of [
    events.slice(0, -1), [start, ...read, finish], [start, ...submit, ...read, finish],
    [start, read[0], read[2], ...submit, finish], [start, ...read, ...read, ...submit, finish],
    [start, ...call('search_documents', 'lookup', doc), ...submit, finish],
    [start, ...call('read_document', 'fail', doc, 'TOOL_FAILED'), ...submit, finish],
    [start, ...call('read_document', 'wrong', { document: { ...doc.document, document_id: 'other' } }), ...submit, finish],
  ]) assert.equal(checks(unconfirmed).sources.size, 0);
});

test('a completed submission never masks the original rule and extra text requires matching evidence', () => {
  const explain = (answer, reason) => deliveryFailure('FAILED', 'submitted', reason, answer, []);
  const reason = "answer_mismatch: got 'eligible. Explanation', expected 'eligible'";
  assert.match(explain('eligible. Explanation', reason), /含额外说明/);
  assert.doesNotMatch(explain('eligible. Explanation', reason), /文档已读取/);
  assert.doesNotMatch(explain('approved', reason), /额外说明/);
  assert.doesNotMatch(explain('eligible2', "answer_mismatch: got 'eligible2', expected 'eligible'"), /额外说明/);
  assert.match(explain('eligible', 'evidence_mismatch'), /证据/);
  assert.match(deliveryFailure('FAILED', 'agent_max_prompt_tokens_exceeded', 'runtime_failed', null, []), /累计输入/);
});

test('a retry needs a subsequent model request, and missing history remains unknown', () => {
  assert.match(checks([start, invalid, invalid, request, finish]).recovery, /触发 1 次/);
  assert.match(checks([start, invalid, finish]).recovery, /未确认/);
  assert.match(checks([start, finish]).recovery, /未确认/);
  assert.match(checks([start, invalid, request]).recovery, /未确认/);
  assert.equal(checks([start, invalid, request, finish], 'handwritten').recovery, null);
  assert.match(checks([start, event('TOOL_CALL_VALIDATED', { arguments_valid: true }), finish]).recovery, /触发 0 次/);
});

test('unrecorded transport and missing outcomes do not imply successful MCP requests', () => {
  const call = { name: 'read_document', call_id: 'r1' };
  const proposal = event('TOOL_CALL_PROPOSED', call);
  assert.equal(checks([start, proposal, event('TOOL_STARTED', call), finish]).remote, null);
  const opened = event('TOOL_STARTED', { ...call, transport: 'mcp' });
  const result = checks([start, proposal, opened, event('TOOL_FAILED', call), finish]);
  assert.equal(result.remote, 'MCP 工具成功 0/1');
  assert.equal(result.failedAt, 3);
  assert.doesNotMatch(deliveryFailure('FAILED', 'tool_failed: TOOL_EXECUTION_ERROR', '', null, [], 3), /断线|断开|不可达/);
});

test('ToolLab delivery retains saved token usage and budget when diagnosing a stop', () => {
  const saved = {
    run_config: { environment_version: 'tool-lab-mcp-v1' },
    episode: { token_usage: { prompt_tokens: 12001 } },
    agent: { budget: { max_prompt_tokens: 12000 } },
  };
  const reason = deliveryFailure('FAILED', 'agent_max_prompt_tokens_exceeded', '', null, [], undefined, saved);
  assert.match(reason, /12,001 Token/);
  assert.match(reason, /12,000 Token/);
});
