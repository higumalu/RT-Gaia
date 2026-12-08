/**
 * 逆向計畫（實驗用）的**純邏輯**：條件與目標的型別、文字、預設值、評估結果的整理。零 React、零 DOM。
 *
 * 條件的格式跟後端 `rtgaia_dosecalc.planning.goals.Goal` 一致（snake_case，原樣送回後端）。
 */

import { joinClauses, joinList, msg, t } from '../../../core/i18n';
import { overrideNotes, type DensityOverrideApplied } from '../plan/dosecalcModel';

export const PLANNING_MODULE_ID = 'planning';

export type GoalMetric = 'max' | 'min' | 'mean' | 'dose_at_volume' | 'volume_at_dose' | 'geud' | 'hi' | 'ci';
export type GoalRole = 'constraint' | 'objective';
export type GoalOp = '<=' | '>=';

export interface Goal {
  readonly goal_id: string;
  readonly structure: string;
  readonly structure_id: string;
  readonly metric: GoalMetric;
  readonly op: GoalOp;
  readonly value: number;
  readonly unit: string;
  readonly role: GoalRole;
  readonly priority: number;
  readonly weight: number;
  readonly params: Readonly<Record<string, number | string>>;
  readonly source?: string;
  readonly note?: string;
}

export interface Prescription {
  readonly structure_id: string;
  readonly name: string;
  readonly dose_gy: number | null;
  readonly source: string;
}

export interface GoalSet {
  readonly template_id: string;
  readonly fractions: number | null;
  readonly prescription: readonly Prescription[];
  readonly goals: readonly Goal[];
}

export interface PlanningStructure {
  readonly structure_id: string;
  readonly name: string;
  /** RTROIInterpretedType（PTV、CTV、GTV、ORGAN、EXTERNAL…）；RTSTRUCT 沒寫的照名稱推。 */
  readonly roi_type?: string | null;
  readonly roi_type_source?: 'rtstruct' | 'name';
  readonly standard_name: string | null;
  readonly target_kind: string | null;
  readonly dose_in_name_gy: number | null;
  readonly color_rgb?: readonly number[];
}

export interface PlanningMachine {
  readonly model_id: string;
  readonly name: string;
  readonly demo: boolean;
  readonly energy_mv: number;
  readonly fluence_mode: string;
  readonly mlc_devices: readonly string[];
  readonly machines: readonly string[];
}

export interface PlanningContext {
  readonly machines?: readonly PlanningMachine[];
  readonly structures: readonly PlanningStructure[];
  readonly plans: readonly { plan_sop_uid: string; label: string; prescription_gy: number[]; fractions: number | null; suggested_prescription: Prescription[] }[];
  readonly suggested_prescription: readonly Prescription[];
}

export interface PlanningTemplate {
  readonly template_id: string;
  readonly name: string;
  readonly builtin: boolean;
}

export interface PlanningItem {
  readonly item_id: string;
  readonly kind: 'goalset' | 'scenario';
  readonly owner: string;
  readonly name: string;
  readonly body: GoalSet;
  readonly version: number;
  readonly mine: boolean;
  readonly updated_at: string;
}

export interface GoalResult {
  readonly goal_id: string;
  readonly value: number | null;
  readonly status: 'pass' | 'fail' | 'unknown';
  readonly margin: number | null;
  readonly reason: string | null;
}

export interface DoseEvaluation {
  readonly series_id: string;
  readonly results?: readonly GoalResult[];
  readonly summary?: Readonly<Record<string, number>>;
  readonly error?: string;
}

export interface PlanningModuleState {
  /** 正在編輯的條件組（還沒存的也在這裡；換病例清掉）。 */
  readonly draft?: GoalSet | null;
  /** 草稿是從哪一筆存檔來的（存檔時更新那一筆）。 */
  readonly itemId?: string | null;
  readonly itemVersion?: number | null;
  readonly name?: string;
  /** 評估哪幾份劑量。 */
  readonly doseIds?: readonly string[];
  /** 最佳化的情境（射束、等中心、選項）。 */
  readonly scenario?: Scenario;
  /** 射束表、影像、BEV 上選中的射束（索引）。 */
  readonly beamIndex?: number;
  /** 影像上畫射束（預設開）。 */
  readonly showBeams?: boolean;
  /** BEV 預覽（預設開）。 */
  readonly showBev?: boolean;
}

export const EMPTY_SET: GoalSet = { template_id: '', fractions: null, prescription: [], goals: [] };

/** 指標選單（順序 ＝ 介面上的順序）。 */
export const METRICS: readonly { metric: GoalMetric; label: string }[] = [
  { metric: 'max', label: msg('近似最大劑量') },
  { metric: 'mean', label: msg('平均劑量') },
  { metric: 'dose_at_volume', label: msg('Dx（體積收到的劑量）') },
  { metric: 'volume_at_dose', label: msg('Vx（收到某劑量的體積）') },
  { metric: 'min', label: msg('近似最小劑量') },
  { metric: 'geud', label: 'gEUD' },
  { metric: 'hi', label: msg('均勻度指數 HI') },
  { metric: 'ci', label: msg('適形指數 CI（Paddick）') },
];

export const DEFAULT_PARAMS: Readonly<Record<GoalMetric, Readonly<Record<string, number | string>>>> = {
  max: { near_max_cc: 0.03 },
  min: { near_min_cc: 0.03 },
  mean: {},
  dose_at_volume: { volume: 95, volume_unit: '%' },
  volume_at_dose: { dose_gy: 20 },
  geud: { a: 1 },
  hi: {},
  ci: { dose_gy: 0 },
};

export function unitsOf(metric: GoalMetric): readonly string[] {
  if (metric === 'volume_at_dose') return ['%', 'cc'];
  if (metric === 'hi' || metric === 'ci') return [''];
  return ['Gy'];
}

function num(v: number | string | undefined, fallback: number): number {
  const n = typeof v === 'number' ? v : Number(v);
  return Number.isFinite(n) ? n : fallback;
}

/** `D0.03cc`、`D95%`、`V20Gy`、`gEUD(a=8)` 之類的指標名稱。 */
export function metricName(g: Pick<Goal, 'metric' | 'params'>): string {
  const p = g.params;
  switch (g.metric) {
    case 'max': {
      const cc = num(p['near_max_cc'], 0.03);
      return cc > 0 ? `D${+cc}cc` : 'Dmax';
    }
    case 'min': {
      const cc = num(p['near_min_cc'], 0.03);
      return cc > 0 ? t('Dmin（{cc} cc）', { cc: +cc }) : 'Dmin';
    }
    case 'mean':
      return 'Dmean';
    case 'dose_at_volume':
      return `D${+num(p['volume'], 95)}${p['volume_unit'] === 'cc' ? 'cc' : '%'}`;
    case 'volume_at_dose':
      return `V${+num(p['dose_gy'], 0)}Gy`;
    case 'geud':
      return `gEUD(a=${+num(p['a'], 1)})`;
    case 'hi':
      return 'HI';
    case 'ci':
      return 'CI';
  }
}

export function opText(op: GoalOp): string {
  return op === '<=' ? '≤' : '≥';
}

export function goalText(g: Goal): string {
  const unit = g.unit ? ` ${g.unit}` : '';
  return `${metricName(g)} ${opText(g.op)} ${+g.value.toFixed(3)}${unit}`;
}

export function roleText(role: GoalRole): string {
  return role === 'constraint' ? t('硬限制') : t('目標');
}

