/**
 * 逆向計畫與劑量的指令（指令層；Agent 面板的副駕駛、對話與 plugin 共用）。
 *
 * 跟面板走同一組伺服器端點：處方與條件存成條件組（面板看得到）、最佳化送工作、候選的劑量載入成暫存劑量。
 * 經 Agent 的寫入由伺服器記上這次執行（條件組、工作、載入的劑量），「復原這次執行」會收掉。
 * 結果都精簡過（小模型的 context 有限）：條件只留結構、指標、數值與達成狀態。
 *
 * 🔴 這個檔不 import React。
 */

import { CommandError, type CommandSpec, type ViewerApi } from '../../../core';
import { msg, t } from '../../../core/i18n';
import { ARC_PRESETS, DEFAULT_SCENARIO, equispacedBeams, goalText, type Candidate, type DoseEvaluation, type Goal, type GoalSet, type PlanningContext, type PlanningItem, type PlanningJob, type PlanningTemplate, type Scenario, type ScenarioArc } from './model';

function studyBase(api: ViewerApi): string {
  if (api.state.studyId === null) throw new CommandError('NO_CASE', t('沒有開著的病例'));
  return `/studies/${encodeURIComponent(api.state.studyId)}`;
}

const sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms));

/** 條件的精簡寫法（給模型讀）：`PTV_AI D95% ≥ 100 %Rx (objective p1)`。 */
export function goalLine(g: Goal): string {
  return `${g.structure} ${goalText(g)} (${g.role}${g.role === 'objective' ? ` p${g.priority}` : ''})`;
}

/** 一個候選的精簡摘要：可不可以照射、硬限制過了沒、條件過了幾條、沒過的是哪些。 */
export function candidateLine(job: Pick<PlanningJob, 'goalset'>, c: Candidate): Record<string, unknown> {
  const s = c.summary ?? {};
  return {
    candidate_id: c.candidate_id,
    label: c.label ?? c.kind,
    kind: c.kind,
    deliverable: c.deliverable,
    feasible: c.feasible,
    total_mu: c.total_mu ?? null,
    constraints: `${s['constraint_pass'] ?? 0} met, ${s['constraint_fail'] ?? 0} not met`,
    objectives: `${s['objective_pass'] ?? 0} met, ${s['objective_fail'] ?? 0} not met`,
    not_met: (c.violated ?? []).map((v) => `${v.label}${v.value !== null ? ` (got ${Number(v.value).toFixed(1)})` : ''}`).slice(0, 12),
    dose_max_gy: Number.isFinite(c.dose_max_gy) ? Math.round(c.dose_max_gy * 10) / 10 : null,
    ...(c.dose_scale ? { dose_scale: `${c.dose_scale.name || c.dose_scale.structure_id} D50 ${c.dose_scale.d50_gy} Gy against a prescription of ${c.dose_scale.rx_gy} Gy: the dose is on the wrong scale, do not use this candidate` } : {}),
  };
}

/** 工作的精簡摘要；`best` ＝ 該載入的候選（`pickCandidate`）。 */
export function jobLine(j: PlanningJob): Record<string, unknown> {
  return {
    job_id: j.job_id,
    name: j.summary?.name ?? '',
    status: j.status,
    percent: j.percent,
    phase: j.phase,
    progress: j.progress,
    error: j.error,
    candidates: (j.planning?.candidates ?? []).map((c) => candidateLine(j, c)),
    best: pickCandidate(j.planning?.candidates ?? [])?.candidate_id ?? null,
    loaded: j.loaded,
  };
}

/**
 * 載入哪個候選：可以照射的優先；其中硬限制都過的、再比沒過的條件少的；都不能照射才用理想通量。
 * 劑量規模不對的（`dose_scale`）不載入。回 null ＝ 沒有可以載入的候選。
 */
export function pickCandidate(candidates: readonly Candidate[]): Candidate | null {
  const score = (c: Candidate): number[] => [c.deliverable ? 0 : 1, c.feasible ? 0 : 1, c.summary?.['constraint_fail'] ?? 99, c.summary?.['objective_fail'] ?? 99];
  const sorted = candidates.filter((c) => !c.dose_scale).sort((a, b) => {
    const x = score(a);
    const y = score(b);
    for (let i = 0; i < x.length; i += 1) if (x[i] !== y[i]) return x[i]! - y[i]!;
    return 0;
  });
  return sorted[0] ?? null;
}

