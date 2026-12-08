"""可照射的建議計畫（實驗用）：葉片序列、DAO 的梯度、可照射性檢查、RTPLAN 寫出與讀回（不需要 GPU 的部分）。"""

from __future__ import annotations

import io

import numpy as np
import pydicom
import pytest
from rtgaia_dosecalc.delivery import Delivery, segments
from rtgaia_dosecalc.from_rtplan import read_delivery
from rtgaia_dosecalc.planning import dao, deliver
from rtgaia_dosecalc.planning import sequencing as sq
from rtgaia_dosecalc.planning.beamlets import BeamGeometry, BeamletSet


def _profile_from_segments(segs: list[sq.Segment], x_centres: np.ndarray, rows: int) -> np.ndarray:
    out = np.zeros((rows, len(x_centres)))
    for s in segs:
        for r in range(rows):
            out[r] += s.mu * ((x_centres > s.a[r]) & (x_centres < s.b[r]))
    return out


def test_sweep_reproduces_the_quantized_fluence() -> None:
    rng = np.random.default_rng(3)
    x_edges = np.arange(-50.0, 50.1, 5.0)
    inten = rng.uniform(0, 10, size=(6, len(x_edges) - 1))
    inten[:, :3] = 0
    levels = 8
    segs = sq.sweep(inten, x_edges, levels=levels)
    delta = inten.max() / levels
    want = np.rint(inten / delta) * delta
    got = _profile_from_segments(segs, 0.5 * (x_edges[:-1] + x_edges[1:]), inten.shape[0])
    assert np.allclose(got, want), "所有開口加起來 ＝ 量化後的通量"
    assert all(np.all(s.b >= s.a) for s in segs), "左葉片不會跑到右葉片右邊"
    jx, jy = sq.jaws(segs, np.arange(-15.0, 15.1, 5.0))
    sq.park(segs, jx)
    closed = [(s.a[r], s.b[r]) for s in segs for r in range(6) if s.b[r] - s.a[r] <= 0.1]
    assert all(a <= jx[0] - sq.PARK_MM + 1e-9 for a, _b in closed), "關著的葉片停在左 jaw 後面"


def _toy_model() -> tuple[dao.Model, np.ndarray]:
    rows = np.repeat(np.arange(3), 4)
    x0 = np.tile(np.arange(4) * 5.0 - 10, 3)
    x1 = x0 + 5.0
    a = np.array([-7.0, -9.0, -3.0])
    b = np.array([6.0, 2.5, 8.0])
    seg = sq.Segment(a=a.copy(), b=b.copy(), mu=3.0)
    seg2 = sq.Segment(a=a.copy() + 1.3, b=b.copy() - 2.1, mu=1.7)
    ap = dao.BeamApertures(beam_index=0, cols=slice(0, 12), rows=rows, x0=x0, x1=x1, segments=[seg, seg2],
                           jaw_x=(-10.0, 10.0), jaw_y=(-7.5, 7.5), open_rows=np.arange(3))  # fmt: skip
    return dao.Model([ap], 12), np.random.default_rng(5).normal(size=12)


def test_dao_gradient_matches_finite_differences() -> None:
    model, g = _toy_model()
    v = model.pack()

    def f(vv: np.ndarray) -> float:
        model.unpack(vv)
        return float(model.fluence() @ g)

    model.unpack(v)
    analytic = model.grad(g)
    eps = 1e-4
    numeric = np.array([(f(v + eps * e) - f(v - eps * e)) / (2 * eps) for e in np.eye(len(v))])
    assert np.allclose(analytic, numeric, atol=1e-5), np.c_[analytic, numeric]


def test_checks_flag_small_mu_and_gaps() -> None:
    model, _g = _toy_model()
    ap = model.beams[0]
    assert all(c["ok"] for c in deliver.checks([ap], deliver.Limits()))
    ap.segments[1].mu = 0.4
    ap.segments[0].b[1] = ap.segments[0].a[1] + 0.3
    bad = {c["check"]: c for c in deliver.checks([ap], deliver.Limits())}
    assert not bad["min_mu"]["ok"] and bad["min_mu"]["detail"] == 0.4
    assert not bad["min_gap"]["ok"]
    assert dao.drop_small(model, 1.0) == 1 and len(ap.segments) == 1


