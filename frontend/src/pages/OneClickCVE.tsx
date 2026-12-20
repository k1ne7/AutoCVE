import { useEffect, useMemo, useState, type ReactNode } from "react";
import {
  AlertCircle,
  BadgeCheck,
  Bug,
  Clock3,
  Eye,
  ExternalLink,
  FileSearch,
  GitBranch,
  Github,
  History,
  Loader2,
  Play,
  RefreshCw,
  Sparkles,
  Square,
  Star,
  Target,
} from "lucide-react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Switch } from "@/components/ui/switch";
import {
  cancelOneClickCveBatch,
  createOneClickCveBatch,
  getOneClickCveBatch,
  listOneClickCveBatches,
  resumeOneClickCveProject,
  type OneClickCveBatch,
  type OneClickCveProject,
} from "@/shared/api/oneClickCve";

const ACTIVE_STATUSES = new Set(["pending", "running"]);
const TARGET_COUNT_MIN = 1;
const TARGET_COUNT_MAX = 10;

function errorMessage(error: unknown, fallback: string) {
  if (typeof error === "object" && error && "response" in error) {
    const detail = (error as { response?: { data?: { detail?: unknown } } }).response?.data?.detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      return detail.map((item) => (typeof item === "string" ? item : JSON.stringify(item))).join("；") || fallback;
    }
  }
  return error instanceof Error ? error.message : fallback;
}

