/**
 * 逆向計畫與劑量的指令（`react/modules/planning/commands.ts`）：送給伺服器的內容、精簡過的結果、挑候選。
 */

import { describe, expect, it } from 'vitest';

import type { ViewerApi } from '../src/core';
import { candidateLine, pickCandidate, PLANNING_COMMANDS, scenarioFor } from '../src/react/modules/planning/commands';
import type { Candidate } from '../src/react/modules/planning/model';

type Call = { method: string; path: string; body?: unknown };

/** 假的 ViewerApi：記下請求，照路徑回準備好的答案。 */
function fakeApi(answers: Record<string, unknown>): {
  api: ViewerApi;
  calls: Call[];
} {
  const calls: Call[] = [];
  const answer = (method: string, path: string, body?: unknown): Promise<unknown> => {
    calls.push({ method, path, body });
    const key = Object.keys(answers).find((k) => `${method} ${path}`.startsWith(k));
    if (key === undefined) return Promise.reject(new Error(`no answer for ${method} ${path}`));
    const a = answers[key];
    return Promise.resolve(typeof a === 'function' ? (a as (b: unknown) => unknown)(body) : a);
  };
  const api = {
    state: {
      studyId: 'S1',
      structures: [
        { structureId: 'p', name: 'PTV_AI' },
        { structureId: 'c', name: 'SpinalCord_AI' },
      ],
      layers: [
        {
          kind: 'dose',
          contentRef: 'doseop_1',
          label: 'Agent plan c1',
          visible: true,
        },
        { kind: 'image', contentRef: 'ct', label: 'CT', visible: true },
      ],
    },
    http: {
      getJson: (path: string) => answer('GET', path),
      postJson: (path: string, body: unknown) => answer('POST', path, body),
      patchJson: (path: string, body: unknown) => answer('PATCH', path, body),
      deleteJson: (path: string) => answer('DELETE', path),
    },
  } as unknown as ViewerApi;
  return { api, calls };
}

const cmd = (id: string) => {
  const c = PLANNING_COMMANDS.find((x) => x.id === id);
  if (!c) throw new Error(id);
  return c as unknown as {
    run: (args: Record<string, unknown>, api: ViewerApi) => Promise<Record<string, unknown>>;
    write: boolean;
    group: string;
  };
};

const cand = (over: Partial<Candidate>): Candidate => ({
  candidate_id: 'c',
  kind: 'vmat',
  deliverable: true,
  feasible: true,
  evaluation: [],
  summary: {},
  violated: [],
  conflicts: [],
  overlaps: [],
  beams: [],
  dose_max_gy: 66.04,
  ...over,
});

