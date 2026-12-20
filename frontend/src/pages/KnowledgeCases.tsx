import { useEffect, useRef, useState } from 'react';
import { BookOpen, FileUp, Plus, Save, Search } from 'lucide-react';
import { toast } from 'sonner';
import { listKnowledgeCases, saveKnowledgeCase, type KnowledgeCase } from '@/shared/api/collaboration';

const blank = { title: '', content: '', status: 'draft', source_url: '', cve: '', cwe: '', language: '',
  framework: '', affected_version: '', fixed_version: '', root_cause: '', false_positive_conditions: '' };

export default function KnowledgeCases() {
  const [items, setItems] = useState<KnowledgeCase[]>([]);
  const [selected, setSelected] = useState<KnowledgeCase | null>(null);
  const [form, setForm] = useState<Record<string, string>>({ ...blank });
  const [query, setQuery] = useState('');
  const [offset, setOffset] = useState(0);
  const [total, setTotal] = useState(0);
  const request = useRef(0);
  const [busy, setBusy] = useState(false);
  const upload = useRef<HTMLInputElement>(null);
  const refresh = async () => {
    const generation = ++request.current;
    try { const result = await listKnowledgeCases(query, offset); if (generation === request.current) { setItems(result.items); setTotal(result.total); } }
    catch { toast.error('无法读取漏洞案例'); }
  };
  useEffect(() => { const timer = setTimeout(() => void refresh(), 250); return () => clearTimeout(timer); }, [query, offset]);
  function choose(item: KnowledgeCase) {
    setSelected(item);
    setForm({ ...blank, ...item.attributes, title: item.title, content: item.content, status: item.status });
  }
  async function save() {
    setBusy(true);
    try {
      const item = await saveKnowledgeCase({ ...form, expected_version: selected?.version }, selected?.id);
      choose(item); await refresh(); toast.success(item.status === 'published' ? '案例已发布，后续检索可引用' : '案例已保存');
    } catch (err) {
      const detail = (err as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
      toast.error(typeof detail === 'string' ? detail : Array.isArray(detail)
        ? detail.map(item => String(item?.msg || '输入不符合要求')).join('；') : '保存失败');
    }
    finally { setBusy(false); }
  }
  async function importFile(file?: File) {
    if (!file) return;
    if (file.size > 1024 * 1024) { toast.error('单个文件请控制在 1 MB 内'); return; }
    try {
      const text = await file.text();
      const data = file.name.toLowerCase().endsWith('.json') ? JSON.parse(text) as Record<string, unknown> : { content: text };
      const next = { ...blank, title: file.name.replace(/\.[^.]+$/, '') };
      for (const key of Object.keys(blank) as (keyof typeof blank)[]) if (typeof data[key] === 'string') next[key] = data[key] as string;
      if (next.content.length > 150000) {
        toast.error('案例正文最多 150000 字，请拆分后导入');
        if (upload.current) upload.current.value = '';
        return;
      }
      next.status = 'draft'; setSelected(null); setForm(next); toast.success('已导入为草稿，请审阅后发布');
    } catch { toast.error('文件解析失败，请使用 Markdown、文本或案例 JSON'); }
    if (upload.current) upload.current.value = '';
  }
  const input = (key: string, label: string) => <label key={key} className="space-y-1 text-xs text-slate-500"><span>{label}</span><input className="w-full rounded-xl border bg-white p-2 text-sm text-slate-800" value={form[key] || ''} onChange={e => setForm(old => ({ ...old, [key]: e.target.value }))} /></label>;
  return <div className="flex min-h-0 flex-1 flex-col gap-5 overflow-auto bg-[#f6f8f7] p-5 lg:p-7">
    <header className="flex flex-wrap items-center justify-between gap-3"><div><h1 className="flex items-center gap-2 text-2xl font-bold"><BookOpen />漏洞案例库</h1><p className="mt-2 text-sm text-slate-500">整理根因、补丁与误报条件。已发布案例可由协作 Agent 检索并记录引用。</p></div>
      <div className="flex gap-2"><button className="flex items-center gap-2 rounded-xl border bg-white px-4 py-2 text-sm" onClick={() => { setSelected(null); setForm({ ...blank }); }}><Plus size={16} />新建</button><button className="flex items-center gap-2 rounded-xl border bg-white px-4 py-2 text-sm" onClick={() => upload.current?.click()}><FileUp size={16} />导入文件</button><input ref={upload} type="file" accept=".md,.txt,.json" className="hidden" onChange={e => void importFile(e.target.files?.[0])} /></div></header>
    <div className="grid items-start gap-5 lg:grid-cols-[300px_minmax(0,1fr)]">
      <aside className="rounded-2xl border bg-white p-3"><label className="mb-3 flex items-center gap-2 rounded-xl border px-3"><Search size={16} /><input aria-label="搜索漏洞案例" className="min-w-0 flex-1 py-3 text-sm outline-none" placeholder="CVE / CWE / 框架 / 根因" value={query} onChange={e => { setOffset(0); setQuery(e.target.value); }} /></label><div className="max-h-[70vh] space-y-2 overflow-auto">{items.map(item => <button key={item.id} className={`w-full rounded-xl border p-3 text-left ${selected?.id === item.id ? 'border-emerald-500 bg-emerald-50' : 'border-transparent bg-slate-50'}`} onClick={() => choose(item)}><strong className="text-sm">{item.title}</strong><p className="mt-2 text-xs text-slate-400">{{ draft: '草稿', published: '已发布', withdrawn: '已撤回' }[item.status]} · v{item.version} · {item.attributes.cwe || item.attributes.language || ''}</p></button>)}{!items.length && <p className="p-4 text-sm text-slate-400">暂无匹配案例</p>}</div><div className="mt-3 flex items-center justify-between border-t pt-3 text-xs"><button disabled={offset === 0} className="disabled:opacity-30" onClick={() => setOffset(old => Math.max(0, old - 50))}>上一页</button><span>{total} 条 · {Math.floor(offset / 50) + 1} / {Math.max(1, Math.ceil(total / 50))}</span><button disabled={offset + 50 >= total} className="disabled:opacity-30" onClick={() => setOffset(old => old + 50)}>下一页</button></div></aside>
      <section className="space-y-4 rounded-2xl border bg-white p-5"><div className="flex items-center justify-between"><h2 className="font-semibold">{selected ? `编辑案例 · v${selected.version}` : '新建案例'}</h2><select aria-label="案例发布状态" className="rounded-xl border p-2 text-sm" value={form.status} onChange={e => setForm(old => ({ ...old, status: e.target.value }))}><option value="draft">草稿</option><option value="published">已审阅并发布</option><option value="withdrawn">撤回</option></select></div>
        {input('title', '案例标题')}
        <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">{[['cve', 'CVE 编号'], ['cwe', 'CWE 编号'], ['language', '语言'], ['framework', '框架'], ['affected_version', '影响版本'], ['fixed_version', '修复版本']].map(([key, label]) => input(key, label))}</div>
        {input('source_url', '来源链接')}
        <p className="text-xs text-slate-400">来源链接用于追溯，正文请通过文件或下方文本导入。发布前请核对适用条件与证据。</p>
        <label className="block space-y-1 text-xs text-slate-500"><span>漏洞原理、关键代码、补丁与验证证据</span><textarea aria-label="漏洞案例正文" className="min-h-[300px] w-full rounded-xl border bg-slate-50 p-3 font-mono text-sm leading-6 text-slate-800" value={form.content} onChange={e => setForm(old => ({ ...old, content: e.target.value }))} maxLength={150000} /></label>
        <div className="grid gap-3 sm:grid-cols-2">{[['root_cause', '可迁移的根因与检查方法'], ['false_positive_conditions', '误报条件与安全实现']].map(([key, label]) => <label key={key} className="space-y-1 text-xs text-slate-500"><span>{label}</span><textarea className="min-h-24 w-full rounded-xl border p-3 text-sm text-slate-800" value={form[key]} onChange={e => setForm(old => ({ ...old, [key]: e.target.value }))} /></label>)}</div>
        <div className="flex items-center justify-between gap-4"><p className="text-xs leading-5 text-slate-400">案例检索为审计提供参考，不会自动修改模型权重。修订与撤回不改变历史审计已保存的引用内容。</p><button className="flex shrink-0 items-center gap-2 rounded-xl bg-emerald-700 px-5 py-2 text-sm text-white disabled:opacity-40" disabled={busy || !form.title.trim() || !form.content.trim()} onClick={() => void save()}><Save size={16} />保存案例</button></div>
      </section>
    </div>
  </div>;
}
