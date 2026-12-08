"""物理楔形板：RTPLAN 的 STANDARD／MOTORIZED 楔形讀寫（電動楔形每個控制點進出）、射束模型的配件、厚度輪廓的反推、
CCCS 的通量乘穿透率、GPU Monte Carlo 在水裡的楔形角（示範楔形板照 10 cm 深的等劑量線設計）。"""

from __future__ import annotations

import io
import math

import numpy as np
import pydicom
import pytest
from pydicom.dataset import Dataset
from rtgaia_dosecalc import beam_models, edw, wedge_filter
from rtgaia_dosecalc.delivery import Beam, ControlPoint, Delivery
from rtgaia_dosecalc.from_rtplan import read_delivery


def _item(kind: str, wid: str, angle: float = 30.0, orientation: float = 90.0) -> Dataset:
    w = Dataset()
    w.WedgeNumber = 1
    w.WedgeType = kind
    w.WedgeID = wid
    w.WedgeAngle = angle
    w.WedgeOrientation = orientation
    return w


def _beam(wedge: dict | None, wedge_in: list[bool | None] | None = None) -> Beam:
    shape = {"jaw_x": (-50.0, 50.0), "jaw_y": (-50.0, 50.0)}
    flags = wedge_in or [None, None]
    cps = [ControlPoint(100.0 * i / (len(flags) - 1), 0.0, 0.0, 0.0, **shape, wedge_in=f) for i, f in enumerate(flags)]
    return Beam(number=1, name="LT", energy_mv=6.0, fluence_mode="STANDARD", sad_mm=1000.0,
                isocenter_lps=(0.0, 0.0, 0.0), patient_position="HFS", mu=100.0, control_points=cps,
                wedge=wedge)  # fmt: skip


def test_parse_physical_wedges_and_match_the_model() -> None:
    got, why = edw.parse_wedge(_item("STANDARD", "w30r", 30.0, 270.0))
    assert why is None and got == {"type": "PHYSICAL", "wedge_id": "W30R", "angle_deg": 30.0, "orientation_deg": 270.0,
                                   "motorized": False}  # fmt: skip
    assert edw.parse_wedge(_item("MOTORIZED", "MW60", 60.0))[0]["motorized"] is True
    assert edw.parse_wedge(_item("SOFT", "X"))[0] is None
    model = beam_models.demo_6x()
    spec, why = wedge_filter.match(model, got)
    assert why is None and spec is not None and spec.wedge_id == "DEMO30", "ID 對不到 → 照角度"
    assert wedge_filter.match(model, {"wedge_id": "DEMO45", "angle_deg": 30.0})[0].angle_deg == 45.0, "ID 優先"
    assert wedge_filter.match(model, {"wedge_id": "W50", "angle_deg": 50.0})[0] is None
    assert wedge_filter.match(beam_models.demo_6xfff(), got)[0] is None, "FFF 沒有楔形板"
    _out, notes, problems = edw.expand_delivery(Delivery(beams=[_beam(got)], fractions=1), model)
    assert not problems and notes[0]["model_wedge_id"] == "DEMO30"
    assert edw.expand_delivery(Delivery(beams=[_beam({**got, "angle_deg": 50.0, "wedge_id": "X"})], fractions=1),
                               model)[2], "對不到的拒算"  # fmt: skip


