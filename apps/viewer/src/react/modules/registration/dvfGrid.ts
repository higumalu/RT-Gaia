/**
 * 變形網格線（形變配準的顯示）：切面上每隔 `spacingMm` 一條規則的網格線，線上的每一點 x 畫在 x ＋ u(x)
 * （u 投影到切面上；它在 moving 影像裡的位置，剛性部分之後）—— 網格彎的地方就是形變的地方。純邏輯，零 React。
 *
 * 位移場來自 `GET …/registrations/{id}/field`（粗網格，fixed 的空間）；切面的座標是 primary 的世界座標，
 * 經 fixed 的 `transformToPrimary` 換過去。場外（或 NaN）的點不畫（線在那裡斷開）。
 */

import type { Mat16, Vec3, ViewReference } from '../../../core';
import { applyMat16, cross3, mat16Inverse } from '../../../core';

export interface DvfField {
  /** (i, j, k) 的格數。 */
  readonly size: readonly [number, number, number];
  readonly spacing: readonly [number, number, number];
  readonly origin: readonly [number, number, number];
  /** row-major 3×3，第 c 欄 ＝ 第 c 個索引軸的方向。 */
  readonly direction: readonly number[];
  /** (z, y, x, 3) mm。 */
  readonly data: Float32Array;
}

/** fixed 世界的點上的位移（三線性）；場外或 NaN → null。 */
export function sampleField(f: DvfField, w: Vec3): [number, number, number] | null {
  const d = f.direction;
  const r = [w[0] - f.origin[0], w[1] - f.origin[1], w[2] - f.origin[2]];
  // 索引 ＝ Dᵀ (w − origin) ／ spacing（方向矩陣正交）
  const fi = (d[0]! * r[0]! + d[3]! * r[1]! + d[6]! * r[2]!) / f.spacing[0];
  const fj = (d[1]! * r[0]! + d[4]! * r[1]! + d[7]! * r[2]!) / f.spacing[1];
  const fk = (d[2]! * r[0]! + d[5]! * r[1]! + d[8]! * r[2]!) / f.spacing[2];
  const [nx, ny, nz] = f.size;
  const eps = 1e-6;
  if (fi < -eps || fj < -eps || fk < -eps || fi > nx - 1 + eps || fj > ny - 1 + eps || fk > nz - 1 + eps) return null;
  const i0 = Math.min(Math.max(Math.floor(fi), 0), Math.max(nx - 2, 0));
  const j0 = Math.min(Math.max(Math.floor(fj), 0), Math.max(ny - 2, 0));
  const k0 = Math.min(Math.max(Math.floor(fk), 0), Math.max(nz - 2, 0));
  const ti = nx > 1 ? fi - i0 : 0;
  const tj = ny > 1 ? fj - j0 : 0;
  const tk = nz > 1 ? fk - k0 : 0;
  const out: [number, number, number] = [0, 0, 0];
  for (let dk = 0; dk <= 1; dk += 1) {
    const wk = dk ? tk : 1 - tk;
    if (wk === 0) continue;
    const k = Math.min(k0 + dk, nz - 1);
    for (let dj = 0; dj <= 1; dj += 1) {
      const wj = dj ? tj : 1 - tj;
      if (wj === 0) continue;
      const j = Math.min(j0 + dj, ny - 1);
      for (let di = 0; di <= 1; di += 1) {
        const wi = di ? ti : 1 - ti;
        if (wi === 0) continue;
        const i = Math.min(i0 + di, nx - 1);
        const at = ((k * ny + j) * nx + i) * 3;
        const wgt = wi * wj * wk;
        for (let c = 0; c < 3; c += 1) {
          const v = f.data[at + c]!;
          if (Number.isNaN(v)) return null;
          out[c] = out[c]! + wgt * v;
        }
      }
    }
  }
  return out;
}

function corners(f: DvfField): Vec3[] {
  const d = f.direction;
  const out: Vec3[] = [];
  for (const a of [0, f.size[0] - 1])
    for (const b of [0, f.size[1] - 1])
      for (const c of [0, f.size[2] - 1]) {
        const x = a * f.spacing[0];
        const y = b * f.spacing[1];
        const z = c * f.spacing[2];
        out.push([f.origin[0] + d[0]! * x + d[1]! * y + d[2]! * z, f.origin[1] + d[3]! * x + d[4]! * y + d[5]! * z, f.origin[2] + d[6]! * x + d[7]! * y + d[8]! * z]);
      }
  return out;
}

