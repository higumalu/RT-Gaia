/**
 * 質子劑量驗算（計畫面板）的純邏輯 —— 零 React、零 fetch：送出的選項、LET 統計（EPTN）、重新計畫的觸發範本。
 * 後端 `routes_dosecalc.py`（送出）、`routes_dosecalc_review.py`（LET 統計、觸發評估）。
 */

import { msg, t } from '../../../core/i18n';

/** 質子的統計量：一個歷史 ＝ 一個入射質子（依各 spot 的質子數抽）。質子比光子慢得多，選項小得多。 */
export const PROTON_HISTORY_PRESETS: readonly { value: number; label: string }[] = [
  { value: 1_000_000, label: msg('快速（1 百萬個質子）') },
  { value: 4_000_000, label: msg('標準（4 百萬個質子）') },
  { value: 16_000_000, label: msg('精細（1 千 6 百萬個質子）') },
];

/** 質子的計算網格：Bragg 峰與遠端跌落很陡，比光子細；2 mm 雜訊大一點。 */
export const PROTON_CALC_SPACINGS: readonly { value: number; label: string }[] = [
  { value: 3, label: msg('計算網格 3 mm（建議）') },
  { value: 2, label: msg('計算網格 2 mm') },
  { value: 4, label: msg('計算網格 4 mm') },
];

export type DoseQuantity = 'to water' | 'to medium';

export const DOSE_QUANTITIES: readonly { value: DoseQuantity; label: string }[] = [
  { value: 'to water', label: msg('dose-to-water（臨床 TPS 的做法）') },
  { value: 'to medium', label: msg('dose-to-medium（介質中的劑量）') },
];

export const RBE_CHOICES: readonly { value: number; label: string }[] = [
  { value: 1.1, label: msg('Gy(RBE)：固定 RBE 1.1') },
  { value: 1.0, label: msg('物理劑量（Gy，不乘 RBE）') },
];

/** 計畫是質子 PBS（RT Ion Plan）。 */
export function isProtonPlan(plan: { readonly technique?: string }): boolean {
  return plan.technique === 'proton_pbs';
}

export interface ProtonForm {
  readonly planSop: string;
  readonly grid: 'tps' | 'ct';
  readonly histories: number;
  readonly spacing: number;
  readonly doseQuantity: DoseQuantity;
  readonly rbe: number;
  readonly useOverrides: boolean;
  readonly imageId: string;
  readonly deformable: boolean;
  /** 形變時用病例裡存的配準（'' 或沒給 ＝ 重新算）。 */
  readonly registrationId?: string;
  readonly huMethod: string;
}

/** 送出的內容：引擎固定質子 GPU Monte Carlo；當日影像（驗證 CT、CBCT）的選項跟光子一樣。 */
export function protonSubmitBody(f: ProtonForm): Record<string, unknown> {
  return {
    plan_sop_uid: f.planSop,
    engine: 'proton',
    grid: f.grid,
    histories: f.histories,
    calc_spacing_mm: f.spacing,
    dose_quantity: f.doseQuantity,
    rbe: f.rbe,
    density_overrides: f.useOverrides,
    ...(f.imageId ? { image_series_id: f.imageId, ...(f.deformable ? { deformable: true, ...(f.registrationId ? { registration_id: f.registrationId } : {}) } : f.huMethod ? { hu_method: f.huMethod } : {}) } : {}),
  };
}

/** 工作摘要裡質子的條件：RBE 與劑量的量。 */
export function protonSummaryNotes(s: { readonly particle?: string | null; readonly rbe?: number | null; readonly dose_quantity?: string | null }): string[] {
  if (s.particle !== 'proton') return [];
  const rbe = typeof s.rbe === 'number' ? s.rbe : 1.1;
  const unit = rbe > 1 ? t('Gy(RBE)（固定 RBE {rbe}）', { rbe }) : t('物理劑量（不乘 RBE）');
  const q = s.dose_quantity === 'to medium' ? t('介質中的劑量') : t('水中的劑量');
  return [t('質子：{unit}、{q}；LETd 照 EPTN 的定義（水中、單位密度）', { unit, q })];
}

// ── LET 統計 ─────────────────────────────────────────────────────────────────

export interface LetStructureRow {
  readonly structure_id: string;
  readonly name: string;
  readonly role: string;
  readonly color_rgb: readonly number[];
  readonly voxels: number;
  readonly voxels_above: number;
  readonly above_fraction: number;
  readonly letd_mean: number | null;
  readonly letd_dose_weighted: number | null;
  readonly letd_median: number | null;
  readonly letd_l2: number | null;
  readonly letd_max: number | null;
  readonly dlet_mean: number | null;
  readonly dlet_d2: number | null;
  readonly v_letd_pct: Readonly<Record<string, number | null>>;
  readonly lvh_pct: readonly number[];
}

