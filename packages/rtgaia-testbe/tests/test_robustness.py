"""穩健性評估：情境的產生（擺位 × 射程）、情境劑量的寫檔與逐體素最小／最大、送算時的規格檢查、評估的數學
（每個情境的條件、情境通過率、DVH 帶、最差情境、串聯器官報最差情境）；API 用流程測試引擎走一次
（送算 → 情境 → 評估 → 載入逐體素最小與最差情境）。質子 GPU 的端到端在 `test_robustness_proton.py`。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
import pytest
from rtgaia_core import robustness as rb
from rtgaia_dosecalc import robustness as erb
from rtgaia_dosecalc.planning import goals as gl
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_plan

# ── 情境 ──────────────────────────────────────────────────────────────────────


def test_scenario_sets_and_labels() -> None:
    eptn = erb.scenarios({"setup_mm": 3, "range_pct": 3.5, "scenarios": "eptn21"})
    assert len(eptn) == 21 and eptn[0].nominal and eptn[0].label == "nominal"
    assert [s.index for s in eptn] == list(range(21))
    assert {s.range_pct for s in eptn} == {0.0, 3.5, -3.5}
    shifts = {s.setup_mm for s in eptn}
    assert len(shifts) == 7 and (3.0, 0.0, 0.0) in shifts and (0.0, 0.0, -3.0) in shifts
    both = [s for s in eptn if any(s.setup_mm) and s.range_pct]
    assert len(both) == 12, "擺位與射程同時（EPTN：靜態靶區兩種系統誤差一起考慮）"
    lab = {s.label for s in eptn}
    assert {"L 3 mm", "R 3 mm", "P 3 mm", "A 3 mm", "S 3 mm", "I 3 mm", "SPR +3.5%", "L 3 mm · SPR -3.5%"} <= lab
    axes = erb.scenarios({"setup_mm": 3, "range_pct": 3.5, "scenarios": "axes"})
    assert len(axes) == 9 and sum(1 for s in axes if s.range_pct) == 2
    diag = erb.scenarios({"setup_mm": 3, "range_pct": 3.5, "scenarios": "eptn21", "diagonals": True})
    assert len(diag) == 45
    d = next(s for s in diag if all(s.setup_mm))
    assert np.linalg.norm(d.setup_mm) == pytest.approx(3.0, abs=1e-3), "對角的長度一樣是擺位誤差"
    photon = erb.scenarios({"setup_mm": 3, "range_pct": 3.5, "scenarios": "eptn21"}, ranges=False)
    assert len(photon) == 7 and all(not s.range_pct for s in photon), "光子只有擺位"
    custom = erb.scenarios({"scenarios": [{"setup_mm": [0, 0, 0], "range_pct": 0},
                                          {"setup_mm": [2, 0, 0], "range_pct": 2}]})  # fmt: skip
    assert [s.label for s in custom] == ["nominal", "L 2 mm · SPR +2%"], "標稱不重複"
    assert erb.histories_for({}, 4_000_000) == 1_000_000
    assert erb.histories_for({"histories_per_scenario": 9_000_000}, 4_000_000) == 4_000_000


def test_correction_and_writer(tmp_path: Path) -> None:
    nominal = np.array([[[np.nan, 10.0, 20.0, 30.0]]], dtype=np.float32)
    s0 = np.array([[[np.nan, 11.0, 19.0, 30.0]]], dtype=np.float32)
    s1 = np.array([[[np.nan, 12.0, 15.0, 1.0]]], dtype=np.float32)
    c = erb.corrected(nominal, s0, s1)
    assert np.isnan(c[0, 0, 0]) and c[0, 0, 1:].tolist() == pytest.approx([11.0, 16.0, 1.0])
    assert erb.corrected(nominal, None, s1)[0, 0, 2] == pytest.approx(15.0)
    assert np.nanmin(erb.corrected(nominal, s0 * 0 + 40, s1)) >= 0, "不會是負的"
    w = erb.Writer(tmp_path, nominal, {"setup_mm": 3}, histories=10, nominal_histories=40, correlated=True,
                   nominal_uncertainty=0.01)  # fmt: skip
    sc = erb.scenarios({"setup_mm": 3, "scenarios": "axes"}, ranges=False)
    w.add(sc[1], c, histories=10, uncertainty=0.02, seconds=1.0)
    w.add(sc[2], nominal + 5, histories=10, uncertainty=0.02, seconds=1.0)
    summary = w.finish(3.0)
    assert summary["scenarios"] == 3 and summary["correlated_sampling"]
    doc = erb.read(tmp_path)
    assert doc is not None and [r["file"] for r in doc["scenarios"]] == ["dose.npy", "scenario_1.npy", "scenario_2.npy"]
    assert np.load(tmp_path / "scenario_1.npy").dtype == np.float16
    vmin, vmax = np.load(tmp_path / "scenario_min.npy"), np.load(tmp_path / "scenario_max.npy")
    assert vmin[0, 0, 1:].tolist() == pytest.approx([10.0, 16.0, 1.0])
    assert vmax[0, 0, 1:].tolist() == pytest.approx([15.0, 25.0, 35.0])
    assert np.isnan(vmin[0, 0, 0]) and np.isnan(vmax[0, 0, 0])


def test_extreme_value_bias_of_voxel_min_and_max(tmp_path: Path) -> None:
    """雜訊讓逐體素最小往下、最大往上偏：情境之間真的沒差時偏差 ＝ σ_Δ × E[max(0, Z₁…Z_K)]（`extreme_factor`）。
    寫檔時存 σ_標稱、σ_Δ 的均方根，摘要報偏差、最小與最大之間的差有幾成是雜訊、correlated sampling 的效果。"""
    rng = np.random.default_rng(5)
    assert erb.extreme_factor(1) == pytest.approx(1 / np.sqrt(2 * np.pi), abs=1e-4)
    z = np.maximum(rng.standard_normal((200_000, 20)).max(axis=1), 0.0)
    assert erb.extreme_factor(20) == pytest.approx(float(z.mean()), abs=0.01)
    # 只有雜訊：20 個情境 ＝ 標稱 ＋ N(0, 0.6 Gy)
    nominal = np.full((1, 40, 50), 60.0, dtype=np.float32)
    sd = np.full(nominal.shape, 0.6)
    w = erb.Writer(tmp_path / "noise", nominal, {"setup_mm": 3}, histories=10, nominal_histories=40, correlated=True,
                   nominal_uncertainty=0.01, nominal_sigma=np.full(nominal.shape, 0.3))  # fmt: skip
    sc = erb.scenarios({"setup_mm": 3, "scenarios": "eptn21"})[1:]
    assert len(sc) == 20
    for s_ in sc:
        w.add(s_, nominal + rng.normal(0.0, 0.6, nominal.shape), histories=10, uncertainty=0.012,
              raw_uncertainty=0.02, sigma_difference=sd, gain=0.5, seconds=1.0)  # fmt: skip
    summ = w.finish(1.0)["noise"]
    e = erb.extreme_factor(20)
    vmin = np.load(tmp_path / "noise" / "scenario_min.npy")
    assert float((nominal - vmin).mean()) == pytest.approx(e * 0.6, rel=0.05), "預期的偏差跟實際的一樣"
    assert summ["voxel_bias_gy_50"] == pytest.approx(e * 0.6, rel=1e-3) and summ["correlated_gain_50"] == 0.5
    assert summ["spread_noise_fraction_50"] > 0.9, "只有雜訊：最小與最大之間的差幾乎都是雜訊"
    assert summ["nominal_rel_50"] == pytest.approx(0.005) and summ["difference_rel_50"] == pytest.approx(0.01)
    doc = erb.read(tmp_path / "noise")
    assert doc is not None and doc["noise"]["files"]["sigma_difference"] == "scenario_sigma_difference.npy"
    assert np.load(tmp_path / "noise" / "scenario_sigma_difference.npy") == pytest.approx(0.6, rel=1e-6)
    assert doc["scenarios"][1]["difference_rel_50"] == pytest.approx(0.01)
    # 情境之間真的差 8 Gy：差大多是真的
    w2 = erb.Writer(tmp_path / "real", nominal, {"setup_mm": 3}, histories=10, nominal_histories=40,
                    correlated=True, nominal_uncertainty=0.01)  # fmt: skip
    for i, s_ in enumerate(sc[:4]):
        w2.add(s_, nominal + rng.normal(0.0, 0.6, nominal.shape) + (8.0 if i == 0 else 0.0), histories=10,
               uncertainty=0.01, sigma_difference=sd, seconds=1.0)  # fmt: skip
    assert w2.finish(1.0)["noise"]["spread_noise_fraction_50"] < 0.4


def test_evaluate_marks_noise_limited_voxel_wise_goals() -> None:
    """有 σ_Δ 時：逐體素最小的 D95 沒達成、但差距在雜訊偏差以內 → `noise_limited`、`bias_gy`；差很多就不是。
    每個情境的條件也標 `sigma_gy`。"""
    rows, doses, masks = _synthetic()
    stack = np.stack(list(doses.values()))

    def sample(dose: np.ndarray) -> dict[str, gl.StructureDoses]:
        return {k: gl.StructureDoses(np.asarray(dose).ravel()[m].astype(np.float64), 0.001) for k, m in masks.items()}

    structures = [{"structure_id": "ctv", "name": "CTV_60", "role": "target", "serial": False, "color_rgb": None}]
    vmin = stack.min(axis=0)
    d95 = float(np.percentile(vmin.ravel()[masks["ctv"]], 5))
    goals = [gl.Goal("CTV_60", "dose_at_volume", ">=", d95 + 0.5, role="constraint",
                     params={"volume": 95.0, "volume_unit": "%"}, structure_id="ctv", goal_id="near"),
             gl.Goal("CTV_60", "dose_at_volume", ">=", d95 + 20.0, role="constraint",
                     params={"volume": 95.0, "volume_unit": "%"}, structure_id="ctv", goal_id="far")]  # fmt: skip
    noise = {"sigma_nominal": np.full(vmin.shape, 0.3), "sigma_difference": np.full(vmin.shape, 0.6),
             "extreme_factor": 1.5}  # fmt: skip
    rep = rb.evaluate(scenarios=rows, load=lambda r: doses[r["index"]], voxel_min=vmin, voxel_max=stack.max(axis=0),
                      sample=sample, structures=structures, goals=goals, bins=20, noise=noise)  # fmt: skip
    g = {x["goal_id"]: x for x in rep["goals"]}
    near, far = g["near"]["voxel_wise"], g["far"]["voxel_wise"]
    assert near["status"] == "fail" and near["noise_limited"] and near["bias_gy"] == pytest.approx(0.9, rel=0.2)
    assert far["status"] == "fail" and not far["noise_limited"]
    assert g["near"]["nominal"]["sigma_gy"] is not None and "noise_limited" in g["near"]["nominal"]
    plain = rb.evaluate(scenarios=rows, load=lambda r: doses[r["index"]], voxel_min=vmin, voxel_max=stack.max(axis=0),
                        sample=sample, structures=structures, goals=goals, bins=20)  # fmt: skip
    assert "noise_limited" not in plain["goals"][0]["voxel_wise"], "沒有雜訊的資料（確定性的引擎）就不標"


def test_check_spec() -> None:
    spec, why = rb.check_spec(True, proton=True)
    assert why == [] and spec is not None and spec["count"] == 21
    assert (spec["setup_mm"], spec["range_pct"], spec["scenarios"]) == (3.0, 3.5, "eptn21")
    photon, _ = rb.check_spec({}, proton=False)
    assert photon is not None and photon["range_pct"] == 0.0 and photon["count"] == 7
    custom, _ = rb.check_spec({"scenarios": [{"setup_mm": [1, 2, 3], "range_pct": -2}]}, proton=True)
    assert custom is not None and custom["count"] == 2
    for bad, pat in (({"setup_mm": 50}, "setup_mm"), ({"scenarios": "all"}, "scenarios"), ("x", "格式"),
                     ({"setup_mm": 0, "range_pct": 0}, "沒有任何誤差"), ({"histories_per_scenario": 5}, "histories"),
                     ({"scenarios": [{"setup_mm": [1, 2]}]}, "自訂情境"),
                     ({"diagonals": True, "scenarios": "eptn21", "setup_mm": 3}, None)):  # fmt: skip
        out, problems = rb.check_spec(bad, proton=True)
        if pat is None:
            assert out is not None and out["count"] == 45
        else:
            assert out is None and any(pat in p for p in problems), (bad, problems)


# ── 評估的數學 ────────────────────────────────────────────────────────────────


def _synthetic() -> tuple[list[dict], dict[int, np.ndarray], dict[str, np.ndarray]]:
    """一維的「劑量網格」：靶區 0–99、脊髓 100–109。情境 1 靶區有 10 個體素冷到 50 Gy；情境 2 脊髓熱到 50 Gy。"""
    nominal = np.zeros((1, 1, 120), dtype=np.float32)
    nominal[0, 0, :100] = 60.0
    nominal[0, 0, 100:110] = 30.0
    s1 = nominal.copy()
    s1[0, 0, :10] = 50.0
    s2 = nominal.copy()
    s2[0, 0, 100:110] = 50.0
    s2[0, 0, 50] = 66.0
    rows = [{"index": 0, "label": "nominal"}, {"index": 1, "label": "R 3 mm"}, {"index": 2, "label": "SPR +3.5%"}]
    masks = {"ctv": np.arange(100), "cord": np.arange(100, 110)}
    return rows, {0: nominal, 1: s1, 2: s2}, masks


def _evaluate(goals: list[gl.Goal]) -> dict:
    rows, doses, masks = _synthetic()
    stack = np.stack(list(doses.values()))

    def sample(dose: np.ndarray) -> dict[str, gl.StructureDoses]:
        return {k: gl.StructureDoses(dose.ravel()[m].astype(np.float64), 0.001) for k, m in masks.items()}

    structures = [{"structure_id": "ctv", "name": "CTV_60", "role": "target", "serial": False,
                   "color_rgb": [255, 0, 0]},
                  {"structure_id": "cord", "name": "SpinalCord", "role": "oar", "serial": True,
                   "color_rgb": [255, 255, 0]}]  # fmt: skip
    return rb.evaluate(scenarios=rows, load=lambda r: doses[r["index"]], voxel_min=stack.min(axis=0),
                       voxel_max=stack.max(axis=0), sample=sample, structures=structures, goals=goals,
                       bins=60)  # fmt: skip


def _goals() -> list[gl.Goal]:
    return [
        gl.Goal("CTV_60", "dose_at_volume", ">=", 57.0, role="constraint", params={"volume": 95.0, "volume_unit": "%"},
                structure_id="ctv", goal_id="ctv-d95"),
        gl.Goal("SpinalCord", "max", "<=", 45.0, role="constraint", params={"near_max_cc": 0.0}, structure_id="cord",
                goal_id="cord-max"),
        gl.Goal("CTV_60", "max", "<=", 64.0, role="objective", params={"near_max_cc": 0.0}, structure_id="ctv",
                goal_id="ctv-hot"),
    ]  # fmt: skip


def test_evaluate_pass_rate_worst_and_voxel_wise() -> None:
    rep = _evaluate(_goals())
    assert [r["pass"] for r in rep["scenarios"]] == [True, False, False]
    assert rep["scenarios"][1]["failed"] == ["ctv-d95"]
    assert set(rep["scenarios"][2]["failed"]) == {"cord-max", "ctv-hot"}
    assert rep["pass_rate"] == {"passed": 1, "evaluated": 3, "rate": pytest.approx(1 / 3)}
    g = {x["goal_id"]: x for x in rep["goals"]}
    assert g["ctv-d95"]["nominal"]["status"] == "pass" and g["ctv-d95"]["rate"] == pytest.approx(2 / 3)
    assert g["ctv-d95"]["worst"]["scenario"] == 1 and g["ctv-d95"]["worst"]["value"] == pytest.approx(50.0)
    assert g["ctv-d95"]["voxel_wise"]["dose"] == "min" and g["ctv-d95"]["voxel_wise"]["status"] == "fail"
    cord = g["cord-max"]
    assert cord["kind"] == "serial" and cord["report_on"] == "worst", "串聯器官用最差情境報告"
    assert cord["worst"]["value"] == pytest.approx(50.0) and cord["worst"]["scenario"] == 2
    assert cord["voxel_wise"]["dose"] == "max" and cord["voxel_wise"]["value"] == pytest.approx(50.0)
    assert g["ctv-hot"]["report_on"] == "nominal" and g["ctv-hot"]["voxel_wise"]["value"] == pytest.approx(66.0)
    w = rep["worst_scenario"]
    assert w["index"] == 1 and w["reason"] == "target_d98" and w["structure"] == "CTV_60"
    table = {r["structure_id"]: r for r in rep["table"]}
    ctv = {m["metric"]: m for m in table["ctv"]["metrics"]}
    assert ctv["d98"]["nominal"] == pytest.approx(60.0) and ctv["d98"]["worst"] == pytest.approx(50.0)
    assert ctv["d98"]["voxel_dose"] == "min" and ctv["d2"]["voxel_dose"] == "max"
    assert table["ctv"]["pass_rate"]["passed"] == 2, "結構的通過率一樣只看硬限制（熱點是目標）"
    cordm = {m["metric"]: m for m in table["cord"]["metrics"]}
    assert table["cord"]["report_on"] == "worst" and cordm["dnear_max"]["worst"] == pytest.approx(50.0)
    assert cordm["dnear_max"]["worst_scenario"] == 2
    # DVH 帶：情境 1 在 55 Gy 只剩 90% 體積
    edges = np.asarray(rep["dvh"]["edges_gy"])
    band = next(b for b in rep["dvh"]["structures"] if b["structure_id"] == "ctv")
    k = int(np.searchsorted(edges, 55.0))
    assert band["min"][k] == pytest.approx(90.0) and band["max"][k] == pytest.approx(100.0)
    assert band["nominal"][k] == pytest.approx(100.0) and band["worst"][k] == pytest.approx(90.0)
    assert all(lo <= hi for lo, hi in zip(band["min"], band["max"], strict=True))


def test_default_goals_and_no_constraints() -> None:
    goals = rb.default_goals([("ctv", "CTV_60", 60.0)])
    assert [(x.op, x.value, x.role) for x in goals] == [(">=", 57.0, "constraint"), ("<=", 64.2, "objective")]
    rep = _evaluate(goals)
    assert [r["pass"] for r in rep["scenarios"]] == [True, False, True], "情境通過只看硬限制"
    rep2 = _evaluate([])
    assert rep2["pass_rate"]["rate"] is None and rep2["worst_scenario"]["index"] == 1
    assert rb.is_serial({"structure_id": "a", "standard_name": "Brainstem", "name": "BS"})
    assert not rb.is_serial({"structure_id": "a", "standard_name": "Parotid_L", "name": "Lt Parotid"})
    assert rb.is_serial({"structure_id": "a", "standard_name": "Parotid_L"}, {"a"})
    resolved = rb.resolve_goals({"prescription": [{"structure_id": "ctv", "dose_gy": 60}],
                                 "goals": [{"structure": "CTV", "metric": "dose_at_volume", "op": ">=", "value": 95,
                                            "unit": "%Rx", "structure_id": "ctv"},
                                           {"structure": "X", "metric": "mean", "op": "<=", "value": 10}]})  # fmt: skip
    assert len(resolved) == 1 and resolved[0].value == pytest.approx(57.0) and resolved[0].unit == "Gy"


# ── API（流程測試引擎：光子、只有擺位）─────────────────────────────────────────


@pytest.fixture(scope="module")
def case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("synth-robust"))


def _wait(s: Session, base: str, job_id: str, timeout: float = 300.0) -> dict:
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        if time.time() > deadline:
            raise TimeoutError(row)
        time.sleep(0.2)


def test_api_submit_evaluate_and_load(case, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["plan_series_instance_uid"]],
           "dose_uids": [e["tps_dose_series_instance_uid"]],
           "structure_set_uids": [e["rtstruct_series_instance_uid"]]}  # fmt: skip
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        plan = e["plan_sop_instance_uid"]
        with pytest.raises(RuntimeError, match="BAD_ROBUSTNESS"):
            s._post(base, {"plan_sop_uid": plan, "engine": "pipeline-test", "robustness": {"setup_mm": 99}})
        job = s._post(base, {"plan_sop_uid": plan, "engine": "pipeline-test", "grid": "tps",
                             "robustness": {"scenarios": [{"setup_mm": [10, 0, 0], "range_pct": 3},
                                                          {"setup_mm": [0, -10, 0]}]}})  # fmt: skip
        assert job["summary"]["robustness"]["count"] == 3 and job["summary"]["robustness"]["range_pct"] == 0.0
        with pytest.raises(RuntimeError, match="NOT_DONE|NO_SCENARIOS"):
            s._post(f"{base}/{job['job_id']}/robustness", {})
        row = _wait(s, base, job["job_id"])
        assert row["status"] == "done", row
        assert row["dosecalc"]["robustness"]["scenarios"] == 3
        out = tmp_path / "data" / "dosecalc" / job["job_id"] / "out"
        doc = json.loads((out / "scenarios.json").read_text(encoding="utf-8"))
        assert len(doc["scenarios"]) == 3 and not doc["correlated_sampling"], "確定性的引擎不用 S0"
        assert [r["range_pct"] for r in doc["scenarios"]] == [0.0, 0.0, 0.0], "光子沒有射程情境"
        nominal = np.load(out / "dose.npy")
        shifted = np.load(out / "scenario_1.npy").astype(np.float32)
        assert np.nanmax(np.abs(shifted - nominal)) > 0.01, "等中心移 10 mm 劑量會變"
        vmin, vmax = np.load(out / "scenario_min.npy"), np.load(out / "scenario_max.npy")
        ok = np.isfinite(nominal)
        assert (vmin[ok] <= nominal[ok] + 1e-6).all() and (vmax[ok] >= nominal[ok] - 1e-6).all()
        with pytest.raises(RuntimeError, match="NO_ROBUSTNESS"):
            s._get(f"{base}/{job['job_id']}/robustness")
        with pytest.raises(RuntimeError, match="NO_ROBUSTNESS"):
            s._post(f"{base}/{job['job_id']}/robustness/load", {"kind": "worst"})
        # 沒有條件組 → 預設（PTV_60 名稱裡的 60 Gy）
        rep = s._post(f"{base}/{job['job_id']}/robustness", {"prescription_gy": 0.5})
        assert rep["goals_source"] == "default" and len(rep["scenarios"]) == 3
        names = {r["name"]: r for r in rep["table"]}
        assert names["PTV_60"]["kind"] == "target" and names["SpinalCord"]["kind"] == "serial"
        assert names["Lt Parotid"]["kind"] == "oar" and names["SpinalCord"]["report_on"] == "worst"
        assert rep["worst_scenario"]["structure"] == "PTV_60"
        assert {g["label"].split(" ")[0] for g in rep["goals"]} == {"PTV_60"}
        assert s._get(f"{base}/{job['job_id']}/robustness")["generated_at"] == rep["generated_at"]
        # 請求帶的條件
        ptv = names["PTV_60"]["structure_id"]
        goals = [{"structure": "PTV_60", "metric": "max", "op": "<=", "value": 1000, "unit": "Gy",
                  "role": "constraint", "structure_id": ptv}]  # fmt: skip
        rep2 = s._post(f"{base}/{job['job_id']}/robustness", {"goals": goals})
        assert rep2["goals_source"] == "request" and rep2["pass_rate"]["rate"] == 1.0
        assert rep2["goals"][0]["kind"] == "target" and rep2["goals"][0]["worst"]["scenario"] is not None
        # 載入：逐體素最小、最差情境、指定情境
        loaded = s._post(f"{base}/{job['job_id']}/robustness/load", {"kind": "voxel_min"})["results"][0]
        assert "voxel-min" in loaded["text"] and loaded["warnings"]
        worst = s._post(f"{base}/{job['job_id']}/robustness/load", {"kind": "worst"})["results"][0]
        assert "worst" in worst["text"]
        one = s._post(f"{base}/{job['job_id']}/robustness/load", {"kind": "scenario", "index": 2})["results"][0]
        assert "scenario 2" in one["text"]
        layers = {x["contentRef"] for x in s.state["layers"] if x["kind"] == "dose"}
        assert {loaded["series_id"], worst["series_id"], one["series_id"]} <= layers
        with pytest.raises(RuntimeError, match="BAD_INDEX"):
            s._post(f"{base}/{job['job_id']}/robustness/load", {"kind": "scenario", "index": 99})
        # 別人看不到
        s._headers["X-RTGaia-User"] = "other"
        with pytest.raises(RuntimeError, match="404"):
            s._get(f"{base}/{job['job_id']}/robustness")
        s._headers["X-RTGaia-User"] = "dr"
