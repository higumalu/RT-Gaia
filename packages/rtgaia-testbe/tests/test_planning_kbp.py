"""知識導向計畫（實驗用）：資料庫的病例 → 模型（OVH ＋ DVH）→ 對新病例預測做得到的劑量與目標。

合成病例（`synth_kbp`）：脊髓離 PTV 5、15、25、35 mm 的四個病例建模型，預測 20 mm 的那個；劑量是到 PTV 表面距離的
解析函數，所以預測 ＝「比較近的病例裡最低的」＝ 15 mm 那個病例的值，而且不低於 20 mm 病例真正的劑量。
"""

from __future__ import annotations

import time

import pytest
from rtgaia_dosecalc.planning import kbp
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_kbp


@pytest.fixture(scope="module")
def library(tmp_path_factory):  # type: ignore[no-untyped-def]
    root = tmp_path_factory.mktemp("kbp-lib")
    train = synth_kbp.build(root)
    (test,) = synth_kbp.build(root, gaps=(20.0,))
    return root, train, test


def test_predict_uses_the_less_favourable_geometries_only() -> None:
    near = {"ovh": [5.0] * len(kbp.V_POINTS), "dvh": [0.8] * len(kbp.V_POINTS), "mean_dist_mm": 5.0,
            "mean_rel": 0.8, "case": "near"}  # fmt: skip
    far = {"ovh": [30.0] * len(kbp.V_POINTS), "dvh": [0.2] * len(kbp.V_POINTS), "mean_dist_mm": 30.0,
           "mean_rel": 0.2, "case": "far"}  # fmt: skip
    mid = {"ovh": [10.0] * len(kbp.V_POINTS), "mean_dist_mm": 10.0}
    p = kbp.predict([near, far], mid)
    assert all(x["rel"] == 0.8 and x["n"] == 1 and x["case"] == "near" for x in p["points"]), "只看比較近的"
    assert kbp.predict([far], mid)["mean"]["rel"] is None, "沒有幾何比較不利的病例 → 不預測（不外插）"
    goals = kbp.goals_for("Cord", "s1", p, 60.0)
    assert {(g["metric"], g["value"]) for g in goals} == {("mean", 48.0), ("dose_at_volume", 48.0)}
    assert all(g["role"] == "objective" and g["priority"] == 3 for g in goals)


def test_only_comparable_cases_are_used() -> None:
    """同一類分次、target 不小太多的病例才當依據；篩完沒有就放寬並註明。"""
    n = len(kbp.V_POINTS)

    def sample(case: str, dist: float, rel: float, target_cc: float, kind: str) -> dict:
        return {"ovh": [dist] * n, "dvh": [rel] * n, "mean_dist_mm": dist, "mean_rel": rel, "case": case,
                "target_cc": target_cc, "regime": kind}  # fmt: skip

    geom = {"ovh": [10.0] * n, "mean_dist_mm": 10.0}
    small = sample("small", 5.0, 0.2, 10.0, "conventional")  # 器官更近，但 target 小很多：散射少，太樂觀
    big = sample("big", 5.0, 0.5, 100.0, "conventional")
    srs = sample("srs", 5.0, 0.1, 100.0, "radiosurgery")
    p = kbp.predict([small, big, srs], geom, target_cc=90.0, kind="conventional")
    assert p["mean"]["case"] == "big" and p["basis"] == {"regime": "matched", "volume": "matched"}
    assert kbp.predict([srs], geom, target_cc=90.0, kind="conventional")["basis"]["regime"] == "all", "沒有同類 → 放寬"
    assert kbp.predict([small], geom, target_cc=90.0)["basis"] == {"volume": "relaxed"}
    assert kbp.regime(60, 30) == "conventional" and kbp.regime(20, 1) == "radiosurgery"
    assert kbp.regime(50, 10) == "hypofractionated" and kbp.regime(60, None) is None


def _wait_job(s: Session, job_id: str, timeout: float = 300.0) -> dict:
    deadline = time.time() + timeout
    while (j := s._get(f"/api/v1/jobs/{job_id}"))["status"] not in ("done", "failed"):
        assert time.time() < deadline, j
        time.sleep(0.3)
    return j


