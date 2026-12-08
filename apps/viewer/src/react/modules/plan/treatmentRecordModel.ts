/**
 * 照射記錄（RT Ion Beams Treatment Record，質子 PBS 的機器 log）：API 型別、顯示用的小函式，
 * 以及「超標的 spot 畫在 BEV 上」的共用狀態（記錄面板寫、BEV 讀；不進模組狀態袋 —— 資料可能很多、也不需要存）。
 */

import { useSyncExternalStore } from 'react';

import { t } from '../../../core/i18n';
import type { DosecalcJob } from './dosecalcModel';
import type { BeamControlPoints } from './model';

export interface TreatmentRecordRow {
  readonly record_id: string;
  readonly sop_instance_uid: string;
  readonly series_instance_uid: string;
  readonly treatment_date: string;
  readonly treatment_time: string;
  readonly ion: boolean;
  readonly fractions: readonly number[];
  readonly beam_numbers: readonly number[];
  readonly termination: readonly string[];
  readonly delivery_types: readonly string[];
}

export interface RecordsResponse {
  readonly plan_id: string;
  readonly plan_sop_uid: string | null;
  readonly records: readonly TreatmentRecordRow[];
}

export interface Stats {
  readonly n: number;
  readonly mean: number | null;
  readonly sd: number | null;
  readonly p95_abs: number | null;
  readonly max_abs: number | null;
  readonly within_pct: number | null;
}

export interface Histogram {
  readonly edges: readonly number[];
  readonly counts: readonly number[];
  readonly clipped: number;
}

export type FlagReason = 'missing' | 'position' | 'meterset' | 'extra';

export interface FlaggedSpot {
  readonly beam: number;
  readonly layer: number;
  readonly cp: number;
  readonly spot: number | null;
  readonly x: number | null;
  readonly y: number | null;
  readonly xd: number | null;
  readonly yd: number | null;
  readonly dr: number | null;
  readonly planned: number;
  readonly delivered: number;
  readonly diff_pct: number | null;
  readonly reasons: readonly FlagReason[];
}

export interface LayerRow {
  readonly layer: number;
  readonly cp: number;
  readonly energy_mev: number;
  readonly energy_delivered_mev: number | null;
  readonly spots_planned: number;
  readonly spots_delivered: number;
  readonly spots_missing: number;
  readonly spots_extra: number;
  readonly planned: number;
  readonly delivered: number;
  readonly diff_pct: number | null;
  readonly flagged: number;
  readonly status: 'complete' | 'partial' | 'missing';
}

export interface BeamAnalysis {
  readonly number: number;
  readonly name: string;
  readonly unit: string;
  readonly termination: readonly { readonly status: string; readonly code: string }[];
  readonly fraction: number | null;
  readonly planned_meterset: number;
  readonly specified_meterset: number | null;
  readonly delivered_meterset: number | null;
  readonly spot_sum: number;
  readonly delivered_vs_planned_pct: number | null;
  readonly delivered_vs_specified_pct: number | null;
  readonly positions_recorded: boolean;
  readonly layers_planned: number;
  readonly layers_delivered: number;
  readonly position: { readonly dx: Stats; readonly dy: Stats; readonly dr: Stats };
  readonly meterset: Stats;
  readonly flagged: number;
  readonly layers: readonly LayerRow[];
}

export interface RecordAnalysis {
  readonly record: { readonly sop_instance_uids: readonly string[]; readonly treatment_date: string; readonly fraction: number | null };
  readonly criteria: { readonly position_mm: number; readonly meterset_pct: number };
  readonly overall: {
    readonly spots_planned: number;
    readonly spots_delivered: number;
    readonly spots_matched: number;
    readonly spots_missing: number;
    readonly spots_extra: number;
    readonly position: { readonly dx: Stats; readonly dy: Stats; readonly dr: Stats };
    readonly meterset: Stats;
    readonly within_position_pct: number | null;
    readonly within_meterset_pct: number | null;
    readonly within_both_pct: number | null;
    readonly planned_meterset: number;
    readonly delivered_meterset: number;
    readonly delivered_vs_planned_pct: number | null;
    readonly flagged: number;
    readonly terminated_normally: boolean;
    readonly verdict: 'pass' | 'review';
  };
  readonly beams: readonly BeamAnalysis[];
  readonly beams_not_recorded: readonly { readonly number: number; readonly name: string }[];
  readonly histograms: { readonly dr_mm: Histogram; readonly dx_mm: Histogram; readonly dy_mm: Histogram; readonly meterset_pct: Histogram };
  readonly flagged: readonly FlaggedSpot[];
  readonly flagged_truncated: boolean;
  readonly notes: readonly string[];
}

/** 重建工作（帶照射記錄算的劑量計算工作）的摘要欄位。 */
export interface RecordJobInfo {
  readonly sop_instance_uids: readonly string[];
  readonly fraction: number | null;
  readonly beams: readonly number[];
  readonly beams_not_recorded: readonly number[];
  readonly notes: readonly string[];
}

export interface DeliveryComparison {
  readonly overall: 'pass' | 'warn' | 'fail';
  readonly reference_job_id: string;
  readonly items: readonly { readonly item: string; readonly label: string | null; readonly value: number | null; readonly verdict: string }[];
  /** `reference_beams`：記錄只有部分射束時，計畫重算只取的射束（null ＝ 整個計畫）。 */
  readonly conditions?: { readonly reference_beams?: readonly number[] | null };
}

