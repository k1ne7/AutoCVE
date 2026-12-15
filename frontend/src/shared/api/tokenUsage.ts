/**
 * Token 用量统计 API
 */

import { apiClient } from "./serverClient";

interface UsageBreakdown {
  pending: number;
  failed: number;
  reported: number;
  estimated: number;
  historical: number;
  missing: number;
  unknown_split: number;
  unassigned: number;
}

export interface UsageBucket extends UsageBreakdown {
  total: number;
  prompt: number;
  completion: number;
  calls: number;
}

export interface UsageDailyPoint extends UsageBucket {
  date: string;
}

export interface UsageByModel {
  provider: string;
  model: string;
  total: number;
  calls: number;
}

export interface UsageOverview {
  timezone: string;
  today: UsageBucket;
  range: UsageBucket & { days: number };
  all_time: UsageBucket;
  daily: UsageDailyPoint[];
  by_model: UsageByModel[];
}

export interface TaskUsageItem extends UsageBreakdown {
  lifetime_tokens: number;
  task_id: string;
  name: string;
  status: string;
  project_id: string;
  created_at: string | null;
  completed_at: string | null;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  calls: number;
}

export interface TaskUsagePage {
  items: TaskUsageItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface TaskUsageDetail extends UsageBreakdown {
  task_id: string;
  name: string | null;
  status: string;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  calls: number;
  by_agent: { agent_name: string; total: number; calls: number }[];
  by_model: UsageByModel[];
}

export async function getUsageOverview(days = 30): Promise<UsageOverview> {
  const { data } = await apiClient.get<UsageOverview>("/token-usage/overview", {
    params: { days },
  });
  return data;
}

export async function getTaskUsage(params?: {
  days?: number;
  page?: number;
  page_size?: number;
}): Promise<TaskUsagePage> {
  const { data } = await apiClient.get<TaskUsagePage>("/token-usage/tasks", { params });
  return data;
}

export async function getTaskUsageDetail(taskId: string): Promise<TaskUsageDetail> {
  const { data } = await apiClient.get<TaskUsageDetail>(`/token-usage/tasks/${taskId}`);
  return data;
}
