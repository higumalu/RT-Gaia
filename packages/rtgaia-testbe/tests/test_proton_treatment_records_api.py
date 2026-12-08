"""照射記錄的 API：資料庫裡的記錄掛在計畫底下、開病例時跟著計畫來、之後才匯入的也查得到；逐 spot 分析的端點與拒絕；
用記錄重建劑量（質子 GPU Monte Carlo，小量）對計畫重算的比較。要 GPU 的部分沒有就略過。"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.package import CalcResult
from rtgaia_dosecalc.proton import beam_model as pbm
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_plan
from rtgaia_testbe.fixtures.synth_ion_record import RecordPerturbation, write

_GPU = gpumc.status()
_TOPAS = topas.status()
UID = "1.2.826.0.1.3680043.10.998."


def _share_proton_tables(data: Path) -> None:
    """質子物理表用共用快取（內容雜湊當鍵）：每個新的資料目錄各自重建要好幾分鐘。"""
    cache = Path(tempfile.gettempdir()) / "rtgaia-proton-cache"
    cache.mkdir(parents=True, exist_ok=True)
    (data / "dosecalc").mkdir(parents=True, exist_ok=True)
    (data / "dosecalc" / "proton").symlink_to(cache)


@pytest.fixture(scope="module")
def library(tmp_path_factory):  # type: ignore[no-untyped-def]
    """資料庫根目錄：計畫病例 ＋ 四份記錄（照計畫、偏 1.5 mm、單位跟計畫不同、漏 G090 最深的一層）
    ＋ 一份還沒匯入的（同樣漏一層）。"""
    root = tmp_path_factory.mktemp("reclib")
    case = synth_plan.build(root / "lib", ion=True)
    plan_path = next(Path(case.root).rglob("RP.synthPBS.dcm"))
    write(case, plan_path, UID + "1", None, name="RR.nominal.dcm")
    write(case, plan_path, UID + "2", RecordPerturbation(shift_mm=(1.5, 0.0)), name="RR.shift.dcm",
          series_number=904)  # fmt: skip
    entry, _ = pbm.model_for()
    assert entry is not None
    model = pbm.ProtonBeamModel.from_json(json.dumps(entry["params"]))
    np_record = RecordPerturbation(unit="NP", protons_per_mu=lambda e: model.interpolate(e).protons_per_mu)
    write(case, plan_path, UID + "3", np_record, name="RR.np.dcm", series_number=905)
    write(case, plan_path, UID + "5", RecordPerturbation(drop_layer=(1, 7)), name="RR.drop5.dcm", series_number=907)
    later, _ = write(case, plan_path, UID + "4", RecordPerturbation(drop_layer=(1, 7)), name="RR.drop.dcm",
                     series_number=906)  # fmt: skip
    outside = root / "outside"
    outside.mkdir()
    shutil.move(str(later), outside / "RR.drop.dcm")
    return case, root / "lib", outside / "RR.drop.dcm"


def _selection(case) -> dict:  # type: ignore[no-untyped-def]
    e = case.expected
    return {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["ion_plan_series_instance_uid"]]}


def _wait(s: Session, job_id: str, timeout: float) -> dict:
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(f"/api/v1/studies/{s.study_id}/dosecalc")["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        if time.time() > deadline:
            raise TimeoutError(row)
        time.sleep(0.5)


def test_records_list_analysis_and_import(library, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    case, root, later = library
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    e = case.expected
    plan_uid = e["ion_plan_series_instance_uid"]
    with Session(library_root=str(root), user="dr") as s:
        # 資料頁：計畫列容納三份記錄
        rt = s.catalog_rt(e["ct_series_instance_uid"])
        plan_row = next(r for r in rt if r["series_instance_uid"] == plan_uid)
        assert sorted(r["kind"] for r in plan_row["records"]) == ["record"] * 4
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/plans/{plan_uid}/records"
        out = s._get(base)
        assert out["plan_sop_uid"] == e["ion_plan_sop_instance_uid"]
        assert {r["record_id"] for r in out["records"]} == {UID + "1", UID + "2", UID + "3", UID + "5"}
        assert all("path" not in r for r in out["records"]) and out["records"][0]["fractions"] == [1]
        # 照計畫照
        a = s._get(f"{base}/{UID}1/analysis")
        assert a["overall"]["verdict"] == "pass" and a["overall"]["spots_planned"] == 2 * 8 * 149
        assert [b["number"] for b in a["beams"]] == [1, 2] and a["criteria"] == {"position_mm": 1.0,
                                                                                 "meterset_pct": 10.0}
        # 偏 1.5 mm：全部超過 1 mm；門檻改 2 mm 就全部在內
        a = s._get(f"{base}/{UID}2/analysis")
        assert a["overall"]["within_position_pct"] == 0.0
        assert a["overall"]["position"]["dx"]["mean"] == pytest.approx(1.5)
        assert a["flagged"][0]["reasons"] == ["position"] and a["flagged"][0]["cp"] == 0
        a = s._get(f"{base}/{UID}2/analysis", position_mm=2.0)
        assert a["overall"]["within_position_pct"] == 100.0 and a["overall"]["flagged"] == 0
        # 兩份一起（同一個分次）：meterset +100 %
        a = s._get(f"{base}/{UID}1/analysis", **{"with": UID + "2"})
        assert a["overall"]["meterset"]["mean"] == pytest.approx(100.0, abs=1e-3)
        # 記錄是質子數（NP）、計畫是 MU：照射束模型每一層的每 MU 質子數換回 MU，跟計畫一樣
        a = s._get(f"{base}/{UID}3/analysis")
        assert a["overall"]["verdict"] == "pass" and a["beams"][0]["recorded_units"] == ["NP"]
        assert a["beams"][0]["unit_conversion"]["source"] == "beam_model" and any("MU" in n for n in a["notes"])
        # 拒絕：不是這份計畫的記錄、門檻超出範圍
        with pytest.raises(RuntimeError, match="NO_RECORD"):
            s._get(f"{base}/1.2.3/analysis")
        with pytest.raises(RuntimeError, match="422"):
            s._get(f"{base}/{UID}1/analysis", position_mm=50)
        # 開病例之後才匯入的記錄：清單查得到
        bid = s.import_open({"note": "record"})["batch_id"]
        assert s.import_put(bid, "RR.drop.dcm", later.read_bytes())["items"][0]["outcome"] == "staged"
        done = s.wait_import(s.import_complete(bid)["batch_id"], timeout=20)
        assert done["counts"]["accepted"] == 1
        assert UID + "4" in {r["record_id"] for r in s._get(base)["records"]}
        a = s._get(f"{base}/{UID}4/analysis")
        assert a["beams"][0]["layers"][7]["status"] == "missing" and a["overall"]["spots_missing"] == 149
        # 重建要 GPU：準備時就拒絕不是這份計畫的記錄
        dc = f"/api/v1/studies/{s.study_id}/dosecalc"
        with pytest.raises(RuntimeError, match="NO_RECORD"):
            s._post(dc, {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "treatment_record_sop": "1.2.3"})
        with pytest.raises(RuntimeError, match="BAD_RECORD"):
            s._post(dc, {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "treatment_record_sop": 7})


def test_partial_record_compares_with_recorded_beams_only(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """記錄只照了一個射束：比較的參考只取計畫重算裡那個射束（流程測試引擎，確定性 → 照計畫照的那一個射束完全一樣）。
    自己的資料庫根目錄：不動模組共用的那一份（清單測試數記錄）。"""
    root = tmp_path / "lib"
    case = synth_plan.build(root, ion=True)
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    e = case.expected
    plan_path = next(Path(case.root).rglob("RP.synthPBS.dcm"))
    write(case, plan_path, UID + "7", RecordPerturbation(beams=(1,)), name="RR.beam1.dcm", series_number=909)
    with Session(library_root=str(root), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        dc = f"/api/v1/studies/{s.study_id}/dosecalc"
        body = {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "engine": "pipeline-test", "grid": "ct"}
        planned = s._post(dc, body)
        part = s._post(dc, {**body, "treatment_record_sop": UID + "7"})
        assert part["summary"]["treatment_record"]["beams"] == [1]
        assert part["summary"]["treatment_record"]["beams_not_recorded"] == [2]
        for j in (planned, part):
            assert _wait(s, j["job_id"], 240)["status"] == "done"
        cmp = s._post(f"{dc}/{part['job_id']}/delivery-comparison", {"reference_job_id": planned["job_id"]})
        assert cmp["conditions"]["reference_beams"] == [1]
        gamma = next(i for i in cmp["items"] if i["item"] == "gamma")
        assert gamma["value"] == pytest.approx(100.0), "同一個射束、同一個引擎：γ 全過（跟整個計畫比會大片不過）"
    from rtgaia_core.api.routes_treatment_records import reference_beams

    per = {1: 0, 2: 0}
    assert reference_beams({"beams": [1, 2], "beams_not_recorded": []}, per) == (None, [])
    assert reference_beams({"beams": [2], "beams_not_recorded": [1]}, per) == ([2], [])
    assert reference_beams({"beams": [3], "beams_not_recorded": [1, 2]}, per)[1], "計畫重算沒有射束 3 的劑量"


@pytest.mark.skipif(not (_GPU["ready"] and _TOPAS["ready"]), reason="GPU 不能用")
def test_reconstruct_delivered_dose_and_compare(library, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """漏照 G090 最深的一層：重建劑量比計畫重算少（那一層約佔整個計畫的一成），比較端點給 γ 與 DVH；
    照計畫照的記錄重建出來跟計畫重算在統計雜訊內一致。"""
    case, root, _later = library
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    _share_proton_tables(tmp_path / "data")
    e = case.expected
    plan_sop = e["ion_plan_sop_instance_uid"]
    with Session(library_root=str(root), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        dc = f"/api/v1/studies/{s.study_id}/dosecalc"
        body = {"plan_sop_uid": plan_sop, "engine": "gpu", "histories": 400_000, "grid": "ct", "calc_spacing_mm": 4,
                "density_overrides": False}  # fmt: skip
        planned = s._post(dc, body)
        with pytest.raises(RuntimeError, match="NOT_RECONSTRUCTION"):
            s._post(f"{dc}/{planned['job_id']}/delivery-comparison", {})
        nominal = s._post(dc, {**body, "treatment_record_sop": UID + "1"})
        drop = s._post(dc, {**body, "treatment_record_sop": [UID + "5"]})
        rec = nominal["summary"]["treatment_record"]
        assert rec["sop_instance_uids"] == [UID + "1"] and rec["beams"] == [1, 2] and rec["fraction"] == 1
        assert nominal["summary"]["plan_label"].endswith("delivered fx1")
        assert [b["spots"] for b in nominal["summary"]["beams"]] == [8 * 149, 8 * 149]
        for j in (planned, nominal, drop):
            assert _wait(s, j["job_id"], 900)["status"] == "done"
        cmp_nominal = s._post(f"{dc}/{nominal['job_id']}/delivery-comparison", {})
        assert cmp_nominal["reference_job_id"] == planned["job_id"] and cmp_nominal["kind"] == "delivered_vs_planned"
        gamma = next(i for i in cmp_nominal["items"] if i["item"] == "gamma")
        assert gamma["label"] and gamma["value"] is not None
        strict = {"gamma": {"dose_pct": 1.0, "dta_mm": 1.0}}
        cmp_drop = s._post(f"{dc}/{drop['job_id']}/delivery-comparison",
                           {"reference_job_id": planned["job_id"], "criteria": strict})
        g_drop = next(i for i in cmp_drop["items"] if i["item"] == "gamma")
        assert "1" in g_drop["label"] and g_drop["value"] < gamma["value"]
        row = next(j for j in s._get(dc)["jobs"] if j["job_id"] == nominal["job_id"])
        assert row["delivery_comparison"]["reference_job_id"] == planned["job_id"]
    data = tmp_path / "data" / "dosecalc"
    d_plan = np.nan_to_num(CalcResult.read(data / planned["job_id"] / "out").dose_gy)
    d_nom = np.nan_to_num(CalcResult.read(data / nominal["job_id"] / "out").dose_gy)
    hi = d_plan > 0.5 * d_plan.max()
    d_drop = np.nan_to_num(CalcResult.read(data / drop["job_id"] / "out").dose_gy)
    assert float(d_nom[hi].mean() / d_plan[hi].mean()) == pytest.approx(1.0, abs=0.02)
    assert 0.8 < float(d_drop[hi].mean() / d_plan[hi].mean()) < 0.97
