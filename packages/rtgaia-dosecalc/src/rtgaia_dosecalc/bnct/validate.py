"""BNCT 參考引擎的驗證題（`scripts/validate-bnct.py` 跑全部、測試跑小統計量的版本）。

* kerma：由 G4NDL 算的 kerma —— 0.0253 eV 每 ppm ¹⁰B 對文獻 8.66×10⁻¹⁴ Gy·cm²（≤ 0.5%）、1/v；本機有 ICRU 63 表時
  逐點比（只在本機）。
* in_air：真空薄層量出口的三個能群通量，對射源描述算出來的值（射源取樣與 track-length 計分；≤ 1%，統計內）。
* water：示範射束、20 cm 水箱 —— 熱中子峰深度（文獻：超熱射束在水中約 2 cm；10–30 mm）；能量收支（1e-6）；
  輸運放 30 ppm 時 kerma 法對直接沉積法（深 > 6 mm；硼 ≤ 2%、快中子 ≤ 3%）、反應率的碰撞計數對 track-length。
* sab_off：變異測試 —— 關掉 S(α,β)，熱中子峰要變 > 20%（要被抓到）。
* nitrogen：變異測試 —— 腦的 N 1.84% → 2.2%，氮劑量要變 (2.2−1.84)/2.2 ≈ 16%（線性）。
* cross：Geant4 對 OpenMC（ENDF/B-VIII.0），水箱與修改的 Snyder 頭，熱通量、硼、氮、快中子、光子。兩段：
  * 資料庫照各自的（library）：Geant4 用 G4NDL 4.7.1 自帶的熱散射（水的 H 是 JEFF-3.3 的 S(α,β)）。熱通量、硼、氮
    ≤ 4%：差的來源已經查清楚是水的 S(α,β) 評價（JEFF-3.3 在 0.0253 eV 的 σ 比 ENDF/B-VIII.0 高 5.5%，擴散長度較短，
    中央軸的熱通量高 2–3%）；4% ＝ 這個評價差（水 2.2%、頭 2.4–2.8%）＋ 1% 程式差。
  * 熱散射資料相同（matched，有 ENDF/B-VIII.0 的 Geant4 熱散射資料時，`matched_tsl_dir()`）：熱通量、硼、氮 ≤ 1%
    ——兩個程式本身的差；同時報兩次 Geant4 的比（`tsl_effect`）＝ 評價差的大小。
  * 快中子 ≤ 4%：還有 H、O 的 JEFF-3.3／ENDF/B-VIII.0 截面與角分佈的差（實測 −1.9%～＋1.2%）。
  * 光子 ≤ 5%：射束 γ 在增建區差很多（Geant4 有電子輸運，OpenMC 的電子是 thick-target 近似、局部沉積），所以從
    2 cm 深開始比；中子捕獲 γ 的產生量兩邊一致（0.1% 內），但 Geant4 沉積在假體裡的少 1.5–4%（熱散射相同時水
    −3.9%、頭 −3.7%），原因還沒查清楚（光子輸運的模型差；單能 2.2 MeV 光子束只差 0.3–0.6%）。

計分區域（`CROSS_REGION`）：熱通量、硼、氮用射束軸 ± 1 cm；快中子、光子的統計差，用 ± 5 cm。總和比的統計誤差由
每個體素的批次不確定度算（兩個引擎平方和）；門檻 ＝ 限值 ＋ 3σ。另報中央軸剖面逐深度的最大差（> 峰 20% 的地方）。
"""

from __future__ import annotations

import math
import os
import warnings
from pathlib import Path
from typing import Any

import numpy as np

from . import g4run, kerma, materials, phantoms
from .g4run import BnctSim, VoxelPhantom
from .source import BeamSource, beam_quality, demo_thor_like, group_flux

