"""質子劑量驗算的流程（流程測試引擎，不要 GPU）：選項（劑量的量、RBE）的檢查 → 載回成 Gy(RBE) 的劑量（DoseType
EFFECTIVE）＋ LETd 圖（不是劑量）→ 存成 RTDOSE（EFFECTIVE、衍生說明寫 RBE）→ 結構的 LET 統計 → 驗算報告（質子的
等中心點劑量）→ 驗證 CT 上重算 → 重新計畫的觸發範本。另外是 LET 統計與觸發判定的數學。"""

from __future__ import annotations

import io
import time
from pathlib import Path

import numpy as np
import pydicom
import pytest
from rtgaia_core import let_stats as ls
from rtgaia_core import replan_triggers as rt
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_plan


@pytest.fixture(scope="module")
def case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("synth-proton-workflow"), ion=True)


@pytest.fixture
def env(tmp_path: Path, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")


def _selection(case, verification: bool = True) -> dict:  # type: ignore[no-untyped-def]
    e = case.expected
    return {
        "image_series_uids": [e["ct_series_instance_uid"],
                              *([e["verification_ct_series_instance_uid"]] if verification else [])],
        "plan_uids": [e["ion_plan_series_instance_uid"], e["plan_series_instance_uid"]],
        "dose_uids": [e["ion_tps_dose_series_instance_uid"]],
        "structure_set_uids": [e["rtstruct_series_instance_uid"]],
    }  # fmt: skip


def _wait(s: Session, base: str, job_id: str, timeout: float = 240.0) -> dict:
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        assert time.time() < deadline, row
        time.sleep(0.2)


def _download(s: Session, saved: dict) -> pydicom.Dataset:
    deadline = time.time() + 60
    while (j := s._get(f"/api/v1/jobs/{saved['job_id']}"))["status"] not in ("done", "failed"):
        assert time.time() < deadline
        time.sleep(0.1)
    assert j["status"] == "done", j
    raw = s._client.get(f"/api/v1/jobs/{saved['job_id']}/download", headers=s._headers).content
    return pydicom.dcmread(io.BytesIO(raw))


def test_options_are_checked(case, env) -> None:  # type: ignore[no-untyped-def]
    e = case.expected
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case, verification=False), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        body = {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "engine": "pipeline-test", "grid": "ct"}
        with pytest.raises(RuntimeError, match="BAD_DOSE_QUANTITY"):
            s._post(base, {**body, "dose_quantity": "to bone"})
        for bad in (True, 0.9, 2.0, "1.1"):
            with pytest.raises(RuntimeError, match="BAD_RBE"):
                s._post(base, {**body, "rbe": bad})
        with pytest.raises(RuntimeError, match="PROTON_ONLY_OPTIONS"):
            s._post(base, {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test", "rbe": 1.1})
        job = s._post(base, body)
        summ = job["summary"]
        assert summ["particle"] == "proton" and summ["rbe"] == 1.1 and summ["dose_quantity"] == "to water"
        assert summ["tps_dose_series_id"], "病例裡有參照這份 Ion Plan 的 TPS 劑量（EFFECTIVE）"
        phys = s._post(base, {**body, "rbe": 1.0, "dose_quantity": "to medium"})["summary"]
        assert phys["rbe"] == 1.0 and phys["dose_quantity"] == "to medium"


def test_load_export_let_stats_and_report(case, env) -> None:  # type: ignore[no-untyped-def]
    e = case.expected
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case, verification=False), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        job = s._post(base, {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "engine": "pipeline-test", "grid": "tps"})
        assert _wait(s, base, job["job_id"])["status"] == "done"
        loaded = s._post(f"{base}/{job['job_id']}/load", {})["results"]
        total = loaded[0]
        assert total["dose_type"] == "EFFECTIVE" and "RBE 1.1" in total["text"]
        letd = next(r for r in loaded if r["quantity"] == "letd")
        layers = {x["contentRef"]: x for x in s.state["layers"]}
        assert layers[letd["series_id"]]["kind"] == "letd" and layers[letd["series_id"]]["visible"] is False
        assert layers[letd["series_id"]]["params"]["units"] == "KEV_UM"
        assert layers[total["series_id"]]["params"]["rbe"] == 1.1
        sources = s._get(f"/api/v1/studies/{s.study_id}/dose-ops/sources")["sources"]
        assert letd["series_id"] not in [x["series_id"] for x in sources], "LETd 不是劑量：不能當運算元"
        with pytest.raises(RuntimeError, match="NOT_DOSE"):
            s._post(f"/api/v1/dose/{letd['series_id']}/save", {"purpose": "download"})
        ds = _download(s, s._post(f"/api/v1/dose/{total['series_id']}/save", {"purpose": "download"}))
        assert ds.DoseType == "EFFECTIVE" and ds.DoseUnits == "GY"
        assert "RBE 1.1 (constant, ICRU 78), Gy(RBE)" in ds.DerivationDescription
        assert "(demo)" in ds.DerivationDescription and "dose to water" in ds.DerivationDescription
        assert ds.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID == e["ion_plan_sop_instance_uid"]
        # LET 統計：每個結構、劑量門檻以上
        with pytest.raises(RuntimeError, match="BAD_THRESHOLD"):
            s._post(f"{base}/{job['job_id']}/let-stats", {"dose_threshold_gy": -1})
        st = s._post(f"{base}/{job['job_id']}/let-stats", {})
        rows = {r["name"]: r for r in st["structures"]}
        ptv = rows["PTV_60"]
        assert ptv["role"] == "target" and ptv["voxels_above"] > 0 and 1.0 <= ptv["letd_mean"] <= 4.0
        assert ptv["letd_median"] <= ptv["letd_l2"] <= ptv["letd_max"] + 1e-9
        assert len(ptv["lvh_pct"]) == len(st["lvh_edges_kev_um"]) and ptv["lvh_pct"][0] == pytest.approx(100.0)
        assert st["dose_threshold_kind"] == "fraction_of_max"
        st2 = s._post(f"{base}/{job['job_id']}/let-stats", {"dose_threshold_gy": 1.0})
        assert st2["dose_threshold_gy"] == 1.0
        row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job["job_id"])
        assert row["let_stats"]["dose_threshold_gy"] == 1.0
        # 驗算報告：質子的等中心從 Ion Plan 來；條件寫 RBE 與兩邊的 DoseType
        r = s._post(f"{base}/{job['job_id']}/report", {})
        assert r["points"] and r["points"][0]["name"] in ("G090", "G270")
        assert r["conditions"]["particle"] == "proton" and r["conditions"]["rbe"] == 1.1
        assert r["conditions"]["dose_type"] == "EFFECTIVE" and r["conditions"]["tps_dose_type"] == "EFFECTIVE"
        # 物理劑量（RBE 1）：PHYSICAL、有提醒；報告說明兩邊的 DoseType 不一樣
        phys = s._post(base, {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "engine": "pipeline-test",
                              "grid": "tps", "rbe": 1.0})  # fmt: skip
        assert _wait(s, base, phys["job_id"])["status"] == "done"
        p_total = s._post(f"{base}/{phys['job_id']}/load", {})["results"][0]
        assert p_total["dose_type"] == "PHYSICAL" and "(physical)" in p_total["text"]
        assert any("物理劑量" in w for w in p_total["warnings"])
        rp = s._post(f"{base}/{phys['job_id']}/report", {})
        assert any("EFFECTIVE" in x and "PHYSICAL" in x for x in rp["explanations"])
        assert np.isclose(p_total["summary"]["max_gy"] * 1.1, total["summary"]["max_gy"], rtol=1e-4)


