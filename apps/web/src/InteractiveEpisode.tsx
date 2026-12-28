import { useEffect, useRef, useState } from 'react';
import { readApi } from './apiClient';
import { interactiveExecutionSchema, type InteractiveExecution, type ModelOption } from './apiContracts';
import { savedUsage } from './historySummary';
import { explainFailure } from './traceSteps';
import './interactiveEpisode.css';

const labels = { running: '正在执行', awaiting_approval: '等待你的决定', interrupted: '需要继续核对', completed: '运行已结束' };
const decisions = { pending: '尚未决定', approved: '已批准', rejected: '已拒绝', expired: '已过期' };
const stages: Record<string, string> = { EPISODE_STARTED: '接收任务', EPISODE_RESUMED: '读取安全点',
  OBSERVATION_CREATED: '读取任务说明', MODEL_REQUESTED: '请求模型', MODEL_RESPONDED: '模型返回',
  TOOL_SUCCEEDED: '工具返回', APPROVAL_PREPARED: '保存冻结动作',
  APPROVAL_REQUESTED: '核对审批状态', APPROVAL_RESOLVED: '记录实际决定', EPISODE_FINISHED: '运行结束' };

export function InteractiveEpisode({ episodeId, models, onLocation, onCompleted, onChooseTask }: {
  episodeId: string | null; models: ModelOption[]; onLocation: (id: string | null) => void;
  onCompleted: (id: string) => void; onChooseTask: () => void;
}) {
  const [view, setView] = useState<InteractiveExecution | null>(null);
  const [selectedModel, setSelectedModel] = useState('fake');
  const modelAvailable = selectedModel === 'fake' || models.some(model => model.id === selectedModel);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const requestVersion = useRef(0);
  const heading = useRef<HTMLHeadingElement>(null);
  const completed = useRef<string | null>(null);
  const completeCallback = useRef(onCompleted);
  completeCallback.current = onCompleted;

  useEffect(() => {
    const version = ++requestVersion.current;
    setView(null); setError(null); setBusy(false);
    if (!episodeId) return;
    const controller = new AbortController();
    let timer = 0;
    async function read() {
      try {
        const next = await readApi(await fetch(`/api/v1/episodes/${encodeURIComponent(episodeId!)}/execution`,
          { signal: controller.signal }), interactiveExecutionSchema);
        if (controller.signal.aborted || version !== requestVersion.current) return;
        if (next.episode_id !== episodeId) throw new Error('返回的运行 ID 不一致。');
        setView(next); setError(null);
        if (next.status === 'running') timer = window.setTimeout(read, 700);
        if (next.status === 'completed' && completed.current !== next.episode_id) {
          completed.current = next.episode_id; completeCallback.current(next.episode_id);
        }
      } catch (error) {
        if (!controller.signal.aborted) setError(error instanceof Error ? error.message : '读取失败，请重新读取。');
      }
    }
    void read();
    return () => { controller.abort(); window.clearTimeout(timer); };
  }, [episodeId, refresh]);

  async function write(operation: 'start' | 'continue' | 'approve' | 'reject') {
    if (busy || (operation === 'start' && !modelAvailable)) return;
    const version = ++requestVersion.current;
    setBusy(true); setError(null);
    const proposal = view?.approval;
    const provider = models.find(model => model.id === selectedModel)?.provider;
    const path = operation === 'start' ? '/api/v1/episodes/interactive'
      : `/api/v1/episodes/${encodeURIComponent(episodeId!)}/${operation === 'continue' ? 'continue' : 'approval'}`;
    const body = operation === 'start' ? selectedModel === 'fake'
      ? { task_id: 'order-note-approval-001', provider: 'fake', model: 'fake' }
      : { schema_version: '1.1', task_id: 'order-note-approval-001', provider, model: selectedModel }
      : operation === 'continue' ? {} : { approval_id: proposal?.approval_id,
          arguments_sha256: proposal?.arguments_sha256, decision: operation };
    try {
      const next = await readApi(await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body) }), interactiveExecutionSchema);
      if (version !== requestVersion.current) return;
      setView(next);
      if (operation === 'start') { try { localStorage.setItem('al_last_interactive', next.episode_id); } catch { /* link remains usable */ } onLocation(next.episode_id); }
      else setRefresh(value => value + 1);
      requestAnimationFrame(() => heading.current?.focus({ preventScroll: true }));
    } catch (error) {
      if (version === requestVersion.current) setError(`${error instanceof Error ? error.message : '请求未能确认。'} 请先重新读取本次运行，不要重新创建。`);
    } finally { if (version === requestVersion.current) setBusy(false); }
  }

  const proposal = view?.approval;
  const usage = view?.artifact ? savedUsage(view.artifact) : null;
  const displayedModel = episodeId ? view?.model ?? 'fake' : selectedModel;
  let previous: string | null = null;
  try { previous = localStorage.getItem('al_last_interactive'); } catch { /* storage may be unavailable */ }
  return <section className="interactive-episode" aria-label="订单备注审批运行">
    <div className="card interactive-launch">
      <div><span className="badge badge-amber">模拟业务 · 人工审批</span>
        <h2 ref={heading} tabIndex={-1}>核对订单并申请备注</h2>
        <p>Agent 先读取订单，再提出备注。由你决定是否允许写入，随后继续同一次运行。</p>
        {episodeId ? view && <p>运行模型 · {models.find(model => model.id === view.model)?.name ?? view.model ?? 'Fake · 离线演示'}</p> : <>
          <label className="form-label" htmlFor="interactive-model">运行模型</label>
          <select id="interactive-model" className="form-select" value={selectedModel} disabled={busy || (modelAvailable && models.length === 0)} onChange={event => setSelectedModel(event.target.value)}>
            <option value="fake">Fake · 确定性离线演示</option>
            {!modelAvailable && <option value={selectedModel} disabled>{selectedModel} · 当前不可用</option>}
            {models.map(model => <option key={model.id} value={model.id}>{model.name}</option>)}
          </select>
          {!modelAvailable ? <p className="metric-sub">请选择当前可用的模型。</p>
            : selectedModel !== 'fake' && <p className="metric-sub">点击开始后发起真实模型请求。</p>}
        </>}
        <p className="metric-sub">最多 6 轮 · 16,000 Token · 单次输出 {displayedModel === 'fake' ? '800' : '2,048'} Token · 执行 120 秒 · 审批有效期 5 分钟。等待期间暂停执行计时。</p>
      </div>
      <div className="interactive-actions"><button className="btn-secondary" onClick={onChooseTask}>选择其他任务</button>
        {!episodeId && <button className="btn-primary" disabled={busy || !modelAvailable} onClick={() => void write('start')}>开始运行 Episode</button>}
        {episodeId && <button className="btn-secondary" disabled={busy || view?.status === 'running'} onClick={() => { onLocation(null); }}>新建一次运行</button>}
      </div>
    </div>
    {!episodeId && previous && <p><a href={`/workbench?mode=single&interactive_id=${encodeURIComponent(previous)}`} onClick={event => { event.preventDefault(); onLocation(previous); }}>回查上一次审批运行</a></p>}
    {episodeId && <div className="persistence-bar"><span>本次运行 <code>{episodeId}</code></span>
      <button className="btn-text" disabled={busy} onClick={() => setRefresh(value => value + 1)}>重新读取</button>
      <a href={`/workbench?mode=single&interactive_id=${encodeURIComponent(episodeId)}`}>本次运行链接</a></div>}
    {error && <p role="alert" className="error-message">{error}</p>}
    {episodeId && !view && !error && <p role="status">正在读取保存的运行状态…</p>}
    {view && <div className="card interactive-state">
      <h3 aria-live="polite">{labels[view.status]}</h3>
      <p className="metric-sub">已保存执行耗时 {(view.elapsed_ms / 1000).toFixed(2)} 秒；等待审批不增加模型调用或 Token。可以离开页面，使用本次运行链接返回。</p>
      {proposal && <div className="interactive-proposal">
        <dl><dt>模拟订单</dt><dd>{proposal.order_id}</dd><dt>申请写入的备注</dt><dd>{proposal.note}</dd>
          <dt>审批状态</dt><dd>{decisions[proposal.status]}</dd><dt>截止时间</dt><dd>{new Date(proposal.expires_at).toLocaleString()}</dd>
          <dt>实际写入</dt><dd>{proposal.written_note ?? '尚未写入'}</dd></dl>
        {view.status === 'awaiting_approval' && proposal.status === 'pending' && <div className="interactive-actions">
          <button className="btn-primary" disabled={busy} onClick={() => void write('approve')}>批准并继续</button>
          <button className="btn-secondary" disabled={busy} onClick={() => void write('reject')}>拒绝并结束</button></div>}
      </div>}
      {view.status === 'interrupted' && (view.can_continue === false
        ? <p>模型请求阶段中断，已保留执行记录。需要再次尝试时，请新建一次运行。</p>
        : <><p>本次运行已保留安全点。可以核对保存的状态并继续。</p>
          <button className="btn-primary" disabled={busy} onClick={() => void write('continue')}>核对并继续本次运行</button></>)}
      {busy && <p role="status">正在确认本次操作，请稍候…</p>}
      {view.artifact && <div className="interactive-result"><h3>{view.artifact.evaluation.success ? '备注已批准并写入' : '本次运行未完成写入目标'}</h3>
        <p>{view.artifact.episode.detail === 'approval_rejected' ? '你拒绝了提议，没有写入备注。' : view.artifact.episode.detail === 'approval_expired' ? '审批已过期，没有写入备注。' : view.artifact.evaluation.success ? '已核对实际备注及唯一审批审计。' : explainFailure(view.artifact.episode.detail, view.artifact.run_config.environment_version, view.artifact)}</p>
        <p>{view.artifact.episode.model_call_count} 次模型调用 · {view.artifact.episode.tool_call_count} 次工具调用 · {displayedModel === 'fake'
          ? (usage?.reportedTotal ?? '未知') + ' 模拟 Token'
          : (usage?.complete ? 'Token ' : '已报告 Token ') + (usage?.reportedTotal ?? '未知')}</p></div>}
      <details open><summary>本次执行过程 · {view.events.length} 条已保存事件</summary>
        <ol className="interactive-timeline">{view.events.filter(event => stages[event.event_type]).map(event => <li key={event.event_id}>
          <span>第 {event.step_index} 轮</span><strong>{stages[event.event_type]}</strong>
          {event.event_type === 'TOOL_SUCCEEDED' && <small>{String(event.payload.call_id ?? '')}</small>}
        </li>)}</ol>
      </details>
      {proposal?.audit && <details><summary>审批审计与绑定</summary><pre>{JSON.stringify({ approval_id: proposal.approval_id, arguments_sha256: proposal.arguments_sha256, ...proposal.audit }, null, 2)}</pre></details>}
    </div>}
  </section>;
}
