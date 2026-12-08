/**
 * 檢視器的指令（指令層的核心那一份）：看狀態、換片、截圖、刻度座標換病人座標、建結構、檢查結構。
 *
 * agent 的每一個動作都是一個指令；按鈕要的話也可以呼叫同一個（`runCommand`）。nnInteractive 的「點」「框」
 * 由它的 plugin 自己登記（`nninteractive.point`／`nninteractive.box`）。
 */

import { CommandError, type CommandSpec, type ViewerApi } from '../../core';
import type { Vec3 } from '../../core/geometry';
import { msg, t } from '../../core/i18n';
import { dataUrl, mosaic, rulerImage, rulerToCropped, scaled, type Mark } from './image';

type Orientation = 'axial' | 'coronal' | 'sagittal';

/** 某個方位的第一格（agent 用的那一格）。 */
export function viewportOf(api: ViewerApi, orientation: Orientation = 'axial'): string {
  const cam = api.commands.viewportCameras().find((c) => c.orientation === orientation);
  if (cam === undefined) throw new CommandError('NO_VIEWPORT', t('畫面上沒有{orientation}的格子', { orientation: t(ORIENTATION_ZH[orientation]) }));
  return cam.viewportId;
}

const ORIENTATION_ZH: Record<Orientation, string> = { axial: msg('軸向'), coronal: msg('冠狀'), sagittal: msg('矢狀') };

function orientationArg(v: unknown): Orientation {
  return v === 'coronal' || v === 'sagittal' ? v : 'axial';
}

function num(v: unknown, what: string): number {
  const n = Number(v);
  if (!Number.isFinite(n)) throw new CommandError('BAD_ARGS', t('{what} 要是數字', { what }));
  return n;
}

/** 截圖裁下的那一塊（backing store 像素）；每一格記最後一次截圖的，刻度座標照它換。 */
interface Crop {
  readonly x: number;
  readonly y: number;
  readonly w: number;
  readonly h: number;
}
const lastCrop = new Map<string, Crop>();

/**
 * 截圖當下「畫布座標 → 病人座標」的換算（平面視圖是仿射的：原點加兩個方向）。模型看完圖回座標要好幾秒，
 * 這中間人可能換了片、平移、縮放 —— 座標照它**看到的那張圖**換，不照現在的畫面。
 */
interface Frozen {
  readonly crop: Crop;
  readonly sx: number;
  readonly sy: number;
  readonly o: Vec3;
  readonly ex: Vec3;
  readonly ey: Vec3;
}
const lastFrame = new Map<string, Frozen>();

function freeze(api: ViewerApi, viewportId: string, crop: Crop): void {
  const ctx = api.commands.toolContext(viewportId);
  if (ctx === null) {
    lastFrame.delete(viewportId);
    return;
  }
  const { sx, sy } = ctx.cssToBackingScale();
  const o = ctx.canvasToWorld(0, 0);
  const x = ctx.canvasToWorld(1, 0);
  const y = ctx.canvasToWorld(0, 1);
  const sub = (a: Vec3, b: Vec3): Vec3 => [a[0] - b[0], a[1] - b[1], a[2] - b[2]];
  lastFrame.set(viewportId, { crop, sx, sy, o, ex: sub(x, o), ey: sub(y, o) });
}

/**
 * 影像在這一格裡佔的那一塊（四周多留 4%）：格子常比影像大很多（直立的格子裡一張方形 CT），給模型的圖只留影像，
 * 同樣的像素數裡解析度高一倍以上。算不出來（還沒載入）→ 整格。
 */
