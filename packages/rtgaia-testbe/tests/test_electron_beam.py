"""電子射束的示範模型（`rtgaia_dosecalc.electron_beam`）：能譜、品質量的定義、公開參考資料，以及（要 GPU）
角分佈與內建示範模型對公開資料（Narayanasamy 2016，Versa HD）的擬合結果。

示範模型的擬合與驗證（一張高階 GPU 約 50 分鐘）：

    uv run python scripts/fit-electron-demo-model.py --out <目錄> --write-models
"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_dosecalc import electron_beam as eb
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc.engines import topas

_GPU = gpumc.status()
_TOPAS = topas.status()
gpu = pytest.mark.skipif(
    not (_GPU["ready"] and _TOPAS["ready"]),
    reason=f"GPU Monte Carlo 不能用：{_GPU.get('reason') or _TOPAS.get('reason')}",
)


def test_spectrum_and_node_weights() -> None:
    """能譜積分 1；尾巴只在 TAIL_LOW·峰值到峰值；格點權重總和 1，而且保留平均能量（帽子函數對線性函數是精確的）。"""
    e, pdf = eb.spectrum_pdf(9.0, 0.3, 0.2)
    assert np.trapezoid(pdf, e) == pytest.approx(1.0, abs=1e-3)
    below = e < eb.TAIL_LOW * 9.0 - 1e-9
    assert np.all(pdf[below] < 1e-12)
    grid = eb.energy_grid(1.0, 11.0)
    w = eb.node_weights(grid, e, pdf)
    assert w.sum() == pytest.approx(1.0) and np.all(w >= 0)
    mean = np.trapezoid(e * pdf, e) / np.trapezoid(pdf, e)
    assert float(w @ grid) == pytest.approx(mean, abs=0.01)
    # 參數變一點、權重就變一點
    w2 = eb.node_weights(grid, *eb.spectrum_pdf(9.01, 0.3, 0.2))
    assert 0 < np.abs(w2 - w).sum() < 0.02


def test_depth_quality_definitions() -> None:
    """D90／D80／D50 是 dmax 之後的劑量深度；Rp 是 D50 的切線跟制動輻射尾巴的交點；Dx 是尾巴外推到 Rp；Ds 在
    0.5 mm。解析的 PDD：80 ＋ 2z 的建成區、10–20 mm 平台、每 mm 掉 10 到 30 mm，加上尾巴 2 − 0.01z。"""
    z = np.arange(120) + 0.5
    base = np.select([z < 10, z <= 20, z < 30], [80 + 2 * z, 100.0, 100 - 10 * (z - 20)], 0.0)
    tail = 2.0 - 0.01 * z
    q = eb.depth_quality(base + tail, 1.0)
    top = 102.0 - 0.1  # 平台上 z ＝ 10 的值
    for k, level in (("d90_mm", 90.0), ("d80_mm", 80.0), ("d50_mm", 50.0)):
        # 下降段：(302 − 10.01 z)／top ＝ level／100
        assert q[k] == pytest.approx((302.0 - level * top / 100) / 10.01, abs=0.3), k
    assert 9.0 <= q["dmax_mm"] <= 20.0
    assert q["rp_mm"] == pytest.approx(30.0, abs=0.3)
    assert q["dx_percent"] == pytest.approx(1.7 / top * 100, abs=0.1)
    assert q["ds_percent"] == pytest.approx((81.0 + 1.995) / top * 100, abs=0.5)


def test_profile_quality_definitions() -> None:
    """高斯邊緣（σ）的 80–20 % 半影 ＝ 1.683 σ；平的剖面平坦度與對稱性 100 %；腔體卷積讓半影變寬。2 mm 的取樣線性
    內插：半影 10 mm（電子的典型值）差 < 0.05 mm；5 mm 會寬約 0.17 mm。"""
    from scipy.special import erf

    x = (np.arange(200) + 0.5 - 100) * 2.0
    sig = 6.0
    prof = 0.5 * (erf((x + 100) / (np.sqrt(2) * sig)) - erf((x - 100) / (np.sqrt(2) * sig)))
    q = eb.profile_quality(prof, 2.0)
    assert q["penumbra_80_20_mm"] == pytest.approx(1.683 * sig, abs=0.1)
    assert q["width50_mm"] == pytest.approx(200.0, abs=0.2)
    assert q["flatness_percent"] == pytest.approx(100.0, abs=0.05)
    assert q["symmetry_percent"] == pytest.approx(100.0, abs=0.05)
    wide = eb.profile_quality(prof, 2.0, eb.CHAMBER_DIAMETER_MM)
    assert wide["penumbra_80_20_mm"] > q["penumbra_80_20_mm"] + 0.3
    k = eb.chamber_kernel(eb.CHAMBER_DIAMETER_MM, 0.2)
    assert k.sum() == pytest.approx(1.0) and len(k) % 2 == 1


def test_reference_data() -> None:
    """公開參考資料：四個能量、表 4 的九個量與表 5 的三個量（兩個軸）；出處寫在每一筆。"""
    ref = eb.reference()
    assert ref["particle"] == "electron" and ref["source"]["licence"] == "CC BY 3.0"
    assert len(ref["measurements"]) == 4 * 9 + 4 * 6
    v6 = eb.reference_values(ref, 6.0)
    assert v6["d50_mm"]["value"] == pytest.approx(24.0)
    assert v6["rp_mm"]["conditions"]["applicator_mm"] == [200, 200]
    assert v6["penumbra_80_20_mm:x"]["conditions"]["depth_mm"] == pytest.approx(9.5)
    assert all("Narayanasamy 2016 Table" in m["reference"] for m in ref["measurements"])


@pytest.fixture(scope="module")
def tb(tmp_path_factory):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.gpumc import tables

    return tables.build(tmp_path_factory.mktemp("gpumc"), image=topas.IMAGE, g4data=topas.g4data(), extra=eb.EXTRA)


@gpu
def test_angular_spread_widens_the_penumbra_only(tb) -> None:  # type: ignore[no-untyped-def]
    """點射源的角分佈（進網格之後加）：中心軸深度劑量幾乎不變，0.5 R90 的半影變寬；σ ＝ 0 跟沒給一樣（同一個亂數）。"""
    from rtgaia_dosecalc.gpumc import tables

    names = [m[0] for m in tables.materials(eb.EXTRA)]
    geo = eb.Geometry()
    ph = eb.phantom(names, 100.0, 50.0, geo)
    d0, _ = eb.simulate(tb, ph, [6.0], [1.0], "electron", 0.0, 2_000_000)
    d1, _ = eb.simulate(tb, ph, [6.0], [1.0], "electron", 0.06, 2_000_000)
    q0 = eb.depth_quality(eb.central_axis(d0, geo.voxel_xy_mm, 10.0), geo.voxel_z_mm)
    q1 = eb.depth_quality(eb.central_axis(d1, geo.voxel_xy_mm, 10.0), geo.voxel_z_mm)
    assert q1["d50_mm"] == pytest.approx(q0["d50_mm"], abs=0.3)
    depth = q0["d90_mm"] / 2
    p0 = eb.profile_quality(eb.profile(d0, depth, geo.voxel_z_mm, "x", 10.0, geo.voxel_xy_mm), geo.voxel_xy_mm)
    p1 = eb.profile_quality(eb.profile(d1, depth, geo.voxel_z_mm, "x", 10.0, geo.voxel_xy_mm), geo.voxel_xy_mm)
    assert p1["penumbra_80_20_mm"] > p0["penumbra_80_20_mm"] + 2.0
    assert p1["width50_mm"] == pytest.approx(p0["width50_mm"], abs=1.0)


def test_demo_models_fit_records() -> None:
    """內建示範模型（6、9、12、15 MeV）的擬合紀錄：深度劑量的 D90／D80／D50／Rp 跟公開資料差 ≤ 1 mm、Dx ≤ 0.2 %；
    沒拿來擬合的 20 × 20 Rp ≤ 0.5 mm、各能量的半影（四個能量共用一個 k）≤ 1 mm。已知限制（沒有施源器散射源）：
    dmax 淺 1–3.5 mm，表面劑量隨能量越來越低（15 MeV 低約 5.5 %）—— 這兩項只記錄、不設門檻。"""
    models = eb.builtin_models()
    assert sorted(models) == [6.0, 9.0, 12.0, 15.0]
    for m in models.values():
        fit, val = m.fit["fit"], m.fit["validation"]
        for k in ("d90_mm", "d80_mm", "d50_mm", "rp_mm"):
            assert abs(fit[k]["diff"]) <= 1.0, (m.nominal_mev, k)
        assert abs(fit["dx_percent"]["diff"]) <= 0.2
        assert abs(val["rp_mm"]["diff"]) <= 0.5
        for axis in ("x", "y"):
            assert abs(val[f"penumbra_80_20_mm:{axis}"]["diff"]) <= 1.0, (m.nominal_mev, axis)
        assert m.angular_sigma_rad == pytest.approx(m.fit["k_mev_rad"] / m.e_peak_mev, rel=1e-3)
        lines, w = eb.spectrum_lines(m)
        assert len(lines) == len(w) and sum(w) == pytest.approx(1.0, abs=1e-6)


@gpu
@pytest.mark.parametrize("nominal", [6.0, 15.0])
def test_demo_models_reproduce_their_fit(tb, nominal) -> None:  # type: ignore[no-untyped-def]
    """內建示範模型（10 × 10 施源器）用新的亂數重算：深度劑量的品質量跟擬合時記錄的模型值一致（統計範圍內）。"""
    from rtgaia_dosecalc.gpumc import tables

    model = eb.builtin_models()[nominal]
    names = [m[0] for m in tables.materials(eb.EXTRA)]
    q = eb.depth_quality(eb.central_axis(eb.model_dose(tb, names, model, 100.0, 10_000_000, seed=11), 2.0, 10.0), 1.0)
    for k, tol in (("d90_mm", 0.4), ("d80_mm", 0.4), ("d50_mm", 0.4), ("rp_mm", 0.5), ("dmax_mm", 1.5),
                   ("ds_percent", 1.5), ("dx_percent", 0.2)):  # fmt: skip
        assert q[k] == pytest.approx(model.fit["fit"][k]["model"], abs=tol), k
