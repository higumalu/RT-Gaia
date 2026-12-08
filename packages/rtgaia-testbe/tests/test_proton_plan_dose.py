"""質子計畫在病人 CT 上的劑量：RT Ion Plan → 準備（引擎、射束模型、能量範圍）→ 射束網格、spot 參數 → GPU Monte Carlo
（劑量、LETd、不確定度）。要 GPU 的部分沒有就略過。"""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.package import CalcInput, CalcResult
from rtgaia_dosecalc.proton import beam_model as pbm
from rtgaia_dosecalc.proton import plan_dose
from rtgaia_dosecalc.proton.ion_plan import IonDelivery, read_ion_plan

_GPU = gpumc.status()
_TOPAS = topas.status()
needs_gpu = pytest.mark.skipif(not (_GPU["ready"] and _TOPAS["ready"]),
                               reason=f"GPU 不能用：{_GPU.get('reason') or _TOPAS.get('reason')}")  # fmt: skip


def _share_proton_tables(data: Path) -> None:
    """質子物理表用共用快取（內容雜湊當鍵）：每個新的資料目錄各自重建要好幾分鐘。"""
    cache = Path(tempfile.gettempdir()) / "rtgaia-proton-cache"
    cache.mkdir(parents=True, exist_ok=True)
    (data / "dosecalc").mkdir(parents=True, exist_ok=True)
    (data / "dosecalc" / "proton").symlink_to(cache)


def _case(tmp_path: Path):  # type: ignore[no-untyped-def]
    from rtgaia_testbe.fixtures import synth_plan

    return synth_plan.build(tmp_path / "case", ion=True)


def _wait(s, job_id: str, timeout: float) -> dict:  # type: ignore[no-untyped-def]
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(f"/api/v1/studies/{s.study_id}/dosecalc")["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        if time.time() > deadline:
            raise TimeoutError(row)
        time.sleep(0.5)


def test_prepare_and_geometry(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """準備：質子計畫一律走質子引擎（OpenTOPAS 拒絕）、計畫放在選項裡、摘要列 spot 與層；射束網格從身體上游開始、
    spot 的質子數加起來 ＝ MU × 每 MU 質子數 × 分次。"""
    from rtgaia_dosecalc.ct_calibration import convert
    from rtgaia_testbe import Session

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    case = _case(tmp_path)
    e = case.expected
    ion_uid = e["ion_plan_sop_instance_uid"]
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["ion_plan_series_instance_uid"]]}
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        if _TOPAS["ready"]:
            with pytest.raises(RuntimeError, match="PROTON_ENGINE_ONLY"):
                s._post(base, {"plan_sop_uid": ion_uid, "engine": "topas"})
        if not _GPU["ready"]:
            return
        job = s._post(base, {"plan_sop_uid": ion_uid, "engine": "gpu", "histories": 20_000, "grid": "ct"})
        summ = job["summary"]
        assert summ["engine"] == "proton" and summ["particle"] == "proton"
        assert [b["layers"] for b in summ["beams"]] == [8, 8] and summ["beam_model"]["demo"]
        inp = CalcInput.read(tmp_path / "data" / "dosecalc" / job["job_id"] / "in")
        plan = IonDelivery.from_wire(inp.options["ion_delivery"])
        assert len(plan.beams) == 2 and plan.fractions == 2
    plan2, _ = read_ion_plan(_ion_path(case))
    assert plan2 is not None
    entry, _why = pbm.model_for()
    assert entry is not None
    model = pbm.ProtonBeamModel.from_json(json.dumps(entry["params"]))
    conv = convert(inp.calibration, inp.ct_hu)
    beam = plan2.beams[0]
    bg, shifters = plan_dose.beam_grid(beam, model, conv.density.astype(np.float32), conv.material.astype(np.uint8),
                                       inp.ct_grid)  # fmt: skip
    assert not shifters and -150.0 < bg.top_mm < -130.0, "水箱 x ＝ ±130：前表面在等中心上游 140 mm 左右"
    groups = plan_dose.spot_groups(beam, model, bg.top_mm, plan2.fractions)
    total = sum(float(g.protons.sum()) for g in groups)
    per_mu = model.interpolate(120.0).protons_per_mu
    assert total == pytest.approx(beam.total_meterset * plan2.fractions * per_mu, rel=0.005)
    assert groups[0].params.shape[1] == 12


