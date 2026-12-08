"""穩健最佳化：在一組誤差情境（擺位位移、射程誤差）上同時最佳化（`fmo.Problem.robust`）。

* 每個情境一個劑量影響矩陣，只算「有條件的結構」的體素（`rows`，VOI 裡的列；身體與正常組織項用標稱情境 ——
  省記憶體，正常組織的低劑量區對位移不敏感）。Monte Carlo 的修正項（標稱情境的）加到每個情境上。
* **逐體素最差（`vwwc`，預設；Pflugfelder 2008、matRad 的 VWWC）**：下限類的項（target 的覆蓋）用每個體素在所有
  情境裡最低的劑量、上限類的項（熱點、OAR）用最高的。保守、平滑、一次最佳化就涵蓋全部情境。
* **整體最差（`minimax`；Fredriksson 2011 的 composite worst case）**：每個情境的目標函數取 p-範數（p ＝ `P_NORM`，
  可微分的「最大值」），只考慮物理上真的會發生的情境（同一個情境裡整個病人一起移動）—— 通常 OAR 保護比較好。
* 條件的判定（硬限制有沒有達成、優先序的鎖）：`vwwc` 用同一組逐體素最差的劑量（≥ 的條件看最低、≤ 的看最高）；
  `minimax` 每條條件取最差的那個情境。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import objectives as ob

MODES = ("vwwc", "minimax")
LOWER_KINDS = frozenset({"under", "dvh_under", "mean_under", "geud_under"})
P_NORM = 8.0


@dataclass
class Scenario:
    key: str
    shift_mm: tuple[float, float, float] | None
    range_pct: float
    A: Any
    """(len(rows), 權重數) 的劑量影響矩陣（`spmv.DetCSR`）。"""


@dataclass
class Robust:
    rows: Any
    """情境矩陣的列在 VOI 裡的位置（CuPy int32）。"""
    scenarios: list[Scenario]
    mode: str = "vwwc"
    info: dict[str, Any] = field(default_factory=dict)

    def doses(self, p: Any, x: Any) -> list[Any]:
        """每個情境（標稱在第一個）在整個 VOI 的劑量（情境矩陣外的列 ＝ 標稱）。"""
        from . import fmo

        nominal = fmo.dose_of(p, x)
        corr = p.correction.dose(x)[self.rows] if p.correction is not None else None
        out = [nominal]
        for s in self.scenarios:
            d = nominal.copy()
            ds = s.A @ x
            d[self.rows] = ds + corr if corr is not None else ds
            out.append(d)
        return out

    def _back(self, p: Any, k: int, g: Any) -> Any:
        """情境 k 的劑量梯度（整個 VOI）→ 權重的梯度（不含修正項）。"""
        if k == 0:
            return p.A.T @ g
        s = self.scenarios[k - 1]
        rest = g.copy()
        rest[self.rows] = 0
        return p.A.T @ rest + s.A.T @ g[self.rows]

    def value_grad(self, p: Any, terms: list[ob.Term], x: Any) -> tuple[float, Any]:
        import cupy as cp

        D = cp.stack(self.doses(p, x))
        n = int(x.shape[0])
        if self.mode == "minimax":
            vals, grads = [], []
            for k in range(D.shape[0]):
                v, g, _ = ob.total(terms, D[k])
                vals.append(max(float(v), 0.0))
                grads.append(g)
            norm = sum(v**P_NORM for v in vals) ** (1.0 / P_NORM)
            gx = cp.zeros(n, dtype=cp.float32)
            gd_all = cp.zeros_like(D[0])
            if norm <= 0:
                return 0.0, gx
            for k, (v, g) in enumerate(zip(vals, grads, strict=True)):
                a = (v / norm) ** (P_NORM - 1)
                if a < 1e-12:
                    continue
                gx += a * self._back(p, k, g)
                gd_all += a * g
            if p.correction is not None:
                gx = gx + p.correction.grad(gd_all, n)
            return norm, gx
        lo = [t for t in terms if t.kind in LOWER_KINDS]
        hi = [t for t in terms if t.kind not in LOWER_KINDS]
        amin = cp.argmin(D, axis=0)
        amax = cp.argmax(D, axis=0)
        dmin = cp.take_along_axis(D, amin[None, :], axis=0)[0]
        dmax = cp.take_along_axis(D, amax[None, :], axis=0)[0]
        v1, g1, _ = ob.total(lo, dmin) if lo else (0.0, cp.zeros_like(dmin), [])
        v2, g2, _ = ob.total(hi, dmax) if hi else (0.0, cp.zeros_like(dmax), [])
        gx = cp.zeros(n, dtype=cp.float32)
        for k in range(D.shape[0]):
            gk = cp.where(amin == k, g1, 0) + cp.where(amax == k, g2, 0)
            if k > 0 and not bool(cp.any(gk[self.rows] != 0)):
                continue
            gx += self._back(p, k, gk.astype(cp.float32))
        if p.correction is not None:
            gx = gx + p.correction.grad(g1 + g2, n)
        return float(v1 + v2), gx

    def worst_doses(self, p: Any, x: Any) -> tuple[Any, Any]:
        """(逐體素最低, 逐體素最高)（VOI，CuPy）。"""
        import cupy as cp

        D = cp.stack(self.doses(p, x))
        return D.min(axis=0), D.max(axis=0)

    def evaluate(self, p: Any, x: Any) -> list[dict[str, Any]]:
        """條件在最差情況下的值（`vwwc`：逐體素最差的劑量；`minimax`：每條取最差的情境）。"""
        from . import fmo

        by_goal = {g.goal_id: g for g in p.goals}
        if self.mode == "minimax":
            per = [fmo.evaluate(p, d) for d in self.doses(p, x)]
            out = []
            for k, r in enumerate(per[0]):
                cands = [ev[k] for ev in per if ev[k].get("margin") is not None]
                out.append(min(cands, key=lambda e: float(e["margin"])) if cands else r)
            return out
        dmin, dmax = self.worst_doses(p, x)
        ev_lo, ev_hi, ev_nom = fmo.evaluate(p, dmin), fmo.evaluate(p, dmax), None
        out = []
        for a, b in zip(ev_lo, ev_hi, strict=True):
            g = by_goal.get(a["goal_id"])
            if g is None or g.metric in ob.NOT_OPTIMIZED:
                if ev_nom is None:
                    ev_nom = {r["goal_id"]: r for r in fmo.evaluate(p, fmo.dose_of(p, x))}
                out.append(ev_nom.get(a["goal_id"], a))
            else:
                out.append(a if g.op == ">=" else b)
        return out

    def scenario_reports(self, p: Any, x: Any) -> list[list[dict[str, Any]]]:
        """每個情境（標稱在第一個）的條件評估。"""
        from . import fmo

        return [fmo.evaluate(p, d) for d in self.doses(p, x)]


def scenario_set(setup_mm: float, range_pct: float,
                 combined: bool = False) -> list[tuple[str, tuple[float, float, float] | None, float]]:  # fmt: skip
    """誤差情境（不含標稱）：`(key, 位移 (x, y, z) mm 或 None, 射程誤差 %)`。

    預設：六個擺位方向（±x、±y、±z）＋ 兩個射程（±）＝ 8 個（加標稱 9 個）；`combined`：7 個位置（含不動）× 3 個射程
    − 標稱 ＝ 20 個（加標稱 21 個，RayStation／OpenTPS 的做法）。"""
    shifts: list[tuple[float, float, float] | None] = [None]
    if setup_mm > 0:
        for ax in range(3):
            for sgn in (1.0, -1.0):
                v = [0.0, 0.0, 0.0]
                v[ax] = sgn * setup_mm
                shifts.append((v[0], v[1], v[2]))
    ranges = [0.0] + ([range_pct, -range_pct] if range_pct > 0 else [])
    out = []

    def key(s: tuple[float, float, float] | None, r: float) -> str:
        parts = []
        if s is not None:
            ax = next(i for i in range(3) if s[i] != 0)
            parts.append(f"{'+' if s[ax] > 0 else '-'}{'xyz'[ax]}{abs(s[ax]):g}mm")
        if r:
            parts.append(f"{'+' if r > 0 else '-'}{abs(r):g}%")
        return " ".join(parts)

    if combined:
        for s in shifts:
            for r in ranges:
                if s is None and r == 0:
                    continue
                out.append((key(s, r), s, r))
        return out
    for s in shifts[1:]:
        out.append((key(s, 0.0), s, 0.0))
    for r in ranges[1:]:
        out.append((key(None, r), None, r))
    return out
