"""電子計畫的重算（`rtgaia_dosecalc.electron_plan`）：讀 RTPLAN 的電子射束（施源器、cutout、SSD）與各種拒算、
沿射束軸的網格（cutout 板、皮膚、病人的位置）、內插回劑量網格；要 GPU 的：水中的劑量跟示範模型的擬合一致
（MU 校正、深度劑量）、轉了機架的射束深度劑量一樣、小 cutout 的輸出比較低；API 只准 GPU 引擎。"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import numpy as np
import pydicom
import pytest
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence
from rtgaia_dosecalc import electron_beam as eb
from rtgaia_dosecalc import electron_plan as ep
from rtgaia_dosecalc import gpumc, phantoms
from rtgaia_dosecalc.ct_calibration import convert
from rtgaia_dosecalc.delivery import Beam, ControlPoint, Delivery
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.from_rtplan import read_delivery
from rtgaia_dosecalc.gpumc import tables
from rtgaia_dosecalc.package import CalcInput
from rtgaia_geom import Grid
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_plan

_GPU = gpumc.status()
_TOPAS = topas.status()
gpu = pytest.mark.skipif(
    not (_GPU["ready"] and _TOPAS["ready"]),
    reason=f"GPU Monte Carlo 不能用：{_GPU.get('reason') or _TOPAS.get('reason')}",
)
NAMES = [m[0] for m in tables.materials(eb.EXTRA)]
WATER = {"calibration_id": "water", "name": "water", "demo": False,
         "density": {"type": "points", "points": [[-1000, 0.0012], [0, 1.0], [3000, 2.8]]},
         "materials": {"type": "schneider2000"}}  # fmt: skip
SQUARE_10 = [[-50.0, -50.0], [50.0, -50.0], [50.0, 50.0], [-50.0, 50.0]]


@pytest.fixture(scope="module")
def case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("synth-eplan"), electron=True)


def _eplan(root: Path) -> Path:
    return root / "RP" / "RP.synthE9.dcm"


def _edited(case, tmp_path: Path, edit) -> tuple[object, list[str]]:  # type: ignore[no-untyped-def]
    ds = pydicom.dcmread(_eplan(case.root))
    edit(ds.BeamSequence[0])
    p = tmp_path / "edited.dcm"
    ds.save_as(p)
    return read_delivery(p)


# ── 讀 RTPLAN ─────────────────────────────────────────────────────────────────


def test_read_electron_plan(case) -> None:  # type: ignore[no-untyped-def]
    d, problems = read_delivery(_eplan(case.root))
    assert problems == [] and d is not None and d.fractions == synth_plan.FRACTIONS
    (b,) = d.beams
    assert b.radiation_type == "ELECTRON" and b.energy_mv == 9.0 and b.mu == synth_plan.ELECTRON_MU
    assert b.ssd_mm == 1000.0 and b.isocenter_lps == synth_plan.ELECTRON_ISO
    assert b.applicator is not None and b.applicator["id"] == "A10" and b.applicator["opening_mm"] == [100.0, 100.0]
    assert b.applicator["defines_aperture"] is False, "有 cutout 時開口看 cutout"
    assert b.aperture_mm is not None and len(b.aperture_mm) == 36
    r = np.hypot(*np.asarray(b.aperture_mm).T)
    assert np.allclose(r, synth_plan.CUTOUT_RADIUS_MM, atol=1e-3)
    assert [c.cumulative_mu for c in b.control_points] == [0.0, synth_plan.ELECTRON_MU]
    assert b.control_points[0].jaw_x == pytest.approx((-30.0, 30.0)), "jaw 是開口的外框（顯示用）"
    assert b.cutout == {"material_id": "CERROBEND", "thickness_mm": 13.0, "tray_mm": 937.0, "mounting": "PATIENT_SIDE",
                        "divergent": True}  # fmt: skip
    plate = ep.cutout_plate(b, eb.builtin_models()[9.0].geometry)
    assert (plate.material, plate.thickness_mm, plate.lower_mm, plate.notes) == ("cerrobend", 13.0, 950.0, [])
    back = Delivery.from_wire(d.to_wire())
    assert back.beams[0].aperture_mm == b.aperture_mm and back.beams[0].radiation_type == "ELECTRON"


def test_plan_display_lists_the_applicator_and_the_cutout(case) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_core.loaders.rtplan import read_beam_control_points, read_plan_beams

    info = read_plan_beams(_eplan(case.root))
    (b,) = info["beams"]
    assert b["energy_unit"] == "MeV" and b["applicator_id"] == "A10" and b["blocks"] == 1
    bcp = read_beam_control_points(_eplan(case.root), 1)
    assert bcp["applicator"]["opening_mm"] == [100.0, 100.0]
    (blk,) = bcp["blocks"]
    assert blk["type"] == "APERTURE" and blk["material_id"] == "CERROBEND" and len(blk["points"]) == 36
    from rtgaia_core.beam_geometry import polygon_quads_lps

    quads = polygon_quads_lps(blk["points"], (0.0, -90.0, 0.0), 0.0, 0.0, 0.0)
    assert quads.shape == (34, 4, 3) and np.allclose(quads[..., 1], -90.0), "機架 0：開口在等中心的水平面"
    assert np.allclose(np.hypot(quads[..., 0], quads[..., 2]).max(), synth_plan.CUTOUT_RADIUS_MM, atol=1e-3)


def _no_cutout(b: Dataset) -> None:
    b.NumberOfBlocks = 0
    del b.BlockSequence


def test_applicator_opening_without_a_cutout(case, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    d, _ = _edited(case, tmp_path, _no_cutout)
    (b,) = d.beams  # type: ignore[attr-defined]
    assert b.applicator["defines_aperture"] and b.applicator["opening_from"] == "id"
    assert np.asarray(b.aperture_mm).min(axis=0).tolist() == [-50.0, -50.0]

    def rect_id(b: Dataset) -> None:
        _no_cutout(b)
        b.ApplicatorSequence[0].ApplicatorID = "6 x 10"

    d, _ = _edited(case, tmp_path, rect_id)
    assert d.beams[0].applicator["opening_mm"] == [60.0, 100.0]  # type: ignore[attr-defined]

    def circle(b: Dataset) -> None:
        _no_cutout(b)
        g = Dataset()
        g.ApplicatorApertureShape = "SYM_CIRCULAR"
        g.ApplicatorOpening = 80.0
        b.ApplicatorSequence[0].ApplicatorGeometrySequence = Sequence([g])

    d, _ = _edited(case, tmp_path, circle)
    b = d.beams[0]  # type: ignore[attr-defined]
    assert b.applicator["opening_from"] == "geometry" and b.applicator["shape"] == "circle"
    assert np.allclose(np.hypot(*np.asarray(b.aperture_mm).T), 40.0)


def _arc(b: Dataset) -> None:
    b.ControlPointSequence[1].GantryAngle = 30.0


def _shielding(b: Dataset) -> None:
    extra = Dataset()
    extra.BlockType = "SHIELDING"
    extra.BlockNumberOfPoints = 3
    extra.BlockData = [0.0, 0.0, 10.0, 0.0, 0.0, 10.0]
    b.BlockSequence.append(extra)
    b.NumberOfBlocks = 2


def _nothing(b: Dataset) -> None:
    _no_cutout(b)
    b.ApplicatorSequence[0].ApplicatorID = "STD"


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (_arc, "弧形照射"),
        (_shielding, "遮擋塊"),
        (_nothing, "不知道照野"),
        (lambda b: setattr(b, "NumberOfWedges", 1), "電子射束有楔形板"),
        (lambda b: setattr(b, "RadiationType", "PROTON"), "只支援光子與電子"),
    ],
)
def test_unsupported_electron_beams_are_refused(case, tmp_path: Path, edit, message: str) -> None:  # type: ignore[no-untyped-def]
    d, problems = _edited(case, tmp_path, edit)
    assert d is None and any(message in p for p in problems), problems


def test_model_for_energy() -> None:
    m, why = ep.model_for(9.0)
    assert m is not None and why is None and m["demo"] and m["energy_mv"] == [6.0, 9.0, 12.0, 15.0]
    assert ep.electron_model(m, 12.0).nominal_mev == 12.0
    m, why = ep.model_for(20.0)
    assert m is None and "6／9／12／15" in str(why)
    assert ep.model_for(9.0, "demo-6x")[0] is None


# ── 沿射束軸的網格 ────────────────────────────────────────────────────────────


def _water(spacing: float = 2.0) -> tuple[np.ndarray, Grid]:
    return phantoms.water_box((300.0, 300.0, 300.0), spacing, air_margin_mm=20.0)


def _beam(gantry: float = 0.0, aperture: list[list[float]] | None = None, energy: float = 9.0) -> Beam:
    # 機架 0：射源在前（−y），水面 y ＝ −150；機架 90：射源在病人左（+x），水面 x ＝ +150 —— 都是 SSD 100
    iso = {0.0: (0.0, -150.0, 0.0), 90.0: (150.0, 0.0, 0.0)}[gantry]
    cps = [ControlPoint(m, gantry, 0.0, 0.0, (-50.0, 50.0), (-50.0, 50.0)) for m in (0.0, 100.0)]
    return Beam(1, "E", energy, "STANDARD", 1000.0, iso, "HFS", 100.0, cps, radiation_type="ELECTRON",
                aperture_mm=aperture or SQUARE_10, ssd_mm=1000.0)  # fmt: skip


@pytest.mark.parametrize("gantry", [0.0, 90.0])
def test_beam_grid_places_the_cutout_and_the_patient(gantry: float) -> None:
    hu, g = _water()
    conv = convert(WATER, hu)
    model = eb.builtin_models()[9.0]
    geo = model.geometry
    circle = [[30.0 * np.cos(a), 30.0 * np.sin(a)] for a in np.linspace(0, 2 * np.pi, 48, endpoint=False)]
    bg = ep.beam_grid(_beam(gantry, circle), model, conv.density, conv.material, g, NAMES)
    assert bg.ssd_mm == pytest.approx(1000.0, abs=1.0)
    nz, ny, nx = bg.mat.shape
    w = bg.top_mm + (np.arange(nz) + 0.5) * geo.voxel_z_mm
    plate = (w > geo.cutout_plane_mm - geo.plate_mm) & (w < geo.cutout_plane_mm)
    assert plate.sum() == pytest.approx(geo.plate_mm / geo.voxel_z_mm, abs=1)
    u = (np.arange(nx) + 0.5) * bg.spacing[0] + bg.corner[0]
    v = (np.arange(ny) + 0.5) * bg.spacing[1] + bg.corner[1]
    uu, vv = np.meshgrid(u, v, indexing="xy")
    k = int(np.flatnonzero(plate)[len(np.flatnonzero(plate)) // 2])
    cerrobend = bg.mat[k] == NAMES.index("cerrobend")
    r = np.hypot(uu, vv)
    hole_r = 30.0 * geo.cutout_plane_mm / 1000.0
    assert not cerrobend[r < hole_r - 1.5].any() and cerrobend[r > hole_r + 1.5].all(), "開口縮到 cutout 平面"
    body = bg.rho[:, ny // 2, nx // 2] > 0.5
    assert w[np.argmax(body)] == pytest.approx(1000.5, abs=1.0) and body[(w > 1001) & (w < 1299)].all()
    assert bg.aim_half_mm[0] == pytest.approx((hole_r + geo.aim_margin_mm) * 1000.0 / geo.cutout_plane_mm)


def test_cutout_plate_follows_the_plan() -> None:
    geo = eb.builtin_models()[9.0].geometry
    b = _beam()
    assert ep.cutout_plate(b, geo).lower_mm == geo.cutout_plane_mm and not ep.cutout_plate(b, geo).notes
    b.cutout = {"material_id": "Lead", "thickness_mm": 8.0, "tray_mm": 950.0, "mounting": "SOURCE_SIDE",
                "divergent": False}  # fmt: skip
    p = ep.cutout_plate(b, geo)
    assert (p.material, p.thickness_mm, p.lower_mm, p.divergent) == ("lead", 8.0, 950.0, False)
    b.cutout = {"material_id": "MCP 96", "thickness_mm": None, "tray_mm": 850.0, "mounting": "PATIENT_SIDE"}
    p = ep.cutout_plate(b, geo)
    assert (p.material, p.thickness_mm, p.lower_mm) == ("cerrobend", geo.plate_mm, 850.0 + geo.plate_mm)
    assert any("擬合" in n for n in p.notes), "跟模型的位置差很多要說"
    b.cutout = {"material_id": "WAX", "thickness_mm": 13.0}
    assert any("不認得" in n for n in ep.cutout_plate(b, geo).notes)


def test_lead_cutout_in_the_beam_grid() -> None:
    hu, g = _water()
    conv = convert(WATER, hu)
    b = _beam()
    b.cutout = {"material_id": "LEAD", "thickness_mm": 6.0, "tray_mm": 944.0, "mounting": "PATIENT_SIDE",
                "divergent": True}  # fmt: skip
    bg = ep.beam_grid(b, eb.builtin_models()[6.0], conv.density, conv.material, g, NAMES)
    lead = (bg.mat == NAMES.index("lead")).any(axis=(1, 2))
    assert lead.sum() == 6 and not (bg.mat == NAMES.index("cerrobend")).any()
    w = bg.top_mm + (np.flatnonzero(lead) + 0.5) * bg.spacing[2]
    assert w.min() > 944.0 and w.max() < 950.0


def test_beam_grid_refuses_a_patient_above_the_cutout() -> None:
    hu, g = _water()
    conv = convert(WATER, hu)
    b = _beam()
    b.isocenter_lps = (0.0, -80.0, 0.0)  # SSD 93 cm：水面比 cutout（95 cm）還高
    with pytest.raises(ep.ElectronPlanError, match="撞到施源器"):
        ep.beam_grid(b, eb.builtin_models()[9.0], conv.density, conv.material, g, NAMES)


def test_dose_grid_interpolation_follows_the_beam_axis() -> None:
    """射束網格裡的線性函數（距射源 w）內插到病人網格：等於病人座標算出來的 w（機架 90：w ＝ 1000 − x ＋ 150）。"""
    hu, g = _water(5.0)
    conv = convert(WATER, hu)
    bg = ep.beam_grid(_beam(90.0), eb.builtin_models()[6.0], conv.density, conv.material, g, NAMES)
    nz = bg.mat.shape[0]
    w = bg.top_mm + (np.arange(nz) + 0.5) * bg.spacing[2]
    field = np.broadcast_to(w[:, None, None], bg.mat.shape).astype(np.float32)
    out = Grid(size=(20, 10, 10), spacing=(5.0,) * 3, origin=(52.5, -22.5, -22.5),
               direction=(1, 0, 0, 0, 1, 0, 0, 0, 1), frame_of_reference_uid=g.frame_of_reference_uid)  # fmt: skip
    (res,) = ep.to_dose_grid([field], np.ones(bg.mat.shape, dtype=bool), bg, out)
    x = 52.5 + 5.0 * np.arange(20)
    assert np.allclose(res[5, 5, :], 1150.0 - x, atol=1e-3)


# ── GPU：在水裡跟模型比 ───────────────────────────────────────────────────────


def _run(tmp_path: Path, beam: Beam, histories: int, name: str) -> np.ndarray:
    hu, g = _water()
    grid = Grid(size=(150, 150, 150), spacing=(2.0,) * 3, origin=(-149.0,) * 3, direction=(1, 0, 0, 0, 1, 0, 0, 0, 1),
                frame_of_reference_uid=g.frame_of_reference_uid)  # fmt: skip
    m, _ = ep.model_for(beam.energy_mv)
    inp = CalcInput(engine="gpu", delivery=Delivery([beam], fractions=1), ct_hu=hu, ct_grid=g, dose_grid=grid,
                    calibration=WATER, beam_model=m, options={"histories": histories, "decompose": True})  # type: ignore[arg-type]  # fmt: skip
    res = ep.run(inp, tmp_path / "data" / name / "out", lambda *_a: None)
    assert res.info["radiation_type"] == "ELECTRON" and res.info["engine"] == "gpu"
    total = np.nan_to_num(res.dose_gy)
    parts = {k: np.nan_to_num(v) for k, v in res.components_gy.items()}
    assert set(parts) == set(ep.COMPONENTS)
    assert np.allclose(parts["electrons"] + parts["photon_contamination"], total, atol=1e-4 * total.max())
    assert 0.003 < parts["photon_contamination"].max() / total.max() < 0.1, "光子污染是幾 %"
    return total


def _axis(dose: np.ndarray, gantry: float) -> np.ndarray:
    """中心軸（中央 8 × 8 mm 平均），從水面往下。"""
    if gantry == 0.0:
        return dose[73:77, :, 73:77].mean(axis=(0, 2))
    return dose[73:77, 73:77, ::-1].mean(axis=(0, 1))


@gpu
def test_water_dose_matches_the_model_and_the_mu_calibration(tmp_path: Path) -> None:
    """9 MeV、10 × 10、SSD 100、100 MU：dmax ≈ 1 Gy；深度劑量的品質量跟模型擬合時（水假體）的值一致。"""
    a = _axis(_run(tmp_path, _beam(0.0), 20_000_000, "g0"), 0.0)
    a = a[np.argmax(a > 0) :]
    q = eb.depth_quality(a, 2.0)
    fit = eb.builtin_models()[9.0].fit["fit"]
    assert float(np.convolve(a, np.ones(3) / 3, mode="same").max()) == pytest.approx(1.0, rel=0.03)
    for k, tol in (("d90_mm", 1.5), ("d50_mm", 1.0), ("rp_mm", 1.5)):
        assert q[k] == pytest.approx(fit[k]["model"], abs=tol), k


@gpu
def test_rotated_beam_and_small_cutout(tmp_path: Path) -> None:
    """機架 90 的射束（從病人左邊進水）深度劑量跟機架 0 一樣；半徑 15 mm 的 cutout 輸出比 10 × 10 低、R50 變淺。"""
    a0 = _axis(_run(tmp_path, _beam(0.0, energy=6.0), 10_000_000, "g0"), 0.0)
    a90 = _axis(_run(tmp_path, _beam(90.0, energy=6.0), 10_000_000, "g90"), 90.0)
    a0, a90 = a0[np.argmax(a0 > 0) :], a90[np.argmax(a90 > 0) :]
    n = min(len(a0), len(a90), 20)
    assert np.allclose(a0[:n], a90[:n], rtol=0.04, atol=0.02)
    small = [[15.0 * np.cos(t), 15.0 * np.sin(t)] for t in np.linspace(0, 2 * np.pi, 36, endpoint=False)]
    s = _axis(_run(tmp_path, _beam(0.0, small, energy=6.0), 10_000_000, "small"), 0.0)
    s = s[np.argmax(s > 0) :]
    assert 0.6 < s.max() / a0.max() < 0.99
    assert eb.depth_quality(s, 2.0)["d50_mm"] < eb.depth_quality(a0, 2.0)["d50_mm"] - 0.5


# ── API ───────────────────────────────────────────────────────────────────────


def test_api_only_runs_electrons_on_the_gpu_engine(case, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    root = tmp_path / "lib"
    shutil.copytree(case.root, root / "plan6x")
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]],
           "plan_uids": [e["plan_series_instance_uid"], synth_plan.uid("eplan-series", "plan6x")]}  # fmt: skip
    with Session(library_root=str(root), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        eplan = e["electron_plan_sop_instance_uid"]
        with pytest.raises(RuntimeError, match="ELECTRON_GPU_ONLY"):
            s._post(base, {"plan_sop_uid": eplan, "engine": "pipeline-test"})
        if not (_GPU["ready"] and _TOPAS["ready"]):
            return
        with pytest.raises(RuntimeError, match="ELECTRON_OPTIONS"):
            s._post(base, {"plan_sop_uid": eplan, "engine": "gpu", "model_sensitivity": True})
        with pytest.raises(RuntimeError, match="NO_IMAGE"):  # 當日影像不再擋電子：走到找影像那一步
            s._post(base, {"plan_sop_uid": eplan, "engine": "gpu", "image_series_id": "nope"})
        # 整個流程：送出 → worker 子行程（GPU 引擎轉給電子計算）→ 載回；9 MeV、SSD 100、半徑 30 mm 的 cutout
        job = s._post(base, {"plan_sop_uid": eplan, "engine": "gpu", "grid": "ct", "histories": 4_000_000,
                             "decompose": True})  # fmt: skip
        assert job["summary"]["beam_model"]["model_id"] == ep.MODEL_ID and job["summary"]["total_mu"] == 200
        deadline = time.time() + 900
        while (row := next(j for j in s._get(base)["jobs"] if j["job_id"] == job["job_id"]))["status"] not in (
            "done", "failed"
        ):  # fmt: skip
            assert time.time() < deadline, row
            time.sleep(1.0)
        assert row["status"] == "done", row
        assert row["dosecalc"]["engine"] == "gpu" and row["dosecalc"]["beams"] == [1]
        loaded = s._post(f"{base}/{job['job_id']}/load", {})["results"]
        total = loaded[0]
        assert total["dose_type"] == "PHYSICAL" and total["summation_type_for_save"] == "PLAN"
        texts = " | ".join(str(r.get("text") or "") for r in loaded)
        assert "electrons" in texts and "photon contamination" in texts, texts


# ── 正向計畫 ──────────────────────────────────────────────────────────────────


def test_forward_planning_geometry_helpers() -> None:
    from rtgaia_dosecalc.planning import electron as fe

    energies = fe.model_energies(ep.beam_model())
    assert [e for e, _r90, _rp in energies] == [6.0, 9.0, 12.0, 15.0]
    assert all(a[1] < b[1] for a, b in zip(energies, energies[1:], strict=False)), "R90 隨能量增加"
    assert fe.choose_energy(energies[1][1] - 1.0, energies) == (9.0, True)
    assert fe.choose_energy(999.0, energies) == (15.0, False)
    # 半徑 20 mm 的圓 ＋ 邊距 10 → 半徑 30 的星形；施源器要裝得下（每邊留 5 mm）
    t = np.linspace(0, 2 * np.pi, 400, endpoint=False)
    disk = np.concatenate([np.stack([r * np.cos(t), r * np.sin(t)], 1) for r in np.arange(0, 20.1, 1.0)])
    poly = fe.cutout_polygon(disk, 10.0, 2.0)
    r = np.hypot(*(poly - poly.mean(axis=0)).T)
    assert len(poly) == fe.STAR_DIRECTIONS and np.all(np.abs(r - 30.5) < 1.5)
    assert fe.choose_applicator(poly) == 100.0 and fe.choose_applicator(poly * 0.5) == 60.0
    assert fe.choose_applicator(poly * 5) is None


@gpu
def test_forward_electron_plan_through_the_planning_api(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """前方淺層的 PTV_E（離水面 8–28 mm）：自動機架角 → 0°（從前方）、能量挑 R90 蓋得住的、施源器 6 × 6、等中心在皮膚
    （SSD 100）；MU 讓最大劑量 ＝ 每次處方 ÷ 0.9；存成 RTPLAN 讀得回來（施源器、cutout、SSD、MU）。"""
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    case = synth_plan.build(tmp_path / "lib", electron=True)
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["plan_series_instance_uid"]],
           "structure_set_uids": [e["rtstruct_series_instance_uid"]]}  # fmt: skip
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        sid = {x["name"]: x["structure_id"] for x in s._get(f"{base}/context")["structures"]}
        goalset = {
            "fractions": 2,
            "prescription": [{"structure_id": sid["PTV_E"], "name": "PTV_E", "dose_gy": 10.0}],
            "goals": [
                {"structure": "PTV_E", "structure_id": sid["PTV_E"], "metric": "dose_at_volume", "op": ">=",
                 "value": 9.0, "params": {"volume": 95}, "role": "objective", "priority": 1},
                {"structure": "BODY", "structure_id": sid["BODY"], "metric": "max", "op": "<=", "value": 12.5,
                 "role": "constraint"},
            ],
        }  # fmt: skip
        with pytest.raises(RuntimeError, match="BAD_SCENARIO"):
            s._post(f"{base}/jobs", {"goalset": goalset, "scenario": {"technique": "electron",
                                                                      "beams": [{"energy_mev": 20}]}})  # fmt: skip
        scenario = {"technique": "electron", "isocenter": "target", "beams": [{"name": "E1", "gantry_deg": 40}],
                    "options": {"calc_spacing_mm": 2.5, "mc_histories": 10_000_000, "auto_gantry": True}}  # fmt: skip
        job = s._post(f"{base}/jobs", {"goalset": goalset, "scenario": scenario})
        assert job["summary"]["technique"] == "electron" and job["summary"]["beam_model"]["model_id"] == ep.MODEL_ID
        deadline = time.time() + 900
        while True:
            row = next(j for j in s._get(f"{base}/jobs")["jobs"] if j["job_id"] == job["job_id"])
            if row["status"] in ("done", "failed"):
                break
            assert time.time() < deadline
            time.sleep(1.0)
        assert row["status"] == "done", row["error"]
        (c1,) = row["planning"]["candidates"]
        assert c1["kind"] == "electron" and c1["deliverable"] and c1["engine"] == "gpu"
        (bd,) = c1["electron"]["beams"]
        assert bd["gantry_deg"] in (0.0, 355.0, 5.0), "淺層 target 在正前方：從前方照最淺"
        assert bd["applicator"] == "6x6" and bd["ssd_mm"] == 1000.0
        assert bd["r90_mm"][f"{bd['energy_mev']:g}"] >= bd["target_depth_mm"] and bd["energy_mev"] in (9.0, 12.0)
        assert 20.0 <= bd["target_depth_mm"] <= 32.0
        assert bd["isocenter_lps"][1] == pytest.approx(-90.0, abs=1.5), "SSD 100：等中心在前方皮膚"
        assert 300.0 < c1["total_mu"] < 900.0
        assert c1["dose_max_gy"] == pytest.approx(10.0 / 0.9, rel=0.06), "最大劑量 ＝ 處方 ÷ 0.9（整個療程）"
        ev = {r["goal_id"]: r for r in c1["evaluation"]}
        d95 = next(g for g in row["goalset"]["goals"] if g["metric"] == "dose_at_volume")
        assert ev[d95["goal_id"]]["value"] > 8.0
        exp = s._post(f"{base}/jobs/{job['job_id']}/candidates/c1/save", {"purpose": "download"})
        deadline = time.time() + 60
        while (j := s._get(f"/api/v1/jobs/{exp['job_id']}"))["status"] not in ("done", "failed"):
            assert time.time() < deadline
            time.sleep(0.2)
        assert j["status"] == "done", j
        p = tmp_path / "rp.dcm"
        p.write_bytes(s._client.get(f"/api/v1/jobs/{exp['job_id']}/download", headers=s._headers).content)
        back, why = read_delivery(p)
        assert back is not None, why
        (b,) = back.beams
        assert b.radiation_type == "ELECTRON" and b.energy_mv == bd["energy_mev"] and b.ssd_mm == 1000.0
        assert b.applicator["opening_mm"] == [60.0, 60.0] and b.cutout["material_id"] == "CERROBEND"
        assert ep.cutout_plate(b, eb.builtin_models()[9.0].geometry).lower_mm == pytest.approx(950.0)
        assert b.mu == pytest.approx(c1["total_mu"], abs=0.2) and len(b.aperture_mm) == 72


# ── 公開的小 cutout 資料（Han 2025）────────────────────────────────────────────


def test_han2025_dataset_spot_checks() -> None:
    """轉錄的值對照原表（Han 2025 Table 1–4，CC BY 4.0）。"""
    ref = eb.reference("pub-han2025-elekta-6mev-cutouts")
    assert ref["source"]["licence"] == "CC BY 4.0"
    ms = {m["measurement_id"]: m for m in ref["measurements"]}
    assert ms["han2025-t3-output_factor-2-100"]["points"] == [[0.685]]  # Table 3, 2 cm, OFc 100 cm
    assert ms["han2025-t1-r50_mm-5-105"]["points"] == [[25.34]]  # Table 1, R50 105 cm, C 5 cm
    assert ms["han2025-t2-width50_mm-3-y"]["points"] == [[31.3]]  # Table 2, FWHM in-plane, C 3 cm
    assert ms["han2025-t1-rp_mm-ref-100"]["points"] == [[31.47]]  # Table 1, Rp 100 cm, Ref. field
    mu = ms["han2025-t4-mu-2"]
    c = mu["conditions"]
    assert mu["points"] == [[783.0]] and c["cutout"]["plane_mm"] == 950
    assert 500.0 / (c["output_factor"] * c["pdd_percent"] / 100.0) == pytest.approx(783.0, abs=1.0), "MU ＝ D／(OF·PDD)"


@gpu
def test_small_cutouts_follow_the_measured_geometry_and_trends(tmp_path: Path) -> None:
    """Han 2025 的 2、5 cm 圓形 cutout（直徑在 95 cm 平面）：R100 深度的 50 % 寬度跟量測差 ≤ 3.5 mm（幾何）；cutout 變小
    時輸出、R90、R50 都下降（方向）。示範模型跟這台機器的絕對值與幅度差多少，見
    `scripts/validate-electron-han2025.py`。"""
    from rtgaia_dosecalc.gpumc import tables as tbl

    ms = eb.reference("pub-han2025-elekta-6mev-cutouts")["measurements"]
    ref = {m["measurement_id"]: m["points"][0][0] for m in ms}
    tb = tbl.build(tmp_path / "gpumc", image=topas.IMAGE, g4data=topas.g4data(), extra=eb.EXTRA)
    model = eb.builtin_models()[6.0]
    out = {}
    for size in (2, 5):
        d = size * 10.0 * 1000.0 / model.geometry.cutout_plane_mm
        poly = [[d / 2 * np.cos(a), d / 2 * np.sin(a)] for a in np.linspace(0, 2 * np.pi, 72, endpoint=False)]
        z, axis, cube, bg = ep.water_axis(model, poly, 1000.0, 5_000_000, tb, NAMES, tmp_path / "cal")
        q = eb.depth_quality(axis, 1.0)
        k = int(np.argmin(np.abs(z - q["dmax_mm"])))
        ny, nx = cube.shape[1:]
        prof = cube[k - 1 : k + 2, ny // 2 - 1 : ny // 2 + 1].mean(axis=(0, 1))
        prof = prof / prof[nx // 2 - 2 : nx // 2 + 2].mean()
        x = (np.arange(nx) + 0.5 - nx / 2) * bg.spacing[0]
        right = slice(nx // 2, None)
        half = float(np.interp(0.5, prof[right][::-1], x[right][::-1]))  # 中心往右第一次掉到 50 %（單調的那一段）
        out[size] = (2 * half, float(axis.max()), q["d90_mm"], q["d50_mm"])
        # 3.5 mm：單一高斯角分佈讓 5 cm 的剖面頂部變圓、50 % 寬度窄約 3 mm（已知，見驗證腳本）；直徑若當成等中心
        # 平面的（幾何錯）會再窄 2.5 mm，抓得到
        assert out[size][0] == pytest.approx(ref[f"han2025-t2-width50_mm-{size}-x"], abs=3.5), size
    assert out[2][1] < 0.9 * out[5][1] and out[2][2] < out[5][2] - 2.0 and out[2][3] < out[5][3] - 1.0
