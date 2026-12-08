/**
 * Agent 面板背後的狀態（模組變數：面板收起來、換任務都不會丟）。
 *
 * - 開始：`POST /agent/runs` 拿這次執行的金鑰；執行期間分頁的 API 請求帶它（`agentHeader.ts`），伺服器據此把請求
 *   算成 agent 做的（權限、稽核、「AI」標記）。
 * - 指令：先查權限（`commandPermission`）：不允許就告訴 agent；要人確認就在面板問（允許一次／這次都允許／拒絕）。
 * - 暫停：人一動畫面（滑鼠、滾輪、鍵盤在影像上）就暫停、金鑰拿掉 —— 不跟人搶操作；「我來接手」也是暫停。
 * - 結束：執行紀錄記狀態、清單、交代；提示列通知。做完就是做完（不另外要人「審閱完成」）：Agent 做的事靠結構上的「AI」
 *   標記讓人知道，要退回用「過去的執行」的「復原」。
 * - 心跳：執行期間每分鐘回報一次（分頁關了伺服器才知道這次停了）。斷線太久（管理頁設的時間）伺服器會把這次記成停止；
 *   分頁回來後從心跳或下一個請求知道，就停下來、說明原因，不接著做。
 * - 這裡只有副駕駛與對話（人在旁邊）。自動駕駛走 Agent 專用通道：外部 agent 經 MCP 直接用伺服器（`AgentHistory`
 *   看進度、暫停、停止）。
 */

import { commandPermission, getCommand, hasCommand, runCommand, CommandError, type ViewerApi } from '../../core';
import { onAgentTokenRejected, setAgentToken } from '../../core/transport/agentHeader';
import { t } from '../../core/i18n';
import { AgentApiError, agentApi, type AgentConfig, type RunRecord } from './agentApi';
import { ChatSession, type ChatTurn } from './chat';
import { BudgetExceeded, ContourRunner, RunStopped, type AgentIO, type RoiPlan, type RoiState, type RunView } from './runner';

export type ControllerStatus = 'idle' | 'starting' | 'running' | 'paused' | 'ended';

export interface PendingConfirm {
  readonly commandId: string;
  readonly title: string;
  readonly group: string;
  readonly args: Record<string, unknown>;
}

/** 畫面上要標的 agent 動作（病人座標）。 */
export interface AgentMarkWorld {
  readonly world: readonly [number, number, number];
  readonly world2?: readonly [number, number, number];
  /** 套索、塗抹的路徑（病人座標）。 */
  readonly path?: readonly (readonly [number, number, number])[];
  readonly kind: 'include' | 'exclude' | 'box' | 'lasso' | 'scribble';
  readonly positive?: boolean;
  readonly label: string;
}

export interface ControllerState {
  config: AgentConfig | null;
  configError: string | null;
  run: RunRecord | null;
  status: ControllerStatus;
  pausedReason: string | null;
  view: RunView | null;
  chat: ChatTurn[];
  confirm: PendingConfirm | null;
  approve: RoiPlan[] | null;
  marks: AgentMarkWorld[];
  error: string | null;
  /** agent 正在動手（圈 ROI 的執行中；對話時只有處理一句話的期間）—— 畫面標示與「人一動就暫停」看這個。 */
  acting: boolean;
}

const state: ControllerState = {
  config: null,
  configError: null,
  run: null,
  status: 'idle',
  pausedReason: null,
  view: null,
  chat: [],
  confirm: null,
  approve: null,
  marks: [],
  error: null,
  acting: false,
};

const listeners = new Set<() => void>();
let apiRef: ViewerApi | null = null;
let token: string | null = null;
let stopped = false;
/** 為什麼停：預設是人按了停止；伺服器先結束時換成伺服器記的原因。 */
let stopReason: string | null = null;
let resumeWaiters: (() => void)[] = [];
let confirmResolve: ((choice: 'once' | 'always' | 'deny') => void) | null = null;
let approveResolve: ((rois: RoiPlan[]) => void) | null = null;
const alwaysAllowed = new Set<string>();
let runner: ContourRunner | null = null;
let chatSession: ChatSession | null = null;
let lastPlanSync = 0;
/** 「Agent 再試」：重畫前那一次的審閱（重畫完把新的那一列併回去，其他列不會從審閱表消失）。 */
let retryOf: { run: RunRecord; view: RunView } | null = null;
/** 對話模式：agent 正在處理一句話。 */
let chatBusy = false;
let heartbeat: ReturnType<typeof setInterval> | null = null;
const HEARTBEAT_MS = 60_000;