/** 最佳化的情境：VMAT 預設兩條全弧、IMRT 預設等角度七門；`beam_model_id` 空 ＝ 伺服器挑。 */
/** Agent 的最佳化預設只把平衡解做成可照射的計畫：副駕駛只載入一個，取捨的每個多幾分鐘（胸腔 VMAT 每個 5–10 分鐘）。 */
export const AGENT_CANDIDATES = 1;

export function scenarioFor(args: { technique?: string; arcs?: readonly Partial<ScenarioArc>[]; gantry_deg?: readonly number[]; beam_model_id?: string; candidates?: number }): Scenario {
  const technique = args.technique === 'imrt' ? 'imrt' : 'vmat';
  const candidates = Math.min(3, Math.max(1, Math.round(Number(args.candidates ?? AGENT_CANDIDATES)) || AGENT_CANDIDATES));
  const base: Scenario = {
    ...DEFAULT_SCENARIO,
    technique,
    options: { ...DEFAULT_SCENARIO.options, candidates },
    ...(args.beam_model_id ? { machine: { beam_model_id: args.beam_model_id } } : {}),
  };
  if (technique === 'imrt') {
    const beams = args.gantry_deg?.length
      ? args.gantry_deg.map((g) => ({ name: `G${String(Math.round(g) % 360).padStart(3, '0')}`, gantry_deg: ((Number(g) % 360) + 360) % 360, collimator_deg: 0, couch_deg: 0 }))
      : equispacedBeams(7);
    return { ...base, beams };
  }
  const preset = ARC_PRESETS.find((p) => p.key === 'full2')!.arcs;
  const arcs: ScenarioArc[] = args.arcs?.length
    ? args.arcs.map((a, i) => ({
        name: a.name ?? `ARC${i + 1}`,
        start_deg: Number(a.start_deg ?? 181),
        stop_deg: Number(a.stop_deg ?? 179),
        direction: a.direction === 'ccw' ? 'ccw' : 'cw',
        collimator_deg: Number(a.collimator_deg ?? (i % 2 ? 330 : 30)),
        couch_deg: Number(a.couch_deg ?? 0),
      }))
    : [...preset];
  return { ...base, beams: [], arcs };
}

interface GoalArgs {
  readonly goalset_item_id?: string;
  readonly prescription?: readonly { structure_id: string; dose_gy: number }[];
  readonly fractions?: number;
  readonly goals?: readonly Goal[];
}

function goalsetOf(args: GoalArgs, api: ViewerApi): GoalSet {
  const names = new Map(api.state.structures.map((s) => [s.structureId, s.name]));
  return {
    template_id: '',
    fractions: args.fractions ?? null,
    prescription: (args.prescription ?? []).map((p) => ({ structure_id: p.structure_id, name: names.get(p.structure_id) ?? '', dose_gy: Number(p.dose_gy), source: 'user' })),
    goals: args.goals ?? [],
  };
}

const RX_SCHEMA = { type: 'array', items: { type: 'object', properties: { structure_id: { type: 'string' }, dose_gy: { type: 'number', description: 'total dose of the course in Gy' } }, required: ['structure_id', 'dose_gy'] } };

