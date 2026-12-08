/**
 * 影像配準（剛性、形變）工作與病例配準的**純邏輯**：請求、狀態文字、品質指標、地標 TRE 表、位移場解碼。零 React。
 *
 * 後端：`/studies/{id}/registrations`（見 `routes_registration`）。矩陣一律 row-major 的 moving → fixed（A）；
 * 位移場 u 在 fixed 的空間，fixed 的點 x 對應 moving 的 A⁻¹(x ＋ u(x))。
 */

import { joinList, msg, t } from '../../../core/i18n';

export type RegistrationType = 'rigid' | 'deformable';
export type RegistrationMethod = 'demons' | 'bspline' | 'mind';
export type RegistrationStart = 'current' | 'moments';

export interface RegistrationForm {
  readonly fixedSeriesId: string;
  readonly movingSeriesId: string;
  readonly type: RegistrationType;
  readonly method: RegistrationMethod;
  /** `body`｜`none`｜結構 id。 */
  readonly region: string;
  readonly start: RegistrationStart;
  /** 形變前的剛性：`run` 先跑一次剛性、`current` 直接用目前的對位。 */
  readonly rigid: 'run' | 'current';
  readonly gridMm: number;
}

export const DEFAULT_FORM: Omit<RegistrationForm, 'fixedSeriesId' | 'movingSeriesId'> = {
  type: 'rigid',
  method: 'demons',
  region: 'body',
  start: 'current',
  rigid: 'run',
  gridMm: 2.5,
};

export const GRID_CHOICES: readonly number[] = [1.5, 2, 2.5, 3, 4];

/** MIND 的工作網格：描述子以體素為單位，網格粗了只看得到粗的邊（腦部 MR 對 CT：2.5 mm 時已知形變只找回一點點）。 */
export const MIND_GRID_MM = 1.5;

/** 換形變方法：換成 MIND 時網格細到 `MIND_GRID_MM`（已經更細就不動）。 */
export function withMethod<F extends Pick<RegistrationForm, 'method' | 'gridMm'>>(f: F, method: RegistrationMethod): F {
  return { ...f, method, gridMm: method === 'mind' ? Math.min(f.gridMm, MIND_GRID_MM) : f.gridMm };
}

export function requestBody(f: RegistrationForm): Record<string, unknown> {
  return {
    fixed_series_id: f.fixedSeriesId,
    moving_series_id: f.movingSeriesId,
    type: f.type,
    start: f.start,
    region: f.region,
    ...(f.type === 'deformable' ? { method: f.method, rigid: f.rigid, params: { grid_mm: f.gridMm } } : {}),
  };
}

/** 兩組影像的模態不同（MR 對 CT 等）。不知道模態時當作相同。 */
export function crossModality(fixed: string | null | undefined, moving: string | null | undefined): boolean {
  const a = (fixed ?? '').toUpperCase();
  const b = (moving ?? '').toUpperCase();
  return a !== '' && b !== '' && a !== b;
}

/** 形變方法的預設：不同模態用 MIND（強度 demons 與 B-spline 的互資訊會在沒動的地方變形），同模態用 demons。 */
export function suggestedMethod(fixed: string | null | undefined, moving: string | null | undefined): RegistrationMethod {
  return crossModality(fixed, moving) ? 'mind' : 'demons';
}

/** 不同模態卻選了 demons／B-spline → 提醒；其他 → null。 */
export function methodWarning(f: RegistrationForm, fixed: string | null | undefined, moving: string | null | undefined): string | null {
  if (f.type !== 'deformable' || f.method === 'mind' || !crossModality(fixed, moving)) return null;
  return t('兩組影像的模態不同（{a} 對 {b}）：demons 與 B-spline 會在沒有變形的地方拉動解剖（腦部 MR 對 CT 實測 7–19 mm），建議用 MIND', {
    a: (moving ?? '').toUpperCase(),
    b: (fixed ?? '').toUpperCase(),
  });
}

/** 送出前的檢查（後端也會檢查；這裡只擋明顯的）。null ＝ 可以送。 */
export function formProblem(f: RegistrationForm): string | null {
  if (!f.fixedSeriesId || !f.movingSeriesId) return t('要選 fixed 與 moving 兩組影像');
  if (f.fixedSeriesId === f.movingSeriesId) return t('fixed 與 moving 要是不同的影像');
  return null;
}

export interface TreStats {
  readonly n: number;
  readonly mean: number | null;
  readonly sd: number | null;
  readonly max: number | null;
  readonly p95: number | null;
}

