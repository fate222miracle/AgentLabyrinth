import type { GridWorldComparisonRow } from './apiContracts';

type Sample = Pick<GridWorldComparisonRow,
  'comparison_key' | 'episode_id' | 'success' | 'termination' | 'detail' |
  'usage_complete' | 'input_tokens' | 'output_tokens'>;

const serviceErrors = new Set([
  'NETWORK_CONNECTION_FAILED', 'REQUEST_TIMEOUT', 'AUTHENTICATION_FAILED',
  'RATE_LIMIT_EXCEEDED', 'MODEL_NOT_FOUND', 'MODEL_RETIRED',
  'UPSTREAM_CHANNEL_UNAVAILABLE', 'UPSTREAM_GATEWAY_ERROR', 'INSUFFICIENT_BALANCE',
]);
const actionErrors = new Set([
  'missing_submission', 'MULTIPLE_TOOL_CALLS', 'INVALID_TOOL_ARGUMENTS', 'MALFORMED_TOOL_ARGUMENTS',
]);
const limits = new Set([
  'MAX_STEPS', 'TOKEN_BUDGET_EXCEEDED', 'TIME_BUDGET_EXCEEDED', 'COST_BUDGET_EXCEEDED',
]);

export function summarizeGridWorldOutcomes(rows: Sample[], comparisonKey: string) {
  const outcomes = { success: 0, action: 0, service: 0, limit: 0, other: 0 };
  const seen = new Set<string>();
  let completeTokens = 0;
  for (const row of rows) {
    if (row.comparison_key !== comparisonKey || seen.has(row.episode_id)) continue;
    seen.add(row.episode_id);
    if (row.usage_complete && row.input_tokens !== null && row.output_tokens !== null) {
      completeTokens += 1;
    }
    const code = row.detail.split(': ').at(-1) ?? '';
    if (row.success) outcomes.success += 1;
    else if (limits.has(row.termination)) outcomes.limit += 1;
    else if (serviceErrors.has(code)) outcomes.service += 1;
    else if (actionErrors.has(code)) outcomes.action += 1;
    else outcomes.other += 1;
  }
  return { total: seen.size, completeTokens, outcomes };
}