export function newGoalId(): string {
  return Math.random().toString(16).slice(2, 14).padEnd(12, '0');
}

/** 新加一條：處方裡的靶區預設 D95 ≥ 它的處方（目標）、其他 Dmax ≤ 最高處方（目標）—— 只是起點，使用者再改。
 *  `targetGy`：這個結構在處方裡的劑量（不是靶區 ＝ null）。 */
export function defaultGoal(s: PlanningStructure, rxGy: number | null, targetGy: number | null = null): Goal {
  const target = targetGy !== null;
  const metric: GoalMetric = target ? 'dose_at_volume' : 'max';
  const value = target ? targetGy : Math.round((rxGy ?? 50) * 10) / 10;
  return {
    goal_id: newGoalId(),
    structure: s.name,
    structure_id: s.structure_id,
    metric,
    op: target ? '>=' : '<=',
    value,
    unit: 'Gy',
    role: 'objective',
    priority: 2,
    weight: 1,
    params: { ...DEFAULT_PARAMS[metric] },
    source: '',
  };
}

/** 換指標：參數換成那個指標的預設、單位換成那個指標的第一個。 */
export function withMetric(g: Goal, metric: GoalMetric): Goal {
  if (metric === g.metric) return g;
  const units = unitsOf(metric);
  return { ...g, metric, params: { ...DEFAULT_PARAMS[metric] }, unit: units.includes(g.unit) ? g.unit : units[0]! };
}

export function topRx(set: GoalSet): number | null {
  const vals = set.prescription.map((p) => p.dose_gy).filter((v): v is number => v !== null && v > 0);
  return vals.length ? Math.max(...vals) : null;
}

/** 評估結果的值：劑量到 0.01 Gy、體積到 0.1%、cc 到 0.01、指數到 0.001。 */
export function valueText(g: Goal, r: GoalResult | undefined): string {
  if (!r || r.value === null) return '–';
  if (g.unit === 'Gy') return `${r.value.toFixed(2)} Gy`;
  if (g.unit === '%') return `${r.value.toFixed(1)}%`;
  if (g.unit === 'cc') return `${r.value.toFixed(2)} cc`;
  return r.value.toFixed(3);
}

export function marginText(g: Goal, r: GoalResult | undefined): string {
  if (!r || r.margin === null) return '';
  const sign = r.margin >= 0 ? '+' : '−';
  const v = Math.abs(r.margin);
  const unit = g.unit === 'Gy' ? ' Gy' : g.unit === '%' ? '%' : g.unit === 'cc' ? ' cc' : '';
  return `${sign}${v.toFixed(g.unit === 'Gy' || g.unit === 'cc' ? 2 : g.unit === '%' ? 1 : 3)}${unit}`;
}

export function statusText(r: GoalResult | undefined): string {
  if (!r) return '';
  if (r.status === 'pass') return t('達成');
  if (r.status === 'fail') return t('未達成');
  return r.reason ?? t('無法判定');
}

/** 一份劑量的摘要：「硬限制 3／4 · 目標 5／8」（不知道的另外寫）。 */
export function summaryText(s: Readonly<Record<string, number>> | undefined): string {
  if (!s) return '';
  const part = (role: string, label: string): string | null => {
    const pass = s[`${role}_pass`] ?? 0;
    const fail = s[`${role}_fail`] ?? 0;
    const unknown = s[`${role}_unknown`] ?? 0;
    const total = pass + fail + unknown;
    if (total === 0) return null;
    return unknown ? t('{label} {pass}／{total}（{unknown} 條無法判定）', { label, pass, total, unknown }) : t('{label} {pass}／{total}', { label, pass, total });
  };
  return [part('constraint', t('硬限制')), part('objective', t('目標'))].filter(Boolean).join(' · ');
}

/** 送去評估的條件：沒有對到結構的不送（後端會回「沒有對到結構」，但送了也沒用）。 */
export function evaluableGoals(set: GoalSet): Goal[] {
  return set.goals.filter((g) => g.structure_id);
}

/** 存檔前的檢查（後端還會再檢查一次）：列出要使用者處理的。 */
export function draftProblems(set: GoalSet): string[] {
  const out: string[] = [];
  const unmatched = set.goals.filter((g) => !g.structure_id).map((g) => g.structure);
  if (unmatched.length) out.push(t('這些條件還沒有選結構：{names}', { names: joinList([...new Set(unmatched)]) }));
  const noRx = set.prescription.filter((p) => !p.dose_gy).map((p) => p.name);
  if (noRx.length) out.push(t('這些 target 還沒有處方劑量：{names}', { names: joinList(noRx) }));
  if (set.prescription.some((p) => p.source === 'plan_ambiguous')) out.push(t('計畫只有一個處方劑量、病例有好幾個 PTV：請確認每個 PTV 的處方'));
  return out;
}

/** 處方改了 → 這個 target 用處方百分比帶出來的條件不會跟著改（模板已經換成 Gy）；提醒重新套用。 */
export function replaceGoal(set: GoalSet, goal: Goal): GoalSet {
  return { ...set, goals: set.goals.map((g) => (g.goal_id === goal.goal_id ? goal : g)) };
}

export function removeGoal(set: GoalSet, goalId: string): GoalSet {
  return { ...set, goals: set.goals.filter((g) => g.goal_id !== goalId) };
}

const TARGET_TYPES = ['PTV', 'CTV', 'GTV'];

/** 選單上的結構：名稱 ＋ ROI 類型（照名稱推的加「?」）。 */
export function structureLabel(s: PlanningStructure): string {
  if (!s.roi_type) return s.name;
  return `${s.name} · ${s.roi_type}${s.roi_type_source === 'rtstruct' ? '' : '?'}`;
}

/** 類型是 PTV／CTV／GTV 的排前面（其他照原本的順序）。 */
export function targetsFirst<T extends PlanningStructure>(structures: readonly T[]): T[] {
  const rank = (s: T): number => {
    const i = TARGET_TYPES.indexOf(s.roi_type ?? '');
    return i < 0 ? TARGET_TYPES.length : i;
  };
  return [...structures].sort((a, b) => rank(a) - rank(b));
}

/** 依結構、角色、優先序排（介面上的順序；不改存檔的順序）。處方裡的靶區在前。 */
export function sortedGoals(set: GoalSet, structures: readonly PlanningStructure[]): Goal[] {
  const targets = new Set(set.prescription.map((p) => p.structure_id));
  const kind = new Map(structures.map((s) => [s.structure_id, s.target_kind]));
  const rank = (g: Goal): number => (targets.has(g.structure_id) ? 0 : kind.get(g.structure_id) ? 1 : g.structure_id ? 2 : 3);
  return [...set.goals].sort((a, b) => rank(a) - rank(b) || a.structure.localeCompare(b.structure) || (a.role === b.role ? 0 : a.role === 'constraint' ? -1 : 1) || a.priority - b.priority);
}

// ── 最佳化（情境、工作、候選）────────────────────────────────────────────────

export interface ScenarioBeam {
  readonly name: string;
  readonly gantry_deg: number;
  readonly collimator_deg: number;
  readonly couch_deg: number;
  /** 3D 順形：動態楔形（Varian EDW；IN ＝ Y1 移動）。 */
  readonly wedge?: { readonly angle_deg: number; readonly orientation: 'IN' | 'OUT' };
  /** 電子：標稱能量（MeV；0 ＝ 自動挑 R90 涵蓋 target 的最低能量）。 */
  readonly energy_mev?: number;
  /** 電子：SSD（mm；100 cm ＝ 等中心在皮膚上）。 */
  readonly ssd_mm?: number;
}