LITERATURE_B10_KERMA = 8.66e-14
"""0.0253 eV 每 ppm ¹⁰B 的 kerma（Gy·cm²），文獻常用值（σ ≈ 3837 b、局部 2.34 MeV）。"""
LIMITS = {
    "b10_kerma": 0.005, "in_air": 0.01, "budget": 1e-6, "kerma_vs_direct_boron": 0.02,
    "kerma_vs_direct_fast": 0.03, "sab_off_min_change": 0.20, "cross_thermal": 0.04, "cross_boron": 0.04,
    "cross_nitrogen": 0.04, "cross_fast": 0.04, "cross_photon": 0.05, "matched_thermal": 0.01,
    "matched_boron": 0.01, "matched_nitrogen": 0.01, "matched_fast": 0.04, "matched_photon": 0.05,
}  # fmt: skip
PEAK_RANGE_MM = (10.0, 30.0)
CROSS_REGION = {"thermal_flux": (10.0, 0.0), "boron_gy_per_ppm": (10.0, 0.0), "nitrogen_gy": (10.0, 0.0),
                "fast_gy": (50.0, 0.0), "photon_gy": (50.0, 20.0)}  # fmt: skip
"""交叉比較的計分區域：(側向半寬 mm, 從多深開始 mm)。"""
MATCHED_TSL_ENV = "RTGAIA_BNCT_MATCHED_TSL"
MATCHED_TSL_NAME = "ThermalScattering_XS_JEFF33_TSL_ENDFB80_HighPrecision"
"""跟 OpenMC 同一個評價（ENDF/B-VIII.0）的 Geant4 熱散射資料（CERN 發佈的 Geant4 替代熱散射資料之一）。"""


def matched_tsl_dir() -> Path | None:
    """ENDF/B-VIII.0 的 Geant4 熱散射目錄：`RTGAIA_BNCT_MATCHED_TSL`，或 `.rtgaia/tools/geant4-tsl/<名稱>`；
    沒有就 None。"""
    v = os.environ.get(MATCHED_TSL_ENV, "").strip()
    cands = [Path(v).expanduser()] if v else []
    cands.append(Path(__file__).resolve().parents[5] / ".rtgaia" / "tools" / "geant4-tsl" / MATCHED_TSL_NAME)
    for c in cands:
        if (c / g4run.TSL_PROBE).is_file():
            return c
    return None


def kerma_check(validation_root: Path | None = None) -> dict[str, Any]:
    ref = kerma.thermal_reference()
    e = np.array([2.53e-8, 1e-6])
    kb = kerma.boron_per_ppm(e)
    one_over_v = float(kb[1] / kb[0] / math.sqrt(2.53e-8 / 1e-6))
    brain = dict(materials.ICRU46_BRAIN)
    k22 = kerma.material_kerma(brain)
    k184 = kerma.material_kerma({**brain, "N": 0.0184, "O": brain["O"] + 0.022 - 0.0184})
    n_change = float(1.0 - k184[1, 0] / k22[1, 0])
    out: dict[str, Any] = {
        "b10_kerma_gy_cm2": ref["boron_gy_cm2_per_ppm"], "b10_sigma_barn": ref["sigma_b10_barn"],
        "b10_vs_literature": ref["boron_gy_cm2_per_ppm"] / LITERATURE_B10_KERMA - 1.0,
        "one_over_v_ratio": one_over_v, "nitrogen_change_184_to_22": n_change,
        "pass": abs(ref["boron_gy_cm2_per_ppm"] / LITERATURE_B10_KERMA - 1.0) <= LIMITS["b10_kerma"]
        and abs(one_over_v - 1.0) < 0.02 and abs(n_change - (0.022 - 0.0184) / 0.022) < 1e-3,
    }  # fmt: skip
    out["icru63"] = icru63_compare(validation_root)
    return out


