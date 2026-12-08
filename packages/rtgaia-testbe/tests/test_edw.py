"""動態楔形（Varian EDW）：RTPLAN 的楔形讀進來、展開成 jaw 移動的控制點；c 用公開的實測 EDW 因子擬合（60°），其他
角度與射野是驗證；GPU Monte Carlo 在水裡算出來的 EDW 因子對實測。物理楔形板見 `test_wedge_filter`。"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pydicom
import pytest
from pydicom.dataset import Dataset
from rtgaia_dosecalc import edw
from rtgaia_dosecalc.delivery import Beam, ControlPoint

DATA = Path(edw.__file__).with_name("public_beam_data") / "edw" / "njeh2015-edw-factors.json"


def _wedge(kind: str = "DYNAMIC", wid: str = "EDW30OUT", angle: float = 30.0) -> Dataset:
    w = Dataset()
    w.WedgeNumber = 1
    w.WedgeType = kind
    w.WedgeID = wid
    w.WedgeAngle = angle
    w.WedgeFactor = 1.0
    w.WedgeOrientation = 0
    return w


def test_parse_wedge() -> None:
    got, why = edw.parse_wedge(_wedge())
    assert why is None and got == {"type": "EDW", "angle_deg": 30.0, "moving": "Y2", "wedge_id": "EDW30OUT"}
    assert edw.parse_wedge(_wedge(wid="EDW60IN", angle=60))[0]["moving"] == "Y1"
    assert edw.parse_wedge(_wedge(kind="STANDARD", wid="W45"))[0]["type"] == "PHYSICAL"
    assert "認不出" in edw.parse_wedge(_wedge(wid="DW30"))[1]
    assert "0–60" in edw.parse_wedge(_wedge(wid="EDW70IN", angle=70))[1]


def test_c_is_fitted_to_the_60_degree_factors_and_predicts_the_other_angles() -> None:
    """只用 60° 的四個射野擬合 c；MU 分率重現全部 28 個實測 EDW 因子（6 MV ≤ 0.7%、20 MV ≤ 0.5%）。"""
    d = json.loads(DATA.read_text(encoding="utf-8"))
    fields = d["conditions"]["field_sizes_cm"]
    angles = d["conditions"]["wedge_angles_deg"]
    for energy, tol in (("6", 0.007), ("20", 0.005)):
        rows = d["factors"][energy]["values"]
        c = edw.fit_c(fields, [r[-1] for r in rows])
        assert c == pytest.approx(edw.C_PER_CM[float(energy)], abs=5e-5)
        for f, row in zip(fields, rows, strict=True):
            for a, measured in zip(angles, row, strict=True):
                pred = edw.mu_fraction(a, -f * 5, f * 5 - edw.FINAL_GAP_MM, c, 0.0)
                assert pred == pytest.approx(measured, rel=tol), (energy, f, a)


def _static(y: tuple[float, float], wedge: dict | None) -> Beam:  # type: ignore[type-arg]
    cps = [ControlPoint(m, 0.0, 0.0, 0.0, (-50.0, 50.0), y) for m in (0.0, 100.0)]
    return Beam(number=1, name="AP", energy_mv=6.0, fluence_mode="STANDARD", sad_mm=1000.0,
                isocenter_lps=(0.0, 0.0, 0.0), patient_position="HFS", mu=100.0, control_points=cps,
                wedge=wedge)  # fmt: skip


def test_expand_moves_the_named_jaw_and_spends_the_mu_along_the_table() -> None:
    w = {"type": "EDW", "angle_deg": 60.0, "moving": "Y2", "wedge_id": "EDW60OUT"}
    out, why = edw.expand(_static((-50.0, 50.0), w), 0.091)
    assert why is None and out is not None
    cps = out.control_points
    assert cps[0].jaw_y == (-50.0, 50.0) and cps[0].cumulative_mu == 0.0, "從全開開始"
    assert cps[-1].jaw_y == pytest.approx((-50.0, -45.0)) and cps[-1].cumulative_mu == 100.0, "Y2 停在離 Y1 0.5 cm"
    assert all(c.jaw_y[0] == -50.0 for c in cps), "Y1 不動"
    mus = [c.cumulative_mu for c in cps]
    assert mus == sorted(mus) and cps[1].jaw_y == cps[0].jaw_y and cps[1].cumulative_mu > 0, "先照開野那一份"
    # jaw 經過中心軸時已經照的 MU ＝ MU 分率（10 × 10、60° 的實測 0.660）
    y2 = np.array([c.jaw_y[1] for c in cps[1:]])
    m = np.array([c.cumulative_mu for c in cps[1:]])
    at_cax = float(np.interp(0.0, y2[::-1], m[::-1]))
    assert at_cax / 100.0 == pytest.approx(edw.mu_fraction(60.0, -50.0, 45.0, 0.091), rel=1e-3)
    assert at_cax / 100.0 == pytest.approx(0.660, rel=0.01)
    y1m, _ = edw.expand(_static((-50.0, 50.0), {**w, "moving": "Y1", "wedge_id": "EDW60IN"}), 0.091)
    assert y1m.control_points[-1].jaw_y == pytest.approx((45.0, 50.0))
    assert all(c.jaw_y[1] == 50.0 for c in y1m.control_points)
    assert edw.expand(_static((-2.0, 2.0), w), 0.091)[1] is not None, "太窄"
    assert edw.coefficient(6.0, "FFF")[0] is None and edw.coefficient(10.0, "STANDARD")[0] is None
    assert edw.coefficient(10.0, "STANDARD", {"edw_c_per_cm": 0.08})[0] == 0.08


def test_api_recalculates_wedged_plans(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_testbe import Session
    from rtgaia_testbe.fixtures import synth_plan

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    case = synth_plan.build(tmp_path / "case")
    e = case.expected
    rp = next(p for p in case.root.rglob("*.dcm") if pydicom.dcmread(p, stop_before_pixels=True).Modality == "RTPLAN")

    def with_wedge(kind: str, wid: str, angle: float = 30.0) -> None:
        ds = pydicom.dcmread(rp)
        ap = next(b for b in ds.BeamSequence if b.BeamName == "AP")
        ap.NumberOfWedges = 1
        ap.WedgeSequence = [_wedge(kind, wid, angle)]
        ds.save_as(rp)

    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["plan_series_instance_uid"]]}
    with_wedge("DYNAMIC", "EDW30OUT")
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        job = s._post(base, {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test", "grid": "ct"})
        (w,) = job["summary"]["wedges"]
        assert w["beam"] == "AP" and w["moving"] == "Y2" and w["angle_deg"] == 30.0 and w["control_points"] > 10
        assert w["c_per_cm"] == edw.C_PER_CM[6.0]
    # 物理楔形板：照射束模型的配件（示範模型的 30° 楔形板）；模型沒有的角度拒算
    with_wedge("STANDARD", "W30")
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        job = s._post(base, {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test", "grid": "ct"})
        (w,) = job["summary"]["wedges"]
        assert w["type"] == "PHYSICAL" and w["model_wedge_id"] == "DEMO30"
    with_wedge("STANDARD", "W50", 50.0)
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        with pytest.raises(RuntimeError, match="WEDGE_NOT_SUPPORTED"):
            s._post(base, {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test", "grid": "ct"})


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


@pytest.mark.skipif(not _gpu_ready(), reason="要 GPU 與 OpenTOPAS 映像（物理表）")
@pytest.mark.parametrize(("field_cm", "angle"), [(10.0, 60.0), (20.0, 60.0), (10.0, 30.0), (5.0, 45.0)])
def test_gpu_monte_carlo_edw_factor_matches_the_measurement(field_cm, angle, tb) -> None:  # type: ignore[no-untyped-def]
    """GPU Monte Carlo（示範 6 MV 模型）在水裡、10 cm 深、SSD 100：同 MU 的楔形劑量 ÷ 開野劑量 對 Njeh 2015
    的實測（≤ 2% ＋ 3σ）。MU 分率不管散射，Monte Carlo 會算進去 —— 這個測試量的是整條鏈（展開、jaw 移動的
    取樣、輸運）。2026-10-21：+1.35%、+0.03%、+0.61%、+0.41%（σ 0.5–1%）。"""
    from rtgaia_dosecalc import beam_models, water
    from rtgaia_dosecalc.gpumc import engine, tables, transport

    d = json.loads(DATA.read_text(encoding="utf-8"))
    fi = d["conditions"]["field_sizes_cm"].index(field_cm)
    ai = d["conditions"]["wedge_angles_deg"].index(int(angle))
    measured = d["factors"]["6"]["values"][fi][ai]
    model = beam_models.demo_6x()
    setup = water.Setup(field_cm * 10, field_cm * 10, 1000.0)
    grid = water.grid_for(setup, 1000.0)
    values = []
    for wedge in (None, {"type": "EDW", "angle_deg": angle, "moving": "Y2", "wedge_id": f"EDW{int(angle)}OUT"}):
        beam = water.setup_beam(model, setup)
        if wedge:
            beam.wedge = wedge
            beam, why = edw.expand(beam, edw.C_PER_CM[6.0])
            assert why is None
        nb = 50_000_000
        src, m_equiv = engine.beam_source(beam, model, nb)
        mat = np.full(grid.shape, tables.WATER, dtype=np.uint8)
        rho = np.ones(grid.shape, dtype=np.float32)
        per = []

        def on_batch(e_: np.ndarray, per=per, rho=rho, m_equiv=m_equiv) -> None:  # type: ignore[no-untyped-def]
            c = water.reduce(transport.dose_gy_per_history(e_, rho, grid.spacing) / m_equiv, grid, setup)
            per.append(float(np.interp(100.0, c.depth_mm, c.cax)))

        transport.simulate_beam(tb, mat, rho, grid.spacing, grid.corner, src, batches=10, seed=7, on_batch=on_batch)
        values.append(np.array(per))
    ratio = values[1].mean() / values[0].mean()
    rel = [v.std(ddof=1) / v.mean() for v in values]
    sigma = ratio * float(np.hypot(*rel)) / np.sqrt(10)
    assert abs(ratio - measured) <= 0.02 * measured + 3 * sigma, (ratio, measured, sigma)
