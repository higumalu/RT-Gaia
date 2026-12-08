"""通量最佳化之後：葉片序列 → DAO（CCCS 修正兩輪）→ Monte Carlo 修正 → Monte Carlo 最終劑量 → 正規化。

「校正後」的意思就在這裡：最後一次最佳化用的劑量 ＝ 矩陣 ＋（真正開口的 CCCS − 矩陣）＋（Monte Carlo − CCCS），
所以建議計畫的條件是用 Monte Carlo 劑量判定的，不是用最佳化引擎自己的劑量。

正規化：最高處方的 target 有「D_v ≥ 處方」的目標時，所有 MU 一起縮放讓它剛好達成；縮放讓原本達成的硬限制變成
沒達成 → 不縮放（並說明）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..delivery import Delivery
from . import dao, deliver, fmo
from . import goals as gl
from . import objectives as ob

CCCS_ROUNDS = 2
MC_ROUNDS = 3
MC_MARGIN = 0.015
"""Monte Carlo 修正之後硬限制的內部餘裕（1.5%）：小結構的 D_v 有 1–2% 的統計雜訊。"""
MC_MARGIN_MAX = 0.2
MC_ROUND_HISTORY_FACTOR = 1.0
MC_ROUND_BATCHES = 2
MANY_BEAMS = 12
FINAL_BATCHES_MANY = 3
"""射束 ≥ 12 個（非共平面弧拆成的方向、雙層 sliding window 每個方向兩個射束）時最後的 MC 每束 3 批：不確定度是
所有射束的變異數加總，射束多時每束批數少也夠；10 批的固定開銷會跟射束數一起變大。"""
"""修正輪的 MC 不需要不確定度：2 批（預設 10 批的固定開銷是每個射束每批約 0.1 秒）。"""
MC_MIN_PROGRESS = 0.1
MC_NOISE_VIOLATION = 0.02
"""Monte Carlo 修正一輪後硬限制的違反量（相對值的和）要少 10% 以上才再做下一輪 —— 只在違反量超過 2% 時這樣停：
更小的差可能只是統計雜訊，照常再修。"""
DEFAULT_MC_HISTORIES = 1_000_000_000
FINAL_HISTORY_FACTOR = 2


@dataclass
class DeliverableResult:
    delivery: Delivery
    apertures: list[dao.BeamApertures]
    dose_gy: np.ndarray
    """Monte Carlo 的最終劑量（計算網格，整個療程 Gy，空氣 NaN）。"""
    dose_cccs: np.ndarray
    evaluation: list[dict[str, Any]]
    feasible: bool
    violated: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    checks: list[dict[str, Any]]
    mc_vs_cccs: dict[str, Any]
    normalization: dict[str, Any]
    timings: dict[str, float] = field(default_factory=dict)


def _voi(d: np.ndarray, voi: np.ndarray) -> np.ndarray:
    """VOI 上的劑量，空氣（NaN）當 0：給最佳化（修正項、梯度）用。"""
    v = d.ravel()[voi]
    return np.where(np.isfinite(v), v, 0.0).astype(np.float32)


def _voi_known(d: np.ndarray, voi: np.ndarray, air: np.ndarray | None = None) -> np.ndarray:
    """VOI 上的劑量，空氣留 NaN：給評估用（NaN 不參與內插，跟檢視器的 DVH 一樣）。以前評估也用 `_voi`：肺癌 CTV 裡的
    支氣管讓貼著它的點內插到 0，CTV D99 報 42 Gy（實際 58.5），MC 修正輪以為覆蓋不夠、一直加劑量。
    `air`（計算網格，`package.not_reported`）：存檔時不報的體素這裡也不算 —— 評估的跟檢視器看到的是同一份劑量。"""
    v = np.asarray(d.ravel()[voi], dtype=np.float32)
    return v if air is None else np.where(air.ravel()[voi], np.float32(np.nan), v)


def _status(p: fmo.Problem, d_voi: np.ndarray) -> dict[str, dict[str, Any]]:
    return {r["goal_id"]: r for r in fmo.evaluate(p, d_voi)}


def _normalization_goal(p: fmo.Problem, rx: list[dict[str, Any]]) -> gl.Goal | None:
    if not rx:
        return None
    top = max(rx, key=lambda r: float(r["dose_gy"]))
    return next(
        (g for g in p.goals if g.structure_id == top["structure_id"] and g.metric == "dose_at_volume"
         and g.op == ">=" and g.role == "objective"),
        None,
    )  # fmt: skip


class ImrtBuilder:
    """step-and-shoot：每個射束 sweep 分解、靜態 jaw；MU 太小的開口刪掉。"""

    drop_small = True
    extra_rounds = 0

    def __init__(
        self, fl: Any, prep: Any, limits: deliver.Limits, *, fractions: int, machine: str = "", layers: Any = None,
    ) -> None:  # fmt: skip
        self.fl, self.prep, self.limits, self.fractions, self.machine = fl, prep, limits, fractions, machine
        self.layers = layers
        self.aps = deliver.beam_apertures(fl.sets, fl.intensities, limits)
        n = int(fl.problem.A.shape[1])
        if layers is not None:
            from . import dual

            # 雙層：DAO 直接最佳化兩層的葉片（有效開口 ＝ 交集）；sweep 拆兩層的起點會多開，多修一輪
            base: Any = dual.DualModel(self.aps, n, layers)
            self.extra_rounds = 1
        else:
            base = dao.Model(self.aps, n)
        self.model = dao.with_mlc(base, prep.model, prep.transmissions)

    def after_optimize(self) -> None:
        """MU 太小的開口刪掉。"""
        dao.drop_small(self.model, self.limits.min_mu)

    def delivery(self) -> Delivery:
        dl = deliver.to_delivery(self.aps, self.fl.sets, self.prep.model, fractions=self.fractions,
                                 machine=self.machine)  # fmt: skip
        if self.layers is None:
            return dl
        from . import dual

        # 兩層的位置照 DAO 的（不是從有效開口再拆一次）：控制點兩兩一個開口、順序跟 `to_delivery` 一樣
        jaws = dual.field_jaws(self.prep.model)
        beams = iter(dl.beams)
        for ap in self.aps:
            segs = [x for x in ap.segments if x.mu > 0]
            if not segs:
                continue
            beam = next(beams)
            for i, cp in enumerate(beam.control_points):
                seg = segs[i // 2]
                cp.mlc_a, cp.mlc_b = [float(v) for v in seg.la], [float(v) for v in seg.lb]
                cp.mlc2_a, cp.mlc2_b = [float(v) for v in seg.ua], [float(v) for v in seg.ub]
                cp.jaw_x, cp.jaw_y = jaws
            beam.leaf_boundaries_mm = [float(v) for v in self.layers.lower]
            beam.leaf2_boundaries_mm = [float(v) for v in self.layers.upper]
            beam.mlc_devices = ["MLCX1", "MLCX2"]
        return dl

    def checks(self, dl: Delivery) -> list[dict[str, Any]]:
        return deliver.checks(self.aps, self.limits)

    def scale(self, factor: float) -> None:
        for ap in self.aps:
            for s in ap.segments:
                s.mu *= factor


MU_CAP_HEADROOM = 0.95
"""VMAT 每段 MU 的上限留 5 %：最後的正規化會一起縮放 MU。"""


class VmatBuilder:
    """VMAT：弧的葉片序列、每個控制點間隔一個開口（不刪）、相鄰開口的葉片移動懲罰。"""

    drop_small = False
    extra_rounds = 4
    """開口模型的近似比較粗、每一輪葉片又限制在信賴區間裡：CCCS 修正多做幾輪（共 6 輪）。"""

    def __init__(
        self, fl: Any, prep: Any, limits: deliver.Limits, *, fractions: int, lays: list[Any], geom: dict[str, Any],
        max_leaf_mm_per_deg: float, machine: str = "", jaw_tracking: bool = True, layers: Any = None,
        fine: tuple[list[Any], list[Any], fmo.Problem] | None = None, sequencing: str = "sweep",
        trust_mm: float = 0.0, cap_mu_per_deg: bool = True,
    ) -> None:  # fmt: skip
        """`fine`：(細扇區的弧, 細扇區的子射束, 細扇區劑量矩陣的問題) —— DAO 用（`vmat.arc_apertures`）。
        `sequencing`：`sweep`（理想通量切階梯）｜`aperture`（開口照梯度長出來，`arcgen`；雙層 → sweep）。
        `cap_mu_per_deg`：每段 MU 不超過機器每度 MU 的上限（`MU_CAP_HEADROOM` 倍，留給正規化）—— 不限的話 SRS 的
        MU 會集中在少數幾個控制點（46–75 MU／度，機架要放慢很多）。"""
        import types

        from . import arcgen, vmat

        self.layers = layers
        if layers is not None:
            jaw_tracking = False  # 雙層的機型沒有 jaw

        self.vm, self.fl, self.prep, self.limits = vmat, fl, prep, limits
        self.fractions, self.lays, self.geom, self.machine = fractions, lays, geom, machine
        self.max_leaf = max_leaf_mm_per_deg
        self.jaw_tracking = jaw_tracking
        self.problem = fine[2] if fine is not None else fl.problem
        steps = [abs(((lay.cp_angles[1] - lay.cp_angles[0] + 180) % 360) - 180) if len(lay.cp_angles) > 1 else 1.0
                 for lay in lays]  # fmt: skip
        n = int(self.problem.A.shape[1])
        moves = [max_leaf_mm_per_deg * st for st in steps]
        cps = None
        if sequencing == "aperture" and layers is None:
            mlc = dao.with_mlc(types.SimpleNamespace(dlg_half=0.0, trans=0.0), prep.model, prep.transmissions)
            out_lays, out_sets = (fine[0], fine[1]) if fine is not None else (lays, fl.sets)
            cps = arcgen.generate(out_lays, out_sets, self.problem, moves, n_rows=len(geom["bounds"]) - 1,
                                       dlg_half=mlc.dlg_half, trans=mlc.trans)  # fmt: skip
        self.aps, self.order = vmat.arc_apertures(lays, fl.sets, fl.intensities,
                                                  fine=(fine[0], fine[1]) if fine is not None else None,
                                                  cps=cps)  # fmt: skip
        base = (
            vmat.DualVmatModel(self.aps, n, self.order, moves, layers) if layers is not None
            else vmat.VmatModel(self.aps, n, self.order, moves, cps=cps)
        )  # fmt: skip
        self.model = dao.with_mlc(base, prep.model, prep.transmissions)
        self.model.trust = trust_mm  # 開口最佳化每一輪葉片最多走多遠（`dao._trusted`）；0 ＝ 不限
        if cap_mu_per_deg:
            per_deg = vmat.max_mu_per_deg(machine_limits(prep.model)) * MU_CAP_HEADROOM
            self.model.mu_caps = [per_deg * st for st in steps]
            self.model.cap_mu()
        self.out_lays = fine[0] if fine is not None else lays
        self.cols_of = {ap.beam_index: ap.cols for ap in self.aps}
        if layers is not None:
            self.after_optimize()  # 雙層：sweep 拆成兩層的起點先投影到葉片移動的限制內

    def correction_groups(self, dl: Delivery, g: Any, voi: Any) -> tuple[Any, list[tuple[slice, Any]]]:
        """真正的開口（CCCS）拆成每個扇區各自的劑量：弧照開口最佳化的扇區切成子弧分開算 →
        (總劑量, [(那個扇區的子射束, 它的劑量（VOI）)])。修正項就逐扇區跟著那個扇區的 MU 縮放 —— 開口最佳化把 MU
        從一些角度搬到另一些角度時，模型沒算到的部分（扇區中心角度的近似、葉片移動、散射）跟著搬；整個計畫一組的
        修正項追不上，熱點與器官的劑量模型一直比真實樂觀 3–6 Gy。"""
        import dataclasses

        import cupy as cp

        from ..cccs import engine as cccs

        scale = np.float32(cccs.gy_per_raw(self.prep, dl.fractions))
        total = g.zeros()
        groups: list[tuple[slice, Any]] = []
        zeros = cp.zeros(int(voi.size), dtype=cp.float32)
        done: set[int] = set()
        for beam in dl.beams:
            lay = self.out_lays[beam.number - 1]  # 射束編號 ＝ 第幾條弧
            spans: dict[int, tuple[int, int]] = {}
            for k, si in enumerate(lay.sector_of_segment):
                a, b = spans.get(si, (k, k))
                spans[si] = (min(a, k), max(b, k))
            for si, (k0, k1) in spans.items():
                cps = beam.control_points[k0 : k1 + 2]
                base = cps[0].cumulative_mu
                mu = cps[-1].cumulative_mu - base
                if si not in self.cols_of:
                    continue
                done.add(si)
                if mu <= 1e-6:
                    groups.append((self.cols_of[si], zeros))
                    continue
                sub = dataclasses.replace(beam, mu=float(mu), control_points=[
                    dataclasses.replace(c, cumulative_mu=c.cumulative_mu - base) for c in cps])  # fmt: skip
                d = cp.asarray(cccs.beam_dose(self.prep, sub, None, None, g.spacing, g.corner, grid=g)) * scale
                total += d
                groups.append((self.cols_of[si], d.ravel()[voi]))
        # 整條弧 MU 是 0、沒寫進計畫的：那些扇區也要一組（修正 0）
        groups += [(sl, zeros) for si, sl in self.cols_of.items() if si not in done]
        return total, groups

    def after_optimize(self) -> None:
        """葉片移動投影回上限以內（雙層：每一層各自）；每段 MU 夾到上限以內。"""
        self.model.enforce()
        self.model.cap_mu()

    def delivery(self) -> Delivery:
        dl = self.vm.to_delivery(self.lays, self.model, self.prep.model, fractions=self.fractions,
                                 machine=self.machine, jaw_tracking=self.jaw_tracking, **self.geom)  # fmt: skip
        if self.layers is None:
            return dl
        from . import dual

        jaws = dual.field_jaws(self.prep.model)
        by_number = {b.number: b for b in dl.beams}  # 射束編號 ＝ 第幾條弧（MU 是 0 的弧沒寫進計畫）
        for i, arc_order in enumerate(self.model.order):
            beam = by_number.get(i + 1)
            if not arc_order or beam is None:
                continue
            la, lb, ua, ub = self.model.layer_positions(i)
            for c, cp in enumerate(beam.control_points):
                cp.mlc_a, cp.mlc_b = [float(v) for v in la[c]], [float(v) for v in lb[c]]
                cp.mlc2_a, cp.mlc2_b = [float(v) for v in ua[c]], [float(v) for v in ub[c]]
                cp.jaw_x, cp.jaw_y = jaws
            beam.leaf_boundaries_mm = [float(v) for v in self.layers.lower]
            beam.leaf2_boundaries_mm = [float(v) for v in self.layers.upper]
            beam.mlc_devices = ["MLCX1", "MLCX2"]
        return dl

    def checks(self, dl: Delivery) -> list[dict[str, Any]]:
        return self.vm.checks(dl, max_leaf_mm_per_deg=self.max_leaf, fluence_mode=str(self.prep.model["fluence_mode"]),
                              limits=machine_limits(self.prep.model))  # fmt: skip

    def scale(self, factor: float) -> None:
        for arc in self.model.arcs:
            arc["mu"] = arc["mu"] * factor
        self.model._write()


class FluenceModel:
    """sliding window 的「開口模型」：參數就是子射束的權重（理想通量）；照射的軌跡每次從通量重算（葉片運動計算），
    修正項（真正軌跡的 CCCS／MC − A·x）補 DLG、穿透、葉端漏光。平滑項跟通量最佳化一樣。"""

    leaves = False
    dlg_half = 0.0
    trans = 0.0

    def __init__(self, x: np.ndarray, problem: fmo.Problem) -> None:
        self.x = np.maximum(np.asarray(x, dtype=np.float64), 0.0)
        self.p = problem

    def pack(self) -> np.ndarray:
        return self.x.copy()

    def unpack(self, v: np.ndarray) -> None:
        self.x = np.maximum(np.asarray(v, dtype=np.float64), 0.0)

    def bounds(self) -> list[tuple[float | None, float | None]]:
        return [(0.0, None)] * len(self.x)

    def fluence(self) -> np.ndarray:
        return self.x

    def grad(self, gx: np.ndarray) -> np.ndarray:
        return gx

    def regularizer(self) -> tuple[float, np.ndarray]:
        import cupy as cp

        s = self.p.smoothing if self.p.user_smoothing is None else self.p.user_smoothing
        if s <= 0:
            return 0.0, np.zeros_like(self.x)
        v, g = ob.smoothness(cp.asarray(self.x, dtype=cp.float32), self.p.pairs, s)
        return float(v), cp.asnumpy(g).astype(np.float64)


class SlidingBuilder:
    """sliding window：通量 → 葉片運動計算（每對葉片單向掃過）→ DYNAMIC 射束；最佳化的是通量本身。"""

    drop_small = False
    extra_rounds = 1

    def __init__(
        self, fl: Any, prep: Any, limits: deliver.Limits, *, fractions: int, machine: str = "",
        leaf_speed_mm_s: float = 25.0, layers: Any = None,
    ) -> None:  # fmt: skip
        from . import imrt, sliding

        self.layers = layers

        self.sl, self.imrt, self.fl, self.prep, self.limits = sliding, imrt, fl, prep, limits
        self.fractions, self.machine = fractions, machine
        self.leaf_speed = leaf_speed_mm_s
        self.v = leaf_speed_mm_s / (machine_limits(prep.model)["dose_rate_mu_min"] / 60.0)
        x0 = np.concatenate([inten[s.row, s.col] for s, inten in zip(fl.sets, fl.intensities, strict=True)])
        self.model = dao.with_mlc(FluenceModel(x0, fl.problem), prep.model, prep.transmissions)
        self.mu_scale = 1.0
        self.aps: list[dao.BeamApertures] = []

    def delivery(self) -> Delivery:
        inten = self.imrt.intensity_grids(self.fl.sets, self.model.x)
        dl, _ = self.sl.to_delivery(self.fl.sets, inten, self.prep.model, fractions=self.fractions, v=self.v,
                                    dlg_half=self.model.dlg_half, mu_scale=self.mu_scale,
                                    machine=self.machine, layers=self.layers)  # fmt: skip
        if self.layers is not None:
            for b in dl.beams:
                b.mlc_devices = ["MLCX1", "MLCX2"]
        return dl

    def after_optimize(self) -> None:
        pass

    def checks(self, dl: Delivery) -> list[dict[str, Any]]:
        return self.sl.checks(dl, leaf_speed_mm_s=self.leaf_speed, fluence_mode=str(self.prep.model["fluence_mode"]),
                              dose_rate_mu_min=machine_limits(self.prep.model)["dose_rate_mu_min"])  # fmt: skip

    def scale(self, factor: float) -> None:
        # 只縮放 MU（葉片的軌跡對累積 MU 的比例不變 → 通量剛好乘 factor；葉片變快時機器降劑量率）
        self.mu_scale *= factor


def machine_limits(model: dict[str, Any]) -> dict[str, float]:
    """機器的照射速度（可照射性檢查與照射時間的估計用）：一般 C 型臂與雙層 MLC 的環形機架（Halcyon 類）。"""
    from . import dual, vmat

    if dual.is_dual(model):
        return dict(DUAL_LAYER_LIMITS)
    mode = str(model.get("fluence_mode") or "STANDARD").upper()
    return {"gantry_deg_s": vmat.GANTRY_DEG_PER_S, "leaf_mm_s": vmat.LEAF_MM_PER_S,
            "dose_rate_mu_min": vmat.DOSE_RATE_MU_PER_MIN.get(mode, 600.0)}  # fmt: skip


DUAL_LAYER_LIMITS = {"gantry_deg_s": 24.0, "leaf_mm_s": 50.0, "dose_rate_mu_min": 800.0}
"""雙層 MLC 的環形機架（Halcyon 類）的公開規格典型值：機架每分鐘 4 圈、葉片 5 cm/s、FFF 800 MU/min。"""


def make_deliverable(
    fl: Any, prep: Any, g: Any, inp: Any, voi: np.ndarray, *, rx: list[dict[str, Any]], fractions: int,
    limits: deliver.Limits, histories: int, workdir: Any, machine: str = "", progress: Any = None,
    builder: Any = None, cccs_rounds: int | None = None, air: np.ndarray | None = None,
) -> DeliverableResult:  # fmt: skip
    """`air`：不報劑量的體素（`package.not_reported`），評估時當空氣。"""
    import cupy as cp

    t0 = time.time()

    def prog(f: float, what: str) -> None:
        if progress is not None:
            progress(f, what)

    b = builder or ImrtBuilder(fl, prep, limits, fractions=fractions, machine=machine)
    P: fmo.Problem = getattr(b, "problem", None) or fl.problem
    voi_gpu = cp.asarray(voi)
    aps, model = b.aps, b.model

    def delivery() -> Delivery:
        return b.delivery()

    timings: dict[str, float] = {}
    rounds_cccs = cccs_rounds if cccs_rounds is not None else CCCS_ROUNDS + b.extra_rounds
    grouped = hasattr(b, "correction_groups")

    def true_dose(dl: Delivery) -> tuple[Any, Any]:
        """完整 CCCS 的劑量；有分組（VMAT 的扇區）的話一起回各組的劑量。"""
        if grouped:
            return b.correction_groups(dl, g, voi_gpu)
        return deliver.aperture_dose(prep, g, dl), None

    trust = float(getattr(model, "trust", 0.0) or 0.0)
    region = dao.TrustRegion(trust) if trust > 0 else None
    if region is not None:
        # 起點先投影成可照射的（sweep 排出來的弧相鄰控制點可以差上百 mm）：信賴區間比的是可照射的開口之間
        b.after_optimize()
    last: tuple[Any, Any, float] | None = None  # 上一組（接受的）開口的真實劑量、分組、目標值

    def dose_value() -> float:
        x = cp.asarray(model.fluence(), dtype=cp.float32)
        return float(ob.total(P.terms, fmo.dose_of(P, x))[0])

    for r in range(rounds_cccs):
        prog(0.1 + 0.45 * r / max(rounds_cccs, 1), "aperture optimization")
        D, groups = true_dose(delivery())
        if region is not None:
            f_true = float(ob.total(P.terms, D.ravel()[voi_gpu])[0])
            if not region.judge(model, f_true) and last is not None:
                D, groups, f_true = last  # 模型在這麼遠的地方不準：退回上一組，範圍縮小再走
            last = (D, groups, f_true)
        x = cp.asarray(model.fluence(), dtype=cp.float32)
        fmo.correct(P, x, D.ravel()[voi_gpu], groups)
        if region is not None:
            model.trust = region.radius
            v0 = model.pack()
        dao.optimize(P, model)
        b.after_optimize()
        if region is not None:
            region.step(model, v0, f_true, dose_value())
    final: tuple[Any, Any] | None = None
    if region is not None:
        # 最後一輪也要判：真實的比上一組差就退回（後面的 MC 從這裡開始）
        D, groups = true_dose(delivery())
        accepted = region.judge(model, float(ob.total(P.terms, D.ravel()[voi_gpu])[0]))
        final = (D, groups) if accepted or last is None else (last[0], last[1])
        model.trust = region.radius  # Monte Carlo 修正輪沿用最後的範圍
        timings["dao_trust_mm"] = round(region.radius, 2)
        timings["dao_rejected"] = float(region.rejected)
    timings["dao"] = round(time.time() - t0, 2)
    prog(0.55, "Monte Carlo")
    t1 = time.time()
    # Monte Carlo 修正：MC − CCCS（同一組開口）加到修正項再解；最後的 MC 還有硬限制沒達成 → 用新的 MC 再修一輪，
    # 那幾條的權重與餘裕加大（MC 有統計雜訊，餘裕至少 `MC_MARGIN`）
    for t in P.terms:
        if t.role == "constraint" and not fmo.is_lock(t.goal_id):
            t.extra["margin"] = max(float(t.extra.get("margin") or 0.0), MC_MARGIN)
            fmo._apply_margin(t)
    dl = delivery()
    D, groups = final if final is not None else true_dose(dl)
    d_cccs = cp.asnumpy(D)
    # 修正輪的 MC 只拿來算（模糊過的）修正項、不要不確定度：分 2 批（固定開銷小很多）；最後判定的那次歷史數加倍、10 批
    round_histories = max(1, int(histories * MC_ROUND_HISTORY_FACTOR))
    if histories <= 0:  # 沒有 Monte Carlo：最終劑量就是 CCCS
        d_mc = d_cccs
    else:
        d_mc = deliver.mc_dose(inp, dl, workdir, histories=round_histories, batches=MC_ROUND_BATCHES)
    prev_violation = fmo.violation(P, _status(P, _voi_known(d_mc, voi, air)))
    rounds = 0
    for rounds in range(1, (MC_ROUNDS if histories > 0 else 0) + 1):
        corr = deliver.mc_correction(d_mc, d_cccs)
        x = cp.asarray(model.fluence(), dtype=cp.float32)
        c_voi = cp.asarray(corr.ravel()[voi])
        total_voi = cp.asarray(_voi(d_cccs, voi))
        if groups is not None:
            # MC − CCCS 照各組在那個體素的劑量比例分給各組
            share = 1.0 / cp.maximum(total_voi, 1e-6)
            groups = [(sl, part + c_voi * part * share) for sl, part in groups]
        fmo.correct(P, x, total_voi + c_voi, groups)
        prog(0.55 + 0.1 * rounds, "Monte Carlo corrected optimization")
        dao.optimize(P, model)
        b.after_optimize()
        dl = delivery()
        D, groups = true_dose(dl)
        d_cccs = cp.asnumpy(D)
        d_mc = deliver.mc_dose(inp, dl, workdir, histories=round_histories, batches=MC_ROUND_BATCHES)
        st = _status(P, _voi_known(d_mc, voi, air))
        bad = [t for t in P.terms if t.role == "constraint" and not fmo.is_lock(t.goal_id)
               and st.get(t.goal_id, {}).get("status") == "fail"]  # fmt: skip
        if not bad:
            break
        if rounds == MC_ROUNDS:
            break
        v = fmo.violation(P, st)
        if v > MC_NOISE_VIOLATION and v > prev_violation * (1.0 - MC_MIN_PROGRESS):
            # 加碼也沒讓違反量變少（例如條件本身做不到）：再跑也只是花時間
            timings["mc_no_progress"] = 1.0
            break
        prev_violation = v
        goal_of = {gg.goal_id: gg for gg in P.goals}
        for t in bad:
            # 內部餘裕加上 Monte Carlo 判定實際差的那麼多（模型與真實劑量的差是系統性的，加倍 0.5% 追不上）
            r, gg = st[t.goal_id], goal_of.get(t.goal_id)
            miss = 0.0
            if r.get("margin") is not None and gg is not None:
                miss = abs(float(r["margin"])) / max(abs(float(gg.value)), 1e-6)
            t.weight = min(ob.CONSTRAINT_MAX_WEIGHT, t.weight * ob.CONSTRAINT_GROWTH)
            t.extra["margin"] = min(MC_MARGIN_MAX, float(t.extra.get("margin") or MC_MARGIN) + miss)
            fmo._apply_margin(t)
    u_mc = None
    if histories > 0:
        # 判定用的最終劑量：歷史數加倍（近似最大值這種指標對雜訊最敏感，雜訊只會讓它偏高）
        d_mc, u_mc = deliver.mc_dose(inp, dl, workdir, histories=FINAL_HISTORY_FACTOR * histories,
                                     with_uncertainty=True,
                                     batches=FINAL_BATCHES_MANY if len(dl.beams) >= MANY_BEAMS else None)  # fmt: skip
    timings["monte_carlo"] = round(time.time() - t1, 2)
    timings["mc_rounds"] = rounds
    d_voi = _voi_known(d_mc, voi, air)
    st = _status(P, d_voi)
    # 正規化
    norm: dict[str, Any] = {"applied": False}
    ng = _normalization_goal(P, rx)
    if ng is not None and st.get(ng.goal_id, {}).get("value"):
        factor = float(ng.value) / float(st[ng.goal_id]["value"])
        st2 = _status(P, d_voi * factor)
        cons = {x.goal_id for x in P.goals if x.role == "constraint" and not fmo.is_lock(x.goal_id)}
        failing = [gid for gid in cons if st.get(gid, {}).get("status") == "fail"]
        broke = [gid for gid in cons if st.get(gid, {}).get("status") == "pass" and st2[gid]["status"] == "fail"]
        norm = {"goal_id": ng.goal_id, "factor": round(factor, 4)}
        if failing:
            # 已經有硬限制沒達成：任何縮放都可能讓它更糟（往上）或讓覆蓋更差（往下）—— 照實報告，不縮放
            norm.update({"applied": False, "reason": "有硬限制沒達成：不縮放", "broken": failing})
        elif broke:
            norm.update({"applied": False, "reason": "縮放會讓已經達成的硬限制變成沒達成", "broken": broke})
        elif abs(factor - 1.0) > 1e-4:
            b.scale(factor)
            d_mc = d_mc * np.float32(factor)
            d_cccs = d_cccs * np.float32(factor)
            d_voi = d_voi * np.float32(factor)
            dl = delivery()
            norm["applied"] = True
    evaluation = [r for r in fmo.evaluate(P, d_voi) if not fmo.is_lock(r["goal_id"])]
    by_goal = {gg.goal_id: gg for gg in P.goals}
    if u_mc is not None:
        u_voi = u_mc.ravel()[voi]
        sig: dict[str, float | None] = {}
        for gg in P.goals:
            r = next((e for e in evaluation if e["goal_id"] == gg.goal_id), None)
            if gg.structure_id not in P.rows or r is None:
                continue
            sig[gg.goal_id] = gl.noise_sigma(gg, r["value"], fmo.sample(P, gg.structure_id, d_voi),
                                             fmo.sample(P, gg.structure_id, u_voi))  # fmt: skip
        gl.annotate_noise(evaluation, P.goals, sig)
    st = {r["goal_id"]: r for r in evaluation}
    violated = [
        {"goal_id": gid, "label": by_goal[gid].label(), "value": st[gid]["value"], "margin": st[gid]["margin"],
         "sigma_gy": st[gid].get("sigma_gy"), "noise_limited": bool(st[gid].get("noise_limited"))}
        for gid in dict.fromkeys(t.goal_id for t in P.terms if t.role == "constraint" and not fmo.is_lock(t.goal_id))
        if st.get(gid, {}).get("status") == "fail"
    ]  # fmt: skip
    P.correction = None
    bad_ids = [v["goal_id"] for v in violated]
    conflicts = fmo._conflicts(P, cp.asarray(np.nan_to_num(d_voi)), bad_ids) if violated else []
    tgt = np.zeros(d_mc.shape, dtype=bool).ravel()
    for r_ in rx:
        rows = P.rows.get(r_["structure_id"])
        if rows is not None:
            tgt[voi[cp.asnumpy(rows)]] = True
    ok = tgt & np.isfinite(d_mc.ravel()) & (d_cccs.ravel() > 0)
    ratio = d_mc.ravel()[ok] / d_cccs.ravel()[ok] if ok.any() else np.zeros(0)
    mc_vs = {"median": float(np.median(ratio)) if ratio.size else None,
             "p5": float(np.percentile(ratio, 5)) if ratio.size else None,
             "p95": float(np.percentile(ratio, 95)) if ratio.size else None}  # fmt: skip
    timings["total"] = round(time.time() - t0, 2)
    return DeliverableResult(
        delivery=dl, apertures=aps, dose_gy=d_mc, dose_cccs=d_cccs, evaluation=evaluation,
        feasible=not violated,
        violated=violated, conflicts=conflicts, checks=b.checks(dl), mc_vs_cccs=mc_vs,
        normalization=norm, timings=timings,
    )  # fmt: skip
