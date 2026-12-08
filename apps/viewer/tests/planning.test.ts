/** 逆向計畫（實驗用）的條件：指標名稱、預設值、換指標、評估結果的文字、存檔前的檢查、排序。 */

import { describe, expect, it } from 'vitest';

import { mergeKbpGoals, predictionCells } from '../src/react/modules/planning/kbp';
import { bestColumn, compareRows, DEFAULT_SCENARIO, ELECTRON_BEAM, defaultGoal, deliverableLines, draftProblems, equispacedBeams, fifKey, techniqueKey, wedgeKey, withTechnique, withWedgeKey, feasibilityLines, goalText, jobStatusLine, marginText, metricName, reportCsv, reportHtml, sortedGoals, structureLabel, summaryText, targetsFirst, valueText, withMetric, type Candidate, type Goal, type GoalSet, type PlanningJob, type PlanningStructure } from '../src/react/modules/planning/model';

const ptv: PlanningStructure = { structure_id: 'ptv', name: 'PTV_60', standard_name: null, target_kind: 'PTV', dose_in_name_gy: 60 };
const cord: PlanningStructure = { structure_id: 'cord', name: 'Cord', standard_name: 'SpinalCord', target_kind: null, dose_in_name_gy: null };
const goal = (over: Partial<Goal>): Goal => ({ goal_id: 'g', structure: 'Cord', structure_id: 'cord', metric: 'max', op: '<=', value: 45, unit: 'Gy', role: 'constraint', priority: 1, weight: 1, params: { near_max_cc: 0.03 }, ...over });

describe('逆向計畫的條件', () => {
  it('指標的名稱跟後端一致', () => {
    expect(metricName(goal({}))).toBe('D0.03cc');
    expect(metricName(goal({ params: { near_max_cc: 0 } }))).toBe('Dmax');
    expect(metricName(goal({ metric: 'dose_at_volume', params: { volume: 95, volume_unit: '%' } }))).toBe('D95%');
    expect(metricName(goal({ metric: 'dose_at_volume', params: { volume: 2, volume_unit: 'cc' } }))).toBe('D2cc');
    expect(metricName(goal({ metric: 'volume_at_dose', params: { dose_gy: 20 } }))).toBe('V20Gy');
    expect(metricName(goal({ metric: 'geud', params: { a: 8 } }))).toBe('gEUD(a=8)');
    expect(goalText(goal({}))).toBe('D0.03cc ≤ 45 Gy');
    expect(goalText(goal({ metric: 'hi', unit: '', value: 0.1 }))).toBe('HI ≤ 0.1');
  });
  it('新加的條件：處方裡的靶區用 D95 ≥ 使用者給它的處方、其他 Dmax ≤ 最高處方；換指標時參數與單位跟著換', () => {
    const g = defaultGoal(ptv, 70, 60);
    expect(g).toMatchObject({ metric: 'dose_at_volume', op: '>=', value: 60, role: 'objective', params: { volume: 95 } });
    // 名稱像 PTV、但沒加進處方：不當靶區
    expect(defaultGoal(ptv, 70)).toMatchObject({ metric: 'max', op: '<=', value: 70 });
    expect(defaultGoal(cord, 60)).toMatchObject({ metric: 'max', op: '<=', value: 60 });
    const v = withMetric(goal({}), 'volume_at_dose');
    expect(v.unit).toBe('%');
    expect(v.params).toEqual({ dose_gy: 20 });
    expect(withMetric(goal({}), 'mean').unit).toBe('Gy');
  });
  it('結構顯示 ROI 類型（照名稱推的加 ?），靶區類型排前面；條件依使用者的處方排靶區在前', () => {
    const body: PlanningStructure = { ...cord, structure_id: 'body', name: 'BODY', roi_type: 'EXTERNAL', roi_type_source: 'rtstruct' };
    const ctv: PlanningStructure = { ...cord, structure_id: 'ctv', name: 'CTV_5000', roi_type: 'CTV', roi_type_source: 'name' };
    const p60: PlanningStructure = { ...ptv, roi_type: 'PTV', roi_type_source: 'rtstruct' };
    expect(structureLabel(body)).toBe('BODY · EXTERNAL');
    expect(structureLabel(ctv)).toBe('CTV_5000 · CTV?');
    expect(structureLabel(cord)).toBe('Cord');
    expect(targetsFirst([body, ctv, cord, p60]).map((s) => s.structure_id)).toEqual(['ptv', 'ctv', 'body', 'cord']);
    const set: GoalSet = {
      template_id: '', fractions: 25, prescription: [{ structure_id: 'ctv', name: 'CTV_5000', dose_gy: 50, source: 'user' }],
      goals: [goal({ goal_id: 'a' }), goal({ goal_id: 'b', structure: 'CTV_5000', structure_id: 'ctv' })],
    };
    expect(sortedGoals(set, [cord, ctv]).map((g) => g.goal_id)).toEqual(['b', 'a']);
  });
  it('評估結果的值與餘裕', () => {
    const r = { goal_id: 'g', value: 12.345, status: 'pass' as const, margin: 32.655, reason: null };
    expect(valueText(goal({}), r)).toBe('12.35 Gy');
    expect(marginText(goal({}), r)).toBe('+32.66 Gy');
    expect(marginText(goal({ unit: '%' }), { ...r, margin: -2.04 })).toBe('−2.0%');
    expect(valueText(goal({}), undefined)).toBe('–');
    expect(summaryText({ constraint_pass: 3, constraint_fail: 1, constraint_unknown: 0, objective_pass: 2, objective_fail: 0, objective_unknown: 1 })).toBe('硬限制 3／4 · 目標 2／3（1 條無法判定）');
  });
  it('存檔前的檢查與排序（target 在前、硬限制在前）', () => {
    const set: GoalSet = {
      template_id: '', fractions: 30,
      prescription: [{ structure_id: 'ptv', name: 'PTV_60', dose_gy: null, source: 'unknown' }],
      goals: [goal({ goal_id: 'a', role: 'objective', priority: 2 }), goal({ goal_id: 'b' }), goal({ goal_id: 'c', structure: 'PTV_60', structure_id: 'ptv' }), goal({ goal_id: 'd', structure: 'Brainstem', structure_id: '' })],
    };
    const p = draftProblems(set);
    expect(p[0]).toContain('Brainstem');
    expect(p[1]).toContain('PTV_60');
    expect(sortedGoals(set, [ptv, cord]).map((g) => g.goal_id)).toEqual(['c', 'b', 'a', 'd']);
  });
});


