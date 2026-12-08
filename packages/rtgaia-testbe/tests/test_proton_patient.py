"""質子在病人上：Schneider 組成的質子材質（凝態規則的 I 值）、CT → 假體（每個體素的密度）、等效 SPR 曲線與跟臨床
HLUT 的比對、API。要 docker（OpenTOPAS 映像建質子表）的部分沒有就略過；要 GPU 的另外標。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc.ct_calibration import IMPLANT_KEYS, IMPLANT_MATERIALS, builtin_calibration, convert
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.physval.model import Medium, PencilBeam, Phantom, Physics
from rtgaia_dosecalc.proton import g4ref, patient

_TOPAS = topas.status()
_GPU = gpumc.status()
needs_docker = pytest.mark.skipif(not _TOPAS["ready"], reason=f"OpenTOPAS 不能用：{_TOPAS.get('reason')}")
needs_gpu = pytest.mark.skipif(not (_GPU["ready"] and _TOPAS["ready"]),
                               reason=f"GPU 不能用：{_GPU.get('reason') or _TOPAS.get('reason')}")  # fmt: skip


def test_schneider_media_carry_condensed_phase_i_values() -> None:
    media = patient.schneider_media()
    assert len(media) == 25 and media[0].name == "schneider1"
    air, soft, metal = media[0], media[6], media[24]
    assert air.mean_ev is None and metal.mean_ev is None, "氣體與純元素照 Geant4"
    assert soft.mean_ev is not None and 70.0 < soft.mean_ev < 80.0
    assert soft.line().endswith(f" I {soft.mean_ev:.6g}") and " I " not in air.line()
    assert abs(sum(f for _e, f in soft.fractions) - 1.0) < 0.01


def test_phantom_with_per_voxel_density() -> None:
    hu = np.array([[[-700.0, 0.0], [300.0, 1000.0]]])
    ph, info = patient.patient_phantom(hu, builtin_calibration(), (1.0, 2.0, 2.0))
    conv = convert(builtin_calibration(), hu)
    assert np.allclose(ph.density(), conv.density) and (ph.index == conv.material).all()
    plain = Phantom(ph.shape, ph.spacing, ph.media, ph.index)
    assert plain.digest() != ph.digest(), "密度不同的假體不能共用快取"
    with pytest.raises(ValueError, match="per-voxel density|excitation"):
        g4ref._simulate(ph, PencilBeam(), Physics(), 1, 1, 1, Path("/nonexistent"), None, 0.05, None, Path("/x"))
    with pytest.raises(ValueError, match="rho shape"):
        Phantom((1, 1, 1), (1.0, 1.0, 1.0), [Medium("w", 1.0, nist="G4_WATER")], np.zeros((1, 1, 1)),
                rho=np.ones((2, 1, 1)))  # fmt: skip


def _curve(spr_at_0: float = 1.03) -> patient.SprCurve:
    hu = np.arange(-1000.0, 3001.0, 10.0)
    spr = np.where(hu < 0, 1 + hu / 1000.0, spr_at_0 + hu / 2000.0)
    return patient.SprCurve(hu=hu, density=spr, material=np.zeros(len(hu), int), spr=spr, energy_mev=100.0,
                            spread=np.zeros(len(hu)))  # fmt: skip


def test_compare_hlut() -> None:
    curve = _curve(1.03)
    out = patient.compare_hlut(curve, [[-1000, 0.001], [0, 1.0], [1000, 1.5]])
    pts = {p["hu"]: p for p in out["points"]}
    assert pts[0.0]["mc"] == pytest.approx(1.03) and pts[0.0]["diff_percent"] == pytest.approx(3.0)
    bands = {b["band"]: b for b in out["bands"]}
    assert set(bands) == {"lung", "adipose", "soft_tissue", "bone"}
    assert bands["soft_tissue"]["max_abs_percent"] >= 2.9
    for bad, msg in (([[0, 1.0]], "至少兩個"), ([[0, 1.0], [0, 1.1]], "嚴格遞增"), ([[0, -1.0], [10, 1.0]], "負的")):
        with pytest.raises(ValueError, match=msg):
            patient.compare_hlut(curve, bad)


@needs_docker
def test_equivalent_spr_curve(tmp_path_factory) -> None:  # type: ignore[no-untyped-def]
    """內建 Schneider 曲線的等效 SPR：空氣 ≈ 0、肺 0.3、軟組織比水稍高（密度 1.02）、骨 1.4–1.6；HU 越高 SPR 越大
    （骨段交界的小階梯除外）；人體組織在 70–220 MeV 之間差 < 1 %。"""
    from rtgaia_dosecalc.proton import gpu
    from rtgaia_dosecalc.proton import tables as pt

    tb = pt.build(tmp_path_factory.mktemp("ptables"), [*patient.schneider_media(), gpu.WATER], events=None)
    c = patient.spr_curve(builtin_calibration(), tb)
    assert float(c.at(-1000)) < 0.01 and 0.28 < float(c.at(-700)) < 0.34
    assert 1.00 < float(c.at(0)) < 1.05 and 1.35 < float(c.at(1000)) < 1.6
    tissue = c.hu < 1600
    # HU 越高 SPR 越大，兩種例外：Schneider 組成換段（密度連續）的 0.1–0.8 % 小階梯，以及內建密度曲線自己在 HU 101 的
    # 不連續（兩段擬合：1.121 → 1.077 g/cm³，OpenTOPAS 範例的數值）
    steps = np.diff(c.spr[tissue]) / c.spr[tissue][:-1]
    rho_steps = np.diff(c.density[tissue]) / c.density[tissue][:-1]
    jump = rho_steps < -0.01
    assert np.flatnonzero(jump).tolist() == [int((100 + 1000) / 10)], "密度曲線只有 HU 101 那一個跳躍"
    assert steps[~jump].min() > -0.008 and steps[jump][0] < -0.03
    assert float(c.spread[tissue].max()) < 0.01


def test_api_proton_spr(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_testbe import Session

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    with Session(library_root=str(tmp_path / "lib"), user="dr") as s:
        base = "/api/v1/ct-calibrations/builtin-schneider2000/proton-spr"
        with pytest.raises(RuntimeError, match="BAD_ENERGY"):
            s._post(base, {"energy_mev": 5})
        with pytest.raises(RuntimeError, match="BAD_HLUT"):
            s._post(base, {"hlut": "x"})
        if not _TOPAS["ready"]:
            with pytest.raises(RuntimeError, match="PROTON_TABLES_UNAVAILABLE"):
                s._post(base, {})
            return
        out = s._post(base, {"hlut": [[-1000, 0.001], [-700, 0.3], [0, 1.0], [1000, 1.55]]})
        assert len(out["curve"]["hu"]) == 401 and out["curve"]["energy_mev"] == 100.0
        assert {b["band"] for b in out["comparison"]["bands"]} == {"lung", "adipose", "soft_tissue", "bone"}
        with pytest.raises(RuntimeError, match="BAD_HLUT"):
            s._post(base, {"hlut": [[0, 1.0], [0, 1.0]]})


@needs_gpu
def test_bragg_peak_in_ct_material_follows_the_equivalent_spr(tmp_path_factory) -> None:  # type: ignore[no-untyped-def]
    """150 MeV 在 HU 0／300／−700 的均勻 CT 假體裡：R80 × SPR(HU) ＝ 水的 R80（0.5 % 內）—— 引擎實際走的射程跟等效
    SPR 曲線一致（同一份表、每個體素照密度縮放）。"""
    from rtgaia_dosecalc.physval import metrics
    from rtgaia_dosecalc.proton import gpu

    media = patient.schneider_media()
    prep = gpu.prepare(media, tmp_path_factory.mktemp("pgpu"), events=(200, 100))  # 只開電磁：事件庫用小的
    curve = patient.spr_curve(builtin_calibration(), prep.tb, media)
    nz, n, spacing = 300, 21, (1.0, 2.0, 2.0)
    beam, phys = PencilBeam("proton", 150.0, 0.0, 3.0, 3.0), Physics(mode="em")
    water = Phantom((nz, n, n), spacing, [gpu.WATER], np.zeros((nz, n, n), np.uint16))
    r80w = metrics.distal_range(water.z_centers(), gpu.simulate(prep, water, beam, phys, 200_000, 1).idd(), 0.8).value
    for hu in (0.0, 300.0, -700.0):
        ph, _ = patient.patient_phantom(np.full((nz, n, n), hu), builtin_calibration(), spacing, media)
        r80 = metrics.distal_range(ph.z_centers(), gpu.simulate(prep, ph, beam, phys, 200_000, 1).idd(), 0.8).value
        if np.isnan(r80):  # 肺裡射程超過假體：只檢查到得了的
            continue
        assert r80 * float(curve.at(hu)) == pytest.approx(r80w, rel=0.005), hu


@needs_gpu
def test_titanium_slab_pulls_the_range_back_by_its_water_equivalent_thickness(tmp_path_factory) -> None:  # type: ignore[no-untyped-def]
    """HU 0 的假體裡 5 mm 鈦（材料覆寫）：R80 往前移 5 mm × (SPR_鈦 ÷ SPR_HU0 − 1)（0.3 mm 內）。"""
    from rtgaia_dosecalc.physval import metrics
    from rtgaia_dosecalc.proton import gpu

    media = patient.patient_media()
    prep = gpu.prepare(media, tmp_path_factory.mktemp("pgpu_ti"), events=(200, 100))
    nz, n, spacing = 220, 21, (1.0, 2.0, 2.0)
    hu = np.zeros((nz, n, n))
    code = np.zeros(hu.shape, np.uint8)
    code[50:55] = list(IMPLANT_KEYS).index("titanium") + 1
    density = np.where(code > 0, IMPLANT_MATERIALS["titanium"]["density"], 0.0).astype(np.float32)
    beam, phys = PencilBeam("proton", 150.0, 0.0, 3.0, 3.0), Physics(mode="em")
    r80 = {}
    for name, ov, rho in (("plain", None, None), ("ti", code, density)):
        ph, _ = patient.patient_phantom(hu, builtin_calibration(), spacing, media, ov, rho)
        idd = gpu.simulate(prep, ph, beam, phys, 200_000, 1).idd()
        r80[name] = metrics.distal_range(ph.z_centers(), idd, 0.8).value
    spr0 = float(patient.spr_curve(builtin_calibration(), prep.tb, energy_mev=140.0).at(0.0))
    ti = next(r for r in patient.implant_sprs(prep.tb, 140.0) if r["material"] == "titanium")
    assert 3.0 < ti["spr"] < 3.4
    assert r80["plain"] - r80["ti"] == pytest.approx(5.0 * (ti["spr"] / spr0 - 1.0), abs=0.3)
    with pytest.raises(ValueError, match="patient_media"):
        patient.patient_phantom(hu, builtin_calibration(), spacing, patient.schneider_media(), code, density)


@needs_docker
def test_slab_thickness_for_a_stated_water_equivalent_thickness() -> None:
    """標 WET 的板子（range shifter）換成實體厚度：用跟輸運同一個表的 CSDA 射程差 —— 水本身厚度 ＝ WET；PMMA 的
    WET／厚度 ≈ 1.166（Bethe 估的 1.164 差約 0.2 %），70–220 MeV 之間差 < 0.5 %；超過射程拒絕。"""
    import tempfile

    from rtgaia_dosecalc.proton import gpu
    from rtgaia_dosecalc.proton import tables as pt

    cache = Path(tempfile.gettempdir()) / "rtgaia-proton-cache" / "proton-tables"
    tb = pt.build(cache, [*patient.patient_media(), gpu.WATER])
    assert patient.slab_thickness_mm(tb, "water", 1.0, 57.0, 150.0) == pytest.approx(57.0, abs=0.01)
    assert patient.csda_range_mm(tb, "water", 150.0) == pytest.approx(158.0, abs=2.0), "NIST PSTAR 15.8 cm"
    rho = float(IMPLANT_MATERIALS["pmma"]["density"])
    ratios = [w / patient.slab_thickness_mm(tb, "implant_pmma", rho, w, e) for w in (30.0, 57.0)
              for e in (100.0, 150.0, 220.0)]  # fmt: skip
    assert all(1.160 < r < 1.172 for r in ratios), ratios
    assert (max(ratios) - min(ratios)) / min(ratios) < 0.005
    half = patient.slab_thickness_mm(tb, "implant_pmma", rho / 2, 30.0, 150.0)
    assert half == pytest.approx(2 * patient.slab_thickness_mm(tb, "implant_pmma", rho, 30.0, 150.0), rel=1e-6)
    with pytest.raises(ValueError, match="range"):
        patient.slab_thickness_mm(tb, "implant_pmma", rho, 80.0, 100.0)
