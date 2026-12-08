"""質子在病人上：CT → 質子引擎的假體（Schneider 組成 ＋ 每個體素的質量密度），以及這條 CT 曲線換算出來的等效 SPR
（相對水的阻擋本領比）—— 跟臨床的 HLUT（HU → SPR）比對用。

* 跟光子同一條 HU 轉換（`ct_calibration.convert`：密度曲線 ＋ Schneider 25 段組成；密度覆寫在準備時就改了 HU）。
  質子的表照 25 段組成建（參考密度 ＝ 那一段 HU 中點的密度），每個體素的截面與阻擋本領照「體素密度 ÷ 參考密度」縮放。
* **等效 SPR**：SPR(HU) ＝ [S(E)／ρ]_材質 × ρ(HU) ÷ [S(E)／ρ]_水 × 1（水 1 g/cm³），S 是非受限的電子 ＋ 核阻擋本領
  （同一個 Geant4 表）。不同能量的 SPR 差很小（組成相同時只差 I 值的對數項），預設在 100 MeV 算、另報 70–220 MeV
  的範圍。Schneider 的組成是分段的、密度是連續的 → 組成換段的地方有 0.1–0.8 % 的小階梯往下（臨床 HLUT 通常是單調的）；
  內建的 Schneider 密度曲線自己在 HU 101 也不連續（1.121 → 1.077 g/cm³，兩段擬合的接縫），SPR 在那裡掉 3.4 %。
  這是 MC 實際用的 SPR —— 跟臨床 TPS 的 HLUT 比，差多少就代表兩邊的射程差多少（同一個體素裡）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from ..ct_calibration import (
    IMPLANT_MATERIALS,
    builtin_calibration,
    convert,
    density_of,
    schneider_materials,
    with_material_override,
)
from ..gpumc.tables import implant_mean_ev, mean_excitation_ev
from ..physval.model import Medium, Phantom
from .tables import ProtonTables

DEFAULT_SPR_ENERGY_MEV = 100.0
SPR_ENERGIES_MEV = (70.0, 100.0, 150.0, 220.0)
"""等效 SPR 的能量相依性：報這幾個能量之間最大的差。"""
SPR_HU = (-1000, 3000, 10)
"""等效 SPR 曲線的 HU 格點（最低、最高、間距）。"""


def schneider_media() -> list[Medium]:
    """Schneider 25 段 → 質子表的材質（名稱 `schneider<n>`、參考密度 ＝ 內建曲線在那一段 HU 中點的密度）。平均激發能
    跟光子／電子的表同一條規則（ICRU 37 凝態 Bragg 加成 × 78／75.3，水 ＝ 78 eV；氣體與純元素照 Geant4）。"""
    cal = builtin_calibration()
    out = []
    for m in schneider_materials():
        hu_mid = 0.5 * (m["hu_lo"] + m["hu_hi"])
        rho = float(density_of(cal, np.array([hu_mid]))[0])
        comp = m["composition"]
        i_ev = mean_excitation_ev(comp, rho)
        out.append(Medium(f"schneider{m['index'] + 1}", round(rho, 6), fractions=tuple(comp.items()),
                          mean_ev=round(i_ev, 3) if i_ev is not None else None))  # fmt: skip
    return out


def implant_media() -> list[Medium]:
    """植入物材料（`ct_calibration.IMPLANT_MATERIALS` 的順序）→ 質子表的材質；平均激發能跟光子的表同一條規則。"""
    out = []
    for k, v in IMPLANT_MATERIALS.items():
        i_ev = implant_mean_ev(k)
        out.append(Medium(f"implant_{k}", float(v["density"]), fractions=tuple(v["composition"].items()),
                          mean_ev=round(i_ev, 3) if i_ev is not None else None))  # fmt: skip
    return out


def patient_media() -> list[Medium]:
    """病人的質子材質：Schneider 25 段（0–24），然後是植入物材料（25 起）。"""
    return [*schneider_media(), *implant_media()]


IMPLANT_BASE = 25
"""質子病人材質表裡第一個植入物材料的編號（Schneider 25 段之後）。"""


def patient_phantom(ct_hu: np.ndarray, calibration: dict[str, Any], spacing_zyx: tuple[float, float, float],
                    media: list[Medium] | None = None, material_override: np.ndarray | None = None,
                    override_density: np.ndarray | None = None) -> tuple[Phantom, dict[str, Any]]:  # fmt: skip
    """已經在計算網格上的 HU（(nz, ny, nx)，z 沿射束）→ 質子假體：材質 ＝ Schneider 段、密度 ＝ CT 曲線；結構的
    材料覆寫（同一個網格上的代號 ＋ 1 與密度）換成植入物材料。"""
    media = media or patient_media()
    conv = with_material_override(convert(calibration, ct_hu), material_override, override_density, IMPLANT_BASE)
    overridden = material_override is not None and np.any(material_override)
    if overridden and len(media) < IMPLANT_BASE + len(IMPLANT_MATERIALS):
        raise ValueError("材料覆寫要用含植入物材料的材質表（patient_media）")
    nz, ny, nx = ct_hu.shape
    ph = Phantom((nz, ny, nx), spacing_zyx, media, conv.material.astype(np.uint16), rho=conv.density)
    return ph, conv.info


def _stopping(tb: ProtonTables, energy_mev: float) -> np.ndarray:
    """每個材質在參考密度下的非受限阻擋本領（電子 ＋ 核，MeV/mm）。"""
    e = tb.energies
    s = tb.em["proton"]["s_el"] + tb.em["proton"]["s_nuc"]
    return np.array([np.interp(np.log(energy_mev), np.log(e), s[i]) for i in range(len(tb.media))])


def spr_per_density(tb: ProtonTables, media: list[Medium], energy_mev: float = DEFAULT_SPR_ENERGY_MEV) -> np.ndarray:
    """每個 Schneider 段的 SPR ÷ 質量密度（cm³/g）：[S／ρ]_材質 ÷ [S／ρ]_水。"""
    s = _stopping(tb, energy_mev)
    idx = [tb.media.index(m.name) for m in media]
    water = next(i for i, n in enumerate(tb.media) if n == "water")
    s_water = s[water] / float(tb.rho_ref[water])
    return np.array([s[i] / float(tb.rho_ref[i]) / s_water for i in idx])


@dataclass
class SprCurve:
    hu: np.ndarray
    density: np.ndarray
    material: np.ndarray
    spr: np.ndarray
    energy_mev: float
    spread: np.ndarray
    """每個 HU 在 `SPR_ENERGIES_MEV` 之間 SPR 的最大相對差。"""

    def at(self, hu: np.ndarray | float) -> np.ndarray:
        return np.interp(np.asarray(hu, dtype=np.float64), self.hu, self.spr)

    def to_json(self) -> dict[str, Any]:
        return {"hu": self.hu.tolist(), "density": [round(float(x), 5) for x in self.density],
                "material": self.material.tolist(), "spr": [round(float(x), 5) for x in self.spr],
                "energy_mev": self.energy_mev, "energy_spread_max": float(self.spread.max())}  # fmt: skip


def spr_curve(calibration: dict[str, Any], tb: ProtonTables, media: list[Medium] | None = None,
              energy_mev: float = DEFAULT_SPR_ENERGY_MEV) -> SprCurve:  # fmt: skip
    """CT 曲線的等效 SPR（每 10 HU 一點）。"""
    media = media or schneider_media()
    lo, hi, step = SPR_HU
    hu = np.arange(lo, hi + step, step, dtype=np.float64)
    conv = convert(calibration, hu)
    rho = conv.density.astype(np.float64)
    mat = conv.material.astype(int)
    per = {e: spr_per_density(tb, media, e) for e in {energy_mev, *SPR_ENERGIES_MEV}}
    spr = per[energy_mev][mat] * rho
    stack = np.stack([per[e][mat] * rho for e in SPR_ENERGIES_MEV])
    spread = (stack.max(axis=0) - stack.min(axis=0)) / np.maximum(spr, 1e-9)
    return SprCurve(hu=hu, density=rho, material=mat, spr=spr, energy_mev=energy_mev, spread=spread)


def implant_sprs(tb: ProtonTables, energy_mev: float = DEFAULT_SPR_ENERGY_MEV) -> list[dict[str, Any]]:
    """植入物材料在材料表密度下的 SPR（跟 TPS 指定的植入物 SPR 比用）。"""
    media = implant_media()
    per = spr_per_density(tb, media, energy_mev)
    return [{"material": k, "name": v["name"], "density": float(v["density"]),
             "spr": round(float(p * v["density"]), 4)}
            for (k, v), p in zip(IMPLANT_MATERIALS.items(), per, strict=True)]  # fmt: skip


def csda_range_mm(tb: ProtonTables, medium: str, energy_mev: float, density: float | None = None) -> float:
    """非受限阻擋本領（電子 ＋ 核，同一個 Geant4 表）積出來的 CSDA 射程（mm）；`density` 沒給 ＝ 表的參考密度。"""
    i = tb.media.index(medium)
    e = tb.energies
    s = tb.em["proton"]["s_el"][i] + tb.em["proton"]["s_nuc"][i]
    lne = np.log(e)
    f = e / np.maximum(s, 1e-30)
    r = np.concatenate([[f[0]], f[0] + np.cumsum(0.5 * (f[1:] + f[:-1]) * np.diff(lne))])
    out = float(np.interp(math.log(energy_mev), lne, r))
    return out * float(tb.rho_ref[i]) / (density if density else float(tb.rho_ref[i]))


def _energy_for_range(tb: ProtonTables, medium: str, range_mm: float, hi_mev: float) -> float:
    """CSDA 射程 ＝ `range_mm` 的能量（二分法，log 能量）。"""
    if range_mm <= 0:
        return float(tb.energies[0])
    a, b = math.log(float(tb.energies[0])), math.log(hi_mev)
    for _ in range(60):
        m = 0.5 * (a + b)
        if csda_range_mm(tb, medium, math.exp(m)) < range_mm:
            a = m
        else:
            b = m
    return math.exp(0.5 * (a + b))


def slab_thickness_mm(tb: ProtonTables, medium: str, density: float, wet_mm: float, energy_mev: float,
                      water: str = "water") -> float:  # fmt: skip
    """水等效厚度 `wet_mm` 的一片 `medium`（密度 `density`）要多厚：能量 `energy_mev` 的質子穿過它之後剩的能量，
    跟穿過 `wet_mm` 的水一樣（兩邊都用同一個表的 CSDA 射程差 —— 板子裡能量一路降低、SPR 的能量相依都算進去）。
    給 range shifter 這種「標的是 WET」的東西換成 MC 裡的實體厚度。"""
    r_w = csda_range_mm(tb, water, energy_mev)
    if wet_mm >= r_w:
        raise ValueError(f"WET {wet_mm} mm is more than the {energy_mev} MeV proton range in water ({r_w:.1f} mm)")
    e_out = _energy_for_range(tb, water, r_w - wet_mm, energy_mev)
    return csda_range_mm(tb, medium, energy_mev, density) - csda_range_mm(tb, medium, e_out, density)


BETHE_ELEMENT_EV = {"H": 19.2, "C": 81.0, "N": 82.0, "O": 106.0, "Al": 166.0, "Si": 173.0, "Ti": 233.0,
                    "V": 245.0, "Cr": 257.0, "Mn": 272.0, "Fe": 286.0, "Co": 297.0, "Ni": 311.0, "Mo": 424.0,
                    "Au": 790.0}  # fmt: skip
"""Bethe 估算用的元素平均激發能（eV；ICRU 37 凝態值，金屬是元素的固態值）。"""
_MEC2_MEV, _MP_MEV = 0.51099895, 938.272088


def bethe_spr_per_density(composition: dict[str, float], mean_ev: float | None = None,
                          energy_mev: float = DEFAULT_SPR_ENERGY_MEV) -> float:  # fmt: skip
    """不用物理表的估算：Bethe 公式（沒有殼層與密度效應修正）在 `energy_mev` 的質量阻擋本領 ÷ 水的（I ＝ 78 eV）。
    給床板、固定裝置的 WET 估算（`× 密度 × 厚度`）。`mean_ev` 沒給照 Bragg 加成（有機物再 × 78／75.3，同組織）。"""
    from ..gpumc.tables import ATOMIC

    def z_over_a_and_ln_i(comp: dict[str, float]) -> tuple[float, float]:
        za, num = 0.0, 0.0
        for sym, w in comp.items():
            z, a = ATOMIC[sym]
            za += w * z / a
            num += w * z / a * math.log(BETHE_ELEMENT_EV[sym])
        return za, num / za

    gamma = 1.0 + energy_mev / _MP_MEV
    beta2 = 1.0 - 1.0 / gamma**2
    arg = 2.0 * _MEC2_MEV * 1e6 * beta2 * gamma**2

    def stopping(za: float, ln_i: float) -> float:
        return za * (math.log(arg) - ln_i - beta2)

    za, ln_i = z_over_a_and_ln_i(composition)
    if mean_ev is not None:
        ln_i = math.log(mean_ev)
    elif set(composition) <= {"H", "C", "N", "O"}:  # 有機物：同組織的規則，× 78／75.3（水 ＝ 78 eV）
        ln_i += math.log(78.0 / 75.3)
    wza, _ = z_over_a_and_ln_i({"H": 0.111894, "O": 0.888106})
    return stopping(za, ln_i) / stopping(wza, math.log(78.0))


TISSUE_BANDS = (("lung", -950.0, -200.0), ("adipose", -120.0, -20.0), ("soft_tissue", -20.0, 100.0),
                ("bone", 100.0, 1600.0))  # fmt: skip
"""比對 HLUT 時分段報差（HU 範圍）。"""


def compare_hlut(curve: SprCurve, hlut: list[list[float]]) -> dict[str, Any]:
    """臨床 HLUT（HU → SPR 的點，HU 遞增，分段線性）對等效 SPR：每個 HLUT 點的差、每一類組織的平均與最大差（%）。
    差 ＝ (MC − HLUT) ÷ HLUT：正的表示 MC 的射程比 TPS 短（同一個 WET 走得比較少）。"""
    pts = np.asarray(hlut, dtype=np.float64)
    if pts.ndim != 2 or pts.shape[1] != 2 or len(pts) < 2:
        raise ValueError("HLUT 要至少兩個 [HU, SPR] 點")
    if np.any(np.diff(pts[:, 0]) <= 0):
        raise ValueError("HLUT 的 HU 要嚴格遞增")
    if np.any(pts[:, 1] < 0):
        raise ValueError("HLUT 的 SPR 不能是負的")
    rows = []
    for h, s in pts:
        mc = float(curve.at(h))
        rows.append({"hu": float(h), "hlut": float(s), "mc": round(mc, 5),
                     "diff_percent": round(100 * (mc - s) / s, 3) if s > 0 else None})  # fmt: skip
    bands = []
    for name, lo, hi in TISSUE_BANDS:
        sel = (curve.hu >= max(lo, pts[0, 0])) & (curve.hu <= min(hi, pts[-1, 0]))
        if not sel.any():
            continue
        ref = np.interp(curve.hu[sel], pts[:, 0], pts[:, 1])
        d = 100 * (curve.spr[sel] - ref) / np.maximum(ref, 1e-9)
        bands.append({"band": name, "hu": [lo, hi], "mean_percent": round(float(d.mean()), 3),
                      "max_abs_percent": round(float(np.abs(d).max()), 3)})  # fmt: skip
    return {"points": rows, "bands": bands}