/** 比較的參考只取部分射束時的說明；整個計畫 → 空字串。 */
export function referenceBeamsText(c: Pick<DeliveryComparison, 'conditions'>): string {
  const beams = c.conditions?.reference_beams;
  return beams?.length ? t('只跟計畫重算的射束 {list} 比', { list: beams.join(', ') }) : '';
}

export type RecordJob = DosecalcJob & {
  readonly summary: DosecalcJob['summary'] & { readonly treatment_record?: RecordJobInfo | null };
  readonly delivery_comparison?: DeliveryComparison | null;
};

export const DEFAULT_POSITION_MM = 1;
export const DEFAULT_METERSET_PCT = 10;

/** 清單一列：日期時間、第幾次、射束、結束狀態。 */
export function recordLabel(r: TreatmentRecordRow): string {
  const d = r.treatment_date;
  const date = d.length === 8 ? `${d.slice(0, 4)}-${d.slice(4, 6)}-${d.slice(6, 8)}` : d || '–';
  const time = r.treatment_time.length >= 4 ? ` ${r.treatment_time.slice(0, 2)}:${r.treatment_time.slice(2, 4)}` : '';
  const fx = r.fractions.length ? ` · ${t('第 {fx} 次', { fx: r.fractions.join(', ') })}` : '';
  return `${date}${time}${fx}`;
}

export function interrupted(r: Pick<TreatmentRecordRow, 'termination'>): boolean {
  return r.termination.some((s) => s !== 'NORMAL');
}

export function fmtNum(v: number | null | undefined, digits = 2): string {
  return typeof v === 'number' && Number.isFinite(v) ? v.toFixed(digits) : '–';
}

export function fmtSigned(v: number | null | undefined, digits = 1): string {
  if (typeof v !== 'number' || !Number.isFinite(v)) return '–';
  return `${v > 0 ? '+' : ''}${v.toFixed(digits)}`;
}

/** 直方圖 → SVG 長條（x、寬、高都是 0–1 的比例）。 */
export function histogramBars(h: Histogram): { x: number; w: number; h: number; count: number; from: number; to: number }[] {
  const n = h.counts.length;
  const max = Math.max(1, ...h.counts);
  return h.counts.map((c, i) => ({ x: i / n, w: 1 / n, h: c / max, count: c, from: h.edges[i] ?? 0, to: h.edges[i + 1] ?? 0 }));
}

export function reasonText(r: FlagReason): string {
  return { missing: t('漏照'), position: t('位置'), meterset: 'meterset', extra: t('多出來的') }[r];
}

/** 這份記錄（或含它的一組）重建的工作，最新的在前。 */
export function reconJobsFor(jobs: readonly RecordJob[], recordId: string): RecordJob[] {
  return jobs.filter((j) => j.summary?.treatment_record?.sop_instance_uids.includes(recordId)).sort((a, b) => b.requested_at.localeCompare(a.requested_at));
}

/** 同一份計畫、不帶記錄、算完的計畫重算（比較的參考），最新的在前。 */
export function plannedJobs(jobs: readonly RecordJob[], planSop: string | undefined): RecordJob[] {
  return jobs
    .filter((j) => j.summary?.plan_sop_uid === planSop && !j.summary?.treatment_record && j.status === 'done')
    .sort((a, b) => b.requested_at.localeCompare(a.requested_at));
}

// ── BEV 上的超標 spot ──────────────────────────────────────────────────────────

export interface RecordHighlight {
  readonly planId: string;
  readonly recordId: string;
  /** `${射束編號}:${控制點索引}` → 這一層超標的 spot。 */
  readonly byLayer: Readonly<Record<string, readonly FlaggedSpot[]>>;
}

let current: RecordHighlight | null = null;
const listeners = new Set<() => void>();

export function setRecordHighlight(h: RecordHighlight | null): void {
  current = h;
  for (const fn of listeners) fn();
}

export function getRecordHighlight(): RecordHighlight | null {
  return current;
}

function subscribe(fn: () => void): () => void {
  listeners.add(fn);
  return () => listeners.delete(fn);
}

export function useRecordHighlight(): RecordHighlight | null {
  return useSyncExternalStore(subscribe, getRecordHighlight, getRecordHighlight);
}

/** 分析結果 → BEV 標記（依射束與控制點分組；多出來、沒有計畫位置的 spot 用記錄的位置）。 */
export function highlightOf(planId: string, recordId: string, a: Pick<RecordAnalysis, 'flagged'>): RecordHighlight {
  const byLayer: Record<string, FlaggedSpot[]> = {};
  for (const f of a.flagged) (byLayer[`${f.beam}:${f.cp}`] ??= []).push(f);
  return { planId, recordId, byLayer };
}

/** 控制點 `index` 畫的那一層的超標 spot（跟 `spotsAt` 一樣往前找有 spot 的控制點）；不是這份計畫 → 空。 */
export function flaggedAt(h: RecordHighlight | null, planId: string | undefined, bcp: Pick<BeamControlPoints, 'number' | 'control_points'>, index: number): readonly FlaggedSpot[] {
  if (h === null || planId === undefined || h.planId !== planId) return [];
  for (let i = Math.min(index, bcp.control_points.length - 1); i >= 0; i -= 1) {
    const cp = bcp.control_points[i]!;
    if (cp.spots) return h.byLayer[`${bcp.number}:${cp.index ?? i}`] ?? [];
  }
  return [];
}