export const EDW_ANGLES: readonly number[] = [10, 15, 20, 25, 30, 45, 60];

/** 楔形選單的值：''（沒有）或「30-IN」。 */
export const wedgeKey = (b: ScenarioBeam): string => (b.wedge ? `${b.wedge.angle_deg}-${b.wedge.orientation}` : '');

export function withWedgeKey(b: ScenarioBeam, key: string): ScenarioBeam {
  const [angle, orientation] = key.split('-');
  if (key && (orientation === 'IN' || orientation === 'OUT')) return { ...b, wedge: { angle_deg: Number(angle), orientation } };
  return { name: b.name, gantry_deg: b.gantry_deg, collimator_deg: b.collimator_deg, couch_deg: b.couch_deg };
}

export interface ScenarioArc {
  readonly name: string;
  readonly start_deg: number;
  readonly stop_deg: number;
  readonly direction: 'cw' | 'ccw';
  readonly collimator_deg: number;
  readonly couch_deg: number;
}

/** 弧的預設：一條全弧、兩條全弧（順逆、准直器 30°／330°）、右半弧、左半弧。 */
export const ARC_PRESETS: readonly { key: string; label: string; arcs: readonly ScenarioArc[] }[] = [
  { key: 'full1', label: msg('一條全弧'), arcs: [{ name: 'ARC1', start_deg: 181, stop_deg: 179, direction: 'cw', collimator_deg: 30, couch_deg: 0 }] },
  {
    key: 'full2',
    label: msg('兩條全弧'),
    arcs: [
      { name: 'ARC1', start_deg: 181, stop_deg: 179, direction: 'cw', collimator_deg: 30, couch_deg: 0 },
      { name: 'ARC2', start_deg: 179, stop_deg: 181, direction: 'ccw', collimator_deg: 330, couch_deg: 0 },
    ],
  },
  { key: 'halfR', label: msg('右側半弧'), arcs: [{ name: 'ARC1', start_deg: 181, stop_deg: 0, direction: 'cw', collimator_deg: 30, couch_deg: 0 }] },
  { key: 'halfL', label: msg('左側半弧'), arcs: [{ name: 'ARC1', start_deg: 0, stop_deg: 179, direction: 'cw', collimator_deg: 330, couch_deg: 0 }] },
];

export interface ScenarioOptions {
  readonly calc_spacing_mm: number;
  /** 做成可照射計畫的建議數（平衡＋取捨；伺服器預設 3）。每個要幾分鐘。 */
  readonly candidates?: number;
  /** IMRT 的照射方式（預設 step-and-shoot）。 */
  readonly imrt_delivery?: 'step_and_shoot' | 'sliding_window';
  /** sliding window 的葉片最快速度 mm/s。 */
  readonly leaf_speed_mm_s?: number;
  readonly max_leaf_mm_per_deg?: number;
  /** IMRT：自動從每 20° 的候選方向挑幾個（0 ＝ 不挑，用情境的射束）。 */
  readonly auto_angles?: number;
  /** 擺位誤差的模擬（mm，0 ＝ 不做）。 */
  readonly robustness_mm?: number;
  /** VMAT：jaw 跟著每個控制點的開口（預設開）。 */
  readonly jaw_tracking?: boolean;
  readonly cp_step_deg?: number;
  /** MU 效率：0 關、1 標準（預設）、2 強。 */
  readonly mu_efficiency?: number;
  /** VMAT：開口最佳化（DAO）用的扇區（度）。 */
  readonly dao_sector_deg?: number;
  /** VMAT：弧的葉片序列（sweep 切理想通量｜aperture 照梯度長開口）。 */
  readonly vmat_sequencing?: 'sweep' | 'aperture';
  /** 3D 順形／順形弧：開口離 target 投影的邊距（mm）。 */
  readonly conformal_margin_mm?: number;
  /** 3D 順形：field-in-field 的熱區門檻（處方的倍數，由高到低；空 ＝ 不做）。 */
  readonly fif_levels?: readonly number[];
  /** VMAT：每段 MU 不超過機器每度 MU 的上限（預設開）。 */
  readonly cap_mu_per_deg?: boolean;
  /** 順形弧：每段自己 MU 的扇區（度；0 ＝ 整條弧一個 MU）。 */
  readonly arc_sector_deg?: number;
  readonly beamlet_mm?: number;
  readonly smoothing?: number;
  readonly nto?: { readonly enabled: boolean };
  /** 電子：cutout 離 target 投影的邊距（mm）。 */
  readonly cutout_margin_mm?: number;
  /** 電子：處方到最大劑量的幾成（0.9 ＝ 處方到 90% 等劑量線）。 */
  readonly rx_isodose?: number;
  /** 電子：機架角自動挑 target 最淺的方向。 */
  readonly auto_gantry?: boolean;
  /** IMPT：等中心平面上 spot 的間距（mm）。 */
  readonly spot_spacing_mm?: number;
  /** IMPT：穩健最佳化（擺位 ±`setup_mm`、射程 ±`range_pct` %）。 */
  readonly robust?: boolean;
  /** IMPT：逐體素最差（vwwc）或整體最差（minimax）。 */
  readonly robust_mode?: 'vwwc' | 'minimax';
  readonly setup_mm?: number;
  readonly range_pct?: number;
  /** IMPT：誤差情境（axes ＝ 六個方向 ＋ 兩個射程；combined ＝ 位移 × 射程的組合）。 */
  readonly scenario_set?: 'axes' | 'combined';
  /** IMPT：另做一個只看標稱情境的計畫來對照。 */
  readonly compare_nominal?: boolean;
  /** IMPT：拿掉 MU 很少的能量層（縮短照射時間）。 */
  readonly layer_reduction?: boolean;
  /** Monte Carlo 的歷史數（IMPT：每次 MC 的質子數）。 */
  readonly mc_histories?: number;
}

export interface Scenario {
  readonly technique: 'imrt' | 'vmat' | '3dcrt' | 'dca' | 'electron' | 'impt';
  readonly plan_sop_uid: string;
  /** 空 ＝ 照臨床計畫（有選計畫時）或等角度的 7 個。 */
  readonly beams: readonly ScenarioBeam[];
  /** VMAT：空 ＝ 照臨床計畫的弧或兩條全弧。 */
  readonly arcs?: readonly ScenarioArc[];
  readonly isocenter: 'plan' | 'target';
  /** 射束模型：空 ＝ 照臨床計畫的射束挑（沒有計畫就用 6 MV 的預設）。 */
  readonly machine?: { readonly beam_model_id?: string };
  readonly options: ScenarioOptions;
}

export const DEFAULT_SCENARIO: Scenario = { technique: 'imrt', plan_sop_uid: '', beams: [], isocenter: 'plan', options: { calc_spacing_mm: 4, beamlet_mm: 5, smoothing: 0, nto: { enabled: true } } };

/** 機型選單的一列：「Demo 6X FFF (dual-layer MLC) · 6 MV FFF · 雙層 MLC（demo）」。 */
export function machineLabel(m: PlanningMachine): string {
  const mlc = m.mlc_devices.join(',') === 'MLCX1,MLCX2' ? t('雙層 MLC') : t('單層 MLC');
  const mode = m.fluence_mode === 'FFF' ? ' FFF' : '';
  return `${m.name} · ${m.energy_mv} MV${mode} · ${mlc}${m.demo ? t('（demo）') : ''}`;
}