const CONTEXT: CommandSpec<Record<string, never>> = {
  id: 'planning.context',
  title: msg('計畫的資料'),
  description: 'What inverse planning can use on this case: machines (beam models), structures with their ROI type and TG-263 name, clinical plans, and the goal templates (template_id, site, fractionation).',
  params: { type: 'object', properties: {} },
  group: 'planning',
  write: false,
  async run(_args, api) {
    const base = studyBase(api);
    const [ctx, tpl] = await Promise.all([api.http.getJson<PlanningContext>(`${base}/planning/context`), api.http.getJson<{ templates: (PlanningTemplate & { site?: string; fractionation?: string })[] }>('/planning/templates')]);
    return {
      machines: (ctx.machines ?? []).map((m) => ({ model_id: m.model_id, name: m.name, energy_mv: m.energy_mv, fluence_mode: m.fluence_mode, demo: m.demo })),
      structures: ctx.structures.map((s) => ({ structure_id: s.structure_id, name: s.name, roi_type: s.roi_type ?? null, standard_name: s.standard_name, target: s.target_kind })),
      plans: ctx.plans.map((p) => ({ plan_sop_uid: p.plan_sop_uid, label: p.label, prescription_gy: p.prescription_gy, fractions: p.fractions })),
      templates: tpl.templates.map((x) => ({ template_id: x.template_id, name: x.name, site: x.site ?? null, fractionation: x.fractionation ?? null })),
    };
  },
};

const SUGGEST: CommandSpec<{ template_id: string; prescription: { structure_id: string; dose_gy: number }[]; fractions: number }> = {
  id: 'planning.suggest',
  title: msg('依模板建議條件'),
  description:
    'Goals from a template (see planning.context) for a prescription: coverage and hot-spot goals for each target, and the organ goals of the template matched to the structures by name. `unmatched` lists template organs with no structure; `problems` warns, for example when the fractionation does not fit the template. Saves nothing: pass the goals to planning.save_goals.',
  params: { type: 'object', properties: { template_id: { type: 'string' }, prescription: RX_SCHEMA, fractions: { type: 'integer' } }, required: ['template_id', 'prescription', 'fractions'] },
  group: 'planning',
  write: false,
  async run(args, api) {
    const r = await api.http.postJson<GoalSet & { unmatched?: string[]; problems: string[] }>(`${studyBase(api)}/planning/suggest`, {
      template_id: args.template_id,
      prescription: goalsetOf(args, api).prescription,
      fractions: args.fractions,
    });
    const goals = r.goals.filter((g) => g.structure_id);
    return { prescription: r.prescription, fractions: r.fractions, goals, goal_lines: goals.map(goalLine), unmatched: r.unmatched ?? [], problems: r.problems };
  },
};

const SAVE_GOALS: CommandSpec<GoalArgs & { name: string; template_id?: string }> = {
  id: 'planning.save_goals',
  title: msg('存處方與條件'),
  description:
    'Save a prescription (targets with their total dose in Gy), the number of fractions and the goals (from planning.suggest, edited if needed) as a goal set of this case; it shows in the Inverse planning panel. Returns its item_id for planning.optimize.',
  params: { type: 'object', properties: { name: { type: 'string' }, prescription: RX_SCHEMA, fractions: { type: 'integer' }, goals: { type: 'array', items: { type: 'object' } }, template_id: { type: 'string' } }, required: ['name', 'prescription', 'fractions', 'goals'] },
  group: 'planning',
  write: true,
  async run(args, api) {
    const body = { ...goalsetOf(args, api), template_id: args.template_id ?? '' };
    const item = await api.http.postJson<PlanningItem>(`${studyBase(api)}/planning/items`, { kind: 'goalset', name: args.name, body });
    return { item_id: item.item_id, name: item.name, goals: body.goals.length };
  },
};

