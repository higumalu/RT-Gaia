"""BNCT 的後處理（研究用）在合成的分量圖上：分量圖的格式、加權劑量的組成、每個結構的指標、照射量與限制、
線性（照射量加倍 → 劑量加倍）、只改血硼的重算、敏感度、候選射束方向的排序。

假體：空氣裡半徑 75 mm 的水球（頭），腫瘤是 (−40, 0, 0) 半徑 15 mm 的球、黏膜是 (0, 40, 0) 半徑 12 mm 的球、
皮膚是外面 5 mm 的殼；射束從 −x 側進來（方向 +x），開口 120 mm、準直器到皮膚 50 mm。
"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_dosecalc.bnct import component_maps as cm
from rtgaia_dosecalc.bnct import forward as fw
from rtgaia_dosecalc.bnct import postprocess as pp
from rtgaia_geom import Grid

RX = {"structure_id": "t", "metric": "d80", "dose_gy_eq": 20.0}
LIMITS = [{"structure_id": "m", "metric": "max", "limit_gy_eq": 12.0},
          {"structure_id": "s", "metric": "max", "limit_gy_eq": 11.0}]  # fmt: skip


@pytest.fixture(scope="module")
def phantom():  # type: ignore[no-untyped-def]
    g = Grid(size=(50, 40, 40), spacing=(4.0, 4.0, 4.0), origin=(-98.0, -78.0, -78.0),
             direction=(1, 0, 0, 0, 1, 0, 0, 0, 1), frame_of_reference_uid="1.2.3")  # fmt: skip
    ni, nj, nk = g.size
    kk, jj, ii = np.meshgrid(np.arange(nk), np.arange(nj), np.arange(ni), indexing="ij")
    w = g.index_to_world(np.stack([ii, jj, kk], -1).reshape(-1, 3)).reshape(nk, nj, ni, 3)
    r = np.linalg.norm(w, axis=-1)
    hu = np.where(r < 75, 0.0, -1000.0).astype(np.float32)
    body = r < 75
    masks = {
        "t": np.linalg.norm(w - np.array([-40.0, 0, 0]), axis=-1) < 15,
        "m": np.linalg.norm(w - np.array([0, 40.0, 0]), axis=-1) < 12,
        "s": body & (r > 70),
    }
    maps = cm.synthetic(hu, g, entry_lps=[-75.0, 0, 0], direction_lps=[1.0, 0, 0], aperture_mm=120, gap_mm=50,
                        transport_boron_ppm=25.0)  # fmt: skip
    specs = [pp.StructureSpec("t", "GTV", "tumour", masks["t"], role="target"),
             pp.StructureSpec("m", "Mucosa", "mucosa", masks["m"]),
             pp.StructureSpec("s", "Skin", "skin", masks["s"])]  # fmt: skip
    return {"grid": g, "hu": hu, "body": body, "masks": masks, "maps": maps, "specs": specs, "w": w}


def test_component_maps_format_and_roundtrip(phantom, tmp_path) -> None:  # type: ignore[no-untyped-def]
    maps = phantom["maps"]
    assert set(cm.ALL_KEYS) <= set(maps.maps) and set(cm.ALL_KEYS) <= set(maps.sd)
    assert cm.check(maps) == [] and maps.demo
    assert maps.meta["monitor"]["rate_mu_per_min"] == pytest.approx(60.0)
    maps.write(tmp_path / "c")
    back = cm.read(tmp_path / "c")
    assert back.grid.to_wire() == maps.grid.to_wire() and back.meta["source_id"] == cm.DEMO_SOURCE_ID
    for k in cm.ALL_KEYS:
        np.testing.assert_array_equal(back[k], maps[k])
        np.testing.assert_array_equal(back.sd[k], maps.sd[k])
    bad = cm.ComponentMaps(grid=maps.grid, maps={k: v for k, v in maps.maps.items() if k != "photon_gy"})
    assert any("photon_gy" in p for p in cm.check(bad))


def test_synthetic_thermal_peak_depth(phantom) -> None:  # type: ignore[no-untyped-def]
    g, maps = phantom["grid"], phantom["maps"]
    ni, nj, nk = g.size
    axis = maps["thermal_flux"][nk // 2, nj // 2, :]
    x = g.index_to_world(np.stack([np.arange(ni), np.full(ni, nj // 2), np.full(ni, nk // 2)], 1))[:, 0]
    inside = x > -75
    peak_depth = x[inside][np.argmax(axis[inside])] + 75
    assert 12 <= peak_depth <= 28, "熱中子峰約在 2 cm"
    # 硼劑量 ∝ 熱中子注量；身體外（空氣）的氮 ＝ 0
    np.testing.assert_allclose(maps["boron_gy_per_ppm"], cm.KERMA_B10_PER_PPM * maps["thermal_flux"], rtol=1e-5)
    assert float(maps["nitrogen_gy"][~phantom["body"]].max()) == 0.0


def _evaluate(phantom, **kw):  # type: ignore[no-untyped-def]
    args = {"blood_ppm": 25.0, "parameter_set_id": None, "prescription": RX, "constraints": LIMITS,
            "body": phantom["body"], "planned_ppm": 25.0, **kw}  # fmt: skip
    return pp.evaluate(phantom["maps"], phantom["specs"], **args)


def test_weighted_dose_and_structure_table(phantom) -> None:  # type: ignore[no-untyped-def]
    res, arr = _evaluate(phantom)
    maps, masks = phantom["maps"], phantom["masks"]
    m = res["exposure"]["monitor"]
    assert m > 0 and res["exposure"]["minutes"] == pytest.approx(m / 60.0)
    np.testing.assert_allclose(arr["total"], arr["boron"] + arr["nitrogen"] + arr["fast"] + arr["photon"], rtol=1e-5,
                               atol=1e-6)  # fmt: skip
    assert float(arr["total"][~phantom["body"]].max()) == 0.0, "身體外是 0"
    rows = {r["structure_id"]: r for r in res["structures"]}
    t = rows["t"]
    # 腫瘤（VGH：CBE 3.8、沒有 PET 時 T/B 3.0、RBE 3.2）：最大值手算
    b, n, h, g = (maps[k][masks["t"]] for k in ("boron_gy_per_ppm", "nitrogen_gy", "fast_neutron_gy", "photon_gy"))
    by_hand = m * (3.8 * 3.0 * 25.0 * b + 3.2 * n + 3.2 * h + 1.0 * g)
    assert t["max_gy_eq"] == pytest.approx(float(by_hand.max()), rel=1e-5)
    assert t["mean_gy_eq"] == pytest.approx(float(by_hand.mean()), rel=1e-5)
    assert t["cbe"] == 3.8 and t["ratio"] == 3.0 and t["tissue_ppm"] == pytest.approx(75.0)
    assert t["boron_share"] > 0.85, "腫瘤的加權劑量大多來自硼"
    # 腫瘤的體素在圖上用腫瘤的參數（優先序）：最大值的位置對得上
    k = np.argwhere(masks["t"])[int(np.argmax(by_hand))]
    assert float(arr["total"][tuple(k)]) == pytest.approx(t["max_gy_eq"], rel=1e-5)
    assert t["max_lps"] == pytest.approx(list(phantom["grid"].index_to_world(np.array([[k[2], k[1], k[0]]]))[0]))
    assert t["d98_gy_eq"] <= t["d80_gy_eq"] <= t["d50_gy_eq"] <= t["d2_gy_eq"] <= t["max_gy_eq"]
    assert 0 < t["uncertainty_max"] < t["uncertainty_max_with_biology"]
    dvh = t["dvh"]
    assert dvh["volume_pct"][0] == pytest.approx(100.0) and dvh["volume_pct"][-1] == 0.0
    assert np.all(np.diff(dvh["volume_pct"]) <= 1e-9)
    assert rows["m"]["cbe"] == 4.9 and rows["m"]["ratio"] == 1.0
    # 物理劑量：組織的硼濃度 × b ＋ 其他
    assert float(arr["physical"][tuple(k)]) == pytest.approx(
        m * float(75.0 * maps["boron_gy_per_ppm"][tuple(k)] + maps["nitrogen_gy"][tuple(k)]
                  + maps["fast_neutron_gy"][tuple(k)] + maps["photon_gy"][tuple(k)]), rel=1e-5)  # fmt: skip
    assert np.nanmax(arr["uncertainty"]) > 0


def test_limits_and_prescription(phantom) -> None:  # type: ignore[no-untyped-def]
    res, _ = _evaluate(phantom)
    rows = {(r["kind"], r["structure_id"]): r for r in res["exposure"]["rows"]}
    m = res["exposure"]["monitor"]
    assert m == pytest.approx(min(r["allowed_mu"] for r in rows.values()))
    lim = next(r for r in rows.values() if r["limiting"])
    assert res["exposure"]["limiting"] == lim["name"]
    assert all(r["met"] for r in rows.values() if r["kind"] == "constraint")
    # 不管限制：照處方
    res2, _ = _evaluate(phantom, respect_limits=False)
    assert res2["exposure"]["monitor"] == pytest.approx(rows[("prescription", "t")]["allowed_mu"])
    t = next(r for r in res2["structures"] if r["structure_id"] == "t")
    assert t["d80_gy_eq"] == pytest.approx(20.0, rel=1e-6)


def test_linearity_and_blood_boron_reevaluation(phantom) -> None:  # type: ignore[no-untyped-def]
    res, arr = _evaluate(phantom, exposure_mu=500.0)
    res2, arr2 = _evaluate(phantom, exposure_mu=1000.0)
    np.testing.assert_allclose(arr2["total"], 2 * arr["total"], rtol=1e-5)
    assert res["exposure"]["fixed"] is True
    # 血硼 25 → 30：照射量下降，但比 25/30 少（非硼的部分不變）
    a, _ = _evaluate(phantom)
    b, _ = _evaluate(phantom, blood_ppm=30.0)
    ratio = b["exposure"]["monitor"] / a["exposure"]["monitor"]
    assert 25.0 / 30.0 < ratio < 1.0
    # 修正表在 30 ppm 那一列 ＝ 直接用 30 ppm 算的
    row = next(r for r in a["correction_table"] if r["blood_ppm"] == 30.0)
    assert row["monitor"] == pytest.approx(b["exposure"]["monitor"], rel=1e-9)
    # 跟輸運的硼差太多 → 提醒
    c, _ = _evaluate(phantom, blood_ppm=40.0)
    assert any("25%" in n for n in c["notes"])


def test_sensitivity_and_parameter_sets(phantom) -> None:  # type: ignore[no-untyped-def]
    res, _ = _evaluate(phantom)
    cases = {c["case"]: c for c in res["sensitivity"]}
    assert {"blood_minus", "blood_plus", "tumour_ratio_minus", "tumour_ratio_plus"} <= set(cases)
    assert {"set:japan-neucure-jhn002", "set:finland-fir1-hn", "set:bnl-brain"} <= set(cases)

    def val(case: str, sid: str) -> float:
        return next(r["value_gy_eq"] for r in cases[case]["rows"] if r["structure_id"] == sid)

    assert val("blood_minus", "t") < val("blood_plus", "t")
    assert val("tumour_ratio_minus", "t") < val("tumour_ratio_plus", "t")
    assert val("tumour_ratio_minus", "m") == pytest.approx(val("tumour_ratio_plus", "m")), "黏膜不受腫瘤比影響"
    res_bnl, _ = _evaluate(phantom, parameter_set_id="bnl-brain")
    assert any("CBE" in n for n in res_bnl["notes"]), "BNL 沒有黏膜的 CBE：要說明"
    with pytest.raises(ValueError):
        _evaluate(phantom, parameter_set_id="nope")


def test_rank_directions(phantom) -> None:  # type: ignore[no-untyped-def]
    cands = fw.rank_directions(phantom["hu"], phantom["grid"], phantom["masks"]["t"], {"Mucosa": phantom["masks"]["m"]},
                               aperture_mm=120, gap_mm=50)  # fmt: skip
    best = cands[0]
    assert best["direction_lps"][0] > 0.8, "腫瘤靠 −x 那側：射束從 −x 進來"
    assert best["entry_lps"][0] < -60 and not best["collision"]
    assert best["wet_deepest_mm"] < 70
    scores = [c["target_thermal_min"] for c in cands if not c["collision"]]
    assert scores == sorted(scores, reverse=True)
    assert any(c["kind"] == "nearest_skin" for c in fw.rank_directions(
        phantom["hu"], phantom["grid"], phantom["masks"]["t"], {}, aperture_mm=120, gap_mm=50, keep=100))
    # 準直器碰到身體：開口到皮膚的距離比身體往外凸的還遠時不會碰
    far = fw.rank_directions(phantom["hu"], phantom["grid"], phantom["masks"]["t"], {}, aperture_mm=120, gap_mm=5)
    assert all(c["collimator_clearance_mm"] is not None for c in far)
