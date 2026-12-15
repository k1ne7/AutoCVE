/**
 * Token 用量统计页
 *
 * 展示：今日 / 近 N 天 / 累计用量、每日趋势、按模型分布、按任务明细。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import {
  Activity,
  AlertTriangle,
  ArrowUpRight,
  CalendarDays,
  Coins,
  ListTodo,
  RefreshCw,
  TrendingUp,
} from "lucide-react";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip as RTooltip,
  XAxis,
  YAxis,
} from "recharts";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  getTaskUsage,
  getUsageOverview,
  type TaskUsageItem,
  type UsageOverview,
} from "@/shared/api/tokenUsage";

const RANGE_OPTIONS = [7, 30, 90];

function formatTokens(value: number): string {
  if (!value) return "0";
  if (value >= 1_000_000) return `${(value / 1_000_000).toFixed(2)}M`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)}K`;
  return String(value);
}

function formatFull(value: number): string {
  return (value || 0).toLocaleString();
}

function formatDate(value: string | null): string {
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

interface StatCardProps {
  title: string;
  value: number;
  subtitle: string;
  icon: ReactNode;
  accent: string;
}

function StatCard({ title, value, subtitle, icon, accent }: StatCardProps) {
  return (
    <Card className="relative overflow-hidden">
      <div className={`absolute inset-x-0 top-0 h-1 ${accent}`} />
      <CardHeader className="flex flex-row items-center justify-between pb-2">
        <CardTitle className="text-sm text-muted-foreground">{title}</CardTitle>
        <span className="text-muted-foreground">{icon}</span>
      </CardHeader>
      <CardContent className="pt-0">
        <div className="text-3xl font-bold tracking-tight" title={formatFull(value)}>{formatTokens(value)}</div>
        <p className="mt-1 text-xs text-muted-foreground">{subtitle}</p>
      </CardContent>
    </Card>
  );
}

export default function TokenUsage() {
  const [days, setDays] = useState(30);
  const [overview, setOverview] = useState<UsageOverview | null>(null);
  const [tasks, setTasks] = useState<TaskUsageItem[]>([]);
  const [taskTotal, setTaskTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [allTasks, setAllTasks] = useState(false);
  const latest = useRef(0);

  const load = useCallback(
    async (range: number, currentPage: number) => {
      const request = ++latest.current;
      setLoading(true);
      setError(null);
      try {
        const [overviewData, taskData] = await Promise.all([
          getUsageOverview(range),
          getTaskUsage({ days: allTasks ? undefined : range, page: currentPage, page_size: 10 }),
        ]);
        if (request !== latest.current) return;
        setOverview(overviewData);
        setTasks(taskData.items);
        setTaskTotal(taskData.total);
      } catch (err) {
        if (request !== latest.current) return;
        setError(err instanceof Error ? err.message : "加载用量数据失败");
      } finally {
        if (request === latest.current) setLoading(false);
      }
    },
    [allTasks]
  );

  useEffect(() => {
    void load(days, page);
    return () => { latest.current += 1; };
  }, [days, page, load]);

  const chartData = useMemo(
    () =>
      (overview?.daily ?? []).map((point) => ({
        ...point,
        date: point.date.slice(5),
      })),
    [overview]
  );

  const totalPages = Math.max(1, Math.ceil(taskTotal / 10));

  return (
    <div className="container mx-auto space-y-6 p-6">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-2xl font-bold">
            <Coins className="h-6 w-6 text-amber-500" />
            Token 用量统计
          </h1>
          <p className="mt-1 text-sm text-muted-foreground">
            我的用量 · 包含当前账号下未关联任务的调用
            {overview ? `（按 ${overview.timezone} 时区切分自然日）` : ""}
          </p>
        </div>
        <div className="flex items-center gap-2">
          <div className="flex overflow-hidden rounded-md border border-border">
            {RANGE_OPTIONS.map((option) => (
              <button
                key={option}
                type="button"
                onClick={() => {
                  setPage(1);
                  setDays(option);
                }}
                className={`px-3 py-1.5 text-sm transition-colors ${
                  days === option
                    ? "bg-primary text-primary-foreground"
                    : "bg-transparent hover:bg-muted"
                }`}
              >
                近 {option} 天
              </button>
            ))}
          </div>
          <Button
            variant="outline"
            size="sm"
            onClick={() => void load(days, page)}
            disabled={loading}
          >
            <RefreshCw className={`mr-1.5 h-4 w-4 ${loading ? "animate-spin" : ""}`} />
            刷新
          </Button>
        </div>
      </div>

      {error && (
        <Card className="border-red-300 bg-red-50/60">
          <CardContent className="flex items-center gap-2 pt-4 text-sm text-red-700">
            <AlertTriangle className="h-4 w-4" />
            {error}
          </CardContent>
        </Card>
      )}

      {loading && <p role="status">正在加载用量…</p>}
      {!loading && !error && overview && (
        <>
          <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-4">
            <StatCard
              title="今日消耗"
              value={overview?.today.total ?? 0}
              subtitle={`${formatFull(overview?.today.calls ?? 0)} 次模型调用`}
              icon={<CalendarDays className="h-4 w-4" />}
              accent="bg-emerald-500"
            />
            <StatCard
              title={`近 ${days} 天`}
              value={overview?.range.total ?? 0}
              subtitle={`${formatFull(overview?.range.calls ?? 0)} 次模型调用`}
              icon={<TrendingUp className="h-4 w-4" />}
              accent="bg-sky-500"
            />
            <StatCard
              title="累计消耗"
              value={overview?.all_time.total ?? 0}
              subtitle={`${formatFull(overview?.all_time.calls ?? 0)} 次模型调用`}
              icon={<Activity className="h-4 w-4" />}
              accent="bg-violet-500"
            />
            <StatCard
              title="日均消耗"
              value={
                overview && overview.range.days > 0
                  ? Math.round(overview.range.total / overview.range.days)
                  : 0
              }
              subtitle={`按近 ${days} 天平均`}
              icon={<Coins className="h-4 w-4" />}
              accent="bg-amber-500"
            />
          </div>

          <div className="rounded-lg border p-4 text-sm leading-6">
            <p>合计按每次请求累计输入和输出，包含重复发送的上下文。历史数据可能只覆盖部分阶段；缺失用量和待确认请求均不能视为零消耗。缓存和推理明细已包含在供应商总量内，请勿重复相加。</p>
            {([["今日", overview.today], [`近 ${days} 天`, overview.range], ["累计", overview.all_time]] as const).map(
              ([label, value]) => (
                <p key={label} className="text-muted-foreground">
                  {label}合计 {formatFull(value.total)} · 上报 {formatFull(value.reported)} · 估算 {formatFull(value.estimated)}
                  {" "}· 历史未核实 {formatFull(value.historical)} · 缺失 {value.missing} 次 · 待确认 {value.pending ?? 0} 次 · 失败或中断 {value.failed ?? 0} 次 · 其中未关联任务 {formatFull(value.unassigned)}
                </p>
              )
            )}
          </div>
          <Card>
            <CardHeader>
              <CardTitle className="flex items-center gap-2 text-base">
                <TrendingUp className="h-4 w-4" />
                每日用量趋势
              </CardTitle>
            </CardHeader>
            <CardContent>
              <div className="h-[280px] w-full">
                {chartData.length === 0 ? (
                  <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
                    暂无用量数据
                  </div>
                ) : (
                  <ResponsiveContainer width="100%" height="100%">
                    <AreaChart data={chartData}>
                      <defs>
                        <linearGradient id="tokenGradient" x1="0" y1="0" x2="0" y2="1">
                          <stop offset="5%" stopColor="#0ea5e9" stopOpacity={0.35} />
                          <stop offset="95%" stopColor="#0ea5e9" stopOpacity={0} />
                        </linearGradient>
                      </defs>
                      <CartesianGrid strokeDasharray="3 3" stroke="hsl(var(--border))" />
                      <XAxis dataKey="date" tick={{ fontSize: 12 }} />
                      <YAxis tickFormatter={formatTokens} tick={{ fontSize: 12 }} width={60} />
                      <RTooltip<number, string>
                        formatter={(value: number, name: string) => [
                          formatFull(value),
                          name === "total" ? "总 tokens" : name === "prompt" ? "输入 tokens" : "输出 tokens",
                        ]}
                        labelFormatter={(label, entries) => {
                          const day = entries[0]?.payload;
                          return day ? (
                            <span>
                              {label} · 上报 {formatFull(day.reported)} · 估算 {formatFull(day.estimated)}
                              <br />历史 {formatFull(day.historical)} · 缺失 {day.missing} 次
                            </span>
                          ) : label;
                        }}
                      />
                      <Area
                        type="monotone"
                        dataKey="total"
                        stroke="#0ea5e9"
                        strokeWidth={2}
                        fill="url(#tokenGradient)"
                      />
                    </AreaChart>
                  </ResponsiveContainer>
                )}
              </div>
            </CardContent>
          </Card>

          <div className="grid gap-4 lg:grid-cols-3">
            <Card className="lg:col-span-2">
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <ListTodo className="h-4 w-4" />
                  按任务消耗
                  <Button size="sm" variant="outline" aria-pressed={allTasks} onClick={() => {
                    setPage(1);
                    setAllTasks((value) => !value);
                  }}>
                    {allTasks ? `切回近 ${days} 天` : "全部时间"}
                  </Button>
                </CardTitle>
                <p className="text-xs text-muted-foreground">
                  {allTasks ? "全部时间" : `近 ${days} 天`} · 输入和输出缺少明细时显示 —，累计列覆盖任务全部时间。
                </p>
              </CardHeader>
              <CardContent>
                {tasks.length === 0 ? (
                  <div className="py-10 text-center text-sm text-muted-foreground">
                    该区间内还没有任务用量记录
                  </div>
                ) : (
                  <>
                    <Table>
                      <TableHeader>
                        <TableRow>
                          <TableHead>任务</TableHead>
                          <TableHead>状态</TableHead>
                          <TableHead className="text-right">调用次数</TableHead>
                          <TableHead className="text-right">输入</TableHead>
                          <TableHead className="text-right">输出</TableHead>
                          <TableHead className="text-right">{allTasks ? "合计" : "区间合计"}</TableHead>
                          {!allTasks && <TableHead className="text-right">任务累计</TableHead>}
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {tasks.map((task) => (
                          <TableRow key={task.task_id}>
                            <TableCell className="max-w-[240px]">
                              <Link
                                to={`/agent-audit/${task.task_id}`}
                                className="flex items-center gap-1 truncate hover:text-primary hover:underline"
                                title={task.name}
                              >
                                {task.name}
                                <ArrowUpRight className="h-3 w-3 shrink-0" />
                              </Link>
                              <div className="text-xs text-muted-foreground">
                                {formatDate(task.created_at)}
                              </div>
                            </TableCell>
                            <TableCell>
                              <Badge variant="outline">{task.status}</Badge>
                            </TableCell>
                            <TableCell className="text-right">{formatFull(task.calls)}</TableCell>
                            <TableCell className="text-right">
                              {task.unknown_split ? "—" : formatFull(task.prompt_tokens)}
                            </TableCell>
                            <TableCell className="text-right">
                              {task.unknown_split ? "—" : formatFull(task.completion_tokens)}
                            </TableCell>
                            <TableCell className="text-right font-semibold">
                              {formatFull(task.total_tokens)}
                              <div className="whitespace-nowrap text-xs font-normal text-muted-foreground">
                                上报 {formatFull(task.reported)}
                                {task.estimated > 0 && ` · 估算 ${formatFull(task.estimated)}`}
                                {task.historical > 0 && ` · 历史 ${formatFull(task.historical)}`}
                                {task.missing > 0 && ` · 缺失 ${task.missing} 次`}
                            {task.pending > 0 && ` · 待确认 ${task.pending} 次`}
                            {task.failed > 0 && ` · 失败或中断 ${task.failed} 次`}
                              </div>
                            </TableCell>
                            {!allTasks && <TableCell className="text-right">{formatFull(task.lifetime_tokens)}</TableCell>}
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                    <div className="mt-3 flex items-center justify-between text-sm text-muted-foreground">
                      <span>
                        共 {taskTotal} 个任务，第 {page} / {totalPages} 页
                      </span>
                      <div className="flex gap-2">
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={page <= 1}
                          onClick={() => setPage((value) => Math.max(1, value - 1))}
                        >
                          上一页
                        </Button>
                        <Button
                          variant="outline"
                          size="sm"
                          disabled={page >= totalPages}
                          onClick={() => setPage((value) => Math.min(totalPages, value + 1))}
                        >
                          下一页
                        </Button>
                      </div>
                    </div>
                  </>
                )}
              </CardContent>
            </Card>

            <Card>
              <CardHeader>
                <CardTitle className="flex items-center gap-2 text-base">
                  <Activity className="h-4 w-4" />
                  按模型分布
                </CardTitle>
              </CardHeader>
              <CardContent className="space-y-3">
                {(overview?.by_model ?? []).length === 0 && (
                  <div className="py-6 text-center text-sm text-muted-foreground">暂无数据</div>
                )}
                {(overview?.by_model ?? []).map((item) => {
                  const max = Math.max(
                    1,
                    ...(overview?.by_model ?? []).map((entry) => entry.total)
                  );
                  return (
                    <div key={`${item.provider}-${item.model}`} className="space-y-1">
                      <div className="flex items-center justify-between text-sm">
                        <span className="truncate font-medium" title={`${item.provider} / ${item.model}`}>
                          {item.model}
                        </span>
                        <span className="ml-2 shrink-0 text-muted-foreground">
                          {formatFull(item.total)}
                        </span>
                      </div>
                      <div className="h-1.5 w-full overflow-hidden rounded-full bg-muted">
                        <div
                          className="h-full rounded-full bg-sky-500"
                          style={{ width: `${Math.max(4, (item.total / max) * 100)}%` }}
                        />
                      </div>
                      <div className="text-xs text-muted-foreground">
                        {item.provider} · {formatFull(item.calls)} 次调用
                      </div>
                    </div>
                  );
                })}
              </CardContent>
            </Card>
          </div>
        </>
      )}
    </div>
  );
}