/** 技術選單的值：IMRT 的兩種照射方式、VMAT、3D 順形、順形弧。 */
export function techniqueKey(s: Scenario): 'imrt' | 'imrt-sw' | 'vmat' | '3dcrt' | 'dca' | 'electron' | 'impt' {
  if (s.technique !== 'imrt') return s.technique;
  return s.options.imrt_delivery === 'sliding_window' ? 'imrt-sw' : 'imrt';
}

/** 射束是弧（VMAT、順形弧）還是固定角度（IMRT、3D 順形）。 */
export const usesArcs = (s: Scenario): boolean => s.technique === 'vmat' || s.technique === 'dca';
/** 開口照 target 投影、只最佳化 MU（3D 順形、順形弧）：沒有通量最佳化的選項。 */
export const isConformal = (s: Scenario): boolean => s.technique === '3dcrt' || s.technique === 'dca';
/** 電子的正向計畫：方向、能量、cutout、施源器、等中心照 target 決定，MU 照處方等劑量線。 */
export const isElectron = (s: Scenario): boolean => s.technique === 'electron';
/** IMPT（質子 PBS 的逆向計畫，研究用）：spot 與能量層照 target 擺、穩健最佳化、劑量用質子 Monte Carlo。 */
export const isImpt = (s: Scenario): boolean => s.technique === 'impt';

export const IMPT_DEFAULT_BEAMS: readonly ScenarioBeam[] = [
  { name: 'G090', gantry_deg: 90, collimator_deg: 0, couch_deg: 0 },
  { name: 'G270', gantry_deg: 270, collimator_deg: 0, couch_deg: 0 },
];
export const SPOT_SPACING_CHOICES: readonly number[] = [4, 5, 6, 8];
export const SETUP_MM_CHOICES: readonly number[] = [2, 3, 5];
export const RANGE_PCT_CHOICES: readonly number[] = [2.5, 3, 3.5, 5];
export const IMPT_HISTORY_CHOICES: readonly number[] = [1_000_000, 2_000_000, 4_000_000, 10_000_000];
/** IMPT 的預設：穩健最佳化開（擺位 ±3 mm、射程 ±3.5 %）、spot 5 mm、計算網格 3 mm。 */
export const IMPT_DEFAULTS: Partial<ScenarioOptions> = { spot_spacing_mm: 5, robust: true, robust_mode: 'vwwc', setup_mm: 3, range_pct: 3.5, scenario_set: 'axes', compare_nominal: true, mc_histories: 4_000_000, calc_spacing_mm: 3 };

/** 誤差情境的數目（含標稱）：axes ＝ 1 ＋ 6（擺位）＋ 2（射程）；combined ＝ 7 個位置 × 3 個射程。 */
export function imptScenarioCount(o: ScenarioOptions): number {
  if (!o.robust) return 1;
  const shifts = (o.setup_mm ?? 3) > 0 ? 6 : 0;
  const ranges = (o.range_pct ?? 3.5) > 0 ? 2 : 0;
  if (o.scenario_set === 'combined') return (shifts + 1) * (ranges + 1);
  return 1 + shifts + ranges;
}

/** 送出前：IMPT 只送後端認得的選項（光子的子射束、平滑、MU 效率、擺位模擬不送）。 */
export function imptOptions(o: ScenarioOptions): ScenarioOptions {
  const keep: (keyof ScenarioOptions)[] = ['calc_spacing_mm', 'spot_spacing_mm', 'robust', 'robust_mode', 'setup_mm', 'range_pct', 'scenario_set', 'compare_nominal', 'layer_reduction', 'mc_histories', 'auto_angles', 'nto'];
  const out: Record<string, unknown> = {};
  for (const k of keep) if (o[k] !== undefined) out[k] = o[k];
  return out as unknown as ScenarioOptions;
}

export const ELECTRON_BEAM: ScenarioBeam = { name: 'E1', gantry_deg: 0, collimator_deg: 0, couch_deg: 0, energy_mev: 0, ssd_mm: 1000 };
export const ELECTRON_ENERGY_CHOICES: readonly number[] = [0, 6, 9, 12, 15];
export const CUTOUT_MARGIN_CHOICES: readonly number[] = [5, 10, 15, 20];
export const RX_ISODOSE_CHOICES: readonly number[] = [0.8, 0.85, 0.9, 0.95, 1];

export const FIF_CHOICES: readonly { key: string; levels: readonly number[]; label: string }[] = [
  { key: 'none', levels: [], label: msg('不做 field-in-field') },
  { key: '107', levels: [1.07], label: msg('field-in-field：擋 > 107%') },
  { key: '107-103', levels: [1.07, 1.03], label: msg('field-in-field：擋 > 107%、> 103%') },
];
export const ARC_SECTOR_CHOICES: readonly { value: number; label: string }[] = [
  { value: 0, label: msg('每度 MU 固定') },
  { value: 60, label: msg('每 60° 一段 MU') },
  { value: 30, label: msg('每 30° 一段 MU') },
];
export const CONFORMAL_MARGIN_CHOICES: readonly number[] = [5, 7, 10];

export function fifKey(levels: readonly number[] | undefined): string {
  const v = levels ?? [1.07, 1.03];
  return FIF_CHOICES.find((c) => c.levels.join(',') === v.join(','))?.key ?? 'custom';
}

/** IMPT 才有的選項（質子的 Monte Carlo 質子數比光子的歷史數下限少很多：帶到光子會被後端退回）。 */
const IMPT_ONLY_OPTIONS: readonly (keyof ScenarioOptions)[] = ['spot_spacing_mm', 'robust', 'robust_mode', 'setup_mm', 'range_pct', 'scenario_set', 'compare_nominal', 'layer_reduction', 'mc_histories'];

/** 離開 IMPT：拿掉 IMPT 才有的選項。 */
export function photonOptions(o: ScenarioOptions): ScenarioOptions {
  const out: Record<string, unknown> = { ...o };
  for (const k of IMPT_ONLY_OPTIONS) delete out[k];
  return out as unknown as ScenarioOptions;
}

export function withTechnique(s: Scenario, key: string): Scenario {
  if (key !== '3dcrt' && s.beams.some((b) => b.wedge)) s = { ...s, beams: s.beams.map((b) => withWedgeKey(b, '')) }; // 楔形只有 3D 順形用
  if (key === 'electron') {
    return { ...s, technique: 'electron', beams: [ELECTRON_BEAM], options: { ...s.options, auto_gantry: true, cutout_margin_mm: s.options.cutout_margin_mm ?? 10, rx_isodose: s.options.rx_isodose ?? 0.9 } };
  }
  if (key === 'impt') {
    if (s.technique === 'impt') return s;
    const beams = s.technique === 'electron' ? [] : s.beams;
    return { ...s, technique: 'impt', beams: beams.length ? beams : IMPT_DEFAULT_BEAMS, machine: {}, options: { ...IMPT_DEFAULTS, calc_spacing_mm: 3, ...(s.options.nto ? { nto: s.options.nto } : {}) } };
  }
  if (s.technique === 'electron') s = { ...s, beams: [] }; // 電子的射束（能量、SSD）不帶到光子的技術
  if (s.technique === 'impt') s = { ...s, options: { ...photonOptions(s.options), auto_angles: 0 } }; // IMPT 的選項（自動選角、質子數…）不帶到光子
  if (key === 'vmat' || key === '3dcrt' || key === 'dca') return { ...s, technique: key };
  return { ...s, technique: 'imrt', options: { ...s.options, imrt_delivery: key === 'imrt-sw' ? 'sliding_window' : 'step_and_shoot' } };
}