def test_robustness_layers_match_nominal_dose_type(case, env) -> None:  # type: ignore[no-untyped-def]
    """穩健性情境載回的劑量跟標稱的載入同一種 DoseType（質子 Gy(RBE) ＝ EFFECTIVE）、名稱也寫 RBE。"""
    e = case.expected
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case, verification=False), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        for rbe, kind in ((1.1, "EFFECTIVE"), (1.0, "PHYSICAL")):
            job = s._post(base, {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "engine": "pipeline-test",
                                 "grid": "tps", "rbe": rbe,
                                 "robustness": {"scenarios": [{"setup_mm": [3, 0, 0]}]}})  # fmt: skip
            assert _wait(s, base, job["job_id"])["status"] == "done"
            nominal = s._post(f"{base}/{job['job_id']}/load", {})["results"][0]
            s._post(f"{base}/{job['job_id']}/robustness", {"prescription_gy": 1.0})
            layers = [s._post(f"{base}/{job['job_id']}/robustness/load", {"kind": k})["results"][0]
                      for k in ("voxel_min", "worst")]  # fmt: skip
            suffix = "(RBE 1.1)" if rbe > 1 else "(physical)"
            for r in (nominal, *layers):
                assert r["dose_type"] == kind and suffix in r["text"], r
            ds = _download(s, s._post(f"/api/v1/dose/{layers[0]['series_id']}/save", {"purpose": "download"}))
            assert ds.DoseType == kind
            assert ("Gy(RBE)" in ds.DerivationDescription) == (rbe > 1)


