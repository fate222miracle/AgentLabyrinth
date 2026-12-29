import { useEffect, useRef, useState, type FormEvent } from 'react';
import { createRoot } from 'react-dom/client';
import * as z from 'zod/mini';
import { readApi } from './apiClient';
import './index.css';
import './approvalPreview.css';

const endpoint = '/api/v1/approval-preview';
const decisions = z.enum(['approved', 'rejected', 'expired']);
const proposalSchema = z.object({
  approval_id: z.uuid(),
  order_id: z.literal('ORD-DEMO-001'),
  note: z.string(),
  expires_at: z.iso.datetime({ offset: true }),
  status: z.enum(['pending', 'approved', 'rejected', 'expired']),
  written_note: z.nullable(z.string()),
  audit: z.nullable(z.object({
    result: decisions,
    decided_at: z.iso.datetime({ offset: true }),
  })),
});

type Proposal = z.infer<typeof proposalSchema>;
const labels = { pending: '待审批', approved: '已批准', rejected: '已拒绝', expired: '已过期' };
const formatDate = (date: string) => new Date(date).toLocaleString('zh-CN', { hour12: false });

async function readProposal(response: Response, expectedId?: string): Promise<Proposal> {
  const proposal = await readApi(response, proposalSchema);
  if (expectedId && proposal.approval_id !== expectedId) throw new Error('返回的记录与所选提议不一致。');
  return proposal;
}

function ApprovalPreview() {
  const [id, setId] = useState(() => new URLSearchParams(window.location.search).get('id') ?? '');
  const [note, setNote] = useState('课堂验收：已核对订单备注');
  const [proposal, setProposal] = useState<Proposal | null>(null);
  const [busy, setBusy] = useState(Boolean(id));
  const [error, setError] = useState('');
  const running = useRef(false);

  useEffect(() => {
    if (!id || running.current) return;
    const controller = new AbortController();
    const path = `${endpoint}/${encodeURIComponent(id)}`;
    void fetch(path, { signal: controller.signal })
      .then(response => readProposal(response, id))
      .then(record => { if (!controller.signal.aborted) setProposal(record); })
      .catch(() => { if (!controller.signal.aborted) setError('无法读取这条提议，请检查验收服务。'); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
  }, [id]);

  async function send(decision?: 'approved' | 'rejected') {
    if (running.current || busy) return;
    running.current = true;
    setBusy(true);
    setError('');
    const path = decision ? `${endpoint}/${encodeURIComponent(id)}` : endpoint;
    try {
      const response = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(decision ? { decision } : { note }),
      });
      const saved = await readProposal(response, decision ? id : undefined);
      const url = new URL(window.location.href);
      url.searchParams.set('id', saved.approval_id);
      window.history.replaceState(null, '', url);
      setId(saved.approval_id);
      setProposal(saved);
    } catch (e) {
      setError(e instanceof Error ? e.message : '请求失败，请检查验收服务。');
    } finally {
      running.current = false;
      setBusy(false);
    }
  }

  async function refresh() {
    if (!id || busy) return;
    setBusy(true);
    setError('');
    try {
      const response = await fetch(`${endpoint}/${encodeURIComponent(id)}`);
      setProposal(await readProposal(response, id));
    } catch (e) {
      setError(e instanceof Error ? e.message : '无法读取这条提议。');
    } finally {
      setBusy(false);
    }
  }

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (note.trim() && proposal?.status !== 'pending') void send();
  }

  const pending = proposal?.status === 'pending';
  return <main className="main-container approval-preview">
    <header className="page-intro">
      <div>
        <div className="page-eyebrow">AgentLabyrinth · 本机验收</div>
        <h1>模拟订单审批</h1>
        <p>发起一条备注提议，核对内容后决定是否写入模拟订单。</p>
      </div>
    </header>

    <form className="card approval-card" onSubmit={submit}>
      <div className="approval-title">
        <label htmlFor="preview-note">拟写入的备注</label>
        <code>ORD-DEMO-001</code>
      </div>
      <input id="preview-note" value={note} maxLength={200} required
        disabled={pending || busy} onChange={event => setNote(event.target.value)} />
      <button className="btn-primary" disabled={!note.trim() || busy || pending}>发起模拟提议</button>
    </form>

    {error && <p className="alert-box alert-error" role="alert">{error}</p>}
    {busy && <p role="status" className="loading-note">正在读取或保存审批记录…</p>}
    {proposal && <section className="card approval-card" aria-labelledby="preview-result">
      <div className="approval-title">
        <h2 id="preview-result">审批结果</h2>
        <strong role="status">{labels[proposal.status]}</strong>
      </div>
      <dl className="approval-facts">
        <dt>提议备注</dt><dd>{proposal.note}</dd>
        <dt>模拟订单备注</dt><dd>{proposal.written_note === null ? '未写入' : `已写入 · ${proposal.written_note}`}</dd>
        <dt>{proposal.audit ? '审计记录' : '审批期限'}</dt>
        <dd>{proposal.audit ? `${labels[proposal.audit.result]} · ${formatDate(proposal.audit.decided_at)}` : formatDate(proposal.expires_at)}</dd>
      </dl>
      <div className="approval-actions">
        {pending && <>
          <button className="btn-primary" disabled={busy} onClick={() => void send('approved')}>批准并写入</button>
          <button className="btn-secondary" disabled={busy} onClick={() => void send('rejected')}>拒绝</button>
        </>}
        <button className="btn-secondary" disabled={busy} onClick={() => void refresh()}>重新读取记录</button>
      </div>
    </section>}
  </main>;
}

createRoot(document.getElementById('root')!).render(<ApprovalPreview />);
