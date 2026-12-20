import { memo, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useParams, useNavigate } from 'react-router-dom';
import { ReactFlow, Background, Controls, MiniMap, Handle, Position, useNodesState, type NodeProps, type ReactFlowInstance } from '@xyflow/react';
import ELK from 'elkjs/lib/elk-api.js';
import ElkWorker from 'elkjs/lib/elk-worker.min.js?worker';
import '@xyflow/react/dist/style.css';
import { toast } from 'sonner';
import { ArrowLeft, BookOpen, LayoutGrid, Pause, Play, RefreshCw, Send, Square, X } from 'lucide-react';
import { startReadonlyFollowup, getCollaboration, getCollaborationHistory, restartCollaboration, getBlackboardEntry, readCollaborationEvents, sendAuditCommand,
  type BlackboardEntry, type CollaborationEvent, type CollaborationSnapshot } from '@/shared/api/collaboration';
import { graphFromSnapshot, kindColors, kindLabels, statusLabels, type AuditNode } from './graph';

const elk = new ELK({ workerFactory: () => new ElkWorker() });
const AuditCard = memo(({ data, selected }: NodeProps<AuditNode>) => (
  <div className={`w-[260px] rounded-2xl border bg-white p-4 shadow-sm ${selected ? 'ring-2 ring-violet-400' : ''}`}
    style={{ borderTop: `3px solid ${kindColors[data.kind] || '#64748b'}` }}>
    <Handle type="target" position={Position.Left} />
    <div className="mb-2 flex items-center justify-between gap-2 text-xs"><strong style={{ color: kindColors[data.kind] }}>{kindLabels[data.kind] || data.kind}</strong>
      {data.version && <span className="text-slate-400">v{data.version}</span>}</div>
    <div className="line-clamp-3 text-sm font-semibold text-slate-900">{data.title}</div>
    <p className="mt-2 line-clamp-3 whitespace-pre-wrap text-xs leading-5 text-slate-500">{data.content}</p>
    <div className="mt-3 flex items-center justify-between gap-2 text-[10px]"><span className="rounded-full bg-slate-100 px-2 py-1">{statusLabels[data.status] || data.status}</span>
      <span className="max-w-[120px] truncate text-slate-400">{data.agentName}</span></div>
    <Handle type="source" position={Position.Right} />
  </div>
));
const nodeTypes = { audit: AuditCard };
const EMPTY: CollaborationSnapshot = { enabled: false, run: null, agents: [], entries: [], relations: [], commands: [] };

