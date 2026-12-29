import { lazy, Suspense, useCallback, useEffect, useId, useMemo, useState } from 'react';
import * as z from 'zod/mini';
import { readApi } from './apiClient';
import { requireIdentity } from './apiContracts';
import './cooperativeComparison.css';

const Warehouse = lazy(() => import('./ColdChainWarehouse'));
const url = '/api/v1/cooperative-comparisons';
const count = z.int().check(z.nonnegative());
const armSchema = z.object({
  run_id: z.uuid(), started: z.boolean(), turn_count: count, duration_ms: count,
  success: z.optional(z.boolean()), termination: z.optional(z.string()), detail: z.optional(z.string()),
  model_calls: count, tool_proposals: count, messages_delivered: count, illegal_actions: count,
  reported_input_tokens: z.nullable(count), reported_output_tokens: z.nullable(count),
  usage_complete: z.boolean(), usage_simulated: z.boolean(),
});
const comparisonSchema = z.object({
  schema_version: z.literal('1.0'), comparison_id: z.uuid(), created_at: z.iso.datetime(),
  team_only: z.optional(z.boolean()), pending_round: z.optional(z.nullable(count)),
  revision: count, resumed: z.boolean(), status: z.enum(['waiting', 'running', 'interrupted', 'completed']),
  task_id: z.enum(['cold-chain-handoff-001-v1', 'cold-chain-substitution-001-v1']), seed: count,
  model: z.object({ provider: z.enum(['fake', 'deepseek']), model: z.string(), max_tokens: count }),
  budget: z.object({ max_steps: count, max_tool_calls: count, max_execution_time_ms: count }),
  total_token_budget: count,
  single: armSchema, team: armSchema, team_minus_single: z.nullable(z.record(z.string(), z.nullable(z.int()))),
});
const listSchema = z.object({ schema_version: z.literal('1.0'), items: z.array(comparisonSchema), skipped_count: count });
const taskNames = {
  'cold-chain-handoff-001-v1': '冷链交接',
  'cold-chain-substitution-001-v1': '替代批次协商',
};
const modeLabels = { single: '单 Agent', team: '双 Agent' };
const viewLabels = { observer: '观察者', single: '单 Agent', coordinator: '协调员', specialist: '执行员' };
type Mode = keyof typeof modeLabels;
type View = keyof typeof viewLabels;
const actions: Record<string, string> = {
  read_dispatch: '读取订单',
  read_inventory: '核对库存',
  send_dispatch_brief: '发送简报',
  propose_substitution: '提出替代',
  approve_substitution: '批准替代',
  handoff: '交接出库',
};
const deliveryBannerLabels: Record<string, string> = {
  brief: '协调员 → 执行员 · 简报已送达',
  proposal: '执行员 → 协调员 · 替代提案已送达',
  approval: '协调员 → 执行员 · 替代批准已送达',
};
const deliveryRoleLabels: Record<string, string> = {
  brief: '收到简报',
  proposal: '收到替代提案',
  approval: '收到替代批准',
};
const observerTurn = z.object({
  round: count,
  actor: z.enum(['single', 'coordinator', 'specialist']),
  proposal: z.nullable(z.object({ name: z.string() })),
  error: z.nullable(z.string()),
  feedback: z.nullable(z.object({
    error: z.nullable(z.string()),
    content: z.object({
      dispatch: z.optional(z.object({ sku: z.string(), quantity: count, dock_id: z.string(), minimum_hours: count })),
      lots: z.optional(z.array(z.object({ lot_id: z.string(), on_hand: count, remaining_hours: count }))),
    }),
    delivery: z.nullable(z.object({
      delivery_id: z.string(),
      kind: z.optional(z.enum(['brief', 'proposal', 'approval'])),
    })),
    committed: z.nullable(z.object({ lot_id: z.string(), dock_id: z.string(), quantity: count })),
    stock_after: z.nullable(z.record(z.string(), count)),
  })),
});
const roleTurn = z.object({
  round: count,
  messages: z.array(z.object({
    role: z.string(),
    content: z.unknown(),
    tool_calls: z.nullable(z.array(z.object({ name: z.string() }))),
  })),
});
const replaySchema = z.discriminatedUnion('view', [
  z.object({ run_id: z.uuid(), through_turn: count, view: z.literal('observer'), turns: z.array(observerTurn) }),
  z.object({ run_id: z.uuid(), through_turn: count, view: z.enum(['single', 'coordinator', 'specialist']), turns: z.array(roleTurn) }),
]);
type Comparison = z.infer<typeof comparisonSchema>;
type Arm = z.infer<typeof armSchema>;
type Replay = z.infer<typeof replaySchema>;
const statuses = { waiting: '等待执行', running: '运行中', interrupted: '待继续', completed: '已结束' };
const metrics = {
  model_calls: '模型回合', tool_proposals: '动作提议', messages_delivered: '已送达消息', illegal_actions: '非法动作',
  reported_input_tokens: '已报告输入 Token', reported_output_tokens: '已报告输出 Token', duration_ms: '有效耗时',
} as const;
const metricKeys = Object.keys(metrics) as (keyof typeof metrics)[];
const format = (key: keyof typeof metrics, value: number | null | undefined, delta = false) =>
  value == null ? '—' : (delta && value > 0 ? '+' : '') + (key === 'duration_ms' ? (value / 1000).toFixed(3) + ' 秒' : value.toLocaleString());
