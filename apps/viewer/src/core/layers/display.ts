/**
 * 後端重送整個場景（`scene.replace`：接受配準、提交對位、合併結構…）時，同一個 layer 沿用使用者在這個畫面上的顯示設定。
 *
 * 顯示設定只存在前端的 layer 物件上（勾選、透明度、色階、窗寬窗位、融合方式、輪廓樣式、`params` 裡只有前端用的鍵，
 * 例如棋盤格的格子大小）；後端送來的是新物件、帶著載入時的預設值。直接換掉 → 使用者正在用棋盤格看 MR 對 CT，
 * 一按「接受」MR 就被關掉、融合回到疊合。新出現的 layer 照後端的預設。
 */

import type { Layer } from './types';

/** `incoming` 裡跟 `previous` 同一個 `layerId`（同一種 kind）的 layer 換上原本的顯示設定；回傳新的陣列。 */
export function keepDisplayState(previous: readonly Layer[], incoming: readonly Layer[]): Layer[] {
  const before = new Map(previous.map((l) => [l.layerId, l]));
  return incoming.map((layer) => {
    const old = before.get(layer.layerId);
    if (old === undefined || old.kind !== layer.kind) return layer;
    const kept: Layer = { ...layer, visible: old.visible, opacity: old.opacity };
    if (old.windowLevel !== undefined) kept.windowLevel = old.windowLevel;
    if (old.colormap !== undefined) kept.colormap = old.colormap;
    if (old.blendMode !== undefined) kept.blendMode = old.blendMode;
    if (old.renderStyle !== undefined) kept.renderStyle = old.renderStyle;
    // 後端送的鍵以後端為準（例：劑量的附屬圖層參照）；只在前端的鍵（棋盤格大小、色階範圍）留著
    if (old.params !== undefined) kept.params = { ...old.params, ...(layer.params ?? {}) };
    return kept;
  });
}
