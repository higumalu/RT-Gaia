"""質子射束模型：光學擬合找回真值、真空傳遞的一致性、內插、序列化（純計算，不需要 GPU）。"""

from __future__ import annotations

import math

import pytest
from rtgaia_dosecalc.proton import nozzle
from rtgaia_dosecalc.proton.beam_model import Layer, Optics, ProtonBeamModel, fit_optics


def test_optics_fit_recovers_the_truth() -> None:
    truth = Optics(4.0, 0.003, -0.4 * 4.0 * 0.003)
    planes = [-200.0, -100.0, 0.0, 100.0, 200.0]
    got, info = fit_optics(planes, [truth.sigma_at(z) for z in planes])
    assert got.sigma_mm == pytest.approx(truth.sigma_mm, rel=1e-9)
    assert got.sigma_theta_rad == pytest.approx(truth.sigma_theta_rad, rel=1e-6)
    assert got.cov_mm_rad == pytest.approx(truth.cov_mm_rad, rel=1e-6)
    assert info["max_residual_mm"] < 1e-9 and not info["weak"]


def test_optics_fit_flags_weak_and_bad_data() -> None:
    _, info = fit_optics([-50.0, 0.0, 50.0], [3.0, 3.0, 3.1])
    assert info["weak"]  # 三個平面、間距 100 mm：發散角約束不足
    with pytest.raises(ValueError):
        fit_optics([0.0, 10.0], [3.0, 3.1])
    with pytest.raises(ValueError):
        fit_optics([-200.0, 0.0, 200.0], [3.0, 5.0, 3.0])  # σ² 對 z 向下彎（中間最大）：不是自由漂移的射束


def test_moving_the_plane_keeps_the_envelope() -> None:
    o = Optics(4.0, 0.003, -0.005)
    for d in (-300.0, -50.0, 120.0):
        moved = o.moved(d)
        for z in (-100.0, 0.0, 250.0):
            assert moved.sigma_at(z) == pytest.approx(o.sigma_at(z + d), rel=1e-12)


def test_source_at_surface_and_interpolation() -> None:
    a = Layer(100.0, 99.5, 0.6, Optics(4.0, 0.003, -0.004), Optics(4.2, 0.003, -0.004), 1.1e8)
    b = Layer(200.0, 199.0, 1.2, Optics(3.0, 0.002, -0.002), Optics(3.2, 0.002, -0.002), 1.3e8)
    m = ProtonBeamModel("t", "t", [b, a])
    mid = m.interpolate(150.0)
    assert mid.energy_mev == pytest.approx(149.25) and mid.protons_per_mu == pytest.approx(1.2e8)
    beam = m.source_at(100.0, -50.0)  # 表面在等中心上游 5 cm
    assert beam.sigma_x_mm == pytest.approx(a.x.sigma_at(-50.0))
    assert beam.cov_x_mm_rad == pytest.approx(a.x.cov_mm_rad - 50.0 * a.x.sigma_theta_rad**2)
    back = ProtonBeamModel.from_json(m.to_json())
    assert back.layers[1].x == a.x and back.layers[0].nominal_mev == 200.0


def test_virtual_nozzle_geometry() -> None:
    s = nozzle.stack(0.0)
    assert sum(t for _, t in s) == pytest.approx(-nozzle.WINDOW_Z)
    assert all(abs(t / nozzle.DZ - round(t / nozzle.DZ)) < 1e-9 for _, t in s)
    lo, hi = nozzle.truth(70.0), nozzle.truth(220.0)
    assert lo.x.sigma_mm > hi.x.sigma_mm and lo.x.cov_mm_rad < 0
    assert math.isclose(lo.sigma_e, 0.42)


def test_outside_the_energy_table_is_an_error() -> None:
    a = Layer(100.0, 99.5, 0.6, Optics(4.0, 0.003, -0.004), Optics(4.0, 0.003, -0.004))
    m = ProtonBeamModel("t", "t", [a])
    assert m.interpolate(100.3).energy_mev == 99.5
    with pytest.raises(ValueError):
        m.interpolate(230.0)  # 以前會默默給 100 MeV 的射束
    got = m.interpolate(100.0)
    got.energy_mev = 0.0
    assert a.energy_mev == 99.5  # 回傳的是複本
    with pytest.raises(ValueError):
        ProtonBeamModel("t", "t", [a, a]).interpolate(100.0)  # 重複的能量層


def test_optics_fit_rejects_unphysical_emittance_and_flags_three_planes() -> None:
    # σ² ＝ 1 − 0.03z ＋ 1e-4 z²：各平面都 > 0，但 A·C − B² ＝ 1e-4 − 2.25e-4 < 0（中間會是負的）
    planes = [-200.0, -100.0, 300.0, 400.0]
    with pytest.raises(ValueError):
        fit_optics(planes, [math.sqrt(1 - 0.03 * z + 1e-4 * z * z) for z in planes])
    _, info = fit_optics([-200.0, 0.0, 200.0], [4.2, 4.0, 4.1])
    assert info["weak"] and math.isnan(info["sd"]["sigma2_mm2"])  # 三個平面：殘差恆為 0，看不出不確定度


def test_air_between_isocentre_and_surface_changes_the_energy() -> None:
    lay = Layer(150.0, 148.0, 1.0, Optics(3.0, 0.003), Optics(3.0, 0.003), air_stopping_mev_per_mm=6e-4)
    m = ProtonBeamModel("t", "t", [lay])
    assert m.source_at(150.0, -200.0).energy_mev == pytest.approx(148.0 + 0.12)  # 少走 200 mm 空氣
    assert m.source_at(150.0, 100.0).energy_mev == pytest.approx(148.0 - 0.06)
    back = ProtonBeamModel.from_json(m.to_json())
    assert back.layers[0].air_stopping_mev_per_mm == 6e-4
    import json

    doc = json.loads(m.to_json())
    doc["format_version"] = 99
    with pytest.raises(ValueError):
        ProtonBeamModel.from_json(json.dumps(doc))


def test_expected_energy_spread_grows_through_the_nozzle() -> None:
    for e in (70.0, 160.0):
        assert nozzle.expected_sigma_e_iso(e) > nozzle.truth(e).sigma_e
    assert nozzle.expected_sigma_e_iso(70.0) == pytest.approx(0.44, abs=0.02)  # 審查用 Bohr 估的 0.44
