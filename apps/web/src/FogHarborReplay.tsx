import { useEffect, useRef, useState } from 'react';
import { z } from 'zod';

declare const __FOG_HARBOR_ENABLED__: boolean;
export const fogHarborAvailable = __FOG_HARBOR_ENABLED__;

const localHarbor = '/_local/fog-harbor/';
const harborApi = '/api/v1/harbor/runs';
const pendingStartKey = 'al_harbor_pending_start';
const sources = [
  { title: '换班与补偿示例', path: 'three-days-example.html' },
  { title: 'DeepSeek 真实回放', path: 'three-days.html' },
];
const count = z.number().int().nonnegative();
const shipSchema = z.object({
  delivered: z.boolean(), routeOpen: z.boolean(), cargoCount: count.max(3), guards: count.max(3),
  guardStage: count.min(1).max(9), shipStage: count.min(1).max(9),
});
const savedVoyageSchema = z.object({
  id: z.uuid(), model: z.string().min(1), teamCoins: count,
  usage: z.object({ requests: z.literal(27), input: count, output: count }).nullable(),
  shipments: z.tuple([shipSchema, shipSchema]),
});
type SavedVoyage = z.infer<typeof savedVoyageSchema>;

const harborMode = z.enum(['offline', 'deepseek']);
type HarborMode = z.infer<typeof harborMode>;
const harborCapabilitiesSchema = z.object({
  deepseek_ready: z.boolean(), model: z.string(),
  max_requests: count, max_output_per_request: count, request_timeout_seconds: count,
});
type HarborCapabilities = z.infer<typeof harborCapabilitiesSchema>;
const publicShiftSchema = z.object({
  events: z.array(z.object({ name: z.string(), move: z.string(), say: z.string(), effect: z.string() })).length(3),
  notices: z.array(z.string()), route: z.boolean(), ship: count.min(1).max(2),
  cargo: z.array(z.string()), ships: z.array(z.boolean()),
});
type PublicShift = z.infer<typeof publicShiftSchema>;
const progressSchema = z.object({
  public_frames: z.array(publicShiftSchema).max(9).optional(),
  id: z.uuid(),
  mode: harborMode,
  usage: z.object({
    started: count, reported: count, input: count, output: count, in_flight: z.boolean(),
  }).nullish(),
  error_code: z.string().nullish(),
  status: z.enum(['queued', 'running', 'completed', 'failed', 'interrupted']),
  confirmed_shifts: count.max(9),
  last_notices: z.array(z.string()),
});
type HarborProgress = z.infer<typeof progressSchema>;
const openRunsSchema = z.object({ runs: z.array(progressSchema), unreadable_count: count });

const progressLabels = {
  queued: '等待开始', running: '正在运行', completed: '已完成',
  failed: '运行失败，已保存确认进度', interrupted: '运行中断，已保存确认进度',
};

function useSavedVoyages(active: boolean, refresh = false) {
  const [voyages, setVoyages] = useState<SavedVoyage[]>();
  const [unavailable, setUnavailable] = useState(false);
  useEffect(() => {
    if (!active || !fogHarborAvailable) return;
    const controller = new AbortController();
    void fetch(localHarbor + 'saved-runs.json', { signal: controller.signal }).then(async response => {
      if (!response.ok) throw new Error('Saved run unavailable');
      const items = z.array(z.unknown()).parse(await response.json());
      const saved = items.flatMap(item => {
        const parsed = savedVoyageSchema.safeParse(item);
        return parsed.success ? [parsed.data] : [];
      });
      if (!controller.signal.aborted) setVoyages(saved);
    }).catch(() => {
      if (!controller.signal.aborted) setUnavailable(true);
    });
    return () => controller.abort();
  }, [active, refresh]);
  return { voyages, unavailable };
}

const deliveredShips = (voyage: SavedVoyage) => voyage.shipments.filter(ship => ship.delivered).length;