describe('逆向計畫的最佳化', () => {
  const goalset: GoalSet = { template_id: '', fractions: 2, prescription: [], goals: [goal({ goal_id: 'cord', structure: 'Cord' }), goal({ goal_id: 'ptv', structure: 'PTV', metric: 'dose_at_volume', op: '>=', value: 57, params: { volume: 98, volume_unit: '%' } })] };
  const job = (over: Partial<PlanningJob>): PlanningJob => ({ job_id: 'j', status: 'done', phase: 'done', percent: 100, error: null, requested_at: '2026-10-17T10:00:00', progress: '', summary: {}, goalset, loaded: {}, planning: { candidates: [], notes: [], timings: { total: 41.2 } }, ...over });
  it('技術：3D 順形與順形弧；楔形只留在 3D 順形', () => {
    const beam = { name: 'LT', gantry_deg: 90, collimator_deg: 0, couch_deg: 0 };
    const crt = withTechnique({ ...DEFAULT_SCENARIO, beams: [withWedgeKey(beam, '30-IN')] }, '3dcrt');
    expect(techniqueKey(crt)).toBe('3dcrt');
    expect(crt.beams[0]!.wedge).toEqual({ angle_deg: 30, orientation: 'IN' });
    expect(wedgeKey(crt.beams[0]!)).toBe('30-IN');
    expect(withWedgeKey(crt.beams[0]!, '')).toEqual(beam);
    const imrt = withTechnique(crt, 'imrt');
    expect(techniqueKey(imrt)).toBe('imrt');
    expect(imrt.beams[0]!.wedge).toBeUndefined();
    expect(techniqueKey(withTechnique(imrt, 'dca'))).toBe('dca');
    expect(fifKey(undefined)).toBe('107-103');
    expect(fifKey([])).toBe('none');
    const c = { candidate_id: 'c1', kind: '3dcrt', deliverable: true, total_mu: 250.4, beams: [{ name: 'AP', gantry_deg: 0, segments: 2 }, { name: 'LT', gantry_deg: 90, segments: 1 }], conformal: { margin_mm: 7, field_in_field: [], units: [{ beam: 0, kind: 'open', mu: 100 }, { beam: 0, kind: 'fif', mu: 20 }, { beam: 1, kind: 'open', mu: 130 }] } } as unknown as Candidate;
    expect(deliverableLines(c)[0]).toBe('3D 順形：2 個射束、3 個開口（1 個 field-in-field 子野）、每次 250 MU');
  });
  it('電子的正向計畫：一個自動選角的射束、換回光子時射束清掉；結果摘要寫能量怎麼挑、施源器、cutout、MU', () => {
    const e = withTechnique({ ...DEFAULT_SCENARIO, beams: equispacedBeams(5) }, 'electron');
    expect(techniqueKey(e)).toBe('electron');
    expect(e.beams).toEqual([ELECTRON_BEAM]);
    expect(e.options).toMatchObject({ auto_gantry: true, cutout_margin_mm: 10, rx_isodose: 0.9 });
    expect(withTechnique(e, 'imrt').beams).toEqual([]);
    const c = {
      candidate_id: 'c1', kind: 'electron', deliverable: true, total_mu: 577.6, beams: [{ name: 'E1', gantry_deg: 0, segments: 1 }],
      electron: { isodose: 0.9, notes: ['N'], beams: [{ name: 'E1', gantry_deg: 0, auto_gantry: true, energy_mev: 9, energy_auto: true, target_depth_mm: 25.2, r90_mm: { '9': 26.1 }, applicator: '6x6', cutout_area_cm2: 12.7, margin_mm: 10, ssd_mm: 1000, mu: 577.6 }] },
    } as unknown as Candidate;
    expect(deliverableLines(c)).toEqual([
      'E1：9 MeV（自動：target 最深處水等效 25 mm、R90 26 mm）、機架 0°（自動）、施源器 6x6、cutout 12.7 cm²（邊距 10 mm）、SSD 100 cm、578 MU',
      'MU 讓最大劑量 ＝ 處方 ÷ 90%（處方到 90% 等劑量線）；劑量用 Monte Carlo 算',
      'N',
    ]);
  });
  it('等角度的射束', () => {
    expect(equispacedBeams(4).map((b) => b.gantry_deg)).toEqual([0, 90, 180, 270]);
    expect(equispacedBeams(7)[1]!.name).toBe('G051');
  });
  it('工作的狀態', () => {
    expect(jobStatusLine(job({}))).toContain('41');
    expect(jobStatusLine(job({ status: 'running', percent: 30, progress: 'dose_matrix' }))).toContain('30%');
    expect(jobStatusLine(job({ status: 'failed', error: 'cancelled' }))).toBe('已取消');
  });
  it('做不到的報告：差多少、跟誰拉扯、幾何重疊', () => {
    const c: Candidate = {
      candidate_id: 'c1', kind: 'fluence', deliverable: false, feasible: false, evaluation: [], summary: {}, beams: [], dose_max_gy: 60,
      violated: [{ goal_id: 'cord', label: '', value: 47.3, margin: -2.3 }],
      conflicts: [{ goal_id: 'cord', with: [{ goal_id: 'ptv', cos: -0.8 }, { goal_id: 'nto', cos: -0.2 }] }],
      overlaps: [{ low_goal: 'ptv', high_goal: 'cord', overlap_cc: 1.25, low_gy: 57, high_gy: 45 }],
    };
    const lines = feasibilityLines(job({}), c);
    expect(lines[0]).toContain('1.3 cc');
    expect(lines[1]).toContain('Cord D0.03cc ≤ 45 Gy');
    expect(lines[1]).toContain('−2.30 Gy');
    expect(lines[1]).toContain('PTV D98% ≥ 57 Gy');
    expect(lines[1]).toContain('正常組織項');
  });
});