function imageCrop(api: ViewerApi, viewportId: string, width: number, height: number): Crop {
  const full = { x: 0, y: 0, w: width, h: height };
  const ctx = api.commands.toolContext(viewportId);
  const image = api.state.layers.find((l) => l.kind === 'image' && l.visible);
  const bounds = image ? api.commands.seriesGridBounds(image.contentRef) : null;
  if (ctx === null || bounds === null) return full;
  const xs: number[] = [];
  const ys: number[] = [];
  for (const i of [0, 1]) {
    for (const j of [0, 1]) {
      for (const k of [0, 1]) {
        const p = ctx.worldToCanvas([i ? bounds.max[0] : bounds.min[0], j ? bounds.max[1] : bounds.min[1], k ? bounds.max[2] : bounds.min[2]]);
        xs.push(p.x);
        ys.push(p.y);
      }
    }
  }
  const pad = 0.04 * Math.max(Math.max(...xs) - Math.min(...xs), Math.max(...ys) - Math.min(...ys));
  const x0 = Math.max(0, Math.floor(Math.min(...xs) - pad));
  const y0 = Math.max(0, Math.floor(Math.min(...ys) - pad));
  const x1 = Math.min(width, Math.ceil(Math.max(...xs) + pad));
  const y1 = Math.min(height, Math.ceil(Math.max(...ys) + pad));
  if (x1 - x0 < 32 || y1 - y0 < 32) return full;
  return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
}

function cropped(src: HTMLCanvasElement, c: Crop): HTMLCanvasElement {
  if (c.x === 0 && c.y === 0 && c.w === src.width && c.h === src.height) return src;
  const out = document.createElement('canvas');
  out.width = c.w;
  out.height = c.h;
  out.getContext('2d')?.drawImage(src, c.x, c.y, c.w, c.h, 0, 0, c.w, c.h);
  return out;
}

/** 刻度座標（0–1000，最後一次截圖的那一塊）→ 病人座標（primary 的 LPS mm）。截圖後別動畫面。 */
export function rulerToWorld(api: ViewerApi, viewportId: string, x: number, y: number): Vec3 {
  const frozen = lastFrame.get(viewportId);
  if (frozen !== undefined) {
    const p = rulerToCropped(x, y, frozen.crop);
    const u = p.x / frozen.sx;
    const v = p.y / frozen.sy;
    const { o, ex, ey } = frozen;
    return [o[0] + ex[0] * u + ey[0] * v, o[1] + ex[1] * u + ey[1] * v, o[2] + ex[2] * u + ey[2] * v];
  }
  const ctx = api.commands.toolContext(viewportId);
  const shot = api.commands.captureViewport(viewportId);
  if (ctx === null || shot === null) throw new CommandError('NO_VIEWPORT', t('這一格還沒準備好'));
  const p = rulerToCropped(x, y, lastCrop.get(viewportId) ?? { x: 0, y: 0, w: shot.width, h: shot.height });
  const { sx, sy } = ctx.cssToBackingScale();
  return ctx.canvasToWorld(p.x / sx, p.y / sy);
}

/**
 * 畫面上顯示的切片號（格子右上角「79 / 99」的 79）。agent 說的、人在提示裡說的「第幾片」都是這個號碼。
 * 捲軸（`sliceNav`）的位置跟它可能反向（依影像的方向）；斜面沒有號碼 → 捲軸位置＋1。
 */
export function shownSlice(api: ViewerApi, viewportId: string): number | null {
  const nav = api.commands.sliceNav(viewportId);
  if (nav === null) return null;
  const m = /^(\d+)\s*\//.exec(api.commands.sliceLabel(viewportId));
  return m ? Number(m[1]) : nav.index + 1;
}

/** 畫面上的第 `slice` 片 → 捲軸位置（0 起）。從目前這一片看出同向或反向；看不出來（正中間那一片）先當同向。 */
function navIndexOf(api: ViewerApi, viewportId: string, slice: number): number {
  const nav = api.commands.sliceNav(viewportId);
  const shown = shownSlice(api, viewportId);
  if (nav === null || shown === null) return slice - 1;
  const reversed = shown - 1 === nav.count - 1 - nav.index && shown - 1 !== nav.index;
  return reversed ? nav.count - slice : slice - 1;
}

/** 換到畫面上的第 `slice` 片（換完再核對一次號碼；反了就換到另一頭的那一片）。 */
export async function gotoShownSlice(api: ViewerApi, viewportId: string, slice: number): Promise<void> {
  const nav = api.commands.sliceNav(viewportId);
  if (nav === null) return;
  api.commands.goToSlice(viewportId, navIndexOf(api, viewportId, slice));
  await settle();
  if (shownSlice(api, viewportId) !== slice) {
    api.commands.goToSlice(viewportId, nav.count - slice);
    await settle();
  }
}

