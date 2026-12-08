/**
 * Agent 的 API（後端 `routes_agent.py`）：設定、金鑰、執行紀錄、模型轉送。純 fetch 與 wire 型別。
 * 這些請求不帶 agent 的金鑰（`agentHeader.ts` 跳過 `/api/v1/agent/`）—— 是介面在管 agent。
 */

import type { StandardRoi } from './runnerModel';

const API = '/api/v1';

export class AgentApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly code: string | null,
  ) {
    super(message);
    this.name = 'AgentApiError';
  }
}

async function call<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`${API}${path}`, init);
  if (!r.ok) {
    let message = `HTTP ${r.status}`;
    let code: string | null = null;
    try {
      const body = (await r.json()) as { detail?: { message?: string; code?: string; problems?: string[] } | string; message?: string; code?: string };
      const d = body.detail;
      code = (typeof d === 'object' ? d?.code : undefined) ?? body.code ?? null;
      message = typeof d === 'string' ? d : (d?.problems?.join('; ') ?? d?.message ?? body.message ?? message);
    } catch {
      /* 非 JSON */
    }
    throw new AgentApiError(message, r.status, code);
  }
  return (r.status === 204 ? undefined : await r.json()) as T;
}

const json = (method: string, body: unknown): RequestInit => ({ method, headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });

export interface ProfilePublic {
  readonly id: string;
  readonly name: string;
  readonly model: string;
  readonly vision: boolean;
  readonly local: boolean;
  readonly min_role: string;
}

export interface Budgets {
  readonly steps_per_roi: number;
  readonly max_rois: number;
  readonly max_calls: number;
  readonly max_minutes: number;
  readonly max_reasoning_chars: number;
  readonly max_tokens: number;
  /** 瀏覽器裡的執行多久沒回報就記成停止（分鐘）。 */
  readonly stale_minutes: number;
}

export interface GroupMeta {
  readonly id: string;
  readonly label: string;
}

export interface AgentConfig {
  readonly enabled: boolean;
  readonly profiles: readonly ProfilePublic[];
  readonly permissions: Readonly<Record<string, string>>;
  readonly danger: Readonly<Record<string, boolean>>;
  readonly budgets: Budgets;
  readonly groups: readonly GroupMeta[];
  readonly danger_groups: readonly GroupMeta[];
}

export type RunStatus = 'running' | 'paused' | 'review' | 'done' | 'stopped' | 'failed';

export interface RunRecord {
  readonly run_id: string;
  readonly owner: string;
  readonly case_id: string | null;
  readonly study_id: string | null;
  readonly profile_id: string;
  readonly profile_name: string;
  readonly model: string;
  readonly mode: 'copilot' | 'autopilot';
  /** browser：副駕駛／對話（人的分頁裡）；mcp：外部 agent 經 Agent 專用通道；server：舊的伺服器端執行（只剩紀錄）。 */
  readonly runner: 'browser' | 'mcp' | 'server';
  readonly kind: 'contour' | 'chat';
  readonly summary: string;
  readonly label: string;
  readonly status: RunStatus;
  readonly created_at: string;
  readonly updated_at: string;
  readonly ended_at: string | null;
  readonly calls: number;
  readonly stats: Record<string, unknown>;
  readonly plan: unknown[];
  readonly report: Record<string, unknown>;
  readonly error: string | null;
}

/** 「復原這次執行」的結果（也記在 `run.stats.reverted`）。 */
export interface RevertResult {
  readonly at: string;
  readonly by: string;
  readonly deleted: string[];
  readonly reverted: string[];
  readonly skipped: { structure_id: string; name: string; reason: 'approved' | 'human_edited' | 'not_editable' | 'no_earlier_version' }[];
}

/** 稽核裡經 agent 的一筆寫入。 */
export interface ActivityEvent {
  readonly at: string;
  readonly user: string;
  readonly action: string;
  readonly object_type: string | null;
  readonly object_id: string | null;
  readonly detail: { via?: string; agent_run?: string | null; agent_token?: string };
}

export interface StepRecord {
  readonly run_id: string;
  readonly seq: number;
  readonly at: string;
  readonly kind: string;
  readonly payload: Record<string, unknown>;
  readonly has_image: boolean;
}

export interface TokenRecord {
  readonly token_id: string;
  readonly owner_user_id: string;
  readonly owner_username: string;
  readonly label: string;
  readonly kind: 'personal' | 'run';
  readonly role_cap: string;
  readonly read_only: boolean;
  readonly created_at: string;
  readonly expires_at: string;
  readonly revoked_at: string | null;
  readonly last_used_at: string | null;
  readonly active: boolean;
}

