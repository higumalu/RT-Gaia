/** 質子劑量驗算（計畫面板）—— 送出的選項、摘要、LET 統計的文字與 LVH、觸發範本的條件與結果、LETd 圖層、Gy(RBE)。 */

import { describe, expect, it } from 'vitest';

import { letdColorFraction, letdDisplayOf, letdLut } from '../src/core/raster/letdModule';
import { scalarMapDisplay } from '../src/react/modules/doseops/Uncertainty';
import { doseRangeText, sourceOptionText, summaryText } from '../src/react/modules/doseops/model';
import {
  changedRoles,
  criterionApplies,
  criterionText,
  isProtonPlan,
  letStatsBody,
  letThresholdText,
  lvhPoints,
  protonSubmitBody,
  protonSummaryNotes,
  PROTON_HISTORY_PRESETS,
  sortedResults,
  triggerBody,
  type TriggerResult,
} from '../src/react/modules/plan/protonModel';
import { groupLayersByFrame } from '../src/react/panels/dataModel';
import { doseUnitOf } from '../src/react/panels/doseLevels';
import { colorBar, legendEntries } from '../src/react/panels/DoseLegend';

const form = { planSop: 'P', grid: 'tps' as const, histories: 4_000_000, spacing: 3, doseQuantity: 'to water' as const, rbe: 1.1, useOverrides: true, imageId: '', deformable: false, huMethod: '' };

describe('質子劑量計算的選項', () => {
  it('引擎固定質子；當日影像的選項照光子的規則', () => {
    expect(isProtonPlan({ technique: 'proton_pbs' })).toBe(true);
    expect(isProtonPlan({ technique: 'external_beam' })).toBe(false);
    expect(protonSubmitBody(form)).toEqual({ plan_sop_uid: 'P', engine: 'proton', grid: 'tps', histories: 4_000_000, calc_spacing_mm: 3, dose_quantity: 'to water', rbe: 1.1, density_overrides: true });
    expect(protonSubmitBody({ ...form, imageId: 'vct', huMethod: 'calibration' })).toMatchObject({ image_series_id: 'vct', hu_method: 'calibration' });
    const dir = protonSubmitBody({ ...form, imageId: 'vct', deformable: true, huMethod: 'calibration' });
    expect(dir).toMatchObject({ image_series_id: 'vct', deformable: true });
    expect(dir).not.toHaveProperty('hu_method');
    expect(PROTON_HISTORY_PRESETS.map((p) => p.value)).toEqual([1_000_000, 4_000_000, 16_000_000]);
  });

  it('摘要：RBE 與劑量的量（光子沒有）', () => {
    expect(protonSummaryNotes({ particle: null })).toEqual([]);
    expect(protonSummaryNotes({ particle: 'proton', rbe: 1.1, dose_quantity: 'to water' })[0]).toContain('RBE 1.1');
    expect(protonSummaryNotes({ particle: 'proton', rbe: 1.0, dose_quantity: 'to medium' })[0]).toContain('物理劑量');
  });
});

describe('LET 統計', () => {
  it('門檻、送出內容與 LVH 折線', () => {
    expect(letStatsBody('')).toEqual({});
    expect(letStatsBody(' 2.5 ')).toEqual({ dose_threshold_gy: 2.5 });
    expect(letStatsBody('-1')).toBeNull();
    expect(letStatsBody('abc')).toBeNull();
    expect(letThresholdText({ dose_threshold_gy: 0.66, dose_threshold_kind: 'fraction_of_max', dose_threshold_fraction: 0.1 })).toContain('10%');
    expect(letThresholdText({ dose_threshold_gy: 1, dose_threshold_kind: 'absolute', dose_threshold_fraction: null })).toContain('1.00 Gy');
    expect(lvhPoints([0, 5, 10], [100, 50, 0], 100, 50)).toBe('0.0,0.0 50.0,25.0 100.0,50.0');
  });
});

describe('重新計畫的觸發', () => {
  it('條件的文字與適用的結構', () => {
    expect(criterionText({ metric: 'D95', test: 'below_rx', limit: 100, action: 'replan' })).toBe('D95 < 100% 處方 → 重新計畫');
    expect(criterionText({ metric: 'D99', test: 'decrease', limit: 3, action: 'review' })).toBe('D99 比原計畫降 > 3% → 審查');
    expect(criterionText({ metric: 'key', test: 'increase', limit: 5, action: 'review' }, 'max')).toBe('D0.03cc 比原計畫升 > 5% → 審查');
    expect(criterionApplies({ role: 'oar', priorities: [1, 2] }, { role: 'oar', priority: 2 })).toBe(true);
    expect(criterionApplies({ role: 'oar', priorities: [3] }, { role: 'oar', priority: 1 })).toBe(false);
    expect(criterionApplies({ role: 'target', risk: 'standard' }, { role: 'target' })).toBe(false); // 沒寫風險 ＝ 高風險
    expect(criterionApplies({ role: 'target' }, { role: 'ignore' })).toBe(false);
  });

  it('觸發的排前面；只送改過的角色；處方檢查', () => {
    const r = (status: TriggerResult['status'], action: 'replan' | 'review' = 'review'): TriggerResult => ({ criterion: 'c', test: 'decrease', action, structure_id: status, name: status, metric: 'D95', nominal: 1, verification: 1, change_pct: 0, limit: 3, status });
    expect(sortedResults([r('ok'), r('na'), r('trigger'), r('nominal_fails'), r('trigger', 'replan')]).map((x) => `${x.status}:${x.action}`)).toEqual(['trigger:replan', 'trigger:review', 'nominal_fails:review', 'ok:review', 'na:review']);
    const suggested = { a: { role: 'oar' as const, priority: 1 as const, metric: 'max' as const, source: 'name' }, b: { role: 'target' as const, risk: 'high' as const, rx_gy: 60, source: 'name' } };
    expect(changedRoles(suggested, { ...suggested })).toEqual({});
    expect(changedRoles(suggested, { ...suggested, a: { ...suggested.a, priority: 2, source: 'user' } })).toEqual({ a: { role: 'oar', priority: 2, metric: 'max' } });
    expect(triggerBody('generic', 'auto', '', {})).toEqual({ template_id: 'generic', reference: 'auto' });
    expect(triggerBody('generic', 'tps', '70', { a: { role: 'ignore' } })).toEqual({ template_id: 'generic', reference: 'tps', prescription_gy: 70, roles: { a: { role: 'ignore' } } });
    expect(triggerBody('generic', 'auto', '0', {})).toBeNull();
  });
});

