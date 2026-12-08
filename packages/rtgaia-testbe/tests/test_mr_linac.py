"""MR-Linac（研究用）的磁場選項 —— 不需要 GPU 的部分：設定的解析與座標、引擎與計畫種類的限制、API（流程測試引擎）
把磁場記進摘要、結果標籤與 RTDOSE 的衍生說明、逆向計畫只在 Monte Carlo 裡帶磁場。
GPU 的物理驗證（Fano、迴旋半徑、電子回流效應對 OpenTOPAS）在 `test_gpumc_magnetic.py`。"""

from __future__ import annotations

import io
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pydicom
import pytest
from rtgaia_dosecalc import magnetic
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_plan


def test_presets_and_custom_fields_parse() -> None:
    f, why = magnetic.parse({"preset": "unity"})
    assert why == [] and f is not None
    assert f.strength_t == 1.5 and f.direction_iec == (0.0, -1.0, 0.0) and f.preset == "unity"
    assert f.to_wire()["name"] == "Elekta Unity 1.5 T" and "assumed_sign" not in f.to_wire()
    m, _ = magnetic.parse({"preset": "mridian"})
    assert m is not None and m.strength_t == 0.35 and m.to_wire()["assumed_sign"] is True
    # 換了正負號或強度：不再是那個預設（記錄照實際用的）
    flipped, _ = magnetic.parse({"preset": "mridian", "direction_iec": "+Y"})
    assert flipped is not None and flipped.preset is None and flipped.direction_iec == (0.0, 1.0, 0.0)
    v, _ = magnetic.parse({"strength_t": 1.0, "direction_iec": [0, 3, 4]})
    assert v is not None and v.direction_iec == pytest.approx((0.0, 0.6, 0.8))
    assert magnetic.MagneticField.from_wire(f.to_wire()) == f
    bads = [None, "unity", {"preset": "x"}, {"strength_t": 0, "direction_iec": "+Y"},
            {"strength_t": 3.5, "direction_iec": "+Y"}, {"strength_t": True, "direction_iec": "+Y"},
            {"strength_t": 1.0}, {"strength_t": 1.0, "direction_iec": "up"},
            {"strength_t": 1.0, "direction_iec": [0, 0, 0]}, {"strength_t": float("nan"), "direction_iec": "+Y"}]
    for bad in bads:
        g, problems = magnetic.parse(bad)
        assert g is None and problems, bad


def test_field_in_patient_coordinates() -> None:
    """IEC fixed → LPS：HFS 的 IEC −Y（孔洞軸、往床尾）＝ 往腳（−z）；FFS 反過來；床轉 90° 時跟著轉。"""
    f = magnetic.MagneticField(1.5, (0.0, -1.0, 0.0))
    assert f.lps_vector(0.0, "HFS") == pytest.approx([0.0, 0.0, -1.5])
    assert f.lps_vector(0.0, "FFS") == pytest.approx([0.0, 0.0, 1.5])
    assert f.lps_vector(0.0, "HFP") == pytest.approx([0.0, 0.0, -1.5])
    assert np.linalg.norm(f.lps_vector(90.0, "HFS")) == pytest.approx(1.5)
    assert f.lps_vector(90.0, "HFS")[2] == pytest.approx(0.0, abs=1e-12)
    with pytest.raises(ValueError):
        f.lps_vector(0.0, "SITTING")
    assert magnetic.describe(f.to_wire()) == "1.5 T along IEC -Y"
    assert "Elekta Unity" in magnetic.describe(magnetic.MagneticField(1.5, (0.0, -1.0, 0.0), "unity").to_wire())


def test_only_the_gpu_engine_and_photon_plans_take_a_field() -> None:
    from rtgaia_core import dosecalc_jobs as dj
    from rtgaia_dosecalc import engines

    opts = {"magnetic_field": magnetic.MagneticField(1.5, (0.0, -1.0, 0.0)).to_wire()}
    dj._check_magnetic_field(opts, engines.GPU, False)
    dj._check_magnetic_field({}, engines.CCCS, False)
    for engine, electron, code in ((engines.CCCS, False, "MAGNETIC_FIELD_GPU_ONLY"),
                                   (engines.TOPAS, False, "MAGNETIC_FIELD_GPU_ONLY"),
                                   (engines.GPU, True, "MAGNETIC_FIELD_NOT_SUPPORTED")):  # fmt: skip
        with pytest.raises(dj.PrepareError) as e:
            dj._check_magnetic_field(opts, engine, electron)
        assert e.value.code == code


