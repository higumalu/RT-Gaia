"""雙層 MLC（Halcyon 類：下層 MLCX1、上層 MLCX2 錯開半片、沒有 jaw）的最佳化。

## 有效列

兩層的葉片邊界合起來切成**有效列**（10 mm 的葉片錯開 5 mm → 5 mm 一列）；每一列正好在一片下層葉片與一片上層葉片
底下。子射束、通量最佳化、葉片序列都在有效列上做（當成一層 5 mm 葉片的 MLC）。

## 開口

有效列的開口 ＝ 兩層的交集：a ＝ max(下 A, 上 A)、b ＝ min(下 B, 上 B)。兩個方向都比兩邊鄰列窄的列（例如兩列開著、
中間那列要關）兩層做不到 —— 這是雙層錯開的限制。

* step-and-shoot（`DualModel`）與 VMAT（`vmat.DualVmatModel`）：DAO 直接以**兩層的葉片**當參數（梯度依哪一層擋住
  分給那一層），模型跟照射完全一致；起點是 sweep 的開口拆成兩層（`Layers.split`：每片葉子開到它蓋的兩列的外框）。
* sliding window（`sliding.to_delivery(layers=…)`）：下層的葉片掃（解析度 10 mm），上層當備援、開到外框。

兩層的穿透（t 與 t²）跟開口模型的差由修正項（真正開口的 CCCS／Monte Carlo − 模型）補。

## jaw

雙層的機型沒有 jaw：控制點寫固定主準直器的開口（DICOM 的虛擬 jaw）；最佳化裡「jaw」只用來決定關著的葉片停在哪、
子射束可以開的範圍。
"""

from __future__ import annotations

from typing import Any

import numpy as np

CLOSED_GAP_MM = 1.0
"""開口 ≤ 1 mm 的有效列當成關著（DAO 的最小間隙是 0.5 mm：不讓一條縫把整片葉子撐開）。"""


def is_dual(model: dict[str, Any]) -> bool:
    return list(model.get("mlc_devices") or []) == ["MLCX1", "MLCX2"]