describe('建議計畫的比較表', () => {
  it('硬限制在前；同一列最好的一格（≤ 取最小、≥ 取最大）', () => {
    const goals = [goal({ goal_id: 'o', role: 'objective', structure: 'Par', metric: 'mean', value: 25 }), goal({ goal_id: 'c' }), goal({ goal_id: 'p', op: '>=', value: 57 })];
    const r = (id: string, v: number) => ({ goal_id: id, value: v, status: 'pass' as const, margin: 0, reason: null });
    const rows = compareRows(goals, [{ key: 'c1', title: 'c1', evaluation: [r('o', 20), r('c', 40), r('p', 58)] }, { key: 'c2', title: 'c2', evaluation: [r('o', 15), r('c', 44), r('p', 57.5)] }]);
    expect(rows.map((x) => x.goal.goal_id)).toEqual(['c', 'p', 'o']);
    expect(rows.map((x) => bestColumn(x.goal, x.cells))).toEqual([0, 0, 1]);
    expect(bestColumn(goals[0]!, [r('o', 1), undefined])).toBe(-1);
  });
});

describe('逆向計畫的報告', () => {
  it('處方、每條條件在每個建議計畫的值與狀態、每個射束的 MU', () => {
    const g1 = goal({ goal_id: 'a', structure: 'Cord, PRV', value: 45 });
    const job = {
      job_id: 'job12345678',
      summary: { name: 'S1', beam_model: { name: 'Demo 6 MV', demo: true } },
      goalset: { template_id: '', fractions: 30, prescription: [{ structure_id: 'ptv', name: 'PTV_60', dose_gy: 60, source: 'name' }], goals: [g1] },
      planning: {
        candidates: [
          { candidate_id: 'c1', label: 'balanced', deliverable: true, evaluation: [{ goal_id: 'a', value: 40.5, status: 'pass', margin: 4.5 }], total_mu: 500, beams: [{ name: 'B1', gantry_deg: 0, mu: 200, segments: 5 }, { name: 'B2', gantry_deg: 180, mu: 300, segments: 6 }] },
          { candidate_id: 'c0', deliverable: false, evaluation: [], beams: [] },
        ],
      },
    } as unknown as PlanningJob;
    const cols = [{ key: 'c1', title: 'c1', evaluation: job.planning!.candidates[0]!.evaluation }];
    const lines = reportCsv(job, cols, '2026-10-18 10:00').split('\r\n');
    expect(lines).toContain('PTV_60,60,name');
    expect(lines.find((l) => l.startsWith('"Cord, PRV"'))).toMatch(/^"Cord, PRV",D0\.03cc ≤ 45 Gy,.*,40\.5,.+,4\.5$/);
    expect(lines.filter((l) => /^(c1 balanced)?,B[12],/.test(l))).toHaveLength(2);
    expect(lines.join('\n')).not.toContain('c0');
  });
});

