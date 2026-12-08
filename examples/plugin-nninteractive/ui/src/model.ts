/**
 * nnInteractive 工具的純函式（不碰 DOM、不發請求；單元測試在 apps/viewer/tests/plugin-nninteractive-ui-model.test.ts）。
 *
 * 座標鏈：canvas 像素 →（宿主）primary 的 LPS mm →（frame group 的反變換）結構 FoR 的 LPS mm →（MaskGrid）索引 (i, j, k)。
 * 送給 plugin 的一律是 `(k, j, i)` 順序（跟 plugin 讀出來的陣列一樣）；區塊半開 `[[k0, k1], [j0, j1], [i0, i1]]`。
 */

export type Vec3 = readonly [number, number, number];
export type Box = [[number, number], [number, number], [number, number]];

export interface GridLike {
  readonly size: readonly [number, number, number];
  readonly spacing: readonly [number, number, number];
  readonly origin: readonly [number, number, number];
  /** row-major 3×3，第 c 欄是索引軸 c 的方向。 */
  readonly direction: readonly number[];
}

/** 送給 plugin 的 `params.mask_grid`。 */
export function gridWire(g: GridLike): { size: number[]; spacing: number[]; origin: number[]; direction: number[] } {
  return { size: [...g.size], spacing: [...g.spacing], origin: [...g.origin], direction: [...g.direction] };
}

/** primary 的 LPS → 結構 FoR 的 LPS（`toPrimary` 是 FoR → primary 的 column-major 4×4，剛體或仿射）。 */
export function primaryToFor(toPrimary: readonly number[], world: Vec3): [number, number, number] {
  const m = (r: number, c: number): number => toPrimary[c * 4 + r]!;
  const a = [
    [m(0, 0), m(0, 1), m(0, 2)],
    [m(1, 0), m(1, 1), m(1, 2)],
    [m(2, 0), m(2, 1), m(2, 2)],
  ];
  const d = [world[0] - m(0, 3), world[1] - m(1, 3), world[2] - m(2, 3)];
  const det =
    a[0]![0]! * (a[1]![1]! * a[2]![2]! - a[1]![2]! * a[2]![1]!) -
    a[0]![1]! * (a[1]![0]! * a[2]![2]! - a[1]![2]! * a[2]![0]!) +
    a[0]![2]! * (a[1]![0]! * a[2]![1]! - a[1]![1]! * a[2]![0]!);
  const out: [number, number, number] = [0, 0, 0];
  for (let c = 0; c < 3; c += 1) {
    // Cramer：把第 c 欄換成 d
    const b = a.map((row) => row.slice());
    for (let r = 0; r < 3; r += 1) b[r]![c] = d[r]!;
    out[c] =
      (b[0]![0]! * (b[1]![1]! * b[2]![2]! - b[1]![2]! * b[2]![1]!) -
        b[0]![1]! * (b[1]![0]! * b[2]![2]! - b[1]![2]! * b[2]![0]!) +
        b[0]![2]! * (b[1]![0]! * b[2]![1]! - b[1]![1]! * b[2]![0]!)) /
      det;
  }
  return out;
}

/** LPS（結構的 FoR）→ 連續索引 (i, j, k)。方向矩陣正交：反矩陣就是轉置。 */
export function worldToIjk(g: GridLike, world: Vec3): [number, number, number] {
  const d = [world[0] - g.origin[0], world[1] - g.origin[1], world[2] - g.origin[2]];
  const out: [number, number, number] = [0, 0, 0];
  for (let c = 0; c < 3; c += 1) {
    let s = 0;
    for (let r = 0; r < 3; r += 1) s += g.direction[r * 3 + c]! * d[r]!;
    out[c] = s / g.spacing[c]!;
  }
  return out;
}

/** 方向（LPS）→ 索引空間的單位方向（不含間距）。 */
function directionInIndex(g: GridLike, v: Vec3): [number, number, number] {
  const out: [number, number, number] = [0, 0, 0];
  for (let c = 0; c < 3; c += 1) {
    let s = 0;
    for (let r = 0; r < 3; r += 1) s += g.direction[r * 3 + c]! * v[r]!;
    out[c] = s;
  }
  return out;
}