function structureRow(api: ViewerApi, id: string): ViewerApi['state']['structures'][number] {
  const st = api.state.structures.find((s) => s.structureId === id);
  if (st === undefined) throw new CommandError('NO_STRUCTURE', t('沒有這個結構：{id}', { id }));
  return st;
}

function volumeOf(v: number | number[]): number {
  return Array.isArray(v) ? (v[0] ?? 0) : v;
}

const STATE: CommandSpec<Record<string, never>> = {
  id: 'viewer.state',
  title: msg('目前的病例與畫面'),
  description: 'The open case, its structures (id, name, volume in cc, editable, drawn by an agent) and the 2D viewports with their current slice (1-based) and slice count.',
  params: { type: 'object', properties: {} },
  group: 'case',
  write: false,
  run(_args, api) {
    return {
      caseId: api.state.caseId,
      studyId: api.state.studyId,
      structures: api.state.structures.map((s) => ({
        id: s.structureId,
        name: s.name ?? s.structureId,
        volumeCc: Math.round(volumeOf(s.volumeCc) * 10) / 10,
        editable: s.editable !== false,
        agent: s.agent ?? null,
        visible: api.state.layers.find((l) => l.kind === 'mask' && l.contentRef === s.structureId)?.visible ?? false,
      })),
      viewports: api.commands.viewportCameras().map((c) => {
        const nav = api.commands.sliceNav(c.viewportId);
        return { viewportId: c.viewportId, orientation: c.orientation, slice: shownSlice(api, c.viewportId), count: nav?.count ?? null };
      }),
    };
  },
};

const GOTO: CommandSpec<{ orientation?: string; slice: number }> = {
  id: 'viewer.goto_slice',
  title: msg('換到某一張切片'),
  description: 'Move a viewport (default axial) to slice number `slice` (1-based, the number shown in the corner of the viewport).',
  params: { type: 'object', properties: { orientation: { enum: ['axial', 'coronal', 'sagittal'] }, slice: { type: 'integer', minimum: 1 } }, required: ['slice'] },
  group: 'case',
  write: false,
  async run(args, api) {
    const vp = viewportOf(api, orientationArg(args.orientation));
    const nav = api.commands.sliceNav(vp);
    if (nav === null) throw new CommandError('NO_VIEWPORT', t('這一格還沒準備好'));
    const slice = Math.round(num(args.slice, 'slice'));
    if (slice < 1 || slice > nav.count) throw new CommandError('BAD_SLICE', t('切片要在 1–{count}', { count: nav.count }));
    await gotoShownSlice(api, vp, slice);
    return { slice: shownSlice(api, vp), count: nav.count };
  },
};

/** 換片、換結構之後等畫面畫好（重切與輪廓是非同步的）。 */
export function settle(ms = 350): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

const WAIT_SAVED: CommandSpec<{ timeout_s?: number }> = {
  id: 'viewer.wait_saved',
  title: msg('等編輯存好'),
  description: 'Wait until every edit has been saved to the server (the structure volumes are then up to date).',
  params: { type: 'object', properties: { timeout_s: { type: 'number' } } },
  group: 'case',
  write: false,
  async run(args, api) {
    const deadline = Date.now() + 1000 * Math.min(120, Math.max(1, args.timeout_s ?? 30));
    await settle(150);
    while (!api.state.editsFlushed) {
      if (Date.now() > deadline) throw new CommandError('NOT_SAVED', t('編輯還沒存好'));
      await settle(200);
    }
    await settle(200);
    return { ok: true };
  },
};