export interface ProfileAdmin {
  id: string;
  name: string;
  kind?: 'openai';
  base_url: string;
  model: string;
  api_key: string;
  vision: boolean;
  local: boolean;
  enabled: boolean;
  min_role: string;
  temperature: number;
  timeout_s: number;
  extra: Record<string, unknown>;
}

export interface AgentSettings {
  enabled: boolean;
  profiles: ProfileAdmin[];
  permissions: Record<string, string>;
  danger: Record<string, boolean>;
  budgets: Record<string, number>;
}

export interface SettingsResponse {
  readonly config: AgentSettings;
  readonly meta?: { updated_by: string; updated_at: string } | null;
  readonly groups: readonly GroupMeta[];
  readonly danger_groups: readonly GroupMeta[];
  readonly budget_limits: Readonly<Record<string, [number, number]>>;
}

export const agentApi = {
  config: (): Promise<AgentConfig> => call('/agent/config'),
  startRun: (body: {
    profile_id: string;
    mode: 'copilot';
    kind?: 'contour' | 'chat';
    case_id?: string | null;
    study_id?: string | null;
    summary?: string;
    label?: string;
  }): Promise<{ run: RunRecord; token: string; budgets: Budgets; standard_rois?: { site: string; rois: StandardRoi[] } | null; model_rois?: string[] }> => call('/agent/runs', json('POST', body)),
  runs: (q: { case_id?: string | null; mine?: boolean; limit?: number } = {}): Promise<{ items: RunRecord[] }> => {
    const p = new URLSearchParams();
    if (q.case_id) p.set('case_id', q.case_id);
    if (q.mine) p.set('mine', 'true');
    if (q.limit) p.set('limit', String(q.limit));
    return call(`/agent/runs${p.toString() ? `?${p.toString()}` : ''}`);
  },
  run: (id: string): Promise<{ run: RunRecord; steps: StepRecord[] }> => call(`/agent/runs/${encodeURIComponent(id)}`),
  updateRun: (id: string, patch: Partial<Pick<RunRecord, 'status' | 'plan' | 'stats' | 'report' | 'error'>>): Promise<{ run: RunRecord }> =>
    call(`/agent/runs/${encodeURIComponent(id)}`, json('PATCH', patch)),
  addStep: (id: string, body: { kind: string; payload: Record<string, unknown>; image?: string | null }): Promise<StepRecord> =>
    call(`/agent/runs/${encodeURIComponent(id)}/steps`, json('POST', body)),
  steps: (id: string, after = 0): Promise<{ run: RunRecord; items: StepRecord[] }> => call(`/agent/runs/${encodeURIComponent(id)}/steps?after=${after}`),
  stepImageUrl: (id: string, seq: number): string => `${API}/agent/runs/${encodeURIComponent(id)}/steps/${seq}/image`,
  chat: (id: string, messages: unknown[], maxTokens?: number): Promise<{ text: string; reasoning: string; ms: number; runaway: boolean; calls: number }> =>
    call(`/agent/runs/${encodeURIComponent(id)}/chat`, json('POST', { messages, ...(maxTokens ? { max_tokens: maxTokens } : {}) })),
  revert: (id: string): Promise<RevertResult & { run: RunRecord }> => call(`/agent/runs/${encodeURIComponent(id)}/revert`, json('POST', {})),
  activity: (caseId: string): Promise<{ items: ActivityEvent[] }> => call(`/agent/activity?case_id=${encodeURIComponent(caseId)}`),
  tokens: (all = false): Promise<{ items: TokenRecord[] }> => call(`/agent/tokens${all ? '?all=true' : ''}`),
  createToken: (body: { label: string; role_cap?: string; read_only?: boolean; days?: number }): Promise<{ token: string; item: TokenRecord }> =>
    call('/agent/tokens', json('POST', body)),
  revokeToken: (id: string): Promise<void> => call(`/agent/tokens/${encodeURIComponent(id)}`, { method: 'DELETE' }),
  settings: (): Promise<SettingsResponse> => call('/settings/agent'),
  saveSettings: (config: AgentSettings): Promise<SettingsResponse> => call('/settings/agent', json('PUT', config)),
  testProfile: (profile: ProfileAdmin): Promise<{ ok: boolean; text?: string; ms?: number; error?: string; reasoning_chars?: number }> =>
    call('/settings/agent/test', json('POST', { profile })),
};