/**
 * 切面跟哪一條索引軸垂直：回 `(k, j, i)` 陣列的軸（0 ＝ k、1 ＝ j、2 ＝ i）；斜切面 → null（框、套索、塗抹只能在一片上）。
 * `normalFor` 是結構 FoR 裡的切面法線。
 */
export function sliceAxis(g: GridLike, normalFor: Vec3): 0 | 1 | 2 | null {
  const n = directionInIndex(g, normalFor);
  const len = Math.hypot(n[0], n[1], n[2]) || 1;
  for (let c = 0; c < 3; c += 1) if (Math.abs(n[c]!) / len >= 0.999) return (2 - c) as 0 | 1 | 2;
  return null;
}

/** 連續索引 (i, j, k) → 陣列順序 (k, j, i)。 */
export function kjiOf(ijk: Vec3): [number, number, number] {
  return [ijk[2], ijk[1], ijk[0]];
}

/** 最近的體素；在網格外 → null。 */
export function voxelKji(g: GridLike, ijk: Vec3): [number, number, number] | null {
  const kji = kjiOf(ijk).map((v) => Math.round(v)) as [number, number, number];
  const sizeKji = [g.size[2], g.size[1], g.size[0]];
  return kji.every((v, a) => v >= 0 && v < sizeKji[a]!) ? kji : null;
}

function inPlane(axis: 0 | 1 | 2): [number, number] {
  return ([0, 1, 2].filter((a) => a !== axis) as [number, number]);
}

function sizeKji(g: GridLike): [number, number, number] {
  return [g.size[2], g.size[1], g.size[0]];
}

/**
 * 框：兩個角（連續 `(k, j, i)`）→ 一片上的區塊（切面那一軸取第一個角所在的那一片）；裁到網格裡，沒剩 → null。
 */
export function boxOnSlice(g: GridLike, axis: 0 | 1 | 2, a: Vec3, b: Vec3): Box | null {
  const n = sizeKji(g);
  const box: number[][] = [];
  for (let d = 0; d < 3; d += 1) {
    if (d === axis) {
      const s = Math.round(a[d]!);
      if (s < 0 || s >= n[d]!) return null;
      box.push([s, s + 1]);
    } else {
      const lo = Math.max(0, Math.round(Math.min(a[d]!, b[d]!)));
      const hi = Math.min(n[d]!, Math.round(Math.max(a[d]!, b[d]!)) + 1);
      if (hi <= lo) return null;
      box.push([lo, hi]);
    }
  }
  return box as Box;
}

/** 一片上的 2D 遮罩（`rows` 沿第一條平面軸、`cols` 沿第二條）→ 區塊 ＋ `(k, j, i)` 順序的體素。 */
function crop3d(axis: 0 | 1 | 2, slice: number, r0: number, c0: number, rows: number, cols: number, cells: Uint8Array): { box: Box; data: Uint8Array } {
  const [pa, pb] = inPlane(axis);
  const box: number[][] = [[0, 0], [0, 0], [0, 0]];
  box[axis] = [slice, slice + 1];
  box[pa] = [r0, r0 + rows];
  box[pb] = [c0, c0 + cols];
  // 平面軸照 (k, j, i) 的順序排，所以 2D 的 rows × cols 就是 3D 區塊去掉長度 1 的那一軸：C 順序一樣
  return { box: box as Box, data: cells };
}

/** 2D 的點（連續索引，沿兩條平面軸）的外框，裁到網格；沒剩 → null。 */
function frame2d(points: readonly (readonly [number, number])[], n0: number, n1: number, pad: number): [number, number, number, number] | null {
  let lo0 = Infinity;
  let lo1 = Infinity;
  let hi0 = -Infinity;
  let hi1 = -Infinity;
  for (const [a, b] of points) {
    lo0 = Math.min(lo0, a);
    hi0 = Math.max(hi0, a);
    lo1 = Math.min(lo1, b);
    hi1 = Math.max(hi1, b);
  }
  const r0 = Math.max(0, Math.floor(lo0 - pad));
  const c0 = Math.max(0, Math.floor(lo1 - pad));
  const r1 = Math.min(n0, Math.ceil(hi0 + pad) + 1);
  const c1 = Math.min(n1, Math.ceil(hi1 + pad) + 1);
  return r1 > r0 && c1 > c0 ? [r0, c0, r1 - r0, c1 - c0] : null;
}