const OPTIMIZE: CommandSpec<GoalArgs & { technique?: 'vmat' | 'imrt'; arcs?: Partial<ScenarioArc>[]; gantry_deg?: number[]; beam_model_id?: string; candidates?: number; name?: string }> = {
  id: 'planning.optimize',
  title: msg('最佳化'),
  description:
    'Start an inverse planning job for a saved goal set (goalset_item_id) or given prescription, fractions and goals. technique "vmat" (default: two full arcs, or your arcs: start_deg, stop_deg, direction cw|ccw, collimator_deg) or "imrt" (default seven equally spaced beams, or gantry_deg). The job optimizes, makes deliverable plans and calculates their dose with Monte Carlo: by default only the balanced plan (candidates 1); candidates 2 or 3 adds trade-off plans (favouring target coverage or the most important organ), each adding 5 to 10 minutes for a thoracic VMAT plan. One deliverable plan takes about 5 to 10 minutes: follow it with planning.wait.',
  params: {
    type: 'object',
    properties: {
      goalset_item_id: { type: 'string' },
      prescription: RX_SCHEMA,
      fractions: { type: 'integer' },
      goals: { type: 'array', items: { type: 'object' } },
      technique: { type: 'string', enum: ['vmat', 'imrt'] },
      arcs: { type: 'array', items: { type: 'object' } },
      gantry_deg: { type: 'array', items: { type: 'number' } },
      beam_model_id: { type: 'string' },
      candidates: { type: 'integer', minimum: 1, maximum: 3 },
      name: { type: 'string' },
    },
  },
  group: 'planning',
  write: true,
  async run(args, api) {
    const scenario = scenarioFor(args);
    const goal = args.goalset_item_id ? { goalset_item_id: args.goalset_item_id } : { goalset: goalsetOf(args, api) };
    const job = await api.http.postJson<PlanningJob>(`${studyBase(api)}/planning/jobs`, { name: args.name ?? t('Agent 的計畫'), scenario, ...goal });
    return { job_id: job.job_id, status: job.status, technique: scenario.technique, arcs: scenario.arcs ?? null, beams: scenario.beams.map((b) => b.gantry_deg) };
  },
};

async function jobs(api: ViewerApi): Promise<PlanningJob[]> {
  return (await api.http.getJson<{ jobs: PlanningJob[] }>(`${studyBase(api)}/planning/jobs`)).jobs;
}

async function jobById(api: ViewerApi, jobId: string): Promise<PlanningJob> {
  const j = (await jobs(api)).find((x) => x.job_id === jobId);
  if (j === undefined) throw new CommandError('NO_JOB', t('沒有這個最佳化工作：{id}', { id: jobId }));
  return j;
}

const JOBS: CommandSpec<{ job_id?: string }> = {
  id: 'planning.jobs',
  title: msg('最佳化的進度'),
  description: 'Inverse planning jobs of this case (or one job): status, percent, and for finished jobs each candidate plan with whether it is deliverable, constraints and objectives met, and the goals not met; `best` is the candidate to load.',
  params: { type: 'object', properties: { job_id: { type: 'string' } } },
  group: 'planning',
  write: false,
  async run(args, api) {
    const all = await jobs(api);
    return { jobs: (args.job_id ? all.filter((j) => j.job_id === args.job_id) : all.slice(0, 5)).map(jobLine) };
  },
};

const WAIT: CommandSpec<{ job_id: string; seconds?: number }> = {
  id: 'planning.wait',
  title: msg('等最佳化'),
  description: 'Wait for an inverse planning job to finish (up to `seconds`, default 120, at most 300), then report it as planning.jobs does. Call again while it is still running.',
  params: { type: 'object', properties: { job_id: { type: 'string' }, seconds: { type: 'integer' } }, required: ['job_id'] },
  group: 'planning',
  write: false,
  async run(args, api) {
    const until = Date.now() + Math.min(300, Math.max(5, args.seconds ?? 120)) * 1000;
    let j = await jobById(api, args.job_id);
    while ((j.status === 'queued' || j.status === 'running') && Date.now() < until) {
      await sleep(3000);
      j = await jobById(api, args.job_id);
    }
    return jobLine(j);
  },
};

const LOAD: CommandSpec<{ job_id: string; candidate_id: string }> = {
  id: 'planning.load_candidate',
  title: msg('載入候選的劑量'),
  description: 'Load the Monte Carlo dose of a candidate plan of a finished job into the viewer (a temporary dose only you see; it shows in the Dose panel and the DVH). Returns its series_id for planning.evaluate and dose.dvh.',
  params: { type: 'object', properties: { job_id: { type: 'string' }, candidate_id: { type: 'string' } }, required: ['job_id', 'candidate_id'] },
  group: 'planning',
  write: true,
  async run(args, api) {
    const r = await api.http.postJson<{ series_id: string; text?: string }>(`${studyBase(api)}/planning/jobs/${encodeURIComponent(args.job_id)}/candidates/${encodeURIComponent(args.candidate_id)}/load`, {});
    return { series_id: r.series_id, label: r.text ?? '' };
  },
};

