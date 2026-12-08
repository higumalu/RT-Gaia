/**
 * 指令層 —— 功能登記成指令，按鈕與 agent 共用同一份。
 *
 * 一個指令＝id、說明、參數 schema（JSON Schema）、功能群（跟後端 `agent/policy.py` 同一組，權限照群走）、
 * 讀或寫、`run(args, api)`。核心登記檢視器的指令（`react/agent/viewerCommands.ts`），plugin 用
 * `registerModule({ commands })` 登記自己的（nnInteractive 的「點」「框」）。
 *
 * agent 只能用登記過的指令；權限（允許／要人確認／不允許、危險群）在執行前由呼叫端查（`commandPermission`），
 * 寫進後端的請求另外由伺服器以 agent 的金鑰再擋一次。
 *
 * 🔴 這個檔不 import React（界線 1）；`run` 拿到的是 `ViewerApi`（面板拿到的同一份）。
 */

import { require_ } from '../geometry';
import { t } from '../i18n';
import type { ViewerApi } from '../panels/api';

/** 跟後端 `rtgaia_core.agent.policy` 的功能群一致。 */
export type CommandGroup =
  | 'case'
  | 'structures'
  | 'plugins'
  | 'dose'
  | 'planning'
  | 'registration'
  | 'library'
  | 'review'
  | 'delete'
  | 'export'
  | 'admin';

export const DANGER_GROUPS: readonly CommandGroup[] = ['review', 'delete', 'export', 'admin'];

export interface CommandSpec<A = Record<string, unknown>, R = unknown> {
  /** `模組.動作`，例：`viewer.goto_slice`、`nninteractive.point`。 */
  readonly id: string;
  readonly title: string;
  /** 給 agent 看的說明（什麼時候用、參數的意思、回什麼）。 */
  readonly description: string;
  /** 參數的 JSON Schema（`type: 'object'`）。 */
  readonly params: Record<string, unknown>;
  readonly group: CommandGroup;
  /** 會改資料（結構、劑量…）；只動畫面的是 false。 */
  readonly write: boolean;
  run(args: A, api: ViewerApi): Promise<R> | R;
}

const commands = new Map<string, CommandSpec>();
const listeners = new Set<() => void>();

export function registerCommand<A, R>(spec: CommandSpec<A, R>): void {
  require_(spec.id.length > 0, 'CM1', t('command id 必填'));
  require_(!commands.has(spec.id), 'CM2', t('command id 重複註冊'), { id: spec.id });
  commands.set(spec.id, spec as unknown as CommandSpec);
  for (const l of listeners) l();
}

export function unregisterCommand(id: string): void {
  if (commands.delete(id)) for (const l of listeners) l();
}

export function hasCommand(id: string): boolean {
  return commands.has(id);
}

export function getCommand(id: string): CommandSpec | null {
  return commands.get(id) ?? null;
}

export function listCommands(): CommandSpec[] {
  return [...commands.values()].sort((a, b) => a.id.localeCompare(b.id));
}

export function subscribeCommands(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function clearCommands(): void {
  commands.clear();
}

/** 指令執行失敗：`code` 給 agent 看（它可以換個做法），`message` 給人看。 */
export class CommandError extends Error {
  constructor(
    readonly code: string,
    message: string,
  ) {
    super(message);
    this.name = 'CommandError';
  }
}

export interface CommandPolicy {
  /** 一般群：`allow`／`confirm`／`deny`（後端 `GET /agent/config` 的 `permissions`）。 */
  readonly permissions: Readonly<Record<string, string>>;
  /** 危險群打開與否（預設關）。 */
  readonly danger: Readonly<Record<string, boolean>>;
}

/** 這個指令 agent 能不能直接用：`allow`、`confirm`（每次要人按允許）、`deny`。只動畫面的指令一律允許。 */
export function commandPermission(spec: Pick<CommandSpec, 'group' | 'write'>, policy: CommandPolicy): 'allow' | 'confirm' | 'deny' {
  if (!spec.write) return 'allow';
  if (DANGER_GROUPS.includes(spec.group)) return policy.danger[spec.group] ? 'confirm' : 'deny';
  const p = policy.permissions[spec.group] ?? 'allow';
  return p === 'deny' ? 'deny' : p === 'confirm' ? 'confirm' : 'allow';
}

/** 執行一個登記過的指令（不查權限 —— 呼叫端先查）。 */
export async function runCommand<R = unknown>(id: string, args: Record<string, unknown>, api: ViewerApi): Promise<R> {
  const spec = commands.get(id);
  if (spec === undefined) throw new CommandError('NO_COMMAND', t('沒有這個指令：{id}', { id }));
  return (await spec.run(args, api)) as R;
}
