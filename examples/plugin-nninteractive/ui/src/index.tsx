/**
 * nnInteractive plugin 的介面：右側欄面板 ＋ 一個工具（點、框、套索、塗抹）＋ 畫框／套索／塗抹時的預覽 overlay。
 *
 * 只 import `@rtgaia/sdk`、React 與同目錄的檔。流程：
 * 1. 第一次用工具時開 session：`POST /api/v1/plugins/nninteractive/run`（`mask_grid` ＝ 結構的 MaskGrid、影像 ＝ 同一個
 *    FoR 的影像），等 plugin 回報 ready（模型這時才載上 GPU）。
 * 2. 每次提示之前看結構的本地修訂號：跟上次自己寫完時不同（使用者 undo、用了筆刷、別人改了）→ 先以目前的 mask 重新起始。
 * 3. 提示 → plugin 回這次改到的區塊 → `applyPatch` ＋ `endStroke`：跟筆刷一樣是一個 undo 步驟、照常存到後端。
 * 4. 結束（面板按鈕、換病例、關頁面）或閒置 10 分鐘 → session 結束、GPU 放掉；之後再用會自己重開。
 */

import { useEffect, useState } from 'react';
import { CommandError, registerMessages, registerModule, t, type CommandSpec, type PluginUiEntry, type ToolContext, type ToolPlugin, type ViewerApi, type ViewerPanelProps } from '@rtgaia/sdk';

import { EN } from './en';
import {
  boxOnSlice,
  boxVoxels,
  gridWire,
  kjiOf,
  packBits,
  patchOf,
  primaryToFor,
  rasterizeLasso,
  rasterizeScribble,
  seedOf,
  sliceAxis,
  unpackBits,
  voxelKji,
  worldToIjk,
  type Box,
  type GridLike,
  type Vec3,
} from './model';

const ID = 'nninteractive';
const VERSION = '0.1.6';
const MODE = `plugin:${ID}`;
const TOOL = `${ID}.tool`;
const API = '/api/v1';
const MODULE = `${API}/modules/${ID}`;

export type Prompt = 'point' | 'box' | 'lasso' | 'scribble';
type Status = 'idle' | 'starting' | 'ready' | 'busy' | 'error';

interface Live {
  jobId: string;
  structureId: string;
  frameOfReferenceUid: string;
  seriesId: string;
  /** 上次自己寫完（或重新起始）時結構的本地修訂號；不同 ＝ 要重新起始。 */
  revision: number | null;
  scribbleThickness: number;
  device: string | null;
}

interface Shared {
  prompt: Prompt;
  positive: boolean;
  status: Status;
  message: string;
  lastMs: number | null;
  live: Live | null;
  studyId: string | null;
}

/** 面板與工具共用的狀態（同一個 bundle 的模組變數）。 */
const store: Shared & {
  /** 畫框／套索／塗抹時的預覽（primary 的 LPS）；overlay 畫。 */
  preview: { kind: Exclude<Prompt, 'point'>; points: Vec3[] } | null;
  repaint: () => void;
  listeners: Set<() => void>;
  set(patch: Partial<Shared>): void;
} = {
  prompt: 'point',
  positive: true,
  status: 'idle',
  message: '',
  lastMs: null,
  live: null,
  studyId: null,
  preview: null,
  repaint: () => undefined,
  listeners: new Set(),
  set(patch) {
    Object.assign(store, patch);
    for (const l of store.listeners) l();
  },
};

/** 請求一個接一個（提示的順序就是結果的順序）。 */
let queue: Promise<unknown> = Promise.resolve();
function enqueue<T>(job: () => Promise<T>): Promise<T> {
  const next = queue.then(job, job);
  queue = next.catch(() => undefined);
  return next;
}

async function call<T>(method: string, url: string, body?: unknown): Promise<T> {
  const r = await fetch(url, body === undefined ? { method } : { method, headers: { 'content-type': 'application/json' }, body: JSON.stringify(body) });
  if (!r.ok) {
    let detail = '';
    let code = '';
    try {
      const j = (await r.json()) as { detail?: { message?: string; code?: string } | string; message?: string; code?: string };
      detail = typeof j.detail === 'object' ? (j.detail?.message ?? '') : (j.detail ?? j.message ?? '');
      code = (typeof j.detail === 'object' ? j.detail?.code : undefined) ?? j.code ?? '';
    } catch {
      /* 不是 JSON */
    }
    throw Object.assign(new Error(detail || `HTTP ${r.status}`), { status: r.status, code });
  }
  return (r.status === 204 ? undefined : await r.json()) as T;
}