const EVALUATE: CommandSpec<{ series_id: string; goalset_item_id?: string; goals?: Goal[] }> = {
  id: 'planning.evaluate',
  title: msg('評估劑量'),
  description: 'Judge a dose (series_id, from planning.load_candidate or the Dose panel) against the goals of a saved goal set (goalset_item_id) or given goals: the value of each goal, met or not, and the margin.',
  params: { type: 'object', properties: { series_id: { type: 'string' }, goalset_item_id: { type: 'string' }, goals: { type: 'array', items: { type: 'object' } } }, required: ['series_id'] },
  group: 'planning',
  write: false,
  async run(args, api) {
    const base = studyBase(api);
    let goals = args.goals ?? [];
    if (args.goalset_item_id) {
      const item = (await api.http.getJson<{ items: PlanningItem[] }>(`${base}/planning/items?kind=goalset`)).items.find((i) => i.item_id === args.goalset_item_id);
      if (item === undefined) throw new CommandError('NO_ITEM', t('沒有這個條件組：{id}', { id: args.goalset_item_id }));
      goals = [...item.body.goals];
    }
    const r = await api.http.postJson<{ doses: DoseEvaluation[] }>(`${base}/planning/evaluate`, { goals, dose_series_ids: [args.series_id] });
    if (r.doses[0]?.error) throw new CommandError('NOT_EVALUATED', r.doses[0].error);
    const byId = new Map((r.doses[0]?.results ?? []).map((x) => [x.goal_id, x]));
    return {
      summary: r.doses[0]?.summary ?? null,
      goals: goals.map((g) => {
        const x = byId.get(g.goal_id);
        return { goal: goalLine(g), value: x?.value ?? null, status: x?.status ?? 'unknown', margin: x?.margin ?? null };
      }),
    };
  },
};

const DOSES: CommandSpec<Record<string, never>> = {
  id: 'dose.list',
  title: msg('劑量清單'),
  description: 'Doses open in the viewer (series_id and label), including loaded candidate plans and recalculations.',
  params: { type: 'object', properties: {} },
  group: 'dose',
  write: false,
  run(_args, api) {
    return { doses: api.state.layers.filter((l) => l.kind === 'dose').map((l) => ({ series_id: l.contentRef, label: l.label, visible: l.visible })) };
  },
};

interface DvhRow {
  readonly structure_id: string;
  readonly name: string;
  readonly volume_cc: number;
  readonly partial: boolean;
  readonly [k: string]: unknown;
}

const DVH: CommandSpec<{ series_id: string; structure_ids: string[]; reference_gy?: number }> = {
  id: 'dose.dvh',
  title: msg('DVH 統計'),
  description: 'DVH statistics of structures on a dose: volume, Dmax, Dmean, Dmin, D98, D95, D50, D2 in Gy, and V(reference_gy) in % when given.',
  params: { type: 'object', properties: { series_id: { type: 'string' }, structure_ids: { type: 'array', items: { type: 'string' } }, reference_gy: { type: 'number' } }, required: ['series_id', 'structure_ids'] },
  group: 'dose',
  write: false,
  async run(args, api) {
    const q = new URLSearchParams({ structure_ids: args.structure_ids.join(','), bins: '50' });
    if (args.reference_gy) q.set('reference_gy', String(args.reference_gy));
    const r = await api.http.getJson<{ dose_max_gy: number; structures: DvhRow[] }>(`/dose/${encodeURIComponent(args.series_id)}/dvh?${q.toString()}`);
    const round = (v: unknown): number | null => (typeof v === 'number' && Number.isFinite(v) ? Math.round(v * 100) / 100 : null);
    return {
      dose_max_gy: round(r.dose_max_gy),
      structures: r.structures.map((s) => ({
        structure_id: s.structure_id,
        name: s.name,
        volume_cc: round(s.volume_cc),
        partial: s.partial,
        ...Object.fromEntries(['dmax_gy', 'dmean_gy', 'dmin_gy', 'd98_gy', 'd95_gy', 'd50_gy', 'd2_gy', 'v_ref_pct'].map((k) => [k, round(s[k])])),
      })),
    };
  },
};