export function FogHarborRunRecord({ onOpen, disabled }: { onOpen: (id: string) => void; disabled: boolean }) {
  const { voyages, unavailable } = useSavedVoyages(true);
  const [openRuns, setOpenRuns] = useState<HarborProgress[]>([]);
  const [progressNotice, setProgressNotice] = useState('');
  useEffect(() => {
    if (!fogHarborAvailable) return;
    const abort = new AbortController();
    void fetch(harborApi, { signal: abort.signal }).then(async response => {
      if (!response.ok) throw new Error('Open runs unavailable');
      const data = openRunsSchema.parse(await response.json());
      if (abort.signal.aborted) return;
      setOpenRuns(data.runs);
      if (data.unreadable_count) setProgressNotice('部分雾港进度无法读取。');
    }).catch(() => {
      if (!abort.signal.aborted) setProgressNotice('暂时无法读取未完成的雾港演练。');
    });
    return () => abort.abort();
  }, []);
  if (!fogHarborAvailable) return null;
  return (
    <section className="card" aria-labelledby="harbor-run-heading">
      <h2 id="harbor-run-heading" className="card-title">雾港保存记录</h2>
      {openRuns.filter(run => !voyages?.some(voyage => voyage.id === run.id)).map(run =>
        <button key={run.id} type="button" className="record-row" disabled={disabled} onClick={() => onOpen(run.id)}>
          <span><strong>雾港共营 · {run.mode === 'deepseek' ? 'DeepSeek 真实运行' : '离线演练'}</strong><span>{progressLabels[run.status]}</span></span>
          <span className="record-identity"><span>已结算 {run.confirmed_shifts} / 9 班</span><code>{run.id}</code></span>
          <span>查看保存进度 →</span>
        </button>)}
      {progressNotice && <p role="status">{progressNotice}</p>}
      {voyages?.map(voyage => <button key={voyage.id} type="button" className="record-row"
        disabled={disabled} onClick={() => onOpen(voyage.id)}>
        <span><strong>雾港共营 · 第一班船</strong><span>{voyage.model} · 三天九班</span></span>
        <span className="record-identity"><span>交货 {deliveredShips(voyage)} / 2 艘</span><code>{voyage.id}</code></span>
        <span>查看运行详情 →</span>
      </button>)}
      {!voyages?.length && <p role="status">{unavailable ? '暂时无法读取本机雾港记录。'
        : voyages ? '暂无已归档的三日运行。' : '正在读取雾港记录…'}</p>}
    </section>
  );
}