function closeSession(keepalive = false): void {
  const live = store.live;
  if (live === null) return;
  store.set({ live: null, status: 'idle', message: '' });
  void fetch(`${MODULE}/sessions/${encodeURIComponent(live.jobId)}/close`, { method: 'POST', keepalive }).catch(() => undefined);
}

interface Target {
  structureId: string;
  frameOfReferenceUid: string;
  grid: GridLike;
  toPrimary: readonly number[];
  seriesId: string;
}

/** 目前選的（或指定的）結構能不能用；不能 → 說明。 */
function targetOf(ctx: ToolContext, wanted?: string): Target | string {
  const structureId = wanted ?? ctx.activeStructureId();
  if (structureId === null) return t('先在 nnInteractive 面板（或 ROI 清單）選一個要畫的結構');
  if (!ctx.isEditable(structureId)) return t('這個結構不能改（匯入的、已核准的或別人的）；換一個或建一個新的');
  const layer = ctx.layers().find((l) => l.kind === 'mask' && l.contentRef === structureId);
  if (layer === undefined) return t('找不到這個結構的圖層');
  if (layer.temporalGroupId) return t('nnInteractive 還不支援 4D 的結構');
  const uid = layer.frameOfReferenceUid;
  const images = ctx.layers().filter((l) => l.kind === 'image' && l.frameOfReferenceUid === uid);
  const active = ctx.activeImageLayer();
  const image = active && active.frameOfReferenceUid === uid ? active : (images.find((l) => l.visible) ?? images[0]);
  if (image === undefined) return t('這個結構的座標系（FoR）裡沒有影像');
  const mg = ctx.maskGridFor(uid).grid;
  return {
    structureId,
    frameOfReferenceUid: uid,
    grid: { size: mg.size, spacing: mg.spacing, origin: mg.origin, direction: mg.direction },
    toPrimary: ctx.frameGroup(uid).transformToPrimary,
    seriesId: image.contentRef,
  };
}

/**
 * 開好（或沿用）session；開的時候載影像與模型。session 只跟影像（與它的網格）綁：換結構不重開，下一個提示先從
 * 那個結構目前的輪廓重新起始（以前換結構就重載影像與模型，每次多等約 8 秒）。
 */
async function ensureSession(target: Target): Promise<Live> {
  const live = store.live;
  if (live !== null && live.seriesId === target.seriesId && live.frameOfReferenceUid === target.frameOfReferenceUid) {
    if (live.structureId !== target.structureId) {
      live.structureId = target.structureId;
      live.revision = Number.NaN;
    }
    return live;
  }
  closeSession();
  store.set({ status: 'starting', message: t('載入影像與模型…') });
  const started = await call<{ job_id: string }>('POST', `${API}/plugins/${ID}/run`, {
    params: { mask_grid: gridWire(target.grid) },
    image_series_id: target.seriesId,
    ...(store.studyId ? { study_id: store.studyId } : {}),
  });
  const jobId = started.job_id;
  const deadline = Date.now() + 180_000;
  for (;;) {
    if (Date.now() > deadline) throw new Error(t('等太久了：模型沒有載入'));
    await new Promise((r) => setTimeout(r, 400));
    const job = await call<{ status: string; phase?: string; error?: string }>('GET', `${API}/jobs/${encodeURIComponent(jobId)}`);
    if (job.status === 'failed' || job.status === 'done') throw new Error(job.error || t('session 沒有開起來'));
    let state: { status: string; error?: string; device?: string; scribble_thickness?: number[] } | null = null;
    try {
      state = await call('GET', `${MODULE}/sessions/${encodeURIComponent(jobId)}`);
    } catch (err) {
      if ((err as { status?: number }).status !== 410) throw err; // 410：plugin 還沒收到這個 job
    }
    if (state?.status === 'failed') throw new Error(state.error || t('session 沒有開起來'));
    if (state?.status === 'ready') {
      const next: Live = {
        jobId,
        structureId: target.structureId,
        frameOfReferenceUid: target.frameOfReferenceUid,
        seriesId: target.seriesId,
        revision: Number.NaN, // 第一次一定先起始
        scribbleThickness: Math.max(1, ...(state.scribble_thickness ?? [2])),
        device: state.device ?? null,
      };
      store.set({ live: next, status: 'ready', message: '' });
      return next;
    }
    store.set({ message: job.phase ? t('載入中：{phase}', { phase: t(PHASES[job.phase] ?? job.phase) }) : t('載入影像與模型…') });
  }
}