/** 劑量計算工作（`/dosecalc`）的精簡摘要。 */
interface CalcJob {
  readonly job_id: string;
  readonly status: string;
  readonly phase: string;
  readonly percent: number;
  readonly error: string | null;
  readonly loaded?: readonly string[];
  readonly summary?: { readonly plan_label?: string; readonly engine?: string };
}

const calcLine = (j: CalcJob): Record<string, unknown> => ({ job_id: j.job_id, status: j.status, percent: j.percent, phase: j.phase, error: j.error, plan: j.summary?.plan_label ?? '', loaded: j.loaded ?? [] });

const CALCULATE: CommandSpec<{ plan_sop_uid: string; engine?: 'gpu' | 'cccs'; statistics?: 'quick' | 'standard' | 'fine' }> = {
  id: 'dose.calculate',
  title: msg('重算劑量'),
  description:
    'Recalculate the dose of a treatment plan in this case (plan_sop_uid from planning.context) with an independent engine: "gpu" Monte Carlo (default; statistics quick, standard or fine) or "cccs" (deterministic). Research only, demo beam models. Follow it with dose.calc_status, then dose.load_calc.',
  params: { type: 'object', properties: { plan_sop_uid: { type: 'string' }, engine: { type: 'string', enum: ['gpu', 'cccs'] }, statistics: { type: 'string', enum: ['quick', 'standard', 'fine'] } }, required: ['plan_sop_uid'] },
  group: 'dose',
  write: true,
  async run(args, api) {
    const engine = args.engine ?? 'gpu';
    const histories = { quick: 200_000_000, standard: 1_000_000_000, fine: 4_000_000_000 }[args.statistics ?? 'standard'];
    const body = { plan_sop_uid: args.plan_sop_uid, engine, grid: 'tps', ...(engine === 'gpu' ? { histories } : {}) };
    return calcLine(await api.http.postJson<CalcJob>(`${studyBase(api)}/dosecalc`, body));
  },
};

const CALC_STATUS: CommandSpec<{ job_id: string; seconds?: number }> = {
  id: 'dose.calc_status',
  title: msg('劑量計算的進度'),
  description: 'Status of a dose calculation job; waits up to `seconds` (default 60, at most 300) for it to finish.',
  params: { type: 'object', properties: { job_id: { type: 'string' }, seconds: { type: 'integer' } }, required: ['job_id'] },
  group: 'dose',
  write: false,
  async run(args, api) {
    const until = Date.now() + Math.min(300, Math.max(0, args.seconds ?? 60)) * 1000;
    const get = async (): Promise<CalcJob> => {
      const j = (await api.http.getJson<{ jobs: CalcJob[] }>(`${studyBase(api)}/dosecalc`)).jobs.find((x) => x.job_id === args.job_id);
      if (j === undefined) throw new CommandError('NO_JOB', t('沒有這個劑量計算：{id}', { id: args.job_id }));
      return j;
    };
    let j = await get();
    while ((j.status === 'queued' || j.status === 'running') && Date.now() < until) {
      await sleep(3000);
      j = await get();
    }
    return calcLine(j);
  },
};

const LOAD_CALC: CommandSpec<{ job_id: string }> = {
  id: 'dose.load_calc',
  title: msg('載入重算的劑量'),
  description: 'Load the result of a finished dose calculation into the viewer (a temporary dose only you see). Returns its series_id.',
  params: { type: 'object', properties: { job_id: { type: 'string' } }, required: ['job_id'] },
  group: 'dose',
  write: true,
  async run(args, api) {
    const r = await api.http.postJson<{ series_id: string; text?: string }>(`${studyBase(api)}/dosecalc/${encodeURIComponent(args.job_id)}/load`, {});
    return { series_id: r.series_id, label: r.text ?? '' };
  },
};

export const PLANNING_COMMANDS: readonly CommandSpec<never, unknown>[] = [CONTEXT, SUGGEST, SAVE_GOALS, OPTIMIZE, JOBS, WAIT, LOAD, EVALUATE, DOSES, DVH, CALCULATE, CALC_STATUS, LOAD_CALC];
