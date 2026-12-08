/**
 * MR-Linac（研究用）：重算劑量時的靜磁場選項 —— 預設（Elekta Unity 1.5 T、ViewRay MRIdian 0.35 T）或自訂（強度、
 * IEC fixed 的軸）。只有 GPU Monte Carlo 能算、只給光子計畫；後端拒絕其他引擎（CCCS、OpenTOPAS）。
 */

import { t } from '../../../core/i18n';

export interface MagneticPreset {
  preset: string;
  name: string;
  strength_t: number;
  direction_iec: number[];
  assumed_sign: boolean;
}

/** 送出的選擇：null ＝ 沒有磁場；`preset` 或自訂（強度 ＋ 軸）。 */
export type MagneticChoice = null | { preset: string } | { strength_t: number; direction_iec: string };

/** 結果摘要裡記的磁場（後端 `magnetic.MagneticField.to_wire`）。 */
export interface MagneticFieldWire {
  strength_t: number;
  direction_iec: number[];
  preset?: string;
  name?: string;
  assumed_sign?: boolean;
}

export const FIELD_AXES = ['+X', '-X', '+Y', '-Y', '+Z', '-Z'] as const;
export const MAX_FIELD_T = 3;

/** 下拉選單的值 ↔ 選擇：'' 沒有、'preset:<id>'、'custom'。 */
export function choiceKey(c: MagneticChoice): string {
  if (c === null) return '';
  return 'preset' in c ? `preset:${c.preset}` : 'custom';
}

export function fromKey(key: string, custom: { strength_t: number; direction_iec: string }): MagneticChoice {
  if (key === '') return null;
  if (key.startsWith('preset:')) return { preset: key.slice('preset:'.length) };
  return custom;
}

/** 送出的 body 欄位：只有 GPU 引擎、光子計畫才帶（其他引擎後端會拒絕，這裡不帶）。 */
export function magneticFieldBody(c: MagneticChoice, engine: string, photon: boolean): { magnetic_field?: MagneticChoice } {
  if (c === null || engine !== 'gpu' || !photon) return {};
  if (!('preset' in c) && !(c.strength_t > 0 && c.strength_t <= MAX_FIELD_T)) return {};
  return { magnetic_field: c };
}

/** IEC 方向向量 → 「−Y」這類軸名（不是座標軸 → 數字）。 */
export function axisName(d: readonly number[]): string {
  const axes: Record<string, number[]> = { '+X': [1, 0, 0], '-X': [-1, 0, 0], '+Y': [0, 1, 0], '-Y': [0, -1, 0], '+Z': [0, 0, 1], '-Z': [0, 0, -1] };
  const hit = Object.entries(axes).find(([, v]) => v.every((x, i) => Math.abs(x - (d[i] ?? 0)) < 1e-6));
  return hit ? hit[0].replace('-', '−') : `(${d.map((x) => x.toFixed(2)).join(', ')})`;
}

export function presetLabel(p: MagneticPreset): string {
  return t('{name}（IEC {axis}）{sign}', { name: p.name, axis: axisName(p.direction_iec), sign: p.assumed_sign ? t('，方向的正負號是假設的') : '' });
}

/** 工作清單的說明：「磁場 1.5 T 沿 IEC −Y（Elekta Unity 1.5 T）—— MR-Linac 研究用」。 */
export function magneticSummaryNotes(summary: { magnetic_field?: MagneticFieldWire | null }): string[] {
  const f = summary.magnetic_field;
  if (!f) return [];
  const name = f.name ? t('（{name}）', { name: f.name }) : '';
  const out = [t('磁場 {b} T 沿 IEC {axis}{name} —— MR-Linac 研究用，射束模型是示範的 FFF', { b: f.strength_t, axis: axisName(f.direction_iec), name })];
  if (f.assumed_sign) out.push(t('這個預設的磁場方向正負號是假設的（廠商沒有公開），請對照你的機器'));
  return out;
}
