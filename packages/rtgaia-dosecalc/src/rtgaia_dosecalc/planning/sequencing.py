"""葉片序列（step-and-shoot）：理想通量 → 一組 MLC 開口（segment），每個開口一個 MU。

## sweep 分解（Bortfeld 1994、Xia & Verhey 1998 的單向掃描）

通量先量化成 `levels` 階（Δ ＝ 最大值 ÷ levels），每一列葉片是一條整數階的剖面 p_j。上升的地方放左葉片的位置、
下降的地方放右葉片的位置（各自由小到大排），第 k 個開口 ＝ 每一列的第 k 個 (左, 右)；開口數 ＝ 各列的上升總和的
最大值。每個開口的 MU ＝ Δ，之後 DAO 再一起最佳化權重與葉片位置（`dao`）。相同的連續開口合併。

關著的葉片對停在 X jaw 後面（左 jaw 外 `PARK_MM`），不在開口裡留 DLG 的縫。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

DEFAULT_LEVELS = 8
PARK_MM = 5.0
JAW_MARGIN_MM = 2.0
LEAF_LIMIT_MM = 200.0


@dataclass
class Segment:
    a: np.ndarray
    """(葉片列,) 左（A 側、X1 側）葉片的位置（等中心平面 mm）。"""
    b: np.ndarray
    """(葉片列,) 右（B 側）葉片的位置；a ＝ b 是關著。"""
    mu: float

    def open_rows(self, min_gap: float = 0.1) -> np.ndarray:
        return np.flatnonzero(self.b - self.a > min_gap)


def sweep(intensity: np.ndarray, x_edges: np.ndarray, *, levels: int = DEFAULT_LEVELS) -> list[Segment]:
    """`intensity[row, col]`（MU）→ 開口清單（關著的列還沒停到 jaw 後面：`park` 再處理）。"""
    rows, cols = intensity.shape
    top = float(intensity.max()) if intensity.size else 0.0
    if top <= 0:
        return []
    delta = top / levels
    p = np.rint(intensity / delta).astype(int)
    lefts: list[list[float]] = []
    rights: list[list[float]] = []
    for r in range(rows):
        prof = np.concatenate([[0], p[r], [0]])
        diff = np.diff(prof)  # 長度 cols + 1：位置 j 的邊界 ＝ x_edges[j]
        lo, hi = [], []
        for j, dv in enumerate(diff):
            if dv > 0:
                lo += [float(x_edges[j])] * int(dv)
            elif dv < 0:
                hi += [float(x_edges[j])] * int(-dv)
        lefts.append(lo)
        rights.append(hi)
    n = max((len(x) for x in lefts), default=0)
    out: list[Segment] = []
    for k in range(n):
        a = np.zeros(rows)
        b = np.zeros(rows)
        for r in range(rows):
            if k < len(lefts[r]):
                a[r], b[r] = lefts[r][k], rights[r][k]
        seg = Segment(a=a, b=b, mu=delta)
        if out and np.array_equal(out[-1].a, a) and np.array_equal(out[-1].b, b):
            out[-1].mu += delta
        else:
            out.append(seg)
    return out


def jaws(segments: list[Segment], leaf_bounds: np.ndarray) -> tuple[tuple[float, float], tuple[float, float]]:
    """這個射束的 jaw（靜態，step-and-shoot 照射時不動）：所有開口的聯集 ＋ `JAW_MARGIN_MM`。"""
    xs_lo, xs_hi, ys_lo, ys_hi = [], [], [], []
    for s in segments:
        rr = s.open_rows()
        if not len(rr):
            continue
        xs_lo.append(float(s.a[rr].min()))
        xs_hi.append(float(s.b[rr].max()))
        ys_lo.append(float(leaf_bounds[rr.min()]))
        ys_hi.append(float(leaf_bounds[rr.max() + 1]))
    if not xs_lo:
        return (-5.0, 5.0), (-5.0, 5.0)
    m = JAW_MARGIN_MM
    return (min(xs_lo) - m, max(xs_hi) + m), (min(ys_lo) - m, max(ys_hi) + m)


def park(segments: list[Segment], jaw_x: tuple[float, float], *, min_gap: float = 0.1) -> None:
    """關著的葉片對停到左 jaw 後面（就地改）。"""
    x = max(-LEAF_LIMIT_MM, jaw_x[0] - PARK_MM)
    for s in segments:
        closed = s.b - s.a <= min_gap
        s.a[closed] = x
        s.b[closed] = x


def coverage(seg_a: np.ndarray, seg_b: np.ndarray, rows: np.ndarray, x0: np.ndarray, x1: np.ndarray) -> np.ndarray:
    """每個子射束（在 `rows` 列、x 範圍 [x0, x1]）被開口蓋住的比例 0–1。"""
    a = seg_a[rows]
    b = seg_b[rows]
    w = np.maximum(x1 - x0, 1e-9)
    return np.clip((np.minimum(b, x1) - np.maximum(a, x0)) / w, 0.0, 1.0)