function HarborProgressPanel({ id, onComplete, onFrames }: {
  id: string; onComplete: () => void; onFrames: (frames: PublicShift[]) => void;
}) {
  const [progress, setProgress] = useState<HarborProgress>();
  const [message, setMessage] = useState('正在读取雾港记录…');
  const [pollVersion, setPollVersion] = useState(0);
  const [resuming, setResuming] = useState(false);
  const [resumeMessage, setResumeMessage] = useState('');
  const resumeRequest = useRef(false);
  useEffect(() => {
    const abort = new AbortController();
    let timer = 0;
    let retryDelay = 1000;
    function retryRead() {
      if (abort.signal.aborted) return;
      setMessage('正在重新连接，恢复后会显示最新已结算班次。');
      timer = window.setTimeout(poll, retryDelay);
      retryDelay = Math.min(retryDelay * 2, 8000);
    }
    async function poll() {
      try {
        const response = await fetch(harborApi + '/' + id, { signal: abort.signal });
        if (response.status === 404) {
          setMessage('未找到这条本机雾港记录。');
          return;
        }
        if ([408, 429, 502, 503, 504].includes(response.status)) {
          retryRead();
          return;
        }
        if (!response.ok) throw new Error('Progress unavailable');
        const current = progressSchema.parse(await response.json());
        if (current.id !== id || abort.signal.aborted) return;
        retryDelay = 1000;
        setProgress(current);
        if (current.public_frames) onFrames(current.public_frames);
        setMessage('');
        if (current.status === 'completed') onComplete();
        if (current.status === 'queued' || current.status === 'running') timer = window.setTimeout(poll, 600);
      } catch (error) {
        if (error instanceof TypeError) retryRead();
        else if (!abort.signal.aborted) setMessage('进度暂时无法读取，刷新可重新查看。');
      }
    }
    void poll();
    return () => { abort.abort(); window.clearTimeout(timer); };
  }, [id, onComplete, onFrames, pollVersion]);

  async function resume() {
    if (resumeRequest.current) return;
    resumeRequest.current = true;
    setResuming(true);
    setResumeMessage('');
    try {
      const response = await fetch(harborApi + '/' + id + '/resume', { method: 'POST' });
      if (response.status === 409) {
        setResumeMessage('保存班次与当前离线规则不一致，无法续跑。');
        return;
      }
      if (!response.ok) throw new Error('Resume unavailable');
      const current = progressSchema.parse(await response.json());
      if (current.id !== id) throw new Error('Unexpected run identity');
      setProgress(current);
    } catch {
      setResumeMessage('暂未确认续跑是否开始，正在重新读取进度。');
    } finally {
      setResuming(false);
      resumeRequest.current = false;
      setPollVersion(version => version + 1);
    }
  }

  if (!progress) return <p role="status">{message}</p>;
  return <section aria-label="雾港运行进度">
    <p role="status">{progressLabels[progress.status]} · 已结算 {progress.confirmed_shifts} / 9 班</p>
    <progress value={progress.confirmed_shifts} max={9} aria-label="已结算班次" />
    {progress.usage && <p className="card-desc">
      已发起 {progress.usage.started} 次请求，{progress.usage.reported} 次有用量。
      已报告输入 {progress.usage.input.toLocaleString()} Token，输出 {progress.usage.output.toLocaleString()} Token。
      {progress.usage.started > progress.usage.reported &&
        (progress.usage.in_flight && progress.status === 'running' ? ' 当前请求等待响应。' : ' 剩余请求用量未知。')}
    </p>}
    {progress.error_code && <p role="alert">结束原因 <code>{progress.error_code}</code></p>}
    {progress.mode === 'offline' && (progress.status === 'interrupted' || progress.status === 'failed') && <p>
      <button type="button" className="btn-primary" disabled={resuming} onClick={() => void resume()}>
        {resuming ? '正在续跑…' : '继续这局'}
      </button>
    </p>}
    {resumeMessage && <p role="status">{resumeMessage}</p>}
    {!progress.public_frames && progress.last_notices.length > 0 && <ul aria-label="最近结算">
      {progress.last_notices.map((note, index) => <li key={index}>{note}</li>)}
    </ul>}
    {message && <p role="status">{message}</p>}
  </section>;
}

function sendLiveFrames(frame: HTMLIFrameElement | null, frames?: PublicShift[]) {
  if (frames) frame?.contentWindow?.postMessage({ type: 'harbor:confirmed-frames', frames }, window.location.origin);
}

