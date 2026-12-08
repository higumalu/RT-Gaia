"""近接治療的 Monte Carlo（研究用；要 NVIDIA GPU 與 docker 的 OpenTOPAS 映像 —— 截面用 Geant4 算）：
水中的 Λ、g_L(r)、F(r, θ) 對內建示範資料與（本機有的話）AAPM／ESTRO 共識資料；引擎在水假體裡跟 TG-43 一致；
骨頭裡介質中的劑量跟水中的劑量不同；空氣比釋動能強度的快取。完整的比較見 `scripts/brachy-mc-tg43.py`。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc.brachy import engine, mc, sources, validate
from rtgaia_dosecalc.brachy.sources import TG43Source

LOCAL = Path(os.environ.get("RTGAIA_BRACHY_VALIDATION")
             or Path(__file__).resolve().parents[3] / ".rtgaia" / "validation-data" / "brachy")


def _ready() -> str | None:
    from rtgaia_dosecalc.brachy import status

    st = status()
    return None if st["mc_ready"] else st["mc_reason"]


pytestmark = pytest.mark.skipif(_ready() is not None, reason=f"MC 不能用：{_ready()}")


@pytest.fixture(scope="module")
def xs(tmp_path_factory):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.engines import topas

    cache = Path(os.environ.get("RTGAIA_BRACHY_MC_CACHE") or tmp_path_factory.mktemp("brachy-mc"))
    return mc.build_xs(cache, image=topas.IMAGE, g4data=topas.g4data()), cache


def demo() -> TG43Source:
    return sources.library()["rtgaia-demo-hdr-ir192"]


def test_cross_sections(xs) -> None:  # type: ignore[no-untyped-def]
    x, _ = xs
    w = x.index("water")
    # NIST（Hubbell & Seltzer）水的 μ_en/ρ：0.1 MeV 0.02546、0.3 MeV 0.03192、0.5 MeV 0.03299 cm²/g
    for e, ref in ((0.1, 0.02546), (0.3, 0.03192), (0.5, 0.03299)):
        v = np.interp(np.log(e), np.log(x.energies), x.muen_rho[w]) * 10
        assert v == pytest.approx(ref, rel=0.015)
    assert mc.kn_transfer_fraction(np.array([1.0]))[0] == pytest.approx(0.440, abs=0.001)


def test_water_parameters_against_tg43(xs) -> None:  # type: ignore[no-untyped-def]
    """30 cm 水立方體、2 mm 體素、3 億個光子：Λ 對示範資料 ≤ 1 %、g_L（1–5 cm）≤ 1.5 %、F（30–150°、1–5 cm）≤ 2 %；
    本機有共識資料（mHDR-v2）時對它：Λ ≤ 1 %、g_L ≤ 2 %、F ≤ 3 %（示範射源跟 mHDR-v2 尺寸相近、不是同一個）。
    （較大的水箱、1 mm 體素、40 億光子的比較：Λ 0.06 %、g_L 0.25–10 cm ≤ 0.7 %，見 scripts/brachy-mc-tg43.py。）"""
    x, cache = xs
    src = demo()
    model = mc.SourceModel.from_dict(src.mc_model, "Ir-192")  # type: ignore[arg-type]
    kd2 = mc.air_kerma_strength_per_history(x, model, cache)
    assert (cache / f"sk-{x.key}-{model.key()}-{mc.SK_HISTORIES}.json").exists(), "S_K 快取"
    d, s, corner = validate.water_run(x, model, half_mm=150.0, spacing_mm=2.0, histories=300_000_000, kd2=kd2)
    r = [1.0, 2.0, 3.0, 5.0]
    th = [30.0, 60.0, 90.0, 120.0, 150.0]
    p = validate.tg43_from_dose(d, corner, 2.0, src.active_length_cm, r_cm=r, theta_deg=th, r_bin_mm=2.0)
    refs = [src]
    if (LOCAL / "mhdr-v2.json").exists():
        refs.append(TG43Source.from_dict(json.loads((LOCAL / "mhdr-v2.json").read_text()), "local"))
    for ref, tol_g, tol_f in zip(refs, (0.015, 0.02), (0.02, 0.03), strict=False):
        c = validate.compare(p, ref)
        assert c["lambda_ratio"] == pytest.approx(1.0, abs=0.01), ref.id
        assert np.nanmax(np.abs(np.asarray(c["g_ratio"]) - 1)) < tol_g, (ref.id, c["g_ratio"])
        assert np.nanmax(np.abs(np.asarray(c["f_ratio"]) - 1)) < tol_f, (ref.id, c["f_ratio"])


def _inp(hu: np.ndarray, grid, model: str, quantity: str | None = None):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.ct_calibration import builtin_calibration
    from rtgaia_dosecalc.delivery import Delivery
    from rtgaia_dosecalc.package import CalcInput
    from rtgaia_testbe.fixtures import synth_brachy_plan as sbp
    from rtgaia_testbe.fixtures.synth4d import Case, uid

    root = Path(os.environ.get("TMPDIR", "/tmp")) / "brachy-mc-plan"
    case = Case(case_id="bmc", title="", modality="CT", pattern="", source=[], root=root)
    case.patient_id, case.study_uid = "BMC", uid("study", "bmc")
    path, _ = sbp.write(case, uid("for", "bmc"), uid("plan", "bmc"))
    from rtgaia_dosecalc.brachy.brachy_plan import read_brachy_plan

    plan, _ = read_brachy_plan(path)
    assert plan is not None
    opts = {"brachy_delivery": plan.to_wire(), "brachy_sources": {"1": demo().to_dict()}, "brachy_model": model,
            "histories": 200_000_000, **({"dose_quantity": quantity} if quantity else {})}  # fmt: skip
    return CalcInput(engine="brachy", delivery=Delivery([], fractions=plan.fractions), ct_hu=hu.astype(np.float32),
                     ct_grid=grid, dose_grid=grid, calibration=builtin_calibration(), beam_model={},
                     options=opts)  # fmt: skip


def test_engine_mc_in_water_matches_tg43_and_bone_changes_dose(xs, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """合成 HDR 計畫（tandem ＋ 兩個 ovoid）在 25 cm 水立方體裡：MC（介質）對 TG-43 在離停留點 1–4 cm 的地方中位數
    差 ≤ 1.5 %、95 % 的體素 ≤ 4 %。放一塊骨板（y 25–35 mm）：骨裡 D_m,m 跟 D_w,m 不同（μ_en 比 ≠ 1）、骨後面的劑量
    比 TG-43 低（衰減）。"""
    from rtgaia_geom import Grid

    _x, cache = xs
    n, sp = 100, 2.5
    o = -sp * (n - 1) / 2
    grid = Grid(size=(n, n, n), spacing=(sp, sp, sp), origin=(o, o, o), direction=(1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0),
                frame_of_reference_uid="1.2.3")  # fmt: skip
    hu = np.zeros((n, n, n))
    work = cache / "jobs" / "a" / "out"  # 引擎把截面快取在 workdir 的上兩層
    t = engine.run(_inp(hu, grid, "tg43"), work, lambda *a: None).dose_gy
    m = engine.run(_inp(hu, grid, "mc"), work, lambda *a: None)
    assert m.info["dose_quantity"] == "to medium" and m.info["model"] == "mc"
    c = o + np.arange(n) * sp
    zz, yy, xx = np.meshgrid(c, c, c, indexing="ij")
    dist = np.full(hu.shape, np.inf)
    for p in ([0, 0, z] for z in np.arange(-20, 31, 5)):
        dist = np.minimum(dist, np.sqrt((xx - p[0]) ** 2 + (yy - p[1]) ** 2 + (zz - p[2]) ** 2))
    shell = (dist >= 10) & (dist <= 40)
    ratio = m.dose_gy[shell] / t[shell]
    assert np.nanmedian(ratio) == pytest.approx(1.0, abs=0.015)
    assert np.nanpercentile(np.abs(ratio - 1), 95) < 0.04
    assert np.nanmedian(m.uncertainty[shell]) < 0.02
    # 骨板
    bone = hu.copy()
    bone[:, (c >= 25) & (c <= 35), :] = 1000.0
    mm = engine.run(_inp(bone, grid, "mc"), work, lambda *a: None).dose_gy
    mw = engine.run(_inp(bone, grid, "mc", "to water"), work, lambda *a: None).dose_gy
    in_bone = (np.abs(xx) < 15) & (yy >= 27) & (yy <= 33) & (np.abs(zz) < 15)
    behind = (np.abs(xx) < 15) & (yy >= 45) & (yy <= 60) & (np.abs(zz) < 15)
    assert abs(np.nanmedian(mm[in_bone] / mw[in_bone]) - 1) > 0.02, "骨裡 D_m,m ≠ D_w,m"
    assert np.nanmedian(mm[behind] / t[behind]) < 0.97, "骨後面的劑量比 TG-43（全是水）低"