def _delivery() -> Delivery:
    from rtgaia_testbe.fixtures.synth_plan import leaf_boundaries

    bounds = leaf_boundaries()
    geom = BeamGeometry(name="G040", gantry_deg=40.0, collimator_deg=10.0, couch_deg=0.0,
                        isocenter_lps=(1.0, -2.0, 3.0), leaf_boundaries_mm=bounds)  # fmt: skip
    n = len(bounds) - 1
    segs = [sq.Segment(a=np.full(n, -20.0), b=np.full(n, 20.0), mu=12.5),
            sq.Segment(a=np.full(n, -10.0), b=np.full(n, 5.0), mu=7.25)]  # fmt: skip
    ap = dao.BeamApertures(beam_index=0, cols=slice(0, 0), rows=np.zeros(0, int), x0=np.zeros(0), x1=np.zeros(0),
                           segments=segs, jaw_x=(-22.0, 22.0), jaw_y=(-30.0, 30.0), open_rows=np.arange(n))  # fmt: skip
    s = BeamletSet(beam=geom, rects=np.zeros((0, 4)), row=np.zeros(0, int), col=np.zeros(0, int), x_edges=np.zeros(2))
    model = {"energy_mv": 6.0, "fluence_mode": "FFF", "mlc_devices": ["MLCX"]}
    return deliver.to_delivery([ap], [s], model, fractions=30, machine="TB1")


def test_delivery_is_step_and_shoot() -> None:
    d = _delivery()
    b = d.beams[0]
    assert b.mu == pytest.approx(19.75) and len(b.control_points) == 4
    segs = segments(b)
    assert [round(m, 2) for _a, _b, m in segs] == [12.5, 7.25], "開口之間 MU 不變：形狀換的時候不照"


def test_rtplan_round_trip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_core.rtplan_export import build_rtplan

    d = _delivery()
    ds = build_rtplan(delivery=d, frame_of_reference_uid="1.2.3.4", study_uid="1.2.3.5", label="TEST",
                      prescription=[{"structure_id": "p", "name": "PTV_60", "dose_gy": 60.0}],
                      operator="dr")  # fmt: skip
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    path = tmp_path / "rp.dcm"
    path.write_bytes(buf.getvalue())
    back = pydicom.dcmread(path)
    assert back.ApprovalStatus == "UNAPPROVED" and back.RTPlanLabel.startswith("RTG-")
    assert "EXPERIMENTAL" in back.RTPlanDescription and back.PlanIntent == "RESEARCH"
    assert float(back.DoseReferenceSequence[0].TargetPrescriptionDose) == 60.0
    deliv, why = read_delivery(path)
    assert deliv is not None, why
    b0, b1 = d.beams[0], deliv.beams[0]
    assert deliv.fractions == 30 and b1.fluence_mode == "FFF" and b1.machine == "TB1"
    assert b1.mu == pytest.approx(b0.mu, rel=1e-5)
    assert [round(c.cumulative_mu, 3) for c in b1.control_points] == [
        round(c.cumulative_mu, 3) for c in b0.control_points
    ]
    assert b1.control_points[0].gantry_deg == 40.0 and b1.control_points[0].collimator_deg == 10.0
    assert b1.isocenter_lps == pytest.approx(b0.isocenter_lps)
    assert b1.control_points[2].mlc_a == pytest.approx(b0.control_points[2].mlc_a)
    assert b1.control_points[0].jaw_x == pytest.approx((-22.0, 22.0))