export interface TreTable {
  readonly pairs: readonly { readonly measurement_id?: string | null; readonly label: string; readonly current?: number | null; readonly rigid?: number | null; readonly deformable?: number | null }[];
  readonly summary: Readonly<Record<string, TreStats>>;
}

export interface RegistrationResult {
  readonly type: RegistrationType;
  readonly matrix: readonly (readonly number[])[];
  readonly translation_mm: readonly number[];
  readonly rotation_deg: number;
  readonly rigid?: { readonly metric?: number; readonly iterations?: number; readonly seconds?: number; readonly device?: string; readonly initial?: string };
  readonly deformable?: {
    readonly method: string;
    readonly device: string;
    readonly seconds: number;
    readonly rms_before: number;
    readonly rms_after: number;
    readonly max_mm: number;
    readonly jacobian_min: number;
    readonly jacobian_negative_fraction: number;
    readonly grid_mm: number;
  };
  readonly landmarks?: TreTable;
  readonly device_info?: { readonly gpu: boolean; readonly name: string; readonly reason: string };
}

export interface RegistrationJob {
  readonly job_id: string;
  readonly status: 'queued' | 'running' | 'done' | 'failed';
  readonly phase: string;
  readonly percent: number;
  readonly error: string | null;
  readonly requested_at: string;
  readonly summary: { readonly type: RegistrationType; readonly method: string | null; readonly fixed_series_id: string; readonly moving_series_id: string; readonly region: string };
  readonly accepted: string | null;
  readonly registration?: RegistrationResult;
}

export interface RegistrationEntry {
  readonly registration_id: string;
  readonly kind: RegistrationType;
  /** `auto`（RT-Gaia 算的）、`dicom`（匯入的 REG）或其他來源。 */
  readonly source: string;
  readonly method: string | null;
  readonly label: string;
  readonly fixed_series_id: string | null;
  readonly moving_series_id: string | null;
  readonly fixed_frame_of_reference_uid: string;
  readonly moving_frame_of_reference_uid: string;
  readonly fixed_label: string;
  readonly moving_label: string;
  readonly created_at: string | null;
  readonly created_by: string | null;
  readonly metrics: { readonly deformable?: RegistrationResult['deformable'] | null; readonly rigid?: RegistrationResult['rigid'] | null };
  readonly translation_mm?: readonly number[];
  readonly rotation_deg?: number;
}

export function isActive(j: Pick<RegistrationJob, 'status'>): boolean {
  return j.status === 'queued' || j.status === 'running';
}

const PHASES: Readonly<Record<string, string>> = {
  rigid: msg('剛性'),
  resample: msg('重取樣'),
  deformable: msg('形變'),
  done: msg('完成'),
};

/** 「排隊中」「計算中：形變 62%」「完成」「失敗：…」「已取消」。 */
export function jobStatusText(j: Pick<RegistrationJob, 'status' | 'phase' | 'percent' | 'error'>): string {
  if (j.status === 'queued') return t('排隊中');
  if (j.status === 'running') {
    const phase = j.phase.startsWith('registering:') ? j.phase.slice('registering:'.length) : '';
    const label = PHASES[phase];
    return label ? t('計算中：{phase} {pct}%', { phase: t(label), pct: j.percent }) : t('計算中 {pct}%', { pct: j.percent });
  }
  if (j.status === 'done') return t('完成');
  if (j.error === 'cancelled') return t('已取消');
  return t('失敗：{msg}', { msg: j.error ?? '' });
}

const fmt = (v: number | null | undefined, digits: number): string => (v === null || v === undefined || !Number.isFinite(v) ? '—' : v.toFixed(digits));