/** plugin 回報的進度（plugin.py 的 `ctx.progress`）→ 介面的字。 */
const PHASES: Readonly<Record<string, string>> = {
  'loading image': '載入影像',
  'resampling onto the structure grid': '影像取樣到結構的網格',
  'loading model': '載入模型',
  ready: '就緒',
};

type Hint =
  | { kind: 'point'; point: [number, number, number] }
  | { kind: 'bbox'; box: Box }
  | { kind: 'lasso' | 'scribble'; box: Box; data: Uint8Array };

/**
 * 一個提示：開／沿用 session → 需要的話重新起始 → 送 → 寫回結構。session 被 plugin 收掉（410）時重開一次。
 * 回 `{changed, ms}`；失敗 → reject（工具不等它，指令等）。
 */
function submit(ctx: ToolContext, target: Target, request: Hint, positive: boolean): Promise<{ changed: boolean; ms: number }> {
  return enqueue(async () => {
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try {
        const live = await ensureSession(target);
        store.set({ status: 'busy', message: '' });
        const rev = ctx.maskRevision?.(target.structureId, null) ?? null;
        if (rev === null || rev !== live.revision) {
          const seed = seedOf(ctx.readMask?.(target.structureId, null) ?? null);
          await call('POST', `${MODULE}/sessions/${encodeURIComponent(live.jobId)}/seed`, seed);
        }
        const body =
          request.kind === 'point' || request.kind === 'bbox'
            ? { ...request, positive }
            : { kind: request.kind, box: request.box, bits: packBits(request.data), positive };
        const r = await call<{ box: Box | null; bits: string; ms: number }>('POST', `${MODULE}/sessions/${encodeURIComponent(live.jobId)}/interact`, body);
        if (r.box !== null) {
          const data = unpackBits(r.bits, boxVoxels(r.box));
          if (!ctx.applyPatch({ structureId: target.structureId, frameIndex: null, patch: patchOf(r.box, data) })) {
            throw new Error(t('結果寫不進結構（不在網格裡？）'));
          }
          ctx.endStroke('nnInteractive');
        }
        live.revision = ctx.maskRevision?.(target.structureId, null) ?? null;
        store.set({ status: 'ready', lastMs: r.ms, message: r.box === null ? t('這次沒有改變') : '' });
        return { changed: r.box !== null, ms: r.ms };
      } catch (err) {
        if ((err as { status?: number }).status === 410 && attempt === 0) {
          store.set({ live: null }); // 閒置被收掉了 → 重開
          continue;
        }
        if ((err as { code?: string }).code === 'AGENT_TOKEN_INVALID') {
          // agent 的這次執行已經被伺服器結束：Agent 面板會說明原因，這裡不再跳一個看起來像出錯的提示
          store.set({ status: 'ready', message: '' });
          throw err;
        }
        store.set({ status: 'error', message: (err as Error).message });
        ctx.notify?.(t('nnInteractive：{error}', { error: (err as Error).message }));
        throw err;
      }
    }
    throw new Error(t('session 沒有開起來'));
  });
}

/** 工具不等結果（錯誤已經顯示在面板與提示列）。 */
function fire(p: Promise<unknown>): void {
  p.catch(() => undefined);
}


