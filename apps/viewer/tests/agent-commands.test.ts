/**
 * 指令層（`core/commands/registry.ts`）、agent 金鑰的請求標頭（`agentHeader.ts`）、給 agent 看的圖的座標換算（`image.ts`）。
 */

import { afterEach, describe, expect, it, vi } from 'vitest';

import { clearCommands, commandPermission, CommandError, getCommand, listCommands, registerCommand, runCommand, type CommandSpec } from '../src/core/commands/registry';
import { currentAgentToken, installAgentFetch, needsAgentHeader, onAgentTokenRejected, setAgentToken } from '../src/core/transport/agentHeader';
import { canvasToRuler, fitSize, rulerToCanvas } from '../src/react/agent/image';
import { gotoShownSlice, shownSlice, VIEWER_COMMANDS } from '../src/react/agent/viewerCommands';
import type { ViewerApi } from '../src/core';

const spec = (id: string, extra: Partial<CommandSpec> = {}): CommandSpec => ({
  id,
  title: id,
  description: '',
  params: { type: 'object' },
  group: 'structures',
  write: true,
  run: (args) => ({ echo: args }),
  ...extra,
});

describe('指令登記', () => {
  afterEach(() => clearCommands());

  it('登記、列出（依 id 排序）、執行；重複 id 拋例外；沒有的指令丟 CommandError', async () => {
    registerCommand(spec('b.two'));
    registerCommand(spec('a.one'));
    expect(listCommands().map((c) => c.id)).toEqual(['a.one', 'b.two']);
    expect(() => registerCommand(spec('a.one'))).toThrow();
    await expect(runCommand('a.one', { x: 1 }, {} as ViewerApi)).resolves.toEqual({ echo: { x: 1 } });
    await expect(runCommand('nope', {}, {} as ViewerApi)).rejects.toBeInstanceOf(CommandError);
    expect(getCommand('b.two')?.group).toBe('structures');
  });

  it('權限：只動畫面的一律允許；一般群照設定；危險群預設不行、打開了也每次要人確認', () => {
    const policy = { permissions: { structures: 'allow', dose: 'confirm', plugins: 'deny' }, danger: { review: false, delete: true } };
    expect(commandPermission({ group: 'structures', write: false }, policy)).toBe('allow');
    expect(commandPermission({ group: 'plugins', write: false }, policy)).toBe('allow');
    expect(commandPermission({ group: 'structures', write: true }, policy)).toBe('allow');
    expect(commandPermission({ group: 'dose', write: true }, policy)).toBe('confirm');
    expect(commandPermission({ group: 'plugins', write: true }, policy)).toBe('deny');
    expect(commandPermission({ group: 'review', write: true }, policy)).toBe('deny');
    expect(commandPermission({ group: 'delete', write: true }, policy)).toBe('confirm');
    expect(commandPermission({ group: 'registration', write: true }, policy)).toBe('allow'); // 沒設 ＝ 允許
  });

  it('檢視器指令都有說明與參數 schema，id 是「模組.動作」', () => {
    for (const c of VIEWER_COMMANDS) {
      expect(c.id).toMatch(/^[a-z]+\.[a-z_]+$/);
      expect(c.description.length).toBeGreaterThan(20);
      expect(c.params['type']).toBe('object');
    }
    const ids = VIEWER_COMMANDS.map((c) => c.id);
    expect(new Set(ids).size).toBe(ids.length);
    // 會改資料的只有這幾個（其餘只動畫面或讀）
    expect(VIEWER_COMMANDS.filter((c) => c.write).map((c) => c.id).sort()).toEqual(['structure.auto_contour', 'structure.create', 'structure.run_op', 'structure.undo']);
  });
});