export const CALC_SPACING_CHOICES: readonly number[] = [2, 2.5, 3, 4, 5];
export const BEAMLET_CHOICES: readonly number[] = [5, 10];
export const SMOOTHING_CHOICES: readonly { value: number; label: string }[] = [
  { value: 0, label: msg('不平滑') },
  { value: 0.05, label: msg('輕微平滑') },
  { value: 0.3, label: msg('較平滑（好照射）') },
];

/** 等角度的 n 個射束（機架 0° 起）。 */
export function equispacedBeams(n: number): ScenarioBeam[] {
  return Array.from({ length: n }, (_, i) => {
    const g = Math.round(((360 * i) / n) * 10) / 10;
    return { name: `G${String(Math.round(g) % 360).padStart(3, '0')}`, gantry_deg: g % 360, collimator_deg: 0, couch_deg: 0 };
  });
}

export interface Candidate {
  readonly candidate_id: string;
  readonly kind: string;
  readonly deliverable: boolean;
  readonly feasible: boolean;
  readonly evaluation: readonly GoalResult[];
  readonly summary: Readonly<Record<string, number>>;
  readonly violated: readonly { goal_id: string; label: string; value: number | null; margin: number | null; sigma_gy?: number | null; noise_limited?: boolean }[];
  readonly conflicts: readonly { goal_id: string; with: readonly { goal_id: string; cos: number }[] }[];
  readonly overlaps: readonly { low_goal: string; high_goal: string; overlap_cc: number; low_gy: number; high_gy: number }[];
  readonly beams: readonly { name: string; gantry_deg: number; beamlets?: number; max_mu?: number; mu?: number; segments?: number }[];
  readonly dose_max_gy: number;
  readonly engine?: string;
  readonly total_mu?: number;
  readonly checks?: readonly { check: string; ok: boolean; detail: number | null; limit?: number }[];
  readonly mc_vs_cccs?: { median: number | null; p5: number | null; p95: number | null };
  readonly normalization?: { applied: boolean; factor?: number; reason?: string };
  readonly noise_limited_only?: boolean;
  /** target 的 D50 跟處方差太多：劑量的規模不對（條件的單位或數值打錯），不推薦載入。 */
  readonly dose_scale?: { readonly structure_id: string; readonly name: string; readonly d50_gy: number; readonly rx_gy: number };
  readonly robustness?: {
    readonly shift_mm: number;
    /** IMPT：射程誤差 ±%、穩健最佳化的方式、情境數、全部硬限制都達成的情境比例。 */
    readonly range_pct?: number;
    readonly mode?: string | null;
    readonly n_scenarios?: number;
    readonly pass_rate?: number;
    readonly goals: readonly { goal_id: string; nominal: number | null; worst: number | null; worst_status: string; worst_margin: number | null; shift_mm: number[] | null; range_pct?: number; scenario?: string | null; pass_rate?: number }[];
  };
  readonly label?: string;
  readonly anchor_id?: string;
  readonly weights?: Readonly<Record<string, number>>;
  readonly electron?: {
    readonly isodose: number;
    readonly beams: readonly {
      readonly name: string; readonly gantry_deg: number; readonly auto_gantry: boolean; readonly energy_mev: number; readonly energy_auto: boolean;
      readonly target_depth_mm: number; readonly r90_mm: Readonly<Record<string, number>>; readonly applicator: string; readonly cutout_area_cm2: number;
      readonly margin_mm: number; readonly ssd_mm: number; readonly mu: number;
    }[];
    readonly notes: readonly string[];
  };
  readonly impt?: ImptSummary;
  readonly conformal?: {
    readonly margin_mm: number;
    readonly field_in_field: readonly { level: number; hot_voxels: number; subfields: number }[];
    readonly units: readonly { beam: number; kind: 'open' | 'fif' | 'arc'; mu: number; start_deg?: number; stop_deg?: number }[];
  };
}

export interface ImptSummary {
  readonly robust: boolean;
  readonly mode: string | null;
  readonly mc_vs_pencil: { median?: number; p5?: number; p95?: number };
  readonly mc_histories: number;
  readonly mc_final?: { histories: number; uncertainty_pct: number | null; goal_pct: number; max_histories: number; capped: boolean };
  readonly min_mu: { min_mu: number; dropped: number; raised: number };
  readonly layer_reduction?: { layers_before: readonly number[]; layers_after: readonly number[]; removed: readonly number[] } | null;
  readonly spot_mu: readonly [number, number];
  readonly beams: readonly {
    readonly name: string; readonly gantry_deg: number; readonly couch_deg: number; readonly layers: number; readonly spots: number; readonly mu: number;
    readonly energy_mev: readonly [number, number]; readonly range_shifter: string; readonly time_s: number;
  }[];
  readonly plan_check: { summary: Readonly<Record<string, number>>; fails: readonly string[] };
  readonly letd: boolean;
}

/** IMPT 建議計畫的摘要：每個射束的層數、spot、MU、能量、range shifter；最小 MU；Monte Carlo 比鉛筆束；計畫檢查。 */
export function imptLines(c: Candidate): string[] {
  const m = c.impt;
  if (!m) return [];
  const out: string[] = [];
  for (const b of m.beams) {
    out.push(t('{name}：機架 {g}°、{layers} 層、{spots} 個 spot、{mu} MU、{e0}–{e1} MeV{rs}、照射約 {s} s', {
      name: b.name, g: b.gantry_deg, layers: b.layers, spots: b.spots, mu: b.mu.toFixed(1), e0: b.energy_mev[0].toFixed(1), e1: b.energy_mev[1].toFixed(1),
      rs: b.range_shifter ? t('、range shifter {id}', { id: b.range_shifter }) : '', s: b.time_s.toFixed(0),
    }));
  }
  out.push(t('每個 spot {lo}–{hi} MU（機器最小 {min} MU：拿掉 {d} 個、拉高 {r} 個）', { lo: m.spot_mu[0].toFixed(3), hi: m.spot_mu[1].toFixed(2), min: m.min_mu.min_mu, d: m.min_mu.dropped, r: m.min_mu.raised }));
  const lr = m.layer_reduction;
  if (lr) {
    const sum = (v: readonly number[]): number => v.reduce((a, b) => a + b, 0);
    out.push(t('減少能量層：{a} → {b} 層', { a: sum(lr.layers_before), b: sum(lr.layers_after) }));
  }
  const med = m.mc_vs_pencil.median;
  if (med !== undefined) {
    const pct = (v: number): string => `${v >= 1 ? '+' : '−'}${(Math.abs(v - 1) * 100).toFixed(1)}%`;
    out.push(t('劑量用質子 Monte Carlo（{n} 個質子、Gy(RBE)，RBE 1.1）判定；target 裡 MC 比解析鉛筆束 {med}（5–95%：{p5} … {p95}），這個差已經在最佳化裡修正', { n: (m.mc_histories / 1e6).toFixed(1) + 'M', med: pct(med), p5: pct(m.mc_vs_pencil.p5 ?? med), p95: pct(m.mc_vs_pencil.p95 ?? med) }));
  }
  const mf = m.mc_final;
  if (mf && mf.uncertainty_pct !== null) {
    out.push(t('最後一次 Monte Carlo：{n} 個質子、target 裡每個體素的統計不確定度（1σ）中位數 {u}%（目標 {g}%）', { n: (mf.histories / 1e6).toFixed(1) + 'M', u: mf.uncertainty_pct.toFixed(2), g: mf.goal_pct }) + (mf.capped ? t('（到了上限 {max}）', { max: (mf.max_histories / 1e6).toFixed(0) + 'M' }) : ''));
  }
  const pc = m.plan_check.summary;
  out.push(m.plan_check.fails.length ? t('計畫檢查：{n} 項沒過（{what}）', { n: m.plan_check.fails.length, what: joinClauses(m.plan_check.fails) }) : t('計畫檢查：{ok} 項通過、{warn} 項警告', { ok: pc.ok ?? 0, warn: pc.warn ?? 0 }));
  return out;
}