function startHeartbeat(): void {
  stopHeartbeat();
  heartbeat = setInterval(() => {
    const run = state.run;
    if (run === null || (state.status !== 'running' && state.status !== 'paused')) return;
    void agentApi
      .updateRun(run.run_id, {})
      .then((out) => {
        if (out.run.status !== 'running' && out.run.status !== 'paused') endedOnServer(out.run);
      })
      .catch(() => undefined);
  }, HEARTBEAT_MS);
}

/** 伺服器已經把這次執行結束了（例：斷線太久）：停下來、說明原因。 */
function endedOnServer(run: RunRecord): void {
  set({ run, error: t('伺服器已經停掉這次執行：{reason}', { reason: t(run.error ?? run.status) }) });
  stopReason = t(run.error ?? run.status);
  stop();
}

// 分頁送出的請求被拒（伺服器已經結束這次執行）：不等下一次回報，直接照伺服器記的原因停下來
onAgentTokenRejected(() => {
  const run = state.run;
  if (run === null || (state.status !== 'running' && state.status !== 'paused')) return;
  void agentApi
    .run(run.run_id)
    .then((out) => endedOnServer(out.run))
    .catch(() => stop());
});

function stopHeartbeat(): void {
  if (heartbeat !== null) clearInterval(heartbeat);
  heartbeat = null;
}

export function agentState(): Readonly<ControllerState> {
  return state;
}

export function subscribeAgent(l: () => void): () => void {
  listeners.add(l);
  return () => listeners.delete(l);
}

function set(patch: Partial<ControllerState>): void {
  Object.assign(state, patch);
  for (const l of listeners) l();
  apiRef?.commands.repaintOverlays();
}

/** 面板每次 render 交最新的 `ViewerApi`（指令要讀最新的狀態）。 */
export function bindApi(api: ViewerApi): void {
  apiRef = api;
}

/**
 * 給指令的 `ViewerApi`：每次讀都是最新的那一份（指令會等畫面、等存檔，中間 App 重畫過好幾次；拿著舊快照會讀到舊體積）。
 */
const live: ViewerApi = {
  get state() {
    return current().state;
  },
  get commands() {
    return current().commands;
  },
  get overlay() {
    return current().overlay;
  },
  get http() {
    return current().http;
  },
};

function current(): ViewerApi {
  if (apiRef === null) throw new Error(t('檢視器還沒準備好'));
  return apiRef;
}

function api(): ViewerApi {
  current();
  return live;
}

export async function loadConfig(): Promise<void> {
  try {
    set({ config: await agentApi.config(), configError: null });
  } catch (err) {
    set({ configError: (err as Error).message });
  }
}

// ── 暫停、接手、停止 ───────────────────────────────────────────────────────

function release(): void {
  const w = resumeWaiters;
  resumeWaiters = [];
  for (const f of w) f();
}

export function pause(reason: string): void {
  if (state.status !== 'running') return;
  setAgentToken(null);
  set({ status: 'paused', pausedReason: reason });
  if (state.run) void agentApi.updateRun(state.run.run_id, { status: 'paused' }).catch(() => undefined);
}

export function resume(): void {
  if (state.status !== 'paused') return;
  if (chatSession === null || chatBusy) setAgentToken(token);
  set({ status: 'running', pausedReason: null });
  if (state.run) void agentApi.updateRun(state.run.run_id, { status: 'running' }).catch(() => undefined);
  release();
}

export function stop(): void {
  if (state.status !== 'running' && state.status !== 'paused') return;
  stopped = true;
  if (chatSession !== null && !chatBusy) {
    void finish('stopped', null);
    return;
  }
  if (confirmResolve) answerConfirm('deny');
  if (approveResolve) {
    approveResolve([]);
    approveResolve = null;
  }
  release();
  set({ pausedReason: t('停止中…（等這一步做完）') });
}

/** 人在影像上動了（副駕駛不跟人搶操作）。 */
export function userInterfered(): void {
  if (state.status === 'running' && state.acting) pause(t('你動了畫面，Agent 先停下來；按「繼續」讓它接著做'));
}

export function answerConfirm(choice: 'once' | 'always' | 'deny'): void {
  const r = confirmResolve;
  confirmResolve = null;
  set({ confirm: null });
  r?.(choice);
}