def test_pareto_axes_emphasis_and_mixing() -> None:
    from rtgaia_dosecalc.planning import goals as gl
    from rtgaia_dosecalc.planning import objectives as ob
    from rtgaia_dosecalc.planning import pareto

    def g(sid: str, metric: str, op: str, value: float, role: str = "objective", prio: int = 2, **params):  # type: ignore[no-untyped-def]
        return gl.check_goal({"structure": sid, "structure_id": sid, "metric": metric, "op": op, "value": value,
                              "role": role, "priority": prio, "params": params})[0]  # fmt: skip

    goals = [g("ptv", "dose_at_volume", ">=", 60, prio=1, volume=95), g("cord", "max", "<=", 45, role="constraint"),
             g("parL", "mean", "<=", 25, prio=2), g("parR", "mean", "<=", 25, prio=3),
             g("lar", "mean", "<=", 44)]  # fmt: skip
    ax = pareto.axes(goals, {"ptv"})
    assert [a.key for a in ax] == ["coverage", "oar:lar", "oar:parL", "oar:parR"], "target 先、OAR 依優先序"
    assert all("cord" not in a.goal_ids[0] for a in ax), "硬限制不是取捨的軸"
    terms = [ob.Term(kind="mean_over", rows=None, dose=25.0, weight=10.0, role="objective", goal_id=goals[2].goal_id),
             ob.Term(kind="over", rows=None, dose=45.0, weight=100.0, role="constraint",
                     goal_id=goals[1].goal_id)]  # fmt: skip
    par = next(a for a in ax if a.key == "oar:parL")
    e = pareto.emphasized(terms, par)
    assert e[0].weight == 100.0 and e[0].dose == pytest.approx(25 * pareto.STRETCH)
    assert e[1].weight == 100.0 and e[1].dose == 45.0 and terms[0].weight == 10.0, "硬限制不動、原本的項不改"
    k = f"f{ax.index(par) + 1}"
    m = pareto.mixed_terms(terms, ax, {"f0": 1.0, k: 1.0})
    assert m[0].weight == pytest.approx(10 * (1 + pareto.EMPHASIS) / 2)
    assert m[0].dose == pytest.approx(25 * (1 + pareto.STRETCH) / 2)
    assert m[1].weight == 100.0
    a = np.array([1.0, 2.0, np.nan])
    b = np.array([3.0, 6.0, np.nan])
    c = pareto.combine([a, b], [3, 1])
    assert c[:2] == pytest.approx([1.5, 3.0]) and np.isnan(c[2])
    with pytest.raises(ValueError):
        pareto.combine([a, b], [0, 0])


def _arc_model(max_move: float = 8.0):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.planning import vmat

    rows = np.repeat(np.arange(3), 4)
    x0 = np.tile(np.arange(4) * 5.0 - 10, 3)
    x1 = x0 + 5.0
    rng = np.random.default_rng(2)
    segs = []
    for _k in range(4):
        a = rng.uniform(-9, -1, 3)
        segs.append(sq.Segment(a=a.copy(), b=a + rng.uniform(2, 9, 3), mu=float(rng.uniform(1, 3))))
    aps = [dao.BeamApertures(beam_index=i, cols=slice(0, 12), rows=rows, x0=x0, x1=x1,
                             segments=segs[2 * i : 2 * i + 2], jaw_x=(-10.0, 10.0), jaw_y=(-7.5, 7.5),
                             open_rows=np.arange(3)) for i in range(2)]  # fmt: skip
    order = [[(0, 0), (0, 1), (1, 0), (1, 1)]]
    m = vmat.VmatModel(aps, 12, order, [max_move])
    m.dlg_half, m.trans = 0.6, 0.015
    return m


def test_vmat_model_gradient_penalty_and_enforcement() -> None:
    m = _arc_model()
    g = np.random.default_rng(7).normal(size=12)
    v = m.pack()

    def f(vv: np.ndarray) -> float:
        m.unpack(vv)
        return float(m.fluence() @ g) + 3.0 * m.penalty()[0]

    m.unpack(v)
    analytic = m.grad(g) + 3.0 * m.penalty()[1]
    eps = 1e-5
    numeric = np.array([(f(v + eps * e) - f(v - eps * e)) / (2 * eps) for e in np.eye(len(v))])
    assert np.allclose(analytic, numeric, atol=1e-4), np.c_[analytic, numeric][np.abs(analytic - numeric) > 1e-4]
    m.unpack(v)
    seg0 = m.beams[0].segments[0]
    arc = m.arcs[0]
    assert seg0.a[0] == pytest.approx((arc["a"][0][0] + arc["a"][1][0]) / 2), "段的開口 ＝ 前後控制點的平均"
    tight = _arc_model(max_move=0.5)
    assert tight.penalty()[0] > 0
    tight.enforce()
    a = tight.arcs[0]["a"]
    b = a + tight.arcs[0]["g"]
    assert np.abs(np.diff(a, axis=0)).max() <= 0.5 + 1e-9 and np.abs(np.diff(b, axis=0)).max() <= 0.5 + 1e-9
    assert tight.penalty()[0] == pytest.approx(0.0, abs=1e-12)


