/** IMPT（質子 PBS 的逆向計畫，研究用）：換技術時的預設、情境數、送出的選項、建議計畫的摘要與誤差情境的文字。 */

import { describe, expect, it } from 'vitest';

import {
  DEFAULT_SCENARIO,
  deliverableLines,
  IMPT_DEFAULT_BEAMS,
  imptOptions,
  imptScenarioCount,
  isImpt,
  robustnessLines,
  techniqueKey,
  withTechnique,
  type Candidate,
  type Goal,
  type PlanningJob,
} from '../src/react/modules/planning/model';

const goal = (over: Partial<Goal>): Goal => ({ goal_id: 'g', structure: 'PTV_60', structure_id: 'ptv', metric: 'dose_at_volume', op: '>=', value: 57, unit: 'Gy', role: 'constraint', priority: 1, weight: 1, params: { volume: 95 }, ...over });

describe('IMPT 的情境', () => {
  it('從 IMPT 換回光子：IMPT 才有的選項（質子數、穩健、spot…）都拿掉，光子的歷史數照預設', () => {
    const impt = withTechnique(DEFAULT_SCENARIO, 'impt');
    expect(impt.options.mc_histories).toBe(4_000_000);
    for (const key of ['imrt', 'vmat', '3dcrt', 'dca', 'imrt-sw']) {
      const o = withTechnique(impt, key).options;
      expect(o.mc_histories, key).toBeUndefined();
      expect(o.robust, key).toBeUndefined();
      expect(o.spot_spacing_mm, key).toBeUndefined();
      expect(o.calc_spacing_mm, key).toBe(3);
    }
  });


  it('換成 IMPT：兩個側野、穩健最佳化（±3 mm、±3.5%）、spot 5 mm、計算網格 3 mm；光子的選項不帶過去', () => {
    const imrt = { ...DEFAULT_SCENARIO, options: { ...DEFAULT_SCENARIO.options, beamlet_mm: 10, auto_angles: 7, robustness_mm: 3 } };
    const s = withTechnique(imrt, 'impt');
    expect(isImpt(s) && techniqueKey(s) === 'impt').toBe(true);
    expect(s.beams).toEqual(IMPT_DEFAULT_BEAMS);
    expect(s.options).toMatchObject({ robust: true, setup_mm: 3, range_pct: 3.5, spot_spacing_mm: 5, calc_spacing_mm: 3, scenario_set: 'axes', robust_mode: 'vwwc' });
    expect(s.options.beamlet_mm).toBeUndefined();
    expect(s.options.auto_angles).toBeUndefined();
    expect(s.options.robustness_mm).toBeUndefined();
    expect(s.options.nto).toEqual({ enabled: true });
    // 已經是 IMPT：不重設使用者改過的選項；有射束就留著
    const mine = { ...s, beams: [{ name: 'A', gantry_deg: 30, collimator_deg: 0, couch_deg: 0 }], options: { ...s.options, setup_mm: 5 } };
    expect(withTechnique(mine, 'impt')).toBe(mine);
    // 換回光子：IMPT 的自動選角不帶過去
    const back = withTechnique({ ...s, options: { ...s.options, auto_angles: 2 } }, 'imrt');
    expect(back.technique).toBe('imrt');
    expect(back.options.auto_angles).toBe(0);
  });

  it('情境數（含標稱）與送出的選項', () => {
    const o = withTechnique(DEFAULT_SCENARIO, 'impt').options;
    expect(imptScenarioCount(o)).toBe(9);
    expect(imptScenarioCount({ ...o, scenario_set: 'combined' })).toBe(21);
    expect(imptScenarioCount({ ...o, range_pct: 0 })).toBe(7);
    expect(imptScenarioCount({ ...o, robust: false })).toBe(1);
    const sent = imptOptions({ ...o, beamlet_mm: 5, smoothing: 0.3, mu_efficiency: 2 });
    expect(Object.keys(sent).sort()).toEqual(['calc_spacing_mm', 'compare_nominal', 'mc_histories', 'nto', 'range_pct', 'robust', 'robust_mode', 'scenario_set', 'setup_mm', 'spot_spacing_mm']);
  });
});

