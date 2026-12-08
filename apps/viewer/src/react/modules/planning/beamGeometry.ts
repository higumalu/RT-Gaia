/**
 * 在影像上擺射束的幾何（純函式，零 React）—— 跟後端 `beam_geometry.py` 同一套 IEC 61217 示意幾何：
 *
 * * 射源（病人 LPS）＝ 等中心 ＋ P ·R_z(−床角) · R_y(機架角) · (0, 0, SAD)；P 是擺位 → LPS。
 * * 機架旋轉軸 ＝ P · R_z(−床角) · (0, 1, 0)：2D 格的法線跟它平行時，射束都在這張切面上，拖曳才有意義。
 * * 等中心、方向經後端給的 `lps_to_primary`（CT 的病人座標 → primary 世界座標）換到畫面的空間。
 *
 * 不處理機架俯仰、床的 pitch／roll（逆向計畫的射束也沒有）。
 */

import type { Vec3 } from '../../../core';
import type { ScenarioArc, ScenarioBeam } from './model';

/** `POST …/planning/beam-setup` 的回應。 */
export interface BeamSetup {
  readonly ct_series_id: string;
  /** 等中心（CT 的病人座標）；電子 → null（等中心在皮膚上，最佳化時才決定）。 */
  readonly isocenter_lps: readonly [number, number, number] | null;
  readonly isocenter_primary_mm: readonly [number, number, number] | null;
  readonly target_center_lps: readonly [number, number, number] | null;
  readonly target_center_primary_mm: readonly [number, number, number] | null;
  readonly patient_position: string;
  readonly supported_position: boolean;
  readonly sad_mm: number;
  /** 4 × 4（列優先）。 */
  readonly lps_to_primary: readonly (readonly number[])[];
  /** 情境沒寫射束時，最佳化會用的方向（臨床計畫的，或等角度 7 個）。 */
  readonly default_beams: readonly ScenarioBeam[];
  readonly default_arcs: readonly ScenarioArc[];
}

type M3 = readonly [readonly [number, number, number], readonly [number, number, number], readonly [number, number, number]];

/** 列 ＝ LPS 的 x、y、z；行 ＝ IEC fixed 的 X、Y、Z。 */
const PATIENT_TO_LPS: Readonly<Record<string, M3>> = {
  HFS: [[1, 0, 0], [0, 0, -1], [0, 1, 0]],
  FFS: [[-1, 0, 0], [0, 0, -1], [0, -1, 0]],
  HFP: [[-1, 0, 0], [0, 0, 1], [0, 1, 0]],
  FFP: [[1, 0, 0], [0, 0, 1], [0, -1, 0]],
};

const RAD = Math.PI / 180;

function mv(m: M3, v: readonly number[]): Vec3 {
  return [
    m[0][0] * v[0]! + m[0][1] * v[1]! + m[0][2] * v[2]!,
    m[1][0] * v[0]! + m[1][1] * v[1]! + m[1][2] * v[2]!,
    m[2][0] * v[0]! + m[2][1] * v[1]! + m[2][2] * v[2]!,
  ];
}

/** 繞 IEC +Z 轉 `deg`。 */
function rotZ(deg: number, v: Vec3): Vec3 {
  const c = Math.cos(deg * RAD);
  const s = Math.sin(deg * RAD);
  return [c * v[0] - s * v[1], s * v[0] + c * v[1], v[2]];
}

function positionMatrix(position: string): M3 {
  return PATIENT_TO_LPS[position] ?? PATIENT_TO_LPS.HFS!;
}

/** 等中心 → 射源的單位方向（病人 LPS）。 */
export function sourceDirLps(gantryDeg: number, couchDeg: number, position: string): Vec3 {
  const g = gantryDeg * RAD;
  return mv(positionMatrix(position), rotZ(-couchDeg, [Math.sin(g), 0, Math.cos(g)]));
}

/** 機架旋轉軸（病人 LPS）。 */
export function rotationAxisLps(couchDeg: number, position: string): Vec3 {
  return mv(positionMatrix(position), rotZ(-couchDeg, [0, 1, 0]));
}

/**
 * 等中心 → 某個方向（病人 LPS）對應的機架角（0 ≤ θ < 360）：方向先換回 IEC fixed（Pᵀ、再轉回床角），
 * θ ＝ atan2(X, Z)；沿旋轉軸的分量不管（投影到機架旋轉的平面上）。
 */
export function gantryFromDirLps(dir: readonly number[], couchDeg: number, position: string): number {
  const p = positionMatrix(position);
  const iec: Vec3 = [
    p[0][0] * dir[0]! + p[1][0] * dir[1]! + p[2][0] * dir[2]!,
    p[0][1] * dir[0]! + p[1][1] * dir[1]! + p[2][1] * dir[2]!,
    p[0][2] * dir[0]! + p[1][2] * dir[1]! + p[2][2] * dir[2]!,
  ];
  const v = rotZ(couchDeg, iec);
  const deg = Math.atan2(v[0], v[2]) / RAD;
  return normDeg(deg);
}

/** 角度收到 [0, 360)，四捨五入到 0.1°。 */
export function normDeg(deg: number): number {
  const d = Math.round((((deg % 360) + 360) % 360) * 10) / 10;
  return d >= 360 ? 0 : d;
}