export function FogHarborReplay({ runId, onStart, onBack }: {
  runId: string | null; onStart: (id: string) => void; onBack: () => void;
}) {
  const [selectedSource, setSource] = useState(sources[0]);
  const [hasLegacyReplay, setHasLegacyReplay] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    void fetch(localHarbor + sources[1].path, { method: 'HEAD', signal: controller.signal })
      .then(response => setHasLegacyReplay(response.ok))
      .catch(() => {}); // Optional archive on older installations.
    return () => controller.abort();
  }, []);
  const [height, setHeight] = useState(760);
  const [ready, setReady] = useState(false);
  const observer = useRef<ResizeObserver | null>(null);
  const replayFrame = useRef<HTMLIFrameElement>(null);
  const [completed, setCompleted] = useState(false);
  const [liveFrames, setLiveFrames] = useState<PublicShift[]>();
  const [launching, setLaunching] = useState<HarborMode | null>(null);
  const [capabilities, setCapabilities] = useState<HarborCapabilities>();
  const [capabilityError, setCapabilityError] = useState('');
  const [launchError, setLaunchError] = useState('');
  const launchRequest = useRef(false);
  const startIds = useRef<Partial<Record<HarborMode, string>>>({});
  const refresh = useRef(() => setCompleted(true)).current;
  const { voyages, unavailable } = useSavedVoyages(Boolean(runId), completed);
  const voyage = voyages?.find(item => item.id === runId);
  useEffect(() => () => observer.current?.disconnect(), []);
  useEffect(() => {
    if (runId && !voyage && liveFrames) sendLiveFrames(replayFrame.current, liveFrames);
  }, [runId, voyage, liveFrames]);
  useEffect(() => {
    if (runId || !fogHarborAvailable) return;
    const abort = new AbortController();
    void fetch(harborApi + '/capabilities', { signal: abort.signal }).then(async response => {
      if (abort.signal.aborted) return;
      if (response.status === 404 || response.status === 422) {
        setCapabilityError('当前页面连接的是旧版后端，请打开已接入 DeepSeek 的雾港页面。');
        return;
      }
      if (!response.ok) throw new Error('Fog Harbor capabilities unavailable');
      const available = harborCapabilitiesSchema.parse(await response.json());
      if (!abort.signal.aborted) setCapabilities(available);
    }).catch(() => {
      if (!abort.signal.aborted) setCapabilityError('暂时读不到雾港的模型配置，刷新后可重新检查。');
    });
    return () => abort.abort();
  }, [runId]);

  if (!fogHarborAvailable) {
    return <p className="inline-note" role="status">当前服务未加载雾港回放资源。</p>;
  }

  const watching = Boolean(runId && !voyage && liveFrames);
  const source = voyage ? {
    title: voyage.usage ? sources[1].title : '离线演练回放',
    path: 'run-' + voyage.id + '.html' + (completed ? '#final' : ''),
  } : watching ? { title: '雾港实时场景', path: 'live.html' } : selectedSource;
  const showFrame = !runId || Boolean(voyage) || watching;

  function fitReplay(frame: HTMLIFrameElement) {
    observer.current?.disconnect();
    const stage = frame.contentDocument?.querySelector('main');
    setReady(Boolean(stage));
    if (!stage) return;
    const resize = () => setHeight(Math.ceil(stage.getBoundingClientRect().height));
    observer.current = new ResizeObserver(resize);
    observer.current.observe(stage);
    resize();
    if (watching) sendLiveFrames(frame, liveFrames);
  }

  async function launch(mode: HarborMode) {
    if (launchRequest.current) return;
    const storageKey = mode === 'offline' ? pendingStartKey : pendingStartKey + '_deepseek';
    launchRequest.current = true;
    setLaunching(mode);
    setLaunchError('');
    try {
      try { startIds.current[mode] ??= sessionStorage.getItem(storageKey) ?? undefined; } catch { /* optional */ }
      const id = startIds.current[mode] ??= crypto.randomUUID();
      try { sessionStorage.setItem(storageKey, id); } catch { /* optional */ }
      const response = await fetch(harborApi, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ start_id: id, mode }),
      });
      if (response.status === 409 || response.status === 503) {
        setLaunchError(response.status === 409 ? '暂不能启动，请检查运行记录中是否已有一局在运行。'
          : '该运行方式暂不可用，请检查本机配置。');
        return;
      }
      if (!response.ok) throw new Error('Launch unavailable');
      const progress = progressSchema.parse(await response.json());
      if (progress.id !== id || progress.mode !== mode) throw new Error('Unexpected run identity');
      try { sessionStorage.removeItem(storageKey); } catch { /* optional */ }
      onStart(id);
    } catch {
      setLaunchError('暂未确认运行是否启动，可以重试同一次启动。');
    } finally {
      launchRequest.current = false;
      setLaunching(null);
    }
  }

  function jumpToStage(stage: number) {
    replayFrame.current?.contentWindow?.postMessage({ type: 'harbor:show-shift', stage }, window.location.origin);
    replayFrame.current?.scrollIntoView({ block: 'nearest' });
  }

  return (
    <section className="card" aria-label={runId ? '雾港运行详情' : '雾港回放'}>
      {runId ? <>
        <button type="button" className="btn-secondary" onClick={onBack}>返回运行记录</button>
        {voyage ? <>
          <p className="card-desc">已保存 · {voyage.model}
            {voyage.usage && ' · ' + voyage.usage.requests + ' 次请求'} · <code>{voyage.id}</code></p>
          <h2 className="card-title">公共船交货 {deliveredShips(voyage)} / 2 艘 · 团队净收益 {voyage.teamCoins} 币</h2>
          {voyage.usage && <details>
            <summary>查看模型用量</summary>
            <p>输入 {voyage.usage.input.toLocaleString()} Token，输出 {voyage.usage.output.toLocaleString()} Token</p>
          </details>}
          <div className="record-list" aria-label="船期与相关班次">
            {voyage.shipments.map((ship, i) => <div key={ship.shipStage} className="workspace-page-actions">
              <p>
                <strong>第 {i + 1} 艘{ship.delivered ? '已交货' : '错过船期'}</strong>
                {' · '}{ship.routeOpen ? '通航' : '停航'}，备齐 {ship.cargoCount} / 3 类补给
                <br />前一晚 {ship.guards} 人到岗，通航至少需 2 人
              </p>
              <button type="button" className="btn-secondary" disabled={!ready}
                onClick={() => jumpToStage(ship.guardStage)}>查看第 {i + 1} 晚值守</button>
              <button type="button" className="btn-secondary" disabled={!ready}
                onClick={() => jumpToStage(ship.shipStage)}>查看第 {i + 1} 艘船期</button>
            </div>)}
          </div>
        </> : voyages || unavailable ? <HarborProgressPanel id={runId} onComplete={refresh} onFrames={setLiveFrames} />
          : <p role="status">正在读取雾港记录…</p>}
      </> : <>
      <div className="workspace-page-actions">
        <p>固定三天九班 · 离线决策</p>
        <button type="button" className="btn-secondary" disabled={launching !== null} onClick={() => void launch('offline')}>
          {launching === 'offline' ? '正在启动…' : '开始离线演练'}
        </button>
      </div>
      <div className="workspace-page-actions">
        <p role="status">{capabilities?.deepseek_ready
          ? (capabilities.model.startsWith('jdcloud/') ? capabilities.model : 'DeepSeek Flash') + ' · 最多 ' + capabilities.max_requests + ' 次请求，每次最多 ' + capabilities.max_output_per_request
            + ' 输出 Token，单次超时 ' + capabilities.request_timeout_seconds + ' 秒。'
          : capabilityError || (capabilities
            ? '当前后端尚未启用雾港 DeepSeek，或尚未配置凭证。'
            : '正在检查雾港 DeepSeek 配置…')}</p>
        <button type="button" className="btn-primary" disabled={!capabilities?.deepseek_ready || launching !== null}
          onClick={() => void launch('deepseek')}>{launching === 'deepseek' ? '正在启动…' : '开始 DeepSeek 新局'}</button>
      </div>
      {launchError && <p role="alert">{launchError}</p>}
      <div className="episode-detail-navigation">
        <nav aria-label="雾港回放来源">
          {sources.filter(item => item === sources[0] || hasLegacyReplay).map(item => (
            <button key={item.path} type="button" className={item === source ? 'active' : ''}
              aria-pressed={item === source} onClick={() => setSource(item)}>{item.title}</button>
          ))}
        </nav>
      </div></>}
      {showFrame && <iframe key={source.path} ref={replayFrame} title={source.title} src={localHarbor + source.path}
        onLoad={event => fitReplay(event.currentTarget)}
        style={{ display: 'block', width: '100%', height, border: 0 }} />}
    </section>
  );
}