describe('知識導向的目標', () => {
  it('換掉上一次知識導向加的、自己加的不動；表格的格子寫 Gy 與依據的病例數', () => {
    const mine = goal({ goal_id: 'mine', structure: 'Cord' });
    const old = goal({ goal_id: 'old', structure: 'Cord', metric: 'mean', role: 'objective', note: 'kbp' });
    const set: GoalSet = { template_id: '', fractions: 30, prescription: [], goals: [mine, old] };
    const fresh = goal({ goal_id: '', structure: 'Cord', metric: 'mean', role: 'objective', value: 20 });
    const merged = mergeKbpGoals(set, [fresh]);
    expect(merged.goals.map((g) => g.goal_id)).toContain('mine');
    expect(merged.goals.some((g) => g.goal_id === 'old')).toBe(false);
    expect(merged.goals.filter((g) => g.note === 'kbp')).toHaveLength(1);
    expect(merged.goals.find((g) => g.note === 'kbp')?.goal_id).not.toBe('');
    const cells = predictionCells({ standard: 'SpinalCord', name: 'Cord', structure_id: 's', samples: 4, mean: { rel: 0.3, gy: 18, n: 2 }, points: [{ v: 0.2, rel: 0.4, gy: 24, n: 3 }, { v: 0.5, rel: null, gy: null, n: 0 }] });
    expect(cells).toEqual({ mean: '18.0 Gy (2)', d20: '24.0 Gy (3)', d50: '–' });
  });
});

describe('可列印的報告', () => {
  it('說明、處方、條件 × 欄、建議計畫的射束；使用者的文字會跳脫', () => {
    const g1 = goal({ goal_id: 'a', structure: '<Cord>', value: 45 });
    const job = {
      job_id: 'job1', summary: { name: 'S1' },
      goalset: { template_id: '', fractions: 30, prescription: [{ structure_id: 'ptv', name: 'PTV_60', dose_gy: 60, source: 'name' }], goals: [g1] },
      planning: { notes: ['n1'], candidates: [{ candidate_id: 'c1', label: 'balanced', kind: 'step_and_shoot', deliverable: true, feasible: true, evaluation: [{ goal_id: 'a', value: 40.5, status: 'pass', margin: 4.5 }], summary: {}, violated: [], conflicts: [], overlaps: [], total_mu: 500, beams: [{ name: 'B1', gantry_deg: 0, mu: 200, segments: 5 }], dose_max_gy: 60 }] },
    } as unknown as PlanningJob;
    const cols = [{ key: 'c1', title: 'c1', evaluation: job.planning!.candidates[0]!.evaluation }];
    const html = reportHtml(job, cols, '2026-10-18 10:00');
    expect(html).toContain('&lt;Cord&gt;');
    expect(html).not.toContain('<Cord>');
    expect(html).toContain('PTV_60');
    expect(html).toContain('class="pass"');
    expect(html).toContain('<td>B1</td>');
    expect(html).toContain('<li>n1</li>');
  });
});
