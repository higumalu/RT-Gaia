"""3D 順形（3D-CRT，含 field-in-field）與動態順形弧（DCA）：開口照 target 的投影順形，只最佳化每個照射單位的 MU。

照射單位（unit）＝ 形狀固定的一份照射：靜態射束的一個開口（3D-CRT 的主野、field-in-field 的子野），或一整條弧
（DCA：每個控制點的葉片照那個角度的投影，MU 沿弧平均分配 —— 機架等速、劑量率固定）；「適形弧加權」把弧切成
`sector_deg` 的扇區，每段自己的 MU（劑量率隨角度變，開口照樣不調變）。每個單位 1 MU 的劑量直接用
完整的 CCCS 算（真正的開口：穿透、DLG、機頭散射都在）→ 劑量矩陣只有幾行，權重最佳化是精確的，不像 IMRT 要靠
子射束矩陣加修正項。之後的 Monte Carlo 修正與正規化照 `step_and_shoot.make_deliverable`。

開口：target 體素中心投影到等中心平面，每一列葉片打開到「離這一列 `margin_mm` 以內的投影點」的最左到最右再各外擴
`margin_mm`（半影的邊距）；jaw ＝ 開口的外框 ＋ `sequencing.JAW_MARGIN_MM`。

動態楔形（EDW）：3D 順形的射束可以指定楔形角與方向；計畫裡留著楔形（RTPLAN 寫 `WedgeSequence`），算劑量前展開成
jaw 移動的控制點（`edw`）。EDW 的射束只能是一個靜態開口：有楔形的射束不加子野。

field-in-field：權重先最佳化一次 → 劑量超過最高處方 `level` 倍的體素投影到每個射束 → 每一列把熱區那一段擋住
（從離得近的那一側關過去，關掉的開口比較少）當成一個子野 → 權重再最佳化；`levels` 由高到低各做一次。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from ..delivery import Beam, ControlPoint, Delivery
from . import beamlets as bl
from . import dao, deliver
from . import sequencing as sq

TECHNIQUES = ("3dcrt", "dca")
DEFAULT_MARGIN_MM = 7.0
"""開口離 target 的邊距：體素中心的投影 ＋ 半影（5 mm 上下）＋ 半個體素。"""
DEFAULT_FIF_LEVELS = (1.07, 1.03)
MAX_FIF_LEVELS = 3
GAP_NOTE_MM = 10.0
"""開口在靶區之間多打開超過這麼多就在備註提醒（`opened_gap_mm`）。"""
MIN_BLOCK_FRACTION = 0.02
"""子野擋掉的面積少於主野的 2%：不加（權重最佳化分不出差別，只是多一段）。"""


@dataclass
class Unit:
    beam: int
    """第幾個射束（3D-CRT）或第幾條弧（DCA）。"""
    a: np.ndarray
    """左葉片：(列,)（靜態開口）或 (控制點, 列)（弧）。"""
    b: np.ndarray
    mu: float = 0.0
    kind: str = "open"
    """`open`（主野）｜`fif`（子野）｜`arc`。"""
    k0: int = 0
    k1: int = 0
    """弧：這個單位是第 k0 到 k1 個控制點那一段（`a`、`b` 是整條弧的）。"""


def conformal_leaves(beam: bl.BeamGeometry, points_lps: np.ndarray, margin_mm: float) -> tuple[np.ndarray, np.ndarray]:
    """一個方向順著 target 投影的葉片（關著的列 a ＝ b ＝ 0，之後停到 jaw 後面）。"""
    rows = beam.rows()
    n = len(rows) - 1
    a = np.zeros(n)
    b = np.zeros(n)
    if not len(points_lps):
        return a, b
    p = bl.project(beam, points_lps)
    m = float(margin_mm)
    for r in range(n):
        sel = (p[:, 1] >= rows[r] - m) & (p[:, 1] <= rows[r + 1] + m)
        if sel.any():
            a[r] = max(-sq.LEAF_LIMIT_MM, float(p[sel, 0].min()) - m)
            b[r] = min(sq.LEAF_LIMIT_MM, float(p[sel, 0].max()) + m)
    return a, b


def opened_gap_mm(beam: bl.BeamGeometry, points_lps: np.ndarray, margin_mm: float) -> float:
    """順形開口在 target 投影之間多打開的最大空隙（mm）：同一列裡投影點之間的空隙扣掉兩側邊距。多個分開的靶區
    （多顆轉移）時，順形的葉片在靶區之間也是開的 —— 這是 3D 順形／順形弧本身的限制。"""
    if not len(points_lps):
        return 0.0
    rows = beam.rows()
    p = bl.project(beam, points_lps)
    m = float(margin_mm)
    worst = 0.0
    for r in range(len(rows) - 1):
        xs = np.sort(p[(p[:, 1] >= rows[r] - m) & (p[:, 1] <= rows[r + 1] + m), 0])
        if len(xs) > 1:
            worst = max(worst, float(np.diff(xs).max()) - 2 * m)
    return max(0.0, worst)


def block_hot(
    beam: bl.BeamGeometry, a: np.ndarray, b: np.ndarray, hot_lps: np.ndarray, *, min_gap: float = dao.MIN_GAP_MM,
) -> tuple[np.ndarray, np.ndarray] | None:  # fmt: skip
    """主野 (a, b) 擋掉熱區的投影 → 子野；每一列從離熱區近的那一側關過去。沒擋到東西 → None。"""
    if not len(hot_lps):
        return None
    rows = beam.rows()
    p = bl.project(beam, hot_lps)
    a2, b2 = a.copy(), b.copy()
    changed = False
    for r in np.flatnonzero(b - a > min_gap):
        sel = (p[:, 1] >= rows[r]) & (p[:, 1] < rows[r + 1]) & (p[:, 0] > a[r]) & (p[:, 0] < b[r])
        if not sel.any():
            continue
        lo, hi = float(p[sel, 0].min()), float(p[sel, 0].max())
        if hi - a[r] <= b[r] - lo:
            a2[r] = hi  # 熱區靠左：左葉片關到熱區的右緣
        else:
            b2[r] = lo
        if b2[r] - a2[r] <= min_gap:
            a2[r] = b2[r] = 0.0
        changed = True
    if not changed:
        return None
    w = np.diff(rows)
    full = float(((b - a).clip(0) * w).sum())
    kept = float(((b2 - a2).clip(0) * w).sum())
    if full <= 0 or kept <= 0 or (full - kept) / full < MIN_BLOCK_FRACTION:
        return None
    return a2, b2


def arc_angles(arc: Any, cp_step: float) -> list[float]:
    """弧的控制點角度（跟 `vmat.layout` 同一個切法）。"""
    n = max(1, int(round(arc.span / cp_step)))
    step = arc.span / n
    return [(arc.start_deg + arc.sign * step * i) % 360.0 for i in range(n + 1)]


class WeightModel:
    """開口模型：參數就是每個照射單位的 MU（形狀不動）。"""

    leaves = False
    dlg_half = 0.0
    trans = 0.0

    def __init__(self, units: list[Unit]) -> None:
        self.units = units

    def pack(self) -> np.ndarray:
        return np.asarray([u.mu for u in self.units], dtype=np.float64)

    def unpack(self, v: np.ndarray) -> None:
        for u, x in zip(self.units, v, strict=True):
            u.mu = float(max(x, 0.0))

    def bounds(self) -> list[tuple[float | None, float | None]]:
        return [(0.0, None)] * len(self.units)

    def mu_mask(self) -> np.ndarray:
        return np.ones(len(self.units))

    def fluence(self) -> np.ndarray:
        return self.pack()

    def grad(self, gx: np.ndarray) -> np.ndarray:
        return np.asarray(gx, dtype=np.float64)


def _parked(a: np.ndarray, b: np.ndarray, jaw_x: tuple[float, float]) -> tuple[np.ndarray, np.ndarray]:
    seg = sq.Segment(a=a.copy(), b=b.copy(), mu=0.0)
    sq.park([seg], jaw_x)
    return seg.a, seg.b


def _jaws(a: np.ndarray, b: np.ndarray, bounds: np.ndarray) -> tuple[tuple[float, float], tuple[float, float]]:
    segs = [sq.Segment(a=a[i], b=b[i], mu=0.0) for i in range(len(a))] if a.ndim == 2 else [sq.Segment(a, b, 0.0)]
    return sq.jaws(segs, bounds)


class ConformalBuilder:
    """3D-CRT／DCA 的「開口」：照射單位的形狀固定，`make_deliverable` 只最佳化 MU。"""

    drop_small = False
    extra_rounds = -1
    """單位的劑量就是完整 CCCS：修正只剩數值誤差，CCCS 修正一輪就夠。"""

    def __init__(
        self, fl: Any, prep: Any, g: Any, voi: np.ndarray, limits: deliver.Limits, *, fractions: int,
        targets_lps: np.ndarray, rx_gy: float, target_rows: Any, beams: list[bl.BeamGeometry] | None = None,
        arcs: list[Any] | None = None, geom: dict[str, Any] | None = None, cp_step: float = 2.0,
        margin_mm: float = DEFAULT_MARGIN_MM, fif_levels: tuple[float, ...] = DEFAULT_FIF_LEVELS,
        machine: str = "", max_leaf_mm_per_deg: float = 0.0, wedges: list[dict[str, Any] | None] | None = None,
        sector_deg: float = 0.0,
    ) -> None:  # fmt: skip
        """`sector_deg`：DCA 每段自己 MU 的扇區（0 ＝ 整條弧一個 MU，每度 MU 固定）。"""
        self.prep, self.g, self.voi, self.limits = prep, g, voi, limits
        self.fractions, self.machine = fractions, machine
        self.problem = fl.problem
        self.max_leaf = max_leaf_mm_per_deg
        self.margin = float(margin_mm)
        self.gap_mm = 0.0
        self.units: list[Unit] = []
        self.jaws: list[tuple[tuple[float, float], tuple[float, float]]] = []
        self.arc_cps: list[list[bl.BeamGeometry]] = []
        self.beams = beams or []
        self.arcs = arcs or []
        self.wedges = list(wedges or [None] * len(self.beams))
        if self.arcs:
            assert geom is not None
            for i, arc in enumerate(self.arcs):
                cps = [bl.BeamGeometry(name=arc.name, gantry_deg=ang, collimator_deg=arc.collimator_deg,
                                       couch_deg=arc.couch_deg, isocenter_lps=tuple(geom["iso"]), sad_mm=geom["sad"],
                                       patient_position=geom["position"], leaf_boundaries_mm=list(geom["bounds"]))
                       for ang in arc_angles(arc, cp_step)]  # fmt: skip
                ab = [conformal_leaves(c, targets_lps, margin_mm) for c in cps]
                self.gap_mm = max(self.gap_mm, *(opened_gap_mm(c, targets_lps, margin_mm) for c in cps[::5]))
                a, b = np.stack([x[0] for x in ab]), np.stack([x[1] for x in ab])
                jaws = _jaws(a, b, cps[0].rows())
                pa = np.stack([_parked(a[k], b[k], jaws[0])[0] for k in range(len(cps))])
                pb = np.stack([_parked(a[k], b[k], jaws[0])[1] for k in range(len(cps))])
                self.arc_cps.append(cps)
                self.jaws.append(jaws)
                n = len(cps) - 1
                step = arc.span / n
                per = n if sector_deg <= 0 else max(1, int(round(sector_deg / step)))
                for k0 in range(0, n, per):
                    self.units.append(Unit(beam=i, a=pa, b=pb, kind="arc", k0=k0, k1=min(n, k0 + per)))
        else:
            for i, beam in enumerate(self.beams):
                a, b = conformal_leaves(beam, targets_lps, margin_mm)
                self.gap_mm = max(self.gap_mm, opened_gap_mm(beam, targets_lps, margin_mm))
                jaws = _jaws(a, b, beam.rows())
                self.jaws.append(jaws)
                pa, pb = _parked(a, b, jaws[0])
                self.units.append(Unit(beam=i, a=pa, b=pb, kind="open"))
        for i, w in enumerate(self.wedges):
            if w:
                from .. import edw

                c, why = edw.coefficient(float(prep.model["energy_mv"]), str(prep.model["fluence_mode"]), prep.model)
                if c is None:
                    raise ValueError(f"{self.beams[i].name}：{why}")
                _b, why = edw.expand(self._unit_beam(self.units[i], 1.0), c)
                if why:
                    raise ValueError(f"{self.beams[i].name}：{why}")
        self.model = WeightModel(self.units)
        self._columns: list[tuple[Any, Any]] = []
        self._add_columns(self.units)
        self._initial_weights(rx_gy, target_rows)
        dao.optimize(self.problem, self.model)
        self.fif: list[dict[str, Any]] = []
        if not self.arcs:
            for level in fif_levels[:MAX_FIF_LEVELS]:
                self._field_in_field(float(level), rx_gy)
        self.after_optimize()
        self.aps = self._apertures()

    # 劑量矩陣：每個單位 1 MU 的完整 CCCS（整個療程 Gy，VOI）
    def _unit_beam(self, u: Unit, mu: float) -> Beam:
        jx, jy = self.jaws[u.beam]
        if u.kind == "arc":
            cps_geom = self.arc_cps[u.beam]
            n = u.k1 - u.k0
            cps = [ControlPoint(mu * (k - u.k0) / n, c.gantry_deg, c.collimator_deg, c.couch_deg, jx, jy,
                                mlc_a=[float(v) for v in u.a[k]], mlc_b=[float(v) for v in u.b[k]])
                   for k, c in enumerate(cps_geom) if u.k0 <= k <= u.k1]  # fmt: skip
            g0 = cps_geom[0]
            name = self.arcs[u.beam].name
        else:
            g0 = self.beams[u.beam]
            shape = {"jaw_x": jx, "jaw_y": jy, "mlc_a": [float(v) for v in u.a], "mlc_b": [float(v) for v in u.b]}
            cps = [ControlPoint(0.0, g0.gantry_deg, g0.collimator_deg, g0.couch_deg, **shape),
                   ControlPoint(mu, g0.gantry_deg, g0.collimator_deg, g0.couch_deg, **shape)]  # fmt: skip
            name = g0.name
        model = self.prep.model
        return Beam(
            number=u.beam + 1, name=name[:16] or f"B{u.beam + 1}", energy_mv=float(model["energy_mv"]),
            fluence_mode=str(model["fluence_mode"]), sad_mm=g0.sad_mm, isocenter_lps=tuple(g0.isocenter_lps),
            patient_position=g0.patient_position, mu=float(mu), control_points=cps, leaf_boundaries_mm=list(g0.rows()),
            machine=self.machine, mlc_devices=list(model.get("mlc_devices") or ["MLCX"]),
            wedge=self.wedges[u.beam] if u.kind != "arc" else None,
        )  # fmt: skip

    def _add_columns(self, units: list[Unit]) -> None:
        import cupy as cp

        from ..cccs import engine as cccs
        from . import spmv

        scale = float(cccs.gy_per_raw(self.prep, self.fractions))
        voi = np.asarray(self.voi)
        for u in units:
            (beam,) = deliver.expand_wedges(Delivery(beams=[self._unit_beam(u, 1.0)], fractions=1),
                                            self.prep.model).beams  # fmt: skip
            raw = cccs.beam_dose(self.prep, beam, None, None, self.g.spacing, self.g.corner,
                                 grid=self.g)  # type: ignore[arg-type]  # fmt: skip
            col = np.asarray(raw, dtype=np.float32).ravel()[voi] * np.float32(scale)
            nz = np.flatnonzero(col > 0)
            self._columns.append((nz.astype(np.int32), col[nz].astype(np.float32)))
        counts = np.asarray([len(r) for r, _v in self._columns], dtype=np.int64)
        indptr = cp.asarray(np.concatenate([[0], np.cumsum(counts)]).astype(np.int64))
        rows = cp.asarray(np.concatenate([r for r, _v in self._columns]))
        vals = cp.asarray(np.concatenate([v for _r, v in self._columns]))
        self.problem.A = spmv.DetCSR.from_arrays(indptr, rows, vals, (len(self._columns), len(voi))).T

    def _initial_weights(self, rx_gy: float, target_rows: Any) -> None:
        import cupy as cp

        from . import fmo

        x = cp.ones(len(self.units), dtype=cp.float32)
        d = fmo.dose_of(self.problem, x)
        ref = float(cp.median(d[target_rows])) if target_rows is not None and int(target_rows.size) else float(d.max())
        mu = (rx_gy / ref) if ref > 0 else 1.0
        for u in self.units:
            u.mu = mu

    def _voi_points(self) -> np.ndarray:
        nz, ny, nx = self.g.shape
        v = np.asarray(self.voi)
        ii, jj, kk = v % nx, (v // nx) % ny, v // (nx * ny)
        c, s = self.g.corner, self.g.spacing
        return np.stack([c[0] + (ii + 0.5) * s[0], c[1] + (jj + 0.5) * s[1], c[2] + (kk + 0.5) * s[2]], axis=1)

    def _field_in_field(self, level: float, rx_gy: float) -> None:
        import cupy as cp

        from . import fmo

        d = cp.asnumpy(fmo.dose_of(self.problem, cp.asarray(self.model.fluence(), dtype=cp.float32)))
        hot = np.flatnonzero(d > level * rx_gy)
        if not len(hot):
            return
        pts = self._voi_points()[hot]
        new: list[Unit] = []
        for u in [u for u in self.units if u.kind == "open" and not self.wedges[u.beam]]:
            blocked = block_hot(self.beams[u.beam], u.a, u.b, pts)
            if blocked is None:
                continue
            pa, pb = _parked(*blocked, self.jaws[u.beam][0])
            new.append(Unit(beam=u.beam, a=pa, b=pb, mu=0.0, kind="fif"))
        if not new:
            return
        self.units.extend(new)
        self._add_columns(new)
        dao.optimize(self.problem, self.model)
        self.fif.append({"level": level, "hot_voxels": int(len(hot)), "subfields": len(new)})

    def after_optimize(self) -> None:
        """MU 太小的單位關掉（MU 0、形狀留著：矩陣的行數不變）。"""
        for u in self.units:
            if u.mu < self.limits.min_mu:
                u.mu = 0.0

    def _apertures(self) -> list[dao.BeamApertures]:
        out = []
        for i in range(len(self.arcs) or len(self.beams)):
            segs = [sq.Segment(a=u.a, b=u.b, mu=u.mu) for u in self.units if u.beam == i and u.kind != "arc"]
            out.append(dao.BeamApertures(
                beam_index=i, cols=slice(0, 0), rows=np.zeros(0, np.int64), x0=np.zeros(0), x1=np.zeros(0),
                segments=segs, jaw_x=self.jaws[i][0], jaw_y=self.jaws[i][1],
                open_rows=np.arange(len(segs[0].a)) if segs else np.zeros(0, np.int64),
            ))  # fmt: skip
        return out

    def delivery(self) -> Delivery:
        beams: list[Beam] = []
        if self.arcs:
            for i in range(len(self.arcs)):
                mine = [u for u in self.units if u.beam == i]
                if sum(u.mu for u in mine) <= 0:
                    continue  # 整條弧的 MU 被最佳化降到 0：不寫進計畫
                beam = self._unit_beam(Unit(beam=i, a=mine[0].a, b=mine[0].b, kind="arc", k0=0,
                                            k1=len(self.arc_cps[i]) - 1), 0.0)  # fmt: skip
                per_cp = np.zeros(len(beam.control_points) - 1)
                for u in mine:
                    per_cp[u.k0 : u.k1] = u.mu / (u.k1 - u.k0)
                cum = np.concatenate([[0.0], np.cumsum(per_cp)])
                for c, m in zip(beam.control_points, cum, strict=True):
                    c.cumulative_mu = float(m)
                beam.mu = float(cum[-1])
                beams.append(beam)
        else:
            for i in range(len(self.beams)):
                mine = [u for u in self.units if u.beam == i and u.mu > 0]
                if not mine:
                    continue
                beam = self._unit_beam(mine[0], mine[0].mu)
                cum = mine[0].mu
                for u in mine[1:]:
                    extra = self._unit_beam(u, u.mu).control_points
                    for c in extra:
                        c.cumulative_mu += cum
                    beam.control_points += extra
                    cum += u.mu
                beam.mu = float(cum)
                beams.append(beam)
        return Delivery(beams=beams, fractions=self.fractions, plan_label="RTG-SUGGEST")

    def checks(self, dl: Delivery) -> list[dict[str, Any]]:
        if self.arcs:
            from . import vmat
            from .step_and_shoot import machine_limits

            return vmat.checks(dl, max_leaf_mm_per_deg=self.max_leaf, fluence_mode=str(self.prep.model["fluence_mode"]),
                               limits=machine_limits(self.prep.model))  # fmt: skip
        self.aps = self._apertures()
        for ap in self.aps:
            ap.segments = [s for s in ap.segments if s.mu > 0]
        return deliver.checks(self.aps, self.limits)

    def scale(self, factor: float) -> None:
        for u in self.units:
            u.mu *= factor

    def summary(self) -> dict[str, Any]:
        units = []
        for u in self.units:
            d: dict[str, Any] = {"beam": u.beam, "kind": u.kind, "mu": round(u.mu, 2)}
            if u.kind == "arc":
                d["start_deg"] = self.arc_cps[u.beam][u.k0].gantry_deg
                d["stop_deg"] = self.arc_cps[u.beam][u.k1].gantry_deg
            units.append(d)
        return {"margin_mm": self.margin, "field_in_field": self.fif, "units": units,
                "opened_gap_mm": round(self.gap_mm, 1)}  # fmt: skip
