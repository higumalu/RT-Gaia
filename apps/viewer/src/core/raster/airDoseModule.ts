/**
 * 空氣裡的劑量 —— `kind:'air'`，沿用劑量的 colorwash renderer（只畫色塊，不畫等劑量線）。
 *
 * 計算出來的劑量在空氣裡不報（密度 < 0.02 g/cm³ 的體素是 NaN）；Monte Carlo 在那些體素算到的是空氣自己的劑量，
 * 雜訊也大。後端把它另外存成主劑量的附屬（`quantity=air`，其他體素 NaN），**不是劑量**：自己一個 kind，
 * DVH、運算、存成 RTDOSE 都碰不到它。主劑量的 `params.air_ref` 指到它；看不看由主劑量的 `params.show_air`
 * 決定，顯示參數（色階、範圍、閾值、透明度）跟著主劑量（`ViewerHost.syncAirDose`），所以兩層拼起來就是完整的模擬結果。
 */

import type { Layer } from '../layers/types';
import { DOSE_COLORWASH_RENDERER, doseDisplayOf } from './doseModule';
import { listLayerKinds, registerLayerKind } from './kinds';

export const AIR_DOSE_KIND = 'air';

/** 主劑量的空氣附屬（`params.air_ref`）的 layerId；沒有 → null。 */
export function airDoseLayerId(parent: Pick<Layer, 'params'>): string | null {
  const ref = parent.params?.['air_ref'];
  return typeof ref === 'string' && ref.length > 0 ? `dose:${ref}` : null;
}

/** 空氣附屬該有的樣子：主劑量看得到而且勾了 `show_air` 才看得到；透明度與顯示參數照主劑量，不畫等劑量線。 */
export function airDoseFollow(parent: Pick<Layer, 'visible' | 'opacity' | 'params'>): { visible: boolean; opacity: number; params: Record<string, unknown> } {
  return {
    visible: parent.visible && parent.params?.['show_air'] === true,
    opacity: parent.opacity,
    params: { ...(parent.params ?? {}), quantity: AIR_DOSE_KIND, isolines: false },
  };
}

/** 註冊空氣劑量的 kind。冪等；要在 `registerDoseModule()` 之後（借它的 renderer）。 */
export function registerAirDoseModule(): void {
  if (listLayerKinds().some((k) => k.kind === AIR_DOSE_KIND)) return;
  registerLayerKind({
    kind: AIR_DOSE_KIND,
    resolveRenderers: (layer, vp) => (vp.is3D || !doseDisplayOf(layer).colorwash ? [] : [DOSE_COLORWASH_RENDERER]),
  });
}