const SNAPSHOT: CommandSpec<{ orientation?: string; ruler?: boolean; marks?: Mark[]; maxSide?: number; jpeg?: boolean }> = {
  id: 'viewer.snapshot',
  title: msg('截圖'),
  description:
    'Picture of a viewport (default axial) as the user sees it (image and structure outlines). With `ruler` (default true) the picture has a 0–1000 ruler on its border; positions you give back use that ruler. `marks` draws earlier clicks.',
  params: {
    type: 'object',
    properties: {
      orientation: { enum: ['axial', 'coronal', 'sagittal'] },
      ruler: { type: 'boolean' },
      marks: { type: 'array', items: { type: 'object' } },
    },
  },
  group: 'case',
  write: false,
  run(args, api) {
    const vp = viewportOf(api, orientationArg(args.orientation));
    const full = api.commands.captureViewport(vp);
    if (full === null) throw new CommandError('NO_VIEWPORT', t('這一格還沒準備好'));
    const crop = imageCrop(api, vp, full.width, full.height);
    lastCrop.set(vp, crop);
    freeze(api, vp, crop);
    const shot = cropped(full, crop);
    const out = args.ruler === false ? scaled(shot, args.maxSide ?? 700) : rulerImage(shot, args.marks ?? [], args.maxSide ?? 900);
    const nav = api.commands.sliceNav(vp);
    return { image: dataUrl(out, args.jpeg ? 'image/jpeg' : 'image/png'), slice: shownSlice(api, vp), count: nav?.count ?? null };
  },
};

const OVERVIEW: CommandSpec<{ orientation?: string; every?: number; cols?: number }> = {
  id: 'viewer.overview',
  title: msg('切片總覽'),
  description: 'One picture with every `every`-th slice (default 5) of a viewport, each labelled with its slice number, for finding where an organ is. Returns to the slice it started from.',
  params: { type: 'object', properties: { orientation: { enum: ['axial', 'coronal', 'sagittal'] }, every: { type: 'integer', minimum: 1 }, cols: { type: 'integer', minimum: 1 } } },
  group: 'case',
  write: false,
  async run(args, api) {
    const vp = viewportOf(api, orientationArg(args.orientation));
    const nav = api.commands.sliceNav(vp);
    if (nav === null) throw new CommandError('NO_VIEWPORT', t('這一格還沒準備好'));
    const every = Math.max(1, Math.round(args.every ?? 5));
    const tiles: { canvas: HTMLCanvasElement; label: string; slice: number }[] = [];
    for (let s = 1; s <= nav.count; s += every) {
      api.commands.goToSlice(vp, s - 1);
      await settle(250);
      const shot = api.commands.captureViewport(vp);
      // 標畫面上顯示的號碼（跟捲軸可能反向）；照號碼排
      const shown = shownSlice(api, vp) ?? s;
      if (shot !== null) tiles.push({ canvas: scaled(cropped(shot, imageCrop(api, vp, shot.width, shot.height)), 300), label: `slice ${shown}`, slice: shown });
    }
    tiles.sort((a, b) => a.slice - b.slice);
    api.commands.goToSlice(vp, nav.index);
    await settle();
    return { image: dataUrl(mosaic(tiles, Math.max(1, Math.round(args.cols ?? 5))), 'image/jpeg', 0.9), slices: tiles.map((x) => x.slice), count: nav.count };
  },
};

const POINT: CommandSpec<{ orientation?: string; x: number; y: number }> = {
  id: 'viewer.point',
  title: msg('刻度座標換病人座標'),
  description: 'Convert a position on the last ruler picture of a viewport (x, y from 0 to 1000) to patient coordinates (LPS, mm), as the view was when that picture was taken.',
  params: { type: 'object', properties: { orientation: { enum: ['axial', 'coronal', 'sagittal'] }, x: { type: 'number' }, y: { type: 'number' } }, required: ['x', 'y'] },
  group: 'case',
  write: false,
  run(args, api) {
    const vp = viewportOf(api, orientationArg(args.orientation));
    const x = num(args.x, 'x');
    const y = num(args.y, 'y');
    if (x < 0 || x > 1000 || y < 0 || y > 1000) throw new CommandError('BAD_ARGS', t('座標要在 0–1000'));
    return { world: rulerToWorld(api, vp, x, y) };
  },
};

const CROSSHAIR: CommandSpec<{ world: Vec3 }> = {
  id: 'viewer.crosshair',
  title: msg('十字線移到一點'),
  description: 'Move the crosshair (all viewports) to a point in patient coordinates, for example to look at a click in the coronal view.',
  params: { type: 'object', properties: { world: { type: 'array', items: { type: 'number' }, minItems: 3, maxItems: 3 } }, required: ['world'] },
  group: 'case',
  write: false,
  async run(args, api) {
    api.commands.moveCrosshair(args.world);
    await settle();
    return { ok: true };
  },
};

