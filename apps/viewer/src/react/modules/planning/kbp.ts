/**
 * 知識導向計畫（實驗用）的**純邏輯**：模型摘要、候選病例、預測結果的型別與文字；把預測的目標併進條件組。
 * 後端 `GET/POST/DELETE /planning/kbp/models`、`GET /planning/kbp/candidates`、`POST /studies/{id}/planning/kbp/predict`。
 */

import { joinClauses, joinList, t } from '../../../core/i18n';
import type { Goal, GoalSet } from './model';

export const KBP_NOTE = 'kbp';

export interface KbpModel {
  readonly model_id: string;
  readonly name: string;
  readonly created_at?: string;
  readonly created_by?: string;
  readonly cases: number;
  readonly skipped: readonly { dose_uid: string; reason: string }[];
  readonly structures: Readonly<Record<string, number>>;
}

export interface KbpCandidate {
  readonly dose_uid: string;
  readonly plan_uid: string;
  readonly structure_set_uid: string;
  readonly image_series_uid: string;
  readonly plan_label: string;
  readonly prescription_gy: readonly number[];
  readonly patient_id: string;
  readonly study_date: string;
  readonly summation_type: string;
  readonly fractions?: number | null;
}

export interface KbpPoint {
  readonly v: number;
  readonly rel: number | null;
  readonly gy: number | null;
  readonly n: number;
  readonly case?: string;
}

export interface KbpStructure {
  readonly standard: string;
  readonly name: string;
  readonly structure_id: string;
  readonly samples: number;
  /** 篩完（同一類分次、target 不小太多）實際用的樣本數。 */
  readonly used?: number;
  readonly basis?: { readonly regime?: 'matched' | 'all'; readonly volume?: 'matched' | 'relaxed' };
  readonly points: readonly KbpPoint[];
  readonly mean: { readonly rel: number | null; readonly gy: number | null; readonly n: number; readonly case?: string } | null;
}

export interface KbpPrediction {
  readonly rx_gy: number;
  readonly regime?: string | null;
  readonly target_cc?: number;
  readonly target: readonly string[];
  readonly structures: readonly KbpStructure[];
  readonly goals: readonly Goal[];
}

/** 模型的一行摘要：「12 個病例 · SpinalCord 12、Parotid_L 11」。 */
export function modelSummary(m: KbpModel): string {
  const parts = Object.entries(m.structures)
    .sort((a, b) => b[1] - a[1])
    .map(([k, n]) => `${k} ${n}`);
  return t('{n} 個病例 · {parts}', { n: m.cases, parts: joinList(parts) || t('沒有器官') });
}

/** 候選病例的一行：「2026-01-02 · P123 · PLAN1 · 60 Gy」。 */
export function candidateLabel(c: KbpCandidate): string {
  const rx = c.prescription_gy.length ? `${Math.max(...c.prescription_gy)} Gy${c.fractions ? ` / ${c.fractions} fx` : ''}` : t('處方未寫');
  return [c.study_date, c.patient_id, c.plan_label || t('（計畫沒有名稱）'), rx].filter(Boolean).join(' · ');
}

/** 預測表的一列：平均、D20%、D50%（Gy，依據病例數）。 */
export function predictionCells(s: KbpStructure): { mean: string; d20: string; d50: string } {
  const cell = (gy: number | null | undefined, n: number | undefined): string => (gy === null || gy === undefined ? '–' : `${gy.toFixed(1)} Gy (${n ?? 0})`);
  const at = (v: number): KbpPoint | undefined => s.points.find((p) => Math.abs(p.v - v) < 1e-6);
  return { mean: cell(s.mean?.gy, s.mean?.n), d20: cell(at(0.2)?.gy, at(0.2)?.n), d50: cell(at(0.5)?.gy, at(0.5)?.n) };
}

/** 篩病例時放寬了什麼（沒有同類分次的病例、用到 target 比較小的病例）；都沒放寬 → 空字串。 */
export function basisNote(s: KbpStructure): string {
  const out: string[] = [];
  if (s.basis?.regime === 'all') out.push(t('沒有同一類分次的病例，用了全部'));
  if (s.basis?.volume === 'relaxed') out.push(t('用到 target 比較小的病例（可能太樂觀）'));
  return joinClauses(out);
}

/** 預測的目標併進條件組：換掉上一次知識導向產生的（`note === 'kbp'`），使用者自己加的不動。 */
export function mergeKbpGoals(set: GoalSet, goals: readonly Goal[]): GoalSet {
  const kept = set.goals.filter((g) => g.note !== KBP_NOTE);
  const fresh = goals.map((g, i) => ({ ...g, goal_id: g.goal_id || `kbp-${Date.now().toString(36)}-${i}`, note: KBP_NOTE }));
  return { ...set, goals: [...kept, ...fresh] };
}