describe('計畫與劑量的指令', () => {
  it('都有說明與 schema；寫入的只有存條件、最佳化、載入、重算', () => {
    for (const c of PLANNING_COMMANDS) {
      expect(c.id).toMatch(/^(planning|dose)\.[a-z_]+$/);
      expect(c.description.length).toBeGreaterThan(20);
      expect(c.params['type']).toBe('object');
      expect(c.group).toBe(c.id.startsWith('dose.') ? 'dose' : 'planning');
    }
    expect(
      PLANNING_COMMANDS.filter((c) => c.write)
        .map((c) => c.id)
        .sort(),
    ).toEqual(['dose.calculate', 'dose.load_calc', 'planning.load_candidate', 'planning.optimize', 'planning.save_goals']);
  });

  it('VMAT 預設兩條全弧、給了弧就照給的；IMRT 預設七門、給了角度就照給的', () => {
    const v = scenarioFor({});
    expect(v.technique).toBe('vmat');
    expect(v.arcs?.map((a) => [a.start_deg, a.stop_deg, a.direction])).toEqual([
      [181, 179, 'cw'],
      [179, 181, 'ccw'],
    ]);
    const mine = scenarioFor({
      arcs: [
        { start_deg: 330, stop_deg: 179 },
        { start_deg: 179, stop_deg: 330, direction: 'ccw' },
      ],
      beam_model_id: 'demo-6x',
    });
    expect(mine.arcs?.map((a) => [a.name, a.start_deg, a.stop_deg, a.direction, a.collimator_deg])).toEqual([
      ['ARC1', 330, 179, 'cw', 30],
      ['ARC2', 179, 330, 'ccw', 330],
    ]);
    expect(mine.machine).toEqual({ beam_model_id: 'demo-6x' });
    expect(scenarioFor({ technique: 'imrt' }).beams).toHaveLength(7);
    // 只做平衡解（副駕駛只載入一個；取捨的每個多幾分鐘）；要的話可以多做，最多 3 個
    expect(v.options.candidates).toBe(1);
    expect(v.options.calc_spacing_mm).toBe(4);
    expect(scenarioFor({ candidates: 3 }).options.candidates).toBe(3);
    expect(scenarioFor({ candidates: 9 }).options.candidates).toBe(3);
    expect(scenarioFor({ technique: 'imrt', gantry_deg: [0, -40, 400] }).beams.map((b) => b.gantry_deg)).toEqual([0, 320, 40]);
  });

  it('挑候選：可照射＞硬限制都過＞沒過的少；理想通量最後', () => {
    const fluence = cand({
      candidate_id: 'c0',
      kind: 'fluence',
      deliverable: false,
      summary: { constraint_fail: 0, objective_fail: 0 },
    });
    const bad = cand({
      candidate_id: 'c1',
      feasible: false,
      summary: { constraint_fail: 2, objective_fail: 1 },
    });
    const ok = cand({
      candidate_id: 'c2',
      summary: { constraint_fail: 0, objective_fail: 5 },
    });
    const better = cand({
      candidate_id: 'c3',
      summary: { constraint_fail: 0, objective_fail: 2 },
    });
    expect(pickCandidate([fluence, bad, ok, better])?.candidate_id).toBe('c3');
    expect(pickCandidate([fluence, bad])?.candidate_id).toBe('c1');
    expect(pickCandidate([])).toBeNull();
    const line = candidateLine(
      {
        goalset: {
          template_id: '',
          fractions: 30,
          prescription: [],
          goals: [],
        },
      },
      cand({
        violated: [
          {
            goal_id: 'g',
            label: 'SpinalCord_AI D0.03cc ≤ 45 Gy',
            value: 45.84,
            margin: -0.84,
          },
        ],
        summary: { constraint_pass: 3, constraint_fail: 1 },
      }),
    );
    expect(line['not_met']).toEqual(['SpinalCord_AI D0.03cc ≤ 45 Gy (got 45.8)']);
    expect(line['constraints']).toBe('3 met, 1 not met');
    expect(line['dose_max_gy']).toBe(66);
    expect(line['dose_scale']).toBeUndefined();
  });

  it('劑量規模不對的候選不載入（例如處方的百分比被當成 Gy），摘要說明原因', () => {
    const off = { structure_id: 'p', name: 'PTV_AI', d50_gy: 101.2, rx_gy: 60 };
    const wrong = cand({ candidate_id: 'c1', summary: { constraint_fail: 0, objective_fail: 0 }, dose_scale: off });
    const fine = cand({ candidate_id: 'c2', summary: { constraint_fail: 1, objective_fail: 4 } });
    expect(pickCandidate([wrong, fine])?.candidate_id).toBe('c2');
    expect(pickCandidate([wrong])).toBeNull();
    const line = candidateLine({ goalset: { template_id: '', fractions: 30, prescription: [], goals: [] } }, wrong);
    expect(line['dose_scale']).toContain('PTV_AI D50 101.2 Gy against a prescription of 60 Gy');
  });

  it('存條件：條件組放在 body（處方帶結構名）；最佳化：條件組 id ＋ 情境', async () => {
    const { api, calls } = fakeApi({
      'POST /studies/S1/planning/items': {
        item_id: 'it1',
        name: 'Rx',
        body: {},
      },
      'POST /studies/S1/planning/jobs': { job_id: 'job_1', status: 'queued' },
    });
    const goals = [
      {
        goal_id: 'g1',
        structure: 'SpinalCord_AI',
        structure_id: 'c',
        metric: 'max',
        op: '<=',
        value: 45,
        unit: 'Gy',
        role: 'constraint',
        priority: 1,
        weight: 1,
        params: {},
      },
    ];
    const saved = await cmd('planning.save_goals').run(
      {
        name: 'Rx',
        prescription: [{ structure_id: 'p', dose_gy: 60 }],
        fractions: 30,
        goals,
      },
      api,
    );
    expect(saved).toEqual({ item_id: 'it1', name: 'Rx', goals: 1 });
    expect(calls[0]!.body).toEqual({
      kind: 'goalset',
      name: 'Rx',
      body: {
        template_id: '',
        fractions: 30,
        prescription: [{ structure_id: 'p', name: 'PTV_AI', dose_gy: 60, source: 'user' }],
        goals,
      },
    });
    const job = await cmd('planning.optimize').run({ goalset_item_id: 'it1', technique: 'vmat', name: 'Agent' }, api);
    expect(job['job_id']).toBe('job_1');
    const sent = calls[1]!.body as {
      goalset_item_id: string;
      scenario: { technique: string; arcs: unknown[] };
      name: string;
    };
    expect(sent.goalset_item_id).toBe('it1');
    expect(sent.scenario.technique).toBe('vmat');
    expect(sent.scenario.arcs).toHaveLength(2);
    expect((sent.scenario as unknown as { options: { candidates: number } }).options.candidates).toBe(1);
  });

  it('建議條件只留對到結構的；評估把結果對回條件；DVH 只留統計（四捨五入）；劑量清單看圖層', async () => {
    const goal = (id: string, sid: string) => ({
      goal_id: id,
      structure: sid ? 'SpinalCord_AI' : 'Heart',
      structure_id: sid,
      metric: 'max',
      op: '<=',
      value: 45,
      unit: 'Gy',
      role: 'constraint',
      priority: 1,
      weight: 1,
      params: { near_max_cc: 0.03 },
    });
    const { api, calls } = fakeApi({
      'POST /studies/S1/planning/suggest': {
        template_id: 'builtin:thorax',
        fractions: 30,
        prescription: [],
        goals: [goal('g1', 'c'), goal('g2', '')],
        unmatched: ['Heart'],
        problems: [],
      },
      'GET /studies/S1/planning/items': {
        items: [{ item_id: 'it1', body: { goals: [goal('g1', 'c')] } }],
      },
      'POST /studies/S1/planning/evaluate': {
        doses: [
          {
            series_id: 'd',
            results: [{ goal_id: 'g1', value: 45.84, status: 'fail', margin: -0.84 }],
            summary: { constraint_fail: 1 },
          },
        ],
      },
      'GET /dose/d/dvh': {
        dose_max_gy: 66.123,
        structures: [
          {
            structure_id: 'c',
            name: 'SpinalCord_AI',
            volume_cc: 51.456,
            partial: false,
            dmax_gy: 45.8377,
            dmean_gy: 10.1,
            cumulative_pct: [100, 50],
          },
        ],
      },
    });
    const s = await cmd('planning.suggest').run(
      {
        template_id: 'builtin:thorax',
        prescription: [{ structure_id: 'p', dose_gy: 60 }],
        fractions: 30,
      },
      api,
    );
    // 處方帶上結構名稱（伺服器用它當 target 條件的結構名）
    expect(calls[0]!.body).toEqual({ template_id: 'builtin:thorax', prescription: [{ structure_id: 'p', name: 'PTV_AI', dose_gy: 60, source: 'user' }], fractions: 30 });
    expect((s['goals'] as unknown[]).length).toBe(1);
    expect(s['unmatched']).toEqual(['Heart']);
    expect(s['goal_lines']).toEqual(['SpinalCord_AI D0.03cc ≤ 45 Gy (constraint)']);
    const e = await cmd('planning.evaluate').run({ series_id: 'd', goalset_item_id: 'it1' }, api);
    expect(e['goals']).toEqual([
      {
        goal: 'SpinalCord_AI D0.03cc ≤ 45 Gy (constraint)',
        value: 45.84,
        status: 'fail',
        margin: -0.84,
      },
    ]);
    expect(calls.find((c) => c.path.endsWith('/evaluate'))!.body).toEqual({
      goals: [goal('g1', 'c')],
      dose_series_ids: ['d'],
    });
    const d = await cmd('dose.dvh').run({ series_id: 'd', structure_ids: ['c'], reference_gy: 60 }, api);
    expect(calls.at(-1)!.path).toBe('/dose/d/dvh?structure_ids=c&bins=50&reference_gy=60');
    expect(d['structures']).toEqual([
      {
        structure_id: 'c',
        name: 'SpinalCord_AI',
        volume_cc: 51.46,
        partial: false,
        dmax_gy: 45.84,
        dmean_gy: 10.1,
        dmin_gy: null,
        d98_gy: null,
        d95_gy: null,
        d50_gy: null,
        d2_gy: null,
        v_ref_pct: null,
      },
    ]);
    expect(await cmd('dose.list').run({}, api)).toEqual({
      doses: [{ series_id: 'doseop_1', label: 'Agent plan c1', visible: true }],
    });
  });

  it('等最佳化：跑完就回；重算劑量：GPU 預設 standard（10 億）', async () => {
    let n = 0;
    const { api, calls } = fakeApi({
      'GET /studies/S1/planning/jobs': () => ({
        jobs: [
          {
            job_id: 'job_1',
            status: n++ < 1 ? 'running' : 'done',
            percent: 100,
            phase: 'done',
            progress: '',
            error: null,
            summary: {},
            goalset: {},
            loaded: {},
            planning: { candidates: [], notes: [], timings: {} },
          },
        ],
      }),
      'POST /studies/S1/dosecalc': {
        job_id: 'dc_1',
        status: 'queued',
        percent: 0,
        phase: 'queued',
        error: null,
      },
    });
    const w = await cmd('planning.wait').run({ job_id: 'job_1', seconds: 10 }, api);
    expect(w['status']).toBe('done');
    const c = await cmd('dose.calculate').run({ plan_sop_uid: '1.2.3' }, api);
    expect(c['job_id']).toBe('dc_1');
    expect(calls.at(-1)!.body).toEqual({
      plan_sop_uid: '1.2.3',
      engine: 'gpu',
      grid: 'tps',
      histories: 1_000_000_000,
    });
  }, 15000);

  it('沒開病例 → NO_CASE', async () => {
    const { api } = fakeApi({});
    (api.state as { studyId: string | null }).studyId = null;
    await expect(cmd('planning.context').run({}, api)).rejects.toMatchObject({
      code: 'NO_CASE',
    });
  });
});