export function answerApprove(rois: RoiPlan[]): void {
  const r = approveResolve;
  approveResolve = null;
  set({ approve: null });
  r?.(rois);
}

export function addRoi(plan: RoiPlan): void {
  runner?.addRoi(plan);
}

export function skipRoi(key: string): void {
  runner?.skipRoi(key);
}

// ── IO：runner 經這裡做事 ─────────────────────────────────────────────────

async function gate(): Promise<void> {
  if (stopped) throw new RunStopped(stopReason ?? t('使用者停止了'));
  while (state.status === 'paused') {
    await new Promise<void>((resolve) => resumeWaiters.push(resolve));
    if (stopped) throw new RunStopped(stopReason ?? t('使用者停止了'));
  }
}

async function exec<R>(id: string, args: Record<string, unknown>): Promise<R> {
  const spec = getCommand(id);
  if (spec === null) throw new CommandError('NO_COMMAND', t('沒有這個指令：{id}', { id }));
  const cfg = state.config;
  const perm = cfg ? commandPermission(spec, cfg) : 'allow';
  if (perm === 'deny') throw new CommandError('DENIED', t('管理員沒有開放「{title}」給 Agent', { title: t(spec.title) }));
  if (perm === 'confirm' && !alwaysAllowed.has(spec.group)) {
    const choice = await new Promise<'once' | 'always' | 'deny'>((resolve) => {
      confirmResolve = resolve;
      set({ confirm: { commandId: id, title: spec.title, group: spec.group, args } });
    });
    if (stopped) throw new RunStopped(stopReason ?? t('使用者停止了'));
    if (choice === 'deny') throw new CommandError('DENIED', t('使用者拒絕了「{title}」', { title: t(spec.title) }));
    if (choice === 'always') alwaysAllowed.add(spec.group);
  }
  await gate();
  const out = await runCommand<R>(id, args, api());
  noteMark(id, args);
  return out;
}

function noteMark(id: string, args: Record<string, unknown>): void {
  if (id === 'structure.create' || id === 'viewer.goto_slice') {
    if (id === 'structure.create') set({ marks: [] });
    return;
  }
  const n = String(state.marks.length + 1);
  if (id === 'nninteractive.point' && Array.isArray(args.world)) {
    set({ marks: [...state.marks, { world: args.world as [number, number, number], kind: args.positive === false ? 'exclude' : 'include', label: n }] });
  } else if (id === 'nninteractive.box' && Array.isArray(args.corners)) {
    const [a, b] = args.corners as [number, number, number][];
    if (a && b) set({ marks: [...state.marks, { world: a, world2: b, kind: 'box', positive: args.positive !== false, label: n }] });
  } else if ((id === 'nninteractive.lasso' || id === 'nninteractive.scribble') && Array.isArray(args.points) && args.points.length > 0) {
    const path = args.points as [number, number, number][];
    const kind = id === 'nninteractive.lasso' ? 'lasso' : 'scribble';
    set({ marks: [...state.marks, { world: path[0]!, path, kind, positive: args.positive !== false, label: n }] });
  }
}

/** 回答開頭先替模型寫好的 `{"`（只在它想完卻沒寫 JSON 時用）。 */
const PREFILL = '{"';

async function chat(messages: unknown[]): Promise<{ text: string; reasoning: string; ms: number; runaway: boolean }> {
  const run = state.run;
  if (run === null) throw new RunStopped(t('沒有執行中的 Agent'));
  await gate();
  try {
    const r = await agentApi.chat(run.run_id, messages);
    if (r.text.trim() || r.runaway) return r;
    // 有些模型（例：Inkling）看到一長串指令會當成要用原生的工具呼叫：想完就結束、內容是空的。
    // 再問一次，回答開頭替它寫好 `{"`（llama.cpp、vLLM 會接著寫；不支援的供應商就照舊是空的）
    await gate();
    const again = await agentApi.chat(run.run_id, [...messages, { role: 'assistant', content: PREFILL }]);
    const text = again.text.trim();
    return { ...again, text: !text || text.startsWith('{') ? text : PREFILL + text, ms: r.ms + again.ms };
  } catch (err) {
    if (err instanceof AgentApiError && err.code === 'AGENT_BUDGET') throw new BudgetExceeded(err.message);
    if (err instanceof AgentApiError && err.code === 'RUN_NOT_RUNNING') throw new RunStopped(err.message);
    throw err;
  }
}