class Layers:
    def __init__(self, lower: list[float], upper: list[float]) -> None:
        self.lower = np.asarray(lower, dtype=np.float64)
        self.upper = np.asarray(upper, dtype=np.float64)
        lo, hi = float(self.lower[0]), float(self.lower[-1])
        e = sorted({*map(float, self.lower), *(float(u) for u in self.upper if lo < u < hi)})
        self.effective = np.asarray(e, dtype=np.float64)
        c = 0.5 * (self.effective[:-1] + self.effective[1:])
        self.of_lower = np.searchsorted(self.lower, c, side="right") - 1
        up = np.searchsorted(self.upper, c, side="right") - 1
        self.of_upper = np.where((c > self.upper[0]) & (c < self.upper[-1]), up, -1)
        self.n_lower = len(self.lower) - 1
        self.n_upper = len(self.upper) - 1

    @property
    def rows(self) -> int:
        return len(self.effective) - 1

    def split(self, a: np.ndarray, b: np.ndarray, active: np.ndarray | None = None) -> tuple[np.ndarray, ...]:
        """有效列的開口 → (下層 A, 下層 B, 上層 A, 上層 B)。兩列都關著的葉片關在那兩列位置的左邊那一點。

        `active`（布林，每個有效列）：葉片在動的照射（sliding window、VMAT）照這個分 —— 在動的列不論開多開都算進
        外框，外框才會跟著連續移動（用開口大小分的話，一列從 0.9 mm 開到 1.1 mm 時外框會整個跳過去）。"""
        open_ = (b - a) > CLOSED_GAP_MM if active is None else np.asarray(active, dtype=bool)

        def layer(of: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
            la = np.full(n, np.inf)
            lb = np.full(n, -np.inf)
            rest = np.full(n, np.inf)
            ok = of >= 0
            np.minimum.at(rest, of[ok], a[ok])
            sel = open_ & ok
            np.minimum.at(la, of[sel], a[sel])
            np.maximum.at(lb, of[sel], b[sel])
            closed = ~np.isfinite(la)
            la[closed] = rest[closed]
            lb[closed] = rest[closed]
            unused = ~np.isfinite(la)  # 沒有有效列的葉片（上層最外面的）：關在中間
            la[unused] = 0.0
            lb[unused] = 0.0
            return la, lb

        la, lb = layer(self.of_lower, self.n_lower)
        ua, ub = layer(self.of_upper, self.n_upper)
        return la, lb, ua, ub


def layers_for(model: dict[str, Any], lower: list[float] | None = None, upper: list[float] | None = None) -> Layers:
    """射束模型（或計畫）的兩層葉片邊界。"""
    leaves = model["params"].get("calibration_leaves") or {}
    return Layers(list(lower or leaves["MLCX1"]), list(upper or leaves["MLCX2"]))


def field_jaws(model: dict[str, Any]) -> tuple[tuple[float, float], tuple[float, float]]:
    """沒有 jaw 的機型寫進控制點的虛擬 jaw：固定主準直器的開口。"""
    col = model["params"]["collimators"]
    hx = float((col.get("fixed_x") or {}).get("half_field_mm") or 140.0)
    hy = float((col.get("fixed_y") or {}).get("half_field_mm") or 140.0)
    return (-hx, hx), (-hy, hy)


class DualModel:
    """step-and-shoot 的 DAO、直接用兩層的葉片當參數：每個開口的 MU、下層與上層每片葉子的左位置 ＋ 開口寬。
    有效列的開口 ＝ 兩層的交集（a ＝ max(下 A, 上 A)、b ＝ min(下 B, 上 B)）；對有效列的梯度依哪一層擋住分給
    那一層的葉片（次梯度；兩層剛好一樣時給下層）。模型跟照射的完全一致 —— 不必事後投影。"""

    dlg_half = 0.0
    trans = 0.0

    def __init__(self, beams: list[Any], n_beamlets: int, layers: Layers) -> None:
        from . import dao

        self.dao = dao
        self.beams = beams
        self.n = n_beamlets
        self.lay = layers
        self.leaves = True
        self.vars: list[tuple[np.ndarray, np.ndarray]] = []
        for b in beams:
            rows = b.open_rows
            lo = np.unique(layers.of_lower[rows]) if len(rows) else np.zeros(0, int)
            up = layers.of_upper[rows] if len(rows) else np.zeros(0, int)
            self.vars.append((lo.astype(np.int64), np.unique(up[up >= 0]).astype(np.int64)))
            for s in b.segments:
                s.la, s.lb, s.ua, s.ub = layers.split(s.a, s.b)
        self.index = [(bi, k) for bi, b in enumerate(beams) for k in range(len(b.segments))]
        self._effective()

    def _effective(self) -> None:
        of_l, of_u = self.lay.of_lower, self.lay.of_upper
        up_ok = of_u >= 0
        uu = np.maximum(of_u, 0)
        for b in self.beams:
            for s in b.segments:
                s.a = np.maximum(s.la[of_l], np.where(up_ok, s.ua[uu], -np.inf))
                s.b = np.minimum(s.lb[of_l], np.where(up_ok, s.ub[uu], np.inf))

    def pack(self) -> np.ndarray:
        w = [self.beams[bi].segments[k].mu for bi, k in self.index]
        pos = []
        for bi, k in self.index:
            s = self.beams[bi].segments[k]
            lo, up = self.vars[bi]
            for arr_a, arr_b, sel in ((s.la, s.lb, lo), (s.ua, s.ub, up)):
                pos.append(arr_a[sel])
                pos.append(np.maximum(arr_b[sel] - arr_a[sel], self.dao.MIN_GAP_MM))
        return np.concatenate([np.asarray(w, dtype=np.float64), *pos])

    def unpack(self, v: np.ndarray) -> None:
        m = len(self.index)
        for i, (bi, k) in enumerate(self.index):
            self.beams[bi].segments[k].mu = float(max(v[i], 0.0))
        off = m
        for bi, k in self.index:
            s = self.beams[bi].segments[k]
            lo, up = self.vars[bi]
            for name_a, name_b, sel in (("la", "lb", lo), ("ua", "ub", up)):
                n = len(sel)
                a = v[off : off + n]
                gap = v[off + n : off + 2 * n]
                off += 2 * n
                getattr(s, name_a)[sel] = a
                getattr(s, name_b)[sel] = a + gap
        self._effective()

    def mu_mask(self) -> np.ndarray:
        m = np.zeros(len(self.pack()), dtype=float)
        m[: len(self.index)] = 1.0
        return m

    def bounds(self) -> list[tuple[float | None, float | None]]:
        out: list[tuple[float | None, float | None]] = [(0.0, None)] * len(self.index)
        for bi, _k in self.index:
            b = self.beams[bi]
            for sel in self.vars[bi]:
                n = len(sel)
                out += [(b.jaw_x[0] - 5.0, b.jaw_x[1])] * n
                out += [(self.dao.MIN_GAP_MM, b.jaw_x[1] - b.jaw_x[0] + 5.0)] * n
        return out

    def fluence(self) -> np.ndarray:
        x = np.zeros(self.n)
        for b in self.beams:
            sl = np.zeros(b.cols.stop - b.cols.start)
            for s in b.segments:
                c, _da, _db = self.dao.transmit(s.a, s.b, b.rows, b.x0, b.x1, self.dlg_half, self.trans)
                sl += s.mu * c
            x[b.cols] += sl
        return x

    def grad(self, gx: np.ndarray) -> np.ndarray:
        of_l, of_u = self.lay.of_lower, self.lay.of_upper
        up_ok = of_u >= 0
        uu = np.maximum(of_u, 0)
        gw, gpos = [], []
        for bi, k in self.index:
            b = self.beams[bi]
            s = b.segments[k]
            g = gx[b.cols]
            c, da, db = self.dao.transmit(s.a, s.b, b.rows, b.x0, b.x1, self.dlg_half, self.trans)
            gw.append(float(g @ c))
            nrow = len(s.a)
            ga = np.bincount(b.rows, weights=g * da * s.mu, minlength=nrow)
            gb = np.bincount(b.rows, weights=g * db * s.mu, minlength=nrow)
            # 有效列 → 擋住的那一層
            a_low = ~up_ok | (s.la[of_l] >= np.where(up_ok, s.ua[uu], -np.inf))
            b_low = ~up_ok | (s.lb[of_l] <= np.where(up_ok, s.ub[uu], np.inf))
            ga_l = np.bincount(of_l, weights=np.where(a_low, ga, 0.0), minlength=self.lay.n_lower)
            gb_l = np.bincount(of_l, weights=np.where(b_low, gb, 0.0), minlength=self.lay.n_lower)
            ga_u = np.bincount(uu[up_ok], weights=np.where(a_low, 0.0, ga)[up_ok], minlength=self.lay.n_upper)
            gb_u = np.bincount(uu[up_ok], weights=np.where(b_low, 0.0, gb)[up_ok], minlength=self.lay.n_upper)
            lo, up = self.vars[bi]
            for gA, gB, sel in ((ga_l, gb_l, lo), (ga_u, gb_u, up)):
                gpos.append(gA[sel] + gB[sel])  # a 動 → b 跟著動
                gpos.append(gB[sel])
        return np.concatenate([np.asarray(gw), *gpos]) if gpos else np.asarray(gw)

    def layer_positions(self, bi: int, k: int) -> tuple[np.ndarray, ...]:
        s = self.beams[bi].segments[k]
        return s.la, s.lb, s.ua, s.ub
