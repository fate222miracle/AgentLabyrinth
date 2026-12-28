import type { EpisodeArtifact } from './apiContracts.ts';

export interface TraceStepEvent {
  step_index: number;
  event_type: string;
  payload: Record<string, unknown>;
  duration_ms?: number;
}

/** Return only the latest declaration which has actually arrived at this cursor. */
export function latestDeclaredPlan(events: TraceStepEvent[], cutoff: number): TraceStepEvent | undefined {
  return events.slice(0, cutoff + 1).filter(event => event.event_type === 'PLAN_UPDATED').at(-1);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

/** A successful invocation can still return a rejected GridWorld action. */
export function gridWorldActionResult(event: TraceStepEvent): Record<string, unknown> | null {
  const observation = event.payload.observation;
  if (event.event_type !== 'TOOL_SUCCEEDED' || !isRecord(observation)) return null;
  const { world, action_result: action } = observation;
  if (!isRecord(world) || world.environment_version !== 'gridworld-key-door-v1'
    || !isRecord(action) || typeof action.accepted !== 'boolean' || typeof action.code !== 'string') return null;
  return action;
}

/** Present only the recorded tool feedback, including standardized errors. */
export function toolFeedbackFields(event: TraceStepEvent | undefined, tool: string): [string, unknown][] {
  if (!event) return [];
  const action = gridWorldActionResult(event);
  if (action) return keyFields(action, ['accepted', 'code', 'feedback']);
  const observation = isRecord(event.payload.observation) ? event.payload.observation : event.payload;
  const result = isRecord(observation.result) ? observation.result : observation;
  const detail = isRecord(result.error) ? result.error : result;
  const preferred = event.event_type === 'TOOL_FAILED' ? ['code', 'message', 'retryable']
    : tool === 'search_documents' ? ['documents', 'search_mode', 'hint'] : tool === 'read_document' ? ['document']
      : tool === 'query_records' ? ['records'] : tool === 'submit_answer' ? ['feedback'] : ['accepted', 'feedback'];
  return keyFields(detail, preferred).map(([key, value]) => [key, key === 'search_mode'
    ? ({ exact_id: '文档 ID 精确匹配', literal_text: '标题 / 正文字面匹配', none: '无匹配' }[String(value)] ?? value) : value]);
}

/** Keep adjacent saved events together without rewriting their order. */
export function groupTraceByStep<T extends TraceStepEvent>(events: T[]): { step: number; events: T[] }[] {
  const groups: { step: number; events: T[] }[] = [];
  for (const event of events) {
    const current = groups[groups.length - 1];
    if (current?.step === event.step_index) current.events.push(event);
    else groups.push({ step: event.step_index, events: [event] });
  }
  return groups;
}

/** Label a step from observed events, never from the task's expected answer. */
export function stepTitle(events: TraceStepEvent[]): string {
  if (events.some((event) => event.event_type === 'REFLECTION_PRODUCED')) return '生成行动修正';
  if (events.some((event) => event.event_type === 'REFLECTION_REJECTED')) return '反思结果被拒绝';
  const calls = events.filter(event => event.event_type === 'TOOL_CALL_PROPOSED');
  if (calls.length > 1) return `多工具调用 · ${calls.length} 个`;
  const proposed = events.find((event) => event.event_type === 'TOOL_CALL_PROPOSED');
  if (proposed && typeof proposed.payload.name === 'string') return proposed.payload.name;
  if (events.some((event) => event.event_type === 'EPISODE_FINISHED')) return '运行结束';
  return '初始观察';
}

export function isUnrecoveredToolFailure(event: TraceStepEvent, events: TraceStepEvent[]): boolean {
  return event.event_type === 'TOOL_FAILED' && (
    event.payload.error_code !== 'GRIDWORLD_MCP_UNAVAILABLE'
    || !events.some(result => result.event_type === 'TOOL_SUCCEEDED'
      && result.payload.call_id === event.payload.call_id)
  );
}

/** Label the observed step outcome, prioritizing failures. */
export function stepOutcome(events: TraceStepEvent[]): string {
  if (events.some(event => isUnrecoveredToolFailure(event, events))) return '工具失败';
  if (events.some((event) => event.event_type === 'REFLECTION_REJECTED')) return '反思失败';
  if (events.some((event) => event.event_type === 'REFLECTION_PRODUCED')) return '已修正下一步目标';
  const rejected = events.find((event) => event.event_type === 'TOOL_CALL_VALIDATED'
    && (event.payload.error_code || event.payload.arguments_valid === false || event.payload.permitted === false));
  if (rejected) {
    if (rejected.payload.error_code === 'INVALID_ARGUMENTS' || rejected.payload.arguments_valid === false) return '参数错误';
    if (rejected.payload.error_code === 'UNKNOWN_TOOL') return '未知工具';
    if (rejected.payload.error_code === 'FORBIDDEN_TOOL' || rejected.payload.permitted === false) return '禁止工具';
    return String(rejected.payload.error_code ?? '校验失败');
  }
  const finished = events.find((event) => event.event_type === 'EPISODE_FINISHED');
  if (finished?.payload.success === false) return String(finished.payload.termination_reason ?? '失败');
  if (events.some(event => gridWorldActionResult(event)?.accepted === false)) return '动作被规则拒绝';
  if (events.some((event) => event.event_type === 'TOOL_SUCCEEDED')) return '工具成功';
  if (finished) return String(finished.payload.termination_reason ?? '已结束');
  return '已记录';
}

/** Compare only snapshots actually saved at or before each Replay step. */
export function changedStateFields(
  previous: Record<string, unknown> | null,
  current: Record<string, unknown> | null,
): [string, unknown][] {
  if (!previous || !current) return [];
  return Object.entries(current).filter(([key, value]) =>
    JSON.stringify(value) !== JSON.stringify(previous[key]));
}

/** Keep recorded values, but prefer the fields that explain a step. */
export function keyFields(
  source: Record<string, unknown>,
  preferred: string[],
): [string, unknown][] {
  const selected = preferred.filter((key) => Object.prototype.hasOwnProperty.call(source, key));
  return (selected.length ? selected : Object.keys(source).slice(0, 4))
    .map((key) => [key, source[key]]);
}

/** Explain saved failures without inferring quota exhaustion or retrying. */
export function explainFailure(detail: string, environmentVersion?: string, saved?: EpisodeArtifact | null): string {
  if (environmentVersion === 'gridworld-key-door-v1' && detail === 'missing_submission') {
    return '模型在到达出口前停止调用工具，迷宫未通关。';
  }
  if (detail.startsWith('forbidden_tool: ')) {
    return `模型选择了当前任务未开放的工具 ${detail.slice('forbidden_tool: '.length)}，系统已阻止执行。`;
  }
  const usage = saved?.episode.token_usage;
  const budget = saved?.agent.budget;
  const parts = detail.split(': ');
  const code = parts[parts.length - 1] ?? detail;
  const tokenStop = (label: string, used: number | undefined, limit: unknown) => {
    const exceeded = code.endsWith('_exceeded');
    const amount = used != null && typeof limit === 'number' && Number.isSafeInteger(limit) && limit > 0
      ? `${label} ${used.toLocaleString('en-US')} Token，上限 ${limit.toLocaleString('en-US')} Token`
      : `${label}已${exceeded ? '超出' : '达到'} Token 上限`;
    const stop = exceeded ? '本轮响应返回后已停止，未执行后续工具。' : '已停止下一轮模型请求。';
    return `${amount}。${stop}${label === '累计输入' ? '每轮携带的历史消息也会计入输入。' : ''} (${code})`;
  };
  switch (code) {
    case 'agent_max_prompt_tokens_reached':
    case 'agent_max_prompt_tokens_exceeded':
      return tokenStop('累计输入', usage?.prompt_tokens, budget?.max_prompt_tokens);
    case 'agent_max_completion_tokens_reached':
    case 'agent_max_completion_tokens_exceeded':
      return tokenStop('累计输出', usage?.completion_tokens, budget?.max_completion_tokens);
    case 'task_token_budget_reached':
    case 'task_token_budget_exceeded':
      return tokenStop('累计输入与输出', usage && usage.prompt_tokens + usage.completion_tokens, saved?.task.token_budget);
  }
  const explanations: Record<string, string> = {
    approval_precondition_failed: '模型尚未成功核对模拟订单就申请写入备注，系统已阻止写入。',
    INSUFFICIENT_BALANCE: '模型调用余额不足，请检查当前服务商账户。',
    RATE_LIMIT_EXCEEDED: '供应商限流：稍后再试，并检查账号当日配额。',
    AUTHENTICATION_FAILED: '后端 API Key 缺失、失效或认证失败。',
    MODEL_NOT_FOUND: '供应商返回 404：模型不存在或当前账号不可访问。',
    MODEL_RETIRED: '供应商已下线该模型，请选择其他模型。',
    UPSTREAM_CHANNEL_UNAVAILABLE: '供应商暂无可用通道，请稍后重试或手动换模型。',
    UPSTREAM_GATEWAY_ERROR: '供应商网关错误，请稍后再试。',
    NETWORK_CONNECTION_FAILED: '后端未能完成与模型网关的连接；仅凭此错误不能判断每日额度是否耗尽。已保存进度保留，不会自动重试。',
    EXPERIMENT_TOKEN_USAGE_UNKNOWN: '部分模型请求的用量未知，已停止后续运行；未执行侧不能按失败或零用量统计。',
    MULTIPLE_TOOL_CALLS: '模型在单工具模式返回了多个调用，已按保存协议停止，未擅自选取其中一个。',
    REQUEST_TIMEOUT: '模型请求超时。',
    OUTPUT_TRUNCATED: '模型输出达到单次上限，未形成完整行动。',
    INVALID_ARGUMENTS: '工具参数不符合 schema；Baseline 会终止，Recovery 最多纠错一次。',
    max_execution_time_exceeded: '本次运行已达到总时限，停止后续调用并保留已完成状态。',
    upstream_usage_unknown: '本次运行已达到总时限；在途模型请求的最终用量未知，不会自动重试。',
    gridworld_mcp_attempts_exhausted: '同一动作的三次 MCP 请求均未得到确认，地图保留在最后一次已确认的位置。',
    gridworld_mcp_reply_mismatch: 'MCP 的回包与迷宫规则不一致，已停止并保留最后一次确认的地图。',
    missing_submission: '模型只返回文本，未调用工具完成提交。',
  };
  return explanations[code] ? `${explanations[code]} (${code})` : detail;
}
