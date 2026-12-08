"""IMPT（質子 PBS 的逆向計畫，研究用）。

* 不用 GPU：能量 ↔ R80、誤差情境的數目、spot 擺放的幾何（水箱、假的布拉格峰寬）、RT Ion Plan 寫出再讀回
  （`read_ion_plan`、計畫檢查、BEV 用的 spot map）。
* 要 GPU（CuPy）：穩健最佳化的目標函數梯度（有限差分）、最小 MU 的規則、解析鉛筆束跟質子 Monte Carlo 在水裡比、
  合成病例上整個 IMPT 工作（spot → 穩健最佳化 → Monte Carlo → 存成 RT Ion Plan → 讀回檢查）。
  物理表共用 `$TMPDIR/rtgaia-proton-cache`（第一次產生約 7 分鐘）；鉛筆束的核也存在那裡。
"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc.planning import robust as rb
from rtgaia_dosecalc.proton import beam_model as pbm
from rtgaia_dosecalc.proton import pencil, spots
from rtgaia_dosecalc.proton.machine import demo_machine
from rtgaia_geom import Grid

needs_gpu = pytest.mark.skipif(not gpumc.status()["ready"], reason="沒有 GPU")


@pytest.fixture(scope="module")
def model() -> pbm.ProtonBeamModel:
    entry, why = pbm.model_for()
    assert entry is not None, why
    return pbm.ProtonBeamModel.from_json(json.dumps(entry["params"]))


def _proton_cache(root: Path) -> Path:
    """`root/proton` 指到共用的物理表快取（`plan_dose.run` 與規劃工作找 `<工作目錄的上上層>/proton`）。"""
    shared = Path(tempfile.gettempdir()) / "rtgaia-proton-cache"
    shared.mkdir(parents=True, exist_ok=True)
    link = root / "proton"
    root.mkdir(parents=True, exist_ok=True)
    if not link.exists():
        link.symlink_to(shared, target_is_directory=True)
    return link


# ── 不用 GPU ──────────────────────────────────────────────────────────────────


def test_r80_and_energy_lookup(model) -> None:  # type: ignore[no-untyped-def]
    es = np.arange(70.0, 221.0, 7.5)
    r = [pencil.r80_mm(model, e) for e in es]
    assert all(b > a for a, b in zip(r, r[1:], strict=False)), "R80 隨能量單調增加"
    assert 38 < pencil.r80_mm(model, 70.0) < 42 and 255 < pencil.r80_mm(model, 220.0) < 310, "水中射程的量級"
    for e in (72.3, 100.0, 133.3, 187.0):
        assert pencil.energy_for_r80(model, pencil.r80_mm(model, e), 70.0, 220.0) == pytest.approx(e, abs=0.01)
    assert pencil.energy_for_r80(model, 5.0, 70.0, 220.0) == 70.0, "比最低能量還淺：夾在最低能量"
    assert pencil.energy_for_r80(model, 900.0, 70.0, 220.0) == 220.0


def test_scenario_sets() -> None:
    axes = rb.scenario_set(3.0, 3.5)
    assert len(axes) == 8 and len({k for k, _s, _r in axes}) == 8, "六個方向 ＋ 兩個射程（不含標稱）"
    assert sum(1 for _k, s, r in axes if s is None and r) == 2
    assert all(s is None or sorted(abs(v) for v in s) == [0, 0, 3.0] for _k, s, _r in axes)
    combined = rb.scenario_set(3.0, 3.5, combined=True)
    assert len(combined) == 20 and all(not (s is None and r == 0) for _k, s, r in combined), "7 × 3 − 標稱"
    assert len(rb.scenario_set(0.0, 3.5)) == 2 and len(rb.scenario_set(3.0, 0.0)) == 6
    assert rb.scenario_set(0.0, 0.0) == [] and rb.scenario_set(0.0, 0.0, combined=True) == []


def _water_box(half_mm: float, n: int = 100, sp: float = 2.0) -> tuple[Grid, np.ndarray, np.ndarray, np.ndarray]:
    """水箱（±`half_mm`，外面空氣）：(網格, SPR, 密度, 體素中心的 LPS)。"""
    o = -0.5 * (n - 1) * sp
    grid = Grid(size=(n, n, n), spacing=(sp, sp, sp), origin=(o, o, o), direction=(1, 0, 0, 0, 1, 0, 0, 0, 1),
                frame_of_reference_uid="1.2.3")  # fmt: skip
    k, j, i = np.meshgrid(np.arange(n), np.arange(n), np.arange(n), indexing="ij")
    w = grid.index_to_world(np.stack([i, j, k], -1).reshape(-1, 3).astype(float)).reshape(n, n, n, 3)
    water = np.all(np.abs(w) <= half_mm, axis=-1)
    spr = np.where(water, 1.0, pencil.SPR_AIR).astype(np.float32)
    rho = np.where(water, 1.0, 0.0012).astype(np.float32)
    return grid, spr, rho, w


def _cube_points(w: np.ndarray, center: tuple[float, float, float], half: float) -> np.ndarray:
    sel = np.all(np.abs(w - np.asarray(center)) <= half, axis=-1)
    return w[sel]


def test_spot_placement_in_water(model, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """前面打進水箱（機架 0°：往 +y 走），target 是 40 mm 的方塊在水面下 60–100 mm：spot 的方格、層的 R80 涵蓋
    target 的水等效深度 ＋ 射程誤差 ＋ 邊距，不需要 range shifter；target 很淺就加 range shifter。"""
    monkeypatch.setattr(spots, "peak_width_mm", lambda _k, _e: 6.0)  # 假的布拉格峰寬（不用 GPU 算核）
    machine = demo_machine()
    grid, spr, rho, w = _water_box(80.0)
    geom = pencil.BeamGeometry(0.0, 0.0, 0.0, "HFS", (0.0, 0.0, 0.0), machine.virtual_sad_mm)
    target = _cube_points(w, (0.0, 0.0, 0.0), 20.0)
    fan = pencil.fan_grid(geom, spr, rho, grid, (60.0, 60.0), dxy=2.0)
    pb = spots.place(model, machine, None, geom, fan, target, spacing_mm=5.0, lateral_margin_mm=5.0,  # type: ignore[arg-type]
                     distal_margin_mm=3.0, proximal_margin_mm=3.0, range_pct=3.5)  # fmt: skip
    assert pb.range_shifter is None and pb.layers and pb.n_spots == pb.info["spots"]
    lo, hi = pb.info["target_wepl_mm"]
    assert lo == pytest.approx(60.0, abs=2.0) and hi == pytest.approx(100.0, abs=2.0), "target 的水等效深度"
    r80 = sorted(pencil.r80_mm(model, lay.nominal_mev) for lay in pb.layers)
    assert r80[-1] == pytest.approx(hi * 1.035 + 3.0, abs=0.5), "最深的層 ＝ 遠端 ×（1 ＋ 射程誤差）＋ 遠端邊距"
    assert r80[0] <= lo * 0.965 - 3.0 + 3.0 + 0.5, "最淺的層涵蓋近端（半個層距內）"
    assert np.allclose(np.diff(r80), 6.0, atol=0.2), "層距 ＝ 布拉格峰寬"
    xy = np.concatenate([lay.xy for lay in pb.layers])
    assert np.allclose(np.round(xy / 5.0) * 5.0, xy, atol=1e-6), "等中心平面上 5 mm 的方格（target 投影在原點）"
    # 發散：等中心平面上的投影比 target 小一點；側向邊距 5 mm（＋ 半個間距）
    assert np.abs(xy).max() <= 20.0 + 5.0 + 2.5 + 1e-6 and np.abs(xy).max() >= 20.0
    assert 100.0 <= pb.snout_mm <= 500.0 and pb.snout_mm >= 80.0 + spots.SNOUT_CLEARANCE_MM - 1.0
    # 淺的 target（水面下 2–22 mm）：最低能量（70 MeV，R80 ≈ 40 mm）打太深 → 整個射束加 range shifter
    grid2, spr2, rho2, w2 = _water_box(30.0, n=60)
    target2 = _cube_points(w2, (0.0, -18.0, 0.0), 10.0)
    fan2 = pencil.fan_grid(geom, spr2, rho2, grid2, (40.0, 40.0), dxy=2.0)
    pb2 = spots.place(model, machine, None, geom, fan2, target2, range_pct=3.5)  # type: ignore[arg-type]
    assert pb2.range_shifter is not None and pb2.range_shifter["id"] in {r.id for r in machine.range_shifters}
    assert all(lay.rs_wet_mm == pb2.range_shifter["wet_mm"] for lay in pb2.layers)
    assert min(lay.nominal_mev for lay in pb2.layers) >= machine.energy_min_mev - 1e-6


def _fake_beams(model, machine):  # type: ignore[no-untyped-def]
    """兩個射束、各兩層（第二個射束整個加 range shifter），不用 GPU。"""
    xy = np.array([[x, y] for x in (-5.0, 0.0, 5.0) for y in (-5.0, 0.0, 5.0)])
    out = []
    for g, rs in ((90.0, None), (270.0, {"id": "RS57", "wet_mm": 57.0, "isocenter_distance_mm": 150.0})):
        geom = pencil.BeamGeometry(g, 0.0, 0.0, "HFS", (1.0, 2.0, 3.0), machine.virtual_sad_mm)
        wet = rs["wet_mm"] if rs else 0.0
        layers = [pencil.SpotLayer(e, xy.copy(), wet, 150.0 if rs else 0.0, rs["id"] if rs else "")
                  for e in (120.0, 112.5)]  # fmt: skip
        out.append(spots.PlacedBeam(geom=geom, layers=layers, snout_mm=150.0, range_shifter=rs))
    return out


def test_rt_ion_plan_round_trip(model, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """最佳化的 spot 權重 → `IonDelivery` → RT Ion Plan → `read_ion_plan` 讀回一樣的 spot、能量、MU；計畫檢查沒有
    不過的項目（剛好等於最小 MU 的 spot 存成 float32 也算過）；BEV 的讀取拿得到 spot map。"""
    import pydicom
    from rtgaia_core.loaders.rtplan import read_beam_control_points, read_plan_beams
    from rtgaia_core.rt_ion_plan_export import build_rt_ion_plan
    from rtgaia_dosecalc.planning.impt import make_delivery
    from rtgaia_dosecalc.proton import plan_check
    from rtgaia_dosecalc.proton.ion_plan import read_ion_plan

    machine = demo_machine()
    placed = _fake_beams(model, machine)
    n = sum(pb.n_spots for pb in placed)
    rng = np.random.default_rng(3)
    x = rng.uniform(machine.min_spot_mu, 3.0, n)
    x[::4] = 0.0  # 拿掉的 spot
    x[1] = machine.min_spot_mu  # 剛好最小值
    x[9:18] = 0.0  # 第一個射束的第二層全部拿掉 → 這一層不寫
    d = make_delivery(placed, x, fractions=2, machine=machine, model=model, names=["LAT_L", "LAT_R"], label="RTG-IMPT",
                      rx=[60.0])  # fmt: skip
    assert [len(b.layers) for b in d.beams] == [1, 2]
    assert d.beams[1].layers[0].range_shifter["wet_mm"] == 57.0  # type: ignore[index]
    ds = build_rt_ion_plan(delivery=d, frame_of_reference_uid="1.2.3.4", study_uid="1.2.3.5",
                           prescription=[{"name": "PTV", "dose_gy": 60.0}],
                           structure_set_sop_uid="1.2.3.6")  # fmt: skip
    path = tmp_path / "rp.dcm"
    ds.save_as(path, enforce_file_format=True)
    back = pydicom.dcmread(path)
    assert back.SOPClassUID == "1.2.840.10008.5.1.4.1.1.481.8" and back.ApprovalStatus == "UNAPPROVED"
    r, problems = read_ion_plan(path)
    assert problems == [] and r is not None and r.fractions == 2 and r.prescription_gy == [60.0]
    assert r.conventions["weights"] == "absolute" and r.conventions["units"] == ["MU"]
    for a, b in zip(d.beams, r.beams, strict=True):
        assert (b.gantry_deg, b.virtual_sad_mm, b.isocenter_lps) == (a.gantry_deg, a.virtual_sad_mm, a.isocenter_lps)
        assert b.total_meterset == pytest.approx(a.total_meterset, rel=1e-5)
        for la, lb in zip(a.layers, b.layers, strict=True):
            assert lb.nominal_mev == pytest.approx(la.nominal_mev) and lb.positions_mm == la.positions_mm
            assert np.allclose(lb.meterset, la.meterset, rtol=1e-6)
            assert (lb.range_shifter or {}).get("wet_mm") == (la.range_shifter or {}).get("wet_mm")
    rep = plan_check.check_plan(path)
    assert rep["summary"]["fail"] == 0, [c["detail"] for c in rep["checks"] if c["status"] == "fail"]
    beams = read_plan_beams(path)["beams"]
    assert len(beams) == 2
    cps = read_beam_control_points(path, 2)["control_points"]
    spot_maps = [c["spots"] for c in cps if c.get("spots")]
    assert len(spot_maps) == 2 and sum(len(s["xy"]) for s in spot_maps) == d.beams[1].spot_count, "BEV 的 spot map"
    # NP（質子數）的計畫照原單位寫、讀回一樣（不會被標成 MU）
    from dataclasses import replace

    per = [model.interpolate(lay.nominal_mev).protons_per_mu for lay in d.beams[0].layers]
    np_beam = replace(d.beams[0], unit="NP", layers=[replace(lay, meterset=[m * f for m in lay.meterset])
                                                     for lay, f in zip(d.beams[0].layers, per, strict=True)])
    np_beam = replace(np_beam, beam_meterset=np_beam.total_meterset, final_weight=np_beam.total_meterset)
    ds = build_rt_ion_plan(delivery=replace(d, beams=[np_beam]), frame_of_reference_uid="1.2.3.4",
                           study_uid="1.2.3.5", prescription=[{"name": "PTV", "dose_gy": 60.0}])  # fmt: skip
    ds.save_as(tmp_path / "rp-np.dcm", enforce_file_format=True)
    r2, problems = read_ion_plan(tmp_path / "rp-np.dcm")
    assert problems == [] and r2 is not None and r2.beams[0].unit == "NP"
    assert r2.beams[0].total_meterset == pytest.approx(np_beam.total_meterset, rel=1e-5)


# ── 要 GPU ────────────────────────────────────────────────────────────────────


def _robust_toy(mode: str):  # type: ignore[no-untyped-def]
    """10 個體素（0–5 target、6–9 OAR）、6 個 spot；兩個誤差情境（只有 target 與 OAR 的列）。"""
    import cupy as cp
    import cupyx.scipy.sparse as cps
    from rtgaia_dosecalc.planning import fmo
    from rtgaia_dosecalc.planning import goals as gl
    from rtgaia_dosecalc.planning import objectives as ob
    from rtgaia_dosecalc.planning.spmv import DetCSR

    rng = np.random.default_rng(7)
    A0 = rng.uniform(0.2, 1.0, (10, 6)).astype(np.float32)
    A0[6:] *= 0.3
    mats = [A0 * rng.uniform(0.85, 1.15, A0.shape).astype(np.float32) for _ in range(2)]

    def csr(a: np.ndarray) -> DetCSR:
        return DetCSR(cps.csr_matrix(cp.asarray(a)))

    def goal(**kw):  # type: ignore[no-untyped-def]
        g, why = gl.check_goal({"unit": "Gy", "params": {}, **kw})
        assert g is not None, why
        return g

    goals = [goal(goal_id="t", structure="PTV", structure_id="t", metric="min", op=">=", value=10, role="objective",
                  priority=1),
             goal(goal_id="o", structure="OAR", structure_id="o", metric="max", op="<=", value=2.5, role="objective",
                  params={"near_max_cc": 0}, priority=1)]  # fmt: skip
    rows = {"t": cp.arange(0, 6, dtype=cp.int32), "o": cp.arange(6, 10, dtype=cp.int32)}
    terms = [t for g in goals for t in ob.terms_for(g, rows[g.structure_id], 1, 1.0)]
    scen = [rb.Scenario(f"s{i}", None, 0.0, csr(m)) for i, m in enumerate(mats)]
    robust = rb.Robust(rows=cp.arange(10, dtype=cp.int32), scenarios=scen, mode=mode)
    P = fmo.Problem(A=csr(A0), terms=terms, goals=goals, rows=rows, voxel_cc=1.0, robust=robust)
    return P, terms, robust


@needs_gpu
@pytest.mark.parametrize("mode", ["vwwc", "minimax"])
def test_robust_objective_gradient(mode: str) -> None:
    """穩健的目標函數（逐體素最差／整體最差的 p-範數）的梯度跟有限差分一致；最差的評估不比標稱好。"""
    import cupy as cp
    from rtgaia_dosecalc.planning import fmo

    P, terms, robust = _robust_toy(mode)
    x = np.array([4.0, 2.0, 3.0, 5.0, 1.0, 2.5])
    v0, g = robust.value_grad(P, terms, cp.asarray(x, dtype=cp.float32))
    g = cp.asnumpy(g)
    assert v0 > 0
    for i in range(len(x)):
        h = 1e-2 * x[i]
        xp, xm = x.copy(), x.copy()
        xp[i] += h
        xm[i] -= h
        vp, _ = robust.value_grad(P, terms, cp.asarray(xp, dtype=cp.float32))
        vm, _ = robust.value_grad(P, terms, cp.asarray(xm, dtype=cp.float32))
        fd = (vp - vm) / (2 * h)
        assert g[i] == pytest.approx(fd, rel=0.03, abs=1e-3 * abs(v0)), f"spot {i}: {g[i]} vs {fd}"
    worst = {r["goal_id"]: r["value"] for r in robust.evaluate(P, cp.asarray(x, dtype=cp.float32))}
    nominal = {r["goal_id"]: r["value"] for r in fmo.evaluate(P, fmo.dose_of(P, cp.asarray(x, dtype=cp.float32)))}
    assert worst["t"] <= nominal["t"] + 1e-5 and worst["o"] >= nominal["o"] - 1e-5


@needs_gpu
def test_minimum_spot_mu_rule() -> None:
    """最佳化後：每個 spot 不是 0 就在 [最小, 最大] MU；低於最小值一半的拿掉、其他拉到最小值再最佳化。"""
    import cupy as cp
    from rtgaia_dosecalc.planning import fmo
    from rtgaia_dosecalc.planning.impt import enforce_min_mu

    P, _terms, _robust = _robust_toy("vwwc")
    P.robust = None
    P.upper = np.full(6, 50.0)
    x0 = np.array([0.0, 0.3, 0.8, 2.0, 5.0, 0.05])  # 最小 1 MU：0.3、0.05 拿掉，0.8 拉到 1
    x, doc = enforce_min_mu(P, x0, 1.0, 50.0)
    on = x > 0
    assert doc["dropped"] >= 2 and doc["raised"] >= 1 and doc["min_mu"] == 1.0
    assert x[1] == 0.0 and x[5] == 0.0 and P.upper[1] == 0.0 and P.lower[2] == 1.0  # type: ignore[index]
    min_mu = 1.0
    d0 = fmo.dose_of(P, cp.asarray(x, dtype=cp.float32))
    assert float(d0[:6].min()) > 0, "拿掉 spot 之後再最佳化"
    assert (x[on] >= min_mu * (1 - 1e-9)).all() and (x <= 50.0).all() and on.any()
    assert P.lower is not None and P.upper is not None and ((P.upper == 0) | (P.lower <= P.upper)).all()


@needs_gpu
def test_energy_layer_reduction() -> None:
    """MU 很少的能量層整層拿掉（上限 0）再最佳化；其他層留著。"""
    from rtgaia_dosecalc.planning.impt import reduce_layers

    P, _terms, _robust = _robust_toy("vwwc")
    P.robust = None
    layers = [[slice(0, 2), slice(2, 4), slice(4, 6)]]
    x, doc = reduce_layers(P, np.array([5.0, 5.0, 5.0, 5.0, 0.1, 0.1]), layers)
    assert doc["layers_before"] == [3] and doc["removed"][0] >= 1 and doc["layers_after"][0] <= 2
    assert (x[4:6] == 0).all() and (P.upper[4:6] == 0).all()  # type: ignore[index]
    assert x[:4].sum() > 0


def test_final_monte_carlo_histories_rule() -> None:
    """最後一次 MC 的歷史數：σ ∝ 1／√N 換算到目標（× 安全係數、進位到 10 萬、夾在 [修正用的, 上限]）；target 的
    不確定度 ＝ 劑量高於一半最高的 target 體素的相對不確定度中位數。"""
    from rtgaia_dosecalc.planning import impt

    n = impt.final_histories(2_000_000, 0.02, 0.01, 1_000_000, 40_000_000)
    assert n == int(np.ceil(2_000_000 * 4 * impt.MC_HISTORY_SAFETY / 100_000) * 100_000)
    assert impt.final_histories(2_000_000, 0.008, 0.01, 1_000_000, 40_000_000) == 2_000_000, "已經夠了就不加"
    assert impt.final_histories(2_000_000, 0.10, 0.01, 1_000_000, 40_000_000) == 40_000_000, "上限"
    assert impt.final_histories(2_000_000, None, 0.01, 4_000_000, 40_000_000) == 4_000_000
    dose = np.array([0.0, 10.0, 60.0, 61.0, 59.0, 20.0])
    unc = np.array([np.nan, 0.05, 0.01, 0.02, 0.03, 0.04])
    voi = np.arange(6)
    assert impt.target_uncertainty(dose, unc, voi, np.array([1, 2, 3, 4, 5])) == pytest.approx(0.02)
    assert impt.target_uncertainty(dose, None, voi, np.array([2])) is None


def _water_mc_vs_pb(tmp: Path, model, energy: float, gantry: float, rs_wet: float, half: float):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.ct_calibration import builtin_calibration, convert
    from rtgaia_dosecalc.delivery import Delivery
    from rtgaia_dosecalc.package import CalcInput
    from rtgaia_dosecalc.proton import gpu, plan_dose
    from rtgaia_dosecalc.proton.ion_plan import EnergyLayer, IonBeam, IonDelivery
    from rtgaia_dosecalc.proton.patient import patient_media

    cache = _proton_cache(tmp)
    n, sp = 90, 2.0
    grid, _spr, _rho, w = _water_box(80.0, n=n, sp=sp)
    hu = np.where(np.all(np.abs(w) <= 80.0, axis=-1), 0.0, -1000.0).astype(np.float32)
    xy = np.array([[x, y] for x in np.arange(-half, half + 1, 6.0) for y in np.arange(-half, half + 1, 6.0)])
    rs = {"id": "RS30", "wet_mm": rs_wet, "isocenter_distance_mm": 250.0, "setting": "IN"} if rs_wet else None
    lay = EnergyLayer(energy, xy.tolist(), [1.0] * len(xy), range_shifter=rs)
    beam = IonBeam(1, "B1", "PROTON", "", "MU", float(len(xy)), float(len(xy)), (2000.0, 1800.0), (0.0, 0.0, 0.0),
                   "HFS", gantry, 0.0, 0.0, [lay])  # fmt: skip
    entry, _ = pbm.model_for()
    cal = builtin_calibration()
    inp = CalcInput(engine="proton", delivery=Delivery([], 1), ct_hu=hu, ct_grid=grid, dose_grid=grid, calibration=cal,
                    beam_model=entry, options={"ion_delivery": IonDelivery([beam], 1).to_wire(),
                                               "histories": 1_000_000})  # fmt: skip
    work = tmp / "job" / "out"
    work.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    mc = np.nan_to_num(plan_dose.run(inp, work, lambda *_a: None).dose_gy)
    t_mc = time.time() - t0
    prep = gpu.prepare(patient_media(), cache)
    kern = pencil.Kernels(model, cache, prep)
    t0 = time.time()
    conv = convert(cal, hu)
    spr = pencil.spr_volume(prep, conv.density, conv.material)
    geom = pencil.BeamGeometry(gantry, 0.0, 0.0, "HFS", (0.0, 0.0, 0.0), (2000.0, 1800.0))
    fan = pencil.fan_grid(geom, spr, conv.density.astype(np.float32), grid, (60.0, 60.0), dxy=2.0)
    sl = pencil.SpotLayer(energy, xy, rs_wet, 250.0 if rs_wet else 0.0)
    _ip, rows, vals = pencil.beam_dij(model, kern, geom, [sl], fan, w.reshape(-1, 3),
                                      gy_scale=pencil.gy_per_proton_scale(1, plan_dose.RBE))  # fmt: skip
    pb = np.bincount(rows, weights=vals, minlength=w[..., 0].size).reshape(mc.shape)
    return mc, pb, t_mc, time.time() - t0


def _r80_along(d: np.ndarray, sp: float, reverse: bool) -> float:
    """深度劑量的 R80（mm，從網格的起點；`reverse`：射束往索引變小的方向走）。"""
    d = d[::-1] if reverse else d
    p = int(np.argmax(d))
    k = p + int(np.flatnonzero(d[p:] < 0.8 * d[p])[0])
    return (k - 1 + (d[k - 1] - 0.8 * d[p]) / (d[k - 1] - d[k])) * sp


@needs_gpu
@pytest.mark.parametrize(("energy", "gantry", "rs_wet", "half"), [(140.0, 0.0, 0.0, 30.0), (100.0, 90.0, 30.0, 18.0)])
def test_pencil_beam_matches_monte_carlo_in_water(model, tmp_path: Path, energy, gantry, rs_wet, half) -> None:  # type: ignore[no-untyped-def]
    """解析鉛筆束（最佳化用）跟質子 Monte Carlo（最後的劑量）在水箱裡：> 50 % 的區域劑量比的中位數在 ±5 % 內、
    照野中央 ±5 mm 平均的深度劑量 R80 差 < 0.5 mm（有 range shifter 也一樣：MC 的板子厚度跟鉛筆束用同一個表換）。"""
    mc, pb, t_mc, t_pb = _water_mc_vs_pb(tmp_path, model, energy, gantry, rs_wet, half)
    hi = mc > 0.5 * mc.max()
    ratio = float(np.median(pb[hi] / mc[hi]))
    assert 0.95 < ratio < 1.05, f"PB/MC 中位數 {ratio:.3f}"
    c, r = mc.shape[0] // 2, 3
    rev = gantry != 0.0  # 機架 0°：從前面打（+y）；90°：從病人左側（+x）往 −x 走

    def depth(a: np.ndarray) -> np.ndarray:
        if rev:
            return a[c - r : c + r, c - r : c + r, :].mean(axis=(0, 1))
        return a[c - r : c + r, :, c - r : c + r].mean(axis=(0, 2))

    dm, dp = depth(mc), depth(pb)
    dr = _r80_along(dp, 2.0, rev) - _r80_along(dm, 2.0, rev)
    assert abs(dr) < 0.5, f"R80 差 {dr:.2f} mm"
    assert t_pb < 60.0, f"鉛筆束 {t_pb:.1f} s（MC {t_mc:.0f} s）"


@needs_gpu
def test_impt_job_end_to_end(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """合成病例（水箱裡的 PTV_60，兩個側野）：穩健的 IMPT（擺位 ±3 mm、射程 ±3.5 %）→ Monte Carlo 的劑量讓 PTV 的
    D95 接近處方、每個 spot 的 MU 在機器範圍內、計畫檢查沒有不過；存入資料庫（RT Ion Plan ＋ EFFECTIVE 的 RTDOSE）
    讀得回來、BEV 有 spot map；載入的劑量是 Gy(RBE)。"""
    import io

    import pydicom
    from rtgaia_core.loaders.rtplan import read_beam_control_points
    from rtgaia_dosecalc.proton import plan_check
    from rtgaia_dosecalc.proton.ion_plan import read_ion_plan
    from rtgaia_testbe import Session
    from rtgaia_testbe.fixtures import synth_plan

    data = tmp_path / "data"
    _proton_cache(data / "dosecalc")
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(data))
    case = synth_plan.build(tmp_path / "case", ion=True)
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["ion_plan_series_instance_uid"]],
           "structure_set_uids": [e["rtstruct_series_instance_uid"]]}  # fmt: skip
    machine = demo_machine()
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        sid = {x["name"]: x["structure_id"] for x in s._get(f"{base}/context")["structures"]}
        gs = {"fractions": 2, "prescription": [{"structure_id": sid["PTV_60"], "name": "PTV_60", "dose_gy": 60.0}],
              "goals": [
                  {"structure": "PTV_60", "structure_id": sid["PTV_60"], "metric": "dose_at_volume", "op": ">=",
                   "value": 57, "params": {"volume": 95}, "role": "objective", "priority": 1},
                  {"structure": "PTV_60", "structure_id": sid["PTV_60"], "metric": "max", "op": "<=", "value": 64.2,
                   "role": "objective", "priority": 2},
                  {"structure": "BODY", "structure_id": sid["BODY"], "metric": "max", "op": "<=", "value": 66,
                   "role": "constraint"}]}  # fmt: skip
        scenario = {"technique": "impt", "plan_sop_uid": e["ion_plan_sop_instance_uid"],
                    "options": {"calc_spacing_mm": 3, "mc_histories": 1_000_000, "compare_nominal": False}}  # fmt: skip
        job = s._post(f"{base}/jobs", {"name": "impt", "goalset": gs, "scenario": scenario})
        assert job["summary"]["technique"] == "impt" and len(job["summary"]["beams"]) == 2, "射束照質子計畫"
        deadline = time.time() + 1800
        while True:
            row = next(j for j in s._get(f"{base}/jobs")["jobs"] if j["job_id"] == job["job_id"])
            if row["status"] in ("done", "failed") or time.time() > deadline:
                break
            time.sleep(2)
        assert row["status"] == "done", row.get("error")
        res = row["planning"]
        assert res["spots"]["scenarios"] == [k for k, _s, _r in rb.scenario_set(3.0, 3.5)]
        (c,) = res["candidates"]
        assert c["kind"] == "impt" and c["deliverable"] and c["impt"]["robust"] and c["label"] in ("穩健", "Robust")
        gids = {g["metric"]: g["goal_id"] for g in row["goalset"]["goals"]}
        d95 = next(r["value"] for r in c["evaluation"] if r["goal_id"] == gids["dose_at_volume"])
        assert 55.0 < d95 < 62.0, f"PTV D95 {d95:.1f} Gy(RBE)"
        lo, hi = c["impt"]["spot_mu"]
        assert lo >= machine.min_spot_mu * (1 - 1e-6) and hi <= machine.max_spot_mu
        assert c["impt"]["plan_check"]["fails"] == [] and 0.9 < c["impt"]["mc_vs_pencil"]["median"] < 1.1
        # 最後一次 MC：修正用 1M，最後一次照量到的不確定度加到 target 裡 ≈ 1 %（不確定度是逐批換到劑量網格上算的）
        mf = c["impt"]["mc_final"]
        assert mf["goal_pct"] == 1.0 and mf["correction_histories"] == 1_000_000 and len(mf["runs"]) >= 2
        assert mf["histories"] > 1_000_000 and c["impt"]["mc_histories"] == mf["histories"]
        assert mf["capped"] or mf["uncertainty_pct"] <= 1.0 * 1.15, mf
        rob = c["robustness"]
        assert rob["n_scenarios"] == 8 and rob["range_pct"] == 3.5 and 0.0 <= rob["pass_rate"] <= 1.0
        # 存入資料庫：RT Ion Plan ＋ RTDOSE（EFFECTIVE）→ 讀回、計畫檢查、BEV 的 spot map
        saved = s._post(f"{base}/jobs/{job['job_id']}/candidates/c1/save", {"purpose": "library"})
        assert saved.get("dose_job_id"), "計畫的劑量一起存"
        for key in ("job_id", "dose_job_id"):
            while (j := s._get(f"/api/v1/jobs/{saved[key]}"))["status"] not in ("done", "failed"):
                time.sleep(0.2)
            assert j["status"] == "done", j.get("error")
        path = tmp_path / "rp_impt.dcm"
        path.write_bytes(s._client.get(f"/api/v1/jobs/{saved['job_id']}/download", headers=s._headers).content)
        dose_ds = pydicom.dcmread(io.BytesIO(s._client.get(f"/api/v1/jobs/{saved['dose_job_id']}/download",
                                                           headers=s._headers).content))  # fmt: skip
        plan_ds = pydicom.dcmread(path)
        assert plan_ds.SOPClassUID == "1.2.840.10008.5.1.4.1.1.481.8" and plan_ds.ApprovalStatus == "UNAPPROVED"
        assert dose_ds.DoseType == "EFFECTIVE" and dose_ds.DoseSummationType == "PLAN"
        assert dose_ds.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID == plan_ds.SOPInstanceUID
        # PS3.3：參照的 SOP Class 是 RT Ion Plan；計畫（PATIENT）一定參照 RTSTRUCT；處方寫 SITE（不知道 ROI 號）
        assert dose_ds.ReferencedRTPlanSequence[0].ReferencedSOPClassUID == plan_ds.SOPClassUID
        assert len(plan_ds.ReferencedStructureSetSequence) == 1
        assert all(r.DoseReferenceStructureType == "SITE" for r in plan_ds.DoseReferenceSequence)
        d, problems = read_ion_plan(path)
        assert problems == [] and d is not None and len(d.beams) == 2
        assert sum(b.spot_count for b in d.beams) == sum(b["spots"] for b in c["impt"]["beams"])
        rep = plan_check.check_plan(path)
        assert rep["summary"]["fail"] == 0, [x["detail"] for x in rep["checks"] if x["status"] == "fail"]
        cps = read_beam_control_points(path, 1)["control_points"]
        assert sum(len(x["spots"]["xy"]) for x in cps if x.get("spots")) == d.beams[0].spot_count
        # 載入劑量：Gy(RBE)
        loaded = s._post(f"{base}/jobs/{job['job_id']}/candidates/c1/load", {})
        assert loaded["dose_type"] == "EFFECTIVE"
        dose = np.load(data / "dosecalc" / job["job_id"] / "out" / "c1" / "dose.npy")
        assert np.nanmax(dose) == pytest.approx(c["dose_max_gy"], rel=1e-4)
        # 重新開啟帶這份計畫：計畫面板的 BEV 有 spot map、質子計畫檢查過
        s.load_case({**sel, "plan_uids": [str(plan_ds.SeriesInstanceUID)]}, webgl2=False, tier="C")
        plans = s._get(f"/api/v1/studies/{s.study_id}/plans")["plans"]
        ion = next(p for p in plans if p["technique"] == "proton_pbs")
        bev = s._get(f"/api/v1/studies/{s.study_id}/plans/{ion['plan_id']}/beams/1")
        assert sum(len(x["spots"]["xy"]) for x in bev["control_points"] if x.get("spots")) == d.beams[0].spot_count
        assert s._get(f"/api/v1/studies/{s.study_id}/plans/{ion['plan_id']}/ion-check")["summary"]["fail"] == 0