const CHECK_LABEL: Readonly<Record<string, string>> = {
  leaf_mm_per_deg: msg('每度的葉片移動 mm'),
  mu_per_deg: msg('每度 MU'),
  delivery_time_s: msg('估計照射時間 s'),
  min_mu: msg('每個開口的最小 MU'),
  min_gap: msg('開著的葉片最小間隙'),
  leaf_travel: msg('葉片行程'),
  leaf_speed_mm_s: msg('葉片最快 mm/s'),
  control_points: msg('每個射束的控制點數'),
  segments: msg('每個射束的開口數'),
};

/** 可照射性檢查：「每個開口的最小 MU 2.5 ✓」這類一行一條。 */
export function checkLines(c: Candidate): { text: string; ok: boolean }[] {
  return (c.checks ?? []).map((x) => ({ text: `${t(CHECK_LABEL[x.check] ?? x.check)} ${x.detail ?? '–'}${x.limit !== undefined ? ` / ${x.limit}` : ''}`, ok: x.ok }));
}

/** 劑量的規模不對（target 的 D50 跟處方差太多）的警告；沒有 → null。 */
export function doseScaleLine(c: Candidate): string | null {
  const s = c.dose_scale;
  return s ? t('{name} 的 D50 {d50} Gy，處方 {rx} Gy：劑量的規模不對，先檢查條件的單位與數值', { name: s.name || s.structure_id, d50: s.d50_gy, rx: s.rx_gy }) : null;
}

/** 建議計畫的摘要：總 MU、開口數、Monte Carlo 跟 CCCS 在 target 的差、正規化。 */
export function deliverableLines(c: Candidate): string[] {
  if (!c.deliverable) return [];
  const out: string[] = [];
  const segs = c.beams.reduce((n, b) => n + (b.segments ?? 0), 0);
  if (c.kind === 'electron' && c.electron) {
    for (const b of c.electron.beams) {
      const r90 = b.r90_mm[String(b.energy_mev)] ?? 0;
      out.push(t('{name}：{e} MeV（{how}：target 最深處水等效 {d} mm、R90 {r} mm）、機架 {g}°{ga}、施源器 {app}、cutout {a} cm²（邊距 {m} mm）、SSD {ssd} cm、{mu} MU', {
        name: b.name, e: b.energy_mev, how: b.energy_auto ? t('自動') : t('指定'), d: b.target_depth_mm.toFixed(0), r: r90.toFixed(0), g: b.gantry_deg,
        ga: b.auto_gantry ? t('（自動）') : '', app: b.applicator, a: b.cutout_area_cm2.toFixed(1), m: b.margin_mm, ssd: b.ssd_mm / 10, mu: b.mu.toFixed(0),
      }));
    }
    out.push(t('MU 讓最大劑量 ＝ 處方 ÷ {p}%（處方到 {p}% 等劑量線）；劑量用 Monte Carlo 算', { p: Math.round(c.electron.isodose * 100) }));
    return [...out, ...c.electron.notes];
  }
  if (c.kind === 'impt') return imptLines(c);
  if (c.kind === 'vmat') out.push(t('{n} 條弧、{cps} 個控制點、每次 {mu} MU', { n: c.beams.length, cps: segs + c.beams.length, mu: (c.total_mu ?? 0).toFixed(0) }));
  else if (c.kind === 'dca') {
    const sectors = (c.conformal?.units ?? []).length;
    out.push(sectors > c.beams.length ? t('{n} 條順形弧、{cps} 個控制點、每次 {mu} MU（{k} 段各自的 MU）', { n: c.beams.length, cps: segs + c.beams.length, mu: (c.total_mu ?? 0).toFixed(0), k: sectors }) : t('{n} 條順形弧、{cps} 個控制點、每次 {mu} MU（每度 MU 固定）', { n: c.beams.length, cps: segs + c.beams.length, mu: (c.total_mu ?? 0).toFixed(0) }));
  }
  else if (c.kind === '3dcrt') {
    const fif = (c.conformal?.units ?? []).filter((u) => u.kind === 'fif' && u.mu > 0).length;
    out.push(t('3D 順形：{n} 個射束、{segs} 個開口（{fif} 個 field-in-field 子野）、每次 {mu} MU', { n: c.beams.length, segs, fif, mu: (c.total_mu ?? 0).toFixed(0) }));
  } else if (c.kind === 'sliding_window') out.push(t('sliding window：{n} 個射束、{cps} 個控制點、每次 {mu} MU', { n: c.beams.length, cps: segs + c.beams.length, mu: (c.total_mu ?? 0).toFixed(0) }));
  else out.push(t('{n} 個射束、{segs} 個開口、每次 {mu} MU', { n: c.beams.length, segs, mu: (c.total_mu ?? 0).toFixed(0) }));
  const m = c.mc_vs_cccs;
  if (c.engine === 'gpu' && m && m.median !== null) {
    const pct = (v: number): string => `${v >= 1 ? '+' : '−'}${(Math.abs(v - 1) * 100).toFixed(1)}%`;
    out.push(t('劑量用 Monte Carlo 判定；同一組開口在 target 裡 MC 比 CCCS {med}（5–95%：{p5} … {p95}），這個差已經在最佳化裡修正', { med: pct(m.median), p5: pct(m.p5 ?? m.median), p95: pct(m.p95 ?? m.median) }));
  } else if (c.engine && c.engine !== 'gpu') {
    out.push(t('沒有 Monte Carlo：劑量用 CCCS 算'));
  }
  const nz = c.normalization;
  if (nz?.applied) out.push(t('MU 一起乘 {f}，讓最高處方 target 的覆蓋剛好達成', { f: (nz.factor ?? 1).toFixed(3) }));
  else if (nz?.reason) out.push(t('沒有正規化：{why}', { why: nz.reason }));
  return out;
}

export interface Anchor {
  readonly anchor_id: string;
  readonly label: string;
  readonly axis: string | null;
  readonly feasible: boolean;
  readonly evaluation: readonly GoalResult[];
  readonly summary: Readonly<Record<string, number>>;
}

export interface NavigateResult {
  readonly weights: Readonly<Record<string, number>>;
  readonly evaluation: readonly GoalResult[];
  readonly summary: Readonly<Record<string, number>>;
  readonly dose_max_gy: number;
}

/** 比較表的一欄：一個建議計畫（Monte Carlo）或導航點（CCCS 理想通量）。 */
export interface CompareColumn {
  readonly key: string;
  readonly title: string;
  readonly evaluation: readonly GoalResult[];
}

/** 比較表：每條條件一列、每個欄位一格（值、狀態）；條件照目標組的順序（硬限制在前）。 */
export function compareRows(goals: readonly Goal[], cols: readonly CompareColumn[]): { goal: Goal; cells: (GoalResult | undefined)[] }[] {
  const ordered = [...goals.filter((g) => g.role === 'constraint'), ...goals.filter((g) => g.role !== 'constraint')];
  return ordered.map((goal) => ({ goal, cells: cols.map((c) => c.evaluation.find((r) => r.goal_id === goal.goal_id)) }));
}

