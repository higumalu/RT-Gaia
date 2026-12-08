"""逆向計畫的最佳化工作（實驗用）：情境檢查、送出 → worker 子行程（GPU CCCS）→ 候選計畫（理想通量）→ 載回成暫存劑量；
做不到的硬限制要報告、不偷偷放寬。

GPU 的部分要 NVIDIA GPU ＋ CuPy ＋ OpenTOPAS 映像（物理表）；沒有就略過（CI 也是）。合成病例：水假體、PTV_60（半徑
30 mm 的球）、SpinalCord（後方 70 mm 的圓柱）、BODY；計畫的 AP、LAT、VMAT 弧 → 2 個靜態 ＋ 弧拆成的 9 個方向。
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc.engines import topas
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_plan

_GPU = gpumc.status()
_TOPAS = topas.status()
needs_gpu = pytest.mark.skipif(
    not (_GPU["ready"] and _TOPAS["ready"]), reason=f"GPU 不能用：{_GPU.get('reason') or _TOPAS.get('reason')}"
)


@pytest.fixture(scope="module")
def case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("synth-plan-jobs"))


@pytest.fixture
def env(tmp_path, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))


def _selection(case) -> dict:  # type: ignore[no-untyped-def]
    e = case.expected
    return {
        "image_series_uids": [e["ct_series_instance_uid"]],
        "plan_uids": [e["plan_series_instance_uid"]],
        "dose_uids": [e["tps_dose_series_instance_uid"]],
        "structure_set_uids": [e["rtstruct_series_instance_uid"]],
    }


def _goalset(s: Session, base: str, cord_max: float) -> dict:
    ctx = s._get(f"{base}/context")
    sid = {x["name"]: x["structure_id"] for x in ctx["structures"]}
    return {
        "fractions": 2,
        "prescription": [{"structure_id": sid["PTV_60"], "name": "PTV_60", "dose_gy": 60.0}],
        "goals": [
            {"structure": "PTV_60", "structure_id": sid["PTV_60"], "metric": "dose_at_volume", "op": ">=", "value": 60,
             "params": {"volume": 95}, "role": "objective", "priority": 1},
            {"structure": "PTV_60", "structure_id": sid["PTV_60"], "metric": "max", "op": "<=", "value": 64.2,
             "role": "objective", "priority": 2},
            {"structure": "SpinalCord", "structure_id": sid["SpinalCord"], "metric": "max", "op": "<=",
             "value": cord_max, "params": {"near_max_cc": 0}, "role": "constraint"},
            {"structure": "BODY", "structure_id": sid["BODY"], "metric": "max", "op": "<=", "value": 66,
             "role": "constraint"},
        ],
    }  # fmt: skip


def _wait(s: Session, base: str, job_id: str, timeout: float = 600.0) -> dict:
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(f"{base}/jobs")["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        if time.time() > deadline:
            raise TimeoutError(row)
        time.sleep(0.5)


def test_scenario_and_goalset_are_checked(case, env) -> None:  # type: ignore[no-untyped-def]
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        gs = _goalset(s, base, 30)
        with pytest.raises(RuntimeError, match="BAD_SCENARIO"):
            s._post(f"{base}/jobs", {"goalset": gs, "scenario": {"technique": "proton"}})
        with pytest.raises(RuntimeError, match="BAD_SCENARIO"):
            s._post(f"{base}/jobs", {"goalset": gs, "scenario": {"options": {"calc_spacing_mm": 1}}})
        # 放錯地方的欄位不再靜默略過（外部 Agent 把 candidates 放在最上層、model_id 放在機型裡）：說哪個、該放哪裡
        r = s._client.post(f"{base}/jobs", headers=s._headers, json={"goalset": gs, "scenario": {
            "technique": "vmat", "candidates": 1, "grid_mm": 4, "machine": {"model_id": "demo-6x"},
            "options": {"candidates": 1, "speed": "fast"}}})  # fmt: skip
        assert r.status_code == 422 and r.json()["detail"]["code"] == "BAD_SCENARIO", r.text
        why = " ".join(r.json()["detail"]["problems"])
        assert "scenario.candidates 是選項：要放在 scenario.options 裡" in why
        assert "不認得的欄位 scenario.grid_mm" in why
        assert "scenario.machine.model_id：射束模型要用 scenario.machine.beam_model_id" in why
        assert "不認得的欄位 scenario.options.speed" in why
        assert "scenario.options.candidates" not in why.replace("要放在 scenario.options 裡", ""), "options 裡的對"
        with pytest.raises(RuntimeError, match="NO_PRESCRIPTION"):
            s._post(f"{base}/jobs", {"goalset": {**gs, "prescription": []}, "scenario": {}})
        with pytest.raises(RuntimeError, match="BAD_GOALSET"):
            s._post(f"{base}/jobs", {"goalset": {"goals": [{"metric": "x"}]}, "scenario": {}})


def test_beams_from_a_clinical_arc() -> None:
    from rtgaia_core.planning_jobs import beams_from_plan
    from rtgaia_dosecalc.from_rtplan import read_delivery

    case = synth_plan.build(Path(tempfile.mkdtemp()))
    deliv, _ = read_delivery(next((case.root / "RP").glob("*.dcm")))
    beams = beams_from_plan(deliv)
    assert [b["gantry_deg"] for b in beams[:2]] == [0.0, 90.0], "靜態射束照抄"
    arc = beams[2:]
    assert len(arc) == 9 and all(b["name"].startswith("ARC-") for b in arc), "358° 的弧 → 每 40° 一個"
    gaps = sorted(((b["gantry_deg"] - 181) % 360) for b in arc)
    assert gaps[0] > 10 and gaps[-1] < 350


def test_beam_setup_and_bev_of_unplanned_beams(case, env) -> None:  # type: ignore[no-untyped-def]
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        ctx = s._get(f"{base}/context")
        sop = ctx["plans"][0]["plan_sop_uid"]
        rx = _goalset(s, base, 30)["prescription"]
        setup_of = lambda scenario: s._post(f"{base}/beam-setup", {"scenario": scenario, "prescription": rx})  # noqa: E731
        setup = setup_of({"plan_sop_uid": sop, "isocenter": "plan"})
        assert setup["isocenter_lps"] == [0.0, 0.0, 0.0] and setup["patient_position"] == "HFS"
        assert setup["sad_mm"] == 1000.0 and setup["supported_position"]
        assert len(setup["default_beams"]) == 11, "照臨床計畫：2 個靜態 ＋ 弧拆成 9 個（跟最佳化用的一樣）"
        assert setup["isocenter_primary_mm"] == [0.0, 0.0, 0.0], "CT 就是 primary"
        assert np.allclose(setup["target_center_lps"], [0, 0, 0], atol=1.0), "PTV_60 是等中心上的球"
        bare = setup_of({"isocenter": "target"})
        assert [b["gantry_deg"] for b in bare["default_beams"]] == pytest.approx([360 * i / 7 for i in range(7)])
        assert bare["isocenter_lps"] == bare["target_center_lps"]
        arcs = setup_of({"technique": "vmat", "plan_sop_uid": sop})
        assert len(arcs["default_arcs"]) == 1 and not arcs["default_beams"], "臨床計畫的弧"
        electron = setup_of({"technique": "electron"})
        assert electron["isocenter_lps"] is None and electron["target_center_lps"] is not None
        with pytest.raises(RuntimeError, match="NO_PLAN"):
            setup_of({"plan_sop_uid": "1.2.3"})

        ptv = rx[0]["structure_id"]
        ct = setup["ct_series_id"]
        bev = s._get(f"{base}/drr", iso="0,0,0", gantry=90, ct=ct, size=64, structure_ids=ptv)
        assert bev["gantry_deg"] == 90.0 and bev["png_base64"]
        (contour,) = bev["contours"]
        xy = np.concatenate([np.asarray(line) for line in contour["polylines"]])
        radius = np.hypot(xy[:, 0], xy[:, 1])
        assert 25 < radius.mean() < 35, "半徑 30 mm 的球投影到等中心平面還是 30 mm 左右的圓"
        with pytest.raises(RuntimeError, match="BAD_ISO"):
            s._get(f"{base}/drr", iso="0,0", gantry=0, ct=ct)
        with pytest.raises(RuntimeError, match="NO_CT"):
            s._get(f"{base}/drr", iso="0,0,0", gantry=0, ct="nope")


@needs_gpu
def test_optimize_load_save_and_report(case, env) -> None:  # type: ignore[no-untyped-def]
    import io

    import pydicom
    from rtgaia_dosecalc.from_rtplan import read_delivery

    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        plan = case.expected["plan_sop_instance_uid"]
        scenario = {"plan_sop_uid": plan, "options": {"calc_spacing_mm": 4, "candidates": 1, "robustness_mm": 3}}
        job = s._post(f"{base}/jobs", {"name": "試一次", "goalset": _goalset(s, base, 30), "scenario": scenario})
        summ = job["summary"]
        assert len(summ["beams"]) == 11 and summ["beam_model"]["demo"] is True
        assert {x["role"] for x in summ["structures"]} == {"target", "oar", "body"}
        row = _wait(s, base, job["job_id"])
        assert row["status"] == "done", row
        c0, c1 = row["planning"]["candidates"]
        assert [a["anchor_id"] for a in row["planning"]["anchors"]] == ["f0", "f1"], "平衡 ＋ target 這條軸"
        assert c0["kind"] == "fluence" and c0["deliverable"] is False and c0["feasible"] is True, c0["violated"]
        assert c1["kind"] == "step_and_shoot" and c1["deliverable"] is True and c1["engine"] == "gpu"
        # 硬限制用 Monte Carlo 判定：沒達成的只能是近似最大值這類、而且差距在統計不確定度（2σ）以內
        assert c1["feasible"] is True or c1["noise_limited_only"] is True, c1["violated"]
        assert all(v.get("sigma_gy") for v in c1["violated"])
        assert all(c["ok"] for c in c1["checks"]), c1["checks"]
        assert 0.9 < c1["mc_vs_cccs"]["median"] < 1.1
        from rtgaia_core.planning_jobs import new_work_dir

        out = new_work_dir(job["job_id"]) / "out"
        air0, air1 = (np.isnan(np.load(out / c / "dose.npy")) for c in ("c0", "c1"))
        assert air0.any() and np.array_equal(air0, air1), "建議計畫跟理想通量一樣：空氣裡不報劑量"
        in_air = np.isfinite(np.load(out / "c1" / "dose_air.npy"))
        assert in_air.any() and not (in_air & ~air1).any(), "空氣的劑量另存（只在空氣體素），給檢視器顯示用"
        rob = c1["robustness"]
        assert rob["shift_mm"] == 3 and len(rob["scenarios"]) == 6
        assert {g["goal_id"] for g in rob["goals"]} == {e["goal_id"] for e in c1["evaluation"]}
        cord_r = next(g for g in rob["goals"] if g["goal_id"] == next(x["goal_id"] for x in row["goalset"]["goals"]
                                                                      if x["structure"] == "SpinalCord"))  # fmt: skip
        assert cord_r["worst"] >= cord_r["nominal"] - 1e-6, "最差的情況不會比原本好"
        goals = row["goalset"]["goals"]
        cord = next(g for g in goals if g["structure"] == "SpinalCord")
        ev = {e["goal_id"]: e for e in c1["evaluation"]}
        e_cord = ev[cord["goal_id"]]
        assert e_cord["status"] == "pass" or e_cord.get("noise_limited"), ("硬限制用 Monte Carlo 的劑量判定", e_cord)
        d95 = next(g for g in goals if g["metric"] == "dose_at_volume")
        assert ev[d95["goal_id"]]["value"] > 55.0, "PTV D95 接近處方"
        # 載回 MC 劑量、用同一組條件評估
        loaded = s._post(f"{base}/jobs/{job['job_id']}/candidates/c1/load", {})
        assert loaded["series_id"] in {x["contentRef"] for x in s.state["layers"]}
        main = next(x for x in s.state["layers"] if x["contentRef"] == loaded["series_id"])
        air_layer = next(x for x in s.state["layers"] if x["contentRef"] == main["params"]["air_ref"])
        assert air_layer["kind"] == "air" and air_layer["visible"] is False, "空氣裡的劑量：附屬、預設不顯示"
        with pytest.raises(RuntimeError, match="只拿來顯示"):
            s._post(f"{base}/evaluate", {"goals": goals, "dose_series_ids": [air_layer["contentRef"]]})
        assert any("實驗用" in w for w in loaded.get("warnings") or [])
        ev2 = s._post(f"{base}/evaluate", {"goals": goals, "dose_series_ids": [loaded["series_id"]]})["doses"][0]
        if e_cord["status"] == "pass":
            assert {r["goal_id"]: r["status"] for r in ev2["results"]}[cord["goal_id"]] == "pass"
        # 最佳化報的值 ＝ 檢視器的 DVH（同一個劑量）：靶區條件在結構的子取樣點上評估，邊緣不會被漏掉
        viewer = {r["goal_id"]: r["value"] for r in ev2["results"]}
        for g in goals:
            if g["structure"] == "PTV_60":
                got, own = viewer[g["goal_id"]], ev[g["goal_id"]]["value"]
                assert abs(got - own) <= 0.02 * 60, (g, got, own)
        with pytest.raises(RuntimeError, match="NO_CANDIDATE"):
            s._post(f"{base}/jobs/{job['job_id']}/candidates/zz/load", {})
        # 存成 RTPLAN（下載）→ 讀得回來、標示實驗用
        with pytest.raises(RuntimeError, match="NO_DELIVERABLE"):
            s._post(f"{base}/jobs/{job['job_id']}/candidates/c0/save", {"purpose": "download"})
        exp = s._post(f"{base}/jobs/{job['job_id']}/candidates/c1/save", {"purpose": "download"})
        deadline = time.time() + 60
        while (j := s._get(f"/api/v1/jobs/{exp['job_id']}"))["status"] not in ("done", "failed"):
            assert time.time() < deadline
            time.sleep(0.2)
        assert j["status"] == "done", j
        raw = s._client.get(f"/api/v1/jobs/{exp['job_id']}/download", headers=s._headers).content
        ds = pydicom.dcmread(io.BytesIO(raw))
        assert ds.Modality == "RTPLAN" and ds.ApprovalStatus == "UNAPPROVED" and "EXPERIMENTAL" in ds.RTPlanDescription
        rs = next((case.root / "RS").glob("*.dcm"))
        assert ds.ReferencedStructureSetSequence[0].ReferencedSOPInstanceUID == pydicom.dcmread(rs).SOPInstanceUID, (
            "參照條件用到的那一套 RTSTRUCT"
        )
        p = Path(tempfile.mkdtemp()) / "rp.dcm"
        p.write_bytes(raw)
        deliv, why = read_delivery(p)
        assert deliv is not None, why
        assert len(deliv.beams) == len(c1["beams"])
        assert sum(b.mu for b in deliv.beams) == pytest.approx(c1["total_mu"], abs=0.5)
        recs = s._get("/api/v1/export-records")["items"]
        assert any(r["kind"] == "rtplan" for r in recs), "匯出紀錄有這一筆"
        # 丟掉劑量時，空氣裡的劑量跟著走
        s._delete(f"/api/v1/studies/{s.study_id}/dose-ops/{loaded['series_id']}")
        left = {x["contentRef"] for x in s.state["layers"]}
        assert loaded["series_id"] not in left and air_layer["contentRef"] not in left
        # 別人看不到我的工作
        s._headers["X-RTGaia-User"] = "other"
        assert s._get(f"{base}/jobs")["jobs"] == []


@needs_gpu
def test_saved_candidate_reopens_with_its_dose(case, env, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """存入資料庫：RTPLAN 連同它的劑量（RTDOSE，參照這份計畫）→ 重新開啟帶這份計畫 → 重算的比對基準就是它。"""
    import io

    import pydicom

    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        opts = {"calc_spacing_mm": 5, "candidates": 1, "anchors": False, "mc_histories": 100_000_000}
        scenario = {"plan_sop_uid": case.expected["plan_sop_instance_uid"], "options": opts}
        job = s._post(f"{base}/jobs", {"goalset": _goalset(s, base, 30), "scenario": scenario})
        row = _wait(s, base, job["job_id"])
        assert row["status"] == "done", row
        saved = s._post(f"{base}/jobs/{job['job_id']}/candidates/c1/save", {"purpose": "library"})
        assert saved.get("dose_job_id"), "計畫的劑量一起存"
        for key in ("job_id", "dose_job_id"):
            deadline = time.time() + 120
            while (j := s._get(f"/api/v1/jobs/{saved[key]}"))["status"] not in ("done", "failed"):
                assert time.time() < deadline
                time.sleep(0.2)
            assert j["status"] == "done", j
        plan_raw = s._client.get(f"/api/v1/jobs/{saved['job_id']}/download", headers=s._headers).content
        dose_raw = s._client.get(f"/api/v1/jobs/{saved['dose_job_id']}/download", headers=s._headers).content
        plan_ds, dose_ds = pydicom.dcmread(io.BytesIO(plan_raw)), pydicom.dcmread(io.BytesIO(dose_raw))
        assert dose_ds.DoseSummationType == "PLAN" and dose_ds.DoseUnits == "GY"
        assert dose_ds.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID == plan_ds.SOPInstanceUID
        assert "inverse planning" in dose_ds.DerivationDescription and "experimental" in dose_ds.DerivationDescription
        # 重新開啟：CT ＋ 這份計畫 ＋ 它的劑量 → 劑量計算的比對基準（tps_dose_series_id）就是存的劑量
        sel = {**_selection(case), "plan_uids": [str(plan_ds.SeriesInstanceUID)],
               "dose_uids": [str(dose_ds.SeriesInstanceUID)]}  # fmt: skip
        s.load_case(sel, webgl2=False, tier="C")
        body = {"plan_sop_uid": str(plan_ds.SOPInstanceUID), "engine": "pipeline-test", "grid": "ct"}
        dc = s._post(f"/api/v1/studies/{s.study_id}/dosecalc", body)
        assert dc["summary"]["tps_dose_series_id"] == str(dose_ds.SeriesInstanceUID)


@needs_gpu
def test_impossible_constraints_are_reported_not_relaxed(case, env) -> None:  # type: ignore[no-untyped-def]
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        gs = _goalset(s, base, 30)
        sid = gs["prescription"][0]["structure_id"]
        gs["goals"].append({"structure": "PTV_60", "structure_id": sid, "metric": "dose_at_volume", "op": ">=",
                            "value": 59, "params": {"volume": 99}, "role": "constraint"})  # fmt: skip
        # 最大值 < D99：數學上做不到（D99 ≤ 最大值）。59.5 以前也當「做不到」，但理想通量在 5 mm 的水假體裡
        # 均勻到 0.7 %（D99 59.0、最大 59.4）是做得到的 —— 換了乘法的加總方式就找到了
        gs["goals"].append({"structure": "PTV_60", "structure_id": sid, "metric": "max", "op": "<=", "value": 58.9,
                            "params": {"near_max_cc": 0}, "role": "constraint"})  # fmt: skip
        scenario = {"options": {"calc_spacing_mm": 5, "deliverable": False}}
        job = s._post(f"{base}/jobs", {"goalset": gs, "scenario": scenario})
        row = _wait(s, base, job["job_id"])
        assert row["status"] == "done", row
        assert len(row["planning"]["candidates"]) == 1, "deliverable=false：只做通量最佳化"
        c1 = row["planning"]["candidates"][0]
        assert c1["feasible"] is False and c1["violated"], "D99 ≥ 59 跟 Dmax ≤ 58.9 同一個 PTV：做不到要說"
        ids = {v["goal_id"] for v in c1["violated"]}
        rivals = {r["goal_id"] for c in c1["conflicts"] for r in c["with"]}
        pair = {g["goal_id"] for g in row["goalset"]["goals"][-2:]}
        assert ids <= pair, "沒達成的是互相矛盾的那兩條"
        assert pair <= ids | rivals, "另一條（沒達成、或剛好停在邊界上）列為衝突"
        assert len(job["summary"]["beams"]) == 7, "沒有計畫、沒有寫射束：等角度的 7 個"
        # 結束的工作 DELETE（取消）：回 409 說已經結束，不回 204 讓人以為刪掉了；工作還在清單
        r = s._client.delete(f"{base}/jobs/{job['job_id']}", headers=s._headers)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "JOB_FINISHED", r.text
        assert any(j["job_id"] == job["job_id"] for j in s._get(f"{base}/jobs")["jobs"])


@needs_gpu
def test_trade_offs_navigation_and_navigated_plan(case, env) -> None:  # type: ignore[no-untyped-def]
    """多個建議計畫：平衡與偏重的錨點、即時導航（凸組合的條件值）、導航點做成可照射計畫。"""
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        gs = _goalset(s, base, 30)
        ctx = s._get(f"{base}/context")
        par = next(x["structure_id"] for x in ctx["structures"] if x["name"] == "Lt Parotid")
        gs["goals"].append({"structure": "Lt Parotid", "structure_id": par, "metric": "mean", "op": "<=", "value": 3,
                            "role": "objective", "priority": 2})  # fmt: skip
        opts = {"calc_spacing_mm": 5, "candidates": 2, "mc_histories": 300_000_000}
        job = s._post(f"{base}/jobs", {"goalset": gs, "scenario": {"options": opts}})
        row = _wait(s, base, job["job_id"], timeout=900)
        assert row["status"] == "done", row
        res = row["planning"]
        assert [a["key"] for a in res["axes"]] == ["coverage", f"oar:{par}"]
        assert [a["anchor_id"] for a in res["anchors"]] == ["f0", "f1", "f2"]
        cands = [c for c in res["candidates"] if c["deliverable"]]
        assert [c["anchor_id"] for c in cands] == ["f0", "f1"], "candidates=2：平衡 ＋ 第一條軸"
        mean_par = next(g["goal_id"] for g in row["goalset"]["goals"] if g["structure_id"] == par)
        anchor_par = {a["anchor_id"]: next(e["value"] for e in a["evaluation"] if e["goal_id"] == mean_par)
                      for a in res["anchors"]}  # fmt: skip
        assert anchor_par["f2"] < anchor_par["f0"], "偏重腮腺的錨點，腮腺平均劑量比平衡的低"
        nav = f"{base}/jobs/{job['job_id']}/navigate"
        only_f0 = s._post(nav, {"weights": {"f0": 1}})
        v0 = next(e["value"] for e in only_f0["evaluation"] if e["goal_id"] == mean_par)
        assert v0 == pytest.approx(anchor_par["f0"], rel=1e-3), "λ ＝ (1, 0)：就是平衡的錨點"
        half = s._post(nav, {"weights": {"f0": 1, "f2": 1}})
        vh = next(e["value"] for e in half["evaluation"] if e["goal_id"] == mean_par)
        assert vh == pytest.approx((anchor_par["f0"] + anchor_par["f2"]) / 2, rel=1e-3), "平均劑量是線性的"
        with pytest.raises(RuntimeError, match="BAD_WEIGHTS"):
            s._post(nav, {"weights": {"zz": 1}})
        nj = s._post(f"{nav}/deliver", {"weights": {"f0": 1, "f2": 1}, "name": "導航"})
        assert nj["summary"]["navigated_from"] == job["job_id"]
        nrow = _wait(s, base, nj["job_id"], timeout=900)
        assert nrow["status"] == "done", nrow
        (c1,) = nrow["planning"]["candidates"]
        assert c1["deliverable"] and c1["anchor_id"] == "navigated" and c1["weights"] == {"f0": 0.5, "f2": 0.5}


@needs_gpu
@pytest.mark.parametrize("sequencing", ["sweep", "aperture"])
def test_vmat_from_the_clinical_arc(case, env, sequencing) -> None:  # type: ignore[no-untyped-def]
    """VMAT：照臨床計畫的弧（181° → 179° 順時針）、扇區通量 → 弧的葉片序列（sweep，或開口照梯度長出來）→ DAO
    （葉片每度 ≤ 5 mm）→ MC。"""
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        plan = case.expected["plan_sop_instance_uid"]
        scenario = {"technique": "vmat", "plan_sop_uid": plan,
                    "options": {"calc_spacing_mm": 5, "candidates": 1, "mc_histories": 300_000_000,
                                "vmat_sequencing": sequencing}}  # fmt: skip
        job = s._post(f"{base}/jobs", {"goalset": _goalset(s, base, 35), "scenario": scenario})
        assert job["summary"]["arcs"] == [{"name": "ARC", "start_deg": 181.0, "stop_deg": 179.0, "direction": "cw",
                                           "collimator_deg": 0.0, "couch_deg": 0.0}]  # fmt: skip
        row = _wait(s, base, job["job_id"], timeout=900)
        assert row["status"] == "done", row
        c1 = next(c for c in row["planning"]["candidates"] if c["deliverable"])
        assert c1["kind"] == "vmat" and len(c1["beams"]) == 1 and c1["beams"][0]["segments"] == 179
        checks = {c["check"]: c for c in c1["checks"]}
        assert checks["leaf_mm_per_deg"]["ok"] and checks["leaf_mm_per_deg"]["detail"] <= 5.0 + 1e-6
        # 一條弧、每次 30 Gy 的合成病例：VMAT 壓熱點的能力比 IMRT 差（已知限制）。靶區在子取樣點上評估（邊緣是實際的
        # 邊緣）之後，身體的 Dmax ≤ 110% 這條常常做不到 —— 以前做得到是因為覆蓋報得太樂觀（檢視器看只有 55 Gy）。
        # 這裡驗：脊髓（真正的器官限制）達成；沒達成的照實列出、不縮放；報的覆蓋跟檢視器的 DVH 一致
        ev = {e["goal_id"]: e for e in c1["evaluation"]}
        violated = {v["goal_id"] for v in c1["violated"]}
        for g in row["goalset"]["goals"]:
            if g["role"] == "constraint":
                e = ev[g["goal_id"]]
                if g["structure"] == "SpinalCord":
                    assert e["status"] == "pass" or e.get("noise_limited"), (g["structure"], e)
                elif e["status"] == "fail":
                    assert g["goal_id"] in violated, ("沒達成的硬限制要列出來", g["structure"], e)
        if c1["violated"]:
            assert c1["normalization"]["applied"] is False
        d95 = next(g for g in row["goalset"]["goals"] if g["metric"] == "dose_at_volume")
        assert ev[d95["goal_id"]]["value"] > 55.0
        loaded = s._post(f"{base}/jobs/{job['job_id']}/candidates/{c1['candidate_id']}/load", {})
        viewer = s._post(f"{base}/evaluate", {"goals": [d95], "dose_series_ids": [loaded["series_id"]]})["doses"][0]
        assert abs(viewer["results"][0]["value"] - ev[d95["goal_id"]]["value"]) <= 0.02 * 60, "報的覆蓋 ＝ 檢視器的"
        exp = s._post(f"{base}/jobs/{job['job_id']}/candidates/{c1['candidate_id']}/save", {"purpose": "download"})
        deadline = time.time() + 60
        while (j := s._get(f"/api/v1/jobs/{exp['job_id']}"))["status"] not in ("done", "failed"):
            assert time.time() < deadline
            time.sleep(0.2)
        assert j["status"] == "done", j


@needs_gpu
def test_automatic_beam_angles(case, env) -> None:  # type: ignore[no-untyped-def]
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        scenario = {"options": {"calc_spacing_mm": 5, "auto_angles": 5, "deliverable": False, "anchors": False}}
        job = s._post(f"{base}/jobs", {"goalset": _goalset(s, base, 30), "scenario": scenario})
        row = _wait(s, base, job["job_id"], timeout=900)
        assert row["status"] == "done", row["error"]
        auto = row["planning"]["auto_angles"]
        assert len(auto["candidates"]) == 18 and len(auto["chosen"]) == 5
        gaps = np.diff(sorted(auto["chosen"]) + [sorted(auto["chosen"])[0] + 360])
        assert gaps.min() >= 40 - 1e-6, "挑到的方向至少差 40°"
        (c0,) = row["planning"]["candidates"]
        assert [b["gantry_deg"] for b in c0["beams"]] == auto["chosen"]


@needs_gpu
def test_sliding_window_imrt(case, env) -> None:  # type: ignore[no-untyped-def]
    """sliding window：通量 → 每對葉片單向掃過（DYNAMIC 射束）→ 修正 → MC；存成 RTPLAN 讀得回來、葉片在出束時動。"""
    import io

    import pydicom
    from rtgaia_dosecalc.from_rtplan import read_delivery

    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        with pytest.raises(RuntimeError, match="BAD_SCENARIO"):
            s._post(f"{base}/jobs", {"goalset": _goalset(s, base, 30),
                                     "scenario": {"options": {"imrt_delivery": "wobble"}}})  # fmt: skip
        scenario = {"options": {"calc_spacing_mm": 5, "candidates": 1, "anchors": False, "smoothing": 1,
                                "imrt_delivery": "sliding_window", "mc_histories": 300_000_000}}  # fmt: skip
        job = s._post(f"{base}/jobs", {"goalset": _goalset(s, base, 30), "scenario": scenario})
        row = _wait(s, base, job["job_id"], timeout=900)
        assert row["status"] == "done", row["error"]
        c1 = next(c for c in row["planning"]["candidates"] if c["deliverable"])
        assert c1["kind"] == "sliding_window" and len(c1["beams"]) == 7
        checks = {c["check"]: c for c in c1["checks"]}
        assert all(c["ok"] for c in c1["checks"]), c1["checks"]
        assert checks["leaf_speed_mm_s"]["detail"] <= 25.0 * 1.02
        ev = {e["goal_id"]: e for e in c1["evaluation"]}
        for g in row["goalset"]["goals"]:
            if g["role"] == "constraint":
                e = ev[g["goal_id"]]
                assert e["status"] == "pass" or e.get("noise_limited"), (g["structure"], e)
        d95 = next(g for g in row["goalset"]["goals"] if g["metric"] == "dose_at_volume")
        assert ev[d95["goal_id"]]["value"] > 55.0
        exp = s._post(f"{base}/jobs/{job['job_id']}/candidates/c1/save", {"purpose": "download"})
        deadline = time.time() + 60
        while (j := s._get(f"/api/v1/jobs/{exp['job_id']}"))["status"] not in ("done", "failed"):
            assert time.time() < deadline
            time.sleep(0.2)
        assert j["status"] == "done", j
        raw = s._client.get(f"/api/v1/jobs/{exp['job_id']}/download", headers=s._headers).content
        ds = pydicom.dcmread(io.BytesIO(raw))
        assert {b.BeamType for b in ds.BeamSequence} == {"DYNAMIC"}
        p = Path(tempfile.mkdtemp()) / "rp.dcm"
        p.write_bytes(raw)
        deliv, why = read_delivery(p)
        assert deliv is not None, why
        assert sum(b.mu for b in deliv.beams) == pytest.approx(c1["total_mu"], abs=0.5)


@needs_gpu
@pytest.mark.parametrize(
    ("technique", "delivery", "cord"),
    [("imrt", "step_and_shoot", 30), ("imrt", "sliding_window", 30), ("vmat", None, 35)],
)
def test_dual_layer_mlc_without_a_clinical_plan(case, env, technique, delivery, cord) -> None:  # type: ignore[no-untyped-def]
    """雙層 MLC（Halcyon 類的示範模型）、不參考臨床計畫：有效列（5 mm）上最佳化 → 兩層 → MC；
    RTPLAN 有 MLCX1／MLCX2、讀得回來。step-and-shoot、sliding window、VMAT（兩條全弧）。"""
    import io

    import pydicom
    from rtgaia_dosecalc.from_rtplan import read_delivery

    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        opts = {"calc_spacing_mm": 5, "candidates": 1, "anchors": False, "mc_histories": 300_000_000,
                **({"imrt_delivery": delivery} if delivery else {})}  # fmt: skip
        scenario = {"technique": technique, "isocenter": "target", "machine": {"beam_model_id": "demo-6xfff-dual"},
                    "options": opts}  # fmt: skip
        job = s._post(f"{base}/jobs", {"goalset": _goalset(s, base, cord), "scenario": scenario})
        assert job["summary"]["beam_model"]["model_id"] == "demo-6xfff-dual"
        row = _wait(s, base, job["job_id"], timeout=1200)
        assert row["status"] == "done", row["error"]
        c1 = next(c for c in row["planning"]["candidates"] if c["deliverable"])
        assert c1["kind"] == (delivery or "vmat") and c1["engine"] == "gpu"
        # 每度 MU 不看：合成病例每次 30 Gy（臨床的十幾倍），機架只是轉慢一點
        assert all(c["ok"] for c in c1["checks"] if c["check"] != "mu_per_deg"), c1["checks"]
        ev = {e["goal_id"]: e for e in c1["evaluation"]}
        for g in row["goalset"]["goals"]:
            if g["role"] == "constraint":
                e = ev[g["goal_id"]]
                assert e["status"] == "pass" or e.get("noise_limited"), (g["structure"], e)
        d95 = next(g for g in row["goalset"]["goals"] if g["metric"] == "dose_at_volume")
        assert ev[d95["goal_id"]]["value"] > 55.0
        exp = s._post(f"{base}/jobs/{job['job_id']}/candidates/c1/save", {"purpose": "download"})
        deadline = time.time() + 60
        while (j := s._get(f"/api/v1/jobs/{exp['job_id']}"))["status"] not in ("done", "failed"):
            assert time.time() < deadline
            time.sleep(0.2)
        assert j["status"] == "done", j
        raw = s._client.get(f"/api/v1/jobs/{exp['job_id']}/download", headers=s._headers).content
        ds = pydicom.dcmread(io.BytesIO(raw))
        kinds = {d.RTBeamLimitingDeviceType for d in ds.BeamSequence[0].BeamLimitingDeviceSequence}
        assert {"MLCX1", "MLCX2"} <= kinds and "MLCX" not in kinds
        assert ds.BeamSequence[0].PrimaryFluenceModeSequence[0].FluenceModeID == "FFF"
        p = Path(tempfile.mkdtemp()) / "rp.dcm"
        p.write_bytes(raw)
        deliv, why = read_delivery(p)
        assert deliv is not None, why
        assert deliv.beams[0].mlc_devices == ["MLCX1", "MLCX2"] and deliv.beams[0].leaf2_boundaries_mm


def _download_plan(s: Session, base: str, job_id: str) -> tuple:  # type: ignore[type-arg]
    import io

    import pydicom
    from rtgaia_dosecalc.from_rtplan import read_delivery

    exp = s._post(f"{base}/jobs/{job_id}/candidates/c1/save", {"purpose": "download"})
    deadline = time.time() + 60
    while (j := s._get(f"/api/v1/jobs/{exp['job_id']}"))["status"] not in ("done", "failed"):
        assert time.time() < deadline
        time.sleep(0.2)
    assert j["status"] == "done", j
    raw = s._client.get(f"/api/v1/jobs/{exp['job_id']}/download", headers=s._headers).content
    p = Path(tempfile.mkdtemp()) / "rp.dcm"
    p.write_bytes(raw)
    deliv, why = read_delivery(p)
    assert deliv is not None, why
    return pydicom.dcmread(io.BytesIO(raw)), deliv


@needs_gpu
def test_3d_conformal_with_field_in_field(case, env) -> None:  # type: ignore[no-untyped-def]
    """3D 順形：AP ＋ 兩側野（左側野加 30° EDW），開口照 PTV 的投影（邊距 7 mm）、只最佳化 MU；熱區（> 103%）
    擋掉的子野 → MC。存成 RTPLAN（STATIC、每個射束主野 ＋ 子野；楔形的射束只有一個開口、`WedgeSequence`）讀得回來，
    MU 一致。"""
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        with pytest.raises(RuntimeError, match="BAD_SCENARIO"):
            s._post(f"{base}/jobs", {"goalset": _goalset(s, base, 45), "scenario": {
                "technique": "3dcrt", "options": {"fif_levels": [1.05, 1.04, 1.03, 1.02]}}})  # fmt: skip
        for technique, angle, orientation in (("imrt", 30, "IN"), ("3dcrt", 35, "IN"), ("3dcrt", 30, "UP")):
            bad = {"technique": technique,
                   "beams": [{"gantry_deg": 0, "wedge": {"angle_deg": angle, "orientation": orientation}}]}
            with pytest.raises(RuntimeError, match="BAD_SCENARIO"):
                s._post(f"{base}/jobs", {"goalset": _goalset(s, base, 45), "scenario": bad})
        beams = [{"name": n, "gantry_deg": a} for n, a in (("AP", 0), ("LT", 90), ("RT", 270))]
        beams[1]["wedge"] = {"angle_deg": 30, "orientation": "IN"}
        scenario = {"technique": "3dcrt", "isocenter": "target", "beams": beams,
                    "options": {"calc_spacing_mm": 5, "mc_histories": 300_000_000, "fif_levels": [1.03]}}  # fmt: skip
        job = s._post(f"{base}/jobs", {"goalset": _goalset(s, base, 45), "scenario": scenario})
        assert job["summary"]["beams"][1]["wedge"] == {"angle_deg": 30.0, "orientation": "IN"}
        row = _wait(s, base, job["job_id"], timeout=900)
        assert row["status"] == "done", row["error"]
        cands = row["planning"]["candidates"]
        assert len(cands) == 1
        c1 = cands[0]
        assert c1["kind"] == "3dcrt" and c1["deliverable"] and c1["engine"] == "gpu"
        assert [b["name"] for b in c1["beams"]] == ["AP", "LT", "RT"]
        assert all(c["ok"] for c in c1["checks"]), c1["checks"]
        conf = c1["conformal"]
        assert conf["margin_mm"] == 7.0
        fif = [u for u in conf["units"] if u["kind"] == "fif"]
        assert conf["field_in_field"] and fif, conf
        assert not [u for u in fif if u["beam"] == 1], "楔形的射束不加子野"
        assert sum(b["segments"] for b in c1["beams"]) == sum(1 for u in conf["units"] if u["mu"] > 0)
        ev = {e["goal_id"]: e for e in c1["evaluation"]}
        d95 = next(g for g in row["goalset"]["goals"] if g["metric"] == "dose_at_volume")
        assert ev[d95["goal_id"]]["value"] > 55.0
        ds, deliv = _download_plan(s, base, job["job_id"])
        assert {b.BeamType for b in ds.BeamSequence} == {"STATIC"}
        lt = next(b for b in ds.BeamSequence if b.BeamName == "LT")
        assert lt.NumberOfWedges == 1 and lt.WedgeSequence[0].WedgeID == "EDW30IN"
        assert lt.NumberOfControlPoints == 2
        assert next(b for b in deliv.beams if b.name == "LT").wedge["moving"] == "Y1"
        assert all(not b.wedge for b in deliv.beams if b.name != "LT")
        assert sum(b.mu for b in deliv.beams) == pytest.approx(c1["total_mu"], abs=0.5)
        # 子野是主野的一部分：每一列的開口都在主野裡
        for b in deliv.beams:
            cps = b.control_points
            a0, b0 = np.asarray(cps[0].mlc_a), np.asarray(cps[0].mlc_b)
            for c in cps[2::2]:
                a, bb = np.asarray(c.mlc_a), np.asarray(c.mlc_b)
                open_ = bb - a > 0.5
                assert np.all(a[open_] >= a0[open_] - 1e-3) and np.all(bb[open_] <= b0[open_] + 1e-3)


@needs_gpu
@pytest.mark.parametrize("sector", [0, 60])
def test_dynamic_conformal_arc(case, env, sector) -> None:  # type: ignore[no-untyped-def]
    """順形弧：臨床計畫的弧（181° → 179°），每個控制點的葉片照那個角度的 PTV 投影 → MC；RTPLAN 是 DYNAMIC。
    整條弧一個 MU（每度 MU 固定），或每 60° 一段各自的 MU（段內固定）。"""
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        opts = {"calc_spacing_mm": 5, "mc_histories": 300_000_000, "arc_sector_deg": sector}
        scenario = {"technique": "dca", "plan_sop_uid": case.expected["plan_sop_instance_uid"], "options": opts}
        job = s._post(f"{base}/jobs", {"goalset": _goalset(s, base, 60), "scenario": scenario})
        assert len(job["summary"]["arcs"]) == 1
        row = _wait(s, base, job["job_id"], timeout=900)
        assert row["status"] == "done", row["error"]
        (c1,) = row["planning"]["candidates"]
        assert c1["kind"] == "dca" and len(c1["beams"]) == 1 and c1["beams"][0]["segments"] == 179
        checks = {c["check"]: c for c in c1["checks"]}
        assert checks["leaf_mm_per_deg"]["ok"], checks
        ev = {e["goal_id"]: e for e in c1["evaluation"]}
        d95 = next(g for g in row["goalset"]["goals"] if g["metric"] == "dose_at_volume")
        assert ev[d95["goal_id"]]["value"] > 55.0
        ds, deliv = _download_plan(s, base, job["job_id"])
        assert ds.BeamSequence[0].BeamType == "DYNAMIC"
        cps = deliv.beams[0].control_points
        steps = np.diff([c.cumulative_mu for c in cps])
        units = c1["conformal"]["units"]
        assert len(units) == (1 if sector == 0 else 6)
        k = 0
        for u in units:
            n = round(((u["stop_deg"] - u["start_deg"]) % 360) / 2)
            part = steps[k : k + n]
            assert part.max() - part.min() < 1e-3 * max(part.max(), 1.0), "一段裡每個控制點間隔的 MU 一樣"
            assert part.sum() == pytest.approx(u["mu"], abs=0.05)
            k += n
        assert k == len(steps)
        assert deliv.beams[0].mu == pytest.approx(c1["total_mu"], abs=0.5)
