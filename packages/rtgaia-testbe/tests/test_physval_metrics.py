"""驗證機制的比對器先用解析資料測：量尺不準，判定就沒意義。"""

from __future__ import annotations

import math

import numpy as np
import pytest
from rtgaia_dosecalc.physval import metrics
from scipy.special import erfc

R0, S = 100.0, 2.0
"""解析的「Bragg 峰」：z ≤ R0 是 1 ＋ 3g，之後是 4g，g ＝ exp(−(z−R0)²／2S²)；峰在 R0、峰值 4。"""


def _bragg(z: np.ndarray, shift: float = 0.0) -> np.ndarray:
    g = np.exp(-((z - R0 - shift) ** 2) / (2 * S * S))
    return np.where(z <= R0 + shift, 1.0 + 3.0 * g, 4.0 * g)


def _r(frac: float) -> float:
    return R0 + S * math.sqrt(2 * math.log(1 / frac))


Z = (np.arange(300) + 0.5) * 0.5


def test_distal_range_matches_analytic() -> None:
    d = _bragg(Z)
    for frac in (0.9, 0.8, 0.2):
        assert metrics.distal_range(Z, d, frac).value == pytest.approx(_r(frac), abs=0.02)


def test_distal_falloff_and_peak() -> None:
    d = _bragg(Z)
    assert metrics.distal_falloff(Z, d).value == pytest.approx(_r(0.2) - _r(0.8), abs=0.03)
    assert metrics.peak_value(d).value == pytest.approx(4.0, rel=0.005)
    assert metrics.peak_to_entrance(Z, d).value == pytest.approx(4.0, rel=0.005)


def test_range_uncertainty_is_propagated() -> None:
    """雜訊曲線：R80 估計值的散佈 ≈ 函式回報的 σ（±35%）。"""
    rng = np.random.default_rng(3)
    d = _bragg(Z)
    sd = 0.01 * d + 0.002
    vals, sds = [], []
    for _ in range(400):
        noisy = d + rng.normal(0, sd)
        v = metrics.distal_range(Z, noisy, 0.8, sd)
        vals.append(v.value)
        sds.append(v.sd)
    assert np.std(vals) == pytest.approx(np.mean(sds), rel=0.35)
    assert abs(np.mean(vals) - _r(0.8)) < 3 * np.std(vals) / math.sqrt(len(vals)) + 0.02


def test_gamma_1d() -> None:
    d = _bragg(Z)
    _, rate = metrics.gamma_1d(Z, d, d, dose_tol=0.01, dta_mm=0.5)
    assert rate == 1.0
    _, rate = metrics.gamma_1d(Z, d, _bragg(Z, 0.3), dose_tol=0.01, dta_mm=0.5)
    assert rate == 1.0  # 0.3 mm 的位移在 0.5 mm 內
    _, rate = metrics.gamma_1d(Z, d, _bragg(Z, 1.0), dose_tol=0.01, dta_mm=0.5)
    assert rate < 0.99  # 1 mm 的位移在遠端一定抓得到
    _, rate = metrics.gamma_1d(Z, d, d * 1.06, dose_tol=0.01, dta_mm=0.5)
    assert rate < 0.9  # 全域 γ：平台 6%（＝ 峰值的 1.5%）的差抓得到


def test_gaussian_sigma_ignores_halo() -> None:
    x = (np.arange(121) - 60) * 1.0
    core = np.exp(-(x**2) / (2 * 4.0**2))
    halo = 0.01 * np.exp(-(x**2) / (2 * 20.0**2))
    assert metrics.gaussian_sigma(x, core + halo).value == pytest.approx(4.0, rel=0.02)
    assert metrics.gaussian_sigma(x, core).value == pytest.approx(4.0, rel=1e-6)


def test_outside_fraction_matches_erfc() -> None:
    x = (np.arange(4001) - 2000) * 0.05
    p = np.exp(-(x**2) / (2 * 4.0**2))
    assert metrics.outside_fraction(x, p, 6.0) == pytest.approx(
        erfc(6.0 / (4.0 * math.sqrt(2))), rel=0.02
    )  # 0.05 mm 取樣的離散化


def test_histogram_moments() -> None:
    rng = np.random.default_rng(1)
    h, _ = np.histogram(rng.normal(100, 2, 200_000), bins=200, range=(0, 200))
    m, s, n = metrics.histogram_moments(0, 200, h.astype(float))
    assert m == pytest.approx(100, abs=0.02)
    assert s == pytest.approx(2.0, rel=0.02)  # 1 MeV 格寬的離散化 √(4 ＋ 1/12)
    assert n == 200_000
    assert metrics.histogram_core_sigma(0, 200, h.astype(float)) == pytest.approx(2.0, rel=0.03)


def test_pointwise_uses_combined_uncertainty() -> None:
    a = np.ones(10)
    b = a * 1.015
    sd = np.full(10, 0.001)
    assert not metrics.pointwise(a, b, sd, sd, norm=1.0, tol=0.01).passed.all()
    big = np.full(10, 0.003)  # 3σ合併 ≈ 1.3%：1.5% 的差在 1% ＋ 1.3% 內
    assert metrics.pointwise(a, b, big, big, norm=1.0, tol=0.01).passed.all()
