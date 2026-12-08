/**
 * LETd 模組 —— `kind:'letd'` ＋ 兩個 renderer（色階、等 LETd 線）。
 *
 * 質子劑量計算的劑量平均 LET（keV/µm；EPTN 的定義：水中、單位密度、一次 ＋ 二次質子、不限制）：載入結果時一起產生，
 * 預設隱藏；劑量低於參考最大值 10% 的地方是 NaN（不畫）。體素跟劑量走同一條路（後端 `quantity=letd` 的暫存結果、
 * float32），但**不是劑量**：自己一個 kind，DVH、運算、圖例的 Gy 都碰不到它。色階自己一組（深紫 → 橘 → 黃，跟
 * 劑量的 jet、不確定度的藍紅分得開），線預設 4 keV/µm。
 *
 * ## `Layer.params`
 *
 * ```
 * max_kev_um        色階上限（keV/µm）
 * threshold_kev_um  線的值（keV/µm）
 * ── 前端可改的顯示參數 ──
 * colorwash         boolean（預設 true）
 * isolines          boolean（預設 true）
 * ```
 */

import type { Layer } from '../layers/types';
import { makeStubHandle } from './builtins';
import { getColormap, hasColormap, registerColormap } from './colormaps';
import { compositeOver } from './composite';
import { isolineField, reslicedDose } from './doseModule';
import { registerLayerKind } from './kinds';
import { hasLayerRenderer, registerLayerRenderer } from './registry';
import type { Backend, CpuContext, LayerHandle, VectorStyle } from './types';

export const LETD_KIND = 'letd';
export const LETD_COLORWASH_RENDERER = 'letd-colorwash';
export const LETD_ISOLINE_RENDERER = 'letd-isoline';
export const LETD_COLORMAP = 'letd';
const ISOLINE_WIDTH_PX = 1.5;
const LINE_RGB: readonly [number, number, number] = [255, 255, 255];

export interface LetdDisplay {
  readonly maxKevUm: number;
  readonly thresholdKevUm: number;
  readonly colorwash: boolean;
  readonly isolines: boolean;
}

export function letdDisplayOf(layer: Pick<Layer, 'params'>): LetdDisplay {
  const p = layer.params ?? {};
  const num = (v: unknown, fallback: number): number => (typeof v === 'number' && Number.isFinite(v) && v > 0 ? v : fallback);
  return { maxKevUm: num(p['max_kev_um'], 10), thresholdKevUm: num(p['threshold_kev_um'], 4), colorwash: p['colorwash'] !== false, isolines: p['isolines'] !== false };
}

/** LETd 在色階上的位置（0–1）：0 → 0、≥ 上限 → 1。 */
export function letdColorFraction(kevUm: number, maxKevUm: number): number {
  if (!(kevUm > 0)) return 0;
  return Math.min(1, kevUm / Math.max(1e-6, maxKevUm));
}

/** 色階：0 深紫 → 1/3 紫紅 → 2/3 橘 → 1 黃（近似 plasma）。 */
export function letdLut(): Uint8Array {
  const stops: readonly (readonly [number, number, number, number])[] = [
    [0, 13, 8, 135],
    [1 / 3, 156, 23, 158],
    [2 / 3, 237, 121, 83],
    [1, 240, 249, 33],
  ];
  const lut = new Uint8Array(256 * 3);
  for (let k = 0; k < 256; k += 1) {
    const f = k / 255;
    let i = 0;
    while (i < stops.length - 2 && f > stops[i + 1]![0]) i += 1;
    const a = stops[i]!;
    const b = stops[i + 1]!;
    const u = (f - a[0]) / (b[0] - a[0]);
    for (let c = 0; c < 3; c += 1) lut[k * 3 + c] = Math.round(a[c + 1]! + (b[c + 1]! - a[c + 1]!) * u);
  }
  return lut;
}

function drawColorwash(ctx: CpuContext, layer: Layer): void {
  const d = letdDisplayOf(layer);
  if (!d.colorwash) return;
  const plane = reslicedDose(ctx, layer);
  if (plane === null) return;
  const gray = new Uint8Array(plane.length);
  const coverage = new Uint8Array(plane.length);
  for (let i = 0; i < plane.length; i += 1) {
    const v = plane[i]!;
    if (Number.isNaN(v) || v <= 0) continue; // 低劑量區、網格外 → 透明
    coverage[i] = 1;
    gray[i] = Math.round(letdColorFraction(v, d.maxKevUm) * 255);
  }
  compositeOver({ target: ctx.target, gray, lut: getColormap(LETD_COLORMAP), opacity: layer.opacity, coverage, thresholdU8: 0 });
}

function drawIsoline(ctx: CpuContext, layer: Layer): void {
  const d = letdDisplayOf(layer);
  if (!d.isolines) return;
  const plane = reslicedDose(ctx, layer);
  if (plane === null) return;
  const segments = ctx.resampler.marchingSquares(isolineField(plane), ctx.target.width, ctx.target.height, d.thresholdKevUm);
  const n = segments.length / 4;
  if (n === 0) return;
  const style: VectorStyle = { strokeRgba: [...LINE_RGB, Math.min(1, layer.opacity + 0.3)], lineWidthPx: ISOLINE_WIDTH_PX };
  ctx.paths.begin(`${layer.layerId}#threshold`, style);
  ctx.paths.segments(segments, n);
  ctx.paths.end();
}

function attach(rendererId: string) {
  return (ctx: CpuContext, layer: Layer): LayerHandle => makeStubHandle({ viewportId: ctx.viewportId, layerId: layer.layerId, rendererId });
}

type SupportedCpuBackend = Extract<Backend<CpuContext, unknown>, { kind: 'supported' }>;

function notImplemented(rendererId: string): SupportedCpuBackend {
  return { kind: 'supported', render: attach(rendererId) };
}

/** 註冊 LETd 模組。冪等。 */
export function registerLetdModule(): void {
  if (!hasColormap(LETD_COLORMAP)) registerColormap(LETD_COLORMAP, letdLut());
  if (hasLayerRenderer(LETD_COLORWASH_RENDERER)) return;
  registerLayerRenderer({
    rendererId: LETD_COLORWASH_RENDERER,
    form: 'F1',
    zBand: 'overlay',
    supportsTemporal: false,
    gpu: notImplemented(LETD_COLORWASH_RENDERER) as never,
    cpu: { kind: 'supported', render: attach(LETD_COLORWASH_RENDERER), draw: drawColorwash },
  });
  registerLayerRenderer({
    rendererId: LETD_ISOLINE_RENDERER,
    form: 'F3',
    zBand: 'annotation',
    supportsTemporal: false,
    gpu: notImplemented(LETD_ISOLINE_RENDERER) as never,
    cpu: { kind: 'supported', render: attach(LETD_ISOLINE_RENDERER), draw: drawIsoline },
  });
  registerLayerKind({
    kind: LETD_KIND,
    resolveRenderers: (layer, vp) => {
      if (vp.is3D) return [];
      const d = letdDisplayOf(layer);
      return [...(d.colorwash ? [LETD_COLORWASH_RENDERER] : []), ...(d.isolines ? [LETD_ISOLINE_RENDERER] : [])];
    },
  });
}