def test_dao_trust_region_keeps_each_round_near_its_start() -> None:
    m = _arc_model()
    v = m.pack()
    free = dao._trusted(m, v)
    assert free == m.bounds(), "沒有 trust 時就是模型自己的範圍"
    m.trust = 3.0
    box = dao._trusted(m, v)
    mu = m.mu_mask() > 0
    for i, ((lo, hi), (blo, bhi)) in enumerate(zip(box, free, strict=True)):
        assert lo <= v[i] <= hi, "起點在範圍裡"
        assert blo is None or lo >= blo - 1e-12
        assert bhi is None or hi <= bhi + 1e-12
        if not mu[i]:
            assert hi - lo <= 2 * 3.0 + 1e-9, "葉片每一輪最多走 ± 3 mm"
    mean_mu = v[mu].mean()
    widths = np.array([hi - lo for lo, hi in box])[mu]
    frac = dao.TRUST_MU_PER_MM * 3.0
    assert np.all(widths <= 2 * frac * np.maximum(v[mu], mean_mu) + 1e-9), "MU 每一輪最多變 ± 30 %"


def test_trust_region_lets_an_all_zero_plan_grow_back() -> None:
    m = _arc_model()
    v = m.pack()
    mu = m.mu_mask() > 0
    m.trust = 10.0
    v[mu] = 0.0
    hi = np.array([b[1] for b in dao._trusted(m, v)])[mu]
    assert np.all(hi > 0), "全部 0 MU 時 MU 的範圍不能是 (0, 0)"


def test_trust_region_follows_how_well_the_model_predicted() -> None:
    m = _arc_model()
    v0 = m.pack()
    region = dao.TrustRegion(10.0)
    assert region.judge(m, 5.0), "第一輪沒有可以比的"
    leaf = np.flatnonzero(m.mu_mask() == 0)[0]
    moved = v0.copy()
    moved[leaf] += 10.0
    m.unpack(moved)
    region.step(m, v0, 10.0, 6.0)  # 模型說 10 → 6，走到邊界
    assert region.judge(m, 6.5) and region.radius == 20.0, "模型準、走到邊界 → 放寬"
    m.unpack(moved)
    region.step(m, v0, 10.0, 6.0)
    assert region.judge(m, 9.5) and region.radius == 5.0, "降得比預估少很多 → 範圍減半、不退回"
    m.unpack(moved)
    region.step(m, v0, 10.0, 6.0)
    assert not region.judge(m, 12.0), "反而變差 → 退回"
    assert np.allclose(m.pack(), v0) and region.rejected == 1 and region.radius == 2.5