def test_verification_ct_and_replan_triggers(case, env) -> None:  # type: ignore[no-untyped-def]
    e = case.expected
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        tpls = s._get(f"{base}/replan-templates")
        assert [t["template_id"] for t in tpls["templates"]] == list(rt.TEMPLATE_IDS)
        names = {x["structure_id"]: x["name"] for x in tpls["structures"]}
        roles = {names[k]: v for k, v in tpls["roles"].items()}
        assert roles["PTV_60"]["role"] == "target", "沒有 CTV：PTV 當靶區"
        assert roles["SpinalCord"] == {"role": "oar", "priority": 1, "metric": "max", "source": "name"}
        assert roles["Lt Parotid"]["priority"] == 2 and roles["Lt Parotid"]["metric"] == "mean"
        assert roles["BODY"]["role"] == "ignore"
        vct = next(x["contentRef"] for x in s.state["layers"]
                   if x["kind"] == "image" and "verification" in str(x.get("label") or "").lower())  # fmt: skip
        body = {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "engine": "pipeline-test", "grid": "ct"}
        nominal = s._post(base, body)
        verif = s._post(base, {**body, "image_series_id": vct})
        assert nominal["summary"]["daily_image"] is None
        assert verif["summary"]["daily_image"]["registration"] == "same_frame"
        assert verif["summary"]["ct_series_id"] != vct, "計畫 CT 是主影像，不是同一個空間的驗證 CT"
        for j in (nominal, verif):
            assert _wait(s, base, j["job_id"])["status"] == "done"
        url = f"{base}/{verif['job_id']}/triggers"
        with pytest.raises(RuntimeError, match="BAD_TEMPLATE"):
            s._post(url, {"template_id": "nope"})
        with pytest.raises(RuntimeError, match="BAD_ROLES"):
            s._post(url, {"template_id": "generic", "roles": {"x": {"role": "boss"}}})
        with pytest.raises(RuntimeError, match="BAD_REFERENCE"):
            s._post(url, {"template_id": "generic", "reference": verif["job_id"]})
        ev = s._post(url, {"template_id": "emory-vct-2022"})
        assert ev["reference"]["kind"] == "job" and ev["reference"]["job_id"] == nominal["job_id"]
        assert ev["method"] == "rigid" and ev["template"]["template_id"] == "emory-vct-2022"
        ptv = next(r for r in ev["results"] if r["name"] == "PTV_60")
        assert ptv["metric"] == "D95" and ptv["status"] in ("ok", "trigger")
        assert ev["overall"] == ("replan" if ptv["status"] == "trigger" else "none")
        # 處方 60 Gy（RT Ion Plan）：流程測試的劑量遠低於處方 → 對處方的條件兩邊都不過（不算這次的變化）
        cord = {k: {"role": "ignore"} for k, v in names.items() if v == "SpinalCord"}
        mayo = s._post(url, {"template_id": "mayo-hn-2020", "reference": "tps", "roles": cord})
        assert mayo["prescription_gy"] == 60.0 and mayo["reference"]["kind"] == "tps"
        d95 = next(r for r in mayo["results"] if r["criterion"] == "ctv_d95_rx")
        assert d95["status"] == "nominal_fails"
        assert all(r["name"] != "SpinalCord" for r in mayo["results"]), "使用者把脊髓設成不評估"
        assert any("TPS" in n for n in mayo["notes"])
        row = next(j for j in s._get(base)["jobs"] if j["job_id"] == verif["job_id"])
        assert row["triggers"]["template"]["template_id"] == "mayo-hn-2020"
        plain = s._post(f"{base}/{nominal['job_id']}/triggers", {"template_id": "generic", "reference": "tps"})
        assert plain["method"] == "planning_ct" and any("計畫 CT" in n for n in plain["notes"])


