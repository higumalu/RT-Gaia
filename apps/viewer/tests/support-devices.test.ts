import { describe, expect, it } from 'vitest';

import { deviceSummaryText, parseLayers, type SupportDevice } from '../src/react/dosecalc/supportDeviceModel';

describe('床板與固定裝置', () => {
  const materials = ['carbonfibre', 'pmifoam', 'pmma'];
  it('一行一層：名稱、厚度、材料、選填的密度；# 開頭與空行略過', () => {
    const r = parseLayers('# skins\nSkin, 1.5, carbonfibre, 1.6\n\nCore\t40\tpmifoam', materials);
    expect(r.problems).toEqual([]);
    expect(r.layers).toEqual([
      { name: 'Skin', thickness_mm: 1.5, material: 'carbonfibre', density: 1.6 },
      { name: 'Core', thickness_mm: 40, material: 'pmifoam' },
    ]);
  });
  it('格式、材料、密度不對都列出來；沒有層也算錯', () => {
    expect(parseLayers('Skin, x, carbonfibre', materials).problems).toHaveLength(1);
    expect(parseLayers('Skin, 2, wood', materials).problems[0]).toContain('wood');
    expect(parseLayers('Skin, 2, pmma, -1', materials).problems).toHaveLength(1);
    expect(parseLayers('  \n', materials).problems).toHaveLength(1);
  });
  it('摘要：層數、總厚度、估算與量到的 WET', () => {
    const d = { layers: [{}, {}], thickness_mm: 43, wet_estimated_mm: 6.04, wet_measured_mm: 5.4 } as unknown as SupportDevice;
    expect(deviceSummaryText(d)).toBe('2 層 43 mm · WET ≈ 6.0 mm（量到 5.4 mm）');
  });
});