const SHOW: CommandSpec<{ structure_ids: string[]; visible: boolean; only?: boolean }> = {
  id: 'viewer.show_structures',
  title: msg('顯示或隱藏結構'),
  description: 'Show or hide structures in the viewer. With `only`, every other structure is hidden.',
  params: { type: 'object', properties: { structure_ids: { type: 'array', items: { type: 'string' } }, visible: { type: 'boolean' }, only: { type: 'boolean' } }, required: ['structure_ids', 'visible'] },
  group: 'case',
  write: false,
  async run(args, api) {
    const wanted = new Set(args.structure_ids);
    for (const layer of api.state.layers) {
      if (layer.kind !== 'mask') continue;
      if (wanted.has(layer.contentRef)) api.commands.setVisible(layer.layerId, args.visible);
      else if (args.only) api.commands.setVisible(layer.layerId, false);
    }
    await settle();
    return { ok: true };
  },
};

const CREATE: CommandSpec<{ name: string; color?: [number, number, number] }> = {
  id: 'structure.create',
  title: msg('新增結構'),
  description: 'Create an empty structure in your work set of the open case and select it. Returns its id.',
  params: { type: 'object', properties: { name: { type: 'string' }, color: { type: 'array', items: { type: 'integer' } } }, required: ['name'] },
  group: 'structures',
  write: true,
  async run(args, api) {
    const name = String(args.name ?? '').trim();
    if (!name) throw new CommandError('BAD_ARGS', t('要有名稱'));
    const hue = (api.state.structures.length * 67) % 360;
    const created = await api.commands.createStructure({ name, colorRgb: args.color ?? hslToRgb(hue / 360, 0.75, 0.55) });
    await api.commands.refreshStructures();
    return { structure_id: created.structureId };
  },
};

const SELECT: CommandSpec<{ structure_id: string }> = {
  id: 'structure.select',
  title: msg('選結構'),
  description: 'Make a structure the one being drawn (the target of editing tools).',
  params: { type: 'object', properties: { structure_id: { type: 'string' } }, required: ['structure_id'] },
  group: 'case',
  write: false,
  run(args, api) {
    structureRow(api, args.structure_id);
    const r = api.commands.setActiveStructure(args.structure_id);
    if (!r.ok) throw new CommandError('NOT_EDITABLE', r.reason ?? t('這個結構不能改'));
    return { ok: true };
  },
};

const UNDO: CommandSpec<Record<string, never>> = {
  id: 'structure.undo',
  title: msg('復原上一步'),
  description: 'Undo the last edit (for example the last interactive segmentation prompt).',
  params: { type: 'object', properties: {} },
  group: 'structures',
  write: true,
  async run(_args, api) {
    if (!api.state.canUndo) throw new CommandError('NOTHING_TO_UNDO', t('沒有可以復原的'));
    api.commands.undo();
    await settle(600);
    return { ok: true };
  },
};

export interface CheckRow {
  readonly structure_id: string;
  readonly name: string;
  readonly volume_cc: number;
  readonly range_cc: [number, number] | null;
  readonly target: boolean;
  readonly overlaps: readonly { structure_id: string; name: string; cc: number; fraction: number; expected: boolean }[];
  /** 橫切面寬度、頭腳長度（mm）；超過上限時帶上限 */
  readonly size_mm?: { width: number; head_foot: number; max_width?: number; max_head_foot?: number } | null;
  readonly flags: readonly string[];
  readonly ok: boolean;
}

const CHECKS: CommandSpec<{ structure_ids: string[]; expected?: Record<string, [number, number]> }> = {
  id: 'structure.checks',
  title: msg('檢查結構'),
  description: 'Check structures with numbers: volume against the usual adult range (or `expected` per id, in cc), and overlap with other structures of the same set.',
  params: { type: 'object', properties: { structure_ids: { type: 'array', items: { type: 'string' } }, expected: { type: 'object' } }, required: ['structure_ids'] },
  group: 'structures',
  write: false,
  async run(args, api) {
    if (api.state.studyId === null) throw new CommandError('NO_CASE', t('沒有開著的病例'));
    const expected = Object.entries(args.expected ?? {})
      .map(([id, [lo, hi]]) => `${id}:${lo}:${hi}`)
      .join(',');
    const q = new URLSearchParams({ ids: args.structure_ids.join(','), ...(expected ? { expected } : {}) });
    const out = await api.http.getJson<{ items: CheckRow[] }>(`/studies/${encodeURIComponent(api.state.studyId)}/structure-checks?${q.toString()}`);
    return out;
  },
};