# ── 數學 ──────────────────────────────────────────────────────────────────────


def test_let_stats_maths() -> None:
    dose = np.array([0.5, 2.0, 2.0, 4.0, np.nan])
    letd = np.array([9.0, 1.0, 3.0, 5.0, 2.0])
    st = ls.structure_stats(dose, letd, threshold_gy=1.0)
    assert st["voxels"] == 5 and st["voxels_above"] == 3 and st["above_fraction"] == pytest.approx(0.6)
    assert st["letd_mean"] == pytest.approx(3.0) and st["letd_median"] == pytest.approx(3.0)
    assert st["letd_dose_weighted"] == pytest.approx((2 * 1 + 2 * 3 + 4 * 5) / 8.0)
    assert st["letd_max"] == 5.0 and st["dlet_mean"] == pytest.approx((2 + 6 + 20) / 3)
    assert st["v_letd_pct"]["2"] == pytest.approx(200 / 3) and st["v_letd_pct"]["4"] == pytest.approx(100 / 3)
    assert ls.lvh(np.array([1.0, 3.0, 5.0]), np.array([0.0, 2.0, 4.0, 6.0])) == [100.0, 66.667, 33.333, 0.0]
    empty = ls.structure_stats(dose, letd, threshold_gy=10.0)
    assert empty["letd_mean"] is None and empty["voxels_above"] == 0


