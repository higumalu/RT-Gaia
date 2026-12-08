/** BNCT（研究用）的介面邏輯：預設計畫、檢查、機架／床角 ↔ 方向、血硼的預覽、修正表的內插、結果的文字、報告。 */

import { describe, expect, it } from 'vitest';

import { addSample, anglesFromDirection, correctionAt, defaultPlan, directionFromAngles, exposureText, metricLabel, planProblems, previewMeanPrePost, reportHtml, sortedStructures, withTissue, type BnctStructure, type CorrectionRow, type Exposure, type StructureResult } from '../src/react/modules/bnct/model';

const S = (structure_id: string, name: string, tissue: BnctStructure['tissue'], roi_type: string | null = null): BnctStructure => ({ structure_id, name, tissue, roi_type });
const structures = [S('body', 'BODY', 'normal', 'EXTERNAL'), S('gtv', 'GTV', 'tumour', 'GTV'), S('muc', 'Oral Mucosa', 'mucosa'), S('skin', 'Skin', 'skin'), S('par', 'Parotid_L', 'normal')];

describe('BNCT 計畫', () => {
  it('預設：target ＝ 腫瘤、身體不列、D80 ＝ 20 Gy-Eq、黏膜與皮膚的最大值限制、北榮 2023 參數組', () => {
    const p = defaultPlan(structures);
    expect(p.target_structure_id).toBe('gtv');
    expect(p.structures.map((s) => s.structure_id)).toEqual(['muc', 'skin', 'par']);
    expect(p.prescription).toEqual({ structure_id: 'gtv', metric: 'd80', dose_gy_eq: 20 });
    expect(p.constraints).toEqual([
      { structure_id: 'muc', metric: 'max', limit_gy_eq: 12 },
      { structure_id: 'skin', metric: 'max', limit_gy_eq: 11 },
    ]);
    expect(p.parameter_set_id).toBe('taipei-vgh-2023');
    expect(p.boron.method).toBe('mean_pre_post');
    expect(planProblems(p)).toEqual([]);
  });

  it('檢查：沒有 target、進皮膚的點、PET T/N、處方與限制都沒有', () => {
    const p = defaultPlan(structures);
    expect(planProblems({ ...p, target_structure_id: '' })).toHaveLength(1);
    expect(planProblems({ ...p, beam: { ...p.beam, mode: 'entry' } })).toHaveLength(1);
    expect(planProblems({ ...p, tumour: { ...p.tumour, ratio_source: 'pet' } })).toHaveLength(1);
    expect(planProblems({ ...p, prescription: null, constraints: [] })).toHaveLength(1);
    expect(planProblems({ ...p, prescription: null, constraints: [], exposure_mu: 500 })).toEqual([]);
  });

  it('改組織、移除結構時一起拿掉它的限制；加樣本時第二個是照射後', () => {
    const p = defaultPlan(structures);
    const q = withTissue(p, 'par', { tissue: 'mucosa', ratio: 2 });
    expect(q.structures.find((s) => s.structure_id === 'par')).toEqual({ structure_id: 'par', tissue: 'mucosa', ratio: 2 });
    const r = withTissue(q, 'muc', null);
    expect(r.structures.some((s) => s.structure_id === 'muc')).toBe(false);
    expect(r.constraints.some((c) => c.structure_id === 'muc')).toBe(false);
    const b = addSample(addSample(p.boron));
    expect(b.samples.map((s) => s.role)).toEqual(['pre', 'post']);
  });
});