describe('agent 金鑰的請求標頭', () => {
  it('同源的 /api/v1 帶、/api/v1/agent/ 不帶（那是介面在管 agent）、別的網站不帶', () => {
    const origin = 'http://host:5173';
    expect(needsAgentHeader('/api/v1/studies/s/structures', origin)).toBe(true);
    expect(needsAgentHeader('http://host:5173/api/v1/modules/nninteractive/sessions/j/interact', origin)).toBe(true);
    expect(needsAgentHeader('/api/v1/agent/runs/r/chat', origin)).toBe(false);
    expect(needsAgentHeader('http://other:8000/api/v1/studies', origin)).toBe(false);
    expect(needsAgentHeader('/assets/index.js', origin)).toBe(false);
  });

  it('伺服器說這次執行已經結束（409 AGENT_TOKEN_INVALID）→ 清掉金鑰、通知面板；別的 409 不算', async () => {
    const original = globalThis.fetch;
    const seen: (string | null)[] = [];
    let code = 'CONFLICT';
    globalThis.fetch = vi.fn(async (_input: RequestInfo | URL, init?: RequestInit) => {
      seen.push(new Headers(init?.headers).get('X-RTGaia-Agent'));
      return new Response(JSON.stringify({ code }), { status: 409, headers: { 'content-type': 'application/json' } });
    });
    try {
      installAgentFetch();
      const rejected = vi.fn();
      onAgentTokenRejected(rejected);
      setAgentToken('rta_run');
      await fetch('/api/v1/studies/s/structures');
      await new Promise((r) => setTimeout(r, 0));
      expect(rejected).not.toHaveBeenCalled();
      expect(currentAgentToken()).toBe('rta_run');
      code = 'AGENT_TOKEN_INVALID';
      await fetch('/api/v1/studies/s/structures');
      await new Promise((r) => setTimeout(r, 0));
      expect(rejected).toHaveBeenCalledTimes(1);
      expect(currentAgentToken()).toBeNull();
      await fetch('/api/v1/studies/s/structures');
      expect(seen).toEqual(['rta_run', 'rta_run', null]);
    } finally {
      onAgentTokenRejected(null);
      setAgentToken(null);
      globalThis.fetch = original;
    }
  });
});

describe('給 agent 看的圖：刻度座標', () => {
  it('0–1000 ↔ 畫面像素（只算影像那一塊，刻度外框不算）', () => {
    expect(rulerToCanvas(0, 0, 800, 600)).toEqual({ x: 0, y: 0 });
    expect(rulerToCanvas(1000, 1000, 800, 600)).toEqual({ x: 800, y: 600 });
    expect(rulerToCanvas(250, 500, 800, 600)).toEqual({ x: 200, y: 300 });
    expect(canvasToRuler(200, 300, 800, 600)).toEqual({ x: 250, y: 500 });
    // 往返
    for (const [x, y] of [[13, 987], [500, 500], [999, 1]] as const) {
      const p = rulerToCanvas(x, y, 731, 517);
      expect(canvasToRuler(p.x, p.y, 731, 517)).toEqual({ x, y });
    }
  });

  it('縮圖：長邊不超過上限、等比、已經夠小就不放大', () => {
    expect(fitSize(1800, 900, 900)).toEqual({ width: 900, height: 450 });
    expect(fitSize(600, 800, 900)).toEqual({ width: 600, height: 800 });
    expect(fitSize(1000, 1000, 300)).toEqual({ width: 300, height: 300 });
  });
});

describe('截圖只留影像那一塊', () => {
  it('刻度座標換回整格畫面的像素：加上那一塊的位置', async () => {
    const { rulerToCropped } = await import('../src/react/agent/image');
    const crop = { x: 120, y: 40, w: 600, h: 500 };
    expect(rulerToCropped(0, 0, crop)).toEqual({ x: 120, y: 40 });
    expect(rulerToCropped(1000, 1000, crop)).toEqual({ x: 720, y: 540 });
    expect(rulerToCropped(500, 250, crop)).toEqual({ x: 420, y: 165 });
  });
});

describe('切片號碼：agent 用畫面上顯示的號碼', () => {
  /** 捲軸位置 `index`；畫面上的號碼跟它反向（`reversed`）或同向。 */
  const fakeViewer = (count: number, reversed: boolean, start: number) => {
    let index = start;
    const api = {
      commands: {
        sliceNav: () => ({ index, count }),
        sliceLabel: () => `${reversed ? count - index : index + 1} / ${count}`,
        goToSlice: (_vp: string, i: number) => {
          index = Math.max(0, Math.min(count - 1, i));
        },
      },
    } as unknown as ViewerApi;
    return { api, at: () => index };
  };

  it.each([
    [false, 10],
    [true, 10],
    [true, 49], // 正中間那一片看不出方向：換完核對號碼再修正
  ])('同向／反向（反向 %s，從捲軸第 %i 張開始）都換到畫面上的第 30 片', async (reversed, start) => {
    const v = fakeViewer(99, reversed, start);
    await gotoShownSlice(v.api, 'vp', 30);
    expect(shownSlice(v.api, 'vp')).toBe(30);
    expect(v.at()).toBe(reversed ? 69 : 29);
  });

  it('斜面沒有號碼：用捲軸位置＋1', () => {
    const api = { commands: { sliceNav: () => ({ index: 4, count: 20 }), sliceLabel: () => '斜面 · slab 5 mm' } } as unknown as ViewerApi;
    expect(shownSlice(api, 'vp')).toBe(5);
  });
});