function formatTime(value?: string | null) {
  if (!value) return "-";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return "-";
  return date.toLocaleString("zh-CN", {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function formatStars(value: number) {
  if (value >= 1000) return `${(value / 1000).toFixed(value >= 10000 ? 0 : 1)}k`;
  return String(value);
}

function statusLabel(status: string) {
  const labels: Record<string, string> = {
    pending: "等待中",
    running: "运行中",
    completed: "已完成",
    failed: "失败",
    cancelled: "已取消",
    exhausted: "候选耗尽",
    candidate: "候选",
    importing: "导入中",
    auditing: "审计中",
    skipped: "已跳过",
  };
  return labels[status] || status;
}

function statusClass(status: string) {
  if (status === "completed") return "border-emerald-200 bg-emerald-50 text-emerald-700";
  if (status === "running" || status === "auditing" || status === "importing" || status === "pending") {
    return "border-sky-200 bg-sky-50 text-sky-700";
  }
  if (status === "failed") return "border-red-200 bg-red-50 text-red-700";
  if (status === "exhausted" || status === "cancelled" || status === "skipped") return "border-amber-200 bg-amber-50 text-amber-700";
  return "border-slate-200 bg-slate-50 text-slate-600";
}

function projectSignal(project: OneClickCveProject) {
  if (project.has_security_advisory && project.has_private_vulnerability_reporting) return "Report a vulnerability";
  if (project.has_security_advisory) return "Security Advisory";
  if (project.has_private_vulnerability_reporting) return "Report enabled";
  if (project.has_security_policy) return "SECURITY.md";
  return "实时候选";
}

function projectSignalClass(project: OneClickCveProject) {
  if (project.has_security_advisory && project.has_private_vulnerability_reporting) {
    return "border-emerald-200 bg-emerald-50 text-emerald-800";
  }
  if (project.has_security_advisory) return "border-blue-200 bg-blue-50 text-blue-800";
  if (project.has_private_vulnerability_reporting) return "border-teal-200 bg-teal-50 text-teal-800";
  if (project.has_security_policy) return "border-slate-200 bg-slate-50 text-slate-700";
  return "border-stone-200 bg-stone-50 text-stone-600";
}

function vulnerabilityLink(project: OneClickCveProject) {
  const params = new URLSearchParams();
  params.set("project_name", project.github_full_name);
  if (project.version_label) params.set("version_label", project.version_label);
  params.set("project_link", project.repository_url);
  return `/vulnerabilities?${params.toString()}`;
}

export default function OneClickCVE() {
  const location = useLocation();
  const navigate = useNavigate();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [targetCount, setTargetCount] = useState("5");
  const [targetCountError, setTargetCountError] = useState("");
  const [preferSecurityAdvisory, setPreferSecurityAdvisory] = useState(true);
  const [userPrompt, setUserPrompt] = useState("");
  const [minStars, setMinStars] = useState("");
  const [filterLanguage, setFilterLanguage] = useState("");
  const [filterKeywords, setFilterKeywords] = useState("");
  const [minCvss, setMinCvss] = useState("");
  const [minSeverity, setMinSeverity] = useState("");
  const [batches, setBatches] = useState<OneClickCveBatch[]>([]);
  const [selectedBatchId, setSelectedBatchId] = useState("");
  const [selectedBatch, setSelectedBatch] = useState<OneClickCveBatch | null>(null);
  const [loading, setLoading] = useState(false);
  const [starting, setStarting] = useState(false);
  const [openWorkbenchBatch, setOpenWorkbenchBatch] = useState<string | null>(null);
  const [refreshing, setRefreshing] = useState(false);
  const [cancelling, setCancelling] = useState(false);
  const [resumingProjectId, setResumingProjectId] = useState("");

  const hasActiveResume = Boolean(
    selectedBatch?.projects.some((project) => project.resume_status === "queued" || project.resume_status === "running"),
  );
  const active = selectedBatch ? ACTIVE_STATUSES.has(selectedBatch.status) || hasActiveResume : false;
  const progress = selectedBatch?.requested_count ? Math.min(100, Math.round((selectedBatch.found_count / selectedBatch.requested_count) * 100)) : 0;
  const batchStats = useMemo(() => {
    const projects = selectedBatch?.projects || [];
    return {
      scanned: projects.filter((item) => item.status === "completed").length,
      failed: projects.filter((item) => item.status === "failed").length,
      reportable: projects.filter((item) => item.has_security_advisory && item.has_private_vulnerability_reporting).length,
      findings: projects.reduce((sum, item) => sum + (item.findings_count || 0), 0),
    };
  }, [selectedBatch]);

  async function loadBatches(preferredBatchId?: string) {
    try {
      setLoading(true);
      const rows = await listOneClickCveBatches();
      setBatches(rows);
      const nextId = preferredBatchId || selectedBatchId || rows[0]?.id || "";
      setSelectedBatchId(nextId);
      if (nextId) {
        const detail = await getOneClickCveBatch(nextId);
        setSelectedBatch(detail);
      } else {
        setSelectedBatch(null);
      }
    } catch (error) {
      toast.error(errorMessage(error, "加载一键 CVE 批次失败"));
    } finally {
      setLoading(false);
    }
  }

  async function refreshBatch(batchId = selectedBatchId) {
    if (!batchId) return;
    try {
      setRefreshing(true);
      const detail = await getOneClickCveBatch(batchId);
      setSelectedBatch(detail);
      setBatches((current) => current.map((item) => (item.id === batchId ? detail : item)));
    } catch (error) {
      toast.error(errorMessage(error, "刷新一键 CVE 状态失败"));
    } finally {
      setRefreshing(false);
    }
  }

  const promptLength = Array.from(userPrompt.trim()).length;
  const promptError = promptLength > 4000 ? "内容超过 4000 字，请缩短后提交。已保留全部输入。" : "";
  const starsError = minStars && (!Number.isInteger(Number(minStars)) || Number(minStars) < 0 || Number(minStars) > 10_000_000)
    ? "请输入 0 到 10000000 之间的整数" : "";
  const languageError = Array.from(filterLanguage.trim()).length > 40 ? "最多输入 40 字" : "";
  const scoreError = minCvss && (!Number.isFinite(Number(minCvss)) || Number(minCvss) < 0 || Number(minCvss) > 10)
    ? "请输入 0 到 10 之间的数字" : "";
  const keywords = [...new Set(filterKeywords.split(/[,，]/).map((item) => item.trim()).filter(Boolean))];
  const keywordError = keywords.length > 8 ? "最多填写 8 个不同关键词" :
    keywords.some((item) => /["():]/.test(item)) ? "关键词不能包含双引号、括号或冒号" : "";
  const invalid = Boolean(promptError || starsError || languageError || scoreError || keywordError);

  function closeDialog() {
    setDialogOpen(false);
    setUserPrompt("");
    setMinStars("");
    setFilterLanguage("");
    setFilterKeywords("");
    setMinCvss("");
    setMinSeverity("");
    setTargetCountError("");
  }

  async function startBatch() {
    if (invalid || starting) return;
    const requestedCount = Number(targetCount);
    if (!Number.isInteger(requestedCount) || requestedCount < TARGET_COUNT_MIN || requestedCount > TARGET_COUNT_MAX) {
      const message = "请输入 1-10 之间的整数";
      setTargetCountError(message);
      toast.error(message);
      return;
    }

    try {
      setStarting(true);
      const guidance = {
        prompt: userPrompt.trim() || undefined,
        min_stars: minStars.trim() ? Number(minStars) : null,
        language: filterLanguage.trim() || null,
        keywords,
        min_cvss: minCvss.trim() ? Number(minCvss) : null,
        min_severity: minSeverity || null,
      };
      const created = await createOneClickCveBatch(
        requestedCount,
        preferSecurityAdvisory,
        guidance
      );
      closeDialog();
      setOpenWorkbenchBatch(created.id);
      setSelectedBatchId(created.id);
      setSelectedBatch(created);
      setBatches((current) => [created, ...current.filter((item) => item.id !== created.id)]);
      toast.success("只读协作任务已启动，代码准备完成后打开首个项目工作台");
    } catch (error) {
      toast.error(errorMessage(error, "启动一键 CVE 失败"));
    } finally {
      setStarting(false);
    }
  }

  useEffect(() => {
    if (!openWorkbenchBatch || selectedBatch?.id !== openWorkbenchBatch) return;
    const project = selectedBatch.projects.find(item => item.agent_task_id);
    if (!project?.agent_task_id) return;
    setOpenWorkbenchBatch(null);
    navigate(`/agent-audit/${project.agent_task_id}/collaboration`);
  }, [openWorkbenchBatch, selectedBatch, navigate]);

  async function cancelBatch() {
    if (!selectedBatch?.id) return;
    try {
      setCancelling(true);
      const next = await cancelOneClickCveBatch(selectedBatch.id);
      setSelectedBatch(next);
      setBatches((current) => current.map((item) => (item.id === next.id ? next : item)));
      toast.success("已发送取消请求");
    } catch (error) {
      toast.error(errorMessage(error, "取消一键 CVE 失败"));
    } finally {
      setCancelling(false);
    }
  }

  async function resumeProject(project: OneClickCveProject) {
    if (!selectedBatch?.id) return;
    try {
      setResumingProjectId(project.id);
      await resumeOneClickCveProject(selectedBatch.id, project.id);
      toast.success("已从上一个完整回合继续审计");
      await refreshBatch(selectedBatch.id);
    } catch (error) {
      toast.error(errorMessage(error, "继续审计失败"));
    } finally {
      setResumingProjectId("");
    }
  }

  useEffect(() => {
    loadBatches();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const searchParams = new URLSearchParams(location.search);
    if (searchParams.get("start") !== "1") return;
    setDialogOpen(true);
    navigate(location.pathname, { replace: true });
  }, [location.pathname, location.search, navigate]);

  useEffect(() => {
    if (!active || !selectedBatchId) return;
    const timer = window.setInterval(() => {
      refreshBatch(selectedBatchId);
    }, 5000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, selectedBatchId]);

  return (
    <div className="cyber-bg-elevated relative min-h-screen w-full min-w-0 overflow-x-hidden">
      <div className="pointer-events-none absolute inset-0 cyber-grid-subtle" />
      <div className="relative z-10 mx-auto flex w-full max-w-[1500px] flex-col gap-5 p-5">
        <section className="overflow-hidden rounded-[28px] border border-[#d3e2d9] bg-[linear-gradient(135deg,rgba(255,255,255,0.98),rgba(241,248,244,0.94))] shadow-[0_24px_70px_rgba(61,85,75,0.13)]">
          <div className="flex flex-col gap-5 p-6 lg:flex-row lg:items-center lg:justify-between lg:p-7">
            <div className="flex min-w-0 gap-4">
              <div className="flex h-14 w-14 shrink-0 items-center justify-center rounded-2xl border border-emerald-200 bg-[linear-gradient(180deg,#ffffff,#eff8f2)] text-emerald-700 shadow-[0_16px_30px_rgba(61,85,75,0.12)]">
                <Sparkles className="h-7 w-7" />
              </div>
              <div className="min-w-0">
                <div className="mb-2 inline-flex items-center gap-2 rounded-full border border-[#bed1c8] bg-white/90 px-3 py-1 text-xs font-semibold text-[#50715d] shadow-[0_8px_18px_rgba(61,85,75,0.06)]">
                  <Github className="h-3.5 w-3.5" />
                  GitHub CVE Discovery
                </div>
                <h1 className="text-4xl font-bold tracking-normal text-slate-950">一键CVE</h1>
                <p className="mt-3 max-w-3xl text-sm leading-7 text-slate-600">
                  自动从 GitHub 上筛选符合要求的开源项目，并挖掘其中具有 CVE 申报价值的安全漏洞。
                </p>
              </div>
            </div>
            <div className="flex shrink-0 flex-wrap gap-2">
              <Button variant="outline" className="h-11 rounded-xl border-[#d6e3dc] bg-white/92 shadow-[0_10px_24px_rgba(61,85,75,0.07)]" onClick={() => loadBatches()} disabled={loading}>
                {loading ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
                刷新
              </Button>
              {active && (
                <Button variant="outline" className="h-11 rounded-xl border-amber-200 bg-amber-50 text-amber-700" onClick={cancelBatch} disabled={cancelling}>
                  {cancelling ? <Loader2 className="h-4 w-4 animate-spin" /> : <Square className="h-4 w-4" />}
                  停止
                </Button>
              )}
              <Button className="h-11 rounded-xl bg-[#5e7a63] px-5 text-white shadow-[0_14px_30px_rgba(94,122,99,0.24)] hover:bg-[#4e6a55]" onClick={() => setDialogOpen(true)}>
                <Play className="h-4 w-4" />
                启动
              </Button>
            </div>
          </div>
        </section>

        <section className="grid min-h-0 gap-5 xl:grid-cols-[320px_minmax(0,1fr)]">
          <aside className="min-h-0">
            <div className="flex h-full min-h-[620px] flex-col rounded-[24px] border border-[#d7e4dc] bg-white/94 p-4 shadow-[0_18px_46px_rgba(61,85,75,0.08)] backdrop-blur">
              <div className="mb-4 flex shrink-0 items-center justify-between">
                <div className="flex items-center gap-2 text-sm font-bold text-slate-900">
                  <History className="h-4 w-4 text-[#5e7a63]" />
                  扫描记录
                </div>
                <Badge className="rounded-full border-[#d6e3dc] bg-[#f4f8f5] text-[#5e7a63]">{batches.length}</Badge>
              </div>
              <div className="min-h-0 flex-1 space-y-2 overflow-y-auto pr-1">
                {batches.length === 0 && (
                  <div className="rounded-2xl border border-dashed border-[#d7e4dc] bg-[#f7faf8] px-4 py-10 text-center text-sm text-slate-500">
                    暂无一键 CVE 批次
                  </div>
                )}
                {batches.map((batch) => {
                  const activeItem = batch.id === selectedBatchId;
                  return (
                    <button
                      key={batch.id}
                      type="button"
                      onClick={() => {
                        setSelectedBatchId(batch.id);
                        refreshBatch(batch.id);
                      }}
                      className={`w-full rounded-2xl border px-4 py-3 text-left transition duration-200 ${
                        activeItem
                          ? "border-emerald-300 bg-[linear-gradient(135deg,#ecfbf2,#f7fdf9)] shadow-[0_12px_28px_rgba(94,122,99,0.12)]"
                          : "border-[#e2ebe6] bg-white hover:border-[#b9cec2] hover:bg-[#fbfdfb]"
                      }`}
                    >
                      <div className="flex items-center justify-between gap-3">
                        <span className="truncate text-sm font-bold text-slate-950">{formatTime(batch.created_at)}</span>
                        <span className={`shrink-0 rounded-full border px-2 py-0.5 text-xs ${statusClass(batch.status)}`}>
                          {statusLabel(batch.status)}
                        </span>
                      </div>
                      <div className="mt-3 grid grid-cols-2 gap-2 text-xs text-slate-500">
                        <span>目标 {batch.requested_count}</span>
                        <span className="text-right">发现 {batch.found_count}</span>
                      </div>
                    </button>
                  );
                })}
              </div>
            </div>
          </aside>

          <main className="min-w-0 space-y-5">
            <div className="grid gap-3 md:grid-cols-4">
              <MetricTile label="目标漏洞" value={selectedBatch?.requested_count ?? 0} icon={<Target className="h-4 w-4" />} />
              <MetricTile label="累计发现" value={selectedBatch?.found_count ?? 0} icon={<Bug className="h-4 w-4" />} tone="red" />
              <MetricTile label="已扫项目" value={batchStats.scanned} icon={<Github className="h-4 w-4" />} />
              <MetricTile label="Reportable" value={batchStats.reportable} icon={<BadgeCheck className="h-4 w-4" />} tone="emerald" />
            </div>

            {selectedBatch && (
              <details key={selectedBatch.id} className="rounded-2xl border bg-white p-4">
                <summary className="cursor-pointer font-medium">启动配置（只读）</summary>
                <p className="mt-3 text-sm">初始提示词</p>
                <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words text-sm">
                  {selectedBatch.user_prompt || "未填写"}
                </pre>
                <dl className="mt-3 grid grid-cols-2 gap-2 text-sm">
                  <dt>项目 star 下限</dt><dd>{String(selectedBatch.filters_json?.min_stars ?? "默认")}</dd>
                  <dt>项目语言</dt><dd>{String(selectedBatch.filters_json?.language || "未填写")}</dd>
                  <dt>关键词</dt><dd className="break-words">{Array.isArray(selectedBatch.filters_json?.keywords)
                    ? selectedBatch.filters_json.keywords.join("、") || "未填写" : "未填写"}</dd>
                  <dt>CVSS 下限</dt><dd>{String(selectedBatch.filters_json?.min_cvss ?? "未填写")}</dd>
                  <dt>最低等级</dt><dd>{String(selectedBatch.filters_json?.min_severity || "未填写")}</dd>
                </dl>
                <p className="mt-2 text-xs text-muted-foreground">已保存的启动配置。历史未保存的内容无法还原。</p>
              </details>
            )}

            <section className="rounded-[24px] border border-[#d7e4dc] bg-white/95 p-5 shadow-[0_18px_46px_rgba(61,85,75,0.08)] backdrop-blur">
              {selectedBatch ? (
                <div className="space-y-4">
                  <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
                    <div>
                      <div className="flex flex-wrap items-center gap-2">
                        <h2 className="text-xl font-bold text-slate-950">当前状态</h2>
                        <span className={`rounded-full border px-2.5 py-1 text-xs ${statusClass(selectedBatch.status)}`}>
                          {statusLabel(selectedBatch.status)}
                        </span>
                      </div>
                      <div className="mt-1 text-sm text-slate-500">{selectedBatch.current_step || "等待状态更新"}</div>
                    </div>
                    <div className="inline-flex items-center gap-2 rounded-full border border-[#d7e4dc] bg-[#f7faf8] px-3 py-1.5 text-sm text-slate-500">
                      <Clock3 className="h-4 w-4 text-[#5e7a63]" />
                      {formatTime(selectedBatch.started_at)} - {formatTime(selectedBatch.completed_at)}
                    </div>
                  </div>
                  <InteractiveProgress value={progress} active={active} />
                  {active && (
                    <div className="flex flex-wrap items-center gap-2 rounded-2xl border border-emerald-100 bg-emerald-50/70 px-3 py-2 text-xs font-medium text-emerald-800">
                      <span className="relative flex h-2.5 w-2.5">
                        <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-emerald-500 opacity-60" />
                        <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-emerald-600" />
                      </span>
                      正在持续发现项目与同步审计结果，每 5 秒自动刷新一次
                    </div>
                  )}
                  {selectedBatch.error_message && (
                    <div className="flex items-start gap-2 rounded-2xl border border-red-200 bg-red-50 px-3 py-2 text-sm text-red-700">
                      <AlertCircle className="mt-0.5 h-4 w-4" />
                      <span>{selectedBatch.error_message}</span>
                    </div>
                  )}
                </div>
              ) : (
                <div className="rounded-2xl border border-dashed border-[#d7e4dc] bg-[#f7faf8] px-4 py-12 text-center text-sm text-slate-500">
                  选择或启动一个批次后显示实时进度
                </div>
              )}
            </section>

            <section className="overflow-hidden rounded-[24px] border border-[#d7e4dc] bg-white/95 shadow-[0_18px_46px_rgba(61,85,75,0.08)] backdrop-blur">
              <div className="flex flex-col gap-3 border-b border-[#e1ebe5] bg-[linear-gradient(180deg,rgba(255,255,255,0.98),rgba(248,252,249,0.92))] px-5 py-4 lg:flex-row lg:items-center lg:justify-between">
                <div>
                  <h2 className="text-xl font-bold text-slate-950">扫描项目</h2>
                </div>
                <Button variant="outline" size="sm" className="h-10 rounded-xl border-[#d6e3dc] bg-white" onClick={() => refreshBatch()} disabled={!selectedBatchId || refreshing}>
                  {refreshing ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
                  更新
                </Button>
              </div>

              <div className="max-h-[620px] divide-y divide-[#edf2ef] overflow-y-auto pr-1">
                {(selectedBatch?.projects || []).length === 0 && (
                  <div className="px-5 py-14 text-center text-sm text-slate-500">暂无项目记录</div>
                )}
                {(selectedBatch?.projects || []).map((project) => (
                  <ProjectRow
                    key={project.id}
                    project={project}
                    onResume={resumeProject}
                    resuming={resumingProjectId === project.id}
                  />
                ))}
              </div>
            </section>
          </main>
        </section>
      </div>

      <Dialog open={dialogOpen} onOpenChange={(open) => { if (!open && !starting) closeDialog(); }}>
        <DialogContent className="overflow-hidden rounded-[24px] border border-[#d3e3da] bg-[#fbfdfb] p-0 shadow-[0_26px_80px_rgba(32,50,41,0.2)] sm:max-w-[560px] max-h-[90dvh] flex flex-col gap-0">
          <div className="shrink-0 border-b border-[#e4eee8] bg-[linear-gradient(135deg,#ffffff_0%,#f2f8f4_100%)] px-6 pb-5 pt-6">
            <DialogHeader className="space-y-3 text-left">
              <div className="flex items-start gap-3">
                <div className="flex h-11 w-11 shrink-0 items-center justify-center rounded-2xl border border-[#bfe4cd] bg-white text-[#32754c] shadow-[0_14px_28px_rgba(63,119,79,0.16)]">
                  <Sparkles className="h-5 w-5" />
                </div>
                <div className="min-w-0">
                  <DialogTitle className="text-[22px] font-bold tracking-normal text-slate-950">启动一键 CVE</DialogTitle>
                  <DialogDescription className="mt-1 text-sm leading-6 text-slate-600">
                    选择目标漏洞数量，系统会持续搜索、导入并审计 GitHub 项目，直到累计发现数达到目标或候选耗尽。新项目使用只读多 Agent 协作，候选需复核；代码准备完成后自动打开首个项目的探索链路。
                  </DialogDescription>
                </div>
              </div>
            </DialogHeader>
          </div>

          <div
            role="region"
            aria-label="启动配置表单"
            tabIndex={0}
            className="min-h-0 flex-1 overflow-y-auto overscroll-contain"
          >
          <fieldset disabled={starting} className="min-w-0 space-y-4 border-0 px-6 py-5">
            <div className="rounded-[18px] border border-[#dbe8e1] bg-white p-4 shadow-[0_12px_32px_rgba(53,74,62,0.08)]">
              <div className="mb-2 flex items-center justify-between gap-3">
                <label className="text-sm font-semibold text-slate-900">目标漏洞数量</label>
                <span className="rounded-full border border-[#d8e6de] bg-[#f7fbf8] px-2.5 py-1 text-xs font-medium text-[#5f7567]">
                  1-10
                </span>
              </div>
              <Input
                type="number"
                min={TARGET_COUNT_MIN}
                max={TARGET_COUNT_MAX}
                step={1}
                inputMode="numeric"
                value={targetCount}
                onChange={(event) => {
                  setTargetCount(event.target.value);
                  setTargetCountError("");
                }}
                className="h-12 rounded-2xl border-[#cfded5] bg-[#fbfdfb] text-base font-semibold text-slate-950 shadow-inner focus-visible:ring-[#6d9a76]"
                placeholder="输入 1-10 之间的整数"
              />
              <div className={`mt-2 text-xs ${targetCountError ? "text-red-600" : "text-slate-500"}`}>
                {targetCountError || "仅支持 1-10 之间的整数"}
              </div>
            </div>

            <div className="rounded-[18px] border border-[#cfe3d6] bg-[linear-gradient(135deg,#f8fcf9_0%,#eef7f1_100%)] p-4 shadow-[0_12px_32px_rgba(53,74,62,0.08)]">
              <div className="flex min-h-12 items-center justify-between gap-4">
                <div className="flex min-w-0 items-center gap-3">
                  <div className="flex h-10 w-10 shrink-0 items-center justify-center rounded-2xl border border-[#c6e6d0] bg-white text-[#397a52]">
                    <BadgeCheck className="h-5 w-5" />
                  </div>
                  <div className="whitespace-nowrap text-sm font-semibold text-slate-950">
                    优先审计 GitHub 有 Security Advisory 的项目
                  </div>
                </div>
                <Switch
                  checked={preferSecurityAdvisory}
                  onCheckedChange={setPreferSecurityAdvisory}
                  className="shrink-0"
                />
              </div>
            </div>

            <div className="rounded-[18px] border border-[#dbe8e1] bg-white p-4 shadow-[0_12px_32px_rgba(53,74,62,0.08)]">
              <div className="mb-2 flex items-center justify-between gap-3">
                <label className="text-sm font-semibold text-slate-900">初始提示词（可选）</label>
                <span className="rounded-full border border-[#d8e6de] bg-[#f7fbf8] px-2.5 py-1 text-xs font-medium text-[#5f7567]">
                  {promptLength}/4000
                </span>
              </div>
              <textarea
                aria-invalid={Boolean(promptError)}
                value={userPrompt}
                onChange={(event) => setUserPrompt(event.target.value)}
                rows={5}
                placeholder="描述本次想挖的方向和要求，例如：&#10;· 这次专注 Web 后台管理系统的鉴权绕过和越权&#10;· 重点看文件上传、模板渲染、命令执行相关代码&#10;· 必须是未授权攻击者能从外部触发的问题"
                className="w-full resize-y rounded-2xl border border-[#cfded5] bg-[#fbfdfb] p-3 text-sm leading-6 text-slate-900 shadow-inner outline-none transition focus:border-[#6d9a76] focus:ring-2 focus:ring-[#6d9a76]/30"
              />
              {promptError && <p role="alert" className="mt-1 text-xs text-red-600">{promptError}</p>}
              <div className="mt-2 text-xs text-slate-500">
                这段内容会保存为本批次的补充要求，传入每个项目首轮 Finding 消息。模型遵循情况需要结合执行记录核对。
              </div>
            </div>

            <div className="rounded-[18px] border border-[#dbe8e1] bg-white p-4 shadow-[0_12px_32px_rgba(53,74,62,0.08)]">
              <div className="mb-3 text-sm font-semibold text-slate-900">挖掘约束（可选）</div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">项目 star 下限</label>
                  <Input
                    type="number"
                    min={0}
                    value={minStars}
                    onChange={(event) => setMinStars(event.target.value)}
                    placeholder="默认 1000"
                    className="h-10 rounded-xl border-[#cfded5] bg-[#fbfdfb] text-sm"
                  />
                  {starsError && <p role="alert" className="mt-1 text-xs text-red-600">{starsError}</p>}
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">项目语言</label>
                  <Input
                    value={filterLanguage}
                    onChange={(event) => setFilterLanguage(event.target.value)}
                    placeholder="如 python / javascript"
                    className="h-10 rounded-xl border-[#cfded5] bg-[#fbfdfb] text-sm"
                  />
                  {languageError && <p role="alert" className="mt-1 text-xs text-red-600">{languageError}</p>}
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">CVSS 下限</label>
                  <Input
                    type="number"
                    min={0}
                    max={10}
                    step={0.1}
                    value={minCvss}
                    onChange={(event) => setMinCvss(event.target.value)}
                    placeholder="如 7.0"
                    className="h-10 rounded-xl border-[#cfded5] bg-[#fbfdfb] text-sm"
                  />
                  {scoreError && <p role="alert" className="mt-1 text-xs text-red-600">{scoreError}</p>}
                </div>
                <div>
                  <label className="mb-1 block text-xs font-medium text-slate-600">最低漏洞等级</label>
                  <select
                    value={minSeverity}
                    onChange={(event) => setMinSeverity(event.target.value)}
                    className="h-10 w-full rounded-xl border border-[#cfded5] bg-[#fbfdfb] px-3 text-sm text-slate-900 outline-none focus:border-[#6d9a76]"
                  >
                    <option value="">不限</option>
                    <option value="critical">仅 Critical</option>
                    <option value="high">High 及以上</option>
                    <option value="medium">Medium 及以上</option>
                    <option value="low">Low 及以上</option>
                  </select>
                </div>
              </div>
              <div className="mt-3">
                <label className="mb-1 block text-xs font-medium text-slate-600">
                  关键词（逗号分隔，会同时用于搜索和审计聚焦）
                </label>
                <Input
                  value={filterKeywords}
                  onChange={(event) => setFilterKeywords(event.target.value)}
                  placeholder="如 upload, template, auth"
                  className="h-10 rounded-xl border-[#cfded5] bg-[#fbfdfb] text-sm"
                />
                {keywordError && <p role="alert" className="mt-1 text-xs text-red-600">{keywordError}</p>}
              </div>
            </div>
          </fieldset>
          </div>

          <DialogFooter className="shrink-0 border-t border-[#e4eee8] bg-white/90 px-6 py-4">
            <Button
              variant="outline"
              className="h-11 rounded-2xl border-[#d7e4dc] bg-white px-5 shadow-sm"
              onClick={closeDialog}
              disabled={starting}
            >
              取消
            </Button>
            <Button
              className="h-11 rounded-2xl bg-[#5e7a63] px-6 text-white shadow-[0_12px_26px_rgba(80,112,86,0.28)] hover:bg-[#4e6a55]"
              onClick={startBatch}
              disabled={starting || invalid}
            >
              {starting ? <Loader2 className="h-4 w-4 animate-spin" /> : <Play className="h-4 w-4" />}
              {starting ? "提交中…" : "启动"}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

function MetricTile({
  label,
  value,
  icon,
  tone = "slate",
}: {
  label: string;
  value: number;
  icon: ReactNode;
  tone?: "slate" | "red" | "emerald";
}) {
  const toneClass = {
    slate: "border-[#d7e4dc] bg-white/94 text-[#5e7a63]",
    red: "border-red-100 bg-red-50/90 text-red-700",
    emerald: "border-emerald-100 bg-emerald-50/90 text-emerald-700",
  }[tone];

  return (
    <div className={`rounded-[22px] border px-4 py-4 shadow-[0_14px_34px_rgba(61,85,75,0.07)] backdrop-blur ${toneClass}`}>
      <div className="flex items-center justify-between">
        <span className="text-xs font-semibold text-slate-500">{label}</span>
        {icon}
      </div>
      <div className="mt-2 text-3xl font-bold text-slate-950">{value}</div>
    </div>
  );
}

function InteractiveProgress({ value, active }: { value: number; active: boolean }) {
  return (
    <div className="space-y-2">
      <div className="relative h-3 overflow-hidden rounded-full border border-[#cfddd5] bg-[#edf4ef]">
        <div
          className={`h-full rounded-full bg-[linear-gradient(90deg,#6b8b72,#8eb89a,#6b8b72)] transition-all duration-700 ${
            active ? "bg-[length:200%_100%] animate-pulse" : ""
          }`}
          style={{ width: `${Math.max(value, active ? 8 : 0)}%` }}
        />
        {active && (
          <div className="absolute inset-0 bg-[linear-gradient(110deg,transparent,rgba(255,255,255,0.68),transparent)] opacity-60 [animation:one-click-cve-sweep_1.8s_linear_infinite]" />
        )}
      </div>
      <div className="flex items-center justify-between text-xs text-slate-500">
        <span>{active ? "任务进行中" : "进度"}</span>
        <span className="font-semibold text-[#5e7a63]">{value}%</span>
      </div>
      <style>{`
        @keyframes one-click-cve-sweep {
          0% { transform: translateX(-100%); }
          100% { transform: translateX(100%); }
        }
      `}</style>
    </div>
  );
}

function ProjectRow({
  project,
  onResume,
  resuming,
}: {
  project: OneClickCveProject;
  onResume: (project: OneClickCveProject) => void | Promise<void>;
  resuming: boolean;
}) {
  const canViewFindings = project.findings_count > 0;
  const resumeState = (() => {
    if (project.resume_status === "queued") {
      return { label: "排队中", className: "border-amber-200 bg-amber-50 text-amber-800" };
    }
    if (project.resume_status === "running") {
      const attempt = Number(project.resume_attempt || 0);
      const maxAttempts = Number(project.resume_max_attempts || 6);
      return {
        label: attempt > 1 ? `重试第 ${attempt}/${maxAttempts} 次` : "审计中",
        className: "border-sky-200 bg-sky-50 text-sky-800",
      };
    }
    if (project.resume_status === "resumable_failed" || project.resume_status === "enqueue_failed") {
      return { label: "恢复失败", className: "border-red-200 bg-red-50 text-red-700" };
    }
    return null;
  })();

  return (
    <div className="px-5 py-4 transition hover:bg-[#f8fbf9]">
      <div className="grid gap-4 2xl:grid-cols-[minmax(0,1fr)_auto] 2xl:items-center">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <a
              href={project.repository_url}
              target="_blank"
              rel="noreferrer"
              className="inline-flex min-w-0 items-center gap-2 text-base font-bold text-slate-950 hover:text-[#5e7a63]"
            >
              <Github className="h-4 w-4 shrink-0" />
              <span className="truncate">{project.github_full_name}</span>
              <ExternalLink className="h-3.5 w-3.5 shrink-0" />
            </a>
            <span className={`rounded-full border px-2.5 py-1 text-xs ${statusClass(project.status)}`}>{statusLabel(project.status)}</span>
            <Badge className={`rounded-full ${projectSignalClass(project)}`}>{projectSignal(project)}</Badge>
          </div>
          <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-500">
            <span className="inline-flex items-center gap-1">
              <Star className="h-3.5 w-3.5" />
              {formatStars(project.stars)}
            </span>
            <span className="inline-flex items-center gap-1">
              <GitBranch className="h-3.5 w-3.5" />
              {project.default_branch || "main"}
            </span>
            <span>Version {project.version_label || project.default_branch || "unknown"}</span>
            {project.language && <span>{project.language}</span>}
            <span>更新 {formatTime(project.pushed_at)}</span>
          </div>
          {project.description && <div className="mt-2 line-clamp-2 text-sm leading-6 text-slate-600">{project.description}</div>}
          {resumeState && (
            <div className={`mt-2 inline-flex items-center gap-2 rounded-full border px-3 py-1 text-xs font-semibold ${resumeState.className}`}>
              {(project.resume_status === "queued" || project.resume_status === "running") && <Loader2 className="h-3.5 w-3.5 animate-spin" />}
              {resumeState.label}
            </div>
          )}
          {project.error_message && <div className="mt-2 rounded-xl border border-red-100 bg-red-50 px-3 py-2 text-sm leading-6 text-red-600">{project.error_message}</div>}
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2 rounded-2xl border border-[#dce8e1] bg-[#fbfdfb] p-2 shadow-[0_10px_26px_rgba(61,85,75,0.06)]">
          <div className="flex h-12 min-w-[72px] flex-col items-center justify-center rounded-xl border border-red-100 bg-red-50 px-3 text-center">
            <div className="text-[11px] font-semibold text-red-500">漏洞</div>
            <div className="text-xl font-bold leading-5 text-red-700">{project.findings_count}</div>
          </div>
          {canViewFindings && (
            <Button asChild variant="outline" size="sm" className="h-12 rounded-xl border-[#cdded4] bg-white px-3 text-[#365944] hover:bg-[#f1f7f3] hover:text-[#365944]">
              <Link to={vulnerabilityLink(project)}>
                <Eye className="h-4 w-4" />
                查看漏洞
              </Link>
            </Button>
          )}
          {project.project_id && (
            <Button asChild variant="outline" size="sm" className="h-12 rounded-xl border-[#d6e3dc] bg-white px-3 hover:bg-[#f6faf7]">
              <Link to={`/projects/${project.project_id}`}>
                <Github className="h-4 w-4" />
                项目
              </Link>
            </Button>
          )}
          {project.agent_task_id && <Button asChild variant="outline" size="sm" className="h-12 rounded-xl border-emerald-300 bg-emerald-50 px-3">
            <Link to={`/agent-audit/${project.agent_task_id}/collaboration`}><Eye className="h-4 w-4" />探索链路与引导</Link>
          </Button>}
          {!project.agent_task_id && <span className="px-2 text-xs text-slate-500">代码准备完成后显示协作链路</span>}
          {project.agent_task_id && (
            <Button asChild variant="outline" size="sm" className="h-12 rounded-xl border-[#d6e3dc] bg-white px-3 hover:bg-[#f6faf7]">
              <Link to={`/agent-audit/${project.agent_task_id}`}>
                <FileSearch className="h-4 w-4" />
                审计
              </Link>
            </Button>
          )}
          {project.agent_task_id && project.can_resume && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="h-12 rounded-xl border-amber-200 bg-amber-50 px-3 text-amber-800 hover:bg-amber-100"
              disabled={resuming}
              onClick={() => void onResume(project)}
            >
              {resuming ? <Loader2 className="h-4 w-4 animate-spin" /> : <RefreshCw className="h-4 w-4" />}
              继续审计
            </Button>
          )}
        </div>
      </div>
    </div>
  );
}