def icru63_compare(root: Path | None = None) -> dict[str, Any] | None:
    """本機有 ICRU 63 的 kerma 表時（`<validation-data>/icru63/<組織>.csv`：energy_mev,kerma_gy_cm2）逐點比總 kerma。
    表的授權不允許進 repo，只在本機比。"""
    from ..benchmarks import validation_data_dir

    d = (root or validation_data_dir()) / "icru63"
    if not d.is_dir():
        return None
    out: dict[str, Any] = {}
    for p in sorted(d.glob("*.csv")):
        comp = materials.TISSUES.get(p.stem)
        if comp is None:
            continue
        rows = np.array([[float(v) for v in ln.split(",")[:2]] for ln in p.read_text().splitlines()
                         if ln and not ln.startswith("#") and ln[0].isdigit()])  # fmt: skip
        km = kerma.material_kerma(dict(comp[0])).sum(axis=0)
        mine = np.interp(np.log(rows[:, 0]), np.log(kerma.energies()), km)
        ratio = mine / rows[:, 1]
        out[p.stem] = {"energies_mev": rows[:, 0].tolist(), "ratio": ratio.tolist(),
                       "max_abs_diff": float(np.max(np.abs(ratio - 1.0)))}  # fmt: skip
    return out


def in_air_check(src: BeamSource, histories: int, *, cache_dir: Path, threads: int | None = None) -> dict[str, Any]:
    ph, place = phantoms.vacuum_slab(src.radius_mm)
    sim = g4run.simulate(ph, src, place, histories, 11, cache_dir=cache_dir, world="vacuum", nthreads=threads)
    area_vox = ph.spacing[1] * ph.spacing[2] / 100.0
    rate = src.rate_per_s()
    analytic = group_flux(src)
    out: dict[str, Any] = {"histories": sim.histories, "seconds": sim.seconds}
    worst = 0.0
    for g in ("thermal", "epithermal", "fast"):
        mc = float(getattr(sim, f"{g}_flux").sum() * area_vox / src.area_cm2 * rate)
        rel = mc / analytic[g] - 1.0
        n_eff = sim.histories * analytic[g] / sum(analytic.values())
        out[g] = {"mc": mc, "analytic": analytic[g], "diff": rel, "stat": 1.0 / math.sqrt(max(n_eff, 1.0))}
        worst = max(worst, abs(rel) - 3 * out[g]["stat"])
    out["beam_quality"] = beam_quality(src)
    out["pass"] = worst <= LIMITS["in_air"]
    return out


def _central(a: np.ndarray, ph: VoxelPhantom, half_mm: float = 10.0) -> np.ndarray:
    """射束軸（假體 x、y 的中央）± half_mm 的平均 → 深度剖面。"""
    def sel(axis: int) -> slice:
        n, d = ph.shape[axis], ph.spacing[axis]
        c = n * d / 2
        lo = int(max(0, math.floor((c - half_mm) / d)))
        hi = int(min(n, math.ceil((c + half_mm) / d)))
        return slice(lo, hi)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # 遮罩外（空氣）整層都是 NaN
        return np.nanmean(a[:, sel(1), sel(2)], axis=(1, 2))


def peak_depth(profile: np.ndarray, dz: float, z0: float = 0.0) -> float:
    k = int(np.argmax(profile))
    z = z0 + (k + 0.5) * dz
    if 0 < k < len(profile) - 1:
        a, b, c = profile[k - 1], profile[k], profile[k + 1]
        den = a - 2 * b + c
        if den != 0:
            z += 0.5 * (a - c) / den * dz
    return float(z)


def budget_residual(sim: BnctSim) -> float:
    b = sim.budget
    rest = sum(v for k, v in b.items() if k != "incident")
    return float((b["incident"] - rest) / b["incident"])


