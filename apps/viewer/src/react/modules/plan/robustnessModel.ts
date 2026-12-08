/**
 * 穩健性評估（計畫面板）的純邏輯 —— 零 React、零 fetch。後端 `routes_robustness.py`、`rtgaia_core/robustness.py`。
 *
 * 報告方式照 ESTRO-EPTN 共識：靶區用標稱劑量的指標、穩健性用情境通過率；串聯型器官用最差情境；
 * 逐體素最小（CTV 覆蓋）與最大（熱點、串聯器官）另外列。
 */

import { joinClauses, joinList, msg, t } from '../../../core/i18n';
import type { PlotBox } from '../dvh/model';
import type { DosecalcJob } from './dosecalcModel';

export type ScenarioSet = 'eptn21' | 'axes';

export interface RobustnessSettings {
  readonly setupMm: number;
  readonly rangePct: number;
  readonly scenarios: ScenarioSet;
  readonly diagonals: boolean;
  /** 情境的歷史數 ＝ 標稱的幾分之一（1 ＝ 一樣多）。 */
  readonly historyFraction: number;
}

export const DEFAULT_SETTINGS: RobustnessSettings = { setupMm: 3, rangePct: 3.5, scenarios: 'eptn21', diagonals: false, historyFraction: 0.25 };

export const SCENARIO_SETS: readonly { value: ScenarioSet; label: string; title: string }[] = [
  { value: 'eptn21', label: msg('擺位 × 射程同時（7 × 3）'), title: msg('不動 ＋ 六個軸向的擺位誤差，各配上射程不變、＋、−（質子）：靜態靶區的兩種系統誤差一起考慮（EPTN）') },
  { value: 'axes', label: msg('各自（標稱 ＋ 6 ＋ 2）'), title: msg('六個軸向的擺位誤差與兩個射程誤差分開算，不組合') },
];

export const HISTORY_FRACTIONS: readonly { value: number; label: string }[] = [
  { value: 0.25, label: msg('情境統計量：標稱的 1/4') },
  { value: 0.5, label: msg('情境統計量：標稱的 1/2') },
  { value: 1, label: msg('情境統計量：跟標稱一樣') },
];

/** 會算幾個情境（含標稱；跟後端 `rtgaia_dosecalc.robustness.scenarios` 一樣）。光子沒有射程情境。 */
export function scenarioCount(s: RobustnessSettings, proton: boolean): number {
  const setups = s.setupMm > 0 ? (s.diagonals ? 14 : 6) : 0;
  const ranges = proton && s.rangePct > 0 ? 2 : 0;
  if (s.scenarios === 'axes') return 1 + setups + ranges;
  return (1 + setups) * (1 + ranges);
}

/** 送算的 `robustness`。 */
export function robustnessBody(s: RobustnessSettings, proton: boolean, nominalHistories: number | null): Record<string, unknown> {
  const out: Record<string, unknown> = { setup_mm: s.setupMm, scenarios: s.scenarios, diagonals: s.diagonals };
  if (proton) out['range_pct'] = s.rangePct;
  if (nominalHistories && s.historyFraction < 1) out['histories_per_scenario'] = Math.max(1000, Math.round(nominalHistories * s.historyFraction));
  else if (nominalHistories) out['histories_per_scenario'] = nominalHistories;
  return out;
}

/** 設定合不合理（送出前擋；後端還會再檢查）。 */
export function settingsProblem(s: RobustnessSettings, proton: boolean): string | null {
  if (!(s.setupMm >= 0 && s.setupMm <= 20)) return t('擺位誤差要在 0–20 mm');
  if (proton && !(s.rangePct >= 0 && s.rangePct <= 10)) return t('射程不確定度要在 0–10%');
  if (scenarioCount(s, proton) < 2) return t('沒有任何誤差情境（擺位與射程都是 0）');
  return null;
}

export interface RobustnessSpec {
  readonly setup_mm: number;
  readonly range_pct: number;
  readonly scenarios: ScenarioSet | readonly unknown[];
  readonly diagonals: boolean;
  readonly histories_per_scenario: number | null;
  readonly count: number;
}

export interface GoalResult {
  readonly value: number | null;
  readonly status: 'pass' | 'fail' | 'unknown' | null;
  readonly margin: number | null;
  /** 這個值的 Monte Carlo 統計不確定度（1σ，Gy）。 */
  readonly sigma_gy?: number | null;
  /** 逐體素最小／最大被雜訊拉開的期望偏差上限（Gy）。 */
  readonly bias_gy?: number | null;
  /** 沒達成、但差距在雜訊以內。 */
  readonly noise_limited?: boolean;
}

/** 引擎的雜訊摘要（高劑量區的中位數）。 */
export interface RobustNoise {
  readonly scenarios: number;
  readonly extreme_factor: number;
  readonly nominal_rel_50?: number | null;
  readonly difference_rel_50?: number;
  readonly voxel_bias_rel_50?: number;
  readonly voxel_bias_gy_50?: number;
  readonly spread_gy_50?: number;
  readonly spread_noise_fraction_50?: number;
  readonly correlated_gain_50?: number | null;
}

