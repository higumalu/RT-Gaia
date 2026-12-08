"""GPU Monte Carlo 在均勻靜磁場裡（MR-Linac，研究用）—— 自洽與對 OpenTOPAS（Geant4 DipoleMagnet）的比對。

要 NVIDIA GPU ＋ CuPy、docker 與 OpenTOPAS 映像（物理表在它裡面產生）；缺一樣就整檔略過。驗的是：
* 迴旋半徑：近真空（密度 1e-5）裡的單能電子／正子畫圓，擬合的半徑跟 p／(0.2998·B) 差 < 1%，圓心在 F ＝ q v × B 那側
* Fano 測試（Malkov & Rogers 2016 的平板版；Bouchard & Bielajew 2015：有磁場時射源要等向）：每單位質量均勻、等向的
  1 MeV 電子，水牆 8 mm ＋ 低密度水 2 mm，光子就地沉積 → 低密度層的劑量 ＝ E0 × 每單位質量的電子數。
  密度比 100：B ＝ 0（磁場路徑）／0.35／1.5 T 平行與垂直於板 都在 0.5% 內（統計約 0.1%）；
  密度比 1000、1.5 T：1.5% 內（實測 0.996–1.007）
* 電子回流效應（ERE）與側向偏移：6 MV 能譜平行光束 5 × 5 cm、水 40 mm ／空氣 20 mm ／水，1.5 T 垂直於射束 ——
  空氣前的水（36–40 mm）劑量 B／B0 跟 TOPAS 差 < 3%、空氣後 60–64 mm 差 < 5%；側向偏移（50% 邊的中點）差 < 0.3 mm
* 引擎 `gpu` 帶磁場（Unity 預設）：MU 在磁場裡校正（dmax 仍約 1 cGy／MU）、側向往 +x（HFS 機架 0°）偏、結果記磁場

跑法：`uv run pytest packages/rtgaia-testbe/tests/test_gpumc_magnetic.py`（約 5 分鐘，大部分是 TOPAS）。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc import beam_models, gpumc, phantoms
from rtgaia_dosecalc.delivery import Delivery
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.package import CalcInput

_GPU = gpumc.status()
_TOPAS = topas.status()
pytestmark = pytest.mark.skipif(
    not (_GPU["ready"] and _TOPAS["ready"]),
    reason=f"GPU Monte Carlo 不能用：{_GPU.get('reason') or _TOPAS.get('reason')}",
)


@pytest.fixture(scope="module")
def tb(tmp_path_factory):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.gpumc import tables

    return tables.build(tmp_path_factory.mktemp("gpumc"), image=topas.IMAGE, g4data=topas.g4data())


@pytest.mark.parametrize(("b_t", "energy"), [(0.35, 0.5), (1.5, 2.0)])
def test_gyroradius_and_sense_of_rotation(tb, b_t: float, energy: float) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.benchmarks import mr_linac

    for particle, sign in (("electron", 1.0), ("positron", -1.0)):
        c = mr_linac.gyroradius(tb, b_t, energy, particle)
        assert c["fit"] == pytest.approx(c["radius"], rel=0.01), f"{particle} {b_t} T {energy} MeV：{c}"
        assert c["centre_x"] == pytest.approx(sign * c["radius"], rel=0.03), "電子往 +x（F ＝ −e v × B）、正子往 −x"


@pytest.mark.parametrize(
    ("field", "rho_gas", "tol"),
    [
        ((0.0, 0.0, 0.0), 0.01, 0.005),
        ((0.35, 0.0, 0.0), 0.01, 0.005),
        ((1.5, 0.0, 0.0), 0.01, 0.005),
        ((0.0, 0.0, 1.5), 0.01, 0.005),
        ((1.5, 0.0, 0.0), 0.001, 0.015),
    ],
    ids=["0T", "0.35T-parallel", "1.5T-parallel", "1.5T-perpendicular", "1.5T-parallel-ratio1000"],
)
def test_fano_cavity_in_a_magnetic_field(tb, field, rho_gas: float, tol: float) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.benchmarks import mr_linac

    f = mr_linac.fano(tb, field, rho_gas)
    assert abs(f["ratio"] - 1.0) < tol, f"Fano {f['ratio']:.4f} ± {f['sigma']:.4f}"
    assert f["sigma"] < tol / 2


def test_electron_return_effect_and_lateral_shift_match_topas(tb, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.benchmarks import mr_linac

    case = mr_linac.ere_case()
    m, deep = {}, {}
    for eng in ("gpu", "topas"):
        d = {b: (mr_linac.ere_gpu(tb, case, b) if eng == "gpu" else mr_linac.ere_topas(tmp_path / f"b{b:g}", case, b))
             for b in (0.0, 1.5)}  # fmt: skip
        m[eng] = mr_linac.ere_metrics(d[0.0], d[1.5], case)
        deep[eng] = d
    g, t = m["gpu"], m["topas"]
    assert 1.25 < t["pre-interface 36-40"] < 1.6, f"TOPAS 的 ERE {t}（文獻約 +40%）"
    assert g["pre-interface 36-40"] == pytest.approx(t["pre-interface 36-40"], rel=0.03), m
    assert g["post-interface 60-64"] == pytest.approx(t["post-interface 60-64"], rel=0.05), m
    assert g["deep 80-100"] == pytest.approx(t["deep 80-100"], rel=0.02), m
    assert 0.5 < t["shift 20 mm"] < 2.0 and abs(g["shift 20 mm"] - t["shift 20 mm"]) < 0.3, m


def test_engine_with_a_unity_field(tmp_path_factory) -> None:  # type: ignore[no-untyped-def]
    """引擎 `gpu`（示範 6X FFF、10 × 10、SSD 100、HFS 機架 0°）：Unity 1.5 T 的 MU 在磁場裡校正（dmax 仍約
    1 cGy／MU；dmax 從 15 mm 變 11 mm）；10 cm 深的側向剖面往 +x（病人左）偏 0.5–3 mm；結果與說明記磁場；
    沒有磁場時置中。"""
    from rtgaia_dosecalc import magnetic
    from rtgaia_dosecalc.delivery import Beam, ControlPoint
    from rtgaia_dosecalc.gpumc import engine
    from rtgaia_geom import Grid

    data = tmp_path_factory.mktemp("mr-engine")
    water = {"calibration_id": "water", "name": "water", "demo": False,
             "density": {"type": "points", "points": [[-1000, 0.0012], [0, 1.0], [3000, 2.8]]},
             "materials": {"type": "schneider2000"}}  # fmt: skip
    cps = [ControlPoint(m, 0.0, 0.0, 0.0, (-50.0, 50.0), (-50.0, 50.0)) for m in (0.0, 100.0)]
    beam = Beam(1, "B", 6.0, "FFF", 1000.0, (0.0, -150.0, 0.0), "HFS", 100.0, cps)  # 等中心在水面
    hu, g = phantoms.water_box((300.0, 300.0, 300.0), 5.0, air_margin_mm=20.0)
    grid = Grid(size=(60, 60, 60), spacing=(5.0,) * 3, origin=(-147.5,) * 3, direction=(1, 0, 0, 0, 1, 0, 0, 0, 1),
                frame_of_reference_uid=g.frame_of_reference_uid)  # fmt: skip
    model = beam_models.demo_6xfff()
    unity = magnetic.MagneticField(1.5, (0.0, -1.0, 0.0), "unity").to_wire()
    res = {}
    for name, opts in (("none", {}), ("unity", {"magnetic_field": unity})):
        inp = CalcInput(engine="gpu", delivery=Delivery([beam], fractions=1), ct_hu=hu, ct_grid=g, dose_grid=grid,
                        calibration=water, beam_model=model, options={"histories": 50_000_000, **opts})  # fmt: skip
        res[name] = engine.run(inp, data / name / "out", lambda *_a: None)
    cached = sorted(p.name for p in (data / "calibration").glob("*.json"))
    assert len(cached) == 2 and sum("-B1.5000T_" in n for n in cached) == 1, "MU 校正依磁場分開快取"
    # dmax 的劑量 ≈ 1 Gy（100 MU）：磁場裡的峰比較淺、比較尖（校正用 2 mm 深的格子、這裡 5 mm → 低約 3%）
    for name, lo in (("none", 0.97), ("unity", 0.95)):
        dose = np.nan_to_num(res[name].dose_gy)
        axis = dose[28:32, :, 28:32].mean(axis=(0, 2))
        assert lo < np.convolve(axis, np.ones(3) / 3, mode="same").max() < 1.03, name

    def centre(d: np.ndarray) -> float:
        p = np.nan_to_num(d)[28:32, 50, :].mean(axis=0)  # y 深 ≈ 100 mm（y ＝ 0 是水面），沿 x
        x = -147.5 + 5.0 * np.arange(len(p))
        m = p.max() / 2
        i = int(np.argmax(p > m))
        j = len(p) - 1 - int(np.argmax(p[::-1] > m))
        left = x[i - 1] + (m - p[i - 1]) / (p[i] - p[i - 1]) * 5.0
        right = x[j] + (p[j] - m) / (p[j] - p[j + 1]) * 5.0
        return (left + right) / 2

    shift = centre(res["unity"].dose_gy) - centre(res["none"].dose_gy)
    assert abs(centre(res["none"].dose_gy)) < 0.5
    assert 0.5 < shift < 3.0, f"側向偏移 {shift:.2f} mm"
    info = res["unity"].info
    assert info["magnetic_field"]["beams_lps_t"]["1"] == pytest.approx([0.0, 0.0, -1.5])
    assert info["magnetic_field"]["preset"] == "unity" and magnetic.NOTE in info["notes"]
    assert "magnetic_field" not in res["none"].info