/** 結果的指標（給表格）：剛性的位移／旋轉、互資訊；形變的 HU 均方根差（前 → 後）、最大位移、Jacobian。 */
/** 結果的指標列。`crossModality`：兩組影像模態不同 → 不列 HU 均方根差（MR 的強度不是 HU，差值沒有意義）。 */
export function metricRows(r: RegistrationResult, crossModality = false): { readonly label: string; readonly value: string; readonly warn?: boolean }[] {
  const rows: { label: string; value: string; warn?: boolean }[] = [
    { label: t('剛性：位移 (mm)'), value: r.translation_mm.map((v) => fmt(v, 1)).join(', ') },
    { label: t('剛性：旋轉'), value: `${fmt(r.rotation_deg, 2)}°` },
  ];
  if (r.rigid?.metric !== undefined) rows.push({ label: t('互資訊'), value: fmt(r.rigid.metric, 4) });
  const d = r.deformable;
  if (d) {
    if (!crossModality) rows.push({ label: t('HU 均方根差（前 → 後）'), value: `${fmt(d.rms_before, 1)} → ${fmt(d.rms_after, 1)}`, warn: d.rms_after >= d.rms_before });
    rows.push({ label: t('最大位移'), value: `${fmt(d.max_mm, 1)} mm` });
    rows.push({ label: t('Jacobian 最小值'), value: fmt(d.jacobian_min, 3), warn: d.jacobian_min <= 0 });
    rows.push({ label: t('摺疊（Jacobian ≤ 0）'), value: `${fmt(d.jacobian_negative_fraction * 100, 3)}%`, warn: d.jacobian_negative_fraction > 0 });
    rows.push({ label: t('方法／網格'), value: `${d.method} · ${fmt(d.grid_mm, 1)} mm · ${d.device} · ${fmt(d.seconds, 1)} s` });
  }
  return rows;
}

export interface TreRow {
  readonly label: string;
  readonly cells: readonly string[];
}

export const TRE_COLUMNS = ['current', 'rigid', 'deformable'] as const;

export function treColumnLabel(c: (typeof TRE_COLUMNS)[number]): string {
  return c === 'current' ? t('目前的對位') : c === 'rigid' ? t('剛性') : t('形變');
}

/** 地標 TRE 表：每一對一列（mm）＋ 平均／最大兩列；只列有資料的欄。 */
export function treTable(table: TreTable | undefined, thresholdMm: number): { readonly columns: readonly (typeof TRE_COLUMNS)[number][]; readonly rows: readonly TreRow[]; readonly over: readonly string[] } {
  if (!table || table.pairs.length === 0) return { columns: [], rows: [], over: [] };
  const columns = TRE_COLUMNS.filter((c) => table.summary[c] !== undefined);
  const rows: TreRow[] = table.pairs.map((p) => ({ label: p.label, cells: columns.map((c) => fmt(p[c], 2)) }));
  rows.push({ label: t('平均'), cells: columns.map((c) => fmt(table.summary[c]?.mean, 2)) });
  rows.push({ label: t('最大'), cells: columns.map((c) => fmt(table.summary[c]?.max, 2)) });
  const last = columns[columns.length - 1];
  const over = last === undefined ? [] : table.pairs.filter((p) => (p[last] ?? 0) > thresholdMm).map((p) => p.label);
  return { columns, rows, over };
}

export function overText(over: readonly string[], thresholdMm: number): string {
  return over.length === 0 ? '' : t('超過 {mm} mm：{list}', { mm: thresholdMm, list: joinList(over) });
}

/** 清單上一個配準的標題：「CBCT 2026-06-10 → CT 2026-06-01 · 形變（demons）」。 */
export function entryTitle(e: RegistrationEntry): string {
  const what = e.kind === 'deformable' ? (e.method ? t('形變（{m}）', { m: e.method }) : t('形變')) : t('剛性');
  const src = e.source === 'dicom' ? t('DICOM 匯入') : '';
  const pair = `${e.moving_label || '?'} → ${e.fixed_label || '?'}`;
  return [e.label || pair, what, src].filter((x) => x).join(' · ');
}

/** row-major 4×4（moving → fixed）→ wire 的 column-major 16 個值。 */
export function rowsToColumnMajor(m: readonly (readonly number[])[]): number[] {
  const out: number[] = [];
  for (let c = 0; c < 4; c += 1) for (let r = 0; r < 4; r += 1) out.push(m[r]![c]!);
  return out;
}

export interface FieldWire {
  readonly grid: { readonly size: readonly number[]; readonly spacing: readonly number[]; readonly origin: readonly number[]; readonly direction: readonly number[] };
  readonly frame_of_reference_uid: string;
  readonly data: string;
  readonly max_mm: number;
}

/** base64 的 float32 little endian → Float32Array（(z, y, x, 3)）；長度不對 → null。 */
export function decodeField(w: FieldWire): Float32Array | null {
  const bin = atob(w.data);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i += 1) bytes[i] = bin.charCodeAt(i);
  const n = (w.grid.size[0] ?? 0) * (w.grid.size[1] ?? 0) * (w.grid.size[2] ?? 0) * 3;
  if (bytes.length !== n * 4) return null;
  const view = new DataView(bytes.buffer);
  const out = new Float32Array(n);
  for (let i = 0; i < n; i += 1) out[i] = view.getFloat32(i * 4, true);
  return out;
}
