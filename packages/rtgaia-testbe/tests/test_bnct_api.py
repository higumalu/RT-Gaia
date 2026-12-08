"""BNCT（研究用）的 API 來回：參數組、引擎、病例的結構、血硼的預覽、候選方向、計畫存成病例資料、計算工作
（合成的示範分量圖 → 後處理）、照射當天只重算後處理、載入劑量、匯出 RTDOSE（EFFECTIVE）、報告。

合成病例（`synth_plan`）：水假體、PTV_60（原點、半徑 30 mm）、SpinalCord、Lt Parotid（(60, 0, 40)）、BODY。
射束從病人左側進來（機架 90°），PTV 當腫瘤、腮腺當黏膜類（測試用）。
"""

from __future__ import annotations

import io
import time

import pydicom
import pytest
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_plan


@pytest.fixture(scope="module")
def case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("synth-bnct"))


@pytest.fixture
def env(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))


def _selection(case) -> dict:  # type: ignore[no-untyped-def]
    e = case.expected
    return {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["plan_series_instance_uid"]],
            "structure_set_uids": [e["rtstruct_series_instance_uid"]]}  # fmt: skip


def _plan(sid: dict[str, str], **kw) -> dict:  # type: ignore[no-untyped-def]
    return {
        "target_structure_id": sid["PTV_60"],
        "structures": [{"structure_id": sid["Lt Parotid"], "tissue": "mucosa"},
                       {"structure_id": sid["SpinalCord"], "tissue": "normal"}],
        "beam": {"mode": "angles", "gantry_deg": 90, "couch_deg": 0, "aperture_mm": 120, "gap_mm": 50},
        "boron": {"samples": [{"time_min": 118, "ppm": 24.0, "role": "pre", "method": "ICP-AES"},
                              {"time_min": 142, "ppm": 27.0, "role": "post", "method": "ICP-AES"}],
                  "planning_ppm": 25},
        "tumour": {"ratio_source": "pet", "pet_tn": 3.4, "pet_reference": "contralateral subcutaneous tissue"},
        "prescription": {"structure_id": sid["PTV_60"], "metric": "d80", "dose_gy_eq": 20},
        "constraints": [{"structure_id": sid["Lt Parotid"], "metric": "max", "limit_gy_eq": 12}],
        "calc_spacing_mm": 5,
        **kw,
    }  # fmt: skip