def test_inverse_planning_puts_the_field_only_into_monte_carlo(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """逆向計畫：只給光子、要做可照射的計畫；Monte Carlo（修正與最後的劑量）帶磁場，CCCS 不帶。"""
    from rtgaia_core import planning_jobs as pj
    from rtgaia_dosecalc.delivery import Delivery
    from rtgaia_dosecalc.gpumc import engine
    from rtgaia_dosecalc.planning import deliver

    wire = pj._magnetic_option({"preset": "unity"}, "vmat", {})
    assert wire["strength_t"] == 1.5
    for technique, opts in (("electron", {}), ("impt", {}), ("imrt", {"deliverable": False})):
        with pytest.raises(pj.PrepareError):
            pj._magnetic_option({"preset": "unity"}, technique, opts)
    with pytest.raises(pj.PrepareError):
        pj._magnetic_option({"preset": "nope"}, "imrt", {})
    seen = {}

    def fake_run(calc, workdir, progress):  # type: ignore[no-untyped-def]
        seen.update(calc.options)
        z = np.zeros((2, 2, 2), np.float32)
        return SimpleNamespace(dose_gy=z, uncertainty=z)

    monkeypatch.setattr(engine, "run", fake_run)
    inp = SimpleNamespace(ct_hu=None, ct_grid=None, calc_grid=None, calibration={}, beam_model={},
                          scenario={"options": {"magnetic_field": wire}})  # fmt: skip
    monkeypatch.setattr(deliver, "expand_wedges", lambda d, m: d)
    deliver.mc_dose(inp, Delivery([], fractions=1), "w", histories=1000)
    assert seen["magnetic_field"] == wire
    seen.clear()
    inp.scenario = {"options": {}}
    deliver.mc_dose(inp, Delivery([], fractions=1), "w", histories=1000)
    assert "magnetic_field" not in seen


@pytest.fixture(scope="module")
def case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("synth-plan-mr"))


def _wait(s: Session, base: str, job_id: str, timeout: float = 240.0) -> dict:
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        assert time.time() < deadline, row
        time.sleep(0.2)


def test_api_records_the_field_in_summary_label_and_rtdose(case, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["plan_series_instance_uid"]],
           "dose_uids": [e["tps_dose_series_instance_uid"]]}  # fmt: skip
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        presets = s._get("/api/v1/dosecalc/engines")["magnetic_field_presets"]
        assert {p["preset"] for p in presets} == {"unity", "mridian"}
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        plan = e["plan_sop_instance_uid"]
        for bad in ({"preset": "x"}, {"strength_t": 5, "direction_iec": "+Y"}, "unity"):
            with pytest.raises(RuntimeError, match="BAD_MAGNETIC_FIELD"):
                s._post(base, {"plan_sop_uid": plan, "engine": "pipeline-test", "magnetic_field": bad})
        job = s._post(base, {"plan_sop_uid": plan, "engine": "pipeline-test", "grid": "ct",
                             "magnetic_field": {"preset": "unity"}})  # fmt: skip
        assert job["summary"]["magnetic_field"]["strength_t"] == 1.5
        none = s._post(base, {"plan_sop_uid": plan, "engine": "pipeline-test", "grid": "ct", "magnetic_field": None})
        assert none["summary"]["magnetic_field"] is None
        assert _wait(s, base, job["job_id"])["status"] == "done"
        total = s._post(f"{base}/{job['job_id']}/load", {})["results"][0]
        assert total["text"].endswith("B 1.5 T")
        saved = s._post(f"/api/v1/dose/{total['series_id']}/save", {"purpose": "download"})
        deadline = time.time() + 60
        while (j := s._get(f"/api/v1/jobs/{saved['job_id']}"))["status"] not in ("done", "failed"):
            assert time.time() < deadline
            time.sleep(0.1)
        assert j["status"] == "done", j
        ds = pydicom.dcmread(
            io.BytesIO(s._client.get(f"/api/v1/jobs/{saved['job_id']}/download", headers=s._headers).content)
        )
        assert "magnetic field 1.5 T along IEC -Y (Elekta Unity 1.5 T) (research)" in ds.DerivationDescription