/** 伺服器檢查的一項（擋下或提醒）。說明是英文的（給模型讀）。 */
export interface AimIssue {
  readonly code: string;
  readonly message: string;
}

/** `structure.aim` 的結果：三面圖＋落點的事實與檢查。 */
export interface AimResult {
  readonly image: string;
  /** 檢查與三面圖通過的那一點（框的中心；套索、塗抹裡最靠近重心的點）。 */
  readonly center?: Vec3;
  readonly hu: number;
  readonly hu_near: { readonly mean: number; readonly sd: number; readonly radius_mm: number };
  readonly in_body: boolean;
  readonly inside: readonly string[];
  readonly slices: { readonly axial: number; readonly coronal: number; readonly sagittal: number };
  readonly blocks: readonly AimIssue[];
  readonly warnings: readonly AimIssue[];
}

/** `structure.inspect` 的結果：3D 摘要與警告（空的結構沒有圖）。 */
export interface InspectResult {
  readonly image?: string;
  readonly empty: boolean;
  readonly volume_cc: number;
  readonly slices?: { readonly axial: [number, number]; readonly coronal: [number, number]; readonly sagittal: [number, number] };
  readonly extent_mm?: { readonly left_right: number; readonly front_back: number; readonly head_foot: number };
  readonly pieces?: number;
  readonly warnings: readonly AimIssue[];
}

const vec = (v: Vec3): string => v.map((x) => x.toFixed(2)).join(',');

const AIM: CommandSpec<{ structure_id: string; world: Vec3; world2?: Vec3; shape?: 'lasso' | 'scribble'; path?: Vec3[]; positive?: boolean; fov_mm?: number }> = {
  id: 'structure.aim',
  title: msg('瞄準'),
  description:
    'Check a prompt before giving it to nnInteractive: a point (patient coordinates), a box (`world2` the other corner on the same axial slice), or a lasso or scribble (`shape` and `path`, points on one axial slice). One picture with the axial, coronal and sagittal planes through the point or the centre of the shape (cyan cross), the HU there, whether it is inside the body and inside other structures; for a lasso or scribble also how much lies outside the body or in another structure. `blocks` lists obvious mistakes (outside the body, inside a structure it must not overlap): do not prompt there.',
  params: {
    type: 'object',
    properties: {
      structure_id: { type: 'string' },
      world: { type: 'array', items: { type: 'number' } },
      world2: { type: 'array', items: { type: 'number' } },
      shape: { type: 'string', enum: ['lasso', 'scribble'] },
      path: { type: 'array', items: { type: 'array', items: { type: 'number' } } },
      positive: { type: 'boolean' },
      fov_mm: { type: 'number' },
    },
    required: ['structure_id', 'world'],
  },
  group: 'structures',
  write: false,
  async run(args, api) {
    if (api.state.studyId === null) throw new CommandError('NO_CASE', t('沒有開著的病例'));
    structureRow(api, args.structure_id);
    const q = new URLSearchParams({ structure_id: args.structure_id, world: vec(args.world), positive: String(args.positive !== false) });
    if (args.world2) q.set('world2', vec(args.world2));
    if (args.shape && args.path) {
      q.set('shape', args.shape);
      q.set('path', args.path.map(vec).join(';'));
    }
    if (args.fov_mm) q.set('fov_mm', String(args.fov_mm));
    return api.http.getJson<AimResult>(`/studies/${encodeURIComponent(api.state.studyId)}/agent-aim?${q.toString()}`);
  },
};

export interface AutoContourResult {
  readonly items: readonly { structure_id: string; model_roi: string; volume_cc: number }[];
  readonly missing: readonly string[];
  readonly job_id?: string;
  readonly seconds?: number;
}

