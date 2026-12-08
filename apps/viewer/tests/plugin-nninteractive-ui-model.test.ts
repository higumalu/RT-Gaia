/**
 * nnInteractive plugin 介面的純函式（examples/plugin-nninteractive/ui/src/model.ts）：座標鏈（旋轉的網格、次要 FoR）、
 * 切面對不對齊影像軸、框／套索／塗抹的點陣化、位元打包跟 plugin（numpy packbits little）一樣、回來的區塊變成 VoxelPatch、
 * 結構目前的 mask 變成 seed。
 */
import {
  boxOnSlice,
  kjiOf,
  packBits,
  patchOf,
  primaryToFor,
  rasterizeLasso,
  rasterizeScribble,
  seedOf,
  sliceAxis,
  unpackBits,
  voxelKji,
  worldToIjk,
  type GridLike,
} from '../../../examples/plugin-nninteractive/ui/src/model';

const AXIAL: GridLike = { size: [100, 80, 40], spacing: [1, 1, 2.5], origin: [-50, -40, -50], direction: [1, 0, 0, 0, 1, 0, 0, 0, 1] };
// 索引軸 i 沿 LPS 的 y、j 沿 −x、k 沿 z（轉 90°）
const ROTATED: GridLike = { size: [100, 80, 40], spacing: [1, 1, 2.5], origin: [10, 20, 30], direction: [0, -1, 0, 1, 0, 0, 0, 0, 1] };
const IDENTITY = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];

describe('nnInteractive 介面：座標鏈', () => {
  it('LPS → 索引（含旋轉的方向矩陣），四捨五入到體素', () => {
    expect(worldToIjk(AXIAL, [-50, -40, -50])).toEqual([0, 0, 0]);
    expect(worldToIjk(AXIAL, [0, 0, 0])).toEqual([50, 40, 20]);
    // ROTATED：世界 = origin + i·(0,1,0) + j·(−1,0,0) + k·(0,0,2.5)
    const w: [number, number, number] = [10 - 7, 20 + 5, 30 + 2.5 * 3];
    const ijk = worldToIjk(ROTATED, w);
    expect(ijk.map((v) => Math.round(v * 1e9) / 1e9)).toEqual([5, 7, 3]);
    expect(kjiOf(ijk)).toEqual([3, 7, 5]);
    expect(voxelKji(ROTATED, ijk)).toEqual([3, 7, 5]);
    expect(voxelKji(AXIAL, [-1, 0, 0])).toBeNull();
  });

  it('primary → 次要 FoR：反過來套 FoR → primary 的變換（column-major）', () => {
    // FoR → primary：繞 z 轉 90° 再平移 (10, 0, 5)
    const m = [0, 1, 0, 0, -1, 0, 0, 0, 0, 0, 1, 0, 10, 0, 5, 1];
    const p = primaryToFor(m, [10, 3, 5]); // primary 的 (10, 3, 5) ＝ FoR 的 (3, 0, 0)
    expect(p.map((v) => Math.round(v * 1e9) / 1e9)).toEqual([3, 0, 0]);
    expect(primaryToFor(IDENTITY, [1, 2, 3])).toEqual([1, 2, 3]);
  });

  it('切面要跟影像軸對齊才能畫框／套索／塗抹', () => {
    expect(sliceAxis(AXIAL, [0, 0, 1])).toBe(0); // 軸向 → k
    expect(sliceAxis(AXIAL, [0, 1, 0])).toBe(1); // 冠狀 → j
    expect(sliceAxis(AXIAL, [-1, 0, 0])).toBe(2); // 矢狀 → i
    expect(sliceAxis(AXIAL, [Math.SQRT1_2, 0, Math.SQRT1_2])).toBeNull();
    expect(sliceAxis(ROTATED, [1, 0, 0])).toBe(1); // 世界 x ＝ 索引 −j
  });
});

