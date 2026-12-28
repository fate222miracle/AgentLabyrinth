import assert from 'node:assert/strict';
import test from 'node:test';
import { summarizeGridWorldOutcomes } from '../src/gridworldOutcomes.ts';

test('same-configuration results count every distinct episode, including repeated models', () => {
  const base = {
    comparison_key: 'same', model_id: 'same-model', success: false,
    termination: 'RUNTIME_ERROR', detail: 'provider_error: NETWORK_CONNECTION_FAILED',
    usage_complete: false, input_tokens: null, output_tokens: null,
  };
  const rows = [
    { ...base, episode_id: 'network' },
    { ...base, episode_id: 'network' },
    { ...base, episode_id: 'text', detail: 'missing_submission', termination: 'FAILED',
      usage_complete: true, input_tokens: 33, output_tokens: 15 },
    { ...base, episode_id: 'budget', termination: 'TIME_BUDGET_EXCEEDED',
      detail: 'max_execution_time_exceeded: upstream_usage_unknown', input_tokens: 10, output_tokens: 5 },
    { ...base, episode_id: 'unknown', detail: 'provider_error: OTHER', usage_complete: true },
    { ...base, episode_id: 'success', success: true, termination: 'SUCCESS', detail: 'submitted',
      usage_complete: true, input_tokens: 0, output_tokens: 0 },
    { ...base, episode_id: 'another-config', comparison_key: 'different' },
  ];
  assert.deepEqual(summarizeGridWorldOutcomes(rows, 'same'), {
    total: 5, completeTokens: 2, outcomes: { success: 1, action: 1, service: 1, limit: 1, other: 1 },
  });
});