/** 同一條條件，哪一欄最好（≤ 的取最小、≥ 的取最大）；只有一欄或都沒值 → -1。 */
export function bestColumn(goal: Goal, cells: readonly (GoalResult | undefined)[]): number {
  let best = -1;
  cells.forEach((r, i) => {
    if (!r || r.value === null) return;
    const cur = best >= 0 ? cells[best]!.value! : null;
    if (cur === null || (goal.op === '<=' ? r.value < cur : r.value > cur)) best = i;
  });
  return cells.filter((r) => r && r.value !== null).length > 1 ? best : -1;
}

export interface PlanningJob {
  readonly job_id: string;
  readonly status: string;
  readonly phase: string;
  readonly percent: number;
  readonly error: string | null;
  readonly requested_at: string;
  readonly progress: string;
  readonly summary: { readonly name?: string; readonly beams?: readonly ScenarioBeam[]; readonly calc_grid?: { spacing_mm: number[] }; readonly beam_model?: { name: string; demo: boolean }; readonly density_overrides?: readonly DensityOverrideApplied[] };
  readonly goalset: GoalSet;
  readonly loaded: Readonly<Record<string, string>>;
  readonly planning: {
    readonly candidates: readonly Candidate[];
    readonly anchors?: readonly Anchor[];
    readonly notes: readonly string[];
    readonly timings: Readonly<Record<string, number>>;
  } | null;
}

export function jobActive(j: PlanningJob): boolean {
  return j.status === 'queued' || j.status === 'running';
}

export function jobStatusLine(j: PlanningJob): string {
  if (j.status === 'failed') return j.error === 'cancelled' ? t('已取消') : t('失敗：{msg}', { msg: j.error ?? '' });
  if (j.status === 'done') {
    const s = j.planning?.timings['total'];
    return s !== undefined ? t('完成（{s} 秒）', { s: s.toFixed(0) }) : t('完成');
  }
  if (j.status === 'queued') return t('排隊中');
  return t('計算中 {p}% {what}', { p: j.percent, what: j.progress });
}

/** 某個 goal_id 在這個工作的條件組裡的文字（結構 ＋ 條件）；正常組織項等不是條件的用固定字。 */
export function goalLabel(j: PlanningJob, goalId: string): string {
  const g = j.goalset.goals.find((x) => x.goal_id === goalId);
  if (g) return `${g.structure} ${goalText(g)}`;
  if (goalId === 'nto') return t('正常組織項');
  return goalId;
}

const AXIS_NAME = [msg('左右'), msg('前後'), msg('頭腳')];

/** 擺位誤差的模擬：「±3 mm：最差情況 2 條硬限制沒達成」＋ 每條沒達成的（最差的值、哪個方向）。 */
export function robustnessLines(j: PlanningJob, c: Candidate): { text: string; bad: boolean }[] {
  const r = c.robustness;
  if (!r) return [];
  const goals = new Map(j.goalset.goals.map((g) => [g.goal_id, g]));
  const fails = r.goals.filter((x) => x.worst_status === 'fail');
  const failC = fails.filter((x) => goals.get(x.goal_id)?.role === 'constraint');
  const out = r.range_pct !== undefined
    ? [{ text: t('誤差情境（擺位 ±{mm} mm、射程 ±{pct}%，{n} 個）：全部硬限制都達成的情境 {rate}%；最差情況 {c} 條硬限制、{o} 條目標沒達成', { mm: r.shift_mm, pct: r.range_pct, n: r.n_scenarios ?? 0, rate: Math.round((r.pass_rate ?? 0) * 100), c: failC.length, o: fails.length - failC.length }), bad: failC.length > 0 }]
    : [{ text: t('擺位誤差 ±{mm} mm（六個方向）：最差情況 {c} 條硬限制、{o} 條目標沒達成', { mm: r.shift_mm, c: failC.length, o: fails.length - failC.length }), bad: failC.length > 0 }];
  for (const x of fails) {
    const g = goals.get(x.goal_id);
    if (!g || x.worst === null) continue;
    const axis = (x.shift_mm ?? []).findIndex((v) => v !== 0);
    const parts = axis >= 0 ? [`${t(AXIS_NAME[axis]!)} ${x.shift_mm![axis]! > 0 ? '+' : '−'}${Math.abs(x.shift_mm![axis]!)} mm`] : [];
    if (x.range_pct) parts.push(`SPR ${x.range_pct > 0 ? '+' : '−'}${Math.abs(x.range_pct)}%`);
    const dir = parts.join(' · ');
    out.push({ text: t('{goal}：{nominal} → 最差 {worst}（{dir}）', { goal: `${g.structure} ${goalText(g)}`, nominal: valueText(g, { goal_id: g.goal_id, value: x.nominal, status: 'pass', margin: null, reason: null }), worst: valueText(g, { goal_id: g.goal_id, value: x.worst, status: 'fail', margin: null, reason: null }), dir }), bad: g.role === 'constraint' });
  }
  return out;
}

/** 做不到的報告：每條沒達成的硬限制一行（差多少、跟誰衝突），幾何重疊另外一行。 */
export function feasibilityLines(j: PlanningJob, c: Candidate): string[] {
  const out: string[] = [];
  for (const o of c.overlaps) {
    out.push(t('{a} 與 {b} 重疊 {cc} cc：兩條在重疊的地方不能同時成立', { a: goalLabel(j, o.low_goal), b: goalLabel(j, o.high_goal), cc: o.overlap_cc.toFixed(1) }));
  }
  for (const v of c.violated) {
    const g = j.goalset.goals.find((x) => x.goal_id === v.goal_id);
    const conf = c.conflicts.find((x) => x.goal_id === v.goal_id);
    const rivals = (conf?.with ?? []).map((r) => goalLabel(j, r.goal_id));
    const margin = g && v.margin !== null ? marginText(g, { goal_id: v.goal_id, value: v.value, status: 'fail', margin: v.margin, reason: null }) : '';
    if (v.noise_limited && v.sigma_gy) {
      out.push(t('{goal} 差 {margin}，在 Monte Carlo 的統計不確定度以內（2σ ＝ {s} Gy）：還不能說做不到，多算一些歷史數再看', { goal: goalLabel(j, v.goal_id), margin, s: (2 * v.sigma_gy).toFixed(2) }));
      continue;
    }
    out.push(rivals.length ? t('{goal} 沒達成（{margin}），跟這些條件互相拉扯：{rivals}', { goal: goalLabel(j, v.goal_id), margin, rivals: joinList(rivals) }) : t('{goal} 沒達成（{margin}）', { goal: goalLabel(j, v.goal_id), margin }));
  }
  return out;
}

// ── 報告（CSV）───────────────────────────────────────────────────────────────

function csvCell(v: string | number | null | undefined): string {
  if (v === null || v === undefined) return '';
  const s = typeof v === 'number' ? (Number.isFinite(v) ? String(Number(v.toFixed(4))) : '') : v;
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
}

function csvLine(cells: readonly (string | number | null | undefined)[]): string {
  return cells.map(csvCell).join(',');
}

/**
 * 條件與建議計畫的報告：TPS 讀不了最佳化的條件，使用者照這份在臨床 TPS 重建條件、比對數值。
 * 四段：說明、處方、條件 × 每個欄（值、狀態、差距）、每個建議計畫的射束與 MU。
 */