const AUTO_CONTOUR: CommandSpec<{ structures: { structure_id: string; name: string }[] }> = {
  id: 'structure.auto_contour',
  title: msg('自動圈選模型'),
  description:
    'Contour organs at risk with the automatic segmentation model (nnU-Net plugin) in one run: give structures already created (structure_id) with their ROI names; the model result is written into each. Names the model does not cover come back in `missing`. Takes about a minute.',
  params: {
    type: 'object',
    properties: { structures: { type: 'array', items: { type: 'object', properties: { structure_id: { type: 'string' }, name: { type: 'string' } }, required: ['structure_id', 'name'] } } },
    required: ['structures'],
  },
  group: 'plugins',
  write: true,
  async run(args, api) {
    if (api.state.studyId === null) throw new CommandError('NO_CASE', t('沒有開著的病例'));
    for (const s of args.structures) structureRow(api, s.structure_id);
    return api.http.postJson<AutoContourResult>(`/studies/${encodeURIComponent(api.state.studyId)}/agent-auto-contour`, { structures: args.structures });
  },
};

const INSPECT: CommandSpec<{ structure_id: string; world?: Vec3; expect?: [number, number]; fov_mm?: number }> = {
  id: 'structure.inspect',
  title: msg('看結構的 3D 樣子'),
  description:
    'How a structure looks in 3D: the axial, coronal and sagittal planes through a point (default its centre) with its outline, its extent (slices, mm, pieces) and warnings (leaked beyond the `expect` axial slices, reaches the image edge, air inside, unusual volume, overlaps). Wait until edits are saved first.',
  params: {
    type: 'object',
    properties: {
      structure_id: { type: 'string' },
      world: { type: 'array', items: { type: 'number' } },
      expect: { type: 'array', items: { type: 'integer' } },
      fov_mm: { type: 'number' },
    },
    required: ['structure_id'],
  },
  group: 'structures',
  write: false,
  async run(args, api) {
    if (api.state.studyId === null) throw new CommandError('NO_CASE', t('沒有開著的病例'));
    structureRow(api, args.structure_id);
    const q = new URLSearchParams({ structure_id: args.structure_id });
    if (args.world) q.set('world', vec(args.world));
    if (args.expect) q.set('expect', args.expect.map((v) => String(Math.round(v))).join(','));
    if (args.fov_mm) q.set('fov_mm', String(args.fov_mm));
    return api.http.getJson<InspectResult>(`/studies/${encodeURIComponent(api.state.studyId)}/agent-inspect?${q.toString()}`);
  },
};

const OPS: CommandSpec<Record<string, never>> = {
  id: 'structure.list_ops',
  title: msg('列出結構運算'),
  description: 'Server-side structure operations (margins, booleans, smoothing…) with their parameter schemas.',
  params: { type: 'object', properties: {} },
  group: 'structures',
  write: false,
  async run(_args, api) {
    return { ops: await api.commands.listOps() };
  },
};

const RUN_OP: CommandSpec<{ structure_id: string; op: string; params?: Record<string, unknown> }> = {
  id: 'structure.run_op',
  title: msg('結構運算'),
  description: 'Run a server-side structure operation (see structure.list_ops) on a structure; the result replaces its contour as one undo step.',
  params: { type: 'object', properties: { structure_id: { type: 'string' }, op: { type: 'string' }, params: { type: 'object' } }, required: ['structure_id', 'op'] },
  group: 'structures',
  write: true,
  async run(args, api) {
    structureRow(api, args.structure_id);
    await api.commands.runPostprocess(args.structure_id, args.op, args.params ?? {});
    return { ok: true };
  },
};

export const VIEWER_COMMANDS: readonly CommandSpec<never, unknown>[] = [
  STATE,
  GOTO,
  WAIT_SAVED,
  SNAPSHOT,
  OVERVIEW,
  POINT,
  CROSSHAIR,
  SHOW,
  CREATE,
  SELECT,
  UNDO,
  CHECKS,
  AIM,
  INSPECT,
  AUTO_CONTOUR,
  OPS,
  RUN_OP,
];

export function hslToRgb(h: number, s: number, l: number): [number, number, number] {
  const f = (n: number): number => {
    const k = (n + h * 12) % 12;
    const a = s * Math.min(l, 1 - l);
    return Math.round(255 * (l - a * Math.max(-1, Math.min(k - 3, 9 - k, 1))));
  };
  return [f(0), f(8), f(4)];
}