function nnInteractiveTool(): ToolPlugin {
  return {
    id: TOOL,
    label: 'nnInteractive',
    icon: '✋',
    cursor: 'crosshair',
    requiresMode: MODE,
    activate(ctx) {
      let drag: { prompt: Exclude<Prompt, 'point'>; positive: boolean; target: Target; canvas: [number, number][] } | null = null;

      const toFor = (target: Target, x: number, y: number): [number, number, number] =>
        worldToIjk(target.grid, primaryToFor(target.toPrimary, ctx.canvasToWorld(x, y)));
      const axisOf = (target: Target): 0 | 1 | 2 | null => {
        const n = ctx.camera.viewPlaneNormal;
        const o = primaryToFor(target.toPrimary, [0, 0, 0]);
        const p = primaryToFor(target.toPrimary, n);
        return sliceAxis(target.grid, [p[0] - o[0], p[1] - o[1], p[2] - o[2]]);
      };
      const setPreview = (): void => {
        store.preview = drag === null ? null : { kind: drag.prompt, points: drag.canvas.map(([x, y]) => ctx.canvasToWorld(x, y)) };
        if (drag !== null && drag.prompt === 'box' && drag.canvas.length === 2) {
          const [[x0, y0], [x1, y1]] = drag.canvas as [[number, number], [number, number]];
          store.preview = { kind: 'box', points: [ctx.canvasToWorld(x0, y0), ctx.canvasToWorld(x1, y0), ctx.canvasToWorld(x1, y1), ctx.canvasToWorld(x0, y1)] };
        }
        store.repaint();
      };

      return {
        deactivate() {
          drag = null;
          setPreview();
        },
        onPointerDown(x, y, modifiers) {
          const target = targetOf(ctx);
          if (typeof target === 'string') {
            ctx.notify?.(target);
            return;
          }
          const positive = store.positive !== (modifiers?.shift ?? false);
          if (store.prompt === 'point') {
            const kji = voxelKji(target.grid, toFor(target, x, y));
            if (kji === null) return ctx.notify?.(t('點在影像外面'));
            fire(submit(ctx, target, { kind: 'point', point: kji }, positive));
            return;
          }
          if (axisOf(target) === null) {
            ctx.notify?.(t('框、套索、塗抹只能畫在跟影像軸對齊的切面上（軸向、冠狀、矢狀）；斜切面請用點'));
            return;
          }
          drag = { prompt: store.prompt, positive, target, canvas: [[x, y]] };
          setPreview();
        },
        onPointerMove(x, y) {
          if (drag === null) return;
          if (drag.prompt === 'box') drag.canvas = [drag.canvas[0]!, [x, y]];
          else {
            const last = drag.canvas[drag.canvas.length - 1]!;
            if (Math.hypot(x - last[0], y - last[1]) >= 2) drag.canvas.push([x, y]);
          }
          setPreview();
        },
        onPointerUp(x, y) {
          if (drag === null) return;
          const d = drag;
          drag = null;
          setPreview();
          const axis = axisOf(d.target);
          if (axis === null) return;
          const pts = [...d.canvas, [x, y] as [number, number]].map(([px, py]) => kjiOf(toFor(d.target, px, py)));
          if (d.prompt === 'box') {
            const box = boxOnSlice(d.target.grid, axis, pts[0]!, pts[pts.length - 1]!);
            if (box === null) return ctx.notify?.(t('框在影像外面'));
            fire(submit(ctx, d.target, { kind: 'bbox', box }, d.positive));
            return;
          }
          const crop =
            d.prompt === 'lasso'
              ? rasterizeLasso(d.target.grid, axis, pts)
              : rasterizeScribble(d.target.grid, axis, pts, store.live?.scribbleThickness ?? 2);
          if (crop === null) return ctx.notify?.(d.prompt === 'lasso' ? t('套索太小或在影像外面') : t('塗抹在影像外面'));
          fire(submit(ctx, d.target, { kind: d.prompt, box: crop.box, data: crop.data }, d.positive));
        },
        onKeyDown(key) {
          if (key !== 'Escape' || drag === null) return false;
          drag = null;
          setPreview();
          return true;
        },
      };
    },
  };
}

// ── 指令（agent 給病人座標，不經滑鼠） ───────────────────────────────────────────────

/** 指令用哪一格：給了就用那一格，否則第一個軸向格（框要落在跟影像軸對齊的切面上）。 */
function commandContext(api: ViewerApi, viewportId?: string): ToolContext {
  const cams = api.commands.viewportCameras();
  const id = viewportId ?? (cams.find((c) => c.orientation === 'axial') ?? cams[0])?.viewportId;
  const ctx = id ? api.commands.toolContext(id) : null;
  if (ctx === null) throw new CommandError('NO_VIEWPORT', t('畫面上沒有可以用的格子'));
  // 面板沒開時（Agent 用指令）也要知道是哪個病例：開 session 時帶著，不讓伺服器去猜
  if (api.state.studyId && store.studyId !== api.state.studyId) store.set({ studyId: api.state.studyId });
  return ctx;
}