def test_arc_aperture_pricing_respects_gaps_and_leaf_travel() -> None:
    from rtgaia_dosecalc.planning import arcgen

    beam = BeamGeometry(name="A", gantry_deg=0.0, collimator_deg=0.0, couch_deg=0.0, isocenter_lps=(0.0, 0.0, 0.0),
                        sad_mm=1000.0, patient_position="HFS", leaf_boundaries_mm=[-10.0, 0.0, 10.0])  # fmt: skip
    edges = np.arange(-40.0, 40.1, 10.0)
    # 第 0 列：兩段子射束（格 1–2、格 5–6，中間是兩個病灶之間的空隙）；第 1 列：格 2–5
    cells = [(0, 1), (0, 2), (0, 5), (0, 6), (1, 2), (1, 3), (1, 4), (1, 5)]
    row = np.array([r for r, _ in cells], dtype=np.int32)
    col = np.array([c for _, c in cells], dtype=np.int32)
    rects = np.stack([edges[col], edges[col + 1], np.where(row == 0, -10.0, 0.0), np.where(row == 0, 0.0, 10.0)], 1)
    s = BeamletSet(beam=beam, rects=rects, row=row, col=col, x_edges=edges)
    gr = arcgen._Grid(s, 0)
    g = np.array([-1.0, -1.0, -1.0, -1.0, -1.0, 0.5, -1.0, -1.0])
    free = np.tile([-np.inf, np.inf, -np.inf, np.inf, np.inf], (2, 1))
    val, a, b = gr.price(g, free)
    assert (a[0], b[0]) in ((-30.0, -10.0), (10.0, 30.0)), "不跨過沒有子射束的空隙"
    assert (a[1], b[1]) == (-20.0, 20.0) and val == pytest.approx(-2.0 - 2.5), "中間正的梯度比兩邊負的少 → 整段開"
    tight = free.copy()
    tight[1] = [-np.inf, np.inf, -np.inf, 0.0, np.inf]  # 右葉片追不到 0 以外
    _val, a, b = gr.price(g, tight)
    assert (a[1], b[1]) == (-20.0, -10.0)
    width = free.copy()
    width[:, 4] = 10.0  # 前後的控制點那一列關著：開口寬 ≤ 2 × 上限 × 距離
    _val, a, b = gr.price(g, width)
    assert np.nanmax(b - a) <= 10.0 + 1e-9

    A = np.full((5, 2), -200.0)
    B = A.copy()
    known = np.array([True, False, False, False, True])
    A[0], B[0] = [-20.0, -10.0], [20.0, -10.0]  # 第 1 列關著
    A[4], B[4] = [0.0, 0.0], [40.0, 20.0]
    rng = arcgen._ranges(A, B, known, 1, np.array([0, 1]), 5.0)
    assert rng[0].tolist() == [-15.0, -15.0, 25.0, 25.0, np.inf], "開著 → 前後兩個的位置 ± 上限 × 距離取交集"
    assert rng[1, 4] == pytest.approx(10.0), "關著 → 開口寬 ≤ 2 × 5 mm × 1"
    arcgen._interpolate(A, B, known)
    assert A[2, 0] == pytest.approx(-10.0) and B[2, 0] == pytest.approx(30.0), "兩邊開著 → 線性內插"
    assert A[2, 1] == pytest.approx(5.0) and B[2, 1] == pytest.approx(15.0), "一邊關著 → 往那邊的中心縮"
    C, D = np.array([[0.0], [5.0], [5.0], [9.0]]), np.array([[10.0], [5.0], [5.0], [19.0]])
    arcgen.place_closed(C, D, -50.0)
    assert C[1, 0] == D[1, 0] and C[1, 0] == pytest.approx(5.0 + (14.0 - 5.0) / 3), "關著的葉片停在前後開口中心之間"


