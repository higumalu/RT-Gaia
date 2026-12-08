"""剛性（6 自由度）／仿射（12 自由度）配準，GPU／CPU 同一份。

變換（fixed 世界 → moving 世界，跟 ITK 一樣）：T(x) ＝ A (x − c) ＋ c ＋ t，c ＝ fixed 影像的中心。
剛性 A ＝ R(θ)（θ 是旋轉向量），仿射 A 的 9 個元素都是參數。

* 多解析度：縮 4／2／1 倍（以最小間距為準）、高斯平滑 2／1／0 mm。
* 取樣：fixed（遮罩裡）的體素，每層最多 `MAX_SAMPLES` 個（固定種子的隨機子集 → 可重現）。
* 相似度：`mi`（Mattes 互資訊，不同模態、CBCT）、`ncc`（同模態、強度線性關係）、`mse`（同模態同刻度）。
  解析梯度：dS／dt ＝ Σ_s dS／dm_s · ∇M(T(x_s))，dS／dA ＝ Σ_s dS／dm_s · ∇M(T(x_s)) ⊗ (x_s − c)；
  剛性的 dS／dθ 用 R(θ) 對 θ 的數值導數（3×9，CPU）串接。
* 起點：給的變換（`given`）或強度質心對齊（`moments`）；之後在最粗的層窮舉平移
  （±`COARSE_RANGE_MM` 每 `COARSE_STEP_MM`，所有候選分幾批一起算）—— CBCT 視野只拍到一部分時質心會差好幾公分。
  給了變換時兩個起點都粗搜一次（給的變換的旋轉 ＋ 質心對齊的平移），取比較吻合的：病例的對位常常只是單位矩陣
  （沒有 REG 的第二組影像），兩台機器的原點差十幾公分，從那裡粗搜搆不到；使用者手動拉過的對位則照樣留著。
  比較時兩個起點用同一個有效樣本門檻（兩個起點裡較多的一半），重疊少的起點不會因為少數樣本的互資訊偏高而勝出；
  兩個粗搜停在差不多的地方（≤ 2 格）＝ 給的起點沒問題，就用給的（粗搜的格點上互資訊差一點點不算）。
* 最佳化：regular-step 梯度下降（參數以 mm 為尺度：旋轉、仿射 × 取樣點到中心的均方根距離）：沿正規化的梯度走
  一步，方向反轉時步長減半，步長 < `MIN_STEP_MM` 或到 `MAX_ITERATIONS` 停。
* 遮罩：fixed 遮罩外不取樣（粗搜平移例外：只用 moving 的遮罩）；落在 moving 遮罩外或 moving 影像外的樣本
  不算（有效樣本 < 25% → 這個位置不採用）。
* 只比兩邊都有拍到的部分：每一層開始時，fixed 的樣本只取照目前的變換落在 moving 範圍（moving 遮罩的外框外擴
  `OVERLAP_MARGIN_MM`）裡的 —— MR 只拍頭頂幾公分、CT 拍整顆頭時，整顆頭的樣本大多落在 MR 外，有效樣本不到 25%
  就整個放棄了。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from . import _field as fld
from ._backend import Backend
from ._metrics import MSE, NCC, MattesMI, robust_range

SHRINK = (4, 2, 1)
SMOOTH_MM = (2.0, 1.0, 0.0)
MAX_SAMPLES = 400_000
COARSE_SAMPLES = 30_000
SEED = 20261021
MAX_ITERATIONS = 200
MIN_STEP_MM = 0.005
RELAX = 0.5
COARSE_RANGE_MM = 48.0
COARSE_STEP_MM = 8.0
COARSE_BATCH_POINTS = 4_000_000
"""粗搜一批的取樣點數上限（候選數 × 樣本數；座標陣列 3 × 4 bytes × 這個數）。"""
OVERLAP_MARGIN_MM = 15.0
BINS = 50
COARSE_BINS = 32
MIN_VALID = 0.25
METRICS = ("mi", "ncc", "mse")


class RigidFailed(ValueError):
    """對比不夠、重疊太少。"""


@dataclass
class Prepared:
    xc: Any
    """(N, 3) fixed 樣本的世界座標 − c（float32，裝置上）。"""
    f: Any
    """(N,) fixed 樣本的強度。"""
    m_img: Any
    m_grad: Any
    """(3, z, y, x)：moving 沿 (k, j, i) 軸每 mm 的梯度。"""
    m_mask: Any
    m_w2i: np.ndarray
    """moving（這一層）世界 → 索引 (i, j, k)。"""
    m_dir: np.ndarray
    shape: tuple[int, int, int]
    metric: Any
    radius: float
    spacing_mm: float


@dataclass
class LevelLog:
    shrink: int
    samples: int
    iterations: int
    metric: float
    stop: str
    seconds: float
    history: list[float] = field(default_factory=list)


def _rotvec_matrix(theta: np.ndarray) -> np.ndarray:
    from scipy.spatial.transform import Rotation

    return Rotation.from_rotvec(np.asarray(theta, dtype=np.float64)).as_matrix()


def _rotvec_of(r: np.ndarray) -> np.ndarray:
    from scipy.spatial.transform import Rotation

    u, _s, vt = np.linalg.svd(r)
    rr = u @ vt
    if np.linalg.det(rr) < 0:
        u[:, -1] *= -1
        rr = u @ vt
    return Rotation.from_matrix(rr).as_rotvec()


def _dR(theta: np.ndarray) -> np.ndarray:
    """∂R／∂θ_k（3, 3, 3），中央差分。"""
    h = 1e-6
    out = np.empty((3, 3, 3))
    for k in range(3):
        e = np.zeros(3)
        e[k] = h
        out[k] = (_rotvec_matrix(theta + e) - _rotvec_matrix(theta - e)) / (2 * h)
    return out


class Transform:
    def __init__(self, dof: int, a: np.ndarray, t: np.ndarray, centre: np.ndarray):
        self.dof, self.c = dof, centre
        self.t = np.asarray(t, dtype=np.float64).copy()
        if dof == 6:
            self.theta = _rotvec_of(a)
        else:
            self.a = np.asarray(a, dtype=np.float64).copy()

    @property
    def A(self) -> np.ndarray:  # noqa: N802 - 數學符號
        return _rotvec_matrix(self.theta) if self.dof == 6 else self.a

    def params(self) -> np.ndarray:
        return np.concatenate([self.theta if self.dof == 6 else self.a.ravel(), self.t])

    def set(self, p: np.ndarray) -> None:
        if self.dof == 6:
            self.theta, self.t = p[:3].copy(), p[3:].copy()
        else:
            self.a, self.t = p[:9].reshape(3, 3).copy(), p[9:].copy()

    def chain(self, g_a: np.ndarray, g_t: np.ndarray) -> np.ndarray:
        if self.dof == 6:
            d = _dR(self.theta)
            return np.concatenate([[float((g_a * d[k]).sum()) for k in range(3)], g_t])
        return np.concatenate([g_a.ravel(), g_t])

    def fixed_to_moving(self) -> np.ndarray:
        m = np.eye(4)
        a = self.A
        m[:3, :3] = a
        m[:3, 3] = self.c + self.t - a @ self.c
        return m


def _centroid(arr: np.ndarray, grid: Any, mask: np.ndarray | None) -> np.ndarray:
    sel = mask.astype(bool) if mask is not None else np.ones(arr.shape, dtype=bool)
    if not sel.any():
        sel = np.ones(arr.shape, dtype=bool)
    v = arr[sel].astype(np.float64)
    w = np.clip(v - np.percentile(v, 1.0), 0.0, None)
    k, j, i = np.nonzero(sel)
    if w.sum() <= 0:
        w = np.ones_like(v)
    ijk = np.stack([(i * w).sum(), (j * w).sum(), (k * w).sum()]) / w.sum()
    return np.asarray(grid.index_to_world(ijk), dtype=np.float64)


def _level_grid_w2i(grid: Any, factors: tuple[int, int, int]) -> np.ndarray:
    """這一層（第 n 格 ＝ 原本第 n·f 格）的世界 → 索引 (i, j, k)。"""
    s = np.diag([factors[2], factors[1], factors[0], 1.0]).astype(np.float64)
    return np.linalg.inv(grid.index_to_world_matrix @ s)


def _moving_box(moving: np.ndarray, mgrid: Any, mask: np.ndarray | None) -> tuple[np.ndarray, np.ndarray]:
    """moving 的範圍（索引 (i, j, k)）：遮罩的外框（沒有遮罩 ＝ 整個影像）外擴 `OVERLAP_MARGIN_MM`。"""
    n = np.asarray(moving.shape[::-1], dtype=np.float64)
    lo, hi = np.zeros(3), n - 1
    if mask is not None and mask.any():
        k, j, i = (np.flatnonzero(mask.any(axis=ax)) for ax in ((1, 2), (0, 2), (0, 1)))
        lo, hi = np.array([i[0], j[0], k[0]], dtype=np.float64), np.array([i[-1], j[-1], k[-1]], dtype=np.float64)
    pad = OVERLAP_MARGIN_MM / np.asarray(mgrid.spacing, dtype=np.float64)
    return lo - pad, hi + pad


def _overlap(b: Backend, flv: fld.Level, fgrid: Any, f2m: np.ndarray, mgrid: Any,
             box: tuple[np.ndarray, np.ndarray]) -> Any:  # fmt: skip
    """這一層 fixed 的格點（(z, y, x) bool）照 `f2m` 落在 moving 的 `box` 裡的。"""
    xp = b.xp
    s = np.diag([flv.factors[2], flv.factors[1], flv.factors[0], 1.0])
    g = np.linalg.inv(mgrid.index_to_world_matrix) @ f2m @ fgrid.index_to_world_matrix @ s
    nz, ny, nx = flv.shape
    i = xp.arange(nx, dtype=xp.float32)[None, None, :]
    j = xp.arange(ny, dtype=xp.float32)[None, :, None]
    k = xp.arange(nz, dtype=xp.float32)[:, None, None]
    ok = xp.ones(flv.shape, dtype=bool)
    for a in range(3):
        v = float(g[a, 0]) * i + float(g[a, 1]) * j + float(g[a, 2]) * k + float(g[a, 3])
        ok &= (v >= float(box[0][a])) & (v <= float(box[1][a]))
    return ok


def _prepare(b: Backend, fixed: Any, fgrid: Any, fmask: Any, moving: Any, mgrid: Any, mmask: Any, shrink: int,
             smooth_mm: float, metric: str, bins: int, max_samples: int, centre: np.ndarray,
             ranges: dict[str, tuple[float, float]],
             overlap: tuple[np.ndarray, Any] | None = None) -> Prepared:  # fmt: skip
    """`overlap`：(fixed → moving 的 4×4, moving 的範圍)：fixed 只在落進 moving 範圍的地方取樣。"""
    xp = b.xp
    fsp, msp = fld.spacing_kji(fgrid), fld.spacing_kji(mgrid)
    flv = fld.make_level(tuple(fixed.shape), fsp, shrink)
    mlv = fld.make_level(tuple(moving.shape), msp, shrink)

    def smoothed(img: Any, sp: np.ndarray, lv: fld.Level) -> Any:
        sig = [max(smooth_mm / float(s), 0.5 * f if f > 1 else 0.0) for s, f in zip(sp, lv.factors, strict=True)]
        a = b.ndi.gaussian_filter(img, sig, mode="nearest") if smooth_mm > 0 or lv.factors != (1, 1, 1) else img
        fk, fj, fi = lv.factors
        return xp.ascontiguousarray(a[::fk, ::fj, ::fi])

    f_l = smoothed(fixed, fsp, flv)
    m_l = smoothed(moving, msp, mlv)
    fm = fld.downsample_mask(b, fmask, flv) if fmask is not None else None
    mm = fld.downsample_mask(b, mmask, mlv) if mmask is not None else None
    if overlap is not None:
        ov = _overlap(b, flv, fgrid, overlap[0], mgrid, overlap[1])
        ov = ov if fm is None else ov & (fm > 0)
        if int(ov.sum()) >= 64:
            fm = ov
    # fixed 樣本：遮罩裡的體素（固定種子取子集）
    flat = np.flatnonzero(b.numpy(fm)) if fm is not None else np.arange(int(np.prod(flv.shape)))
    if flat.size > max_samples:
        flat = np.sort(np.random.default_rng(SEED).choice(flat, size=max_samples, replace=False))
    if flat.size < 64:
        raise RigidFailed("fixed 的比對區域太小")
    k, j, i = np.unravel_index(flat, flv.shape)
    i2w = fgrid.index_to_world_matrix
    ijk = np.stack([i * flv.factors[2], j * flv.factors[1], k * flv.factors[0]], axis=1).astype(np.float64)
    world = ijk @ i2w[:3, :3].T + i2w[:3, 3]
    xc = world - centre
    fv = f_l.ravel()[b.asarray(flat, dtype=np.int64)]
    if metric == "mi":
        met: Any = MattesMI(b, fv, bins, ranges["fixed"], ranges["moving"])
    elif metric == "ncc":
        met = NCC(b, fv)
    else:
        met = MSE(b, fv, scale=max(float(xp.var(fv)), 1e-6))
    return Prepared(
        xc=b.asarray(xc), f=fv, m_img=m_l, m_grad=fld.gradient(b, m_l, mlv.spacing).astype(xp.float32),
        m_mask=mm, m_w2i=_level_grid_w2i(mgrid, mlv.factors), m_dir=np.asarray(mgrid.direction).reshape(3, 3),
        shape=mlv.shape, metric=met, radius=float(np.sqrt((xc**2).sum(axis=1).mean())) or 1.0,
        spacing_mm=float(np.max(flv.spacing)),
    )  # fmt: skip


def _evaluate(b: Backend, pr: Prepared, tf: Transform, *, grad: bool,
              min_valid: float = MIN_VALID) -> tuple[float, np.ndarray | None, float]:  # fmt: skip
    """回 (S, 參數梯度, 有效樣本比例)。"""
    xp = b.xp
    a = tf.A
    g3 = pr.m_w2i[:3, :3] @ a
    off = pr.m_w2i[:3, :3] @ (tf.c + tf.t) + pr.m_w2i[:3, 3]
    ijk = pr.xc @ b.asarray(g3.T) + b.asarray(off)
    coords = xp.stack([ijk[:, 2], ijk[:, 1], ijk[:, 0]])
    nz, ny, nx = pr.shape
    inside = ((coords[0] >= 0) & (coords[0] <= nz - 1) & (coords[1] >= 0) & (coords[1] <= ny - 1)
              & (coords[2] >= 0) & (coords[2] <= nx - 1))  # fmt: skip
    if pr.m_mask is not None:
        inside &= b.ndi.map_coordinates(pr.m_mask, coords, order=0, mode="constant", cval=0) > 0
    valid = inside.astype(xp.float32)
    frac = float(valid.mean())
    if frac < min_valid:
        return float("inf"), None, frac
    m = b.ndi.map_coordinates(pr.m_img, coords, order=1, mode="nearest")
    if not grad:
        return pr.metric.value(m, valid), None, frac
    s, dsdm = pr.metric.value_grad(m, valid)
    gk = [b.ndi.map_coordinates(pr.m_grad[c], coords, order=1, mode="nearest") for c in range(3)]
    g_ijk = xp.stack([gk[2], gk[1], gk[0]], axis=1)  # (N, 3) 沿 (i, j, k) 每 mm
    gw = g_ijk @ b.asarray(pr.m_dir.T)  # 世界座標的梯度
    q = gw * dsdm[:, None]
    g_t = b.numpy(q.sum(axis=0, dtype=xp.float64))
    g_a = b.numpy(q.astype(xp.float64).T @ pr.xc.astype(xp.float64))
    return s, tf.chain(g_a, g_t), frac


def _scales(tf: Transform, radius: float) -> np.ndarray:
    n = 3 if tf.dof == 6 else 9
    return np.concatenate([np.full(n, radius), np.ones(3)])


def _evaluate_shifts(b: Backend, pr: Prepared, tf: Transform, shifts: np.ndarray, need: float) -> np.ndarray:
    """目前的變換再平移 `shifts`（(S, 3) mm）的 S：一批一起取樣、一個直方圖 —— 幾千個候選不必一個一個同步
    （GPU 被別的工作佔著時，每次同步都要排隊）。有效樣本比例 < `need` → inf。"""
    xp = b.xp
    g3 = pr.m_w2i[:3, :3] @ tf.A
    off = pr.m_w2i[:3, :3] @ (tf.c + tf.t) + pr.m_w2i[:3, 3]
    ijk0 = pr.xc @ b.asarray(g3.T) + b.asarray(off)  # (N, 3)
    n_pts = int(ijk0.shape[0])
    nz, ny, nx = pr.shape
    out = np.empty(len(shifts))
    chunk = max(1, COARSE_BATCH_POINTS // max(1, n_pts))
    for s0 in range(0, len(shifts), chunk):
        d_ijk = b.asarray(shifts[s0 : s0 + chunk] @ pr.m_w2i[:3, :3].T)  # (S, 3) 索引的位移
        ijk = ijk0[None, :, :] + d_ijk[:, None, :]
        coords = xp.stack([ijk[..., 2], ijk[..., 1], ijk[..., 0]])  # (3, S, N)
        inside = ((coords[0] >= 0) & (coords[0] <= nz - 1) & (coords[1] >= 0) & (coords[1] <= ny - 1)
                  & (coords[2] >= 0) & (coords[2] <= nx - 1))  # fmt: skip
        if pr.m_mask is not None:
            inside &= b.ndi.map_coordinates(pr.m_mask, coords, order=0, mode="constant", cval=0) > 0
        valid = inside.astype(xp.float32)
        frac = b.numpy(valid.mean(axis=1))
        m = b.ndi.map_coordinates(pr.m_img, coords, order=1, mode="nearest")
        s = pr.metric.values(m, valid)
        out[s0 : s0 + chunk] = np.where(frac >= need, s, np.inf)
    return out


def _coarse_search(b: Backend, pr: Prepared, tf: Transform, need: float) -> dict[str, Any]:
    """`need`：有效樣本比例的門檻（fixed 不遮罩、含背景，所以相對起點的比例訂）。"""
    n = int(round(COARSE_RANGE_MM / COARSE_STEP_MM))
    start = tf.t.copy()
    s0, _g, frac0 = _evaluate(b, pr, tf, grad=False, min_valid=0.0)
    if frac0 < need:
        s0 = float("inf")
    steps = np.arange(-n, n + 1) * COARSE_STEP_MM
    dz, dy, dx = np.meshgrid(steps, steps, steps, indexing="ij")
    shifts = np.stack([dx.ravel(), dy.ravel(), dz.ravel()], axis=1)
    s = _evaluate_shifts(b, pr, tf, shifts, need)
    best = (s0, np.zeros(3))
    if np.isfinite(s).any():
        lo = float(np.min(s))
        if lo < s0 - 1e-9:
            # 一樣好（差 ≤ 1e-9）的取離起點近的（確定、不偏向窮舉的順序）
            tie = np.flatnonzero(s <= lo + 1e-9)
            k = int(tie[np.argmin(np.linalg.norm(shifts[tie], axis=1))])
            best = (float(s[k]), shifts[k])
    tf.t = start + best[1]
    return {"shift_mm": [round(float(v), 2) for v in best[1]], "metric_before": s0, "metric_after": best[0],
            "evaluations": len(shifts)}  # fmt: skip


def _optimise(b: Backend, pr: Prepared, tf: Transform, step0: float, progress: Any, frac0: float,
              frac1: float) -> LevelLog:  # fmt: skip
    t0 = time.time()
    scale = _scales(tf, pr.radius)
    step = step0
    prev_dir: np.ndarray | None = None
    history: list[float] = []
    stop = f"maximum iterations ({MAX_ITERATIONS})"
    s = float("inf")
    it = 0
    for it in range(1, MAX_ITERATIONS + 1):
        s, g, _frac = _evaluate(b, pr, tf, grad=True)
        if g is None or not np.isfinite(s):
            stop = "too few samples overlap the moving image"
            break
        history.append(s)
        gq = g / scale
        norm = float(np.linalg.norm(gq))
        if norm < 1e-12:
            stop = "gradient is zero"
            break
        d = gq / norm
        if prev_dir is not None and float(d @ prev_dir) < 0:
            step *= RELAX
        if step < MIN_STEP_MM:
            stop = f"step below {MIN_STEP_MM} mm"
            break
        tf.set(tf.params() - step * d / scale)
        prev_dir = d
        if progress is not None and it % 5 == 0:
            progress(frac0 + (frac1 - frac0) * min(1.0, it / MAX_ITERATIONS), "rigid")
    s_final = _evaluate(b, pr, tf, grad=False)[0]
    return LevelLog(shrink=0, samples=int(pr.xc.shape[0]), iterations=it, metric=float(s_final), stop=stop,
                    seconds=round(time.time() - t0, 3), history=history)  # fmt: skip


def run(b: Backend, fixed: np.ndarray, fgrid: Any, moving: np.ndarray, mgrid: Any, *, initial: np.ndarray | None,
        fixed_mask: np.ndarray | None, moving_mask: np.ndarray | None, metric: str, dof: int,
        progress: Any = None, coarse: bool = True) -> dict[str, Any]:  # fmt: skip
    """回 {matrix（moving 世界 → fixed 世界）, metric, iterations, stop, initial, levels, coarse}。"""
    if metric not in METRICS:
        raise ValueError(f"metric 要是 {'、'.join(METRICS)}（收到 {metric}）")
    if dof not in (6, 12):
        raise ValueError(f"dof 要是 6 或 12（收到 {dof}）")
    xp = b.xp
    f_arr = b.asarray(fixed)
    m_arr = b.asarray(moving)
    f_mask = b.asarray(fixed_mask, dtype=np.uint8) if fixed_mask is not None else None
    m_mask = b.asarray(moving_mask, dtype=np.uint8) if moving_mask is not None else None
    centre = np.asarray(fgrid.index_to_world([(s - 1) / 2.0 for s in fgrid.size]), dtype=np.float64)
    c_m, c_f = _centroid(moving, mgrid, moving_mask), _centroid(fixed, fgrid, fixed_mask)
    starts: dict[str, np.ndarray] = {}
    if initial is not None:
        starts["given"] = np.linalg.inv(np.asarray(initial, dtype=np.float64))
    f2m = starts["given"].copy() if starts else np.eye(4)
    f2m[:3, 3] = c_m - f2m[:3, :3] @ c_f  # fixed 的質心落在 moving 的質心
    starts["moments"] = f2m

    def transform(m: np.ndarray) -> Transform:
        return Transform(dof, m[:3, :3], m[:3, 3] + m[:3, :3] @ centre - centre, centre)

    how = next(iter(starts))
    tf = transform(starts[how])
    ranges = {}
    if metric == "mi":
        fsel = f_arr[f_mask > 0] if f_mask is not None and bool(f_mask.any()) else f_arr
        msel = m_arr[m_mask > 0] if m_mask is not None and bool(m_mask.any()) else m_arr
        ranges = {"fixed": robust_range(b, fsel), "moving": robust_range(b, msel)}
        f_arr = xp.clip(f_arr, *ranges["fixed"])
        m_arr = xp.clip(m_arr, *ranges["moving"])
    box = _moving_box(moving, mgrid, moving_mask)
    levels: list[LevelLog] = []
    coarse_log: dict[str, Any] | None = None
    n = len(SHRINK)
    for li, (shrink, smooth) in enumerate(zip(SHRINK, SMOOTH_MM, strict=True)):
        if coarse and li == 0 and COARSE_RANGE_MM > 0:
            # 粗搜只用 moving 的遮罩（扣掉視野外的填值）：兩邊都只剩身體時，平移到範圍邊上、兩個身體只剩一角
            # 重疊，少數樣本的互資訊反而最高
            pc = _prepare(b, f_arr, fgrid, None, m_arr, mgrid, m_mask, shrink, smooth, metric, COARSE_BINS,
                          COARSE_SAMPLES, centre, ranges)  # fmt: skip
            cands = {k: transform(m) for k, m in starts.items()}
            need = 0.5 * max(_evaluate(b, pc, t, grad=False, min_valid=0.0)[2] for t in cands.values())
            logs = {k: _coarse_search(b, pc, t, need) for k, t in cands.items()}
            how = min(logs, key=lambda k: logs[k]["metric_after"])  # 一樣好時照順序：給的優先
            if (
                how != "given"
                and "given" in cands
                and np.isfinite(logs["given"]["metric_after"])
                and float(np.linalg.norm(cands["given"].t - cands[how].t)) <= 2 * COARSE_STEP_MM
            ):
                how = "given"
            tf, coarse_log = cands[how], logs[how]
            if len(logs) > 1:
                coarse_log["starts"] = {k: lg["metric_after"] for k, lg in logs.items()}
            if progress is not None:
                progress(0.1, "rigid: coarse translation search")
        pr = _prepare(b, f_arr, fgrid, f_mask, m_arr, mgrid, m_mask, shrink, smooth, metric, BINS, MAX_SAMPLES,
                      centre, ranges, (tf.fixed_to_moving(), box))  # fmt: skip
        log = _optimise(b, pr, tf, 0.5 * pr.spacing_mm, progress, 0.1 + 0.9 * li / n, 0.1 + 0.9 * (li + 1) / n)
        log.shrink = shrink
        levels.append(log)
    if not all(np.isfinite(lv.metric) for lv in levels[-1:]):
        raise RigidFailed("影像重疊太少")
    f2m = tf.fixed_to_moving()
    return {
        "matrix": np.linalg.inv(f2m), "metric": levels[-1].metric, "iterations": sum(lv.iterations for lv in levels),
        "stop": levels[-1].stop, "initial": how, "levels": levels, "coarse": coarse_log,
    }  # fmt: skip
