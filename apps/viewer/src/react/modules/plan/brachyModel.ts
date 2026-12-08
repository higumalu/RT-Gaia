/**
 * 近接治療計畫（計畫面板、影像上的停留點、重算劑量的選項）的純邏輯 —— 零 React、零 fetch。
 * 後端：`loaders/rtplan.py` 的 `brachy_summary`（計畫內容）、`routes_dosecalc.py` 的 `brachy_options`（送算）。
 */

import { joinList, msg, t } from '../../../core/i18n';

export interface BrachyDwell {
  readonly position_mm: readonly [number, number, number];
  /** 換到 primary 世界座標；病例裡沒有 RTPLAN 那個 FoR 的影像 → `null`。 */
  readonly position_primary_mm: readonly [number, number, number] | null;
  /** 一個分次的停留時間（秒；PDR 已乘脈衝數）。 */
  readonly time_s: number;
}

export interface BrachyChannel {
  readonly number: number;
  readonly setup_number: number;
  readonly source_number: number;
  readonly applicator: string;
  readonly applicator_type: string;
  readonly step_mm: number | null;
  readonly time_s: number;
  readonly pulses: number | null;
  readonly dwells: readonly BrachyDwell[];
  readonly path_mm: readonly (readonly [number, number, number])[];
  readonly path_primary_mm: readonly ((readonly [number, number, number]) | null)[] | null;
}

export interface BrachySource {
  readonly number: number;
  readonly isotope: string;
  readonly model: string;
  readonly manufacturer: string;
  /** 參考空氣比釋動能率（µGy h⁻¹ at 1 m ＝ U），在 `reference_datetime` 那時候。 */
  readonly air_kerma_rate_u: number;
  readonly reference_datetime: string | null;
  readonly half_life_days: number | null;
}

export interface BrachyInfo {
  readonly supported: boolean;
  /** 讀取器不支援的原因（已翻譯）。 */
  readonly problems: readonly string[];
  readonly treatment_type?: string;
  readonly technique?: string;
  readonly fractions?: number;
  readonly plan_datetime?: string | null;
  readonly warnings?: readonly string[];
  readonly conventions?: readonly string[];
  readonly total_time_s?: number;
  readonly sources: readonly BrachySource[];
  readonly channels: readonly BrachyChannel[];
}

export function isBrachyPlan(plan: { readonly technique?: string } | null | undefined): boolean {
  return plan?.technique === 'brachy';
}

/** 秒 → 「12.3 s」或「3 min 05 s」。 */
export function formatSeconds(s: number): string {
  if (!Number.isFinite(s)) return '–';
  if (s < 60) return `${s.toFixed(1)} s`;
  const m = Math.floor(s / 60);
  return `${m} min ${String(Math.round(s - m * 60)).padStart(2, '0')} s`;
}

const HALF_LIFE_DAYS: Readonly<Record<string, number>> = { 'Ir-192': 73.827, 'I-125': 59.4, 'Pd-103': 16.991, 'Cs-131': 9.689, 'Co-60': 1925.28 };

/** 射源在某個時間的空氣比釋動能強度（U）：從參考日期衰變（日期不明 → 原值）。 */
export function decayedStrength(src: BrachySource, at: string | null | undefined): number {
  const half = src.half_life_days ?? HALF_LIFE_DAYS[src.isotope];
  if (!src.reference_datetime || !at || !half) return src.air_kerma_rate_u;
  const days = (Date.parse(at) - Date.parse(src.reference_datetime)) / 86_400_000;
  return Number.isFinite(days) ? src.air_kerma_rate_u * Math.exp((-Math.LN2 * days) / half) : src.air_kerma_rate_u;
}

/** 一個射源的一行說明：同位素、型號、強度（參考日期 → 計畫日期）。 */
export function sourceText(src: BrachySource, planDatetime: string | null | undefined): string {
  const at = decayedStrength(src, planDatetime);
  const model = src.model || src.manufacturer || '–';
  const base = t('{iso} {model}：S_K {sk} U（{date}）', { iso: src.isotope, model, sk: fmtU(src.air_kerma_rate_u), date: src.reference_datetime?.slice(0, 16).replace('T', ' ') ?? '–' });
  return planDatetime && src.reference_datetime && Math.abs(at - src.air_kerma_rate_u) > 1e-9 ? `${base} → ${t('計畫日期 {sk} U', { sk: fmtU(at) })}` : base;
}

function fmtU(v: number): string {
  return v >= 100 ? Math.round(v).toLocaleString() : v.toPrecision(3);
}

/** 停留點的相對時間（0–1，通道裡最長的 ＝ 1）：影像上點的大小用。 */
export function relativeTimes(plan: BrachyInfo): number[][] {
  const max = Math.max(0, ...plan.channels.flatMap((c) => c.dwells.map((d) => d.time_s)));
  return plan.channels.map((c) => c.dwells.map((d) => (max > 0 ? d.time_s / max : 0)));
}

/** 影像上畫的停留點：離切面 `DWELL_NEAR_MM` 以內的點（半徑隨時間 2–6 px）；通道路徑整條投影成虛線。 */
export const DWELL_NEAR_MM = 2.5;
export const DWELL_COLOR = '#ff8c3b';