describe('nnInteractive 介面：提示的點陣化', () => {
  it('框：切面那一軸取一片，其他兩軸取兩角之間（含端點），裁到網格', () => {
    expect(boxOnSlice(AXIAL, 0, [10.4, 5, 7], [10.6, 2, 20])).toEqual([[10, 11], [2, 6], [7, 21]]);
    expect(boxOnSlice(AXIAL, 0, [10, -5, -5], [10, 3, 3])).toEqual([[10, 11], [0, 4], [0, 4]]);
    expect(boxOnSlice(AXIAL, 0, [99, 1, 1], [99, 3, 3])).toBeNull();
  });

  it('套索：填滿的多邊形（體素中心在裡面）', () => {
    // 軸向片 k = 4 上的正方形 j ∈ [10, 20]、i ∈ [30, 40] → 11 × 11 格
    const sq: [number, number, number][] = [[4, 10, 30], [4, 10, 40], [4, 20, 40], [4, 20, 30]];
    const r = rasterizeLasso(AXIAL, 0, sq)!;
    expect(r.box).toEqual([[4, 5], [10, 21], [30, 41]]);
    expect(r.data.reduce((a, b) => a + b, 0)).toBe(121);
    // 三角形：大約一半
    const tri = rasterizeLasso(AXIAL, 0, [[4, 0, 0], [4, 0, 20], [4, 20, 0]])!;
    const n = tri.data.reduce((a, b) => a + b, 0);
    expect(n).toBeGreaterThan(200);
    expect(n).toBeLessThan(242);
    expect(rasterizeLasso(AXIAL, 0, [[4, 1, 1], [4, 2, 2]])).toBeNull();
  });

  it('套索在冠狀切面上：區塊的 j 只有一格，資料照 (k, j, i) 順序', () => {
    const r = rasterizeLasso(AXIAL, 1, [[2, 7, 3], [2, 7, 5], [4, 7, 5], [4, 7, 3]])!;
    expect(r.box).toEqual([[2, 5], [7, 8], [3, 6]]);
    expect(Array.from(r.data)).toEqual(new Array(9).fill(1));
  });

  it('塗抹：粗 2 格的線，沿線連續、不出網格', () => {
    const r = rasterizeScribble(AXIAL, 0, [[4, 10, 10], [4, 10, 30]], 2)!;
    expect(r.box[0]).toEqual([4, 5]);
    const cols = r.box[2][1] - r.box[2][0];
    const rows = r.box[1][1] - r.box[1][0];
    // 線上每一格（j = 10、i = 10..30）都有
    for (let i = 10; i <= 30; i += 1) expect(r.data[(10 - r.box[1][0]) * cols + (i - r.box[2][0])]).toBe(1);
    expect(rows).toBeLessThanOrEqual(5);
    const edge = rasterizeScribble(AXIAL, 0, [[4, 0, 0]], 2)!;
    expect(edge.box[1][0]).toBe(0);
    expect(edge.box[2][0]).toBe(0);
  });
});

describe('nnInteractive 介面：線路格式', () => {
  it('打包跟 numpy.packbits(bitorder="little") 一樣，來回不變', () => {
    // numpy：packbits([1,0,0,0,0,0,0,0, 1,1], bitorder='little') → [1, 3] → base64 "AQM="
    expect(packBits(Uint8Array.from([1, 0, 0, 0, 0, 0, 0, 0, 1, 1]))).toBe('AQM=');
    const cells = Uint8Array.from({ length: 1000 }, (_, i) => (i * 7) % 3 === 0 ? 1 : 0);
    expect(Array.from(unpackBits(packBits(cells), 1000))).toEqual(Array.from(cells));
    expect(() => unpackBits('AQM=', 100)).toThrow();
  });

  it('回來的區塊 → VoxelPatch：offset／size 換成 (i, j, k)，整塊覆寫', () => {
    const p = patchOf([[3, 5], [10, 13], [20, 24]], new Uint8Array(24));
    expect(p.offsetIjk).toEqual([20, 10, 3]);
    expect(p.sizeIjk).toEqual([4, 3, 2]);
    expect(p.coverage.every((v) => v === 1)).toBe(true);
  });

  it('結構目前的 mask → seed：裁到有內容的外框；空的或沒載入 → box null', () => {
    // 本地 mask 的區塊：offset (i, j, k) = (10, 20, 30)，大小 4 × 3 × 2；只有 (k=1, j=2, i=3) 一格
    const voxels = new Uint8Array(24);
    voxels[(1 * 3 + 2) * 4 + 3] = 1;
    const s = seedOf({ offsetIjk: [10, 20, 30], sizeIjk: [4, 3, 2], voxels });
    expect(s.box).toEqual([[31, 32], [22, 23], [13, 14]]);
    expect(Array.from(unpackBits(s.bits, 1))).toEqual([1]);
    expect(seedOf({ offsetIjk: [0, 0, 0], sizeIjk: [2, 2, 2], voxels: new Uint8Array(8) }).box).toBeNull();
    expect(seedOf(null).box).toBeNull();
  });
});