def _wait(s: Session, base: str, job_id: str, timeout: float = 120.0) -> dict:
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(f"{base}/jobs")["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        if time.time() > deadline:
            raise TimeoutError(row)
        time.sleep(0.3)


def test_catalogue_endpoints(case, env) -> None:  # type: ignore[no-untyped-def]
    with Session(library_root=str(case.root.parent), user="dr") as s:
        sets = s._get("/api/v1/bnct/parameter-sets")
        assert sets["default"] == "taipei-vgh-2023" and len(sets["sets"]) == 4
        assert all(p["sources"] for p in sets["sets"])
        eng = s._get("/api/v1/bnct/engines")
        by = {e["name"]: e for e in eng["engines"]}
        assert by["synthetic"]["ready"] and by["synthetic"]["demo"]
        assert eng["default_boron_method"] == "mean_pre_post"


def test_bnct_round_trip(case, env) -> None:  # type: ignore[no-untyped-def]
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/bnct"
        ctx = s._get(f"{base}/context")
        assert ctx["has_ct"]
        tissue = {x["name"]: x["tissue"] for x in ctx["structures"]}
        assert tissue["PTV_60"] == "tumour"
        sid = {x["name"]: x["structure_id"] for x in ctx["structures"]}
        # 血硼的預覽
        eff = s._post(f"{base}/boron", {"boron": _plan(sid)["boron"]})
        assert eff["ppm"] == pytest.approx(25.5) and eff["method"] == "mean_pre_post"
        with pytest.raises(RuntimeError, match="BAD_BORON"):
            s._post(f"{base}/boron", {"boron": {"method": "guess"}})
        # 計畫的檢查
        with pytest.raises(RuntimeError, match="BAD_BNCT_PLAN"):
            s._post(f"{base}/jobs", {"plan": {**_plan(sid), "parameter_set_id": "nope"}})
        with pytest.raises(RuntimeError, match="BAD_BNCT_PLAN"):
            s._post(f"{base}/jobs", {"plan": {**_plan(sid), "beam": {"mode": "entry"}}})
        from rtgaia_dosecalc.bnct import engine as bnct_engine

        if not bnct_engine.status()["ready"]:  # 引擎（docker、Geant4 資料）裝好的機器上可以選
            with pytest.raises(RuntimeError, match="ENGINE_NOT_READY"):
                s._post(f"{base}/jobs", {"plan": {**_plan(sid), "engine": "g4bnct"}})
        # 候選方向：腫瘤在中間，每個方向都差不多深；排序有東西、沒有碰撞的在前
        d = s._post(f"{base}/directions", {"plan": _plan(sid)})
        assert d["candidates"] and not d["candidates"][0]["collision"]
        assert 60 < d["candidates"][0]["depth_mm"] < 110
        # 計畫存成病例資料（種類 bnct），用 id 送計算
        item = s._post(f"/api/v1/studies/{s.study_id}/planning/items",
                       {"kind": "bnct", "name": "BNCT 1", "body": _plan(sid)})  # fmt: skip
        assert item["body"]["tumour"]["ratio"] == pytest.approx(3.4)
        assert item["body"]["boron"]["method"] == "mean_pre_post"
        with pytest.raises(RuntimeError, match="BAD_BNCT_PLAN"):
            s._post(f"/api/v1/studies/{s.study_id}/planning/items", {"kind": "bnct", "body": {"x": 1}})
        listed = s._get(f"/api/v1/studies/{s.study_id}/planning/items", kind="bnct")["items"]
        assert [x["item_id"] for x in listed] == [item["item_id"]]
        job = s._post(f"{base}/jobs", {"name": "t1", "plan_item_id": item["item_id"]})
        summ = job["summary"]
        assert summ["demo"] and summ["engine"] == "synthetic" and summ["target"] == "PTV_60"
        beam = summ["beam"]
        assert beam["direction_lps"][0] == pytest.approx(-1.0, abs=1e-6), "機架 90°：射源在病人左（+x），往 −x 照"
        assert beam["entry_lps"][0] > 80 and beam["depth_mm"] > 80
        row = _wait(s, base, job["job_id"])
        assert row["status"] == "done", row.get("error")
        r = row["bnct"]
        assert r["blood_ppm"] == pytest.approx(25.5)
        assert r["exposure"]["monitor"] > 0 and r["exposure"]["limiting"]
        st = {x["name"]: x for x in r["structures"]}
        assert st["PTV_60"]["ratio"] == pytest.approx(3.4) and st["PTV_60"]["cbe"] == 3.8
        assert st["Lt Parotid"]["cbe"] == 4.9 and st["Lt Parotid"]["max_gy_eq"] <= 12.0 + 1e-6
        assert "dvh" not in st["PTV_60"], "工作列只存摘要"
        # 照射當天：血硼 30 ppm → 只重算後處理；照射量變少（但比 25.5/30 少）
        day = s._post(f"{base}/jobs/{job['job_id']}/evaluate", {"blood_ppm_override": 30.0})
        assert day["blood_ppm"] == 30.0 and day["boron"]["method"] == "override"
        ratio = day["exposure"]["monitor"] / r["exposure"]["monitor"]
        assert 25.5 / 30.0 < ratio < 1.0
        assert day["correction_table"] and day["structures"][0]["dvh"]
        same = {"exposure_mu": r["exposure"]["monitor"], "parameter_set_id": "japan-neucure-jhn002"}
        fixed = s._post(f"{base}/jobs/{job['job_id']}/evaluate", same)
        assert fixed["exposure"]["fixed"] and fixed["parameter_set"]["set_id"] == "japan-neucure-jhn002"
        with pytest.raises(RuntimeError, match="BAD_OVERRIDES"):
            s._post(f"{base}/jobs/{job['job_id']}/evaluate", {"blood_ppm_override": -1})
        # 載入：總加權劑量、四個加權分量、物理劑量、不確定度
        loaded = s._post(f"{base}/jobs/{job['job_id']}/load", {})
        texts = [x["text"] for x in loaded["results"]]
        assert len(texts) == 7 and texts[0].endswith("BNCT Gy-Eq")
        total = loaded["results"][0]
        assert total["dose_type"] == "EFFECTIVE" and total["summary"]["max_gy"] > 0
        assert any("研究用" in w or "research" in w.lower() for w in total["warnings"])
        assert loaded["results"][-1]["quantity"] == "uncertainty"
        assert set(next(j for j in s._get(f"{base}/jobs")["jobs"] if j["job_id"] == job["job_id"])["loaded"]) == {
            x["series_id"] for x in loaded["results"]}
        # 匯出 RTDOSE：EFFECTIVE、沒有參照 RTPLAN、DerivationDescription 寫參數組與血硼
        exp = s._post(f"{base}/jobs/{job['job_id']}/export", {"component": "total"})
        done = None
        for _ in range(200):
            done = s._get(f"/api/v1/jobs/{exp['job_id']}")
            if done["status"] in ("done", "failed"):
                break
            time.sleep(0.1)
        assert done and done["status"] == "done", done
        blob = s._client.get(f"/api/v1/jobs/{exp['job_id']}/download", headers=s._headers)
        assert blob.status_code == 200
        ds = pydicom.dcmread(io.BytesIO(blob.content))
        assert ds.DoseType == "EFFECTIVE" and ds.DoseUnits == "GY" and "ReferencedRTPlanSequence" not in ds
        # 沒有 RT Plan 物件：PLAN_OVERVIEW ＋ 計畫概要（PS3.3 C.8.8.3），參照算劑量的 CT
        assert ds.DoseSummationType == "PLAN_OVERVIEW" and done["summation_type"] == "PLAN_OVERVIEW"
        ov = ds.PlanOverviewSequence[0]
        assert ov.RTPlanLabel.startswith("BNCT-") and ov.NumberOfFractionsIncluded == 1
        assert len(ov.ReferencedImageSequence) > 0
        from rtgaia_core.rtdose_export import conformance_problems

        assert conformance_problems(ds) == []
        assert "Taipei Veterans General 2023" in ds.DerivationDescription and "blood boron" in ds.DerivationDescription
        with pytest.raises(RuntimeError, match="BAD_COMPONENT"):
            s._post(f"{base}/jobs/{job['job_id']}/export", {"component": "x"})
        # 報告
        rep = s._get(f"{base}/jobs/{job['job_id']}/report")
        assert rep["kind"] == "bnct-report" and rep["demo"] and len(rep["labels"]) == 2
        assert rep["parameter_set"]["sources"] and rep["assumptions"] and rep["correction_table"]
        text = s._client.get(f"{base}/jobs/{job['job_id']}/report", params={"format": "text"}, headers=s._headers)
        assert text.status_code == 200 and "Same-day correction" in text.text and "PTV_60" in text.text