export interface LetStats {
  readonly dose_threshold_gy: number;
  readonly dose_threshold_kind: 'absolute' | 'fraction_of_max';
  readonly dose_threshold_fraction: number | null;
  readonly reference_max_gy: number;
  readonly let_levels_kev_um: readonly number[];
  readonly lvh_edges_kev_um: readonly number[];
  readonly structures: readonly LetStructureRow[];
  readonly definition?: string | null;
  readonly generated_at?: string;
}

/** 數字欄：null → –。 */
export function fmt(v: number | null | undefined, digits = 2): string {
  return typeof v === 'number' && Number.isFinite(v) ? v.toFixed(digits) : '–';
}

/** 劑量門檻的說明一行。 */
export function letThresholdText(s: Pick<LetStats, 'dose_threshold_gy' | 'dose_threshold_kind' | 'dose_threshold_fraction'>): string {
  if (s.dose_threshold_kind === 'fraction_of_max' && s.dose_threshold_fraction !== null) {
    return t('只算劑量 ≥ {gy} Gy（參考最大劑量的 {pct}%）的體素', { gy: fmt(s.dose_threshold_gy, 2), pct: Math.round(s.dose_threshold_fraction * 100) });
  }
  return t('只算劑量 ≥ {gy} Gy 的體素', { gy: fmt(s.dose_threshold_gy, 2) });
}

/** LVH 的折線（SVG polyline 的 points）：x ＝ LETd（0 → 最右）、y ＝ 體積 %（100 在上）。 */
export function lvhPoints(edges: readonly number[], pct: readonly number[], width: number, height: number): string {
  const hi = edges.length ? edges[edges.length - 1]! : 1;
  return edges.map((e, i) => `${((e / Math.max(hi, 1e-9)) * width).toFixed(1)},${((1 - (pct[i] ?? 0) / 100) * height).toFixed(1)}`).join(' ');
}

/** 送 LET 統計的內容：門檻空白 ＝ 預設（參考最大劑量的 10%）。不合理 → null。 */
export function letStatsBody(thresholdText: string): Record<string, unknown> | null {
  const s = thresholdText.trim();
  if (!s) return {};
  const v = Number(s);
  return Number.isFinite(v) && v >= 0 && v <= 500 ? { dose_threshold_gy: v } : null;
}

// ── 重新計畫的觸發 ─────────────────────────────────────────────────────────────

export type TriggerRole = 'target' | 'oar' | 'ignore';

export interface StructureRole {
  readonly role: TriggerRole;
  readonly priority?: 1 | 2 | 3;
  readonly risk?: 'high' | 'standard';
  readonly metric?: 'max' | 'mean';
  readonly rx_gy?: number | null;
  readonly source?: string;
}

export interface TriggerCriterion {
  readonly id: string;
  readonly role: 'target' | 'oar';
  readonly metric: string;
  readonly test: 'below_rx' | 'above_rx' | 'below' | 'decrease' | 'increase';
  readonly limit: number;
  readonly action: 'replan' | 'review';
  readonly priorities?: readonly number[];
  readonly risk?: 'high' | 'standard';
}

export interface TriggerTemplate {
  readonly template_id: string;
  readonly name: string;
  readonly reference: string;
  readonly criteria: readonly TriggerCriterion[];
}

export interface TriggerTemplates {
  readonly templates: readonly TriggerTemplate[];
  readonly roles: Readonly<Record<string, StructureRole>>;
  readonly structures: readonly { readonly structure_id: string; readonly name: string; readonly frame_of_reference_uid?: string | null }[];
}

export interface TriggerResult {
  readonly criterion: string;
  readonly test: TriggerCriterion['test'];
  readonly action: 'replan' | 'review';
  readonly structure_id: string;
  readonly name: string;
  readonly metric: string;
  readonly nominal: number | null;
  readonly verification: number | null;
  readonly change_pct: number | null;
  readonly limit: number;
  readonly limit_gy?: number | null;
  readonly status: 'trigger' | 'ok' | 'nominal_fails' | 'na';
}

export interface TriggerEvaluation {
  readonly generated_at: string;
  readonly template: { readonly template_id: string; readonly name: string; readonly reference: string };
  readonly reference: { readonly kind: 'job' | 'tps'; readonly label: string; readonly job_id?: string; readonly series_id?: string };
  readonly method: 'planning_ct' | 'rigid' | 'dir';
  readonly prescription_gy: number | null;
  readonly overall: 'none' | 'review' | 'replan';
  readonly triggered: number;
  readonly nominal_fails: number;
  readonly not_evaluated: number;
  readonly results: readonly TriggerResult[];
  readonly notes: readonly string[];
}