describe('IMPT 的建議計畫', () => {
  const cand = {
    candidate_id: 'c1', kind: 'impt', deliverable: true, feasible: true, label: '穩健', evaluation: [], summary: {}, violated: [], conflicts: [], overlaps: [], dose_max_gy: 64,
    beams: [{ name: 'G090', gantry_deg: 90, mu: 2923.1, segments: 16 }],
    impt: {
      robust: true, mode: 'vwwc', mc_vs_pencil: { median: 0.985, p5: 0.942, p95: 1.028 }, mc_histories: 2_000_000,
      min_mu: { min_mu: 0.01, dropped: 775, raised: 197 }, layer_reduction: { layers_before: [17], layers_after: [16], removed: [1] }, spot_mu: [0.01, 7.7584],
      beams: [{ name: 'G090', gantry_deg: 90, couch_deg: 0, layers: 16, spots: 1792, mu: 2923.08, energy_mev: [114.42, 158.47], range_shifter: 'RS57', time_s: 165.7 }],
      plan_check: { summary: { fail: 0, warn: 1, ok: 7, info: 4 }, fails: [] }, letd: true,
    },
    robustness: {
      shift_mm: 3, range_pct: 3.5, mode: 'vwwc', n_scenarios: 8, pass_rate: 0.875,
      goals: [{ goal_id: 'd95', nominal: 58.2, worst: 56.4, worst_status: 'fail', worst_margin: -0.6, shift_mm: null, range_pct: 3.5, scenario: '+3.5%', pass_rate: 0.875 }],
    },
  } as unknown as Candidate;

  it('每個射束的層、spot、MU、能量、range shifter；最小 MU；Monte Carlo 比鉛筆束；計畫檢查', () => {
    expect(deliverableLines(cand)).toEqual([
      'G090：機架 90°、16 層、1792 個 spot、2923.1 MU、114.4–158.5 MeV、range shifter RS57、照射約 166 s',
      '每個 spot 0.010–7.76 MU（機器最小 0.01 MU：拿掉 775 個、拉高 197 個）',
      '減少能量層：17 → 16 層',
      '劑量用質子 Monte Carlo（2.0M 個質子、Gy(RBE)，RBE 1.1）判定；target 裡 MC 比解析鉛筆束 −1.5%（5–95%：−5.8% … +2.8%），這個差已經在最佳化裡修正',
      '計畫檢查：7 項通過、1 項警告',
    ]);
    const bad = { ...cand, impt: { ...cand.impt!, plan_check: { summary: { fail: 2 }, fails: ['a', 'b'] } } } as Candidate;
    expect(deliverableLines(bad).at(-1)).toBe('計畫檢查：2 項沒過（a；b）');
    const mf = { histories: 9_300_000, uncertainty_pct: 0.97, goal_pct: 1, max_histories: 40_000_000, capped: false };
    const withMc = { ...cand, impt: { ...cand.impt!, mc_final: mf } } as Candidate;
    expect(deliverableLines(withMc)).toContain('最後一次 Monte Carlo：9.3M 個質子、target 裡每個體素的統計不確定度（1σ）中位數 0.97%（目標 1%）');
    const capped = { ...cand, impt: { ...cand.impt!, mc_final: { ...mf, uncertainty_pct: 1.6, histories: 40_000_000, capped: true } } } as Candidate;
    expect(deliverableLines(capped).some((l) => l.includes('1.60%') && l.includes('到了上限 40M'))).toBe(true);
  });

  it('誤差情境：擺位與射程、情境通過率、最差的情境', () => {
    const job = { goalset: { template_id: '', fractions: 2, prescription: [], goals: [goal({ goal_id: 'd95' })] } } as unknown as PlanningJob;
    const lines = robustnessLines(job, cand);
    expect(lines[0]).toEqual({ text: '誤差情境（擺位 ±3 mm、射程 ±3.5%，8 個）：全部硬限制都達成的情境 88%；最差情況 1 條硬限制、0 條目標沒達成', bad: true });
    expect(lines[1]!.text).toContain('SPR +3.5%');
    // 光子（只有擺位）：原來的文字
    const photon = { ...cand, robustness: { shift_mm: 3, goals: [] } } as unknown as Candidate;
    expect(robustnessLines(job, photon)[0]!.text).toBe('擺位誤差 ±3 mm（六個方向）：最差情況 0 條硬限制、0 條目標沒達成');
  });
});
