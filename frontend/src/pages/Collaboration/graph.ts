import type { Edge, Node } from '@xyflow/react';
import type { CollaborationSnapshot } from '@/shared/api/collaboration';

export const kindLabels: Record<string, string> = {
  goal: '审计目标', work_item: '工作项', hypothesis: '假设', fact: '事实', evidence: '证据',
  candidate: '漏洞候选', progress: '关键进展', conclusion: '阶段结论', instruction: '人工引导', knowledge: '案例引用', agent: 'Agent',
};
export const statusLabels: Record<string, string> = {
  recorded: '历史记录', queued: '排队中', open: '待处理', running: '执行中', completed: '已完成', failed: '失败',
  cancelled: '已取消', paused: '已暂停', pausing: '等待暂停', cancelling: '正在取消',
  blocked: '受阻', confirmed: '已确认', rejected: '已排除', review_required: '待复核',
  superseded: '已替代', needs_review: '需要继续处理', applied: '已应用', partial: '部分应用',
};
export const relationLabels: Record<string, string> = {
  derived: '派生', depends_on: '依赖', assigned: '分派', produced: '产出', supports: '支持',
  refutes: '反证', verifies: '验证', supersedes: '替代',
};
export const kindColors: Record<string, string> = {
  goal: '#64748b', work_item: '#10b981', hypothesis: '#6366f1', fact: '#059669', evidence: '#0891b2',
  candidate: '#e11d48', progress: '#9333ea', conclusion: '#d97706', instruction: '#2563eb', knowledge: '#7c3aed', agent: '#4f46e5',
};
export type AuditNodeData = {
  title: string; kind: string; status: string; content: string; agentName?: string; version?: number;
  [key: string]: unknown;
};
export type AuditNode = Node<AuditNodeData, 'audit'>;

export function graphFromSnapshot(snapshot: CollaborationSnapshot): { nodes: AuditNode[]; edges: Edge[] } {
  if (!snapshot.run) return { nodes: [], edges: [] };
  const names = new Map(snapshot.agents.map(agent => [agent.id, agent.name]));
  const nodes: AuditNode[] = [{ id: snapshot.run.id, type: 'audit', position: { x: 0, y: 0 },
    data: { title: '项目安全审计', kind: 'goal', status: snapshot.run.status, content: snapshot.legacy ? '已有会话、工具与事件记录' : '并行协作与证据关系', agentName: '任务入口' } }];
  for (const agent of snapshot.agents) nodes.push({ id: agent.id, type: 'audit', position: { x: 0, y: 0 },
    data: { title: agent.name, kind: 'agent', status: agent.status, content: agent.summary || agent.work.objective || '', agentName: agent.role } });
  for (const entry of snapshot.entries) nodes.push({ id: entry.id, type: 'audit', position: { x: 0, y: 0 },
    data: { title: entry.title, kind: entry.kind, status: entry.status, content: entry.content,
      agentName: names.get(entry.agent_id || ''), version: entry.version } });
  const ids = new Set(nodes.map(node => node.id));
  const edges: Edge[] = snapshot.relations.filter(edge => ids.has(edge.source_id) && ids.has(edge.target_id)).map(edge => ({
    id: edge.id, source: edge.source_id, target: edge.target_id, type: 'smoothstep',
    label: relationLabels[edge.kind] || edge.kind,
    style: { stroke: edge.kind === 'refutes' ? '#ef4444' : edge.kind === 'supports' ? '#06b6d4' : edge.kind === 'assigned' ? '#6366f1' : '#94a3b8', strokeWidth: 1.5 },
    labelStyle: { fontSize: 10 }, animated: false,
  }));
  return { nodes, edges };
}