const METRIC_LABEL: Record<string, string> = { max: 'D0.03cc', mean: 'Dmean', V100: 'V100%', V95: 'V95%' };

export function metricLabel(m: string): string {
  return METRIC_LABEL[m] ?? m;
}

/** 一條條件的文字：「D95 < 100% 處方 → 重新計畫」「D99 降 > 3% → 審查」。 */
export function criterionText(c: Pick<TriggerCriterion, 'metric' | 'test' | 'limit' | 'action'>, metric = c.metric): string {
  const m = metric === 'key' ? t('關鍵指標') : metricLabel(metric);
  const action = c.action === 'replan' ? t('重新計畫') : t('審查');
  switch (c.test) {
    case 'below_rx':
      return t('{m} < {v}% 處方 → {action}', { m, v: c.limit, action });
    case 'above_rx':
      return t('{m} > {v}% 處方 → {action}', { m, v: c.limit, action });
    case 'below':
      return t('{m} < {v}% → {action}', { m, v: c.limit, action });
    case 'decrease':
      return t('{m} 比原計畫降 > {v}% → {action}', { m, v: c.limit, action });
    default:
      return t('{m} 比原計畫升 > {v}% → {action}', { m, v: c.limit, action });
  }
}

/** 一條條件適用的結構（角色、器官優先級、靶區風險）—— 跟後端 `replan_triggers.applies` 一致。 */
export function criterionApplies(c: Pick<TriggerCriterion, 'role' | 'priorities' | 'risk'>, r: StructureRole | undefined): boolean {
  if (!r || r.role !== c.role) return false;
  if (c.priorities && c.priorities.length && !c.priorities.includes(r.priority ?? 3)) return false;
  return !(c.risk && (r.risk ?? 'high') !== c.risk);
}

export const OVERALL_TEXT: Record<TriggerEvaluation['overall'], string> = {
  replan: msg('建議重新計畫'),
  review: msg('建議審查（醫師／物理師看過再決定）'),
  none: msg('沒有觸發：不需要重新計畫'),
};

export const STATUS_TEXT: Record<TriggerResult['status'], string> = {
  trigger: msg('觸發'),
  ok: msg('通過'),
  nominal_fails: msg('原計畫就沒過'),
  na: msg('沒有評估'),
};

/** 結果排序：觸發的在前，再來原計畫就沒過、通過、沒評估。 */
export function sortedResults(rows: readonly TriggerResult[]): TriggerResult[] {
  const rank = { trigger: 0, nominal_fails: 1, ok: 2, na: 3 } as const;
  return [...rows].sort((a, b) => rank[a.status] - rank[b.status] || (a.action === 'replan' ? -1 : 0) - (b.action === 'replan' ? -1 : 0));
}

/** 使用者改過的角色（跟建議不同的）→ 送出的 `roles`。 */
export function changedRoles(suggested: Readonly<Record<string, StructureRole>>, current: Readonly<Record<string, StructureRole>>): Record<string, StructureRole> {
  const out: Record<string, StructureRole> = {};
  for (const [sid, r] of Object.entries(current)) {
    const s = suggested[sid];
    const same = s && s.role === r.role && (s.priority ?? null) === (r.priority ?? null) && (s.risk ?? null) === (r.risk ?? null) && (s.metric ?? null) === (r.metric ?? null) && (s.rx_gy ?? null) === (r.rx_gy ?? null);
    if (!same) {
      const rest: { -readonly [K in keyof StructureRole]: StructureRole[K] } = { ...r };
      delete rest.source;
      out[sid] = rest;
    }
  }
  return out;
}

/** 計算方式的一行說明。 */
export function methodText(m: TriggerEvaluation['method']): string {
  if (m === 'dir') return t('形變配準：當天的劑量映回計畫解剖，配計畫的結構');
  if (m === 'rigid') return t('剛性對位：當天的劑量配計畫的結構');
  return t('算在計畫 CT 上（不是驗證影像）');
}

/** 送觸發評估的內容。處方空白 ＝ 用計畫的；不合理 → null。 */
export function triggerBody(templateId: string, reference: string, rxText: string, roles: Record<string, StructureRole>): Record<string, unknown> | null {
  const rx = rxText.trim();
  let prescription: number | undefined;
  if (rx) {
    const v = Number(rx);
    if (!(Number.isFinite(v) && v > 0 && v <= 200)) return null;
    prescription = v;
  }
  return { template_id: templateId, reference, ...(prescription !== undefined ? { prescription_gy: prescription } : {}), ...(Object.keys(roles).length ? { roles } : {}) };
}