const errorText = (error: unknown) => error instanceof Error ? error.message : '协作实验请求失败。';
const getSelection = () => new URLSearchParams(window.location.search).get('comparison_id') ?? '';

function armResult(arm: Arm) {
  if (arm.success === true) return '通过';
  if (arm.success === false) return [arm.termination, arm.detail].filter(Boolean).join(' · ');
  return arm.started ? '已保存 ' + arm.turn_count + ' 回合' : '等待执行';
}

function summarizeRoleContent(content: unknown): string | null {
  if (!content || typeof content !== 'object' || Array.isArray(content)) return null;
  const record = content as Record<string, unknown>;
  if (typeof record.error_code === 'string') return `错误码 ${record.error_code}`;
  if ('delivery_sequence' in record) {
    const seq = String(record.delivery_sequence ?? '');
    if (record.message_kind === 'proposal' && typeof record.lot_id === 'string') {
      return `消息 #${seq} · 候选批次 ${record.lot_id}`;
    }
    if (record.message_kind === 'approval' && typeof record.lot_id === 'string') {
      return `消息 #${seq} · 已批准批次 ${record.lot_id}（${String(record.quantity ?? '')} 件）`;
    }
    const dispatch = record.dispatch as Record<string, unknown> | undefined;
    if (dispatch && typeof dispatch.sku === 'string') {
      return `消息 #${seq} · ${dispatch.sku} 需 ${String(dispatch.quantity ?? '')} 件 · 交接点 ${String(dispatch.dock_id ?? '')}`;
    }
    return `消息 #${seq}`;
  }
  const handoff = record.handoff as Record<string, unknown> | undefined;
  if (handoff && typeof handoff.lot_id === 'string') {
    return `已完成交接 · ${handoff.lot_id}（${String(handoff.quantity ?? '')} 件 → ${String(handoff.dock_id ?? '')}）`;
  }
  if (Array.isArray(record.lots)) {
    return `已盘点 ${record.lots.length} 个库存批次`;
  }
  const dispatch = record.dispatch as Record<string, unknown> | undefined;
  if (dispatch && typeof dispatch.sku === 'string') {
    return `已读取订单 · ${dispatch.sku} 需 ${String(dispatch.quantity ?? '')} 件（至少 ${String(dispatch.minimum_hours ?? '')} 小时）`;
  }
  return null;
}

