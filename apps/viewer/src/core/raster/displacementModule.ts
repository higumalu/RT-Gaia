/**
 * 位移模組 —— `kind:'displacement'` ＋ 兩個 renderer（色階、等位移線）。
 *
 * 形變配準（DIR）的位移大小 |u|（mm，當天的解剖上）：劑量計算選了形變配準時，載入結果一起產生，預設隱藏。體素跟劑量
 * 走同一條路（後端 `quantity=displacement` 的暫存結果、float32），但**不是劑量**：自己一個 kind，DVH、運算、圖例的
 * Gy 都碰不到它。色階跟不確定度同一組顏色（0 深藍 → 上限紅），等位移線預設 3 mm。
 *
 * ## `Layer.params`
 *
 * ```
 * max_mm        色階上限（mm）
 * threshold_mm  等位移線的值（mm）
 * ── 前端可改的顯示參數 ──
 * colorwash     boolean（預設 true）
 * isolines      boolean：等位移線（預設 true）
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
import { uncertaintyColorFraction, uncertaintyLut } from './uncertaintyModule';

export const DISPLACEMENT_KIND = 'displacement';
export const DISPLACEMENT_COLORWASH_RENDERER = 'displacement-colorwash';
export const DISPLACEMENT_ISOLINE_RENDERER = 'displacement-isoline';
export const DISPLACEMENT_COLORMAP = 'displacement';
const ISOLINE_WIDTH_PX = 1.5;
const LINE_RGB: readonly [number, number, number] = [255, 255, 255];

export interface DisplacementDisplay {
  /** 配準的 Jacobian 行列式圖（`params.field === 'jacobian'`）：色階 0 … `maxMm`（無單位），≤ 0（摺疊）塗最深的色。 */
  readonly jacobian: boolean;
  readonly maxMm: number;
  readonly thresholdMm: number;
  readonly colorwash: boolean;
  readonly isolines: boolean;
}

export function displacementDisplayOf(layer: Pick<Layer, 'params'>): DisplacementDisplay {
  const p = layer.params ?? {};
  const num = (v: unknown, fallback: number): number => (typeof v === 'number' && Number.isFinite(v) && v > 0 ? v : fallback);
  return { jacobian: p['field'] === 'jacobian', maxMm: num(p['max_mm'], 10), thresholdMm: num(p['threshold_mm'], 3), colorwash: p['colorwash'] !== false, isolines: p['isolines'] !== false };
}

function drawColorwash(ctx: CpuContext, layer: Layer): void {
  const d = displacementDisplayOf(layer);
  if (!d.colorwash) return;
  const plane = reslicedDose(ctx, layer);
  if (plane === null) return;
  const gray = new Uint8Array(plane.length);
  const coverage = new Uint8Array(plane.length);
  for (let i = 0; i < plane.length; i += 1) {
    const v = plane[i]!;
    if (Number.isNaN(v) || (v < 0 && !d.jacobian)) continue; // 網格外 → 透明（Jacobian 的負值是摺疊，要畫）
    coverage[i] = 1;
    gray[i] = Math.round(uncertaintyColorFraction(Math.max(0, v), d.maxMm) * 255);
  }
  compositeOver({ target: ctx.target, gray, lut: getColormap(DISPLACEMENT_COLORMAP), opacity: layer.opacity, coverage, thresholdU8: 0 });
}

function drawIsoline(ctx: CpuContext, layer: Layer): void {
  const d = displacementDisplayOf(layer);
  if (!d.isolines) return;
  const plane = reslicedDose(ctx, layer);
  if (plane === null) return;
  const segments = ctx.resampler.marchingSquares(isolineField(plane), ctx.target.width, ctx.target.height, d.thresholdMm);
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

/** 註冊位移模組。冪等。 */
export function registerDisplacementModule(): void {
  if (!hasColormap(DISPLACEMENT_COLORMAP)) registerColormap(DISPLACEMENT_COLORMAP, uncertaintyLut());
  if (hasLayerRenderer(DISPLACEMENT_COLORWASH_RENDERER)) return;
  registerLayerRenderer({
    rendererId: DISPLACEMENT_COLORWASH_RENDERER,
    form: 'F1',
    zBand: 'overlay',
    supportsTemporal: false,
    gpu: notImplemented(DISPLACEMENT_COLORWASH_RENDERER) as never,
    cpu: { kind: 'supported', render: attach(DISPLACEMENT_COLORWASH_RENDERER), draw: drawColorwash },
  });
  registerLayerRenderer({
    rendererId: DISPLACEMENT_ISOLINE_RENDERER,
    form: 'F3',
    zBand: 'annotation',
    supportsTemporal: false,
    gpu: notImplemented(DISPLACEMENT_ISOLINE_RENDERER) as never,
    cpu: { kind: 'supported', render: attach(DISPLACEMENT_ISOLINE_RENDERER), draw: drawIsoline },
  });
  registerLayerKind({
    kind: DISPLACEMENT_KIND,
    resolveRenderers: (layer, vp) => {
      if (vp.is3D) return [];
      const d = displacementDisplayOf(layer);
      return [...(d.colorwash ? [DISPLACEMENT_COLORWASH_RENDERER] : []), ...(d.isolines ? [DISPLACEMENT_ISOLINE_RENDERER] : [])];
    },
  });
}