/** 對齊到 `step` 度（0 ＝ 不對齊，只取到 1°）。 */
export function snapGantry(deg: number, step: number): number {
  const s = step > 0 ? step : 1;
  return normDeg(Math.round(deg / s) * s);
}

function rotationOf(setup: Pick<BeamSetup, 'lps_to_primary'>): M3 {
  const m = setup.lps_to_primary;
  return [
    [m[0]![0]!, m[0]![1]!, m[0]![2]!],
    [m[1]![0]!, m[1]![1]!, m[1]![2]!],
    [m[2]![0]!, m[2]![1]!, m[2]![2]!],
  ];
}

/** LPS 的方向 → primary（只轉、不平移）。 */
export function dirToPrimary(setup: Pick<BeamSetup, 'lps_to_primary'>, dir: readonly number[]): Vec3 {
  return mv(rotationOf(setup), dir);
}

/** primary 的方向 → LPS（3 × 3 的反矩陣；配準可能不是純旋轉）。 */
export function dirFromPrimary(setup: Pick<BeamSetup, 'lps_to_primary'>, dir: readonly number[]): Vec3 {
  const [[a, b, c], [d, e, f], [g, h, i]] = rotationOf(setup);
  const det = a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g);
  if (Math.abs(det) < 1e-12) return [dir[0]!, dir[1]!, dir[2]!];
  const inv: M3 = [
    [(e * i - f * h) / det, (c * h - b * i) / det, (b * f - c * e) / det],
    [(f * g - d * i) / det, (a * i - c * g) / det, (c * d - a * f) / det],
    [(d * h - e * g) / det, (b * g - a * h) / det, (a * e - b * d) / det],
  ];
  return mv(inv, dir);
}

/** 射束畫在哪裡：電子穿過 target 的中心（等中心在皮膚上），其他穿過等中心。 */
export function beamOrigin(setup: BeamSetup): Vec3 | null {
  const p = setup.isocenter_primary_mm ?? setup.target_center_primary_mm;
  return p ? [p[0], p[1], p[2]] : null;
}

/** 這個射束的射源（primary 世界座標）。 */
export function sourcePrimary(setup: BeamSetup, origin: Vec3, beam: Pick<ScenarioBeam, 'gantry_deg' | 'couch_deg'>, sad = setup.sad_mm): Vec3 {
  const d = dirToPrimary(setup, sourceDirLps(beam.gantry_deg, beam.couch_deg, setup.patient_position));
  return [origin[0] + d[0] * sad, origin[1] + d[1] * sad, origin[2] + d[2] * sad];
}

/** 機架旋轉軸（primary）。 */
export function rotationAxisPrimary(setup: BeamSetup, couchDeg: number): Vec3 {
  const a = dirToPrimary(setup, rotationAxisLps(couchDeg, setup.patient_position));
  const n = Math.hypot(a[0], a[1], a[2]) || 1;
  return [a[0] / n, a[1] / n, a[2] / n];
}

/** 2D 格的法線跟機架旋轉軸差不到這個（cos）才能拖曳 —— 跟計畫的弧刻度同一個門檻。 */
export const DRAG_PLANE_COS = 0.95;

export function inRotationPlane(setup: BeamSetup, couchDeg: number, normal: readonly number[]): boolean {
  const a = rotationAxisPrimary(setup, couchDeg);
  return Math.abs(a[0] * normal[0]! + a[1] * normal[1]! + a[2] * normal[2]!) >= DRAG_PLANE_COS;
}

/** 等中心 → 某一點（primary）的機架角。 */
export function gantryToward(setup: BeamSetup, origin: Vec3, world: readonly number[], couchDeg: number): number {
  const d = dirFromPrimary(setup, [world[0]! - origin[0], world[1]! - origin[1], world[2]! - origin[2]]);
  return gantryFromDirLps(d, couchDeg, setup.patient_position);
}

/** 弧走過的機架角（含起點與終點，每 `step` 度一個）。 */
export function arcAngles(arc: Pick<ScenarioArc, 'start_deg' | 'stop_deg' | 'direction'>, step = 5): number[] {
  const sign = arc.direction === 'ccw' ? -1 : 1;
  let span = sign * (arc.stop_deg - arc.start_deg);
  span = ((span % 360) + 360) % 360;
  if (span === 0) span = 360;
  const n = Math.max(1, Math.ceil(span / step));
  return Array.from({ length: n + 1 }, (_, k) => normDeg(arc.start_deg + (sign * span * k) / n));
}

/** 射束名稱：機架角三位數（`G045`）；跟現有的重複就加 `-2`、`-3`。 */
export function beamName(gantryDeg: number, taken: readonly string[]): string {
  const base = `G${String(Math.round(gantryDeg) % 360).padStart(3, '0')}`;
  if (!taken.includes(base)) return base;
  for (let k = 2; ; k += 1) if (!taken.includes(`${base}-${k}`)) return `${base}-${k}`;
}

/** 名稱是自動取的（`G045`、`G045-2`）→ 角度改了名稱跟著改；自己取的名稱不動。 */
export function isAutoName(name: string): boolean {
  return /^G\d{3}(-\d+)?$/.test(name);
}