export interface DwellMarker {
  readonly world: readonly [number, number, number];
  readonly channel: number;
  readonly index: number;
  readonly radiusPx: number;
}

export function dwellMarkers(plan: BrachyInfo): DwellMarker[] {
  const rel = relativeTimes(plan);
  return plan.channels.flatMap((c, ci) =>
    c.dwells.flatMap((d, i) => (d.position_primary_mm === null ? [] : [{ world: d.position_primary_mm, channel: c.number, index: i, radiusPx: 2 + 4 * (rel[ci]?.[i] ?? 0) }])),
  );
}

export function channelPaths(plan: BrachyInfo): { channel: number; points: (readonly [number, number, number])[] }[] {
  return plan.channels.flatMap((c) => {
    const pts = (c.path_primary_mm ?? []).filter((p): p is readonly [number, number, number] => p !== null);
    return pts.length > 1 ? [{ channel: c.number, points: pts }] : [];
  });
}

// ── 重算劑量的選項 ────────────────────────────────────────────────────────────

export type BrachyModel = 'tg43' | 'mc';

export interface BrachyChoice {
  readonly model: BrachyModel;
  readonly mode: '2d' | '1d';
  /** 治療的日期時間（`YYYY-MM-DDTHH:MM`，本地輸入）；'' ＝ 用計畫日期。 */
  readonly treatment: string;
  readonly histories: number;
  readonly doseQuantity: 'to medium' | 'to water';
}

export const BRACHY_MODELS: readonly { value: BrachyModel; label: string; title: string }[] = [
  { value: 'tg43', label: msg('TG-43（水中的劑量）'), title: msg('AAPM TG-43U1：整個病人當水，跟臨床 TPS 一樣；射源資料用對到的 TG-43 表') },
  { value: 'mc', label: msg('Monte Carlo（研究用）'), title: msg('模型為本（TG-186 的方向）：GPU 光子 Monte Carlo，CT 的組織與密度、射源外殼；只有 Ir-192') },
];

export const BRACHY_HISTORY_PRESETS: readonly { value: number; label: string }[] = [
  { value: 100_000_000, label: msg('快速（1 億個光子）') },
  { value: 1_000_000_000, label: msg('標準（10 億個光子）') },
  { value: 4_000_000_000, label: msg('精細（40 億個光子）') },
];

export function defaultBrachyChoice(): BrachyChoice {
  return { model: 'tg43', mode: '2d', treatment: '', histories: BRACHY_HISTORY_PRESETS[1]!.value, doseQuantity: 'to medium' };
}

export function brachySubmitBody(planSop: string, grid: 'tps' | 'ct', c: BrachyChoice, useOverrides: boolean): Record<string, unknown> {
  return {
    plan_sop_uid: planSop,
    engine: 'brachy',
    grid,
    brachy_model: c.model,
    density_overrides: useOverrides,
    ...(c.model === 'tg43' ? { tg43_mode: c.mode } : { histories: c.histories, dose_quantity: c.doseQuantity }),
    ...(c.treatment ? { treatment_datetime: c.treatment } : {}),
  };
}

/** 重算工作的近接治療摘要（後端 `summary.brachy`）。 */
export interface BrachyJobSummary {
  readonly treatment_type: string;
  readonly technique: string;
  readonly model: BrachyModel;
  readonly tg43_mode: string;
  readonly treatment_datetime: string | null;
  readonly plan_datetime: string | null;
  readonly dwell_positions: number;
  readonly total_time_s: number;
  readonly dose_quantity: string;
  readonly sources: readonly { readonly name: string; readonly demo: boolean; readonly fallback: boolean; readonly origin: string; readonly dose_rate_constant: number }[];
  readonly warnings: readonly string[];
  readonly conventions: readonly string[];
}

export function brachySummaryNotes(s: { readonly brachy?: BrachyJobSummary | null; readonly fractions: number }): string[] {
  const b = s.brachy;
  if (!b) return [];
  const out: string[] = [];
  const model = b.model === 'mc' ? t('Monte Carlo（研究用，{q}）', { q: b.dose_quantity === 'to water' ? t('水中的劑量 D_w,m') : t('介質中的劑量 D_m,m') }) : t('TG-43 {mode}（水中的劑量）', { mode: b.tg43_mode.toUpperCase() });
  out.push(t('近接治療 {type}：{model}', { type: b.treatment_type, model }));
  for (const src of b.sources) {
    out.push(t('射源資料：{name}（Λ ＝ {lam} cGy h⁻¹ U⁻¹）', { name: src.name, lam: src.dose_rate_constant.toFixed(4) }) + (src.demo ? t('（示範用，不代表任何商用射源）') : ''));
  }
  const when = b.treatment_datetime ?? b.plan_datetime;
  out.push(when ? t('射源強度衰變到 {when}', { when: when.slice(0, 16).replace('T', ' ') }) : t('沒有日期：射源強度不做衰變校正'));
  out.push(t('{n} 個停留點、每次 {time}、{fx} 次（結果是全部分次的劑量）', { n: b.dwell_positions, time: formatSeconds(b.total_time_s), fx: s.fractions }));
  if (b.warnings.length) out.push(joinList(b.warnings));
  return out;
}
