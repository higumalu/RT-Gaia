"""弧的開口用 column generation 一個一個長出來（Romeijn 2005 的 DAO、Peng 2012 的 VMAT 版本）。

sweep 把扇區的理想通量切成階梯：理想通量很尖的時候（小病灶、多條弧），開口一條一條很窄、MU 很多，DAO 只能在
附近微調。這裡不切通量，而是問「在這個控制點放一個什麼樣的開口，目標函數降得最多」：

1. 目前的控制點開口與每段的 MU → 劑量 → 目標函數對每個子射束的梯度 g（`At·∂f/∂d`）。
2. 還沒定的控制點：每一列葉片挑 Σg 最負的一段連續子射束（不跨過沒有子射束的空隙，例如兩個病灶之間）；葉片要在
   前後最近已定的控制點 ± 葉片移動上限 × 控制點距離以內（那一列關著的話，開口寬 ≤ 2 × 上限 × 距離 —— 關著的
   葉片對可以停在任何地方，但兩片都要追得上）。整個開口的 Σg 比目前內插出來的開口越負越划算。
3. 由粗到細（progressive sampling）：每一輪在每兩個已定的控制點之間（弧的兩端也算）最多定一個、而且在中間那一半
   —— 同一輪定的控制點彼此不相鄰，各自只跟已定的控制點有移動限制；大約 log₂(控制點數) 輪定完。
4. 沒定的控制點用前後已定的內插（那一列一邊關著 → 開口往關著的那邊縮到 0）。每段開口 ＝ 前後兩個控制點的平均
   （跟 `VmatModel` 一樣），每輪所有段的 MU 一起最佳化（開口形狀不動）。

開口自然是「需要才開、開到划算的範圍」：大的開口每 MU 給的劑量多，MU 比 sweep 的窄條少。之後跟 sweep 一樣交給
`VmatModel` 的 DAO（葉片位置 ＋ MU ＋ 葉片移動的懲罰）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from . import dao, fmo
from . import objectives as ob
from . import sequencing as sq
from .beamlets import BeamletSet

MASTER_ITER = 60
"""每一輪 MU 最佳化的迭代數。"""
MIN_GAIN = 1e-4
"""開口的改善要比最划算的那個的這個比例還多才算數（數值雜訊不換開口）。"""
OPEN_MM = 0.1


@dataclass
class ArcCps:
    """一條弧每個控制點的葉片（關著的列 a ＝ b）與每段的 MU。"""

    a: np.ndarray
    """(控制點, 葉片列)"""
    b: np.ndarray
    mu: np.ndarray
    """(段,)"""

    def segments(self) -> list[sq.Segment]:
        """每段的開口 ＝ 前後兩個控制點的平均。"""
        return [sq.Segment(a=(self.a[k] + self.a[k + 1]) / 2, b=(self.b[k] + self.b[k + 1]) / 2, mu=float(self.mu[k]))
                for k in range(len(self.mu))]  # fmt: skip


class _Grid:
    """一個扇區的子射束攤成 (列, x 格) 的格子：每一段連續子射束的前綴和、空隙。"""

    def __init__(self, s: BeamletSet, col0: int) -> None:
        self.s = s
        self.rows = np.unique(s.row).astype(np.int64)
        self.c0 = int(s.col.min()) if s.n else 0
        self.m = int(s.col.max()) - self.c0 + 1 if s.n else 0
        self.xe = s.x_edges[self.c0 : self.c0 + self.m + 1]
        self.ri = np.searchsorted(self.rows, s.row)
        self.ci = s.col.astype(np.int64) - self.c0
        self.cols = slice(col0, col0 + s.n)
        has = np.zeros((len(self.rows), self.m), dtype=bool)
        has[self.ri, self.ci] = True
        gaps = np.concatenate([np.zeros((len(self.rows), 1), int), np.cumsum(~has, axis=1)], axis=1)
        self.lo, self.hi = np.triu_indices(self.m + 1, k=1)
        self.no_gap = (gaps[:, self.hi] - gaps[:, self.lo]) == 0

    def cover(self, a: np.ndarray, b: np.ndarray) -> np.ndarray:
        """開口（完整的葉片列）蓋住每個子射束的比例。"""
        return sq.coverage(a, b, self.s.row, self.s.rects[:, 0], self.s.rects[:, 1])

    def price(self, g: np.ndarray, rng: np.ndarray) -> tuple[float, np.ndarray, np.ndarray]:
        """給定每列葉片的範圍 `rng`（列, 5：a 下限、a 上限、b 下限、b 上限、開口寬上限）的最划算開口
        → (Σg, a, b)（只有這個扇區的列；關著的列 a ＝ b ＝ nan）。"""
        nr = len(self.rows)
        if not nr:
            return 0.0, np.zeros(0), np.zeros(0)
        v = np.zeros((nr, self.m))
        v[self.ri, self.ci] = g[self.cols]
        S = np.concatenate([np.zeros((nr, 1)), np.cumsum(v, axis=1)], axis=1)
        sums = S[:, self.hi] - S[:, self.lo]
        xa, xb = self.xe[self.lo], self.xe[self.hi]
        ok = (self.no_gap & (xa >= rng[:, 0:1]) & (xa <= rng[:, 1:2]) & (xb >= rng[:, 2:3]) & (xb <= rng[:, 3:4])
              & (xb - xa <= rng[:, 4:5]))  # fmt: skip
        sums = np.where(ok, sums, np.inf)
        best = sums.argmin(axis=1)
        val = sums[np.arange(nr), best]
        op = val < 0
        return float(val[op].sum()), np.where(op, xa[best], np.nan), np.where(op, xb[best], np.nan)


def _neighbour(known: np.ndarray, c: int, step: int) -> int | None:
    j = c + step
    while 0 <= j < len(known):
        if known[j]:
            return j
        j += step
    return None


def _ranges(A: np.ndarray, B: np.ndarray, known: np.ndarray, c: int, rows: np.ndarray, lim: float) -> np.ndarray:
    """控制點 c 每列葉片的範圍：前後最近已定的控制點（那一列開著 → 位置 ± 上限 × 距離；關著 → 開口寬上限）。"""
    rng = np.tile([-np.inf, np.inf, -np.inf, np.inf, np.inf], (len(rows), 1))
    for j in (_neighbour(known, c, -1), _neighbour(known, c, 1)):
        if j is None:
            continue
        d = lim * abs(j - c)
        a, b = A[j, rows], B[j, rows]
        op = b - a > OPEN_MM
        rng[op, 0] = np.maximum(rng[op, 0], a[op] - d)
        rng[op, 1] = np.minimum(rng[op, 1], a[op] + d)
        rng[op, 2] = np.maximum(rng[op, 2], b[op] - d)
        rng[op, 3] = np.minimum(rng[op, 3], b[op] + d)
        rng[~op, 4] = np.minimum(rng[~op, 4], 2 * d)
    return rng


def _interpolate(A: np.ndarray, B: np.ndarray, known: np.ndarray) -> None:
    """沒定的控制點：每一列用前後已定的內插；一邊關著 → 開口往那邊縮到 0；只有一邊 → 照抄（就地改）。"""
    idx = np.flatnonzero(known)
    if not len(idx):
        A[:], B[:] = -sq.LEAF_LIMIT_MM, -sq.LEAF_LIMIT_MM
        return
    for c in np.flatnonzero(~known):
        lo, hi = idx[idx < c], idx[idx > c]
        if not len(lo) or not len(hi):
            j = hi[0] if not len(lo) else lo[-1]
            A[c], B[c] = A[j], B[j]
            continue
        j0, j1 = int(lo[-1]), int(hi[0])
        t = (c - j0) / (j1 - j0)
        a0, b0, a1, b1 = A[j0], B[j0], A[j1], B[j1]
        o0, o1 = b0 - a0 > OPEN_MM, b1 - a1 > OPEN_MM
        m0, m1 = (a0 + b0) / 2, (a1 + b1) / 2
        # 關著的一邊當成開著那一邊中心的一條縫
        a0e, b0e = np.where(o0, a0, m1), np.where(o0, b0, m1)
        a1e, b1e = np.where(o1, a1, m0), np.where(o1, b1, m0)
        both = ~o0 & ~o1
        A[c] = np.where(both, -sq.LEAF_LIMIT_MM, a0e + t * (a1e - a0e))
        B[c] = np.where(both, -sq.LEAF_LIMIT_MM, b0e + t * (b1e - b0e))


def _gradient(p: fmo.Problem, At: Any, x: np.ndarray) -> np.ndarray:
    import cupy as cp

    xg = cp.asarray(x, dtype=cp.float32)
    _val, gd, _ = ob.total(p.terms, fmo.dose_of(p, xg))
    return cp.asnumpy(At @ gd + fmo.correction_grad(p, gd)).astype(np.float64)


class _Master:
    """開口形狀固定、只最佳化每段 MU 的模型（給 `dao.optimize`）：通量 ＝ C·mu。"""

    def __init__(self, C: Any, mu: np.ndarray) -> None:
        self.C, self.CT, self.mu = C, C.T.tocsr(), mu.copy()

    def pack(self) -> np.ndarray:
        return self.mu.copy()

    def unpack(self, v: np.ndarray) -> None:
        self.mu = np.maximum(v, 0.0)

    def bounds(self) -> list[tuple[float | None, float | None]]:
        return [(0.0, None)] * len(self.mu)

    def mu_mask(self) -> np.ndarray:
        return np.ones(len(self.mu))

    def fluence(self) -> np.ndarray:
        return np.asarray(self.C @ self.mu)

    def grad(self, gx: np.ndarray) -> np.ndarray:
        return np.asarray(self.CT @ gx)


def generate(
    lays: list[Any], sets: list[BeamletSet], p: fmo.Problem, max_move: list[float], *, n_rows: int,
    dlg_half: float = 0.0, trans: float = 0.0, max_iter: int = MASTER_ITER,
) -> list[ArcCps]:  # fmt: skip
    """每條弧的控制點開口與每段 MU（關著的列 a ＝ b，`place_closed` 再放位置）。`lays`／`sets` 是 DAO 用的扇區
    （每一段開口的劑量用它所在扇區的子射束算）；`max_move`：每條弧相鄰控制點的葉片移動上限（mm）。"""
    import scipy.sparse as sps

    col0, c = [], 0
    for s in sets:
        col0.append(c)
        c += s.n
    n_cols = c
    grids = [_Grid(s, c0) for s, c0 in zip(sets, col0, strict=True)]
    At = p.A.T.tocsr()
    arcs = []
    for lay in lays:
        n = len(lay.sector_of_segment)
        arcs.append({"A": np.full((n + 1, n_rows), -sq.LEAF_LIMIT_MM), "B": np.full((n + 1, n_rows), -sq.LEAF_LIMIT_MM),
                     "known": np.zeros(n + 1, bool), "mu": np.zeros(n)})  # fmt: skip
    x = np.zeros(n_cols)
    while True:
        g = _gradient(p, At, x) * (1.0 - trans)
        picks = []
        for ai, (lay, arc) in enumerate(zip(lays, arcs, strict=True)):
            known = arc["known"]
            ends = [-1, *np.flatnonzero(known).tolist(), len(known)]
            for lo, hi in zip(ends[:-1], ends[1:], strict=True):
                if hi - lo < 2:
                    continue
                mid, quarter = (lo + hi) / 2, (hi - lo) / 4
                best = None
                for cpi in range(lo + 1, hi):
                    if abs(cpi - mid) > quarter + 1e-9:
                        continue
                    gr = grids[lay.sector_of_segment[min(cpi, len(lay.sector_of_segment) - 1)]]
                    rng = _ranges(arc["A"], arc["B"], known, cpi, gr.rows, max_move[ai])
                    val, a, b = gr.price(g, rng)
                    cur = float(g[gr.cols] @ gr.cover(arc["A"][cpi], arc["B"][cpi]))
                    if best is None or val - cur < best[0]:
                        best = (val - cur, cpi, gr.rows, a, b)
                if best is not None and best[0] < 0:
                    picks.append((ai, *best))
        if not picks:
            break
        floor = min(t[1] for t in picks) * MIN_GAIN
        added = 0
        for ai, gain, cpi, rows, a, b in picks:
            if gain > floor:
                continue
            arc = arcs[ai]
            op = ~np.isnan(a)
            arc["A"][cpi] = arc["B"][cpi] = -sq.LEAF_LIMIT_MM
            arc["A"][cpi, rows[op]], arc["B"][cpi, rows[op]] = a[op], b[op]
            arc["known"][cpi] = True
            added += 1
        if not added:
            break
        # 內插沒定的控制點 → 每段的開口 → 所有段的 MU 一起最佳化
        cols, data, ptr, mu0 = [], [], [0], []
        for lay, arc in zip(lays, arcs, strict=True):
            _interpolate(arc["A"], arc["B"], arc["known"])
            # 關著的葉片對放到照射時的位置（`place_closed`）：段 ＝ 前後控制點的平均，關著的那一端要在附近
            A, B = arc["A"].copy(), arc["B"].copy()
            place_closed(A, B, -sq.LEAF_LIMIT_MM)
            for k in range(len(arc["mu"])):
                gr = grids[lay.sector_of_segment[k]]
                sa, sb = (A[k] + A[k + 1]) / 2, (B[k] + B[k + 1]) / 2
                f, _da, _db = dao.transmit(sa, sb, gr.s.row, gr.s.rects[:, 0], gr.s.rects[:, 1], dlg_half, trans)
                nz = np.flatnonzero(f)
                cols.append(nz + gr.cols.start)
                data.append(f[nz])
                ptr.append(ptr[-1] + len(nz))
                mu0.append(arc["mu"][k])
        C = sps.csc_matrix((np.concatenate(data), np.concatenate(cols), np.asarray(ptr)), shape=(n_cols, len(mu0)))
        master = _Master(C, np.asarray(mu0))
        dao.optimize(p, master, max_iter=max_iter)
        off = 0
        for arc in arcs:
            n = len(arc["mu"])
            arc["mu"] = master.mu[off : off + n].copy()
            off += n
        x = master.fluence()
    return [ArcCps(a=arc["A"], b=arc["B"], mu=arc["mu"]) for arc in arcs]


def place_closed(A: np.ndarray, B: np.ndarray, park_x: float) -> None:
    """關著的葉片對（a ＝ b）放在那一列前後最近的開口中心之間（內插），不必每次都跑回 jaw 後面再回來；整條弧那一列
    都沒開 → 停在 `park_x`（就地改；(控制點, 列)）。"""
    op = B - A > OPEN_MM
    mid = (A + B) / 2
    k = np.arange(A.shape[0])
    for r in range(A.shape[1]):
        closed = ~op[:, r]
        if not closed.any():
            continue
        o = np.flatnonzero(op[:, r])
        pos = np.interp(k, o, mid[o, r]) if len(o) else np.full(len(k), park_x)
        A[closed, r] = B[closed, r] = pos[closed]