function commandTarget(ctx: ToolContext, structureId: unknown): Target {
  if (typeof structureId !== 'string' || !structureId) throw new CommandError('BAD_ARGS', t('要指定結構（structure_id）'));
  const target = targetOf(ctx, structureId);
  if (typeof target === 'string') throw new CommandError('NOT_EDITABLE', target);
  return target;
}

function worldArg(v: unknown, what: string): Vec3 {
  if (!Array.isArray(v) || v.length !== 3 || !v.every((x) => Number.isFinite(Number(x)))) {
    throw new CommandError('BAD_ARGS', t('{what} 要是三個數字（病人座標 mm）', { what }));
  }
  return [Number(v[0]), Number(v[1]), Number(v[2])];
}

const POINT_COMMAND: CommandSpec<{ structure_id: string; world: Vec3; positive?: boolean; viewport_id?: string }> = {
  id: `${ID}.point`,
  title: 'nnInteractive：點',
  description:
    'Click one point for nnInteractive on a structure (patient coordinates LPS mm, for example from viewer.point). positive=true includes the object at that point (the tool outlines it in 3D), false excludes it. Waits for the result; one undo step.',
  params: {
    type: 'object',
    properties: { structure_id: { type: 'string' }, world: { type: 'array', items: { type: 'number' }, minItems: 3, maxItems: 3 }, positive: { type: 'boolean' } },
    required: ['structure_id', 'world'],
  },
  group: 'plugins',
  write: true,
  async run(args, api) {
    const ctx = commandContext(api, args.viewport_id);
    const target = commandTarget(ctx, args.structure_id);
    const kji = voxelKji(target.grid, worldToIjk(target.grid, primaryToFor(target.toPrimary, worldArg(args.world, 'world'))));
    if (kji === null) throw new CommandError('OUTSIDE', t('點在影像外面'));
    return submit(ctx, target, { kind: 'point', point: kji }, args.positive !== false);
  },
};

const BOX_COMMAND: CommandSpec<{ structure_id: string; corners: [Vec3, Vec3]; positive?: boolean; viewport_id?: string }> = {
  id: `${ID}.box`,
  title: 'nnInteractive：框',
  description:
    'Draw a box for nnInteractive on one slice: two opposite corners in patient coordinates (LPS mm) on the slice shown in the axial viewport. Good for a tumour or a node. Waits for the result; one undo step.',
  params: {
    type: 'object',
    properties: { structure_id: { type: 'string' }, corners: { type: 'array', minItems: 2, maxItems: 2 }, positive: { type: 'boolean' } },
    required: ['structure_id', 'corners'],
  },
  group: 'plugins',
  write: true,
  async run(args, api) {
    const ctx = commandContext(api, args.viewport_id);
    const target = commandTarget(ctx, args.structure_id);
    if (!Array.isArray(args.corners) || args.corners.length !== 2) throw new CommandError('BAD_ARGS', t('框要有兩個角'));
    const n = ctx.camera.viewPlaneNormal;
    const o = primaryToFor(target.toPrimary, [0, 0, 0]);
    const q = primaryToFor(target.toPrimary, n);
    const axis = sliceAxis(target.grid, [q[0] - o[0], q[1] - o[1], q[2] - o[2]]);
    if (axis === null) throw new CommandError('OBLIQUE', t('框、套索、塗抹只能畫在跟影像軸對齊的切面上（軸向、冠狀、矢狀）；斜切面請用點'));
    const [a, b] = args.corners.map((c, i) => kjiOf(worldToIjk(target.grid, primaryToFor(target.toPrimary, worldArg(c, `corners[${i}]`)))));
    const box = boxOnSlice(target.grid, axis, a!, b!);
    if (box === null) throw new CommandError('OUTSIDE', t('框在影像外面'));
    return submit(ctx, target, { kind: 'bbox', box }, args.positive !== false);
  },
};