def test_rtplan_round_trip_with_a_motorized_wedge(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """電動楔形：第一段楔形在外、第二段在裡（Elekta 的一個射束拆兩段）；寫出 → 讀回，每個控制點的進出一樣。"""
    from rtgaia_core.rtplan_export import build_rtplan

    wedge = {"type": "PHYSICAL", "wedge_id": "MW60", "angle_deg": 60.0, "orientation_deg": 0.0, "motorized": True}
    b = _beam(wedge, [False, True, None])
    b.control_points[1] = ControlPoint(60.0, 0.0, 0.0, 0.0, (-50.0, 50.0), (-50.0, 50.0), wedge_in=True)
    ds = build_rtplan(delivery=Delivery(beams=[b], fractions=1), frame_of_reference_uid="1.2.3", study_uid="1.2.4",
                      label="W", prescription=[], operator="dr")  # fmt: skip
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    bd = pydicom.dcmread(io.BytesIO(buf.getvalue())).BeamSequence[0]
    assert bd.NumberOfWedges == 1 and bd.WedgeSequence[0].WedgeType == "MOTORIZED"
    assert float(bd.WedgeSequence[0].WedgeOrientation) == 0.0
    positions = [cp.WedgePositionSequence[0].WedgePosition if "WedgePositionSequence" in cp else None
                 for cp in bd.ControlPointSequence]  # fmt: skip
    assert positions == ["OUT", "IN", None]
    path = tmp_path / "rp.dcm"
    path.write_bytes(buf.getvalue())
    deliv, why = read_delivery(path)
    assert deliv is not None, why
    back = deliv.beams[0]
    assert back.wedge == wedge
    assert [c.wedge_in for c in back.control_points] == [False, True, True]


def test_fit_thickness_recovers_the_profile_and_demo_wedges_follow_the_design() -> None:
    p = beam_models.demo_6x()["params"]
    e, w = p["spectrum_mev"], p["spectrum_weights"]
    t_true = np.array([0.0, 3.0, 10.0, 25.0, 50.0])
    ratio = wedge_filter.transmission("iron", t_true, e, w)
    assert np.all(np.diff(ratio) < 0)
    assert wedge_filter.fit_thickness(np.arange(5.0), ratio, e, w) == pytest.approx(t_true, abs=1e-3)
    assert wedge_filter.fit_thickness([0.0], [1.05], e, w)[0] == 0.0
    # 示範楔形板：空氣中的穿透 ∝ exp(−c_θ·s)，c₆₀ ＝ EDW 的擬合
    for doc in beam_models.demo_6x()["accessories"]["wedges"]:
        spec, why = wedge_filter.check_spec(doc)
        assert why is None and spec is not None
        s = np.array([-50.0, 50.0])
        tr = wedge_filter.transmission(spec.material, spec.thickness(s), e, w)
        c = edw.C_PER_CM[6.0] / 10 * math.tan(math.radians(spec.angle_deg)) / math.tan(math.radians(60.0))
        assert math.log(tr[0] / tr[1]) / 100.0 == pytest.approx(c, rel=1e-3)
    # 方向：0° 厚度往 −Y 增加，90° 往 +X
    assert wedge_filter.axis(0.0) == pytest.approx((0.0, -1.0))
    assert wedge_filter.axis(90.0) == pytest.approx((1.0, 0.0))


def test_cccs_fluence_is_multiplied_by_the_wedge_transmission() -> None:
    from rtgaia_dosecalc.cccs import fluence as fl

    model = beam_models.demo_6x()
    p = model["params"]
    p["extra_focal"] = {**p["extra_focal"], "fraction": 0.0}  # 機頭散射在粗網格上模糊過，比值就不是逐點的穿透率
    wedge = {"type": "PHYSICAL", "wedge_id": "DEMO60", "angle_deg": 60.0, "orientation_deg": 90.0, "motorized": False}
    kw = {"ref_mean": 1.0, "margin_mm": 20.0}
    open_ = fl.fluence_map(_beam(None), _beam(None).control_points[0], model, {}, **kw)
    wedged_beam = _beam(wedge)
    wedged = fl.fluence_map(wedged_beam, wedged_beam.control_points[0], model, {}, **kw)
    out_beam = _beam(wedge, [False, False])
    out = fl.fluence_map(out_beam, out_beam.control_points[0], model, {}, **kw)
    assert np.array_equal(out.values, open_.values), "楔形板退出 ＝ 開野"
    ny, nx = open_.values.shape
    xs = open_.x0 + np.arange(nx) * open_.d
    j = ny // 2
    spec = wedge_filter.match(model, wedge)[0]
    for x in (-30.0, 0.0, 30.0):
        i = int(np.argmin(np.abs(xs - x)))
        expect = wedge_filter.transmission("iron", spec.thickness(xs[i]), p["spectrum_mev"], p["spectrum_weights"])
        assert wedged.values[j, i] / open_.values[j, i] == pytest.approx(float(expect), rel=1e-3)
    assert wedged.values[j, int(np.argmin(np.abs(xs - 30)))] < wedged.values[j, int(np.argmin(np.abs(xs + 30)))]


def _gpu_ready() -> bool:
    try:
        from rtgaia_dosecalc import gpumc
        from rtgaia_dosecalc.engines import topas

        return bool(gpumc.status()["ready"] and topas.status()["ready"])
    except Exception:  # noqa: BLE001
        return False


@pytest.fixture(scope="module")
def tb(tmp_path_factory):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.engines import topas
    from rtgaia_dosecalc.gpumc import tables

    return tables.build(tmp_path_factory.mktemp("gpumc"), image=topas.IMAGE, g4data=topas.g4data())


def _water(tb, model: dict, wedge: dict | None, field_mm: float, histories: int):  # type: ignore[no-untyped-def]
    """水箱、SSD 100、方形射野：(深度, x, |z| ≤ 5 mm 平均的劑量 (深度, x)，x 方向 5 mm 平滑)。"""
    from rtgaia_dosecalc import water
    from rtgaia_dosecalc.gpumc import engine, tables, transport
    from scipy.ndimage import uniform_filter1d

    setup = water.Setup(field_mm, field_mm, 1000.0)
    grid = water.grid_for(setup, 1000.0)
    xs, ys, zs = grid.centers(0), grid.centers(1), grid.centers(2)
    iz = np.abs(zs) <= 5.0
    beam = water.setup_beam(model, setup)
    beam.wedge = wedge
    src, m_equiv = engine.beam_source(beam, model, histories)
    assert (src.wedge_states is not None) == (wedge is not None)
    mat = np.full(grid.shape, tables.WATER, dtype=np.uint8)
    rho = np.ones(grid.shape, dtype=np.float32)
    acc: list[np.ndarray] = []

    def on_batch(e_: np.ndarray) -> None:
        d = transport.dose_gy_per_history(e_, rho, grid.spacing) / m_equiv
        acc.append(d[iz].mean(axis=0))

    transport.simulate_beam(tb, mat, rho, grid.spacing, grid.corner, src, batches=4, seed=11, on_batch=on_batch)
    band = uniform_filter1d(np.mean(acc, axis=0), max(1, int(round(5.0 / grid.spacing[0]))), axis=1, mode="nearest")
    return ys, xs, band


@pytest.mark.skipif(not _gpu_ready(), reason="要 GPU 與 OpenTOPAS 映像（物理表）")
@pytest.mark.parametrize("angle", [30.0, 60.0])
def test_gpu_monte_carlo_wedge_angle_in_water(angle, tb) -> None:  # type: ignore[no-untyped-def]
    """示範楔形板、15 × 15、SSD 100、水：10 cm 深的等劑量線斜率 tan θ ＝ |∂ln D／∂x|（10 cm 深、|x| ≤ 40 mm 擬合）÷
    |∂ln D／∂z|（中心軸 8.5–11.5 cm 擬合）跟名目值差 ≤ 4.5°（2026-10-21：15.9、29.0、44.1、63.8°）；中心軸 10 cm
    深的楔形因子 ＝ 空氣中的穿透率 ± 6%（水裡的散射從較亮的那側補一些）。"""
    model = beam_models.demo_6x()
    p = model["params"]
    wedge = {"type": "PHYSICAL", "wedge_id": f"DEMO{int(angle)}", "angle_deg": angle, "orientation_deg": 90.0,
             "motorized": False}  # fmt: skip
    ys, xs, open_ = _water(tb, model, None, 150.0, 100_000_000)
    _ys, _xs, wedged = _water(tb, model, wedge, 150.0, 200_000_000)
    j10 = int(np.argmin(np.abs(ys - 100.0)))
    i0 = int(np.argmin(np.abs(xs)))
    near = np.abs(xs) <= 40.0
    gx = -np.polyfit(xs[near], np.log(wedged[j10, near]), 1)[0]
    deep = (ys > 85.0) & (ys < 115.0)
    gz = -np.polyfit(ys[deep], np.log(wedged[deep, i0]), 1)[0]
    measured = math.degrees(math.atan(gx / gz))
    assert abs(measured - angle) <= 4.5, (measured, angle)
    spec = wedge_filter.match(model, wedge)[0]
    air = float(wedge_filter.transmission(spec.material, spec.thickness(0.0), p["spectrum_mev"], p["spectrum_weights"]))
    factor = wedged[j10, i0] / open_[j10, i0]
    assert factor == pytest.approx(air, rel=0.06), (factor, air)


def _tecdoc_ready() -> bool:
    from rtgaia_dosecalc.benchmarks import tecdoc1540

    return tecdoc1540.available()


@pytest.mark.skipif(not (_gpu_ready() and _tecdoc_ready()), reason="要 GPU 與 TECDOC-1540 光碟")
def test_wedge_fitted_at_5_cm_reproduces_the_tecdoc_profiles_at_depth(tb) -> None:  # type: ignore[no-untyped-def]
    """TECDOC-1540（NCS，Elekta 6 MV 的 60° 電動楔形）、10 × 10、SSD 100。擬合：5 cm 深「有楔形 ÷ 沒有」的相對
    剖面（中心歸一）× 空氣中中心的穿透比 → 每一點的穿透率 → 厚度（鐵）；量到的比值已經含水裡的側向散射（直接當
    穿透率，MC 會再散一次）→ MC 算一次 5 cm 深，穿透率乘「量測 ÷ MC」再反推一次。1.6 cm 在建成區邊緣、對硬化
    敏感（2026-10-21 在那裡擬合，5 cm 的斜率差 5.4%），不拿來擬合。
    驗證（GPU MC，沒參與擬合的深度）：10、20 cm「有楔形 ÷ 沒有」的對數斜率（|x| ≤ 40 mm 擬合）≤ 4%；PDD 的硬化
    （20／10 cm，有楔形 ÷ 沒有）≤ 1.5%。
    射束模型是示範的 6 MV（不是 Elekta）：比的都是「有楔形 ÷ 沒有」，開放野的差大多抵掉。"""
    from rtgaia_dosecalc.benchmarks import tecdoc1540

    d = tecdoc1540.wedge_data(6)
    model = beam_models.demo_6x()
    p = model["params"]

    def relative(depth: float, xq: np.ndarray) -> np.ndarray:
        px, w, o = d["profiles"][depth]
        r = np.interp(xq, px, w / o)
        return r / np.interp(0.0, px, w / o)

    ax, ar = d["air"]
    s_nodes = np.arange(-45.0, 45.1, 5.0)  # 等中心平面；10 × 10 的射野裡
    at_fit = s_nodes * 1050.0 / 1000.0  # 等中心平面 → 5 cm 深的位置
    trans = float(np.interp(0.0, ax, ar)) * relative(50.0, at_fit)
    wedge = {"type": "PHYSICAL", "wedge_id": "MW60", "angle_deg": 60.0, "orientation_deg": 90.0, "motorized": True}

    def with_transmission(tr: np.ndarray) -> None:
        t_nodes = wedge_filter.fit_thickness(s_nodes, tr, p["spectrum_mev"], p["spectrum_weights"], "iron")
        model["accessories"] = {"wedges": [wedge_filter.WedgeSpec(
            wedge_id="MW60", angle_deg=60.0, material="iron", z_mm=200.0, s_mm=s_nodes, t_mm=t_nodes, motorized=True,
        ).to_doc()]}  # fmt: skip

    with_transmission(trans)
    ys, xs, open_ = _water(tb, model, None, 100.0, 100_000_000)
    _ys, _xs, wedged = _water(tb, model, wedge, 100.0, 100_000_000)
    i0 = int(np.argmin(np.abs(xs)))
    j_fit = int(np.argmin(np.abs(ys - 50.0)))
    r_fit = wedged[j_fit] / open_[j_fit]
    with_transmission(trans * relative(50.0, at_fit) / (np.interp(at_fit, xs, r_fit) / r_fit[i0]))
    _ys, _xs, wedged = _water(tb, model, wedge, 100.0, 100_000_000)
    near = np.abs(xs) <= 40.0
    xq = np.arange(-40.0, 40.1, 2.0)
    for depth in (100.0, 200.0):
        j = int(np.argmin(np.abs(ys - depth)))
        calc = -np.polyfit(xs[near], np.log(wedged[j, near] / open_[j, near]), 1)[0]
        meas = -np.polyfit(xq, np.log(relative(depth, xq)), 1)[0]
        assert calc == pytest.approx(meas, rel=0.04), (depth, calc, meas)

    def hardening(depths: np.ndarray, dose: np.ndarray) -> float:
        return float(np.interp(200.0, depths, dose) / np.interp(100.0, depths, dose))

    calc_h = hardening(ys, wedged[:, i0]) / hardening(ys, open_[:, i0])
    meas_h = hardening(*d["pdd_wedge"]) / hardening(*d["pdd_open"])
    assert calc_h == pytest.approx(meas_h, rel=0.015), (calc_h, meas_h)