export interface RobustGoal {
  readonly goal_id: string;
  readonly label: string;
  readonly structure: string;
  readonly unit: string;
  readonly role: 'constraint' | 'objective';
  readonly kind: 'target' | 'serial' | 'oar';
  readonly report_on: 'nominal' | 'worst';
  readonly nominal: GoalResult | null;
  readonly worst: (GoalResult & { readonly scenario: number }) | null;
  readonly voxel_wise: GoalResult & { readonly dose: 'min' | 'max' };
  readonly passed: number;
  readonly evaluated: number;
  readonly rate: number | null;
}

export interface RobustScenario {
  readonly index: number;
  readonly label: string;
  readonly setup_mm: readonly number[];
  readonly range_pct: number;
  readonly histories: number | null;
  readonly uncertainty_rel_50: number | null;
  readonly pass: boolean | null;
  readonly failed: readonly string[];
}

export interface RobustMetric {
  readonly metric: 'd98' | 'd95' | 'd50' | 'd2' | 'dmean' | 'dnear_max';
  readonly nominal: number | null;
  readonly worst: number | null;
  readonly worst_scenario: number | null;
  readonly spread: number | null;
  readonly voxel_wise: number | null;
  readonly voxel_dose: 'min' | 'max';
}

export interface RobustTableRow {
  readonly structure_id: string;
  readonly name: string;
  readonly kind: 'target' | 'serial' | 'oar';
  readonly report_on: 'nominal' | 'worst';
  readonly metrics: readonly RobustMetric[];
  readonly pass_rate: { readonly passed: number; readonly evaluated: number; readonly rate: number | null } | null;
}

export interface RobustBand {
  readonly structure_id: string;
  readonly name: string;
  readonly color_rgb: readonly [number, number, number] | null;
  readonly nominal: readonly number[];
  readonly min: readonly number[];
  readonly max: readonly number[];
  readonly worst: readonly number[] | null;
}

export interface RobustnessReport {
  readonly generated_at: string;
  readonly goals_source: string;
  readonly scenarios: readonly RobustScenario[];
  readonly goals: readonly RobustGoal[];
  readonly pass_rate: { readonly passed: number; readonly evaluated: number; readonly rate: number | null };
  readonly worst_scenario: { readonly index: number; readonly label: string; readonly reason: string; readonly structure: string | null; readonly value_gy: number | null } | null;
  readonly table: readonly RobustTableRow[];
  readonly dvh: { readonly edges_gy: readonly number[]; readonly structures: readonly RobustBand[] };
  readonly spec?: RobustnessSpec;
  readonly histories_per_scenario?: number | null;
  readonly correlated_sampling?: boolean;
  readonly noise?: RobustNoise | null;
}

/** 這份計畫、有算穩健性情境的工作（新的在前）。 */
export function robustnessJobs(jobs: readonly DosecalcJob[], planSop: string | undefined): DosecalcJob[] {
  return jobs.filter((j) => j.summary.plan_sop_uid === planSop && (j.summary as { robustness?: unknown }).robustness).sort((a, b) => b.requested_at.localeCompare(a.requested_at));
}

export function specOf(j: DosecalcJob): RobustnessSpec | null {
  return ((j.summary as { robustness?: RobustnessSpec }).robustness ?? null);
}

/** 「21 個情境：擺位 ±3 mm、射程 ±3.5%」。 */
export function specText(s: RobustnessSpec): string {
  const parts = [t('擺位 ±{mm} mm', { mm: s.setup_mm })];
  if (s.range_pct > 0) parts.push(t('射程 ±{pct}%', { pct: s.range_pct }));
  if (s.diagonals) parts.push(t('含對角'));
  return t('{n} 個情境：{what}', { n: s.count, what: joinList(parts) });
}

export function pct(rate: number | null | undefined): string {
  return rate === null || rate === undefined || !Number.isFinite(rate) ? '–' : `${Math.round(rate * 1000) / 10}%`;
}

/** 「通過 18／21 個情境（85.7%）」。 */
export function passRateText(p: { passed: number; evaluated: number; rate: number | null } | null | undefined): string {
  if (!p || p.evaluated === 0) return t('通過率：沒有可判定的條件');
  return t('通過 {passed}／{n} 個情境（{pct}）', { passed: p.passed, n: p.evaluated, pct: pct(p.rate) });
}

export const METRIC_LABEL: Record<RobustMetric['metric'], string> = { d98: 'D98', d95: 'D95', d50: 'D50', d2: 'D2', dmean: 'Dmean', dnear_max: 'D0.03cc' };

const KIND_LABEL: Record<RobustTableRow['kind'], string> = { target: msg('靶區'), serial: msg('串聯器官'), oar: msg('器官') };