describe('射束方向（IEC 61217、仰臥頭先）', () => {
  it('機架 0° 從前往後、90° 從病人左往右、床 90° 時沿頭腳方向', () => {
    expect(directionFromAngles(0, 0).map((v) => Math.round(v * 1e6) / 1e6 + 0)).toEqual([0, 1, 0]);
    expect(directionFromAngles(90, 0).map((v) => Math.round(v * 1e6) / 1e6 + 0)).toEqual([-1, 0, 0]);
    expect(directionFromAngles(90, 90).map((v) => Math.round(v * 1e6) / 1e6 + 0)).toEqual([0, 0, 1]);
  });
  it('方向 → 角度 → 方向 回得來', () => {
    for (const [g, c] of [[0, 0], [45, 0], [90, 30], [270, -45], [135, 60], [200, 10]] as const) {
      const d = directionFromAngles(g, c);
      const a = anglesFromDirection(d);
      const back = directionFromAngles(a.gantry_deg, a.couch_deg);
      d.forEach((v, i) => expect(back[i]).toBeCloseTo(v, 2));
    }
  });
});

describe('血硼與照射當天的修正', () => {
  it('照射前後平均的預覽：最後一個照射前與第一個照射後', () => {
    const s = (time_min: number, ppm: number, role: '' | 'pre' | 'post') => ({ time_min, ppm, role, method: '', prep: '' });
    expect(previewMeanPrePost([s(60, 18, 'pre'), s(118, 22, 'pre'), s(140, 29.7, 'post'), s(160, 31, 'post')])).toBeCloseTo(25.85, 6);
    expect(previewMeanPrePost([s(118, 22, 'pre')])).toBeNull();
  });
  it('修正表在兩列之間線性內插、範圍外 null', () => {
    const row = (blood_ppm: number, monitor: number): CorrectionRow => ({ blood_ppm, monitor, minutes: monitor / 60, limiting: 'Mucosa', ratio_to_plan: null });
    const table = [row(24, 1200), row(25, 1150), row(26, 1100)];
    expect(correctionAt(table, 25.5)?.monitor).toBeCloseTo(1125, 6);
    expect(correctionAt(table, 25.5)?.minutes).toBeCloseTo(1125 / 60, 6);
    expect(correctionAt(table, 30)).toBeNull();
  });
});

describe('結果的文字與報告', () => {
  const exposure: Exposure = { monitor: 1234.4, minutes: 20.57, rate_mu_per_min: 60, unit: 'MU', fixed: false, limiting: 'Oral Mucosa', rows: [{ kind: 'constraint', structure_id: 'muc', name: 'Oral Mucosa', metric: 'max', goal_gy_eq: 12, per_mu: 0.01, allowed_mu: 1234.4, value_gy_eq: 12, met: true, limiting: true }] };
  it('照射量、指標名稱', () => {
    expect(exposureText(exposure)).toContain('1234 MU');
    expect(exposureText(exposure)).toContain('Oral Mucosa');
    expect(exposureText({ ...exposure, monitor: null })).not.toContain('MU');
    expect(metricLabel('d80')).toBe('D80');
    expect(metricLabel('max')).toBe('Dmax');
  });
  it('結構表 target 在前、其他照最大值；報告的 HTML 會跳脫', () => {
    const r = (structure_id: string, role: string, max: number, name = structure_id): StructureResult => ({ structure_id, name, role, tissue: 'normal', cbe: 1.3, cbe_fallback: false, ratio: 1, tissue_ppm: 25, volume_cc: 1, max_gy_eq: max, mean_gy_eq: max / 2, min_gy_eq: 0, d98_gy_eq: 0, d80_gy_eq: 0, d50_gy_eq: 0, d2_gy_eq: 0, boron_share: 0.5, physical_mean_gy: 1, uncertainty_max: 0.1, uncertainty_max_with_biology: 0.2, components_mean_gy_eq: {} });
    expect(sortedStructures([r('a', 'oar', 3), r('t', 'target', 1), r('b', 'oar', 9)]).map((x) => x.structure_id)).toEqual(['t', 'b', 'a']);
    const html = reportHtml({ name: '<x>', labels: ['Research use'], exposure, structures: [r('t', 'target', 20, 'GTV & co')], correction_table: [] });
    expect(html).toContain('&lt;x&gt;');
    expect(html).toContain('GTV &amp; co');
    expect(html).toContain('Research use');
    expect(html).not.toContain('<x>');
  });
});
