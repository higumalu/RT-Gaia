/**
 * 核心內建擴充點的註冊入口。
 *
 * 🔴 **必須在第一次 React render 之前呼叫**，不能放在 `useEffect` 裡。
 *
 * 註冊表不是 reactive 的，而 `Toolbar` 在 render 時就呼叫 `listTools()`。
 * 放進 effect 的症狀是**工具列永遠是空的**——畫面不會報錯、console 也乾淨，
 * 只是少了東西。（這個 bug 是用真的 Chrome 載入頁面才發現的。）
 */

import { AIR_DOSE_KIND, registerAirDoseModule } from './raster/airDoseModule';
import { registerBuiltins } from './raster/builtins';
import { registerBuiltinColormaps } from './raster/colormaps';
import { DOSE_KIND, registerDoseModule } from './raster/doseModule';
import { GAMMA_KIND, registerGammaModule } from './raster/gammaModule';
import { listLayerKinds } from './raster/kinds';
import { listLayerRenderers } from './raster/registry';
import { registerUncertaintyModule, UNCERTAINTY_KIND } from './raster/uncertaintyModule';
import { DISPLACEMENT_KIND, registerDisplacementModule } from './raster/displacementModule';
import { LETD_KIND, registerLetdModule } from './raster/letdModule';
import { registerVoxelStorage } from './scene/volumeStore';
import { registerBuiltinTools } from './tools/builtins';
import { hasZstdDecoder } from './transport/decode';
import { registerDefaultZstdDecoder } from './transport/zstd';

/** 冪等：重複呼叫（StrictMode、測試）不會重複註冊。 */
export function registerCoreBuiltins(): void {
  if (listLayerRenderers().length === 0 || listLayerKinds().length === 0) registerBuiltins();
  registerBuiltinColormaps();
  // 劑量是第一個「非核心」kind —— 走的是與第三方模組相同的註冊路徑
  registerDoseModule();
  registerVoxelStorage(DOSE_KIND, 'volume');
  // γ 圖：體素跟劑量一樣是 f32 volume，但是自己的 kind（不是劑量）
  registerGammaModule();
  registerVoxelStorage(GAMMA_KIND, 'volume');
  // 劑量計算的統計不確定度：同上，不是劑量
  registerUncertaintyModule();
  registerVoxelStorage(UNCERTAINTY_KIND, 'volume');
  // 形變配準的位移大小（mm）：同上，不是劑量
  registerDisplacementModule();
  registerVoxelStorage(DISPLACEMENT_KIND, 'volume');
  // 質子的 LETd（keV/µm）：同上，不是劑量
  registerLetdModule();
  registerVoxelStorage(LETD_KIND, 'volume');
  // 空氣裡的劑量（只顯示）：借劑量的 colorwash，不是劑量
  registerAirDoseModule();
  registerVoxelStorage(AIR_DOSE_KIND, 'volume');
  // 逐 id 冪等 —— 不能用「空的才註冊」：模組可能已先註冊自己的工具（曾經因此回歸）
  registerBuiltinTools();
  // 🔴 少了這個，真瀏覽器一載入影像就 `[W8] 尚未註冊解壓器`（見 transport/zstd.ts）
  if (!hasZstdDecoder()) registerDefaultZstdDecoder();
}