function ColdChainScene({ turns, task, team, preview = false, motion = false, paused = false }: {
  turns: z.infer<typeof observerTurn>[]; task: keyof typeof taskNames; team: boolean; preview?: boolean; motion?: boolean; paused?: boolean;
}) {
  const [dimension, setDimension] = useState<'3d' | '2d'>('3d');
  const [failed, setFailed] = useState(false);
  const fallback = useCallback(() => { setFailed(true); setDimension('2d'); }, []);
  const current = turns.at(-1);
  const dispatch = turns.find(turn => turn.feedback?.content.dispatch)?.feedback?.content.dispatch;
  const lots = turns.find(turn => turn.feedback?.content.lots)?.feedback?.content.lots ?? [];
  const deliveries = turns
    .map(turn => turn.feedback?.delivery)
    .filter((item): item is NonNullable<typeof item> => Boolean(item));
  const final = turns.find(turn => turn.feedback?.committed)?.feedback;
  const action = current?.proposal?.name ?? '';
  const anchors: Record<string, number> = {
    read_dispatch: 0,
    send_dispatch_brief: 0,
    approve_substitution: 0,
    read_inventory: 1,
    propose_substitution: 1,
    handoff: 2,
  };
  const positions = new Map<keyof typeof viewLabels, number>();
  const lastAction = new Map<string, string>();
  for (const turn of turns) {
    const name = turn.proposal?.name;
    if (name && name in anchors && turn.feedback && !turn.feedback.error) {
      positions.set(turn.actor, anchors[name]);
      lastAction.set(turn.actor, name);
    }
  }
  const delivery = current?.feedback?.delivery;
  const error = current?.error ?? current?.feedback?.error;
  const focusId = final?.committed?.lot_id ?? (task === 'cold-chain-handoff-001-v1' ? 'LOT-B' : 'LOT-C');
  const lot = lots.find(lot => lot.lot_id === focusId);
  const frame = {
    shelf: final?.stock_after?.[focusId] ?? lot?.on_hand ?? 0,
    dock: final?.committed?.quantity ?? 0,
    team, actor: current?.actor, round: current?.round ?? 0, motion, paused,
    worker: lastAction.get(team ? 'specialist' : 'single') ?? '',
    office: lastAction.get('coordinator') ?? '',
    action: error ? '' : action,
    signal: delivery ? delivery.kind ?? 'brief' as const : undefined,
  };
  const caption = preview ? '仓库预览 · 左侧订单台，中间冷藏货架，右侧交接月台'
    : [lot ? `展示货架 ${focusId} × ${frame.shelf}` : '货架待盘点', final?.committed
      ? `${final.committed.dock_id} 月台 × ${frame.dock}` : '尚无确认交接',
      current && [viewLabels[current.actor], actions[action] ?? action, error].filter(Boolean).join(' · ')].filter(Boolean).join(' ｜ ');
  return <>
    <ChoiceGroup<'3d' | '2d'> label="场景视图" options={['3d', '2d']} labels={{ '3d': '三维仓库', '2d': '二维示意' }}
      value={dimension} onChange={next => { setFailed(false); setDimension(next); }} />
    {failed && <p role="status">三维仓库暂时无法显示，已切换到二维示意。</p>}
    {dimension === '3d' && <Suspense fallback={<p role="status">正在载入三维仓库…</p>}>
      <Warehouse frame={frame} caption={caption} onFailure={fallback} />
    </Suspense>}
    <div className="cold-chain-scene" aria-label="冷链交接数据">
      <div className="cold-chain-zones">
        <section><h4>订单台</h4>{dispatch
          ? <p>{dispatch.sku} · {dispatch.quantity} 件 · 剩余效期至少 {dispatch.minimum_hours} 小时</p>
          : <p>等待读取</p>}</section>
        <section><h4>库存区</h4>{lots.length ? <ul>{lots.map(lot =>
          <li key={lot.lot_id}>{lot.lot_id} · {final?.stock_after?.[lot.lot_id] ?? lot.on_hand} 件 · 剩余 {lot.remaining_hours} 小时</li>,
        )}</ul> : <p>等待盘点</p>}</section>
        <section><h4>交接点 {dispatch?.dock_id}</h4>{final?.committed
          ? <p>已交接 {final.committed.lot_id} · {final.committed.quantity} 件</p> : <p>等待交接</p>}</section>
      </div>
      {dimension === '2d' && <div className="cold-chain-lane">{[...positions].map(([role, station]) => <span key={role}
        className={`cold-chain-agent cold-chain-agent--${role}`}
        style={{ transform: 'translateX(' + station * 100 + '%)' }}>
        <span className="cold-chain-agent-pill">{viewLabels[role]}</span>
      </span>)}
        {delivery && <span key={delivery.delivery_id} aria-hidden="true"
          className={'cold-chain-signal ' + (delivery.kind === 'proposal' ? 'to-order' : 'to-stock')} />}
      </div>}
      {deliveries.map(item => {
        const kind = item.kind ?? 'brief';
        return <p key={item.delivery_id} className={`cold-chain-delivery cold-chain-delivery--${kind}`}>
          {deliveryBannerLabels[kind] ?? deliveryBannerLabels.brief}
        </p>;
      })}
    </div>
    {!preview && <p>{current ? [viewLabels[current.actor], actions[action] ?? action, error].filter(Boolean).join(' · ') : '第 0 轮 · 等待执行'}</p>}
    {turns.length > 0 && <ol className="cold-chain-turns">{turns.map(turn =>
      <li key={turn.round}>第 {turn.round} 轮 · {viewLabels[turn.actor]} · {actions[turn.proposal?.name ?? ''] ?? turn.error ?? '模型返回'}</li>,
    )}</ol>}
  </>;
}