describe('LETd 圖層與 Gy(RBE)', () => {
  const layer = (kind: string, params: Record<string, unknown> = {}) => ({ layerId: `${kind}:x`, kind, label: kind, groupId: kind, frameOfReferenceUid: 'F', contentRef: 'x', visible: false, opacity: 0.6, order: 50, blendMode: 'normal', params });

  it('LETd 的顯示參數、色階、分組（跟不確定度一起，不是劑量）', () => {
    expect(letdDisplayOf(layer('letd'))).toEqual({ maxKevUm: 10, thresholdKevUm: 4, colorwash: true, isolines: true });
    expect(letdDisplayOf(layer('letd', { max_kev_um: 8, threshold_kev_um: 2.5, isolines: false }))).toMatchObject({ maxKevUm: 8, thresholdKevUm: 2.5, isolines: false });
    expect(letdColorFraction(5, 10)).toBe(0.5);
    expect(letdColorFraction(20, 10)).toBe(1);
    expect(letdColorFraction(Number.NaN, 10)).toBe(0);
    const lut = letdLut();
    expect(lut.length).toBe(768);
    expect([lut[0], lut[1], lut[2]]).toEqual([13, 8, 135]);
    expect(scalarMapDisplay('letd', layer('letd'))).toMatchObject({ max: 10, threshold: 4, unit: ' keV/µm', symbol: 'LET' });
    expect(scalarMapDisplay('uncertainty', layer('uncertainty'))).toMatchObject({ unit: '%', symbol: 'σ' });
    // 配準的位移圖：|u|（mm）與 Jacobian（無單位、沒有等值線）都還在
    expect(scalarMapDisplay('displacement', { params: {} })).toMatchObject({ unit: ' mm', symbol: '|u|', jacobian: false });
    expect(scalarMapDisplay('displacement', { params: { field: 'jacobian', max_mm: 2 } })).toMatchObject({ unit: '', symbol: 'J', isolines: false, jacobian: true, max: 2 });
    const groups = groupLayersByFrame([layer('dose'), layer('letd')] as never, [] as never);
    expect(groups[0]?.uncertainties.map((l) => l.kind)).toEqual(['letd']);
    expect(summaryText({ quantity: 'letd', summary: { max_gy: 7.25, min_gy: 0, mean_gy: 2.5, covered_fraction: 1 }, signed: false } as never)).toContain('keV/µm');
  });

  it('EFFECTIVE 的劑量在圖例寫 Gy(RBE)', () => {
    expect(doseUnitOf({ params: { dose_type: 'EFFECTIVE' } })).toBe('Gy(RBE)');
    expect(doseUnitOf({ params: { dose_type: 'PHYSICAL' } })).toBe('Gy');
    expect(doseUnitOf({})).toBe('Gy');
    const d = { levelsGy: [5], display: 'absolute', referenceGy: 10, levelColors: {}, colormap: 'jet', rangeLoGy: 0, rangeHiGy: 10, signed: false } as never;
    expect(legendEntries(d, 'Gy(RBE)')[0]?.text).toBe('5 Gy(RBE)');
    expect(colorBar(d, 'Gy(RBE)').labels.at(-1)?.text).toBe('10 Gy(RBE)');
  });

  it('劑量面板的 Dmax／平均也寫 Gy(RBE)', () => {
    const summary = { max_gy: 2.2, min_gy: 0, mean_gy: 1.1, covered_fraction: 1 };
    expect(summaryText({ summary, signed: false, dose_type: 'EFFECTIVE' })).toBe('Dmax 2.20 Gy(RBE) · 平均 1.10 Gy(RBE)');
    expect(summaryText({ summary, signed: false, dose_type: 'PHYSICAL' })).toBe('Dmax 2.20 Gy · 平均 1.10 Gy');
    expect(doseRangeText(-1, 2, true, 'EFFECTIVE')).toBe('-1.00 … 2.00 Gy(RBE)');
    const src = { label: 'p', max_gy: 3, min_gy: 0, dose_type: 'EFFECTIVE', fractions_planned: null, derived: false } as never;
    expect(sourceOptionText(src)).toBe('p · Dmax 3.00 Gy(RBE)');
  });
});
