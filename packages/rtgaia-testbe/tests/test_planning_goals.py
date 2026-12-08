"""逆向計畫的條件與目標：指標的定義、達成判定、TG-263 名稱比對、處方推斷、模板套用；API（建議、存取、評估）。"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_dosecalc.planning import goals as gl
from rtgaia_dosecalc.planning import templates as tp
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_plan


def _goal(**kw):  # type: ignore[no-untyped-def]
    g, why = gl.check_goal({"structure": "X", "structure_id": "x", "op": "<=", "value": 10, **kw})
    assert g is not None, why
    return g


def test_metrics_match_definitions() -> None:
    d = np.arange(1, 101, dtype=float)  # 100 個體素、1…100 Gy、每個 0.01 cc（共 1 cc）
    cc = 0.01
    assert gl.metric_value(_goal(metric="mean"), d, cc) == pytest.approx(50.5)
    assert gl.metric_value(_goal(metric="max", params={"near_max_cc": 0}), d, cc) == 100
    assert gl.metric_value(_goal(metric="max", params={"near_max_cc": 0.03}), d, cc) == 98, "最高的 3 個體素 ＝ 0.03 cc"
    assert gl.metric_value(_goal(metric="min", params={"near_min_cc": 0.03}), d, cc) == 3
    d95 = gl.metric_value(_goal(metric="dose_at_volume", params={"volume": 95, "volume_unit": "%"}), d, cc)
    assert d95 == pytest.approx(np.percentile(d, 5)), "D95 ＝ 第 5 百分位（跟 DVH 的統計一致）"
    assert gl.metric_value(_goal(metric="dose_at_volume", params={"volume": 0.1, "volume_unit": "cc"}), d, cc) == 91
    v50 = _goal(metric="volume_at_dose", unit="%", params={"dose_gy": 50})
    assert gl.metric_value(v50, d, cc) == pytest.approx(51.0)
    v50cc = _goal(metric="volume_at_dose", unit="cc", params={"dose_gy": 50})
    assert gl.metric_value(v50cc, d, cc) == pytest.approx(0.51)
    assert gl.metric_value(_goal(metric="geud", params={"a": 1}), d, cc) == pytest.approx(50.5)
    assert gl.metric_value(_goal(metric="geud", params={"a": 40}), d, cc) > 90, "a 大接近最大值"
    assert gl.metric_value(_goal(metric="geud", params={"a": -10}), d, cc) < 20, "a 負偏向冷點"
    hi = gl.metric_value(_goal(metric="hi", unit=""), d, cc)
    assert hi == pytest.approx((np.percentile(d, 98) - np.percentile(d, 2)) / np.percentile(d, 50))
    # Paddick CI：target 一半 ≥ 參考、整個劑量網格有 1 cc ≥ 參考 → (0.5)² ／ (1 × 1)
    ci = _goal(metric="ci", unit="", op=">=", value=0.6, params={"dose_gy": 51})
    assert gl.metric_value(ci, d, cc, lambda ref: 1.0) == pytest.approx(0.25)


def test_judge_margin_and_tolerance() -> None:
    g = _goal(metric="mean", value=20)
    assert gl.judge(g, 19.0) == {"value": 19.0, "status": "pass", "margin": 1.0}
    assert gl.judge(g, 20.004)["status"] == "pass", "顯示到 0.01 Gy：0.005 以內的差算達成"
    assert gl.judge(g, 20.1)["status"] == "fail"
    lo = _goal(metric="dose_at_volume", op=">=", value=57, params={"volume": 95})
    assert gl.judge(lo, 58.0)["margin"] == pytest.approx(1.0)
    assert gl.judge(lo, float("nan"))["status"] == "unknown"


def test_partial_structures_are_unknown_except_max_lower_bound() -> None:
    sd = {"x": gl.StructureDoses(np.array([1.0, 2.0, 50.0]), 0.01, partial=True)}
    res = gl.evaluate([_goal(metric="mean"), _goal(metric="max", op=">=", value=40, params={"near_max_cc": 0})], sd)
    assert res[0]["status"] == "unknown" and "沒有完全蓋住" in res[0]["reason"]
    assert res[1]["status"] == "pass", "網格內的最大值已經 ≥ 40：真正的最大值只會更大"


def test_percent_of_prescription_becomes_gy_before_planning() -> None:
    """`%Rx` 的條件直接送進最佳化或評估，以前被當成 Gy（100 %Rx → 100 Gy，60 Gy 的計畫被推到 PTV 中位數 101 Gy）。
    存條件組、送工作的時候就換成 Gy：有處方的 target 用自己的處方，其他用最高的；沒有處方 → 擋下來。"""
    from rtgaia_core import planning

    goals = [
        {"structure": "PTV_60", "structure_id": "p60", "metric": "dose_at_volume", "op": ">=", "value": 100,
         "unit": "%Rx", "params": {"volume": 95}},
        {"structure": "PTV_50", "structure_id": "p50", "metric": "max", "op": "<=", "value": 110, "unit": "%Rx"},
        {"structure": "External", "structure_id": "body", "metric": "max", "op": "<=", "value": 112, "unit": "%Rx"},
        {"structure": "Cord", "structure_id": "cord", "metric": "max", "op": "<=", "value": 45, "unit": "Gy"},
    ]  # fmt: skip
    rx = [{"structure_id": "p60", "dose_gy": 60}, {"structure_id": "p50", "dose_gy": 50}]
    checked, problems = planning.check_goalset({"prescription": rx, "goals": goals, "fractions": 30})
    assert checked is not None, problems
    got = {g["structure_id"]: (g["value"], g["unit"]) for g in checked["goals"]}
    assert got == {"p60": (60.0, "Gy"), "p50": (55.0, "Gy"), "body": (67.2, "Gy"), "cord": (45.0, "Gy")}
    checked, problems = planning.check_goalset({"prescription": [], "goals": goals})
    assert checked is None and any("沒有處方劑量" in p for p in problems)
    # 舊的工作存的條件還是 `%Rx`：工作讀條件時也換
    from rtgaia_dosecalc.planning.run import goals_of

    assert [(g.value, g.unit) for g in goals_of({"prescription": rx, "goals": goals})][:3] == [
        (60.0, "Gy"), (55.0, "Gy"), (67.2, "Gy")]  # fmt: skip
    with pytest.raises(ValueError):
        goals_of({"prescription": [], "goals": goals})


def test_dose_on_the_wrong_scale_is_flagged() -> None:
    """候選的 target D50 跟處方差超過 15% → `dose_scale`（劑量的規模不對，不是最佳化做得不好）；空氣（NaN）不算。"""
    from rtgaia_dosecalc.planning.run import dose_scale

    mask = np.zeros((4, 4, 4), dtype=bool)
    mask[1:3, 1:3, 1:3] = True
    rx = [{"structure_id": "ptv", "dose_gy": 60.0}]
    dose = np.full(mask.shape, 61.0)
    dose[1, 1, 1] = np.nan
    assert dose_scale(dose, {"ptv": mask}, rx, {"ptv": "PTV"}) == {}
    dose[mask] = 101.2
    got = dose_scale(dose, {"ptv": mask}, rx, {"ptv": "PTV"})["dose_scale"]
    assert got == {"structure_id": "ptv", "name": "PTV", "d50_gy": 101.2, "rx_gy": 60.0}
    assert dose_scale(dose * 0.0 + 45.0, {"ptv": mask}, rx, {})["dose_scale"]["d50_gy"] == 45.0


def test_thinned_structure_is_never_cooler_than_what_is_inside_it() -> None:
    """抽樣過的身體：點上的 D0.03cc 可能比它裡面的器官低（一個胸腔的計畫：身體 124.8、食道 131.9 Gy）。
    近似最大值取 點、計算網格的子取樣點（`near_max`）、裡面的結構（`inner`）三者最大的。"""
    hot = _goal(metric="max", structure_id="body", params={"near_max_cc": 0.03})
    body = gl.StructureDoses(np.full(100, 60.0), 0.08, near_max=lambda cc, floor: 120.0, inner=("eso", "cut"))
    eso = gl.StructureDoses(np.r_[np.full(50, 40.0), np.full(20, 131.9)], 0.003)
    cut = gl.StructureDoses(np.full(10, 500.0), 0.003, partial=True)  # 部分在劑量網格外的不算
    (r,) = gl.evaluate([hot], {"body": body, "eso": eso, "cut": cut})
    assert r["value"] == pytest.approx(131.9) and r["status"] == "fail"
    body.inner = ()
    assert gl.evaluate([hot], {"body": body})[0]["value"] == pytest.approx(120.0)
    mean = _goal(metric="mean", structure_id="body")
    assert gl.evaluate([mean], {"body": body})[0]["value"] == pytest.approx(60.0), "平均這類不受影響"


def test_check_goal_rejects_bad_input() -> None:
    assert gl.check_goal({"structure": "A", "metric": "nope", "op": "<=", "value": 1})[0] is None
    g, why = gl.check_goal({"structure": "A", "metric": "volume_at_dose", "op": "<=", "value": 120, "unit": "%"})
    assert g is None and any("0–100" in w for w in why)
    g, why = gl.check_goal({"structure": "A", "metric": "mean", "op": "<", "value": 1, "role": "must"})
    assert g is None and len(why) == 2
    g, _ = gl.check_goal({"structure": "A", "metric": "max", "op": "<=", "value": 107, "unit": "%Rx"})
    assert gl.resolve(g, 60.0).value == pytest.approx(64.2) and gl.resolve(g, 60.0).unit == "Gy"
    with pytest.raises(ValueError, match="沒有處方"):
        gl.resolve(g, None)


@pytest.mark.parametrize(
    ("name", "std"),
    [
        ("Lt Parotid", "Parotid_L"), ("PAROTID_R", "Parotid_R"), ("ParotidL", "Parotid_L"), ("cord", "SpinalCord"),
        ("SpinalCord_PRV05", "SpinalCord_PRV"), ("PRV_Cord", "SpinalCord_PRV"), ("BODY", "External"),
        ("Lungs-GTV", "Lungs-GTV"), ("Lung_Total", "Lungs"), ("Lung_L", "Lung_L"), ("Brain Stem", "Brainstem"),
        ("Optic Nerve L", "OpticNrv_L"), ("FemoralHead_Rt", "Femur_Head_R"), ("SmallBowel", "Bowel_Small"),
        ("PTV70", None), ("Kidneys", "Kidneys"), ("whatever", None),
        # Agent 畫的結尾 `_AI`
        ("SpinalCord_AI", "SpinalCord"), ("External_AI", "External"), ("Lungs-GTV_AI", "Lungs-GTV"),
        ("SpinalCord_PRV05_AI", "SpinalCord_PRV"), ("PTV_AI", None), ("AI", None),
    ],
)  # fmt: skip
def test_tg263_names(name: str, std: str | None) -> None:
    assert tp.standard_name(name) == std


def test_dose_from_name() -> None:
    assert gl.dose_from_name("PTV70") == 70
    assert gl.dose_from_name("PTV_7000") == 70, "≥ 200 當 cGy"
    assert gl.dose_from_name("PTV_59.4") == pytest.approx(59.4)
    assert gl.dose_from_name("PTV_5040cGy") == pytest.approx(50.4)
    assert gl.dose_from_name("PTV_High") is None
    assert gl.dose_from_name("PTV70_2") == 70, "底線後的數字不是小數"
    assert gl.dose_from_name("PTV 20 Gy 80%") == 20, "接 % 的是等劑量線，不是劑量（公開病例 PROTEAS 的命名）"
    assert gl.dose_from_name("PTV 95%") is None
    assert gl.dose_from_name("PTV60_7000cGy") == 70, "有寫單位的優先"


def test_infer_prescription_and_suggest() -> None:
    structures = [
        {"structure_id": "p70", "name": "PTV_70"}, {"structure_id": "p56", "name": "PTV_5600"},
        {"structure_id": "cord", "name": "Cord"}, {"structure_id": "lp", "name": "Lt Parotid"},
        {"structure_id": "body", "name": "BODY"},
    ]  # fmt: skip
    rx = tp.infer_prescription(structures, [70.0])
    assert [(p["structure_id"], p["dose_gy"], p["source"]) for p in rx] == [("p70", 70, "name"), ("p56", 56, "name")]
    out = tp.suggest(tp.find_template("builtin:head-neck"), structures, rx)
    goals = {(g["structure_id"], g["metric"], g["op"]): g for g in out["goals"]}
    d98 = next(g for g in out["goals"] if g["structure_id"] == "p56" and g["params"].get("volume") == 98)
    assert d98["unit"] == "Gy" and d98["role"] == "constraint" and d98["value"] == pytest.approx(53.2), "95% × 56"
    assert goals[("body", "max", "<=")]["value"] == pytest.approx(77.0), "身體熱點用最高的處方 × 110%"
    assert goals[("cord", "max", "<=")]["value"] == 45 and goals[("cord", "max", "<=")]["role"] == "constraint"
    assert goals[("lp", "mean", "<=")]["structure"] == "Lt Parotid"
    assert "Parotid_R" in out["unmatched"] and "Brainstem" in out["unmatched"]
    assert all(g["goal_id"] for g in out["goals"]) and all(g["source"] for g in out["goals"])
    unmatched = [g for g in out["goals"] if not g["structure_id"]]
    assert {g["structure"] for g in unmatched} >= {"Parotid_R", "Brainstem"}, "沒對到的也列出來，讓使用者自己選結構"
    # 一個計畫處方、兩個沒寫劑量的 PTV → 要使用者確認
    amb = tp.infer_prescription([{"structure_id": "a", "name": "PTV1"}, {"structure_id": "b", "name": "PTVn"}], [60])
    assert {p["source"] for p in amb} == {"plan_ambiguous"}


def test_single_fraction_radiosurgery_template_and_fractionation_check() -> None:
    """單次放射手術（公開病例 PROTEAS：「PTV 20 Gy 80%」、單次）：TG-101 的單次耐受劑量、target 允許熱點；常規分次的
    模板套到每次 20 Gy 的計畫要提醒。"""
    structures = [{"structure_id": "p", "name": "PTV 20 Gy 80%"}, {"structure_id": "bs", "name": "BrainStem"},
                  {"structure_id": "ch", "name": "Chiasm"}, {"structure_id": "br", "name": "Brain"},
                  {"structure_id": "body", "name": "BODY"}]  # fmt: skip
    rx = tp.infer_prescription(structures, [20.0])
    assert [(p["structure_id"], p["dose_gy"]) for p in rx] == [("p", 20.0)]
    srs = tp.suggest(tp.find_template("builtin:brain-srs"), structures, rx, 1)
    goals = {(g["structure_id"], g["metric"]): g for g in srs["goals"]}
    assert goals[("bs", "max")]["value"] == 15 and goals[("bs", "max")]["role"] == "constraint"
    assert goals[("ch", "max")]["value"] == 10
    assert goals[("br", "volume_at_dose")]["value"] == 10 and goals[("br", "volume_at_dose")]["params"]["dose_gy"] == 12
    assert goals[("p", "max")]["role"] == "objective" and goals[("p", "max")]["value"] == pytest.approx(25.0)
    assert goals[("body", "max")]["value"] == pytest.approx(28.0), "身體熱點 140%"
    assert srs["problems"] == []
    conv = tp.suggest(tp.find_template("builtin:brain"), structures, rx, 1)
    assert any("常規分次" in p for p in conv["problems"]), "常規分次的模板、每次 20 Gy → 提醒"
    five = tp.suggest(tp.find_template("builtin:brain-srs"), structures, rx, 5)
    assert five["problems"], "單次的模板、分 5 次 → 提醒"


# ── API ─────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("synth-plan-goals"))


def _selection(case) -> dict:  # type: ignore[no-untyped-def]
    e = case.expected
    return {
        "image_series_uids": [e["ct_series_instance_uid"]],
        "plan_uids": [e["plan_series_instance_uid"]],
        "dose_uids": [e["tps_dose_series_instance_uid"]],
        "structure_set_uids": [e["rtstruct_series_instance_uid"]],
    }


def test_api_suggest_store_and_evaluate(case) -> None:  # type: ignore[no-untyped-def]
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        templates = s._get("/api/v1/planning/templates")["templates"]
        assert {t["template_id"] for t in templates} >= {"builtin:generic", "builtin:head-neck", "builtin:prostate"}
        ctx = s._get(f"{base}/context")
        by_name = {x["name"]: x for x in ctx["structures"]}
        assert by_name["Lt Parotid"]["standard_name"] == "Parotid_L" and by_name["BODY"]["standard_name"] == "External"
        assert by_name["PTV_60"]["target_kind"] == "PTV" and by_name["PTV_60"]["dose_in_name_gy"] == 60
        assert by_name["PTV_60"]["roi_type"] == "PTV" and by_name["BODY"]["roi_type"] == "EXTERNAL"
        assert all(x["roi_type_source"] in ("rtstruct", "name") for x in ctx["structures"])
        # 介面的處方都是使用者設定的：明確給空的處方 → 不從名稱或計畫推、不帶靶區的條件
        bare = s._post(f"{base}/suggest", {"template_id": "builtin:head-neck", "prescription": [], "fractions": 30})
        assert bare["prescription"] == [] and not any(g["structure"] == "PTV_60" for g in bare["goals"])
        assert any("沒有處方劑量" in p for p in bare["problems"])
        rx = ctx["suggested_prescription"]
        assert rx == [{"structure_id": by_name["PTV_60"]["structure_id"], "name": "PTV_60", "dose_gy": 60.0,
                       "source": "name"}]  # fmt: skip
        # 只給 structure_id 的處方（Agent、API）：名稱照病例補上，target 的條件有結構名稱、存得進去
        ptv = by_name["PTV_60"]["structure_id"]
        rx_id = [{"structure_id": ptv, "dose_gy": 60}]
        hn = {"template_id": "builtin:head-neck", "fractions": 30}
        only_id = s._post(f"{base}/suggest", {**hn, "prescription": rx_id})
        assert only_id["prescription"][0]["name"] == "PTV_60"
        assert {g["structure"] for g in only_id["goals"] if g["structure_id"] == ptv} == {"PTV_60"}
        matched = [g for g in only_id["goals"] if g["structure_id"]]
        body = {"prescription": only_id["prescription"], "goals": matched, "fractions": 30}
        made = s._post(f"{base}/items", {"kind": "goalset", "name": "id only", "body": body})
        s._delete(f"{base}/items/{made['item_id']}")
        sug = s._post(f"{base}/suggest", {"template_id": "builtin:head-neck"})
        assert sug["fractions"] == 2 and "Brainstem" in sug["unmatched"]
        goals = [g for g in sug["goals"] if g["structure_id"]]
        # 存成條件組 → 列出 → 別人看得到、不能改
        body = {"prescription": sug["prescription"], "goals": sug["goals"], "fractions": 2, "template_id": "x"}
        item = s._post(f"{base}/items", {"kind": "goalset", "name": "第一版", "body": body})
        assert item["mine"] and item["version"] == 1 and len(item["body"]["goals"]) == len(sug["goals"])
        with pytest.raises(RuntimeError, match="BAD_GOALSET"):
            s._post(f"{base}/items", {"kind": "goalset", "name": "壞的", "body": {"goals": [{"metric": "x"}]}})
        upd = s._patch(f"{base}/items/{item['item_id']}", {"name": "第二版", "version": 1})
        assert upd["name"] == "第二版" and upd["version"] == 2
        with pytest.raises(RuntimeError, match="CHANGED"):
            s._patch(f"{base}/items/{item['item_id']}", {"name": "舊的", "version": 1})
        dose_id = next(x["contentRef"] for x in s.state["layers"] if x["kind"] == "dose")
        ev = s._post(f"{base}/evaluate", {"goals": goals, "dose_series_ids": [dose_id]})["doses"][0]
        res = {r["goal_id"]: r for r in ev["results"]}
        by_goal = {(g["structure"], g["metric"], g["op"]): g for g in goals}
        cord = res[by_goal[("SpinalCord", "max", "<=")]["goal_id"]]
        assert cord["status"] == "unknown" and cord["reason"], "合成 TPS 劑量的網格 z 只到 ±38 mm，脊髓到 ±80：部分覆蓋"
        d98 = res[next(g for g in goals if g["structure"] == "PTV_60" and g["params"].get("volume") == 98)["goal_id"]]
        assert d98["status"] == "fail" and d98["margin"] < -30, "高斯只有 20 Gy：PTV 的覆蓋遠低於 57 Gy"
        assert ev["summary"]["constraint_fail"] >= 1 and ev["summary"]["objective_pass"] >= 1
        # 別人看得到、不能改
        s._headers["X-RTGaia-User"] = "other"
        items = s._get(f"{base}/items?kind=goalset")["items"]
        assert [(i["name"], i["mine"]) for i in items] == [("第二版", False)]
        with pytest.raises(RuntimeError, match="NOT_OWNER"):
            s._patch(f"{base}/items/{items[0]['item_id']}", {"name": "搶", "version": 2})
        with pytest.raises(RuntimeError, match="NOT_OWNER"):
            s._delete(f"{base}/items/{items[0]['item_id']}")

    from rtgaia_core.auth import required_role_for

    assert required_role_for("POST", "/api/v1/planning/templates") == "admin"
    assert required_role_for("GET", "/api/v1/planning/templates") == "viewer"
    assert required_role_for("POST", "/api/v1/studies/x/planning/evaluate") == "viewer"


def test_api_department_templates(case) -> None:  # type: ignore[no-untyped-def]
    with Session(library_root=str(case.root.parent), user="admin") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        goal = {"structure": "SpinalCord", "metric": "max", "op": "<=", "value": 40, "unit": "Gy", "role": "constraint"}
        with pytest.raises(RuntimeError, match="BAD_TEMPLATE"):
            s._post("/api/v1/planning/templates", {"name": "科部頭頸", "goals": [{**goal, "metric": "x"}]})
        t = s._post("/api/v1/planning/templates", {"name": "科部頭頸", "goals": [goal]})
        assert t["template_id"].startswith("dept:") and t["builtin"] is False
        sug = s._post(f"/api/v1/studies/{s.study_id}/planning/suggest", {"template_id": t["template_id"]})
        cord = next(g for g in sug["goals"] if g["structure"] == "SpinalCord")
        assert cord["value"] == 40 and cord["structure_id"], "科部模板也照 TG-263 名稱對結構"
        s._patch(f"/api/v1/planning/templates/{t['template_id']}", {"name": "科部頭頸 v2", "goals": [goal]})
        names = [x["name"] for x in s._get("/api/v1/planning/templates")["templates"]]
        assert "科部頭頸 v2" in names
        s._delete(f"/api/v1/planning/templates/{t['template_id']}")
        assert "科部頭頸 v2" not in [x["name"] for x in s._get("/api/v1/planning/templates")["templates"]]


@pytest.mark.db
def test_goalsets_persist_in_db(case, tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """條件組存在 `planning_item`（migration 0026）：重開 app 還在；版本不對 → 409。"""
    import os

    db_url = os.environ.get("RTGAIA_TEST_DB_URL", "")
    if not db_url:
        pytest.skip("RTGAIA_TEST_DB_URL 未設")
    from rtgaia_server.db.migrate import downgrade_base, upgrade_to_head

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    downgrade_base(db_url)
    upgrade_to_head(db_url)
    goal = {"structure": "PTV_60", "metric": "mean", "op": "<=", "value": 62, "unit": "Gy"}
    with Session(library_root=str(case.root.parent), db_url=db_url, auth="off", user="dr") as s:
        s.load_case(_selection(case), webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/planning"
        item = s._post(f"{base}/items", {"kind": "goalset", "name": "DB", "body": {"goals": [goal]}})
        s._patch(f"{base}/items/{item['item_id']}", {"name": "DB v2", "version": item["version"]})
        with pytest.raises(RuntimeError, match="409"):
            s._patch(f"{base}/items/{item['item_id']}", {"name": "舊版", "version": item["version"]})
    with Session(library_root=str(case.root.parent), db_url=db_url, auth="off", user="dr") as s2:
        s2.load_case(_selection(case), webgl2=False, tier="C")
        rows = s2._get(f"/api/v1/studies/{s2.study_id}/planning/items")["items"]
        assert [(r["name"], r["version"], r["body"]["goals"][0]["value"]) for r in rows] == [("DB v2", 2, 62.0)]


def test_thin_structure_is_not_lost_on_a_coarse_grid() -> None:
    """只有一張 1 mm 切片的結構（像視交叉）：2.5 mm 計算網格每個體素 2 × 2 × 2 的取樣點可能全部落在切片之間 —— 這時
    反過來用結構的體素標記計算體素，不會變成空的（公開病例 PROTEAS 在 2.5 mm 時遇到）。"""
    from types import SimpleNamespace

    from rtgaia_core.planning_jobs import rasterize
    from rtgaia_geom import Grid

    eye = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    mg = Grid(size=(40, 40, 40), spacing=(1.0, 1.0, 1.0), origin=(-20.0, -20.0, -20.0), direction=eye,
              frame_of_reference_uid="1.2.3")  # fmt: skip
    block = np.zeros((1, 6, 6), dtype=np.uint8)
    block[0] = 1
    # z ＝ 0 的一張切片：計算網格的取樣點在 ±0.625 mm，離它都超過半個體素 → 取樣全部錯過
    st = SimpleNamespace(frame_of_reference_uid="1.2.3", offset_ijk=(17, 17, 20), block=block)
    session = SimpleNamespace(
        structure=lambda sid, frame: st, mask_grid_for=lambda f: SimpleNamespace(grid=mg), frame_groups=[]
    )
    calc = Grid(size=(16, 16, 16), spacing=(2.5, 2.5, 2.5), origin=(-18.75, -18.75, -18.75),
                direction=eye, frame_of_reference_uid="1.2.3")  # fmt: skip
    mask = rasterize(session, "chiasm", calc, "1.2.3")
    assert mask.any(), "很薄的結構不會在計算網格上消失"
    kk, jj, ii = np.nonzero(mask)
    assert set(kk.tolist()) <= {7, 8}, "標在結構所在的那一層（z ＝ 0 在第 7、8 層之間）"


def test_body_hot_spot_goal_survives_without_a_body_structure() -> None:
    """沒有 BODY：身體熱點的條件照樣帶出來（沒對到），最佳化的工作再用 CT 推出的身體 —— 以前整條丟掉，熱點沒人管。"""
    structures = [{"structure_id": "roi", "name": "ROI"}, {"structure_id": "duo", "name": "Stomach_duo_planCT"}]
    rx = [{"structure_id": "roi", "name": "ROI", "dose_gy": 50.0, "source": "user"}]
    out = tp.suggest(tp.find_template("builtin:abdomen"), structures, rx, 25)
    body = [g for g in out["goals"] if g["structure"] == "External"]
    assert len(body) == 1 and body[0]["structure_id"] == "" and body[0]["value"] == pytest.approx(55.0)
    assert "External" in out["unmatched"]