function ChoiceGroup<T extends string>({ label, options, value, labels, onChange }: {
  label: string; options: readonly T[]; value: T; labels: Record<T, string>; onChange: (next: T) => void;
}) {
  const name = useId();
  return <fieldset className="cold-choice">
    <legend>{label}</legend>
    <div>{options.map(option => <label key={option}>
      <input type="radio" name={name} checked={option === value} onChange={() => onChange(option)} />
      <span>{labels[option]}</span>
    </label>)}</div>
  </fieldset>;
}

function CooperativeReplay({ id, arms, teamOnly, task }: { task: keyof typeof taskNames; id: string; arms: Record<Mode, Arm>; teamOnly?: boolean }) {
  const [mode, setMode] = useState<Mode>('team');
  const [view, setView] = useState<View>('observer');
  const [playing, setPlaying] = useState(false);
  const [paused, setPaused] = useState(false);
  const [stepMotion, setStepMotion] = useState(false);
  const [cursor, setCursor] = useState<number | null>(null);
  const [replay, setReplay] = useState<Replay | null>(null);
  const [error, setError] = useState('');
  const max = arms[mode].turn_count;
  const turn = cursor ?? max;
  const runId = arms[mode].run_id;
  // A saved observer prefix already contains every earlier public turn.
  const selected = useMemo(() => {
    if (!replay || replay.run_id !== runId || replay.view !== view) return null;
    if (replay.through_turn === turn) return replay;
    if (replay.view === 'observer' && replay.through_turn > turn) {
      return { ...replay, through_turn: turn, turns: replay.turns.filter(entry => entry.round <= turn) };
    }
    return null;
  }, [replay, runId, view, turn]);
  useEffect(() => {
    setError('');
    if (selected) return;
    const request = new AbortController();
    fetch(url + '/' + encodeURIComponent(id) + '/runs/' + mode + '?view=' + view + '&through_turn=' + turn,
      { signal: request.signal })
      .then(response => readApi(response, replaySchema))
      .then(data => {
        requireIdentity(data.run_id, runId);
        if (data.view !== view || data.through_turn !== turn) throw new Error('回放视角或位置与请求不符。');
        if (!request.signal.aborted) setReplay(data);
      }).catch(error => { if (!request.signal.aborted) setError(errorText(error)); });
    return () => request.abort();
  }, [id, mode, view, turn, runId, selected]);
  const observer = selected?.view === 'observer' ? selected :
    view === 'observer' && replay?.view === view && replay.run_id === runId && replay.through_turn < turn ? replay : null;
  const handoff = selected?.view === 'observer' && Boolean(selected.turns.at(-1)?.feedback?.committed);
  useEffect(() => {
    if (!playing || !selected || error) return;
    const timer = window.setTimeout(() => {
      if (turn >= max) setPlaying(false);
      else setCursor(turn + 1);
    }, handoff ? 4200 : 1650);
    return () => window.clearTimeout(timer);
  }, [playing, selected, error, turn, max, handoff]);
  function jump(next: number, animate = false) { setPlaying(false); setPaused(false); setStepMotion(animate); setCursor(next); }
  return <section className="story-stage" aria-label="协作回放">
    <h2>逐回合回放</h2>
    <div className="cold-chain-controls">
      {!teamOnly && <ChoiceGroup<Mode> label="回放组别" options={['single', 'team']} labels={modeLabels} value={mode}
        onChange={next => { setPlaying(false); setPaused(false); setStepMotion(false); setMode(next); setCursor(null); setView('observer'); }} />}
      <ChoiceGroup<View> label="回放视角" options={mode === 'single' ? ['observer', 'single'] : ['observer', 'coordinator', 'specialist']}
        labels={viewLabels} value={view} onChange={next => { setPlaying(false); setPaused(false); setStepMotion(false); setView(next); }} />
      <div className="cold-chain-step-group" role="group" aria-label="回合步进控制">
        <label className="cold-chain-range-label">回合 {turn} / {max} <input type="range" min={0} max={max} value={turn} disabled={max === 0}
          onChange={event => jump(Number(event.target.value))} /></label>
        <div className="cold-chain-step-buttons">
          <button className="btn-secondary" disabled={turn === 0} onClick={() => jump(turn - 1)}>上一回合</button>
          <button className="btn-secondary" disabled={turn === max} onClick={() => jump(turn + 1, true)}>下一回合</button>
          <button className="btn-secondary" disabled={max === 0 || Boolean(error)} onClick={() => {
            if (!playing && !paused && turn === max) setCursor(0);
            setPaused(playing); setStepMotion(true);
            setPlaying(!playing);
          }}>{playing ? '暂停播放' : '播放回合'}</button>
        </div>
      </div>
    </div>

    {observer && !error && <ColdChainScene key={runId} turns={observer.turns} task={task} team={mode === 'team'}
      motion={playing || stepMotion} paused={paused} />}
    {error ? <p role="alert">{error}</p> : !selected ? <p role="status">正在读取已保存回合…</p> : selected.view === 'observer'
      ? null
      : selected.turns.length ? <ol className="cold-chain-turns">{selected.turns.map(entry =>
        <li key={entry.round}><details open><summary>第 {entry.round} 轮</summary>
          {entry.messages.map((message, index) => {
            const isDelivery = message.role === 'user' && typeof message.content === 'object' && message.content !== null
              && 'delivery_sequence' in message.content;
            const deliveryKind = isDelivery && typeof (message.content as Record<string, unknown>).message_kind === 'string'
              ? String((message.content as Record<string, unknown>).message_kind)
              : 'brief';
            const summaryLine = summarizeRoleContent(message.content);
            return <div key={index} className="cold-chain-role-entry">
              {message.tool_calls?.map((call, callIndex) => <p key={callIndex} className="cold-chain-role-action">{actions[call.name] ?? call.name}</p>)}
              {isDelivery && <p className="cold-chain-role-delivery">{deliveryRoleLabels[deliveryKind] ?? deliveryRoleLabels.brief}</p>}
              {summaryLine && <p className="cold-chain-role-summary">{summaryLine}</p>}
              {message.content != null && <details className="cold-chain-raw-details">
                <summary>查看原始载荷</summary>
                <pre>{typeof message.content === 'string' ? message.content : JSON.stringify(message.content, null, 2)}</pre>
              </details>}
            </div>;
          })}
        </details></li>,
      )}</ol> : <p>该角色在当前回合前还没有收到信息。</p>}
    <details className="cold-run-id"><summary>运行 ID</summary><code>{runId}</code></details>
  </section>;
}