/** 紀錄的圖存 JPEG（PNG 刻度圖動輒幾百 KB）。 */
async function toJpeg(url: string): Promise<string> {
  if (!url.startsWith('data:image/png') || typeof document === 'undefined') return url;
  const img = new Image();
  img.src = url;
  await img.decode();
  const c = document.createElement('canvas');
  c.width = img.naturalWidth;
  c.height = img.naturalHeight;
  c.getContext('2d')?.drawImage(img, 0, 0);
  return c.toDataURL('image/jpeg', 0.82);
}

async function log(kind: string, payload: Record<string, unknown>, image?: string | null): Promise<void> {
  const run = state.run;
  if (run === null) return;
  try {
    await agentApi.addStep(run.run_id, { kind, payload, image: image ? await toJpeg(image) : null });
  } catch {
    /* 紀錄失敗不影響流程 */
  }
}

function planWire(view: RunView): unknown[] {
  return view.rois.map((r) => ({
    key: r.key,
    name: r.plan.name,
    type: r.plan.type,
    description: r.plan.description,
    status: r.status,
    structure_id: r.structureId,
    steps: r.steps,
    volume_cc: r.volumeCc,
    note: r.note,
    check: r.check,
  }));
}

function onView(view: RunView): void {
  set({ view });
  const now = Date.now();
  if (state.run && now - lastPlanSync > 3000) {
    lastPlanSync = now;
    void agentApi.updateRun(state.run.run_id, { plan: planWire(view), stats: { phase: view.phase, planning: view.planning } }).catch(() => undefined);
  }
}

function io(): AgentIO {
  return {
    chat: (messages) => chat(messages),
    exec: (id, args) => exec(id, args),
    hasCommand: (id) => hasCommand(id),
    log,
    gate,
    approvePlan: (rois) =>
      new Promise<RoiPlan[]>((resolve) => {
        approveResolve = resolve;
        set({ approve: rois });
      }),
    emit: onView,
  };
}

// ── 開始 ─────────────────────────────────────────────────────────────────

export interface StartOptions {
  readonly profileId: string;
  readonly kind: 'contour' | 'chat';
  readonly summary: string;
  readonly label?: string;
  /** 只畫這幾個、不問計畫（「Agent 再試」）。 */
  readonly preset?: readonly RoiPlan[];
  /** 圈完接著做計畫（處方、條件、最佳化、劑量）。 */
  readonly plan?: boolean;
}

function reset(): void {
  stopped = false;
  stopReason = null;
  resumeWaiters = [];
  alwaysAllowed.clear();
  confirmResolve = null;
  approveResolve = null;
  runner = null;
  chatSession = null;
  chatBusy = false;
  lastPlanSync = 0;
  retryOf = null;
  stopHeartbeat();
}

export async function start(opts: StartOptions): Promise<void> {
  if (state.status === 'running' || state.status === 'paused' || state.status === 'starting') return;
  const a = api();
  const previous = opts.preset && state.status === 'ended' && state.run && state.view ? { run: state.run, view: state.view } : null;
  reset();
  retryOf = previous;
  set({ status: 'starting', error: null, view: null, chat: [], marks: [], confirm: null, approve: null, pausedReason: null, run: null });
  // 權限、預算可能在面板打開之後被管理員改過：每次開始重讀
  await loadConfig();
  let started;
  try {
    started = await agentApi.startRun({
      profile_id: opts.profileId,
      mode: 'copilot',
      kind: opts.kind,
      case_id: a.state.caseId,
      study_id: a.state.studyId,
      summary: opts.summary,
      label: opts.label ?? '',
    });
  } catch (err) {
    set({ status: 'idle', error: (err as Error).message });
    return;
  }
  token = started.token;
  set({ run: started.run, status: 'running' });
  startHeartbeat();
  const budgets = started.budgets;
  if (opts.kind === 'chat') {
    // 對話：只有 agent 在處理一句話的期間請求才算它的（兩句之間是人在用）
    chatSession = new ChatSession(io(), (turns) => set({ chat: turns }));
    if (opts.summary.trim()) await say(opts.summary);
    return;
  }
  setAgentToken(token);
  set({ acting: true });
  runner = new ContourRunner(io(), {
    summary: opts.summary,
    stepsPerRoi: budgets.steps_per_roi,
    maxRois: budgets.max_rois,
    standard: started.standard_rois ?? null,
    modelRois: started.model_rois ?? [],
    ...(opts.preset ? { preset: opts.preset } : {}),
    ...(opts.plan && !opts.preset ? { plan: true } : {}),
  });
  const view = await runner.run();
  await finish(view.outcome === 'review' ? 'done' : view.outcome === 'failed' ? 'failed' : 'stopped', view);
}