/** 套索、塗抹：同一片上的一串點（病人座標）→ 跟滑鼠畫的一樣點陣化送出。 */
function pathCommand(kind: 'lasso' | 'scribble'): CommandSpec<{ structure_id: string; points: Vec3[]; positive?: boolean; viewport_id?: string }> {
  const least = kind === 'lasso' ? 3 : 2;
  return {
    id: `${ID}.${kind}`,
    title: kind === 'lasso' ? 'nnInteractive：套索' : 'nnInteractive：塗抹',
    description:
      kind === 'lasso'
        ? 'Draw a lasso for nnInteractive on one slice: at least three points in patient coordinates (LPS mm) around the object on the slice shown in the axial viewport; closed automatically. Good for a large or irregular organ. positive=false removes what it encloses. Waits for the result; one undo step.'
        : 'Draw a scribble for nnInteractive on one slice: at least two points in patient coordinates (LPS mm) along a line through the object on the slice shown in the axial viewport. Good for a long thin structure, or (positive=false) to remove along a boundary. Waits for the result; one undo step.',
    params: {
      type: 'object',
      properties: { structure_id: { type: 'string' }, points: { type: 'array', minItems: least }, positive: { type: 'boolean' } },
      required: ['structure_id', 'points'],
    },
    group: 'plugins',
    write: true,
    async run(args, api) {
      const ctx = commandContext(api, args.viewport_id);
      const target = commandTarget(ctx, args.structure_id);
      if (!Array.isArray(args.points) || args.points.length < least) throw new CommandError('BAD_ARGS', t('套索至少要三個點、塗抹至少要兩個點'));
      const n = ctx.camera.viewPlaneNormal;
      const o = primaryToFor(target.toPrimary, [0, 0, 0]);
      const q = primaryToFor(target.toPrimary, n);
      const axis = sliceAxis(target.grid, [q[0] - o[0], q[1] - o[1], q[2] - o[2]]);
      if (axis === null) throw new CommandError('OBLIQUE', t('框、套索、塗抹只能畫在跟影像軸對齊的切面上（軸向、冠狀、矢狀）；斜切面請用點'));
      const pts = args.points.map((c, i) => kjiOf(worldToIjk(target.grid, primaryToFor(target.toPrimary, worldArg(c, `points[${i}]`)))));
      const crop = kind === 'lasso' ? rasterizeLasso(target.grid, axis, pts) : rasterizeScribble(target.grid, axis, pts, store.live?.scribbleThickness ?? 2);
      if (crop === null) throw new CommandError('OUTSIDE', kind === 'lasso' ? t('套索太小或在影像外面') : t('塗抹在影像外面'));
      return submit(ctx, target, { kind, box: crop.box, data: crop.data }, args.positive !== false);
    },
  };
}

const CLOSE_COMMAND: CommandSpec<Record<string, never>> = {
  id: `${ID}.close`,
  title: 'nnInteractive：結束',
  description: 'End the nnInteractive session and release the GPU.',
  params: { type: 'object', properties: {} },
  group: 'plugins',
  write: false,
  run() {
    closeSession();
    return { ok: true };
  },
};

// ── 面板 ──────────────────────────────────────────────────────────────────────
const STYLE = `
.nni-panel { font-size: inherit; padding: 4px 10px 10px; }
.nni-panel fieldset { border: 1px solid rgba(255,255,255,.12); border-radius: 6px; margin: 0 0 8px; padding: 6px 8px; }
.nni-panel legend { padding: 0 4px; opacity: .8; }
.nni-panel select, .nni-panel input { width: 100%; box-sizing: border-box; }
.nni-row { display: flex; gap: 4px; margin: 4px 0; flex-wrap: wrap; }
.nni-row button { flex: 1 1 auto; }
.nni-row button[aria-pressed=true] { outline: 2px solid currentColor; font-weight: 600; }
.nni-hint { display: block; opacity: .7; margin-top: 4px; }
.nni-status { margin: 6px 0; }
.nni-error { color: #f88; }
.nni-licence { opacity: .6; font-size: .9em; margin-top: 8px; }
`;

function injectStyle(): void {
  if (typeof document === 'undefined' || document.getElementById(`${ID}-style`)) return;
  const el = document.createElement('style');
  el.id = `${ID}-style`;
  el.textContent = STYLE;
  document.head.appendChild(el);
}

function useStore(): number {
  const [n, setN] = useState(0);
  useEffect(() => {
    const l = (): void => setN((v) => v + 1);
    store.listeners.add(l);
    return () => {
      store.listeners.delete(l);
    };
  }, []);
  return n;
}