def test_build_a_model_and_predict(library) -> None:  # type: ignore[no-untyped-def]
    root, train, test = library
    with Session(library_root=str(root), user="dr") as s:
        cases = s._get("/api/v1/planning/kbp/candidates")["cases"]
        by_dose = {c["dose_uid"]: c for c in cases}
        assert {c.expected["dose_series_instance_uid"] for c in [*train, test]} <= set(by_dose)
        row = by_dose[train[0].expected["dose_series_instance_uid"]]
        rs = train[0].expected["rtstruct_series_instance_uid"]
        assert row["structure_set_uid"] == rs, "計畫沒寫 RS → 影像底下那一套"
        with pytest.raises(RuntimeError, match="BAD_KBP"):
            s._post("/api/v1/planning/kbp/models", {"name": "", "dose_uids": []})
        uids = [c.expected["dose_series_instance_uid"] for c in train]
        job = s._post("/api/v1/planning/kbp/models", {"name": "合成 頭頸", "dose_uids": uids})
        assert _wait_job(s, job["job_id"])["status"] == "done"
        (m,) = s._get("/api/v1/planning/kbp/models")["models"]
        assert m["model_id"] == job["model_id"] and m["cases"] == 4 and m["skipped"] == []
        assert m["structures"] == {"SpinalCord": 4, "Parotid_L": 4}
        # 預測 20 mm 的病例
        e = test.expected
        s.load_case({"image_series_uids": [e["ct_series_instance_uid"]],
                     "structure_set_uids": [e["rtstruct_series_instance_uid"]]}, webgl2=False, tier="C")  # fmt: skip
        base = f"/api/v1/studies/{s.study_id}/planning"
        with pytest.raises(RuntimeError, match="NO_PRESCRIPTION"):
            s._post(f"{base}/kbp/predict", {"model_id": m["model_id"]})
        p = s._post(f"{base}/kbp/predict", {"model_id": m["model_id"], "rx_gy": 60, "fractions": 2})
        assert p["target"] == ["PTV_60"] and p["regime"] == "radiosurgery" and p["target_cc"] > 100
        cord = next(x for x in p["structures"] if x["standard"] == "SpinalCord")
        assert cord["samples"] == 4 and cord["mean"]["n"] == 2, "只有 5、15 mm 兩個病例比這個近"
        assert cord["basis"] == {"regime": "matched", "volume": "matched"}, "合成病例都是 2 次 60 Gy、同樣的 PTV"
        # 預測 ＝ 15 mm 那個病例；不低於這個病例真正的劑量（解析劑量算出來的）
        from rtgaia_core import planning_kbp as kb
        from rtgaia_core.library import LibraryIndex

        app_index = LibraryIndex.scan(root)
        rows = {c["dose_uid"]: c for c in kb.candidates(app_index)}
        f15 = kb.case_features(app_index, rows[train[1].expected["dose_series_instance_uid"]])
        f20 = kb.case_features(app_index, rows[e["dose_series_instance_uid"]])
        assert cord["mean"]["rel"] == pytest.approx(f15["structures"]["SpinalCord"]["mean_rel"])
        assert cord["mean"]["rel"] >= f20["structures"]["SpinalCord"]["mean_rel"]
        assert cord["mean"]["case"] == train[1].expected["dose_series_instance_uid"], "說得出是哪個病例"
        par = next(x for x in p["structures"] if x["standard"] == "Parotid_L")
        assert par["mean"]["n"] == 4 and par["mean"]["rel"] == pytest.approx(
            f20["structures"]["Parotid_L"]["mean_rel"], abs=1e-3
        ), "每個病例的腮腺一樣 → 預測就是它"
        goals = [g for g in p["goals"] if g["structure"] == "SpinalCord"]
        assert {g["metric"] for g in goals} == {"mean", "dose_at_volume"}
        mean_goal = next(g for g in goals if g["metric"] == "mean")
        assert mean_goal["value"] == pytest.approx(cord["mean"]["rel"] * 60, abs=0.01)
        assert mean_goal["structure_id"] == next(x["structure_id"] for x in s._get(f"{base}/context")["structures"]
                                                 if x["name"] == "SpinalCord")  # fmt: skip
        # 刪掉
        s._delete(f"/api/v1/planning/kbp/models/{m['model_id']}")
        assert s._get("/api/v1/planning/kbp/models")["models"] == []