/**
 * 套索：閉合多邊形（連續 `(k, j, i)` 的點，都在同一片）→ 填滿的遮罩（體素中心在多邊形裡，奇偶規則）。
 * 少於 3 點或全在網格外 → null。
 */
export function rasterizeLasso(g: GridLike, axis: 0 | 1 | 2, points: readonly Vec3[]): { box: Box; data: Uint8Array } | null {
  if (points.length < 3) return null;
  const [pa, pb] = inPlane(axis);
  const n = sizeKji(g);
  const slice = Math.round(points[0]![axis]!);
  if (slice < 0 || slice >= n[axis]!) return null;
  const poly = points.map((p) => [p[pa]!, p[pb]!] as const);
  const f = frame2d(poly, n[pa]!, n[pb]!, 0);
  if (f === null) return null;
  const [r0, c0, rows, cols] = f;
  const cells = new Uint8Array(rows * cols);
  // 每一列在中心線的上下各掃一次（奇偶規則）再取聯集：剛好落在水平邊上的那一列也算在裡面
  for (let r = 0; r < rows; r += 1) {
    for (const y of [r0 + r - 1e-6, r0 + r + 1e-6]) {
      // 這一列跟每條邊的交點（沿第二條平面軸）
      const xs: number[] = [];
      for (let e = 0; e < poly.length; e += 1) {
        const [ya, xa] = poly[e]!;
        const [yb, xb] = poly[(e + 1) % poly.length]!;
        if (ya <= y !== yb <= y) xs.push(xa + ((y - ya) * (xb - xa)) / (yb - ya));
      }
      xs.sort((p, q) => p - q);
      for (let s = 0; s + 1 < xs.length; s += 2) {
        const from = Math.max(0, Math.ceil(xs[s]! - c0 - 1e-6));
        const to = Math.min(cols - 1, Math.floor(xs[s + 1]! - c0 + 1e-6));
        for (let c = from; c <= to; c += 1) cells[r * cols + c] = 1;
      }
    }
  }
  return cells.some((v) => v) ? crop3d(axis, slice, r0, c0, rows, cols, cells) : null;
}

/**
 * 塗抹：一條折線（連續 `(k, j, i)`，同一片）→ 粗 `thickness` 格的線（沿線每 0.25 格蓋一個圓）。
 */
export function rasterizeScribble(g: GridLike, axis: 0 | 1 | 2, points: readonly Vec3[], thickness: number): { box: Box; data: Uint8Array } | null {
  if (points.length === 0) return null;
  const [pa, pb] = inPlane(axis);
  const n = sizeKji(g);
  const slice = Math.round(points[0]![axis]!);
  if (slice < 0 || slice >= n[axis]!) return null;
  const radius = Math.max(0.5, thickness / 2);
  const path = points.map((p) => [p[pa]!, p[pb]!] as const);
  const f = frame2d(path, n[pa]!, n[pb]!, radius);
  if (f === null) return null;
  const [r0, c0, rows, cols] = f;
  const cells = new Uint8Array(rows * cols);
  const stamp = (y: number, x: number): void => {
    for (let r = Math.max(0, Math.floor(y - radius - r0)); r <= Math.min(rows - 1, Math.ceil(y + radius - r0)); r += 1) {
      for (let c = Math.max(0, Math.floor(x - radius - c0)); c <= Math.min(cols - 1, Math.ceil(x + radius - c0)); c += 1) {
        if ((r0 + r - y) ** 2 + (c0 + c - x) ** 2 <= radius * radius) cells[r * cols + c] = 1;
      }
    }
  };
  stamp(path[0]![0], path[0]![1]);
  for (let s = 1; s < path.length; s += 1) {
    const [ya, xa] = path[s - 1]!;
    const [yb, xb] = path[s]!;
    const steps = Math.max(1, Math.ceil(Math.hypot(yb - ya, xb - xa) / 0.25));
    for (let t = 1; t <= steps; t += 1) stamp(ya + ((yb - ya) * t) / steps, xa + ((xb - xa) * t) / steps);
  }
  return cells.some((v) => v) ? crop3d(axis, slice, r0, c0, rows, cols, cells) : null;
}

