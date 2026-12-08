/**
 * `keepDisplayState`：後端重送場景時，同一個 layer 沿用畫面上的顯示設定（勾選、透明度、色階、窗寬窗位、融合、輪廓樣式、
 * 只在前端的參數）；新的 layer、換了 kind 的照後端。
 */

import { describe, expect, it } from 'vitest';

import { keepDisplayState, type Layer } from '../src/core';

function image(layerId: string, patch: Partial<Layer> = {}): Layer {
  return { layerId, kind: 'image', label: layerId, groupId: null, frameOfReferenceUid: 'F', contentRef: layerId, visible: false, opacity: 1, order: 0, ...patch };
}

describe('keepDisplayState', () => {
  it('keeps what the user set on a layer the server sends again', () => {
    const before = [image('mr', { visible: true, opacity: 0.5, blendMode: 'checkerboard', colormap: 'magenta', windowLevel: { center: 400, width: 800 }, params: { checkerboard_px: 48 } })];
    const after = keepDisplayState(before, [image('mr', { label: 'MR (aligned)', params: { derived: { kind: 'x' } } })]);
    expect(after[0]).toMatchObject({ label: 'MR (aligned)', visible: true, opacity: 0.5, blendMode: 'checkerboard', colormap: 'magenta', windowLevel: { center: 400, width: 800 } });
    expect(after[0]!.params).toEqual({ checkerboard_px: 48, derived: { kind: 'x' } });
  });

  it('lets the server win on keys it sends and keeps the mask style', () => {
    const mask = (patch: Partial<Layer>): Layer => ({ ...image('mask:brain'), kind: 'mask', ...patch });
    const after = keepDisplayState([mask({ visible: false, renderStyle: 'outline', params: { a: 1 } })], [mask({ visible: true, renderStyle: 'fill', params: { a: 2 } })]);
    expect(after[0]).toMatchObject({ visible: false, renderStyle: 'outline', params: { a: 2 } });
  });

  it('uses the server defaults for new layers and for a layer that changed kind', () => {
    const after = keepDisplayState([image('a', { visible: true })], [image('b'), { ...image('a'), kind: 'dose' }]);
    expect(after.map((l) => l.visible)).toEqual([false, false]);
  });
});