export default function CollaborationPage() {
  const { taskId = '' } = useParams();
  const navigate = useNavigate();
  const [snapshot, setSnapshot] = useState<CollaborationSnapshot>(EMPTY);
  const [history, setHistory] = useState<CollaborationSnapshot | null>(null);
  const [historyInput, setHistoryInput] = useState('');
  const view = history || snapshot;
  const [nodes, setNodes, onNodesChange] = useNodesState<AuditNode>([]);
  const [events, setEvents] = useState<CollaborationEvent[]>([]);
  const [error, setError] = useState('');
  const [connected, setConnected] = useState(false);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [detail, setDetail] = useState<BlackboardEntry | null>(null);
  const [revisions, setRevisions] = useState<unknown[]>([]);
  const [search, setSearch] = useState('');
  const [agentFilter, setAgentFilter] = useState('');
  const [statusFilter, setStatusFilter] = useState('');
  const [showEvidence, setShowEvidence] = useState(false);
  const [guidance, setGuidance] = useState('');
  const [target, setTarget] = useState('');
  const [busy, setBusy] = useState(false);
  const flow = useRef<ReactFlowInstance<AuditNode> | null>(null);
  const fitted = useRef(false);
  const cursor = useRef(0);
  const fetchGeneration = useRef(0);
  const layoutGeneration = useRef(0);
  const graph = useMemo(() => graphFromSnapshot(view), [view]);
  const positions = useRef<Record<string, { x: number; y: number }>>({});

  const refresh = useCallback(async () => {
    const generation = ++fetchGeneration.current;
    try {
      const value = await getCollaboration(taskId);
      if (generation !== fetchGeneration.current) return;
      setSnapshot(old => old.run?.revision === value.run?.revision && Boolean(old.run) && JSON.stringify(old.usage) === JSON.stringify(value.usage) ? old : value);
      setError('');
    } catch (err) { setError(err instanceof Error ? err.message : '读取协作记录失败'); }
  }, [taskId]);

  useEffect(() => {
    setSnapshot(EMPTY); setHistory(null); setEvents([]); setSelectedId(null); setDetail(null); setRevisions([]);
    setTarget(''); setAgentFilter(''); setStatusFilter(''); setSearch(''); setHistoryInput('');
    cursor.current = 0; fitted.current = false;
    try { positions.current = JSON.parse(localStorage.getItem(`audit-layout:${taskId}`) || '{}'); } catch { positions.current = {}; }
    void refresh();
    const timer = window.setInterval(() => void refresh(), 5000);
    return () => { window.clearInterval(timer); fetchGeneration.current++; };
  }, [refresh, taskId]);

  useEffect(() => {
    if (!snapshot.run || snapshot.legacy) return;
    const controller = new AbortController();
    let refreshTimer: ReturnType<typeof setTimeout> | undefined;
    let reconnectTimer: ReturnType<typeof setTimeout> | undefined;
    const connect = async () => {
      try {
        setConnected(true);
        await readCollaborationEvents(taskId, cursor.current, controller.signal, event => {
          if (event.sequence <= cursor.current) return;
          cursor.current = event.sequence;
          setEvents(old => [...old, event].slice(-400));
          if (!refreshTimer) refreshTimer = setTimeout(() => { refreshTimer = undefined; void refresh(); }, 350);
        });
      } catch (err) { if (!controller.signal.aborted) setConnected(false); }
      if (!controller.signal.aborted) reconnectTimer = setTimeout(() => void connect(), 2000);
    };
    void connect();
    return () => { controller.abort(); clearTimeout(refreshTimer); clearTimeout(reconnectTimer); setConnected(false); };
  }, [snapshot.run?.id, snapshot.legacy, taskId, refresh]);

  const visible = useMemo(() => {
    const query = search.toLocaleLowerCase();
    const entryOwners = new Map(view.entries.map(entry => [entry.id, entry.agent_id]));
    const filtered = graph.nodes.filter(node => (!query || `${node.data.title} ${node.data.content}`.toLocaleLowerCase().includes(query))
      && (!agentFilter || node.id === agentFilter || entryOwners.get(node.id) === agentFilter)
      && (!statusFilter || node.data.status === statusFilter)
      && (showEvidence || node.data.kind !== 'evidence'));
    const ids = new Set(filtered.map(node => node.id));
    return { nodes: filtered, edges: graph.edges.filter(edge => ids.has(edge.source) && ids.has(edge.target)) };
  }, [graph, view.entries, search, agentFilter, statusFilter, showEvidence]);

  const layout = useCallback(async (reset = false) => {
    const generation = ++layoutGeneration.current;
    if (reset) positions.current = {};
    const result = await elk.layout({ id: 'root', layoutOptions: {
      'elk.algorithm': 'layered', 'elk.direction': 'RIGHT', 'elk.spacing.nodeNode': '45', 'elk.layered.spacing.nodeNodeBetweenLayers': '100',
    }, children: visible.nodes.map(node => ({ id: node.id, width: 260, height: 210 })),
    edges: visible.edges.map(edge => ({ id: edge.id, sources: [edge.source], targets: [edge.target] })) });
    if (generation !== layoutGeneration.current) return;
    const locations = new Map(result.children?.map(node => [node.id, { x: node.x || 0, y: node.y || 0 }]));
    const updated = visible.nodes.map(node => ({ ...node, position: positions.current[node.id] || locations.get(node.id) || { x: 0, y: 0 }, selected: node.id === selectedId }));
    setNodes(updated);
    if ((!fitted.current || reset) && updated.length) {
      fitted.current = true;
      requestAnimationFrame(() => requestAnimationFrame(() => { void flow.current?.fitView({ padding: 0.12, minZoom: 0.2, maxZoom: 1 }); }));
    }
  }, [visible, setNodes, selectedId]);
  useEffect(() => { void layout().catch(() => setError('图布局失败，请刷新重试')); }, [layout]);

  useEffect(() => {
    setDetail(null); setRevisions([]);
    if (!selectedId || view.run?.task_id !== taskId || !view.entries.some(entry => entry.id === selectedId)) return;
    if (history) { setDetail(view.entries.find(entry => entry.id === selectedId) || null); return; }
    let cancelled = false;
    getBlackboardEntry(taskId, selectedId).then(value => {
      if (!cancelled) { setDetail(value.entry); setRevisions(value.revisions); }
    }).catch(() => { if (!cancelled) toast.error('无法读取节点详情'); });
    return () => { cancelled = true; };
  }, [selectedId, taskId, snapshot.run?.revision, history, view.entries]);

  async function command(kind: 'guide' | 'pause' | 'resume' | 'cancel') {
    if (kind === 'guide' && !guidance.trim()) return;
    setBusy(true);
    try {
      if (followupMode && kind === 'guide') {
        const next = await startReadonlyFollowup(taskId, guidance, selectedEntry?.id);
        setGuidance('');
        navigate(`/agent-audit/${next.task_id}/collaboration`);
        return;
      }
      await sendAuditCommand(taskId, { kind, content: kind === 'guide' ? guidance : undefined,
        target_id: target || undefined, target_entry_id: kind === 'guide' ? selectedId && snapshot.entries.some(entry => entry.id === selectedId) ? selectedId : undefined : undefined });
      if (kind === 'guide') setGuidance('');
      toast.success(kind === 'guide' ? '引导已接收，生效回执会显示在下方' : '指令已接收，正在等待执行端确认');
      await refresh();
    } catch (err) { toast.error((err as { response?: { data?: { detail?: string } } }).response?.data?.detail || '指令提交失败'); }
    finally { setBusy(false); }
  }

  const active = !history && !snapshot.legacy && Boolean(snapshot.run && ['running', 'pausing', 'paused', 'cancelling'].includes(snapshot.run.status));
  const followupMode = Boolean(snapshot.legacy || (snapshot.run && ['completed','cancelled','needs_review','failed'].includes(snapshot.run.status)));
  const selectedAgent = view.agents.find(agent => agent.id === selectedId);
  const selectedEntry = detail || view.entries.find(entry => entry.id === selectedId);
  const usage = history ? [] : snapshot.usage || [];
  const reported = usage.filter(row => row.source === 'reported').reduce((sum, row) => sum + row.tokens, 0);
  const estimated = usage.filter(row => row.source === 'estimated').reduce((sum, row) => sum + row.tokens, 0);
  const unknownRequests = usage.filter(row => ['missing', 'pending'].includes(row.source)).reduce((sum, row) => sum + row.requests, 0);
  const agentUsage = (id: string) => usage.filter(row => row.agent_id === id).reduce((sum, row) => sum + row.tokens, 0).toLocaleString();
  const buttonClass = 'inline-flex items-center gap-2 rounded-xl border bg-white px-3 py-2 text-sm hover:bg-slate-50 disabled:opacity-40';

  return <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto bg-[#f6f8f7] p-4 lg:p-6">
    <header className="flex flex-wrap items-center justify-between gap-3">
      <div><Link to={`/agent-audit/${taskId}`} className="mb-2 inline-flex items-center gap-1 text-xs text-slate-500"><ArrowLeft size={14} />活动日志与报告</Link>
        <h1 className="text-2xl font-bold text-slate-900">协作审计工作台</h1><p className="mt-1 text-xs text-slate-400">只读代码审查 · 候选需复核 · 展示进展摘要与工具证据</p>
        <p className="mt-1 text-sm text-slate-500">{snapshot.agents.length} 个 Agent · {snapshot.entries.filter(e => e.kind === 'candidate').length} 条候选 · {snapshot.entries.filter(e => e.kind === 'evidence').length} 份证据
          <span className="ml-3">{statusLabels[snapshot.run?.status || ''] || (snapshot.pending ? '等待开始' : '暂无协作记录')}</span>
          <span className={`ml-3 ${connected ? 'text-emerald-600' : 'text-amber-600'}`}>{connected ? '实时连接' : '定期同步'}</span></p></div>
      {snapshot.legacy ? <p className="w-full text-xs text-slate-500">旧记录不提供按 Agent 的 Token 汇总，请到用量统计查看已有记录。</p> : <div className="flex w-full flex-wrap gap-4 text-xs text-slate-500"><span>真实报告用量 {reported.toLocaleString()} tokens</span><span>估算 {estimated.toLocaleString()} tokens</span>{unknownRequests > 0 && <span className="text-amber-700">{unknownRequests} 次请求用量未完整返回</span>}</div>}
      <div className="flex flex-wrap gap-2"><Link className={buttonClass} to="/knowledge-cases"><BookOpen size={16} />漏洞案例库</Link>
        <button className={buttonClass} onClick={() => void refresh()}><RefreshCw size={16} />刷新</button>
        <button className={buttonClass} disabled={!active || busy} onClick={() => void command('pause')}><Pause size={16} />暂停</button>
        <button className={buttonClass} disabled={Boolean(history) || Boolean(snapshot.legacy) || busy || !(active || ['needs_review','cancelled'].includes(snapshot.run?.status || ''))} onClick={async () => {
          if (active) { await command('resume'); return; }
          setBusy(true);
          try { await restartCollaboration(taskId); toast.success('继续执行已入队，已完成阶段和黑板记录会保留'); await refresh(); }
          catch { toast.error('继续执行失败，请稍后重试'); } finally { setBusy(false); }
        }}><Play size={16} />继续执行</button>
        <button className={`${buttonClass} text-red-600`} disabled={!active || busy} onClick={() => void command('cancel')}><Square size={16} />取消执行</button></div>
    </header>
    {followupMode && !snapshot.legacy && <p className="rounded-xl border bg-amber-50 p-3 text-sm">此轮执行已结束。追加要求将创建关联的只读协作审查，原任务记录保留。</p>}
    {snapshot.notice && <p className="rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">{snapshot.notice}</p>}
    {error && <p role="alert" className="rounded-xl bg-red-50 p-3 text-sm text-red-700">{error}</p>}
    {!snapshot.run && <p className="rounded-xl border bg-white p-4 text-sm text-slate-500">{snapshot.enabled ? '协作任务准备中，开始执行后会显示工作项与证据。' : '此任务使用原有执行模式。新建任务时可选择多 Agent 并行协作。'}</p>}
    <div className="grid items-start gap-4 xl:grid-cols-[minmax(0,1fr)_360px]">
      <section className="min-w-0 overflow-hidden rounded-2xl border bg-white">
        {history && <p className="bg-amber-50 px-4 py-2 text-xs text-amber-800">正在回看事件 #{history.run?.revision} 时的探索图，操作按钮已锁定。右侧进度仍同步当前执行情况。</p>}
        <div className="flex flex-wrap items-center gap-2 border-b p-3"><strong className="mr-auto text-sm">探索链路</strong>
          <input aria-label="搜索探索节点" value={search} onChange={e => setSearch(e.target.value)} placeholder="搜索探索节点" className="w-44 rounded-lg border px-3 py-2 text-xs" />
          <select aria-label="筛选 Agent" value={agentFilter} onChange={e => setAgentFilter(e.target.value)} className="max-w-44 rounded-lg border p-2 text-xs"><option value="">全部 Agent</option>{snapshot.agents.map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}</select>
          <select aria-label="筛选状态" value={statusFilter} onChange={e => setStatusFilter(e.target.value)} className="rounded-lg border p-2 text-xs"><option value="">全部状态</option>{Object.entries(statusLabels).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select>
          <label className="flex items-center gap-1 text-xs"><input type="checkbox" checked={showEvidence} onChange={e => setShowEvidence(e.target.checked)} />显示工具证据</label>
          <input aria-label="历史事件序号" type="number" min="0" max={snapshot.run?.revision || 0} value={historyInput} onChange={e => setHistoryInput(e.target.value)} placeholder={`历史序号 / ${snapshot.run?.revision || 0}`} className="w-36 rounded-lg border px-2 py-2 text-xs" />
          <button className={buttonClass} disabled={Boolean(snapshot.legacy) || busy || historyInput === '' || !snapshot.run} onClick={async () => {
            setBusy(true);
            try { setHistory(await getCollaborationHistory(taskId, Number(historyInput))); setSelectedId(null); }
            catch { toast.error('读取历史失败'); } finally { setBusy(false); }
          }}>回看</button>
          {history && <button className={buttonClass} onClick={() => { setHistory(null); setSelectedId(null); }}>返回实时 · #{history.run?.revision}</button>}
          <button title="重新自动布局" className={buttonClass} onClick={() => void layout(true)}><LayoutGrid size={16} /></button></div>
        <div className="flex flex-wrap gap-3 border-b px-4 py-2 text-[11px] text-slate-500">{Object.entries(kindLabels).map(([key, label]) => <span key={key} className="flex items-center gap-1"><i className="h-2 w-2 rounded-full" style={{ background: kindColors[key] }} />{label}</span>)}</div>
        <div className="h-[65vh] min-h-[470px] bg-[#f3f5fc]" aria-label="探索链路图">
          <ReactFlow onInit={instance => { flow.current = instance; }} nodes={nodes} edges={visible.edges} nodeTypes={nodeTypes} onNodesChange={onNodesChange}
            nodesConnectable={false} edgesReconnectable={false} onlyRenderVisibleElements fitView minZoom={0.15} maxZoom={1.8}
            onNodeClick={(_, node) => setSelectedId(node.id)}
            onNodeDragStop={(_, node) => { positions.current[node.id] = node.position; localStorage.setItem(`audit-layout:${taskId}`, JSON.stringify(positions.current)); }}>
            <Background color="#cbd5e1" gap={20} /><Controls showInteractive={false} /><MiniMap pannable zoomable nodeColor={node => kindColors[String(node.data.kind)] || '#64748b'} />
          </ReactFlow>
        </div>
        <details className="border-t p-3"><summary className="cursor-pointer text-sm">执行记录 · 最近 {events.length} 条</summary><div className="mt-3 max-h-64 overflow-auto space-y-2">{events.slice().reverse().map(event => <div key={event.id} className="rounded-lg bg-slate-50 p-2 text-xs"><span className="mr-2 text-slate-400">#{event.sequence}</span>{event.kind}<span className="ml-2 text-slate-400">{new Date(event.created_at).toLocaleTimeString()}</span></div>)}</div></details>
      </section>
      <aside className="space-y-4">
        <section className="rounded-2xl border bg-white p-4"><h2 className="font-semibold">中途引导</h2>
          <select disabled={snapshot.legacy} aria-label="引导范围" value={target} onChange={e => setTarget(e.target.value)} className="my-3 w-full rounded-lg border p-2 text-sm"><option value="">整个审计任务</option>{snapshot.agents.filter(agent => !['completed', 'failed', 'cancelled', 'blocked'].includes(agent.status)).map(agent => <option key={agent.id} value={agent.id}>{agent.name}</option>)}</select>
          {selectedEntry && <p className="mb-2 text-xs text-violet-700">关联节点 · {selectedEntry.title}</p>}
          <textarea aria-label="追加审计引导" className="min-h-28 w-full resize-y rounded-xl border bg-slate-50 p-3 text-sm" maxLength={8000} value={guidance} onChange={e => setGuidance(e.target.value)} placeholder="补充业务规则、重点模块或需要核实的证据…" />
          <button className={`${buttonClass} mt-2 w-full justify-center bg-emerald-50`} disabled={(!active && !followupMode) || Boolean(history) || busy || !guidance.trim()} onClick={() => void command('guide')}><Send size={15} />{followupMode ? "根据引导启动关联只读审查" : "发送引导"}</button>
          <p className="mt-2 text-xs leading-5 text-slate-400">{followupMode ? '会创建独立的只读协作任务，原任务和已有记录保留。' : '引导加入下一次模型请求后确认；暂停需等待安全边界。较早引导保存在黑板中供检索。'}</p>
          <div className="mt-3 max-h-52 space-y-2 overflow-auto">{snapshot.commands.slice().reverse().slice(0, 20).map(item => <div key={item.id} className="rounded-xl bg-slate-50 p-2 text-xs"><div className="flex justify-between"><strong>{({ guide: '引导', pause: '暂停', resume: '继续', cancel: '取消' } as Record<string, string>)[item.kind]}</strong><span>{item.kind === "guide" && item.status === "applied" ? "已注入请求" : statusLabels[item.status] || item.status} · {Object.keys(item.acknowledgements).length} 个回执</span></div><p className="mt-1 whitespace-pre-wrap text-slate-500">{item.content}</p></div>)}</div>
        </section>
        <section className="rounded-2xl border bg-white p-4"><div className="flex justify-between"><h2 className="font-semibold">{selectedAgent ? 'Agent 详情' : '节点与证据'}</h2>{selectedId && <button aria-label="取消选中节点" onClick={() => setSelectedId(null)}><X size={15} /></button>}</div>
          {selectedAgent ? <div className="mt-3 space-y-2 text-sm"><strong>{selectedAgent.name}</strong><p>{statusLabels[selectedAgent.status] || selectedAgent.status}</p><p className="whitespace-pre-wrap text-xs leading-6 text-slate-600">{selectedAgent.work.objective}</p><p className="text-xs text-slate-400">执行代次 {selectedAgent.generation} · 最近心跳 {selectedAgent.heartbeat_at ? new Date(selectedAgent.heartbeat_at).toLocaleTimeString() : '尚未开始'}</p>{selectedAgent.session_id && <Link className="block text-emerald-700" to={`/audit-sessions/${selectedAgent.session_id}`}>查看完整会话与工具记录</Link>}<pre className="max-h-64 overflow-auto whitespace-pre-wrap break-all rounded-lg bg-slate-50 p-2 text-xs">{JSON.stringify(selectedAgent.work.review || {}, null, 2)}</pre></div>
            : selectedEntry ? <div className="mt-3 space-y-3 text-sm"><strong>{selectedEntry.title}</strong><p className="text-xs text-slate-400">{kindLabels[selectedEntry.kind]} · {statusLabels[selectedEntry.status]} · v{selectedEntry.version}</p><pre className="max-h-[360px] overflow-auto whitespace-pre-wrap break-all rounded-xl bg-slate-50 p-3 text-xs leading-6">{selectedEntry.content}</pre>{selectedEntry.evidence_refs.length > 0 && <div><p className="mb-2 text-xs font-semibold">支持证据</p>{selectedEntry.evidence_refs.map(id => <button key={id} className="mb-1 block max-w-full truncate text-xs text-cyan-700" onClick={() => { setSelectedId(id); setShowEvidence(true); }}>{view.entries.find(entry => entry.id === id)?.title || id}</button>)}</div>}<details><summary className="cursor-pointer text-xs">来源与历史版本 · {revisions.length}</summary><pre className="mt-2 max-h-60 overflow-auto whitespace-pre-wrap break-all text-xs">{JSON.stringify({ attributes: selectedEntry.attributes, revisions }, null, 2)}</pre></details></div>
            : <p className="mt-3 text-sm leading-6 text-slate-400">点击图中的 Agent、候选或证据查看来源和关联依据。假设与候选需要进一步复核。</p>}
        </section>
        <section className="rounded-2xl border bg-white p-4"><h2 className="mb-3 font-semibold">各 Agent 进展</h2><div className="space-y-2">{snapshot.agents.map(agent => <button key={agent.id} onClick={() => setSelectedId(agent.id)} className="flex w-full items-start justify-between gap-2 rounded-xl bg-slate-50 p-3 text-left text-xs"><span><strong>{agent.name}</strong><span className="mt-1 block line-clamp-2 text-slate-400">{agent.summary || agent.work.objective}</span>{!snapshot.legacy && <span className="mt-1 block text-[10px] text-slate-400">{agentUsage(agent.id)} tokens（含估算）</span>}</span><span className="shrink-0">{statusLabels[agent.status] || agent.status}</span></button>)}</div></section>
      </aside>
    </div>
  </div>;
}