async function finish(status: 'stopped' | 'failed' | 'done', view: RunView | null): Promise<void> {
  setAgentToken(null);
  stopHeartbeat();
  const run = state.run;
  set({ status: 'ended', pausedReason: null, confirm: null, approve: null, marks: [], acting: false });
  if (run === null) return;
  try {
    const out = await agentApi.updateRun(run.run_id, {
      status,
      ...(view ? { plan: planWire(view), report: (view.report ?? {}) as Record<string, unknown>, stats: { phase: view.phase, planning: view.planning } } : {}),
      error: view?.error ?? null,
    });
    set({ run: out.run });
  } catch (err) {
    if (err instanceof AgentApiError && err.code === 'RUN_ENDED') {
      // 伺服器先結束了這次（例：斷線太久）：照伺服器記的原因說
      const fresh = await agentApi.run(run.run_id).catch(() => null);
      if (fresh) set({ run: fresh.run, error: t('伺服器已經停掉這次執行：{reason}', { reason: t(fresh.run.error ?? fresh.run.status) }) });
    } else {
      set({ error: (err as Error).message });
    }
  }
  if (retryOf !== null && view !== null && status === 'done') await mergeRetry(retryOf, view);
  retryOf = null;
  // agent 改過人畫的結構 → 清單上的「AI 改過」標記要重讀才看得到
  void apiRef?.commands.refreshStructures().catch(() => undefined);
  if (view && apiRef) {
    const n = view.rois.filter((r) => r.structureId !== null).length;
    const look = view.rois.filter((r) => r.status === 'check' || r.status === 'confirm' || r.status === 'failed').length;
    apiRef.commands.setNotice(
      status === 'done' ? t('Agent 圈完了 {n} 個結構，{look} 個要你看（Agent 面板的審閱表）', { n, look }) : t('Agent 停了：{reason}', { reason: view.error ?? status }),
    );
  }
}

/**
 * 重畫完：新畫的那一列排在原本那一列後面、回到原本那一次的審閱（舊的那個結構還在，要不要刪由人決定）；
 * 重畫的這一次記成「併回去了」。
 */
async function mergeRetry(prev: { run: RunRecord; view: RunView }, retry: RunView): Promise<void> {
  const rois = [...prev.view.rois];
  for (const r of retry.rois) {
    if (r.structureId === null) continue;
    const fresh: RoiState = { ...r, key: `retry-${r.structureId}` };
    const at = rois.map((x) => x.plan.name).lastIndexOf(r.plan.name);
    if (at >= 0) rois.splice(at + 1, 0, fresh);
    else rois.push(fresh);
  }
  const merged: RunView = { ...prev.view, rois };
  const retryRun = state.run;
  let run = prev.run;
  try {
    if (retryRun !== null && retryRun.run_id !== prev.run.run_id) {
      await agentApi.updateRun(retryRun.run_id, { status: 'done', stats: { ...retryRun.stats, merged_into: prev.run.run_id } });
    }
    run = (await agentApi.updateRun(prev.run.run_id, { plan: planWire(merged) })).run;
  } catch (err) {
    set({ error: (err as Error).message });
  }
  set({ run, view: merged });
}

/** 對話模式：使用者說一句。 */
export async function say(text: string): Promise<void> {
  if (chatSession === null || state.status !== 'running' || chatBusy) return;
  chatBusy = true;
  set({ acting: true });
  setAgentToken(token);
  try {
    await chatSession.say(text);
  } catch (err) {
    if (err instanceof RunStopped || err instanceof BudgetExceeded) {
      chatBusy = false;
      await finish('stopped', null);
      return;
    }
    set({ error: (err as Error).message });
  } finally {
    chatBusy = false;
    set({ acting: false });
    if (state.status === 'running') setAgentToken(null);
  }
}

/** 對話模式結束。 */
export async function endChat(): Promise<void> {
  if (chatSession !== null) await finish('done', null);
}

/** 換病例：執行中的停下來。 */
export function onCaseChanged(): void {
  if (state.status === 'running' || state.status === 'paused') stop();
}