def test_vmat_layout_delivery_and_rtplan(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_core.rtplan_export import build_rtplan
    from rtgaia_dosecalc.planning import vmat

    arcs = [vmat.Arc("A1", 181.0, 179.0, "cw", 30.0), vmat.Arc("A2", 90.0, 270.0, "ccw", 0.0)]
    lays, geoms = vmat.layout(arcs, iso=(0.0, 0.0, 0.0), sad=1000.0, position="HFS", bounds=[-10.0, -5.0, 0.0, 5.0],
                              cp_step=4.0, sector_deg=40.0)  # fmt: skip
    assert arcs[0].span == pytest.approx(358.0) and arcs[1].span == pytest.approx(180.0)
    assert [len(x.cp_angles) for x in lays] == [91, 46]
    assert lays[1].cp_angles[1] == pytest.approx(86.0), "逆時針：角度遞減"
    assert len(geoms) == 9 + 5 and geoms[0].collimator_deg == 30.0, "90 段每 10 段一個扇區、45 段 → 5 個"
    m = _arc_model()
    lay = vmat.ArcLayout(arc=arcs[0], cp_angles=[181.0, 185.0, 189.0, 193.0, 197.0], sector_of_segment=[0, 0, 1, 1],
                         sectors=[0, 1])  # fmt: skip
    model = {"energy_mv": 6.0, "fluence_mode": "STANDARD", "mlc_devices": ["MLCX"]}
    d = vmat.to_delivery([lay], m, model, fractions=5, iso=(0.0, 0.0, 0.0), sad=1000.0, position="HFS",
                         bounds=[-7.5, -2.5, 2.5, 7.5])  # fmt: skip
    b = d.beams[0]
    assert len(b.control_points) == 5 and b.mu == pytest.approx(float(m.arcs[0]["mu"].sum()))
    assert [c.gantry_deg for c in b.control_points] == [181.0, 185.0, 189.0, 193.0, 197.0]
    tracked = vmat.to_delivery([lay], m, model, fractions=5, iso=(0.0, 0.0, 0.0), sad=1000.0, position="HFS",
                               bounds=[-7.5, -2.5, 2.5, 7.5], jaw_tracking=True)  # fmt: skip
    for c, ct in zip(b.control_points, tracked.beams[0].control_points, strict=True):
        assert ct.jaw_x[0] >= c.jaw_x[0] - 1e-9 and ct.jaw_x[1] <= c.jaw_x[1] + 1e-9, "跟著開口的 jaw 不超過弧的 jaw"
        open_rows = [r for r in range(3) if ct.mlc_b[r] - ct.mlc_a[r] > 0.6]
        if open_rows:
            want = max(c.jaw_x[0], min(ct.mlc_a[r] for r in open_rows) - 2.0)
            assert ct.jaw_x[0] == pytest.approx(want), "開口外框 ＋ 2 mm（夾在弧的 jaw 裡）"
    checks = {c["check"]: c for c in vmat.checks(d, max_leaf_mm_per_deg=5.0, fluence_mode="STANDARD")}
    assert checks["delivery_time_s"]["detail"] > 0
    # 每度 MU 的上限 ＝ 最大劑量率 ÷ 最慢的機架（假設 0.5°/s）：一般 600 MU/min → 20、FFF 1400 → 46.7
    assert checks["mu_per_deg"]["limit"] == pytest.approx(20.0)
    fff = {c["check"]: c for c in vmat.checks(d, max_leaf_mm_per_deg=5.0, fluence_mode="FFF")}
    assert fff["mu_per_deg"]["limit"] == pytest.approx(46.7)
    worst = checks["mu_per_deg"]["detail"]
    slow = vmat.checks(d, max_leaf_mm_per_deg=5.0, fluence_mode="STANDARD",
                       limits={"gantry_deg_s": 6.0, "leaf_mm_s": 25.0, "dose_rate_mu_min": 60.0 * worst * 0.5 * 0.9})
    assert not next(c for c in slow if c["check"] == "mu_per_deg")["ok"], "劑量率不夠：機架要比最慢還慢"
    ds = build_rtplan(delivery=d, frame_of_reference_uid="1.2.3", study_uid="1.2.4", prescription=[])
    path = tmp_path / "arc.dcm"
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    path.write_bytes(buf.getvalue())
    back = pydicom.dcmread(path)
    assert back.BeamSequence[0].BeamType == "DYNAMIC"
    assert back.BeamSequence[0].ControlPointSequence[0].GantryRotationDirection == "CW"
    deliv, why = read_delivery(path)
    assert deliv is not None, why
    assert [round(c.gantry_deg, 3) for c in deliv.beams[0].control_points] == [181.0, 185.0, 189.0, 193.0, 197.0]
    assert deliv.beams[0].mu == pytest.approx(b.mu, rel=1e-5)


def test_sliding_window_reproduces_the_fluence_within_the_leaf_speed(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """每對葉片單向掃過：照到的通量 ＝ 理想通量（任意剖面、兩列長短不同）；葉片不超速；關著的列停在 jaw 後面；
    RTPLAN 是 DYNAMIC、讀得回來；step-and-shoot 還是 STATIC。"""
    from rtgaia_core.rtplan_export import build_rtplan
    from rtgaia_dosecalc.planning import sliding as sl

    xe = np.arange(-50.0, 51.0, 5.0)
    inten = np.zeros((4, 20))
    inten[1, 4:16] = np.random.default_rng(1).uniform(2, 20, 12)
    inten[2, 6:12] = [5, 10, 15, 10, 5, 2]
    bounds = np.array([-20.0, -10.0, 0.0, 10.0, 20.0])
    v = sl.mm_per_mu(25.0, "STANDARD")
    bs = sl.sweep_beam(inten, xe, bounds, v)
    assert bs is not None
    xc = 0.5 * (xe[:-1] + xe[1:])
    got = sl.delivered_fluence(bs, xc)
    inside = inten > 0
    assert np.abs(got - inten)[inside].max() < 0.1, "照到的通量 ＝ 理想通量（每格中心）"
    assert got[~inside].max() < 1.0, "通量 0 的地方只有關著走過去的縫漏一點"
    assert got[0].max() == 0 and got[3].max() == 0, "整列 0 → 關著停在 jaw 後面"
    # MU ＝ 最慢的那列：整個射野寬（第 4–15 格，60 mm）÷ 速度 ＋ 往上跳的總和（後葉停下來等）
    ups = [np.clip(np.diff(np.r_[0.0, inten[r, 4:16], 0.0]), 0, None).sum() for r in (1, 2)]
    assert bs.total_mu == pytest.approx(60.0 / v + max(ups))
    geom = BeamGeometry(name="SW", gantry_deg=30.0, collimator_deg=0.0, couch_deg=0.0, isocenter_lps=(0.0, 0.0, 0.0),
                        leaf_boundaries_mm=list(bounds))  # fmt: skip
    s = BeamletSet(beam=geom, rects=np.zeros((0, 4)), row=np.zeros(0, int), col=np.zeros(0, int), x_edges=xe)
    model = {"energy_mv": 6.0, "fluence_mode": "STANDARD", "mlc_devices": ["MLCX"]}
    d, _ = sl.to_delivery([s], [inten], model, fractions=1, v=v, dlg_half=0.8)
    (c,) = sl.checks(d, leaf_speed_mm_s=25.0, fluence_mode="STANDARD")[:1]
    assert c["ok"] and c["detail"] <= 25.0 * 1.02, "葉片不超速"
    b = d.beams[0]
    a0 = np.asarray(b.control_points[0].mlc_a)
    assert a0[0] < bs.jaw_x[0] and a0[3] < bs.jaw_x[0], "關著的列停在 X jaw 後面"
    ds = build_rtplan(delivery=d, frame_of_reference_uid="1.2.3.4", study_uid="1.2.3.5", prescription=[])
    assert ds.BeamSequence[0].BeamType == "DYNAMIC"
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    (tmp_path / "sw.dcm").write_bytes(buf.getvalue())
    back, why = read_delivery(tmp_path / "sw.dcm")
    assert back is not None, why
    assert back.beams[0].mu == pytest.approx(b.mu, rel=1e-5)
    assert back.beams[0].control_points[5].mlc_b == pytest.approx(b.control_points[5].mlc_b, abs=1e-3)
    sas_ds = build_rtplan(delivery=_delivery(), frame_of_reference_uid="1.2.3.4", study_uid="1.2.3.5", prescription=[])
    assert sas_ds.BeamSequence[0].BeamType == "STATIC", "step-and-shoot 出束時開口不動"


def test_dual_layer_sliding_window_reaches_5_mm() -> None:
    """雙層 MLC 的 sliding window：有效列（5 mm）的通量分解成下層 ＋ 上層的剖面（逐欄非負最小平方），平滑的通量幾乎
    分得剛好（下層 10 mm 取平均的話差 12%）；每個方向兩個射束（下層掃、上層掃），另一層開到外框不擋。"""
    from rtgaia_dosecalc.planning import dual
    from rtgaia_dosecalc.planning import sliding as sl
    from scipy.ndimage import gaussian_filter

    lay = dual.Layers([float(v) for v in range(-140, 141, 10)], [float(v) for v in range(-145, 146, 10)])
    inten = np.zeros((lay.rows, 12))
    inten[24:34, 2:10] = np.random.default_rng(0).uniform(5, 30, (10, 8))
    inten = gaussian_filter(inten, 1.0)
    lo, up = sl.decompose(inten, lay)
    assert lo.min() >= 0 and up.min() >= 0
    rec = lo[lay.of_lower] + np.where((lay.of_upper >= 0)[:, None], up[np.maximum(lay.of_upper, 0)], 0)
    assert np.abs(rec - inten).sum() / inten.sum() < 0.01
    xe = np.arange(-30.0, 31.0, 5.0)
    geom = BeamGeometry(name="G0", gantry_deg=0.0, collimator_deg=0.0, couch_deg=0.0, isocenter_lps=(0.0, 0.0, 0.0),
                        leaf_boundaries_mm=list(lay.effective))  # fmt: skip
    s = BeamletSet(beam=geom, rects=np.zeros((0, 4)), row=np.zeros(0, int), col=np.zeros(0, int), x_edges=xe)
    fixed = {"fixed_x": {"half_field_mm": 140.0}, "fixed_y": {"half_field_mm": 140.0}}
    model = {"energy_mv": 6.0, "fluence_mode": "FFF", "mlc_devices": ["MLCX1", "MLCX2"],
             "params": {"collimators": fixed}}  # fmt: skip
    d, _ = sl.to_delivery([s], [inten], model, fractions=1, v=3.75, dlg_half=0.05, layers=lay)
    assert [b.name for b in d.beams] == ["G0-L", "G0-U"]
    for b in d.beams:
        assert b.mlc_devices == ["MLCX1", "MLCX2"] and b.leaf2_boundaries_mm
        cp = b.control_points[len(b.control_points) // 2]
        assert len(cp.mlc_a) == lay.n_lower and len(cp.mlc2_a) == lay.n_upper
        assert cp.jaw_x == (-140.0, 140.0)


def test_conformal_leaves_follow_the_target_projection_and_fif_blocks_the_hot_side() -> None:
    """球形 target（半徑 30 mm）在 AP 方向：每一列開到投影 ＋ 邊距，最寬的列 ≈ ±(30 ＋ 7) mm；target 外面的列關著。
    熱區在右邊 → 子野的右葉片關到熱區左緣，左葉片不動；熱區在主野外面 → 沒有子野。"""
    from rtgaia_dosecalc.planning import beamlets as bl
    from rtgaia_dosecalc.planning import conformal

    bounds = list(np.arange(-100.0, 100.1, 5.0))
    beam = bl.BeamGeometry(name="AP", gantry_deg=0.0, collimator_deg=0.0, couch_deg=0.0, isocenter_lps=(0.0, 0.0, 0.0),
                           leaf_boundaries_mm=bounds)  # fmt: skip
    g = np.mgrid[-30:31:2, -30:31:2, -30:31:2].reshape(3, -1).T.astype(float)
    pts = g[np.linalg.norm(g, axis=1) <= 30.0]
    a, b = conformal.conformal_leaves(beam, pts, 7.0)
    rows = np.asarray(bounds)
    centre = (rows[:-1] + rows[1:]) / 2
    open_ = b - a > 0.5
    assert set(np.flatnonzero(open_)) == set(np.flatnonzero(np.abs(centre) < 30 + 7 + 2.5))
    mid = int(np.argmin(np.abs(centre - 2.5)))
    assert a[mid] == pytest.approx(-37.0, abs=1.5) and b[mid] == pytest.approx(37.0, abs=1.5)
    assert np.allclose(a[open_], -b[open_], atol=1.5), "對稱"
    hot = np.array([[x, 0.0, z] for x in (10.0, 14.0, 18.0) for z in (-5.0, 0.0, 5.0)])
    sub = conformal.block_hot(beam, a, b, hot)
    assert sub is not None
    a2, b2 = sub
    changed = np.flatnonzero((a2 != a) | (b2 != b))
    assert len(changed) and np.allclose(a2[changed], a[changed]), "熱區在右邊：只動右葉片"
    p = bl.project(beam, hot)
    assert np.all(b2[changed] <= p[:, 0].min() + 1e-6)
    assert conformal.block_hot(beam, a, b, np.array([[80.0, 0.0, 80.0]])) is None


def test_conformal_gap_between_separate_targets_is_reported() -> None:
    """兩個分開的靶區（中心 ±40 mm、各 ±10 mm）：同一列葉片在中間也打開 ≈ 80 − 20 − 2 × 邊距；單一靶區 0。"""
    from rtgaia_dosecalc.planning import beamlets as bl
    from rtgaia_dosecalc.planning import conformal

    beam = bl.BeamGeometry(name="AP", gantry_deg=0.0, collimator_deg=0.0, couch_deg=0.0, isocenter_lps=(0.0, 0.0, 0.0),
                           leaf_boundaries_mm=list(np.arange(-100.0, 100.1, 5.0)))  # fmt: skip
    g = np.mgrid[-10:11:2, -10:11:2, -10:11:2].reshape(3, -1).T.astype(float)
    assert conformal.opened_gap_mm(beam, g, 7.0) == 0.0
    gap = conformal.opened_gap_mm(beam, np.r_[g + [-40, 0, 0], g + [40, 0, 0]], 7.0)
    assert gap == pytest.approx(80 - 20 - 14, abs=1.0)
    assert gap >= conformal.GAP_NOTE_MM