const PROMPTS: readonly { id: Prompt; label: string; hint: string }[] = [
  { id: 'point', label: '點', hint: '點一下目標（或要排除的地方）' },
  { id: 'box', label: '框', hint: '在一個切面上拖出目標的外框' },
  { id: 'lasso', label: '套索', hint: '在一個切面上圈出目標' },
  { id: 'scribble', label: '塗抹', hint: '在一個切面上畫過目標' },
];

function Panel({ api }: ViewerPanelProps): React.JSX.Element {
  useStore();
  const [newName, setNewName] = useState('');
  const [creating, setCreating] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);

  useEffect(() => {
    store.set({ studyId: api.state.studyId ?? null });
  }, [api.state.studyId]);
  useEffect(() => {
    // 預覽 overlay：只畫在正在畫的那個切面上（離切面 1 mm 內）
    store.repaint = () => api.commands.repaintOverlays();
    const off = api.overlay.register({
      id: `${ID}.preview`,
      order: 900,
      paint(p) {
        const pv = store.preview;
        if (pv === null || pv.points.length === 0) return;
        if (Math.abs(p.signedDistanceMm(pv.points[0]!)) > 1) return;
        const c = p.ctx;
        c.strokeStyle = store.positive ? '#4ade80' : '#f87171';
        c.lineWidth = Math.max(1.5, p.width / 600);
        c.setLineDash(pv.kind === 'scribble' ? [] : [6, 4]);
        c.beginPath();
        pv.points.forEach((w, i) => {
          const s = p.project(w);
          if (i === 0) c.moveTo(s.x, s.y);
          else c.lineTo(s.x, s.y);
        });
        if (pv.kind !== 'scribble') c.closePath();
        c.stroke();
      },
    });
    return () => {
      off();
      store.repaint = () => undefined;
    };
  }, [api]);

  const editable = api.state.structures.filter((s) => s.editable !== false && s.structureSetKind !== 'transient');
  const active = api.state.structures.find((s) => s.structureId === api.state.activeStructureId) ?? null;
  const layerOf = (id: string) => api.state.layers.find((l) => l.kind === 'mask' && l.contentRef === id);
  const toolOn = api.state.activeToolId === TOOL;

  const pick = (id: string): void => {
    const r = api.commands.setActiveStructure(id || null);
    if (!r.ok && r.reason) setCreateError(r.reason);
    else setCreateError(null);
    if (id && !toolOn) api.commands.setActiveTool(TOOL);
  };
  const create = async (): Promise<void> => {
    const name = newName.trim();
    if (!name) return;
    setCreating(true);
    setCreateError(null);
    try {
      const hue = (api.state.structures.length * 67) % 360;
      const rgb = hslToRgb(hue / 360, 0.75, 0.55);
      const imageLayer = api.state.layers.find((l) => l.layerId === api.state.activeImageLayerId);
      const created = await api.commands.createStructure({ name, colorRgb: rgb, ...(imageLayer ? { frameOfReferenceUid: imageLayer.frameOfReferenceUid } : {}) });
      setNewName('');
      // 新的結構要等清單刷新才選得到
      await api.commands.refreshStructures();
      pick(created.structureId);
    } catch (err) {
      setCreateError((err as Error).message);
    } finally {
      setCreating(false);
    }
  };

  const status =
    store.status === 'idle'
      ? t('還沒開始：第一次用工具時載入模型（約數秒），用完或閒置 10 分鐘就釋放 GPU')
      : store.status === 'starting'
        ? store.message || t('載入影像與模型…')
        : store.status === 'busy'
          ? t('計算中…')
          : store.status === 'ready'
            ? t('就緒（{device}）', { device: store.live?.device === 'gpu' ? 'GPU' : (store.live?.device ?? '') }) +
              (store.lastMs !== null ? t(' · 上一次 {ms} ms', { ms: Math.round(store.lastMs) }) : '') +
              (store.message ? ` · ${store.message}` : '')
            : store.message;

  return (
    <section className="nni-panel">
      <fieldset>
        <legend>{t('要畫的結構')}</legend>
        <select value={active?.structureId ?? ''} onChange={(e) => pick(e.target.value)}>
          <option value="">{t('（選一個結構）')}</option>
          {editable.map((s) => (
            <option key={s.structureId} value={s.structureId}>
              {s.name ?? layerOf(s.structureId)?.label ?? s.structureId}
            </option>
          ))}
        </select>
        <div className="nni-row">
          <input placeholder={t('新結構的名稱')} value={newName} onChange={(e) => setNewName(e.target.value)} onKeyDown={(e) => e.key === 'Enter' && void create()} />
          <button disabled={creating || !newName.trim()} onClick={() => void create()}>
            {t('新增')}
          </button>
        </div>
        {active !== null && active.editable === false && <small className="nni-hint nni-error">{t('這個結構不能改；換一個或新增一個')}</small>}
        {createError && <small className="nni-hint nni-error">{createError}</small>}
      </fieldset>

      <fieldset>
        <legend>{t('提示')}</legend>
        <div className="nni-row">
          {PROMPTS.map((p) => (
            <button key={p.id} aria-pressed={store.prompt === p.id} title={t(p.hint)} onClick={() => store.set({ prompt: p.id })}>
              {t(p.label)}
            </button>
          ))}
        </div>
        <div className="nni-row">
          <button aria-pressed={store.positive} onClick={() => store.set({ positive: true })}>
            {t('加入')}
          </button>
          <button aria-pressed={!store.positive} onClick={() => store.set({ positive: false })}>
            {t('排除')}
          </button>
        </div>
        <small className="nni-hint">{t(PROMPTS.find((p) => p.id === store.prompt)!.hint)}{t('；按住 Shift 反過來（加入↔排除）')}</small>
        {!toolOn && (
          <div className="nni-row">
            <button onClick={() => api.commands.setActiveTool(TOOL)}>{t('使用 nnInteractive 工具')}</button>
          </div>
        )}
      </fieldset>

      <p className={`nni-status${store.status === 'error' ? ' nni-error' : ''}`}>{status}</p>
      <div className="nni-row">
        <button
          disabled={store.live === null}
          title={t('丟掉之前的提示，從結構現在的樣子重新開始')}
          onClick={() => {
            if (store.live) store.live.revision = Number.NaN;
            store.set({ message: t('下一個提示會從結構現在的樣子重新開始') });
          }}
        >
          {t('重新開始')}
        </button>
        <button disabled={store.live === null} title={t('結束這次互動並釋放 GPU')} onClick={() => closeSession()}>
          {t('結束')}
        </button>
      </div>
      <small className="nni-hint">{t('結果直接寫進選的結構，跟筆刷的編輯一樣：可以復原（Ctrl＋Z）、照常存檔、要經過簽核。')}</small>
      <p className="nni-licence">{t('模型：nnInteractive（MIC-DKFZ），權重授權 CC BY-NC-SA 4.0，僅限非商業用途。')}</p>
    </section>
  );
}

