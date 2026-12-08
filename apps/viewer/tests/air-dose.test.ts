/** 空氣裡的劑量（只顯示）：附屬 layer 跟著主劑量（看不看、透明度、顯示參數）、只畫 colorwash、不是劑量。 */

import { describe, expect, it } from 'vitest';

import type { Layer } from '../src/core';
import { registerCoreBuiltins } from '../src/core/bootstrap';
import { AIR_DOSE_KIND, airDoseFollow, airDoseLayerId } from '../src/core/raster/airDoseModule';
import { DOSE_COLORWASH_RENDERER } from '../src/core/raster/doseModule';
import { resolveRenderers } from '../src/core/raster/kinds';
import { voxelStorageOf } from '../src/core/scene/volumeStore';

const parent = (over: Partial<Layer> = {}): Pick<Layer, 'visible' | 'opacity' | 'params'> => ({
  visible: true,
  opacity: 0.45,
  params: { max_gy: 26, air_ref: 'doseop_air1', threshold_gy: 2, colormap: 'jet', isolines: true },
  ...over,
});

describe('空氣裡的劑量', () => {
  it('附屬的 layerId 從主劑量的 air_ref 來；沒有就 null', () => {
    expect(airDoseLayerId(parent())).toBe('dose:doseop_air1');
    expect(airDoseLayerId({ params: { max_gy: 1 } })).toBeNull();
  });

  it('預設不顯示；主劑量看得到而且勾了「空氣裡也顯示」才顯示，主劑量關掉就跟著關', () => {
    expect(airDoseFollow(parent()).visible).toBe(false);
    const on = parent({ params: { ...parent().params, show_air: true } });
    expect(airDoseFollow(on).visible).toBe(true);
    expect(airDoseFollow({ ...on, visible: false }).visible).toBe(false);
  });

  it('透明度、色階、閾值照主劑量；不畫等劑量線', () => {
    const f = airDoseFollow(parent());
    expect(f.opacity).toBe(0.45);
    expect(f.params).toMatchObject({ threshold_gy: 2, colormap: 'jet', max_gy: 26, quantity: AIR_DOSE_KIND, isolines: false });
  });

  it('kind air：體素跟劑量一樣是 volume，只走劑量的 colorwash，3D 不畫', () => {
    registerCoreBuiltins();
    expect(voxelStorageOf(AIR_DOSE_KIND)).toBe('volume');
    const layer = { kind: AIR_DOSE_KIND, params: airDoseFollow(parent()).params } as unknown as Layer;
    expect(resolveRenderers(layer, { is3D: false } as never)).toEqual([DOSE_COLORWASH_RENDERER]);
    expect(resolveRenderers(layer, { is3D: true } as never)).toEqual([]);
  });
});