def _ion_path(case) -> Path:  # type: ignore[no-untyped-def]
    for p in Path(case.root).rglob("*.dcm"):
        import pydicom

        if pydicom.dcmread(str(p), stop_before_pixels=True).SOPClassUID == "1.2.840.10008.5.1.4.1.1.481.8":
            return p
    raise FileNotFoundError("ion plan")


@needs_gpu
def test_proton_plan_dose_on_the_ct(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """整個流程：兩個側野、各 8 層 105–140 MeV 進水箱 —— 劑量在等中心附近最高、LETd 在射程末端高於入射處、
    不確定度在高劑量區 < 5 %。"""
    from rtgaia_testbe import Session

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    _share_proton_tables(tmp_path / "data")
    case = _case(tmp_path)
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["ion_plan_series_instance_uid"]]}
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        job = s._post(f"/api/v1/studies/{s.study_id}/dosecalc",
                      {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "histories": 1_000_000, "grid": "ct",
                       "calc_spacing_mm": 3})  # fmt: skip
        row = _wait(s, job["job_id"], 900)
        assert row["status"] == "done", row
    res = CalcResult.read(tmp_path / "data" / "dosecalc" / job["job_id"] / "out")
    assert res.info["engine"] == "proton" and res.info["rbe"] == 1.1 and res.letd_kev_um is not None
    dose = np.nan_to_num(res.dose_gy)
    assert dose.max() > 0 and sorted(res.per_beam_gy) == [1, 2]
    k, j, i = np.unravel_index(int(np.argmax(dose)), dose.shape)
    inp = CalcInput.read(tmp_path / "data" / "dosecalc" / job["job_id"] / "in")
    x, y, z = inp.dose_grid.index_to_world(np.array([[i, j, k]], dtype=np.float64))[0]
    assert abs(x) < 70 and abs(y) < 45 and abs(z) < 45, (x, y, z)
    hi = dose > 0.5 * dose.max()
    assert float(np.nanmedian(res.uncertainty[hi])) < 0.05
    letd = res.letd_kev_um
    assert np.nanmax(letd[hi]) < 15 and np.nanmin(letd[hi]) > 0.5


def test_resampler_matches_the_dose_grid_interpolation_and_batch_variance() -> None:
    """射束網格 → 劑量網格：`Resampler` 跟 `to_dose_grid` 同一個內插（`valid` 外不參與）；不確定度用每一批換過去再算
    —— 獨立的體素雜訊內插後變小（Σw²σ²），跟模擬出來的一樣。"""
    from rtgaia_dosecalc.electron_plan import BeamGrid, to_dose_grid
    from rtgaia_geom import Grid

    rng = np.random.default_rng(2)
    shape = (30, 20, 20)
    valid = np.ones(shape, dtype=bool)
    valid[:, :, :3] = False
    rot = np.eye(3)
    bg = BeamGrid(np.zeros(shape, np.uint8), np.ones(shape, np.float32), (2.0, 2.0, 2.0), (-20.0, -20.0, 0.0), -30.0,
                  rot, np.zeros(3), 0.0, (20.0, 20.0), None)  # fmt: skip
    grid = Grid(size=(12, 12, 18), spacing=(3.0, 3.0, 3.0), origin=(-16.5, -16.5, -25.5),
                direction=(1, 0, 0, 0, 1, 0, 0, 0, 1), frame_of_reference_uid="X")  # fmt: skip
    rs = plan_dose.Resampler(valid, bg, grid)
    field = rng.random(shape)
    assert np.allclose(rs(field), to_dose_grid([field], valid, bg, grid)[0], atol=1e-6)
    batches = rng.normal(10.0, 1.0, (400, *shape))
    out = np.stack([rs(b) for b in batches])
    inside = out[0] > 0
    var = plan_dose.batch_variance(out) * out.shape[0]  # 一批的變異數
    assert 0.2 < float(np.median(var[inside])) < 0.6, "內插讓獨立的雜訊變小（三線性平均約 0.3–0.4）"
    assert np.allclose(var[inside], out.var(axis=0, ddof=1)[inside])