const dot = (a: Vec3, b: Vec3): number => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];

export interface GridLineOptions {
  /** 網格線的間距（mm）。 */
  readonly spacingMm?: number;
  /** 線上取樣的間距（mm）。 */
  readonly stepMm?: number;
  /** 最多幾條線（每個方向）：太密就放大間距。 */
  readonly maxLines?: number;
}

/**
 * 這個切面（`camera`，primary 世界）上的變形網格線：回 primary 世界座標的折線（每條至少 2 點）。
 * 線的位置錨在世界座標的整數倍上（捲動切面時不會跟著跳）。切面不經過位移場 → 空陣列。
 */
export function warpedGridLines(f: DvfField, fixedToPrimary: Mat16, camera: ViewReference, opts: GridLineOptions = {}): Vec3[][] {
  const right = cross3(camera.viewUp, camera.viewPlaneNormal);
  const up: Vec3 = camera.viewUp;
  const normal: Vec3 = camera.viewPlaneNormal;
  const o = camera.planeOrigin;
  const toFixed = mat16Inverse(fixedToPrimary);
  // 位移場的外框在切面座標（right、up）上的範圍；切面離外框太遠 → 沒有線
  const cs = corners(f).map((c) => applyMat16(fixedToPrimary, c));
  const along = cs.map((c) => dot(c, normal) - dot(o, normal));
  if (Math.min(...along) > 1e-6 || Math.max(...along) < -1e-6) return [];
  const sr = cs.map((c) => dot(c, right));
  const su = cs.map((c) => dot(c, up));
  const lo: [number, number] = [Math.min(...sr), Math.min(...su)];
  const hi: [number, number] = [Math.max(...sr), Math.max(...su)];
  const maxLines = opts.maxLines ?? 60;
  let spacing = opts.spacingMm ?? 10;
  while ((hi[0] - lo[0]) / spacing > maxLines || (hi[1] - lo[1]) / spacing > maxLines) spacing *= 2;
  const step = Math.min(opts.stepMm ?? spacing / 4, spacing);
  const or = dot(o, right);
  const ou = dot(o, up);
  // 切面座標 (a, b) → primary 世界
  const at = (a: number, b: number): Vec3 => [o[0] + right[0] * (a - or) + up[0] * (b - ou), o[1] + right[1] * (a - or) + up[1] * (b - ou), o[2] + right[2] * (a - or) + up[2] * (b - ou)];
  const lin = (u: Vec3): Vec3 => {
    const m = fixedToPrimary; // column-major：只取 3×3
    return [m[0]! * u[0] + m[4]! * u[1] + m[8]! * u[2], m[1]! * u[0] + m[5]! * u[1] + m[9]! * u[2], m[2]! * u[0] + m[6]! * u[1] + m[10]! * u[2]];
  };
  const lines: Vec3[][] = [];
  const trace = (fixedCoord: number, axis: 0 | 1): void => {
    const [from, to] = axis === 0 ? [lo[1], hi[1]] : [lo[0], hi[0]];
    let cur: Vec3[] = [];
    for (let s = from; s <= to + 1e-6; s += step) {
      const p = axis === 0 ? at(fixedCoord, s) : at(s, fixedCoord);
      const u = sampleField(f, applyMat16(toFixed, p));
      if (u === null) {
        if (cur.length >= 2) lines.push(cur);
        cur = [];
        continue;
      }
      const du = lin(u);
      cur.push([p[0] + du[0], p[1] + du[1], p[2] + du[2]]);
    }
    if (cur.length >= 2) lines.push(cur);
  };
  for (let a = Math.ceil(lo[0] / spacing) * spacing; a <= hi[0] + 1e-6; a += spacing) trace(a, 0);
  for (let b = Math.ceil(lo[1] / spacing) * spacing; b <= hi[1] + 1e-6; b += spacing) trace(b, 1);
  return lines;
}

/** 線上的位移大小（mm）的最大值（圖例用）。 */
export function maxDisplacement(f: DvfField): number {
  let m = 0;
  for (let i = 0; i < f.data.length; i += 3) {
    const v = Math.hypot(f.data[i]!, f.data[i + 1]!, f.data[i + 2]!);
    if (Number.isFinite(v) && v > m) m = v;
  }
  return m;
}
