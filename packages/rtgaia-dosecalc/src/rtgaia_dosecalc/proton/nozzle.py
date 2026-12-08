"""虛擬噴嘴：一台已知真值的通用 PBS 機器，在參考引擎（Geant4）裡模擬出「量測」射束資料。

用途：沒有實機量測時，整條「射束資料 → 擬合 → 射束模型 → 劑量」的流程照樣能跑、而且真值已知，可以驗證擬合找不找得回來、
用擬合出的模型算的劑量對不對得上直接模擬整台機器的劑量。真實資料進來時走同一條路（只換資料）。

機器（真值）：真空窗在等中心上游 600 mm；加速器出口的能量、能量分散、光學參數依能量給定；噴嘴依序是 Kapton 真空窗、
空氣、兩個監測游離腔（Kapton 箔 ＋ 空氣間隙）、空氣到等中心。所有層厚是 0.25 mm 的倍數（參考引擎的體素是等距的）。
這台機器不代表任何實機（示範用）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from ..physval import metrics
from ..physval.cases import WATER, slab_phantom
from ..physval.model import ExitBins, Medium, PencilBeam, Physics, SimResult
from .beam_model import Optics

KAPTON = Medium("kapton", 1.42, nist="G4_KAPTON")
AIR = Medium("air", 0.00120479, nist="G4_AIR")
DZ = 0.25
WINDOW_Z = -600.0
"""真空窗（相空間的起點）距等中心（mm，上游為負）。"""
NOMINALS = (70.0, 100.0, 130.0, 160.0, 190.0, 220.0)
PLANES = (-200.0, -100.0, 0.0, 100.0, 200.0)
"""量空氣中 spot 大小的平面（距等中心）。"""
PROTONS_PER_MU = 1.0e8


@dataclass(frozen=True)
class MachineLayer:
    nominal: float
    energy: float
    sigma_e: float
    x: Optics
    """真空窗平面上的光學。"""


def truth(nominal: float) -> MachineLayer:
    """加速器出口（真空窗）的真值：能量分散 0.6%，低能的 spot 大、發散大；位置與角度負相關（往下游收斂）。"""
    t = (nominal - 70.0) / 150.0
    sx = 5.0 - 2.5 * t
    st = 0.0035 - 0.002 * t
    return MachineLayer(nominal, nominal, 0.006 * nominal, Optics(sx, st, -0.4 * sx * st))


def stack(to_z: float) -> list[tuple[Medium, float]]:
    """從真空窗到距等中心 `to_z` 的噴嘴 ＋ 空氣（mm）。"""
    layers: list[tuple[Medium, float]] = [(KAPTON, 0.25), (AIR, 100.0), (KAPTON, 0.25), (AIR, 10.0), (KAPTON, 0.25),
                                          (AIR, 100.0), (KAPTON, 0.25), (AIR, 10.0), (KAPTON, 0.25)]  # fmt: skip
    used = sum(t for _, t in layers)
    rest = to_z - WINDOW_Z - used
    if rest < 0:
        raise ValueError("The plane is inside the nozzle")
    return [*layers, (AIR, round(rest / DZ) * DZ)]


def window_beam(layer: MachineLayer) -> PencilBeam:
    o = layer.x
    return PencilBeam(energy_mev=layer.energy, sigma_e_mev=layer.sigma_e, sigma_x_mm=o.sigma_mm, sigma_y_mm=o.sigma_mm,
                      sigma_tx_rad=o.sigma_theta_rad, sigma_ty_rad=o.sigma_theta_rad, cov_x_mm_rad=o.cov_mm_rad,
                      cov_y_mm_rad=o.cov_mm_rad)  # fmt: skip


def water_depth(nominal: float) -> float:
    """水箱的深度：射程 ＋ 3 cm（Bortfeld：R ≈ 0.0022·E^1.77 cm）。"""
    return math.ceil((0.022 * nominal**1.77 + 30.0) / 10.0) * 10.0


@dataclass
class Measurement:
    """一個能量層的「量測」。擬合用：等中心水箱的 IDD ＋ 空氣中 5 個平面的 spot；
    驗證另外量（`measure_air`、`measure_idd`）。"""

    nominal: float
    planes_mm: list[float]
    sigma_x_mm: list[float]
    sigma_y_mm: list[float]
    """這台虛擬機器是軸對稱的，y 跟 x 是同一份（真實資料要各自量、各自擬合）。"""
    sigma_sd_mm: list[float]
    depth_mm: np.ndarray
    idd_mev_per_mm_per_mu: np.ndarray
    """大面積（全部側向）的深度沉積，每 MU。"""
    idd_sd: np.ndarray
    surface_mm: float = 0.0
    """水箱表面距等中心（上游為負）。"""


EXIT_X = ExitBins(n_e=10, e_max_mev=250.0, n_t=10, t_max_rad=0.1, n_x=400, x_max_mm=40.0)


def measure_air(nominal: float, simulate: Any, planes: tuple[float, ...], *, histories: int = 100_000,
                seed: int = 11) -> tuple[list[float], list[float]]:  # fmt: skip
    """空氣中各平面的 spot 核心 σ（一次質子，jackknife 的 σ）。每個平面用不同的亂數（誤差互相獨立）。"""
    beam = window_beam(truth(nominal))
    eb = EXIT_X
    out, sds = [], []
    for k, z in enumerate(planes):
        ph = slab_phantom(stack(z), dz=DZ, lateral=(1, 2000.0))
        r: SimResult = simulate(ph, beam, Physics("full", neutrons="kill"), histories, seed + 1000 * k, eb)
        v = metrics.jackknife(np.atleast_2d(r.exit["x"]),
                              lambda h: metrics.histogram_core_fit(-eb.x_max_mm, eb.x_max_mm, h)[1])  # fmt: skip
        out.append(v.value)
        sds.append(v.sd)
    return out, sds


def measure_idd(nominal: float, simulate: Any, *, surface_mm: float = 0.0, histories: int = 400_000,
                seed: int = 11) -> tuple[np.ndarray, np.ndarray, np.ndarray]:  # fmt: skip
    """大面積 IDD（MeV/mm/MU）：水箱表面在距等中心 `surface_mm`。回 (水中深度, IDD, σ)。"""
    beam = window_beam(truth(nominal))
    ph = slab_phantom([*stack(surface_mm), (WATER, water_depth(nominal))], dz=DZ, lateral=(1, 2000.0))
    r = simulate(ph, beam, Physics("full", neutrons="kill"), histories, seed, None)
    z = ph.z_centers()
    k0 = int(np.searchsorted(z, surface_mm - WINDOW_Z))
    return z[k0:] - (surface_mm - WINDOW_Z), r.idd()[k0:] / DZ * PROTONS_PER_MU, r.idd_sd()[k0:] / DZ * PROTONS_PER_MU


def measure(nominal: float, simulate: Any, *, histories_air: int = 100_000, histories_water: int = 400_000,
            seed: int = 11) -> Measurement:  # fmt: skip
    """擬合用的量測：空氣中 `PLANES` 的 spot ＋ 等中心水箱的 IDD。"""
    sx, sd = measure_air(nominal, simulate, PLANES, histories=histories_air, seed=seed)
    z, idd, isd = measure_idd(nominal, simulate, histories=histories_water, seed=seed)
    return Measurement(nominal, list(PLANES), sx, list(sx), sd, z, idd, isd)


def expected_sigma_e_iso(nominal: float) -> float:
    """等中心的能量分散期望值：窗口的 σE ⊕ 噴嘴（Kapton、空氣）裡的 Bohr 能量歧離（薄層、不受限）。
    只用來說明擬合出的 σE 合不合理（兩個引擎的歧離模型本身也有差，見已知差異 K1）。"""
    mp, me, re = 938.272088, 0.51099895, 2.8179403262e-12
    lay = truth(nominal)
    g = 1 + nominal / mp
    b2 = 1 - 1 / g**2
    tmax = 2 * me * b2 * g * g / (1 + 2 * g * me / mp + (me / mp) ** 2)
    var = 0.0
    for med, t in stack(0.0):
        ne = med.density / 1000.0 * (0.5126 if med is KAPTON else 0.4992) * 6.02214076e23  # 每 mm³ 的電子
        var += 2 * math.pi * re**2 * me * ne * tmax / b2 * (1 - b2 / 2) * t
    return math.sqrt(lay.sigma_e**2 + var)
