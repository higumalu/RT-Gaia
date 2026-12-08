/**
 * 床板與固定裝置的模型庫（後端 `support_devices`）：型別、層的文字格式、摘要文字。
 */

import { msg, t } from '../../core/i18n';

export interface DeviceLayer {
  readonly name: string;
  readonly thickness_mm: number;
  readonly material: string;
  readonly density: number;
}

export interface DeviceRail {
  readonly offset_mm: number;
  readonly width_mm: number;
  readonly height_mm: number;
  readonly depth_mm: number;
  readonly material: string;
  readonly density: number;
}

export interface SupportDevice {
  readonly device_id: string;
  readonly name: string;
  readonly kind: string;
  readonly width_mm: number;
  readonly length_mm: number | null;
  readonly layers: readonly DeviceLayer[];
  readonly rails: readonly DeviceRail[];
  readonly thickness_mm: number;
  readonly wet_estimated_mm: number;
  readonly rail_wet_estimated_mm: readonly number[];
  readonly wet_measured_mm: number | null;
  readonly demo: boolean;
  readonly builtin: boolean;
  readonly note?: string;
}

export interface PlacementSuggestion {
  readonly top_mm: number;
  readonly center_mm: number;
  readonly position: string;
  readonly series_id: string;
  readonly body_from: string;
}

export interface InsertResult {
  readonly created: readonly { readonly structure_id: string; readonly name: string; readonly voxels: number }[];
  readonly empty: readonly string[];
  readonly top_mm: number;
  readonly center_mm: number;
  readonly position: string;
}

export const DEVICE_KINDS: readonly { readonly id: string; readonly label: string }[] = [
  { id: 'couch', label: msg('床板') },
  { id: 'board', label: msg('板子（頭頸、乳房）') },
  { id: 'headrest', label: msg('頭枕') },
  { id: 'mask', label: msg('面罩') },
  { id: 'other', label: msg('其他') },
];

export function kindLabel(kind: string): string {
  const k = DEVICE_KINDS.find((x) => x.id === kind);
  return k ? t(k.label) : kind;
}

/** 一行一層：「名稱, 厚度 mm, 材料代號[, 密度 g/cm³]」。回 (層, 錯誤)。 */
export function parseLayers(text: string, materials: readonly string[]): { layers: { name: string; thickness_mm: number; material: string; density?: number }[]; problems: string[] } {
  const layers: { name: string; thickness_mm: number; material: string; density?: number }[] = [];
  const problems: string[] = [];
  text
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l !== '' && !l.startsWith('#'))
    .forEach((line, i) => {
      const parts = line.split(/[,\t]/).map((p) => p.trim());
      const [name, thick, material, dens] = parts;
      const tmm = Number(thick);
      if (parts.length < 3 || !name || !Number.isFinite(tmm) || tmm <= 0) {
        problems.push(t('第 {n} 行要是「名稱, 厚度 mm, 材料[, 密度]」', { n: i + 1 }));
        return;
      }
      if (!materials.includes(material ?? '')) {
        problems.push(t('第 {n} 行的材料「{m}」不在材料表裡', { n: i + 1, m: material ?? '' }));
        return;
      }
      const d = dens === undefined || dens === '' ? undefined : Number(dens);
      if (d !== undefined && (!Number.isFinite(d) || d <= 0)) {
        problems.push(t('第 {n} 行的密度要是正數', { n: i + 1 }));
        return;
      }
      layers.push({ name, thickness_mm: tmm, material: material!, ...(d !== undefined ? { density: d } : {}) });
    });
  if (layers.length === 0 && problems.length === 0) problems.push(t('至少要有一層'));
  return { layers, problems };
}

/** 「3 層 50 mm · WET ≈ 6.1 mm（量到 5.4 mm）」 */
export function deviceSummaryText(d: SupportDevice): string {
  const wet = t('WET ≈ {wet} mm', { wet: d.wet_estimated_mm.toFixed(1) });
  const measured = d.wet_measured_mm != null ? t('（量到 {m} mm）', { m: d.wet_measured_mm.toFixed(1) }) : '';
  return `${t('{n} 層 {mm} mm', { n: d.layers.length, mm: d.thickness_mm })} · ${wet}${measured}`;
}