def test_trigger_maths() -> None:
    d = np.linspace(50.0, 60.0, 1001)
    m = rt.metrics(d, voxel_cc=0.001, rx_gy=55.0)
    assert m["D95"] == pytest.approx(50.5) and m["D99"] == pytest.approx(50.1) and m["mean"] == pytest.approx(55.0)
    assert m["max"] == pytest.approx(60.0 - 0.01 * 29), "D0.03cc：最高的 30 個 0.001 cc 體素"
    assert m["V100"] == pytest.approx(50.0, abs=0.1)
    tpl = {"criteria": [
        {"id": "d95", "role": "target", "metric": "D95", "test": "decrease", "limit": 3.0, "action": "replan"},
        {"id": "rx", "role": "target", "metric": "D95", "test": "below_rx", "limit": 100.0, "action": "replan"},
        {"id": "v", "role": "target", "metric": "V100", "test": "below", "limit": 90.0, "action": "replan"},
        {"id": "oar", "role": "oar", "priorities": [1], "metric": "key", "test": "increase", "limit": 5.0,
         "action": "review"},
    ]}  # fmt: skip
    nominal_t = {"D95": 60.0, "V100": 95.0}
    roles = {"t": {"role": "target", "risk": "high"}, "o": {"role": "oar", "priority": 1, "metric": "max"},
             "o2": {"role": "oar", "priority": 2, "metric": "max"}}  # fmt: skip
    ok = rt.evaluate(tpl, [
        {"structure_id": "t", "name": "CTV", "nominal": nominal_t, "verification": {"D95": 58.5, "V100": 92.0}},
        {"structure_id": "o", "name": "Cord", "nominal": {"max": 40.0}, "verification": {"max": 41.0}},
        {"structure_id": "o2", "name": "Parotid", "nominal": {"max": 20.0}, "verification": {"max": 30.0}},
    ], roles, plan_rx_gy=58.0)  # fmt: skip
    assert ok["overall"] == "none" and ok["triggered"] == 0
    assert [r["status"] for r in ok["results"]] == ["ok", "ok", "ok", "ok"], "優先級 2 的腮腺不在這條條件裡"
    bad = rt.evaluate(tpl, [
        {"structure_id": "t", "name": "CTV", "nominal": {"D95": 59.5, "V100": 95.0},
         "verification": {"D95": 57.5, "V100": 85.0}},
        {"structure_id": "o", "name": "Cord", "nominal": {"max": 40.0}, "verification": {"max": 42.5}},
    ], roles, plan_rx_gy=60.0)  # fmt: skip
    st = {r["criterion"]: r["status"] for r in bad["results"]}
    assert st == {"d95": "trigger", "rx": "nominal_fails", "v": "trigger", "oar": "trigger"}
    assert bad["overall"] == "replan" and bad["results"][0]["change_pct"] == pytest.approx(-3.36)
    floor = rt.evaluate(tpl, [{"structure_id": "o", "name": "Cord", "nominal": {"max": 1.0},
                               "verification": {"max": 1.2}}], roles, plan_rx_gy=60.0)  # fmt: skip
    assert floor["results"][0]["status"] == "ok", "+20% 但只多 0.2 Gy（< 處方的 1%）"
    part = rt.evaluate(tpl, [{"structure_id": "t", "name": "CTV", "nominal": nominal_t, "partial": True,
                              "verification": {"D95": 10.0, "V100": 1.0}}], roles, plan_rx_gy=60.0)  # fmt: skip
    assert {r["status"] for r in part["results"]} == {"na"} and part["overall"] == "none"


def test_role_suggestions() -> None:
    def row(sid: str, name: str, roi: str = "ORGAN", **kw):  # type: ignore[no-untyped-def]
        from rtgaia_dosecalc.planning import goals as gl
        from rtgaia_dosecalc.planning import templates as tp

        return {"structure_id": sid, "name": name, "roi_type": roi, "standard_name": tp.standard_name(name),
                "target_kind": tp.target_kind(name), "dose_in_name_gy": gl.dose_from_name(name), **kw}

    rows = [row("a", "CTV_7000", "CTV"), row("b", "CTV_5600", "CTV"), row("c", "PTV_7000", "PTV"),
            row("d", "Brainstem"), row("e", "Parotid_L"), row("f", "SpinalCord_PRV05"), row("g", "Couch", "SUPPORT"),
            row("h", "Weird")]  # fmt: skip
    r = rt.suggest_roles(rows, plan_rx_gy=70.0)
    assert r["a"] == {"role": "target", "risk": "high", "rx_gy": 70.0, "source": "name"}
    assert r["b"]["risk"] == "standard" and r["b"]["rx_gy"] == 56.0
    assert r["c"]["role"] == "ignore", "有 CTV 時 PTV 只是報告用"
    assert r["d"]["priority"] == 1 and r["d"]["metric"] == "max" and r["e"]["metric"] == "mean"
    assert r["f"]["priority"] == 2, "PRV 比器官本身低一級"
    assert r["g"]["role"] == "ignore" and r["h"] == {"role": "oar", "priority": 3, "metric": "mean",
                                                       "source": "default"}  # fmt: skip
    user, why = rt.check_roles({"h": {"role": "target", "rx_gy": 50}})
    assert why == [] and rt.merge_roles(r, user)["h"] == {"role": "target", "rx_gy": 50.0, "source": "user",
                                                          "risk": "high"}  # fmt: skip
    assert rt.check_roles({"h": {"role": "oar", "priority": 7}})[0] is None
