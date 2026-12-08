"""質子計畫的穩健性情境（GPU）：合成水箱的兩個側野 —— 送算時帶 `robustness`（API 檢查並放進封包），引擎在同一個
工作裡算標稱 ＋ 擺位 ＋ 射程情境；等中心往頭側移 4 mm，高劑量區跟著移；密度 +3.5%（射程變短）兩個對穿野在中線
接不起來，中線的劑量變低；逐體素最小／最大包住標稱。小統計量、小事件庫：只驗流程與方向，不驗數值。"""

from __future__ import annotations

import functools
import json
from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc import robustness as erb
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.package import CalcInput

_GPU = gpumc.status()
_TOPAS = topas.status()
needs_gpu = pytest.mark.skipif(not (_GPU["ready"] and _TOPAS["ready"]),
                               reason=f"GPU 不能用：{_GPU.get('reason') or _TOPAS.get('reason')}")  # fmt: skip


@needs_gpu
def test_proton_scenarios_on_the_ct(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.proton import gpu, plan_dose
    from rtgaia_testbe import Session
    from rtgaia_testbe.fixtures import synth_plan

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "api"))
    case = synth_plan.build(tmp_path / "case", ion=True)
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["ion_plan_series_instance_uid"]]}
    spec = {"scenarios": [{"setup_mm": [0, 0, 4]}, {"range_pct": 3.5}], "histories_per_scenario": 200_000}
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        job = s._post(base, {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "histories": 1_000_000, "grid": "ct",
                             "calc_spacing_mm": 3, "robustness": spec})  # fmt: skip
        s._client.delete(f"{base}/{job['job_id']}", headers=s._headers)  # 引擎在這個測試的行程裡跑（小事件庫）
    summ = job["summary"]["robustness"]
    assert summ["count"] == 3 and summ["range_pct"] == 3.5, "質子有射程情境"
    inp = CalcInput.read(tmp_path / "api" / "dosecalc" / job["job_id"] / "in")
    assert inp.options["robustness"]["count"] == 3
    monkeypatch.setattr(gpu, "prepare", functools.partial(gpu.prepare, events=(200, 100)))
    out = tmp_path / "data" / "dosecalc" / "job" / "out"
    out.mkdir(parents=True)
    steps: list[tuple[str, float, str]] = []
    res = plan_dose.run(inp, out, lambda phase, pct, msg="": steps.append((phase, pct, msg)))
    res.write(out)
    rob = res.info["robustness"]
    assert rob["scenarios"] == 3 and rob["correlated_sampling"], "情境 1/5 的統計量：多算一份低統計量的標稱"
    assert any("S0" in m for _p, _q, m in steps) and any("SPR +3.5%" in m for _p, _q, m in steps)
    pcts = [q for p, q, _m in steps if p == "calculating"]
    assert pcts == sorted(pcts) and max(pcts) <= 95.0 + 1e-6
    doc = json.loads((out / "scenarios.json").read_text(encoding="utf-8"))
    assert [r["label"] for r in doc["scenarios"]] == ["nominal", "S 4 mm", "SPR +3.5%"]
    assert all(r["uncertainty_rel_50"] and r["uncertainty_rel_50"] < 0.2 for r in doc["scenarios"])
    # 雜訊：逐批相減的差值雜訊比兩份各自獨立時小（同一串亂數有一點用，但射程或擺位一改歷史就走散：量到約 0.85–0.93）；
    # 情境劑量的估計挑雜訊小的那個（相對標稱的雜訊不超過「S_k 本身對標稱」）；存 σ_標稱、σ_Δ；摘要報偏差與雜訊比例
    noise = doc["noise"]
    assert noise["files"] == {"sigma_difference": "scenario_sigma_difference.npy",
                              "sigma_nominal": "scenario_sigma_nominal.npy"}  # fmt: skip
    assert 0.0 < noise["correlated_gain_50"] < 1.0, noise
    u_nom = doc["scenarios"][0]["uncertainty_rel_50"]
    for r in doc["scenarios"][1:]:
        assert 0.0 < r["correlated_gain"] < 1.0 and r["estimator"] in ("correlated", "direct"), r
        assert r["difference_rel_50"] < 1.15 * float(np.hypot(r["uncertainty_raw_rel_50"], u_nom)), r
    assert noise["voxel_bias_gy_50"] > 0 and 0.0 < noise["spread_noise_fraction_50"] <= 1.0
    assert rob["noise"]["extreme_factor"] == pytest.approx(erb.extreme_factor(2), abs=1e-3)
    nominal = np.nan_to_num(np.load(out / "dose.npy"))
    up = np.nan_to_num(np.load(out / "scenario_1.npy").astype(np.float32))
    short = np.nan_to_num(np.load(out / "scenario_2.npy").astype(np.float32))
    grid = inp.dose_grid
    ni, nj, nk = grid.size
    kk, jj, ii = np.meshgrid(np.arange(nk), np.arange(nj), np.arange(ni), indexing="ij")
    xyz = grid.index_to_world(np.stack([ii, jj, kk], axis=-1).reshape(-1, 3).astype(np.float64)).reshape(nk, nj, ni, 3)

    def centroid_z(d: np.ndarray) -> float:
        hi = d > 0.5 * np.percentile(d[d > 0], 99.5)
        return float((xyz[..., 2][hi] * d[hi]).sum() / d[hi].sum())

    dz = centroid_z(up) - centroid_z(nominal)
    assert 2.5 < dz < 5.5, f"等中心往頭側（+z）移 4 mm，高劑量區跟著移：{dz:.2f} mm"
    mid = (np.abs(xyz[..., 0]) < 4) & (np.abs(xyz[..., 1]) < 15) & (np.abs(xyz[..., 2]) < 15)
    ratio = float(short[mid].mean() / nominal[mid].mean())
    assert ratio < 0.95, f"射程短 3.5%：兩個對穿野的遠端在中線接不起來（中線劑量比 {ratio:.3f}）"
    vmin, vmax = np.load(out / "scenario_min.npy"), np.load(out / "scenario_max.npy")
    ok = np.isfinite(vmin)
    assert (vmin[ok] <= nominal[ok] + 1e-4).all() and (vmax[ok] >= nominal[ok] - 1e-4).all()
    assert res.info["seconds_transport"] > 0
