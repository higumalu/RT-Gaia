"""結構的取樣點：在這些點上評估條件，點的劑量用周圍 8 個計算體素三線性內插 —— 跟檢視器的 DVH 同一個算法。

計算網格（2.5–5 mm）的體素中心跟結構的邊界差到半個體素。只用體素中心評估條件的話，小靶區邊緣那一圈（劑量陡降的
地方）根本沒被看到：一個 SRS 的病例最佳化報 D95 20 Gy，檢視器用 CT 解析度的結構算出來只有 15.7 Gy。

兩種形式（`sub`）：

* **點**（優先）：`(n, 4)` 或 `(n, 5)` float32 —— 前三欄是點在計算網格的連續索引（依 (k, j, i)），第四欄是每個點
  代表的體積（cc），第五欄（有的話）是抽樣間隔。點就是結構在它自己網格（CT 解析度）上的每個體素中心，所以評估的就是
  檢視器 DVH 用的那些點；很薄的結構（只有一兩張切片的淋巴結、視交叉）也不會落在取樣點之間。
* **抽樣過的大結構**（身體）：每軸每 s 個體素取一個，壓到 `MAX_POINTS` 以下（每個點代表的體積照比例放大，第五欄
  ＝ s）。檢視器沒有抽樣，平均、Vx 照樣準，但熱點會落在點之間（頭腳方向 3 mm 的 CT 每 9 mm 才一張）：一個胸腔的
  計畫點上的 D0.03cc 124.8 Gy，檢視器那一組點 136 Gy。所以最大劑量另外看計算網格每個體素的 2 × 2 × 2 個子取樣點
  （`peak_near_max`，跟檢視器差 1–2 Gy），而且不低於它裡面的結構（`inside`：檢視器的點包含它們的點；子取樣點
  不一定剛好落在尖峰上，同一個計畫 137.8 對 PTV 的 144.4 Gy）；最佳化的最大劑量項用體素中心。不直接取體素中心的最大值：
  單一體素的 Monte Carlo 雜訊尖峰會比檢視器高好幾 Gy（同一個計畫 148 Gy）。
* **位元**（舊封包）：`(k, j, i)` uint8，每個計算體素 2 × 2 × 2 個子取樣點，第 b 個位元 ＝ 第 b 個點在結構裡；點的
  位置 ＝ 體素中心 ＋ `OFFSETS[b]`；超過上限的照舊用體素中心。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

OFFSETS = np.array([[dx, dy, dz] for dx in (-0.25, 0.25) for dy in (-0.25, 0.25) for dz in (-0.25, 0.25)])
"""第 b 個子取樣點相對體素中心的位移（索引單位，依 (i, j, k)）；b ＝ 4·ix ＋ 2·iy ＋ iz。"""
MAX_POINTS = 400_000


def is_points(sub: np.ndarray) -> bool:
    return sub.ndim == 2


def count(sub: np.ndarray | None) -> int:
    """取樣點的個數。"""
    if sub is None or not sub.size:
        return 0
    if is_points(sub):
        return len(sub)
    if not sub.any():
        return 0
    return int(np.unpackbits(sub[sub > 0].astype(np.uint8)).sum())


def point_cc(sub: np.ndarray, voxel_cc: float) -> float:
    """每個點代表的體積（cc）：點的形式記在第四欄；位元 ＝ 計算體素的 1/8。"""
    if is_points(sub) and len(sub):
        return float(sub[0, 3])
    return voxel_cc / 8


def coarse(sub: np.ndarray | None) -> bool:
    """點是抽樣過的（第五欄的間隔 > 1）：熱點可能落在點之間。"""
    return sub is not None and is_points(sub) and sub.shape[1] > 4 and len(sub) > 0 and float(sub[0, 4]) > 1


def usable(sub: np.ndarray | None) -> bool:
    """有子取樣點、而且不會太多。"""
    return 0 < count(sub) <= MAX_POINTS


def points(sub: np.ndarray, shape: tuple[int, ...] | None = None) -> tuple[np.ndarray, np.ndarray]:
    """`sub` → (點的連續索引 (n, 3)，依 (k, j, i)；每個點所在體素的扁平索引 (n,))。點的形式要給計算網格的 `shape`。"""
    if is_points(sub):
        if shape is None:
            raise ValueError("點的形式要給計算網格的形狀")
        pts = sub[:, :3].astype(np.float64)
        home = np.clip(np.rint(pts), 0, np.array(shape) - 1).astype(np.int64)
        return pts, np.ravel_multi_index((home[:, 0], home[:, 1], home[:, 2]), shape)
    kk, jj, ii = np.nonzero(sub)
    bits = sub[kk, jj, ii]
    flat = np.ravel_multi_index((kk, jj, ii), sub.shape)
    out, home = [], []
    for b in range(8):
        sel = (bits >> b) & 1 == 1
        if not sel.any():
            continue
        dx, dy, dz = OFFSETS[b]
        out.append(np.stack([kk[sel] + dz, jj[sel] + dy, ii[sel] + dx], axis=1))
        home.append(flat[sel])
    if not out:
        return np.zeros((0, 3)), np.zeros(0, dtype=np.int64)
    return np.concatenate(out), np.concatenate(home)


def corners(pts: np.ndarray, shape: tuple[int, ...]) -> tuple[np.ndarray, np.ndarray]:
    """三線性內插：每個點的 8 個鄰居（扁平索引 (n, 8)）與權重 (n, 8)。網格外的點夾到邊上。"""
    size = np.array(shape, dtype=np.float64)
    p = np.clip(pts, 0, size - 1)
    i0 = np.floor(p).astype(np.int64)
    i1 = np.minimum(i0 + 1, (size - 1).astype(np.int64))
    f = p - i0
    idx, w = [], []
    for ck, wk in ((i0[:, 0], 1 - f[:, 0]), (i1[:, 0], f[:, 0])):
        for cj, wj in ((i0[:, 1], 1 - f[:, 1]), (i1[:, 1], f[:, 1])):
            for ci, wi in ((i0[:, 2], 1 - f[:, 2]), (i1[:, 2], f[:, 2])):
                idx.append(np.ravel_multi_index((ck, cj, ci), shape))
                w.append(wk * wj * wi)
    return np.stack(idx, axis=1), np.stack(w, axis=1)


def neighbours(sub: np.ndarray, shape: tuple[int, ...] | None = None) -> np.ndarray:
    """內插會用到的計算體素（bool，網格形狀）：要放進最佳化的體素（VOI）。"""
    shape = tuple(shape or sub.shape)
    idx, _w = corners(points(sub, shape)[0], shape)
    out = np.zeros(int(np.prod(shape)), dtype=bool)
    out[idx.ravel()] = True
    return out.reshape(shape)


@dataclass
class Sampler:
    """一個結構的子取樣點在 VOI 劑量上的內插：d_點 ＝ W · d_VOI（`spmv.DetCSR`）；梯度 ＝ Wᵀ · g。"""

    W: Any
    WT: Any
    n: int
    home_flat: np.ndarray
    """每個點所在的計算體素（扁平索引；SIB 的「離更高劑量的 target 夠遠」用）。"""
    point_cc: float
    peak: Peak | None = None
    """抽樣過的大結構：最大劑量另外在計算網格的子取樣點上看（`Peak`）。"""

    def take(self, dose: Any) -> Any:
        return self.W @ dose

    def take_known(self, dose: Any) -> Any:
        """NaN（空氣）不參與：權重只算有值的鄰居（跟檢視器一樣）；鄰居都沒有值 → NaN（這個點不算，不是 0 Gy）。"""
        import cupy as cp

        ok = cp.isfinite(dose)
        num = self.W @ cp.where(ok, dose, 0).astype(cp.float32)
        den = self.W @ ok.astype(cp.float32)
        return cp.where(den > 1e-6, num / cp.maximum(den, 1e-6), cp.nan)

    def put(self, g: Any) -> Any:
        return self.WT @ g

    def subset(self, keep: np.ndarray) -> Sampler:
        import cupy as cp

        from .spmv import DetCSR

        sel = cp.asarray(np.flatnonzero(keep))
        _ip, indices, data = self.W._store.arrays()
        idx = indices.reshape(-1, 8)[sel].ravel()
        w = data.reshape(-1, 8)[sel].ravel()
        W = DetCSR.from_arrays(cp.arange(0, 8 * len(sel) + 1, 8, dtype=cp.int64), idx, w, (len(sel), self.W.shape[1]))
        return Sampler(W=W, WT=W.T, n=len(sel), home_flat=self.home_flat[cp.asnumpy(sel)], point_cc=self.point_cc)


def build(sub: np.ndarray, pos: np.ndarray, n_voi: int, voxel_cc: float,
          shape: tuple[int, ...] | None = None) -> Sampler:  # fmt: skip
    """`pos`：計算網格扁平索引 → VOI 的列（−1 ＝ 不在 VOI；鄰居要先放進 VOI，見 `neighbours`）。"""
    import cupy as cp

    from .spmv import DetCSR

    shape = tuple(shape or sub.shape)
    pts, home = points(sub, shape)
    idx, w = corners(pts, shape)
    cols = pos[idx]
    if (cols < 0).any():
        raise ValueError("子取樣點的鄰居不在最佳化的體素裡")
    n = len(pts)
    # 每個點 8 個角（三線性內插）；轉置（梯度往回送）共用同一份資料
    W = DetCSR.from_arrays(cp.arange(0, 8 * n + 1, 8, dtype=cp.int64), cp.asarray(cols.ravel(), dtype=cp.int32),
                           cp.asarray(w.ravel(), dtype=cp.float32), (n, n_voi))  # fmt: skip
    return Sampler(W=W, WT=W.T, n=n, home_flat=home, point_cc=point_cc(sub, voxel_cc))


def sample_numpy(dose: np.ndarray, sub: np.ndarray) -> np.ndarray:
    """CPU 版的取樣點劑量（導航的即時評估用）；NaN 鄰居不參與，鄰居都是空氣的點 → NaN（不算）。"""
    idx, w = corners(points(sub, dose.shape)[0], dose.shape)
    v = dose.ravel()[idx].astype(np.float64)
    ok = np.isfinite(v)
    den = (w * ok).sum(axis=1)
    num = (np.where(ok, v, 0.0) * w).sum(axis=1)
    return np.where(den > 1e-12, num / np.maximum(den, 1e-12), np.nan)


def peak_near_max(dose: np.ndarray, mask: np.ndarray, voxel_cc: float, cc: float, floor: float) -> float:
    """結構在計算網格每個體素的 2 × 2 × 2 個子取樣點（三線性內插，NaN 鄰居不參與）上的 D_cc（cc ≤ 0 ＝ 最大值）。
    只算可能比 `floor` 高的點：一個點的值是 8 個鄰居體素的加權平均，比 `floor` 高 → 它所在體素的 3 × 3 × 3 鄰域裡
    有體素中心比 `floor` 高。所以結果 ≥ `floor` 時是準的，比 `floor` 低時只表示「不超過」（呼叫端取兩者較大的）。"""
    from scipy.ndimage import maximum_filter

    if not mask.any():
        return float("-inf")
    kk, jj, ii = np.nonzero(mask)
    lo = np.maximum(np.array([kk.min(), jj.min(), ii.min()]) - 1, 0)
    hi = np.array([kk.max(), jj.max(), ii.max()]) + 2
    box = tuple(slice(a, b) for a, b in zip(lo, hi, strict=True))
    d = np.asarray(dose[box], dtype=np.float64)
    near = maximum_filter(np.where(np.isfinite(d), d, -np.inf), size=3, mode="nearest") >= floor
    hk, hj, hi_ = np.nonzero(mask[box] & near)
    if hk.size == 0:
        return float("-inf")
    base = np.stack([hk, hj, hi_], axis=1).astype(np.float64)
    pts = np.concatenate([base + np.array([dz, dy, dx]) for dx, dy, dz in OFFSETS])
    idx, w = corners(pts, d.shape)
    v = d.ravel()[idx]
    ok = np.isfinite(v)
    den = (w * ok).sum(axis=1)
    has = den > 1e-12
    vals = (np.where(ok, v, 0.0) * w).sum(axis=1)[has] / den[has]
    if vals.size == 0:
        return float("-inf")
    vals = np.sort(vals)[::-1]
    n = int(np.ceil(cc / (voxel_cc / 8) - 1e-9)) if cc > 0 else 1
    return float(vals[min(max(n, 1), vals.size) - 1])


@dataclass
class Peak:
    """抽樣過的大結構在計算網格上的遮罩：VOI 的劑量 → `peak_near_max`。"""

    mask: np.ndarray
    voi: np.ndarray
    voxel_cc: float
    inner: tuple[str, ...] = ()
    """在這個結構裡面的其他結構（`inside`）。"""

    def near_max(self, dose_voi: np.ndarray, cc: float, floor: float) -> float:
        full = np.full(self.mask.size, np.nan, dtype=np.float64)
        full[self.voi] = np.asarray(dose_voi, dtype=np.float64)
        return peak_near_max(full.reshape(self.mask.shape), self.mask, self.voxel_cc, cc, floor)


def inside(sid: str, masks: dict[str, np.ndarray]) -> tuple[str, ...]:
    """在 `sid` 裡面（計算網格上 ≥ 99% 的體素）的其他結構。"""
    outer = masks[sid]
    return tuple(o for o, m in masks.items()
                 if o != sid and m.any() and int((m & ~outer).sum()) <= 0.01 * int(m.sum()))  # fmt: skip