export function reportCsv(job: PlanningJob, cols: readonly CompareColumn[], exportedAt: string): string {
  const set = job.goalset;
  const lines: string[] = [];
  lines.push(csvLine([t('RT-Gaia 逆向計畫報告（實驗用，不可用於治療）')]));
  lines.push(csvLine([t('匯出時間'), exportedAt]));
  lines.push(csvLine([t('工作'), job.job_id, job.summary.name ?? '']));
  if (job.summary.beam_model) lines.push(csvLine([t('射束模型'), job.summary.beam_model.name, job.summary.beam_model.demo ? t('demo，不代表任何真實機器') : '']));
  lines.push('');
  lines.push(csvLine([t('處方'), t('劑量 Gy'), t('來源')]));
  for (const p of set.prescription) lines.push(csvLine([p.name, p.dose_gy, p.source]));
  lines.push(csvLine([t('分次'), set.fractions]));
  lines.push('');
  lines.push(csvLine([t('結構'), t('條件'), t('種類'), t('優先序'), t('權重'), t('來源'), ...cols.flatMap((c) => [`${c.title} ${t('值')}`, `${c.title} ${t('狀態')}`, `${c.title} ${t('差距')}`])]));
  for (const { goal, cells } of compareRows(set.goals, cols)) {
    const objective = goal.role === 'objective';
    lines.push(csvLine([goal.structure, goalText(goal), roleText(goal.role), objective ? goal.priority : null, objective ? goal.weight : null, goal.source ?? '', ...cells.flatMap((r) => [r?.value ?? null, statusText(r), r?.margin ?? null])]));
  }
  const plans = (job.planning?.candidates ?? []).filter((c) => c.deliverable);
  if (plans.length) {
    lines.push('');
    lines.push(csvLine([t('建議計畫'), t('射束'), t('機架角'), t('開口數'), 'MU', t('總 MU'), t('正規化')]));
    for (const c of plans) {
      const name = c.label ? `${c.candidate_id} ${c.label}` : c.candidate_id;
      const norm = c.normalization?.applied ? `×${c.normalization.factor ?? ''}` : '';
      c.beams.forEach((b, i) => lines.push(csvLine([i === 0 ? name : '', b.name, b.gantry_deg, b.segments ?? null, b.mu ?? null, i === 0 ? (c.total_mu ?? null) : null, i === 0 ? norm : ''])));
    }
  }
  return lines.join('\r\n') + '\r\n';
}

// ── 報告（可列印、存成 PDF）────────────────────────────────────────────────────

function esc(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

const REPORT_CSS = `body{font:12px/1.4 system-ui,sans-serif;color:#111;margin:16mm}h1{font-size:18px;margin:0 0 4px}h2{font-size:14px;margin:18px 0 6px}
.warn{border:1px solid #b00;color:#b00;padding:6px 8px;margin:8px 0}table{border-collapse:collapse;width:100%;margin:4px 0}
th,td{border:1px solid #999;padding:2px 4px;text-align:left;vertical-align:top}td.pass{color:#060}td.fail{color:#b00;font-weight:600}
.muted{color:#555}ul{margin:2px 0 8px 16px;padding:0}@page{size:A4;margin:12mm}`;

/**
 * 條件與建議計畫的報告（HTML，給瀏覽器列印或存成 PDF）：說明、處方、條件 × 每個欄、每個建議計畫的摘要（射束、MU、
 * 可照射性檢查、正規化、做不到的原因、擺位誤差）。TPS 讀不了最佳化的條件，照這份在臨床 TPS 重建、比對。
 */
export function reportHtml(job: PlanningJob, cols: readonly CompareColumn[], exportedAt: string): string {
  const set = job.goalset;
  const h: string[] = [];
  const title = t('RT-Gaia 逆向計畫報告（實驗用，不可用於治療）');
  h.push(`<!doctype html><html><head><meta charset="utf-8"><title>${esc(title)}</title><style>${REPORT_CSS}</style></head><body>`);
  h.push(`<h1>${esc(title)}</h1>`);
  h.push(`<p class="warn">${esc(t('建議計畫只供參考與挑選：未核可、不可用於治療。要在臨床 TPS 匯入、重新計算、修改並照一般流程核可。'))}</p>`);
  const meta = [
    [t('匯出時間'), exportedAt],
    [t('工作'), `${job.job_id}${job.summary.name ? ` · ${job.summary.name}` : ''}`],
    ...(job.summary.beam_model ? [[t('射束模型'), `${job.summary.beam_model.name}${job.summary.beam_model.demo ? ` · ${t('demo，不代表任何真實機器')}` : ''}`]] : []),
    ...overrideNotes({ density_overrides: job.summary.density_overrides ?? [] }).map((line) => [t('密度覆寫'), line]),
    [t('分次'), String(set.fractions ?? '–')],
  ];
  h.push(`<table>${meta.map(([k, v]) => `<tr><th>${esc(k!)}</th><td>${esc(v!)}</td></tr>`).join('')}</table>`);
  h.push(`<h2>${esc(t('處方'))}</h2><table><tr><th>${esc(t('結構'))}</th><th>${esc(t('劑量 Gy'))}</th></tr>`);
  for (const p of set.prescription) h.push(`<tr><td>${esc(p.name)}</td><td>${p.dose_gy ?? '–'}</td></tr>`);
  h.push('</table>');
  h.push(`<h2>${esc(t('條件'))}</h2><table><tr><th>${esc(t('結構'))}</th><th>${esc(t('條件'))}</th><th>${esc(t('種類'))}</th>`);
  h.push(cols.map((c) => `<th>${esc(c.title)}</th>`).join('') + '</tr>');
  for (const { goal, cells } of compareRows(set.goals, cols)) {
    const kind = goal.role === 'objective' ? `${roleText(goal.role)} P${goal.priority}` : roleText(goal.role);
    h.push(`<tr><td>${esc(goal.structure)}</td><td>${esc(goalText(goal))}</td><td>${esc(kind)}</td>`);
    h.push(cells.map((r) => `<td class="${r?.status ?? ''}">${esc(valueText(goal, r))}${r && r.margin !== null ? ` <span class="muted">(${esc(marginText(goal, r))})</span>` : ''}</td>`).join('') + '</tr>');
  }
  h.push('</table>');
  for (const c of (job.planning?.candidates ?? []).filter((x) => x.deliverable)) {
    h.push(`<h2>${esc(c.label ? `${c.candidate_id} ${c.label}` : c.candidate_id)}</h2><ul>`);
    const lines = [...deliverableLines(c), ...checkLines(c).map((x) => `${x.ok ? '✓' : '✗'} ${x.text}`), ...feasibilityLines(job, c), ...robustnessLines(job, c).map((x) => x.text)];
    h.push(lines.map((l) => `<li>${esc(l)}</li>`).join('') + '</ul>');
    h.push(`<table><tr><th>${esc(t('射束'))}</th><th>${esc(t('機架角'))}</th><th>${esc(t('開口數'))}</th><th>MU</th></tr>`);
    h.push(c.beams.map((b) => `<tr><td>${esc(b.name)}</td><td>${b.gantry_deg.toFixed(1)}</td><td>${b.segments ?? '–'}</td><td>${b.mu ?? '–'}</td></tr>`).join('') + '</table>');
  }
  const notes = job.planning?.notes ?? [];
  if (notes.length) h.push(`<h2>${esc(t('附註'))}</h2><ul>${notes.map((n) => `<li>${esc(n)}</li>`).join('')}</ul>`);
  h.push('</body></html>');
  return h.join('');
}