def water_checks(src: BeamSource, histories: int, *, cache_dir: Path, threads: int | None = None) -> dict[str, Any]:
    ph0, place = phantoms.water_box(spacing_mm=(2.0, 10.0, 10.0))
    sim0 = g4run.simulate(ph0, src, place, histories, 1, cache_dir=cache_dir, nthreads=threads)
    th = _central(sim0.thermal_flux, ph0)
    peak = peak_depth(th, ph0.spacing[0])
    ph30, place30 = phantoms.water_box(spacing_mm=(2.0, 10.0, 10.0), boron_ppm=30.0)
    sim30 = g4run.simulate(ph30, src, place30, histories, 2, cache_dir=cache_dir, nthreads=threads)
    deep = slice(3, None)  # 深 > 6 mm
    kb = float((sim30.boron_gy_per_ppm[deep] * 30.0).sum())
    db = float(sim30.direct["boron"][deep].sum())
    kf, df = float(sim30.fast_gy[deep].sum()), float(sim30.direct["fast"][deep].sum())
    mass_kg = ph30.voxel_volume_cm3 / 1000.0  # 水 1 g/cm³
    mev = g4run.MEV_TO_J
    eps = kerma.b10_q_mev() - kerma.B10_EXCITED_FRACTION * kerma.LI7_GAMMA_MEV
    count = float(sim30.direct["count_boron"].sum())
    tl = float((sim30.boron_gy_per_ppm * 30.0).sum() * mass_kg / mev / eps)
    e_per_reaction = float(sim30.direct["boron"].sum() * mass_kg / mev / count) if count else math.nan
    off = g4run.simulate(ph0, src, place, histories, 1, cache_dir=cache_dir, nthreads=threads, thermal=False)
    th_off = _central(off.thermal_flux, ph0)
    change = float(abs(th_off.max() / th.max() - 1.0))
    res = {
        "thermal_peak_mm": peak, "thermal_peak_value_per_source": float(th.max()),
        "budget_residual": [budget_residual(sim0), budget_residual(sim30), budget_residual(off)],
        "kerma_vs_direct_boron": db / kb - 1.0, "kerma_vs_direct_fast": df / kf - 1.0,
        "b10_reactions_collision_vs_tracklength": count / tl - 1.0, "b10_energy_per_reaction_mev": e_per_reaction,
        "h_captures_per_history": sim0.meta["reactions_per_history"]["h_n_gamma"],
        "sab_off": {"thermal_peak_mm": peak_depth(th_off, ph0.spacing[0]), "peak_value_change": change},
        "seconds": [sim0.seconds, sim30.seconds, off.seconds], "histories": sim0.histories,
        "profiles": {"z_mm": ph0.centers(0).tolist(), "thermal": th.tolist(), "thermal_sab_off": th_off.tolist(),
                     "epithermal": _central(sim0.epithermal_flux, ph0).tolist(),
                     "boron_per_ppm": _central(sim0.boron_gy_per_ppm, ph0).tolist(),
                     "fast": _central(sim0.fast_gy, ph0).tolist(), "photon": _central(sim0.photon_gy, ph0).tolist()},
    }  # fmt: skip
    res["pass"] = bool(
        PEAK_RANGE_MM[0] <= peak <= PEAK_RANGE_MM[1]
        and max(abs(v) for v in res["budget_residual"]) <= LIMITS["budget"]
        and abs(res["kerma_vs_direct_boron"]) <= LIMITS["kerma_vs_direct_boron"]
        and abs(res["kerma_vs_direct_fast"]) <= LIMITS["kerma_vs_direct_fast"]
        and change > LIMITS["sab_off_min_change"]
    )
    return res


CROSS_KEYS = (("thermal_flux", "thermal"), ("boron_gy_per_ppm", "boron"), ("nitrogen_gy", "nitrogen"),
              ("fast_gy", "fast"), ("photon_gy", "photon"))  # fmt: skip


def _lateral(ph: VoxelPhantom, axis: int, half_mm: float) -> slice:
    n, d = ph.shape[axis], ph.spacing[axis]
    c = n * d / 2
    return slice(int(max(0, math.floor((c - half_mm) / d))), int(min(n, math.ceil((c + half_mm) / d))))


def _region_sum(sim: BnctSim, key: str, sel: tuple[slice, ...], keep: np.ndarray) -> tuple[float, float]:
    """區域內的總和與它的相對統計誤差（每個體素的批次 σ，平方和）。"""
    v = getattr(sim, key)[sel]
    sd = sim.sd.get(_sd_key(key))
    sd = np.zeros_like(v) if sd is None else np.where(np.isfinite(sd[sel]), sd[sel], 0.0)
    ok = keep & np.isfinite(v)
    total = float(np.sum(v[ok]))
    err = float(np.sqrt(np.sum((sd[ok] * v[ok]) ** 2)) / total) if total > 0 else math.nan
    return total, err


