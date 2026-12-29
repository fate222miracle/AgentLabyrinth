import type { EpisodeArtifact } from './apiContracts';
import { flowFrames, savedDocumentReads, type FlowFrame } from './flowFrames.ts';
import { explainFailure, type TraceStepEvent } from './traceSteps.ts';

type EvidenceSource = { eventIndex: number; step: number; action: string };

function fields(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

/** Link the first observed acquisition to its replay frame, without re-scoring. */
function evidenceSources(frames: FlowFrame[]) {
  const sources = new Map<string, EvidenceSource>();
  const starts = new Map<string, string>();
  const proposals = new Set<string>();
  const ambiguous = new Set<string>();
  for (const frame of frames) {
    const id = frame.payload.call_id;
    if (frame.phase !== 'choose' || typeof id !== 'string') continue;
    if (proposals.has(id)) ambiguous.add(id);
    proposals.add(id);
  }
  for (const frame of frames) {
    const id = frame.payload.call_id;
    if (frame.phase === 'execute' && frame.tool === 'submit_answer') break;
    if (typeof id !== 'string' || !id || ambiguous.has(id)) continue;
    if (frame.phase === 'execute' && frame.tool && frame.payload.name === frame.tool) {
      starts.set(id, frame.tool);
    }
    if (frame.phase !== 'return' || starts.get(id) !== frame.tool) continue;
    starts.delete(id);
    if (frame.failed) continue;
    const result = fields(fields(frame.payload.observation).result);
    const remember = (entry: unknown, action: string) => {
      const key = fields(entry).evidence_id;
      if (typeof key === 'string' && key && !sources.has(key)) {
        sources.set(key, { eventIndex: frame.eventIndex, step: frame.step, action });
      }
    };
    if (frame.tool === 'query_records' && Array.isArray(result.records)) {
      for (const item of result.records) remember(item, '查询');
    }
    if (frame.tool === 'read_document' && typeof frame.arguments?.document_id === 'string'
      && fields(result.document).document_id === frame.arguments.document_id) {
      remember(result.document, '阅读');
    }
  }
  return sources;
}

/** Summarize the saved run only. Do not infer HTTP status or a second evaluation. */
export function deliveryChecks(events: TraceStepEvent[], environment: string, strategy: unknown) {
  const frames = flowFrames(events, environment);
  const calls = frames.filter(frame => frame.phase === 'execute' && frame.transport === 'mcp');
  const returns = frames.filter(frame => frame.phase === 'return' && frame.transport === 'mcp');
  const failed = returns.find(frame => frame.failed);
  const submit = frames.find(frame => frame.phase === 'execute' && frame.tool === 'submit_answer');
  const submitted = frames.some(frame => frame.phase === 'return' && frame.tool === 'submit_answer' && !frame.failed);
  const complete = events[0]?.event_type === 'EPISODE_STARTED' && events.at(-1)?.event_type === 'EPISODE_FINISHED';
  const validated = events.filter(event => event.event_type === 'TOOL_CALL_VALIDATED');
  const rejection = validated.find(event => event.payload.error_code === 'INVALID_ARGUMENTS');
  const requestedAgain = rejection && events.slice(events.indexOf(rejection) + 1)
    .some(event => event.event_type === 'MODEL_REQUESTED');
  const validFirstTry = validated.length > 0 && validated.every(event => event.payload.arguments_valid === true);
  const recovery = strategy !== 'handwritten_recovery' ? null
    : !complete ? '已启用纠错 · 次数未确认'
    : requestedAgain ? '已启用纠错 · 触发 1 次'
    : validFirstTry ? '已启用纠错 · 触发 0 次' : '已启用纠错 · 次数未确认';
  return {
    sources: complete && submit ? evidenceSources(frames) : new Map<string, EvidenceSource>(),
    remote: calls.length ? `MCP 工具成功 ${returns.filter(frame => !frame.failed).length}/${calls.length}` : null,
    failedAt: failed?.eventIndex,
    submitAt: submit?.eventIndex,
    localSubmission: submit?.transport === 'local' && submitted,
    recovery,
  };
}

/** Only describe extra text when the archived rule and actual submission agree. */
export function deliveryFailure(termination: string, detail: string, reason: string, answer: string | null,
  events: TraceStepEvent[], failedAt?: number, saved?: EpisodeArtifact | null) {
  if (reason.startsWith('answer_mismatch:')) {
    const prefix = `answer_mismatch: got '${answer}', expected '`;
    const expected = answer && reason.startsWith(prefix) && reason.endsWith("'")
      ? reason.slice(prefix.length, -1) : '';
    if (answer && expected && answer.startsWith(expected) && /^[\s.。,:，：;；!?！？]/u.test(answer.slice(expected.length))
      && /[\p{L}\p{N}]/u.test(answer.slice(expected.length))) {
      const read = savedDocumentReads(events)?.total;
      return `${read ? '文档已读取。' : ''}提交的答案含额外说明，未通过精确匹配。规则要求仅提交「${expected}」。`;
    }
    return '提交的答案与评分规则要求不一致。';
  }
  if (reason === 'evidence_mismatch') return '提交的证据与任务要求不匹配，请核对引用的资料。';
  if (failedAt !== undefined && answer === null && termination === 'FAILED' && /tool_failed/i.test(detail || reason)) {
    return 'MCP 工具调用失败，未保存提交。请查看失败步骤的工具反馈。';
  }
  if (termination === 'SUCCESS' || detail === 'submitted') return '已保存提交，但未通过任务规则检查；具体原因见结果来源。';
  return explainFailure(detail || reason || termination, saved?.run_config.environment_version, saved);
}