export function CooperativeComparison({ deepseekModel }: { deepseekModel?: string }) {
  const [task, setTask] = useState<keyof typeof taskNames>('cold-chain-handoff-001-v1');
  const [provider, setProvider] = useState<'fake' | 'deepseek'>('fake');
  const [items, setItems] = useState<Comparison[]>([]);
  const [id, setId] = useState(getSelection);
  const [current, setCurrent] = useState<Comparison | null>(null);
  const [skipped, setSkipped] = useState(0);
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState('');
  const [error, setError] = useState('');

  useEffect(() => {
    const request = new AbortController();
    const onBack = () => setId(getSelection());
    window.addEventListener('popstate', onBack);
    fetch(url, { signal: request.signal })
      .then(response => readApi(response, listSchema))
      .then(data => { if (!request.signal.aborted) { setItems(data.items); setSkipped(data.skipped_count); } })
      .catch(error => { if (!request.signal.aborted) setListError(errorText(error)); })
      .finally(() => { if (!request.signal.aborted) setLoading(false); });
    return () => { request.abort(); window.removeEventListener('popstate', onBack); };
  }, []);

  useEffect(() => {
    if (!id) return;
    const request = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    const poll = () => {
      fetch(url + '/' + encodeURIComponent(id), { signal: request.signal })
        .then(response => readApi(response, comparisonSchema))
        .then(data => {
          requireIdentity(data.comparison_id, id);
          if (request.signal.aborted) return;
          setCurrent(data);
          setItems(previous => previous.map(item => item.comparison_id === id ? data : item));
          setError('');
          if (data.status === 'running') timer = setTimeout(poll, 450);
        }).catch(error => { if (!request.signal.aborted) setError(errorText(error)); });
    };
    poll();
    return () => { request.abort(); clearTimeout(timer); };
  }, [id, busy]);

  const select = (next: string) => {
    const location = new URL(window.location.href);
    if (next) location.searchParams.set('comparison_id', next);
    else location.searchParams.delete('comparison_id');
    window.history.pushState({}, '', location);
    setError('');
    setId(next);
  };
  async function execute(resume: boolean) {
    setBusy(true); setError('');
    try {
      const data = await readApi(await fetch(resume ? url + '/' + encodeURIComponent(id) + '/resume' : url, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(resume ? {} : { schema_version: provider === 'deepseek' ? '1.1' : '1.0', task_id: task, provider }),
      }), comparisonSchema);
      if (resume) requireIdentity(data.comparison_id, id);
      setCurrent(data);
      setItems(previous => [data, ...previous.filter(item => item.comparison_id !== data.comparison_id)].filter((item, index) => index < 20 || (item.model.provider === 'deepseek' && !item.team_only)));
      if (!resume) select(data.comparison_id);
    } catch (error) { setError(errorText(error)); }
    finally { setBusy(false); }
  }

  const selected = current?.comparison_id === id ? current : null;
  const setup = <div className="cold-setup">
    <ChoiceGroup<keyof typeof taskNames> label="协作关卡" options={['cold-chain-handoff-001-v1', 'cold-chain-substitution-001-v1']}
      labels={taskNames} value={task} onChange={setTask} />
    <ChoiceGroup<'fake' | 'deepseek'> label="运行方式" options={['fake', 'deepseek']}
      labels={{ fake: '离线对照', deepseek: 'DeepSeek 双 Agent' }} value={provider} onChange={setProvider} />
    <button className="btn-primary" disabled={busy || loading || Boolean(listError) || selected?.status === 'running'}
      onClick={() => void execute(false)}>{provider === 'deepseek' ? '开始 DeepSeek 双 Agent 运行' : '开始冷链对照'}</button>
    <p className="metric-sub">{provider === 'deepseek'
      ? `协调员和执行员都调用 ${deepseekModel ?? 'DeepSeek Flash'}，共享最多 12 次请求、12,000 Token 和 180 秒。点击开始会产生真实 API 用量。`
      : '用离线 Fake 在同一订单上分别运行单 Agent 和双 Agent。'}</p>
  </div>;
  return <div className="cold-workspace">
    <section className="story-stage cold-session">
      <div className="cold-session-heading">
        <div><h2>{selected ? taskNames[selected.task_id] : '冷链协作'}</h2>
          {selected && <p className="metric-sub">{selected.team_only ? `协调员与执行员 · ${selected.model.model}` : selected.model.provider === 'deepseek' ? 'DeepSeek 真实运行 · 已报告用量 · 只读回放' : '离线 Fake · 模拟用量'}</p>}
        </div>
        {id && <details key={id} className="cold-new"><summary>新建运行</summary>{setup}</details>}
      </div>
      {!id && setup}
      <div className="cold-history">
      {items.filter(item => item.model.provider === 'deepseek' && !item.team_only && item.comparison_id !== id).map(item =>
        <button key={item.comparison_id} className="btn-secondary" onClick={() => select(item.comparison_id)}>
          查看 DeepSeek 真实协商回放
        </button>)}
      {listError && <p role="alert">{listError}</p>}
      {skipped > 0 && <p role="status">有 {skipped} 条实验记录无法读取。</p>}
      <div className="cold-chain-controls">
        <label>最近保存的实验 <select value={id} onChange={event => select(event.target.value)} disabled={busy}>
          <option value="">{loading ? '正在读取…' : '选择实验'}</option>
          {id && !items.some(item => item.comparison_id === id) && <option value={id}>{id}</option>}
          {items.map(item => <option key={item.comparison_id} value={item.comparison_id} title={item.comparison_id}>
            {taskNames[item.task_id]} · {item.model.provider === 'deepseek' ? 'DeepSeek' : 'Fake'} · {new Date(item.created_at).toLocaleString('zh-CN', { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })}
          </option>)}
        </select></label>
        {selected && !selected.team_only && (selected.status === 'interrupted' || selected.status === 'waiting') &&
          <button className="btn-secondary" disabled={busy} onClick={() => void execute(true)}>继续已保存实验</button>}
      </div>
      </div>
      {error && <p role="alert">{error}</p>}
      {id && !selected && !error && <p role="status">正在读取已保存实验…</p>}
      {selected && <p role="status">{selected.team_only && selected.status === 'interrupted' ? '已中断' : statuses[selected.status]} · 保存版本 {selected.revision}
        {selected.team_only && selected.pending_round != null && ` · 第 ${selected.pending_round} 回合等待确认，用量待核对`}
        {selected.team_only && selected.status === 'interrupted' && ' · 已保存确认回合，可只读回放'}
        {selected.resumed && ' · 已从保存回合继续（中断时未保存的耗时可能未计入）'}
      </p>}
    </section>
    {!id && <section className="story-stage" aria-label="冷链仓库预览"><ColdChainScene turns={[]} task={task} team preview /></section>}
    {selected && <>
      <CooperativeReplay key={id} id={id} arms={selected} task={selected.task_id} teamOnly={selected.team_only} />
      {selected.team_only ? <section className="story-stage" aria-label="双 Agent 运行结果">
        <h2>双 Agent 运行结果</h2>
        <p>{armResult(selected.team)} · 已确认 {selected.team.turn_count} 回合 · 消息送达 {selected.team.messages_delivered} 次</p>
        <p>已报告输入 {format('reported_input_tokens', selected.team.reported_input_tokens)} Token · 输出 {format('reported_output_tokens', selected.team.reported_output_tokens)} Token
          {(!selected.team.usage_complete || !selected.team.turn_count) && ' · 用量待核对'}</p>
      </section> : <section className="story-stage" aria-label="冷链对照结果">
        <h2>对照结果</h2>
        <details className="cold-run-id"><summary>运行参数与实验 ID</summary><p className="metric-sub">{selected.task_id} · {selected.model.model} · Seed {selected.seed} · 每组最多 {selected.budget.max_steps} 回合、
          {selected.budget.max_tool_calls} 次动作提议、{selected.total_token_budget.toLocaleString()} Token、
          单次输出 {selected.model.max_tokens} Token、有效时间 {selected.budget.max_execution_time_ms / 1000} 秒</p>
        <p className="metric-sub">实验 ID <code>{selected.comparison_id}</code></p></details>
        <div className="cold-chain-table" tabIndex={0} role="region" aria-label="对照指标表">
          <table>
            <thead><tr>
              <th scope="col">指标</th>
              <th scope="col" className="num-col">单 Agent</th>
              <th scope="col" className="num-col">双 Agent</th>
              <th scope="col" className="num-col">双 Agent − 单 Agent</th>
            </tr></thead>
            <tbody>
              <tr>
                <th scope="row">任务结果</th>
                <td className={`num-col ${selected.single.success === true ? 'cell-status-pass' : selected.single.success === false ? 'cell-status-fail' : ''}`}>{armResult(selected.single)}</td>
                <td className={`num-col ${selected.team.success === true ? 'cell-status-pass' : selected.team.success === false ? 'cell-status-fail' : ''}`}>{armResult(selected.team)}</td>
                <td className="num-col">—</td>
              </tr>
              {metricKeys.map(key => {
                const singleWarn = key === 'illegal_actions' && selected.single.started && selected.single.illegal_actions > 0;
                const teamWarn = key === 'illegal_actions' && selected.team.started && selected.team.illegal_actions > 0;
                return <tr key={key}><th scope="row">{metrics[key]}</th>
                  <td className={`num-col ${singleWarn ? 'cell-status-fail' : ''}`}>{format(key, selected.single.started ? selected.single[key] : null)}</td>
                  <td className={`num-col ${teamWarn ? 'cell-status-fail' : ''}`}>{format(key, selected.team.started ? selected.team[key] : null)}</td>
                  <td className="num-col">{format(key, selected.team_minus_single?.[key], true)}</td>
                </tr>;
              })}
              <tr><th scope="row">用量报告</th>
                {[selected.single, selected.team].map(arm => <td key={arm.run_id} className="num-col">{arm.turn_count === 0 ? '—' : arm.usage_complete ? '完整' : '不完整'}</td>)}
                <td className="num-col">—</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>}
    </>}
  </div>;
}