def compare(a: BnctSim, b: BnctSim, ph: VoxelPhantom, mask: np.ndarray | None = None, depth_mm: float = 100.0,
            z0_mm: float = 0.0, kind: str = "cross") -> dict[str, Any]:  # fmt: skip
    """兩個引擎同一題：`CROSS_REGION` 的區域、到 `depth_mm` 的總和比（a／b − 1）與統計誤差；中央軸 ± 1 cm 剖面
    逐深度的最大差（> 峰 20% 的地方）。`kind`：限值用 cross_*（各自的資料庫）或 matched_*（熱散射資料相同）。"""
    z = ph.centers(0) - z0_mm
    out: dict[str, Any] = {}
    for key, name in CROSS_KEYS:
        half, zmin = CROSS_REGION[key]
        zsel = (z >= zmin) & (z <= depth_mm)
        sel = (slice(None), _lateral(ph, 1, half), _lateral(ph, 2, half))
        keep = np.broadcast_to(zsel[:, None, None], ph.shape)[sel]
        if mask is not None:
            keep = keep & mask[sel]
        sa, ea = _region_sum(a, key, sel, keep)
        sb, eb = _region_sum(b, key, sel, keep)
        if sa <= 0 or sb <= 0:
            continue  # 兩邊有一邊沒有這個分量（例如水裡沒有氮）
        ratio = sa / sb - 1.0
        stat = math.hypot(ea, eb) if math.isfinite(ea) and math.isfinite(eb) else math.nan
        va, vb = getattr(a, key), getattr(b, key)
        if mask is not None:
            va, vb = np.where(mask, va, np.nan), np.where(mask, vb, np.nan)
        zp = (z >= 0) & (z <= depth_mm)
        pa, pb = _central(va, ph)[zp], _central(vb, ph)[zp]
        ok = np.isfinite(pa) & np.isfinite(pb) & (pb > 0)
        big = ok & (pb > 0.2 * np.max(pb[ok])) if ok.any() else ok
        prof = float(np.max(np.abs(pa[big] / pb[big] - 1.0))) if big.any() else math.nan
        limit = LIMITS[f"{kind}_{name}"]
        allowed = limit + 3 * (stat if math.isfinite(stat) else 0.0)
        out[key] = {"sum_ratio_minus_1": ratio, "max_profile_diff": prof, "stat_1sigma": stat, "limit": limit,
                    "region": f"+-{half:g} mm, depth {zmin:g}-{depth_mm:g} mm", "pass": abs(ratio) <= allowed,
                    "profile_a": pa.tolist(), "profile_b": pb.tolist()}  # fmt: skip
    return out


def _sd_key(key: str) -> str:
    names = {"boron_gy_per_ppm": "boron", "nitrogen_gy": "nitrogen", "fast_gy": "fast", "photon_gy": "photon"}
    return names.get(key, key)


def _tsl_effect(cmp_default: dict[str, Any], cmp_matched: dict[str, Any]) -> dict[str, float]:
    """熱散射評價的影響：Geant4（自帶的熱散射）／Geant4（ENDF/B-VIII.0）− 1，由兩段對 OpenMC 的比換算。"""
    out = {}
    for key in ("thermal_flux", "boron_gy_per_ppm", "nitrogen_gy"):
        if key in cmp_default and key in cmp_matched:
            out[key] = (1 + cmp_default[key]["sum_ratio_minus_1"]) / (1 + cmp_matched[key]["sum_ratio_minus_1"]) - 1
    return out