function hslToRgb(h: number, s: number, l: number): [number, number, number] {
  const f = (n: number): number => {
    const k = (n + h * 12) % 12;
    const a = s * Math.min(l, 1 - l);
    return Math.round(255 * (l - a * Math.max(-1, Math.min(k - 3, 9 - k, 1))));
  };
  return [f(0), f(8), f(4)];
}

const entry: PluginUiEntry = {
  id: ID,
  version: VERSION,
  // 0.1.2：工具讀結構的本地 mask（maskRevision／readMask）；0.1.3：指令層（agent 給座標點、框）；
  // 0.1.4：agent 的執行被伺服器結束時不跳錯誤提示；0.1.5：指令層加套索、塗抹；
  // 0.1.6：指令開 session 時也帶病例（面板沒開時以前不帶）
  sdkVersion: '^0.1.3',
  register() {
    injectStyle();
    registerMessages('en', EN);
    if (typeof window !== 'undefined') window.addEventListener('pagehide', () => closeSession(true));
    registerModule({
      id: ID,
      version: VERSION,
      panels: [{ id: `${ID}.panel`, slot: 'right-sidebar', order: 500, title: 'nnInteractive', component: Panel, visibleWhen: (s) => s.modes.includes(MODE) }],
      tools: [nnInteractiveTool()],
      commands: [POINT_COMMAND, BOX_COMMAND, pathCommand('lasso'), pathCommand('scribble'), CLOSE_COMMAND],
      onDispose: () => closeSession(true),
    });
  },
};

export default entry;
