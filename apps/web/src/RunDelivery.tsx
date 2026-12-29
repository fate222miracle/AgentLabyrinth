import { explainFailure } from './traceSteps';
import type { EpisodeArtifact } from './apiContracts';
import { useMemo } from 'react';
import { ReadableFields } from './ReadableFields';
import { deliveryChecks, deliveryFailure } from './deliveryDiagnostics';
import type { TraceStepEvent } from './traceSteps';

function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

/** Saved delivery is independent of the replay cursor; a live stream never borrows its final state. */
export function RunDelivery({ saved, state, environmentVersion, termination, detail, evaluation, provider, live = false, replay = false,
  events = [], strategy, onLocate, label = '最终输出' }: {
  events?: TraceStepEvent[]; strategy?: string; onLocate?: (index: number) => void;
  saved?: EpisodeArtifact | null;
  state: Record<string, unknown>; environmentVersion: string; termination: string; detail: string;
  evaluation?: { success: boolean; reason: string; evaluator_version?: unknown }; provider?: string; live?: boolean; replay?: boolean; label?: string;
}) {
  const bfcl = environmentVersion.startsWith('bfcl-adapted');
  const gridworld = environmentVersion === 'gridworld-key-door-v1';
  const submission = record(state.submission);
  const call = record(state.proposed_call);
  const answer = typeof submission.answer === 'string' ? submission.answer : null;
  const evidence = Array.isArray(submission.evidence) ? submission.evidence.filter((id): id is string => typeof id === 'string') : [];
  const callName = typeof call.name === 'string' ? call.name : null;
  const failed = !live && (termination !== 'SUCCESS' || evaluation?.success === false);
  const checks = useMemo(() => !live && environmentVersion.startsWith('tool-lab-')
    ? deliveryChecks(events, environmentVersion, strategy) : null, [live, environmentVersion, events, strategy]);
  const failure = useMemo(() => failed ? deliveryFailure(termination, detail,
    evaluation?.reason ?? '', answer, events, checks?.failedAt, saved) : null,
  [failed, termination, detail, evaluation?.reason, answer, events, checks?.failedAt, saved]);
  const target = checks?.failedAt ?? checks?.submitAt;
  const requirement = bfcl ? '提交符合题意的函数调用与参数。'
    : gridworld ? '拾取钥匙、打开对应的门并抵达出口。'
    : ['tool-lab-m0-v1', 'tool-lab-mcp-v1'].includes(environmentVersion) ? '提交任务结论，并引用实际获取的证据。' : '以任务说明及对应评测协议为准。';
  return <section className={`run-delivery flow-bookend output ${live ? 'pending' : 'saved'} ${failed ? 'failed' : ''}`} aria-label={label} tabIndex={-1}>
    <div className="delivery-heading"><h3>{live ? '等待最终产物' : bfcl ? '函数调用提议 · 已保存' : gridworld ? '迷宫结果 · 已保存' : '最终输出 · 已保存'}</h3>
      {!live && evaluation && <span className={`delivery-verdict ${evaluation.success ? 'passed' : 'failed'}`}>评测结论：{evaluation.success ? '通过' : '未通过'}</span>}</div>
    <p className="delivery-boundary">{provider === 'fake' ? 'Fake 离线模拟 · 只验证机制，不代表模型能力' : provider === 'jdcloud' ? '京东云 · 真实模型运行' : provider === 'deepseek' ? 'DeepSeek · 真实模型运行' : provider === 'aihubmix' ? '真实模型运行 · 单次结果' : '运行来源未记录'}</p>
    {!live && replay && <p className="delivery-boundary">整次运行的最终结果；下方按选定步骤回放。</p>}
    {live ? <p className="delivery-pending">{termination === '连接中断' ? '请稍后按 Episode ID 回读最终产物' : '运行完成后显示评测结果'}</p>
      : <>
        <div className="delivery-answer">{bfcl ? callName ?? '未保存函数调用提议' : gridworld ? (failed ? '未通关' : '已抵达出口') : answer ?? '未保存已提交的答案'}</div>
        {checks && (checks.remote || checks.localSubmission || checks.recovery) && <div className="delivery-checks" aria-label="整次运行核对">
          {checks.remote && <span className={checks.failedAt !== undefined ? 'failed' : ''}>{checks.remote}</span>}
          {checks.localSubmission && <span>本地提交成功</span>}
          {checks.recovery && <span>{checks.recovery}</span>}
          {onLocate && target !== undefined && <button type="button" className="btn-text" onClick={() => onLocate(target)}>
            {checks.failedAt !== undefined ? '定位工具失败' : '定位提交'}</button>}
        </div>}
        {bfcl && callName && <div className="delivery-call-arguments"><h4>提交参数</h4><ReadableFields entries={Object.entries(record(call.arguments))} /></div>}
        {bfcl && <p className="delivery-boundary">评测函数选择与参数；未执行函数，未产生数值计算结果。</p>}
        {!bfcl && evidence.length > 0 && <div className="delivery-evidence"><h4>提交引用的证据</h4><ul>{evidence.map((id, index) => {
          const source = checks?.sources.get(id);
          const label = source && `第 ${source.step} 步 · ${source.action}返回`;
          return <li key={`${index}-${id}`}><code>{id}</code>
            {checks && (!source ? <span>来源未确认</span> : onLocate
              ? <button type="button" className="btn-text" aria-label={`定位 ${id} 的${label}`}
                  onClick={() => onLocate(source.eventIndex)}>{label}</button>
              : <span>{label}</span>)}
          </li>;
        })}</ul>
          <p>可追溯到工具返回的引用仍需满足任务规则。</p></div>}
        {!bfcl && answer !== null && evidence.length === 0 && <p className="delivery-boundary">未保存引用证据。</p>}
        {failed && !checks && <p className="delivery-failure">{termination === 'SUCCESS'
          ? (gridworld ? '未通过迷宫规则检查，具体依据见结果来源。' : '已保存提交，但未通过任务规则检查；具体原因见结果来源。')
          : explainFailure(detail || evaluation?.reason || termination, environmentVersion, saved)}</p>}
        {checks && failure && <p className="delivery-failure">{failure}</p>}
      </>}
    <details className="delivery-details"><summary>交付要求与结果来源{failed ? ' · 查看规则' : ''}</summary>
      <p>交付要求：{requirement}</p>
      <p>{live ? '当前未取得最终产物；不预测答案或评测结论。' : replay ? '这是整次运行的已保存最终交付，独立于下方回放游标；当前步骤以画布与侧栏为准。' : gridworld ? '通关与否取自本次保存的环境结果和规则判定。' : '答案、引用与规则结论来自本次已保存产物。'}</p>
      {!live && evaluation && <>
        <p>评分器版本 · {typeof evaluation.evaluator_version === 'string' && evaluation.evaluator_version.trim()
          ? evaluation.evaluator_version : '未记录'} · 仅展示原判定</p>
        <p>规则依据：{evaluation.reason}</p>
      </>}
      {!live && <p>{termination}{detail ? ` · ${detail}` : ''}</p>}
    </details>
  </section>;
}