def cross_checks(src: BeamSource, histories: int, *, cache_dir: Path, threads: int | None = None,
                 matched_tsl: Path | None = None) -> dict[str, Any]:  # fmt: skip
    """Geant4 對 OpenMC：水箱與 Snyder 頭。`matched_tsl`（預設 `matched_tsl_dir()`）有的話再用跟 OpenMC 同一個
    熱散射評價跑一次 Geant4（matched），並報熱散射評價的影響（`tsl_effect`）。"""
    from . import openmc_ref

    matched = matched_tsl if matched_tsl is not None else matched_tsl_dir()
    own = g4run.tsl_id(g4run.tsl_dir())
    if matched is not None and g4run.tsl_id(matched) == own:
        matched = None  # 引擎本來就用這份：不用再跑
    out: dict[str, Any] = {"geant4_thermal_data": own, "openmc_library": openmc_ref.LIBRARY,
                           "matched_thermal_data": g4run.tsl_id(matched) if matched is not None else None}  # fmt: skip
    ph, place = phantoms.water_box(spacing_mm=(2.0, 10.0, 10.0))
    hp, hplace, masks = phantoms.snyder_head(5.0)
    cases = {"water": (ph, place, 1, None, 100.0, 0.0),
             "snyder_head": (hp, hplace, 3, hp.index > 0, 120.0, hplace.centre_mm[2])}  # fmt: skip
    for case, (p, pl, seed, mask, depth, z0) in cases.items():
        g = g4run.simulate(p, src, pl, histories, seed, cache_dir=cache_dir, nthreads=threads)
        o = openmc_ref.simulate(p, src, pl, histories, seed, cache_dir=cache_dir, nthreads=threads)
        res: dict[str, Any] = {"compare": compare(g, o, p, mask=mask, depth_mm=depth, z0_mm=z0),
                               "seconds": {"geant4": g.seconds, "openmc": o.seconds},
                               "h_captures": {"geant4": g.meta["reactions_per_history"]["h_n_gamma"],
                                              "openmc": o.meta["h_captures_per_history"]}}  # fmt: skip
        if case == "water":
            res["thermal_peak_mm"] = {"geant4": peak_depth(_central(g.thermal_flux, p), p.spacing[0]),
                                      "openmc": peak_depth(_central(o.thermal_flux, p), p.spacing[0])}  # fmt: skip
        else:
            brain = masks["brain"]
            res["brain_mean"] = {k: float(np.mean(getattr(g, k)[brain]) / np.mean(getattr(o, k)[brain]) - 1)
                                 for k, _ in CROSS_KEYS}  # fmt: skip
        if matched is not None:
            gm = g4run.simulate(p, src, pl, histories, seed, cache_dir=cache_dir, nthreads=threads, tsl=matched)
            res["matched"] = compare(gm, o, p, mask=mask, depth_mm=depth, z0_mm=z0, kind="matched")
            res["h_captures"]["geant4_matched"] = gm.meta["reactions_per_history"]["h_n_gamma"]
            res["tsl_effect"] = _tsl_effect(res["compare"], res["matched"])
            res["seconds"]["geant4_matched"] = gm.seconds
        out[case] = res
    out["pass"] = all(v["pass"] for case in cases for part in ("compare", "matched")
                      for v in out[case].get(part, {}).values())  # fmt: skip
    return out


def run_all(histories: int, *, cache_dir: Path, threads: int | None = None, openmc: bool = True,
            matched_tsl: Path | None = None) -> dict[str, Any]:  # fmt: skip
    src = demo_thor_like()
    res: dict[str, Any] = {"source": src.id, "histories": histories, "kerma": kerma_check()}
    res["in_air"] = in_air_check(src, histories, cache_dir=cache_dir, threads=threads)
    res["water"] = water_checks(src, histories, cache_dir=cache_dir, threads=threads)
    if openmc:
        from . import openmc_ref

        st = openmc_ref.status()
        res["cross"] = cross_checks(src, histories, cache_dir=cache_dir, threads=threads,
                                    matched_tsl=matched_tsl) if st["ready"] else {"skipped": st["reason"]}
    res["engine_version"] = g4run.engine_version()
    return res
