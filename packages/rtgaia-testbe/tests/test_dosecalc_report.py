"""劑量驗算報告：重算劑量對 TPS 劑量的 γ、DVH 指標差、高劑量區比值、點劑量、不確定度、條件 → 每項判定與整體結論；
門檻可以改、不合理的拒絕；報告存在工作裡、病例裡其他人看得到並簽核（重新產生後要重簽）。"""

from __future__ import annotations

import time

import numpy as np
import pytest
from rtgaia_core import dosecalc_report as rep
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_plan


def test_criteria_defaults_and_validation() -> None:
    c, p = rep.check_criteria(None)
    assert p == [] and c == rep.DEFAULT_CRITERIA
    c, p = rep.check_criteria({"gamma": {"dose_pct": 2, "dta_mm": 2}, "dvh": {"target_pct": 2}})
    assert p == [] and c["gamma"]["dose_pct"] == 2.0 and c["dvh"]["target_pct"] == 2.0 and c["dvh"]["oar_gy"] == 0.5
    assert rep.check_criteria({"gamma": {"dose_pct": 50}})[1]
    assert rep.check_criteria({"gamma": {"pass_min_pct": 80, "action_pct": 90}})[1]
    assert rep.check_criteria({"mean_ratio": {"low": 1.1, "high": 1.0}})[1]


def test_roles() -> None:
    assert rep.role_of({"roi_type": "PTV"}) == "target" and rep.role_of({"roi_type": "EXTERNAL"}) == "body"
    assert rep.role_of({"roi_type": "ORGAN"}) == "oar" and rep.role_of({"roi_type": "SUPPORT"}) is None
    assert rep.role_of({"roi_type": "ORGAN", "target_kind": "ptv"}) == "target"


def test_verdicts_from_a_known_difference() -> None:
    """同一份劑量乘 1.05：比值 1.05 → 不過；靶區 DVH 差 5% → 不過；γ 3%/2 mm 在均勻區不過。乘 1.01 → 都過（示範模型
    → 整體最多警告）。"""
    from rtgaia_core.dvh import DvhTarget
    from rtgaia_geom import Grid

    eye = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    g = Grid(size=(30, 30, 30), spacing=(2.0, 2.0, 2.0), origin=(-29.0, -29.0, -29.0), direction=eye,
             frame_of_reference_uid="1.2.3")  # fmt: skip
    c = np.arange(30) * 2.0 - 29.0
    zz, yy, xx = np.meshgrid(c, c, c, indexing="ij")
    tps = (60.0 * np.exp(-(xx**2 + yy**2 + zz**2) / (2 * 15.0**2))).astype(np.float32)
    block = (xx**2 + yy**2 + zz**2 <= 8.0**2).astype(np.uint8)
    target = DvhTarget("ptv", "PTV", (255, 0, 0), block, (0, 0, 0), g, np.eye(4))
    from rtgaia_core import gamma as gm

    for factor, want in ((1.05, "fail"), (1.01, "warn")):
        calc = tps * factor
        crit = gm.check_criteria({"dose_pct": 3.0, "dta_mm": 2.0, "threshold_pct": 10.0})[0]
        stats = gm.gamma_3d(tps, g, calc, g, np.eye(4), crit).stats
        r = rep.build(tps=tps, tps_grid=g, calc=calc, calc_grid=g, tps_to_primary=np.eye(4), calc_to_primary=np.eye(4),
                      structures=[(target, "target")], isocenters=[("AP", (0.0, 0.0, 0.0))], gamma_stats=stats,
                      uncertainty={"median_rel_50": 0.01}, conditions={"beam_model": {"demo": True}},
                      criteria=rep.DEFAULT_CRITERIA)  # fmt: skip
        items = {i["item"]: i for i in r["items"]}
        assert items["mean_ratio"]["value"] == pytest.approx(factor, abs=1e-3)
        assert r["dvh"][0]["metrics"][1]["diff_pct"] == pytest.approx((factor - 1) * 100, abs=0.05)
        assert r["points"][0]["diff_pct"] == pytest.approx((factor - 1) * 100, abs=0.05)
        assert r["overall"] == want, (factor, r["items"])
        if want == "warn":
            assert any("示範" in x for x in r["overall_reasons"])


def _wait(s: Session, base: str, job_id: str, timeout: float = 240.0) -> dict:
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        assert time.time() < deadline
        time.sleep(0.2)


def test_api_report_list_and_review(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    case = synth_plan.build(tmp_path / "case")
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["plan_series_instance_uid"]],
           "dose_uids": [e["tps_dose_series_instance_uid"]],
           "structure_set_uids": [e["rtstruct_series_instance_uid"]]}  # fmt: skip
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        job = s._post(base, {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test", "grid": "tps"})
        assert _wait(s, base, job["job_id"])["status"] == "done"
        with pytest.raises(RuntimeError, match="BAD_CRITERIA"):
            s._post(f"{base}/{job['job_id']}/report", {"criteria": {"gamma": {"dose_pct": 99}}})
        with pytest.raises(RuntimeError, match="NO_REPORT"):
            s._post(f"{base}/{job['job_id']}/report/review", {"decision": "approved"})
        r = s._post(f"{base}/{job['job_id']}/report", {})
        assert r["overall"] in ("pass", "warn", "fail")
        assert {i["item"] for i in r["items"]} >= {"gamma", "mean_ratio", "dvh"}
        names = {row["name"]: row for row in r["dvh"]}
        assert names["PTV_60"]["role"] == "target" and names["SpinalCord"]["role"] == "oar"
        assert names["BODY"]["role"] == "body" and r["points"], "等中心的點劑量"
        assert r["conditions"]["engine"] == "pipeline-test" and r["explanations"] is not None
        row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job["job_id"])
        assert row["report"]["generated_at"] == r["generated_at"]
        # 簽核：病例裡別的使用者（簽的人通常不是算的人）
        other = {**s._headers, "X-RTGaia-User": "boss"}
        lst = s._client.get(f"/api/v1/studies/{s.study_id}/dosecalc-reports", headers=other).json()["reports"]
        assert [x["job_id"] for x in lst] == [job["job_id"]] and lst[0]["requested_by"] == "dr"
        got = s._client.get(f"{base}/{job['job_id']}/report", headers=other).json()
        assert got["overall"] == r["overall"]
        rv = s._client.post(f"{base}/{job['job_id']}/report/review", headers=other,
                            json={"decision": "approved", "comment": "看過了"}).json()  # fmt: skip
        assert rv["by"] == "boss" and rv["decision"] == "approved"
        assert s._get(f"{base}/{job['job_id']}/report")["review"]["by"] == "boss"
        bad = s._client.post(f"{base}/{job['job_id']}/report/review", headers=other, json={"decision": "maybe"})
        assert bad.status_code == 422
        # 重新產生 → 簽核沒了
        r2 = s._post(f"{base}/{job['job_id']}/report", {"criteria": {"gamma": {"dose_pct": 5, "dta_mm": 3}}})
        assert "review" not in r2 and r2["criteria"]["gamma"]["dose_pct"] == 5.0
