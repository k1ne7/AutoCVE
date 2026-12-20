import { apiClient } from './serverClient';

export interface CollaborationAgent {
  id: string; role: string; name: string; status: string; session_id?: string;
  heartbeat_at?: string; summary: string; generation: number;
  work: { objective?: string; checks?: string[]; scope?: string; review?: Record<string, unknown> };
}
export interface BlackboardEntry {
  id: string; run_id: string; agent_id?: string; kind: string; title: string; content: string;
  status: string; version: number; evidence_refs: string[]; attributes: Record<string, unknown>;
  created_at: string; updated_at: string;
}
export interface CollaborationCommand {
  id: string; kind: string; content: string; status: string; target_id?: string; target_entry_id?: string;
  acknowledgements: Record<string, unknown>; created_at: string;
}
export interface CollaborationSnapshot {
  enabled: boolean; pending?: boolean; legacy?: boolean; notice?: string;
  run: { id: string; task_id: string; status: string; revision: number; settings_snapshot: Record<string, unknown> } | null;
  agents: CollaborationAgent[]; entries: BlackboardEntry[];
  relations: { id: string; source_id: string; target_id: string; kind: string }[];
  commands: CollaborationCommand[];
  usage?: { agent_id: string | null; source: string; tokens: number; requests: number }[];
}
export interface CollaborationEvent {
  id: string; sequence: number; kind: string; entity_id?: string;
  payload: Record<string, unknown>; created_at: string;
}
export async function getCollaboration(taskId: string): Promise<CollaborationSnapshot> {
  return (await apiClient.get(`/collaboration/tasks/${taskId}`)).data;
}
export async function getBlackboardEntry(taskId: string, entryId: string): Promise<{ entry: BlackboardEntry; revisions: unknown[] }> {
  return (await apiClient.get(`/collaboration/tasks/${taskId}/entries/${entryId}`)).data;
}
export async function sendAuditCommand(taskId: string, payload: {
  kind: 'guide' | 'pause' | 'resume' | 'cancel'; content?: string; target_id?: string; target_entry_id?: string;
}): Promise<CollaborationCommand> {
  return (await apiClient.post(`/collaboration/tasks/${taskId}/commands`, {
    ...payload, request_id: crypto.randomUUID(),
  })).data;
}
export async function readCollaborationEvents(taskId: string, after: number, signal: AbortSignal,
  receive: (event: CollaborationEvent) => void): Promise<void> {
  const base = String(apiClient.defaults.baseURL || '/api/v1').replace(/\/$/, '');
  const token = localStorage.getItem('access_token') || sessionStorage.getItem('access_token');
  const response = await fetch(`${base}/collaboration/tasks/${taskId}/events?after=${after}`, {
    signal, headers: { Authorization: `Bearer ${token || ''}` },
  });
  if (!response.ok || !response.body) throw new Error(`实时连接失败 (${response.status})`);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return;
      buffer += decoder.decode(value, { stream: true });
      let boundary: number;
      while ((boundary = buffer.indexOf('\n\n')) >= 0) {
        const block = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const data = block.split('\n').filter(line => line.startsWith('data:')).map(line => line.slice(5).trimStart()).join('\n');
        if (data) receive(JSON.parse(data) as CollaborationEvent);
      }
    }
  } finally { reader.releaseLock(); }
}

export interface KnowledgeCase {
  id: string; title: string; content: string; status: 'draft' | 'published' | 'withdrawn';
  version: number; attributes: Record<string, string>; updated_at: string;
}
export const listKnowledgeCases = async (q = '', skip = 0): Promise<{ items: KnowledgeCase[]; total: number }> =>
  (await apiClient.get('/collaboration/knowledge', { params: { q, skip, limit: 50 } })).data;
export const saveKnowledgeCase = async (payload: Record<string, unknown>, id?: string): Promise<KnowledgeCase> =>
  (await (id ? apiClient.put(`/collaboration/knowledge/${id}`, payload) : apiClient.post('/collaboration/knowledge', payload))).data;

export const getCollaborationHistory = async (taskId: string, sequence: number): Promise<CollaborationSnapshot> =>
  (await apiClient.get(`/collaboration/tasks/${taskId}/history`, { params: { sequence } })).data;
export const restartCollaboration = async (taskId: string): Promise<void> => {
  await apiClient.post(`/agent-tasks/${taskId}/resume`);
};

export async function startReadonlyFollowup(taskId: string, content: string, contextEntryId?: string): Promise<{task_id:string}> {
  return (await apiClient.post(`/collaboration/tasks/${taskId}/followup`, {
    content, context_entry_id: contextEntryId, request_id: crypto.randomUUID(),
  })).data;
}