export function kindLabel(kind: RobustTableRow['kind']): string {
  return t(KIND_LABEL[kind]);
}

/** 報告表的主值：串聯器官看最差情境、其他看標稱（EPTN）。 */
export function reportedValue(row: RobustTableRow, m: RobustMetric): number | null {
  return row.report_on === 'worst' ? m.worst : m.nominal;
}

export function gy(v: number | null | undefined, digits = 2): string {
  return v === null || v === undefined || !Number.isFinite(v) ? '–' : v.toFixed(digits);
}

const SOURCE_LABEL: Record<string, string> = { request: msg('請求帶的條件'), default: msg('預設條件（靶區 D98 ≥ 95%、D2 ≤ 107% 處方）') };

/** 條件從哪來：條件組名稱、預設、請求。 */
export function goalsSourceText(source: string): string {
  if (source.startsWith('goalset:')) return t('條件組「{name}」', { name: source.slice('goalset:'.length) });
  return SOURCE_LABEL[source] ? t(SOURCE_LABEL[source]) : source;
}

/** 最差情境的說明。 */
export function worstText(r: RobustnessReport): string {
  const w = r.worst_scenario;
  if (!w) return t('沒有最差情境（沒有靶區也沒有條件）');
  if (w.reason === 'target_d98') return t('最差情境：#{i} {label}（{name} D98 {v} Gy 最低）', { i: w.index, label: w.label, name: w.structure ?? '', v: gy(w.value_gy) });
  return t('最差情境：#{i} {label}（沒達成的條件最多）', { i: w.index, label: w.label });
}

/** DVH 帶：沿最大曲線往右、再沿最小曲線往回 —— 畫布上的多邊形頂點。 */
export function bandPolygon(edges: readonly number[], lo: readonly number[], hi: readonly number[], xMaxGy: number, box: PlotBox): [number, number][] {
  const n = Math.min(edges.length, lo.length, hi.length);
  const x = (gyv: number): number => box.left + (xMaxGy > 0 ? gyv / xMaxGy : 0) * box.width;
  const y = (v: number): number => box.top + (1 - v / 100) * box.height;
  const out: [number, number][] = [];
  for (let i = 0; i < n; i += 1) out.push([x(edges[i]!), y(hi[i]!)]);
  for (let i = n - 1; i >= 0; i -= 1) out.push([x(edges[i]!), y(lo[i]!)]);
  return out;
}

/** 質子標稱的統計量（質子引擎預設 4 百萬）；情境另外乘上比例。 */
export const PROTON_HISTORY_PRESETS: readonly { value: number; label: string }[] = [
  { value: 1_000_000, label: msg('快速（1 百萬個質子）') },
  { value: 4_000_000, label: msg('標準（4 百萬個質子）') },
  { value: 16_000_000, label: msg('精細（1.6 千萬個質子）') },
];

/** 光子的穩健性能用的引擎：能用、不是測試用、不是只給質子的。 */
export function photonEngines<E extends { readonly name: string; readonly ready: boolean; readonly test_only?: boolean; readonly protons_only?: boolean }>(engines: readonly E[]): E[] {
  return engines.filter((e) => e.ready && !e.protons_only && !e.test_only);
}

/** 情境劑量的統計不確定度（高劑量區中位數）的範圍文字；沒有就 null。 */
export function scenarioNoiseText(r: RobustnessReport): string | null {
  const u = r.scenarios.slice(1).map((s) => s.uncertainty_rel_50).filter((v): v is number => v !== null && Number.isFinite(v));
  if (u.length === 0) return null;
  const lo = Math.min(...u) * 100;
  const hi = Math.max(...u) * 100;
  const text = t('每個情境的統計不確定度（高劑量區中位數）{lo}–{hi}%', { lo: lo.toFixed(1), hi: hi.toFixed(1) });
  const n = r.noise;
  if (!n || n.voxel_bias_gy_50 === undefined) {
    return r.correlated_sampling ? `${text}${t('；情境劑量用同一串亂數對標稱做差（雜訊比單獨一份小）')}` : text;
  }
  const parts = [text];
  parts.push(t('逐體素最小／最大被雜訊拉開最多約 {b} Gy（{p}%）', { b: n.voxel_bias_gy_50.toFixed(2), p: ((n.voxel_bias_rel_50 ?? 0) * 100).toFixed(1) }));
  if (n.spread_noise_fraction_50 !== undefined) parts.push(t('最小與最大之間的差約 {f}% 是雜訊', { f: (n.spread_noise_fraction_50 * 100).toFixed(0) }));
  if (r.correlated_sampling && n.correlated_gain_50 !== null && n.correlated_gain_50 !== undefined) {
    parts.push(t('同一串亂數讓情境與標稱之差的雜訊剩 {g}%', { g: (n.correlated_gain_50 * 100).toFixed(0) }));
  }
  return joinClauses(parts);
}