// ── 線路格式：0／1 照 C 順序、每 8 格一個 byte、低位元在前，再 base64 ───────────
export function packBits(cells: Uint8Array): string {
  const bytes = new Uint8Array(Math.ceil(cells.length / 8));
  for (let i = 0; i < cells.length; i += 1) if (cells[i]) bytes[i >> 3]! |= 1 << (i & 7);
  let s = '';
  for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
  return btoa(s);
}

export function unpackBits(b64: string, n: number): Uint8Array {
  const raw = atob(b64);
  if (raw.length !== Math.ceil(n / 8)) throw new Error(`bits hold ${raw.length * 8} voxels, expected ${n}`);
  const out = new Uint8Array(n);
  for (let i = 0; i < n; i += 1) out[i] = (raw.charCodeAt(i >> 3) >> (i & 7)) & 1;
  return out;
}

export function boxVoxels(box: Box): number {
  return (box[0][1] - box[0][0]) * (box[1][1] - box[1][0]) * (box[2][1] - box[2][0]);
}

/** plugin 回的區塊 → 宿主的 `VoxelPatch`（`offsetIjk`／`sizeIjk` 是 (i, j, k)；資料本來就是 (k, j, i) 順序）。整塊覆寫。 */
export function patchOf(box: Box, data: Uint8Array): {
  offsetIjk: [number, number, number];
  sizeIjk: [number, number, number];
  data: Uint8Array;
  coverage: Uint8Array;
} {
  return {
    offsetIjk: [box[2][0], box[1][0], box[0][0]],
    sizeIjk: [box[2][1] - box[2][0], box[1][1] - box[1][0], box[0][1] - box[0][0]],
    data,
    coverage: new Uint8Array(data.length).fill(1),
  };
}

/** 結構目前的本地 mask（`readMask` 的結果）→ seed：裁到有內容的外框；空 → `{ box: null }`。 */
export function seedOf(mask: { offsetIjk: readonly number[]; sizeIjk: readonly number[]; voxels: Uint8Array } | null): { box: Box | null; bits: string } {
  if (mask === null) return { box: null, bits: '' };
  const [ni, nj, nk] = mask.sizeIjk as [number, number, number];
  let lo = [Infinity, Infinity, Infinity];
  let hi = [-1, -1, -1];
  for (let k = 0; k < nk; k += 1) {
    for (let j = 0; j < nj; j += 1) {
      const row = (k * nj + j) * ni;
      for (let i = 0; i < ni; i += 1) {
        if (!mask.voxels[row + i]) continue;
        lo = [Math.min(lo[0]!, k), Math.min(lo[1]!, j), Math.min(lo[2]!, i)];
        hi = [Math.max(hi[0]!, k), Math.max(hi[1]!, j), Math.max(hi[2]!, i)];
      }
    }
  }
  if (hi[0]! < 0) return { box: null, bits: '' };
  const size = [hi[0]! - lo[0]! + 1, hi[1]! - lo[1]! + 1, hi[2]! - lo[2]! + 1];
  const cells = new Uint8Array(size[0]! * size[1]! * size[2]!);
  for (let k = 0; k < size[0]!; k += 1) {
    for (let j = 0; j < size[1]!; j += 1) {
      const src = ((lo[0]! + k) * nj + lo[1]! + j) * ni + lo[2]!;
      cells.set(mask.voxels.subarray(src, src + size[2]!), (k * size[1]! + j) * size[2]!);
    }
  }
  const off = [mask.offsetIjk[2]!, mask.offsetIjk[1]!, mask.offsetIjk[0]!];
  const box: Box = [
    [off[0]! + lo[0]!, off[0]! + lo[0]! + size[0]!],
    [off[1]! + lo[1]!, off[1]! + lo[1]! + size[1]!],
    [off[2]! + lo[2]!, off[2]! + lo[2]! + size[2]!],
  ];
  return { box, bits: packBits(cells) };
}
