/** 穩健性評估（計畫面板）—— 情境數、送算的規格、通過率與最差情境的文字、DVH 帶的多邊形、報告值（串聯器官看最差）。 */

import { describe, expect, it } from 'vitest';

import type { DosecalcJob, DosecalcSummary } from '../src/react/modules/plan/dosecalcModel';
import { bandPolygon, DEFAULT_SETTINGS, goalsSourceText, passRateText, photonEngines, reportedValue, robustnessBody, robustnessJobs, scenarioCount, scenarioNoiseText, settingsProblem, specText, worstText, type RobustnessReport, type RobustTableRow } from '../src/react/modules/plan/robustnessModel';

describe('穩健性評估', () => {
  it('情境數跟後端一樣', () => {
    expect(scenarioCount(DEFAULT_SETTINGS, true)).toBe(21);
    expect(scenarioCount(DEFAULT_SETTINGS, false)).toBe(7);
    expect(scenarioCount({ ...DEFAULT_SETTINGS, scenarios: 'axes' }, true)).toBe(9);
    expect(scenarioCount({ ...DEFAULT_SETTINGS, diagonals: true }, true)).toBe(45);
    expect(scenarioCount({ ...DEFAULT_SETTINGS, setupMm: 0 }, true)).toBe(3);
    expect(scenarioCount({ ...DEFAULT_SETTINGS, setupMm: 0, rangePct: 0 }, true)).toBe(1);
    expect(settingsProblem({ ...DEFAULT_SETTINGS, setupMm: 0, rangePct: 0 }, true)).toContain('沒有任何誤差情境');
    expect(settingsProblem({ ...DEFAULT_SETTINGS, setupMm: 30 }, true)).toContain('0–20');
    expect(settingsProblem(DEFAULT_SETTINGS, true)).toBeNull();
  });
  it('送算的規格：光子不帶射程、情境的歷史數照比例', () => {
    expect(robustnessBody(DEFAULT_SETTINGS, true, 4_000_000)).toEqual({ setup_mm: 3, scenarios: 'eptn21', diagonals: false, range_pct: 3.5, histories_per_scenario: 1_000_000 });
    const photon = robustnessBody({ ...DEFAULT_SETTINGS, historyFraction: 1 }, false, 200_000_000);
    expect(photon['range_pct']).toBeUndefined();
    expect(photon['histories_per_scenario']).toBe(200_000_000);
    expect(robustnessBody(DEFAULT_SETTINGS, false, null)['histories_per_scenario']).toBeUndefined();
    expect(photonEngines([{ name: 'gpu', ready: true }, { name: 'proton', ready: true, protons_only: true }, { name: 'pipeline-test', ready: true, test_only: true }, { name: 'cccs', ready: false }]).map((e) => e.name)).toEqual(['gpu']);
  });
  it('只列有情境的工作', () => {
    const summary = { plan_sop_uid: 'P', engine: 'proton' } as unknown as DosecalcSummary;
    const job = (id: string, over: Record<string, unknown> = {}): DosecalcJob => ({ job_id: id, status: 'done', phase: 'done', percent: 100, error: null, requested_by: 'dr', requested_at: `2026-10-22T0${id.length}:00`, finished_at: null, summary: { ...summary, ...over }, loaded: [] });
    const spec = { setup_mm: 3, range_pct: 3.5, scenarios: 'eptn21', diagonals: false, histories_per_scenario: null, count: 21 };
    const jobs = [job('a'), job('bb', { robustness: spec }), job('ccc', { robustness: spec, plan_sop_uid: 'Q' })];
    expect(robustnessJobs(jobs, 'P').map((j) => j.job_id)).toEqual(['bb']);
    expect(specText(spec as never)).toContain('21');
    expect(specText(spec as never)).toContain('3.5');
  });
  const report: RobustnessReport = {
    generated_at: 'x',
    goals_source: 'goalset:第一版',
    scenarios: [
      { index: 0, label: 'nominal', setup_mm: [0, 0, 0], range_pct: 0, histories: 4e6, uncertainty_rel_50: 0.01, pass: true, failed: [] },
      { index: 1, label: 'L 3 mm', setup_mm: [3, 0, 0], range_pct: 0, histories: 1e6, uncertainty_rel_50: 0.02, pass: false, failed: ['g'] },
      { index: 2, label: 'SPR +3.5%', setup_mm: [0, 0, 0], range_pct: 3.5, histories: 1e6, uncertainty_rel_50: 0.025, pass: true, failed: [] },
    ],
    goals: [],
    pass_rate: { passed: 2, evaluated: 3, rate: 2 / 3 },
    worst_scenario: { index: 1, label: 'L 3 mm', reason: 'target_d98', structure: 'CTV', value_gy: 55.123 },
    table: [],
    dvh: { edges_gy: [0, 30, 60], structures: [] },
    correlated_sampling: true,
  };
  it('通過率、最差情境、雜訊的文字', () => {
    expect(passRateText(report.pass_rate)).toContain('2');
    expect(passRateText(report.pass_rate)).toContain('66.7%');
    expect(passRateText({ passed: 0, evaluated: 0, rate: null })).toContain('沒有可判定');
    expect(worstText(report)).toContain('#1');
    expect(worstText(report)).toContain('55.12');
    expect(worstText({ ...report, worst_scenario: null })).toContain('沒有最差情境');
    expect(goalsSourceText('goalset:第一版')).toContain('第一版');
    expect(goalsSourceText('default')).toContain('預設');
    const noise = scenarioNoiseText(report)!;
    expect(noise).toContain('2.0–2.5%');
    expect(noise).toContain('同一串亂數');
    const withNoise = scenarioNoiseText({ ...report, noise: { scenarios: 2, extreme_factor: 0.68, voxel_bias_gy_50: 0.84, voxel_bias_rel_50: 0.014, spread_noise_fraction_50: 0.41, correlated_gain_50: 0.93 } })!;
    expect(withNoise).toContain('0.84 Gy');
    expect(withNoise).toContain('1.4%');
    expect(withNoise).toContain('41%');
    expect(withNoise).toContain('93%');
    expect(scenarioNoiseText({ ...report, correlated_sampling: false, noise: { scenarios: 2, extreme_factor: 0.68, voxel_bias_gy_50: 0.5, voxel_bias_rel_50: 0.01, correlated_gain_50: 0.9 } })).not.toContain('90%');
  });
  it('DVH 帶：先沿最大往右、再沿最小往回', () => {
    const box = { left: 0, top: 0, width: 100, height: 100 };
    const poly = bandPolygon([0, 50, 100], [100, 40, 0], [100, 80, 10], 100, box);
    const want = [
      [0, 0],
      [50, 20],
      [100, 90],
      [100, 100],
      [50, 60],
      [0, 0],
    ];
    expect(poly).toHaveLength(want.length);
    poly.forEach(([x, y], i) => {
      expect(x).toBeCloseTo(want[i]![0]!, 6);
      expect(y).toBeCloseTo(want[i]![1]!, 6);
    });
  });
  it('報告值：串聯器官看最差情境，其他看標稱', () => {
    const m = { metric: 'dnear_max' as const, nominal: 40, worst: 47, worst_scenario: 3, spread: 7, voxel_wise: 49, voxel_dose: 'max' as const };
    const row = (kind: RobustTableRow['kind']): RobustTableRow => ({ structure_id: 's', name: 'S', kind, report_on: kind === 'serial' ? 'worst' : 'nominal', metrics: [m], pass_rate: null });
    expect(reportedValue(row('serial'), m)).toBe(47);
    expect(reportedValue(row('oar'), m)).toBe(40);
  });
});
