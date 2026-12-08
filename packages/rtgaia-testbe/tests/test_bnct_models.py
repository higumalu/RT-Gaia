"""BNCT 的模型（研究用）：血硼、組織比、加權、照射量、當天修正、不確定度 —— 用手算得出來的數字核對。

* 硼的 kerma：σ ＝ 3837 b、平均沉積 2.34 MeV → 每 ppm ¹⁰B 8.65×10⁻¹⁴ Gy·cm²（0.0253 eV）。
* 血硼：照射前後平均（北榮 2023 的範圍 22–29.7 ppm）、線性內插的照射期間平均、二室模型（Kiger 2001 的族群參數）
  在兩段輸注（200 mg/kg/h × 2 h，100 mg/kg/h × 1 h）下的值要落在 Steboronine 人體 PK 的範圍（2 h：24.6–35.8 ppm、
  3 h：24.4–33.3 ppm），而且跟數值積分一致。
* 加權：D_w ＝ CBE·r·C·b ＋ RBE_N·n ＋ RBE_H·h ＋ w_γ·g 逐項手算。
* 照射量：M ＝ 處方 ／ 指標；照射時間不 ∝ 1／血硼；血硼改變時限制器官的最大點換位置；NeuTHOR 的線上累加公式跟
  線性分解一致。
"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_dosecalc.bnct import boron as bo
from rtgaia_dosecalc.bnct import component_maps as cm
from rtgaia_dosecalc.bnct import exposure as ex
from rtgaia_dosecalc.bnct import weighting as wt


def test_boron_kerma_constant_from_cross_section() -> None:
    atoms_per_g = 1e-6 * 6.02214e23 / 10.0129
    kerma = 3837e-24 * atoms_per_g * 2.34 * 1.602177e-13 * 1000.0
    assert kerma == pytest.approx(8.65e-14, rel=2e-3)
    assert cm.KERMA_B10_PER_PPM == pytest.approx(kerma * 0.886, rel=2e-3), "Maxwell 平均（1/v）"
    # 氮 2.2%（ICRU 46 腦）大約等於 2 ppm 的 ¹⁰B
    assert 0.022 * cm.KERMA_N_PER_FRACTION / cm.KERMA_B10_PER_PPM == pytest.approx(2.0, abs=0.1)


def _settings(**kw):  # type: ignore[no-untyped-def]
    s, problems = bo.check_settings(kw)
    assert s is not None, problems
    return s


def test_blood_boron_mean_pre_post_and_constant() -> None:
    s = _settings(samples=[{"time_min": 60, "ppm": 18}, {"time_min": 118, "ppm": 22.0, "role": "pre"},
                           {"time_min": 140, "ppm": 29.7, "role": "post"}])  # fmt: skip
    e = bo.effective_blood_ppm(s)
    assert e.method == "mean_pre_post" and e.ppm == pytest.approx(25.85)
    # 沒標前後：照射時間分得出來
    s = _settings(samples=[{"time_min": 110, "ppm": 30.4}, {"time_min": 170, "ppm": 19.5}],
                  irradiation_start_min=115, irradiation_end_min=165)  # fmt: skip
    assert bo.effective_blood_ppm(s).ppm == pytest.approx(24.95)
    # 只有照射前：用照射前的值、說明
    s = _settings(samples=[{"time_min": 110, "ppm": 26.0, "role": "pre"}])
    e = bo.effective_blood_ppm(s)
    assert e.ppm == 26.0 and e.notes
    s = _settings(method="constant", samples=[{"time_min": 100, "ppm": 24.0, "role": "pre"},
                                              {"time_min": 150, "ppm": 30.0, "role": "post"}])  # fmt: skip
    assert bo.effective_blood_ppm(s).ppm == 24.0
    # 沒有樣本：計畫用的血硼
    e = bo.effective_blood_ppm(_settings(planning_ppm=25))
    assert e.ppm == 25.0 and e.method == "planning"


def test_blood_boron_interpolation_window_average() -> None:
    s = _settings(method="interpolate", samples=[{"time_min": 0, "ppm": 30}, {"time_min": 60, "ppm": 20}],
                  irradiation_start_min=0, irradiation_end_min=60)  # fmt: skip
    assert bo.effective_blood_ppm(s).ppm == pytest.approx(25.0)
    s = _settings(method="interpolate", samples=[{"time_min": 0, "ppm": 30}, {"time_min": 60, "ppm": 20}],
                  irradiation_start_min=30, irradiation_end_min=60)  # fmt: skip
    assert bo.effective_blood_ppm(s).ppm == pytest.approx(22.5)


def test_two_compartment_matches_ode_and_human_pk() -> None:
    from scipy.integrate import solve_ivp

    p = bo.KIGER_2001
    f = bo.B10_FRACTION_OF_BPA

    def rate(t: float) -> float:
        return (200.0 if t < 120 else 100.0 if t < 180 else 0.0) / 60.0 * f

    def rhs(t, y):  # type: ignore[no-untyped-def]
        a1, a2 = y
        return [rate(t) - (p["k10_per_min"] + p["k12_per_min"]) * a1 + p["k21_per_min"] * a2,
                p["k12_per_min"] * a1 - p["k21_per_min"] * a2]  # fmt: skip

    times = np.array([30.0, 120.0, 150.0, 180.0, 240.0])
    sol = solve_ivp(rhs, (0, 240), [0, 0], t_eval=times, max_step=0.5, rtol=1e-8, atol=1e-10)
    ode = sol.y[0] / p["v1_kg_per_kg"]
    model = bo.two_compartment(times, bo.STEBORONINE_SCHEDULE)
    np.testing.assert_allclose(model, ode, rtol=2e-3)
    c2h, c3h = model[1], model[3]
    assert 24.6 <= c2h <= 35.8 and 24.4 <= c3h <= 33.3, (c2h, c3h)
    assert model[4] < c3h, "停藥後下降"


def test_two_compartment_anchored_to_samples() -> None:
    times = [100.0, 130.0, 160.0]
    pred = bo.two_compartment(np.array(times), bo.STEBORONINE_SCHEDULE)
    samples = [{"time_min": t, "ppm": 0.9 * c} for t, c in zip(times, pred, strict=True)]
    s = _settings(method="two_compartment", samples=samples,
                  irradiation_start_min=120, irradiation_end_min=170)  # fmt: skip
    e = bo.effective_blood_ppm(s)
    assert e.scale == pytest.approx(0.9, rel=1e-6)
    grid = np.linspace(120, 170, 121)
    expected = 0.9 * np.trapezoid(bo.two_compartment(grid, bo.STEBORONINE_SCHEDULE), grid) / 50.0
    assert e.ppm == pytest.approx(expected, rel=1e-6)
    assert e.curve and e.notes, "沒給輸注方案：用預設並說明"


def test_boron_settings_are_checked() -> None:
    for bad in ({"method": "x"}, {"samples": [{"time_min": 1}]}, {"samples": [{"time_min": 1, "ppm": -2}]},
                {"irradiation_start_min": 10, "irradiation_end_min": 5}, {"planning_ppm": 0},
                {"samples": [{"time_min": 1, "ppm": 2, "role": "during"}]}):  # fmt: skip
        s, problems = bo.check_settings(bad)
        assert s is None and problems, bad


def test_tissue_ratios_and_classes() -> None:
    assert bo.tumour_ratio_from_pet(3.4) == pytest.approx(3.4), "台灣：腫瘤比 ＝ PET 的 T/N"
    assert bo.tumour_ratio_from_pet(3.4, 1.5) == pytest.approx(5.1)
    with pytest.raises(ValueError):
        bo.tumour_ratio_from_pet(0)
    assert bo.tissue_of("GTV_primary") == "tumour" and bo.tissue_of("x", "PTV") == "tumour"
    assert bo.tissue_of("Oral Mucosa") == "mucosa" and bo.tissue_of("Skin_5mm") == "skin"
    assert bo.tissue_of("Carotid_L") == "blood" and bo.tissue_of("Brainstem") == "brain"
    assert bo.tissue_of("Parotid_L") == "normal"


def test_parameter_sets() -> None:
    ids = [p.set_id for p in wt.builtin_sets()]
    assert ids[0] == wt.DEFAULT_SET_ID == "taipei-vgh-2023"
    assert set(ids) == {"taipei-vgh-2023", "japan-neucure-jhn002", "finland-fir1-hn", "bnl-brain"}
    for p in wt.builtin_sets():
        assert p.sources and set(p.cbe) == set(bo.TISSUES) and set(p.ratios) == set(bo.TISSUES)
        assert p.set_id in p.label() and "RBE_H" in p.label()
    jp, fi, vgh, bnl = (wt.find_set(i) for i in ("japan-neucure-jhn002", "finland-fir1-hn", "taipei-vgh-2023",
                                                   "bnl-brain"))  # fmt: skip
    assert (jp.rbe_fast, jp.rbe_nitrogen, jp.cbe["tumour"], jp.cbe["mucosa"]) == (2.4, 2.9, 4.0, 4.9)
    assert (vgh.rbe_fast, vgh.rbe_nitrogen, vgh.w_gamma, vgh.cbe["tumour"]) == (3.2, 3.2, 1.0, 3.8)
    # 黏膜：日本 CBE 4.9 × 比 1 ≈ 芬蘭 CBE 2.5 × 比 2（每單位血硼的權重差不多）
    assert jp.cbe["mucosa"] * jp.ratios["mucosa"] == pytest.approx(fi.cbe["mucosa"] * fi.ratios["mucosa"], abs=0.11)
    assert bnl.cbe_for("mucosa") == (1.3, True), "BNL 沒有黏膜的 CBE：用一般組織並標出"
    assert wt.find_set("nope") is None


def test_weighted_dose_by_hand() -> None:
    vgh = wt.find_set("taipei-vgh-2023")
    w = wt.weights_for(vgh, "tumour", 3.5, 25.0)
    parts = wt.weighted_components(1e-4, 2e-5, 3e-5, 5e-5, w, monitor=100.0)
    assert float(parts["boron"]) == pytest.approx(100 * 3.8 * 3.5 * 25 * 1e-4)
    assert float(parts["nitrogen"]) == pytest.approx(100 * 3.2 * 2e-5)
    assert float(parts["fast"]) == pytest.approx(100 * 3.2 * 3e-5)
    assert float(parts["photon"]) == pytest.approx(100 * 1.0 * 5e-5)
    assert float(parts["total"]) == pytest.approx(3.3460, abs=1e-4)
    # 沒給比值：參數組的預設
    assert wt.weights_for(vgh, "skin", None, 25.0).ratio == 1.5


def test_uncertainty_propagation() -> None:
    u = dict(wt.UNCERTAINTY_DEFAULTS)
    only_boron = {"boron": 1.0, "nitrogen": 0.0, "fast": 0.0, "photon": 0.0}
    rel = wt.relative_uncertainty(only_boron, {"boron": 0.01}, u, tumour=True)
    assert float(rel) == pytest.approx(np.sqrt(0.01**2 + 0.05**2 + 0.05**2 + 0.075**2 + 0.15**2))
    rel_bio = wt.relative_uncertainty(only_boron, {"boron": 0.01}, u, tumour=True, biological=True)
    assert float(rel_bio) == pytest.approx(np.sqrt(float(rel) ** 2 + 0.2**2))
    mixed = {"boron": 3.0, "nitrogen": 0.0, "fast": 1.0, "photon": 0.0}
    rel = wt.relative_uncertainty(mixed, {}, u, tumour=False)
    b2 = 0.05**2 + 0.05**2 + 0.075**2 + 0.10**2
    assert float(rel) == pytest.approx(np.sqrt(9 * b2 + 0.10**2) / 4.0)
    _, problems = wt.check_uncertainty({"blood_boron": 3})
    assert problems


def _vox(beta, other, name="x"):  # type: ignore[no-untyped-def]
    return ex.StructureVoxels(name, name, np.asarray(beta, float), np.asarray(other, float))


def test_exposure_formula_and_not_inverse_to_blood_boron() -> None:
    # 一個體素：每 MU 每 ppm 血硼 0.028 Gy-Eq 硼、0.3 Gy-Eq 非硼（25 ppm 時非硼佔 30%）
    v = {"m": _vox([0.028], [0.3], "m")}
    rx = None
    lim = [{"structure_id": "m", "metric": "max", "limit_gy_eq": 12.0}]
    e25 = ex.solve(v, 25.0, prescription=rx, constraints=lim, rate_mu_per_min=60.0)
    assert e25.monitor == pytest.approx(12.0 / (25 * 0.028 + 0.3))
    assert e25.minutes == pytest.approx(e25.monitor / 60.0) and e25.limiting["name"] == "m"
    e275 = ex.solve(v, 27.5, prescription=rx, constraints=lim)
    ratio = e275.monitor / e25.monitor
    assert ratio == pytest.approx(1.0 / (0.7 * 1.1 + 0.3))
    assert 0.92 < ratio < 0.95, "血硼高 10%，照射量少約 6.5%，不是 9%"


def test_prescription_limited_by_constraint() -> None:
    v = {"t": _vox([0.1, 0.12, 0.08, 0.2, 0.15], [0.05] * 5, "GTV"), "m": _vox([0.1], [0.1], "Mucosa")}
    rx = {"structure_id": "t", "metric": "d80", "dose_gy_eq": 20.0}
    per = ex.metric_value(25 * np.array([0.1, 0.12, 0.08, 0.2, 0.15]) + 0.05, "d80")
    e = ex.solve(v, 25.0, prescription=rx, constraints=[])
    assert e.monitor == pytest.approx(20.0 / per) and e.rows[0]["met"]
    lim = [{"structure_id": "m", "metric": "max", "limit_gy_eq": 12.0}]
    e = ex.solve(v, 25.0, prescription=rx, constraints=lim)
    assert e.limiting["kind"] == "constraint" and e.monitor == pytest.approx(12.0 / (25 * 0.1 + 0.1))
    assert e.rows[0]["met"] is False and e.rows[1]["met"] is True
    e = ex.solve(v, 25.0, prescription=rx, constraints=lim, respect_limits=False)
    assert e.limiting["kind"] == "prescription" and e.rows[1]["met"] is False
    assert ex.check_metric("d80") and ex.check_metric("max") and not ex.check_metric("v20")


def test_limiting_point_moves_with_blood_boron() -> None:
    # A 硼多、B 非硼多：20 ppm 時 B 最高，30 ppm 時 A 最高 —— 要在整個器官上重找最大值
    v = {"m": _vox([1.0, 0.5], [0.0, 12.0], "m")}
    lim = [{"structure_id": "m", "metric": "max", "limit_gy_eq": 12.0}]
    assert ex.solve(v, 20.0, prescription=None, constraints=lim).monitor == pytest.approx(12.0 / 22.0)
    assert ex.solve(v, 30.0, prescription=None, constraints=lim).monitor == pytest.approx(12.0 / 30.0)
    table = ex.correction_table(v, prescription=None, constraints=lim, planned_ppm=25.0, rate_mu_per_min=6.0)
    assert [r["blood_ppm"] for r in table] == list(np.arange(15.0, 36.0))
    mus = [r["monitor"] for r in table]
    assert all(a >= b for a, b in zip(mus, mus[1:], strict=False)), "血硼越高照射量越少"
    assert next(r for r in table if r["blood_ppm"] == 25.0)["ratio_to_plan"] == pytest.approx(1.0)


def test_remaining_monitor_and_neuthor_formula() -> None:
    v = _vox([1.0, 0.5], [0.0, 12.0])
    # 先用 20 ppm 照 0.3 MU，之後血硼結果是 30 ppm：剩下的照射量讓最大值到 12
    rest = ex.remaining_monitor(v, "max", 12.0, [(0.3, 20.0)], 30.0)
    total = 0.3 * (20 * v.beta + v.other) + rest * (30 * v.beta + v.other)
    assert total.max() == pytest.approx(12.0, rel=1e-6)
    assert ex.remaining_monitor(v, "max", 1.0, [(10.0, 20.0)], 30.0) == 0.0
    # NeuTHOR：D ＝ Σ (CR/CR_ref)·[Ḋ_B·(BC_meas/BC_plan) ＋ Ḋ_other]·Δt；計數率固定時 ＝ 線性分解
    beta, other, plan_ppm, meas_ppm = 0.03, 0.2, 25.0, 28.0
    rate_mu_s = 1.0  # 參考計數率時每秒 1 MU
    d = ex.neuthor_accumulated(np.full(600, 1.0), 1.0, np.full(600, 1.0), plan_ppm * beta * rate_mu_s,
                               other * rate_mu_s, meas_ppm, plan_ppm)  # fmt: skip
    assert d == pytest.approx(600 * (meas_ppm * beta + other))
    # 計數率變一半 → 劑量一半（監測量只改強度，不改能譜）
    d_half = ex.neuthor_accumulated(np.full(600, 0.5), 1.0, np.full(600, 1.0), plan_ppm * beta, other, meas_ppm,
                                    plan_ppm)  # fmt: skip
    assert d_half == pytest.approx(d / 2)
