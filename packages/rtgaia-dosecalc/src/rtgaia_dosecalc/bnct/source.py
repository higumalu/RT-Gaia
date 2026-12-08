"""BNCT 的射源描述：射束出口的圓盤上，中子與 γ 的能譜、角分佈、強度，以及監測量的定義。

射源描述跟輸運分開，是可以替換的資料（反應爐換加速器、示範換設施給的射源都只換這一份）：

* 每個成分（中子、γ）：能譜（能量格的機率，格內均勻）與角分佈（對射束軸的方向餘弦 μ，格內均勻），位置在圓盤上均勻。
* 強度：每秒從出口出去的粒子數（電流 J × 面積）在參考運轉條件下；**監測量**（monitor unit，MU）的定義與
  `particles_per_monitor`（每 MU 的射源粒子數，中子 ＋ γ）。引擎的輸出全部是「每 MU」：乘上照射的 MU 數就是劑量。
* 通量與電流：出口的純量通量 φ ＝ J · ⟨1/μ⟩（穿過平面的粒子，斜著走的對通量貢獻多）。J/φ ＝ 1／⟨1/μ⟩ 是
  IAEA 的射束指標之一（≥ 0.7）。角分佈取 p(μ) ∝ μⁿ 時 J/φ ＝ n／(n＋1)。

## 示範用的 THOR 類射源（`demo_thor_like`）

**示範用，不是 THOR 的射源**：清華 THOR 的臨床射源平面沒有公開，這裡依公開的設計與臨床論文的參數**合成**，
不拿任何 TPS 的結果去調。用到的公開數字：

* 出口直徑 14 cm。
* 超熱中子通量（0.5 eV–10 keV）φ_epi ＝ 1.69×10⁹ cm⁻²s⁻¹ @ 2 MW（臨床論文值；2004 年的設計值是 3.4×10⁹，兩者
  不一致，要跟設施確認）。
* 快中子污染 D_f/φ_epi ＝ 2.8×10⁻¹³ Gy·cm²；γ 污染 D_γ/φ_epi ＝ 1.25×10⁻¹³ Gy·cm²；J/φ ＝ 0.8。

自己的假設（文獻沒有，標在描述裡）：熱中子 φ_th/φ_epi ＝ 0.03（Maxwell 分佈、kT ＝ 25.3 meV，截在 0.5 eV）；
超熱段 1/E；快中子段 (1/E)·exp(−E／1 MeV)（10 keV–20 MeV），強度調到 D_f/φ_epi；γ 在 0.2–8 MeV 每 MeV 均勻，
強度調到 D_γ/φ_epi；各成分同一個角分佈 p(μ) ∝ μ⁴（J/φ ＝ 0.8），μ 從 0.05 起（更斜的機率 < 10⁻⁶）。
D_f 用 ICRU 46 腦組織的快中子 kerma（> 10 keV，`kerma.py` 由 G4NDL 算）；D_γ 用水的 μ_en/ρ（NIST，Hubbell &
Seltzer）。

**監測量**：1 MU ＝ 出口中心（空氣中）1×10⁹ cm⁻² 的超熱中子注量（跟後處理那一層的示範定義一致）。示範 THOR 類射源
在 2 MW 時 φ_epi ＝ 1.69×10⁹ cm⁻²s⁻¹ → 101.4 MU/min。THOR 實際的監測量是分裂游離腔計數；真正的監測校正（計數 ↔
出口注量）要設施提供。另有 `DEMO_SYNTHETIC_ID`：同樣的能譜與角分佈、φ_epi ＝ 1×10⁹（60 MU/min），對應後處理那一層
的合成示範射源。
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

THERMAL_MAX_MEV = 0.5e-6
EPI_MAX_MEV = 10e-3

# 水的質能吸收係數 μ_en/ρ（cm²/g），NIST（Hubbell & Seltzer, NISTIR 5632；美國政府資料）
_WATER_MUEN = np.array([
    (0.01, 4.944), (0.015, 1.374), (0.02, 0.5503), (0.03, 0.1557), (0.04, 0.06947), (0.05, 0.04223),
    (0.06, 0.03190), (0.08, 0.02597), (0.10, 0.02546), (0.15, 0.02764), (0.20, 0.02967), (0.30, 0.03192),
    (0.40, 0.03279), (0.50, 0.03299), (0.60, 0.03284), (0.80, 0.03206), (1.00, 0.03103), (1.25, 0.02965),
    (1.50, 0.02833), (2.00, 0.02608), (3.00, 0.02281), (4.00, 0.02066), (5.00, 0.01915), (6.00, 0.01806),
    (8.00, 0.01658), (10.0, 0.01566), (15.0, 0.01441), (20.0, 0.01382),
])  # fmt: skip


def photon_kerma_water(e_mev: np.ndarray) -> np.ndarray:
    """光子在水中的 kerma 係數（≈ 碰撞 kerma，Gy·cm²）：E · μ_en/ρ，μ_en/ρ 在 NIST 點之間 log–log 內插。"""
    e = np.asarray(e_mev, dtype=np.float64)
    muen = np.exp(np.interp(np.log(e), np.log(_WATER_MUEN[:, 0]), np.log(_WATER_MUEN[:, 1])))
    return e * muen * 1.602176634e-13 * 1000.0


@dataclass
class SourceComponent:
    particle: str
    """neutron 或 gamma。"""
    rate_per_s: float
    """參考運轉條件下每秒從出口出去的粒子數（電流 × 面積）。"""
    e_edges_mev: list[float]
    e_prob: list[float]
    mu_edges: list[float]
    mu_prob: list[float]

    def mean_inverse_mu(self) -> float:
        """⟨1/μ⟩：μ 在格內均勻 → 每格 ln(b/a)/(b−a)。"""
        p = np.asarray(self.mu_prob, dtype=np.float64)
        a, b = np.asarray(self.mu_edges[:-1]), np.asarray(self.mu_edges[1:])
        if a.min() <= 0:
            raise ValueError("The angular distribution must start above mu = 0")
        return float(np.sum(p / p.sum() * np.log(b / a) / (b - a)))


@dataclass
class BeamSource:
    id: str
    label: str
    demo: bool
    radius_mm: float
    components: list[SourceComponent]
    monitor_unit: str
    """監測量的單位與定義（例：「MU：出口中心 1e9 超熱中子／cm²」、「分裂游離腔計數」、「mA·min」）。"""
    seconds_per_monitor: float
    """參考運轉條件下累積 1 個監測量要幾秒。"""
    reference: dict[str, Any] = field(default_factory=dict)
    """產生這份描述的公開參數與假設（報告照抄）。"""
    notes: list[str] = field(default_factory=list)

    @property
    def area_cm2(self) -> float:
        return math.pi * (self.radius_mm / 10.0) ** 2

    def rate_per_s(self) -> float:
        return float(sum(c.rate_per_s for c in self.components))

    def particles_per_monitor(self) -> float:
        return self.rate_per_s() * self.seconds_per_monitor

    def rate_mu_per_min(self) -> float:
        return 60.0 / self.seconds_per_monitor

    def with_aperture(self, diameter_mm: float) -> BeamSource:
        """換出口直徑：通量（每 cm²）不變、每秒粒子數照面積縮放 → 每 MU 的注量不變。"""
        f = (diameter_mm / 2.0 / self.radius_mm) ** 2
        comps = [SourceComponent(c.particle, c.rate_per_s * f, list(c.e_edges_mev), list(c.e_prob), list(c.mu_edges),
                                 list(c.mu_prob)) for c in self.components]  # fmt: skip
        return BeamSource(self.id, self.label, self.demo, diameter_mm / 2.0, comps, self.monitor_unit,
                          self.seconds_per_monitor, dict(self.reference), list(self.notes))  # fmt: skip

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> BeamSource:
        comps = [SourceComponent(**c) for c in d["components"]]
        return cls(**{**d, "components": comps})

    def write_json(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.to_dict(), indent=1), encoding="utf-8")

    @classmethod
    def read_json(cls, path: str | Path) -> BeamSource:
        return cls.from_dict(json.loads(Path(path).read_text(encoding="utf-8")))

    def g4_text(self, centre_mm: tuple[float, float, float], axis: tuple[float, float, float]) -> str:
        """g4bnct 的射源描述（圓盤中心與射束方向在假體座標）。成分的比例 ＝ 粒子數的比例。"""
        ax = np.asarray(axis, dtype=np.float64)
        ax = ax / np.linalg.norm(ax)
        lines = [f"disc {centre_mm[0]:.9g} {centre_mm[1]:.9g} {centre_mm[2]:.9g} {ax[0]:.12g} {ax[1]:.12g} "
                 f"{ax[2]:.12g} {self.radius_mm:.9g}"]  # fmt: skip
        total = self.rate_per_s()
        for c in self.components:
            lines.append(f"component {c.particle} {c.rate_per_s / total:.12g} {len(c.e_prob)} {len(c.mu_prob)}")
            for arr in (c.e_edges_mev, c.e_prob, c.mu_edges, c.mu_prob):
                lines.append(" ".join(f"{v:.10g}" for v in arr))
        return "\n".join(lines) + "\n"

    def digest_doc(self) -> dict[str, Any]:
        return {"id": self.id, "radius": self.radius_mm, "components": [asdict(c) for c in self.components]}


# ── 能群與射束品質 ─────────────────────────────────────────────────────────────


def _bin_fraction(edges: np.ndarray, prob: np.ndarray, lo: float, hi: float) -> float:
    """格內均勻的直方圖落在 [lo, hi) 的機率。"""
    a, b = edges[:-1], edges[1:]
    overlap = np.clip(np.minimum(b, hi) - np.maximum(a, lo), 0.0, None)
    return float(np.sum(prob * overlap / (b - a)))


def _bin_average(edges: np.ndarray, prob: np.ndarray, fn: Any, lo: float = 0.0, hi: float = math.inf,
                 sub: int = 16) -> float:  # fmt: skip
    """Σ 機率 × fn(E) 在格內的平均（只算 [lo, hi) 的部分）。"""
    total = 0.0
    for k in range(len(prob)):
        a, b = max(edges[k], lo), min(edges[k + 1], hi)
        if b <= a or prob[k] <= 0:
            continue
        x = np.linspace(a, b, sub + 1)
        xm = 0.5 * (x[1:] + x[:-1])
        total += prob[k] * (b - a) / (edges[k + 1] - edges[k]) * float(np.mean(fn(xm)))
    return total


def group_flux(src: BeamSource) -> dict[str, float]:
    """出口的純量通量（參考運轉條件，cm⁻²s⁻¹）：熱、超熱、快中子、γ。"""
    out = {"thermal": 0.0, "epithermal": 0.0, "fast": 0.0, "gamma": 0.0}
    for c in src.components:
        e, p = np.asarray(c.e_edges_mev), np.asarray(c.e_prob, dtype=np.float64)
        p = p / p.sum()
        phi = c.rate_per_s * c.mean_inverse_mu() / src.area_cm2
        if c.particle == "gamma":
            out["gamma"] += phi
            continue
        out["thermal"] += phi * _bin_fraction(e, p, 0.0, THERMAL_MAX_MEV)
        out["epithermal"] += phi * _bin_fraction(e, p, THERMAL_MAX_MEV, EPI_MAX_MEV)
        out["fast"] += phi * _bin_fraction(e, p, EPI_MAX_MEV, math.inf)
    return out


def beam_quality(src: BeamSource) -> dict[str, Any]:
    """空氣中（出口）的射束品質指標（IAEA）：由射源描述直接算。D_f 用 ICRU 46 腦的快中子 kerma（> 10 keV 的中子），
    D_γ 用水的光子 kerma。"""
    from . import kerma, materials

    flux = group_flux(src)
    km = kerma.material_kerma(materials.ICRU46_BRAIN)
    grid = kerma.energies()

    def k_fast(e: np.ndarray) -> np.ndarray:
        return np.exp(np.interp(np.log(e), np.log(grid), np.log(np.maximum(km[2], 1e-40))))

    df = dg = 0.0
    jn = jg = 0.0
    for c in src.components:
        e, p = np.asarray(c.e_edges_mev), np.asarray(c.e_prob, dtype=np.float64)
        p = p / p.sum()
        phi = c.rate_per_s * c.mean_inverse_mu() / src.area_cm2
        if c.particle == "gamma":
            dg += phi * _bin_average(e, p, photon_kerma_water)
            jg += c.rate_per_s / src.area_cm2
        else:
            df += phi * _bin_average(e, p, k_fast, lo=EPI_MAX_MEV)
            jn += c.rate_per_s / src.area_cm2
    epi = flux["epithermal"]
    phi_n = flux["thermal"] + flux["epithermal"] + flux["fast"]
    return {
        "phi_epi_cm2_s": epi,
        "phi_th_over_phi_epi": flux["thermal"] / epi if epi else math.nan,
        "fast_dose_per_epi_gy_cm2": df / epi if epi else math.nan,
        "gamma_dose_per_epi_gy_cm2": dg / epi if epi else math.nan,
        "current_to_flux": jn / phi_n if phi_n else math.nan,
        "fast_fraction_of_flux": flux["fast"] / phi_n if phi_n else math.nan,
        "flux": flux,
        "gamma_current_to_flux": jg / flux["gamma"] if flux["gamma"] else math.nan,
    }


IAEA_REFERENCE = {
    "phi_epi_cm2_s": (">=", 5e8),
    "fast_dose_per_epi_gy_cm2": ("<=", 7e-13),
    "gamma_dose_per_epi_gy_cm2": ("<=", 2e-13),
    "phi_th_over_phi_epi": ("<=", 0.05),
    "current_to_flux": (">=", 0.7),
}
"""IAEA 2023（CRCP/BOR/002）表 6 的參考值 —— 原文說是參考，不是要求。"""


# ── 示範射源 ──────────────────────────────────────────────────────────────────


def _mu_histogram(n_power: float, bins: int = 95, mu_min: float = 0.05) -> tuple[list[float], list[float]]:
    edges = np.linspace(mu_min, 1.0, bins + 1)
    cdf = edges ** (n_power + 1.0)
    return edges.tolist(), np.diff(cdf).tolist()


def _spectrum(fn: Any, edges: np.ndarray, sub: int = 64) -> np.ndarray:
    """每格的 ∫ φ(E) dE（φ 每單位能量）：格內 log 等距取點、梯形積分。"""
    out = np.zeros(len(edges) - 1)
    for k in range(len(out)):
        x = np.geomspace(edges[k], edges[k + 1], sub + 1)
        out[k] = np.trapezoid(fn(x), x)
    return out


DEMO_ID = "demo-thor-like-v1"
DEMO_SYNTHETIC_ID = "demo-epithermal-synthetic"
MONITOR_FLUENCE = 1e9
"""示範的監測量：1 MU ＝ 出口中心 1×10⁹ cm⁻² 的超熱中子注量。"""
MONITOR_DEFINITION = "1 MU = 1e9 epithermal n/cm2 free-in-air at the beam aperture centre (demo)"


def demo_thor_like(*, phi_epi: float = 1.69e9, power_mw: float = 2.0, diameter_cm: float = 14.0,
                   fast_dose_per_epi: float = 2.8e-13, gamma_dose_per_epi: float = 1.25e-13,
                   current_to_flux: float = 0.8, thermal_to_epi: float = 0.03,
                   source_id: str = DEMO_ID) -> BeamSource:  # fmt: skip
    """依公開參數合成的示範射源（模組說明）。強度單位：參考功率下每秒；1 MU ＝ 出口 1e9 超熱中子／cm²。"""
    from . import kerma, materials

    n_power = current_to_flux / (1.0 - current_to_flux)
    mu_edges, mu_prob = _mu_histogram(n_power)
    inv_mu = SourceComponent("neutron", 1.0, [0, 1], [1], mu_edges, mu_prob).mean_inverse_mu()
    area = math.pi * (diameter_cm / 2.0) ** 2

    # 能量格：每十倍 20 格，0.5 eV 與 10 keV 正好是格邊界（能群的通量才不會被格內均勻攤到隔壁）
    e_edges = np.unique(np.concatenate([np.geomspace(a, b, int(round(math.log10(b / a) * 20)) + 1)
                                        for a, b in ((1e-9, THERMAL_MAX_MEV), (THERMAL_MAX_MEV, EPI_MAX_MEV),
                                                     (EPI_MAX_MEV, 20.0))]))  # fmt: skip
    kt = 2.53e-8
    # 各段的形狀（每單位能量的通量，未歸一）
    thermal = _spectrum(lambda x: np.where(x < THERMAL_MAX_MEV, x / kt**2 * np.exp(-x / kt), 0.0), e_edges)
    epi = _spectrum(lambda x: np.where((x >= THERMAL_MAX_MEV) & (x < EPI_MAX_MEV), 1.0 / x, 0.0), e_edges)
    fast = _spectrum(lambda x: np.where(x >= EPI_MAX_MEV, np.exp(-x / 1.0) / x, 0.0), e_edges)
    epi *= phi_epi / epi.sum()
    thermal *= thermal_to_epi * phi_epi / thermal.sum()
    # 快中子：調到 D_f/φ_epi（腦組織的快中子 kerma，跟 beam_quality 同一個定義）
    km = kerma.material_kerma(materials.ICRU46_BRAIN)
    grid = kerma.energies()

    def k_fast(x: np.ndarray) -> np.ndarray:
        return np.exp(np.interp(np.log(x), np.log(grid), np.log(np.maximum(km[2], 1e-40))))

    fast_dose = _spectrum(lambda x: np.where(x >= EPI_MAX_MEV, np.exp(-x / 1.0) / x * k_fast(x), 0.0), e_edges)
    fast *= fast_dose_per_epi * phi_epi / fast_dose.sum()
    flux_n = thermal + epi + fast  # 每格的純量通量
    # γ：0.2–8 MeV 每 MeV 均勻，調到 D_γ/φ_epi
    g_edges = np.linspace(0.2, 8.0, 40)
    g_shape = np.full(len(g_edges) - 1, 1.0)
    g_dose = sum(g_shape[k] * float(np.mean(photon_kerma_water(np.linspace(g_edges[k], g_edges[k + 1], 17))))
                 for k in range(len(g_shape)))  # fmt: skip
    g_flux = g_shape * gamma_dose_per_epi * phi_epi / g_dose
    rate_n = flux_n.sum() * area / inv_mu
    rate_g = g_flux.sum() * area / inv_mu
    src = BeamSource(
        id=source_id,
        label="Demo THOR-like epithermal beam (synthesised from public parameters, not the facility source)",
        demo=True,
        radius_mm=diameter_cm * 5.0,
        components=[
            SourceComponent("neutron", rate_n, e_edges.tolist(), (flux_n / flux_n.sum()).tolist(), mu_edges, mu_prob),
            SourceComponent("gamma", rate_g, g_edges.tolist(), (g_flux / g_flux.sum()).tolist(), mu_edges, mu_prob),
        ],
        monitor_unit=MONITOR_DEFINITION,
        seconds_per_monitor=MONITOR_FLUENCE / phi_epi,
        reference={
            "phi_epi_cm2_s": phi_epi, "power_mw": power_mw, "diameter_cm": diameter_cm,
            "fast_dose_per_epi_gy_cm2": fast_dose_per_epi, "gamma_dose_per_epi_gy_cm2": gamma_dose_per_epi,
            "current_to_flux": current_to_flux, "thermal_to_epi": thermal_to_epi,
            "assumed": ["thermal_to_epi", "spectral shapes", "angular distribution mu^n", "gamma spectrum"],
            "sources": ["THOR clinical papers (Wang 2023, CC BY): phi_epi 1.69e9 at 2 MW, D_f/phi 2.8e-13, "
                        "D_gamma/phi 1.25e-13", "THOR beam design 2004: J/phi 0.8", "IAEA 2023: exit 14 cm"],
        },  # fmt: skip
        notes=["Demo source: not the facility's beam. Replace with the facility's source description before "
               "any comparison with clinical plans."],  # fmt: skip
    )
    return src


def builtin(source_id: str) -> BeamSource:
    """內建的示範射源：`DEMO_ID`（THOR 類，2 MW）與 `DEMO_SYNTHETIC_ID`（同形狀、φ_epi 1e9 ＝ 60 MU/min）。"""
    if source_id == DEMO_ID:
        return demo_thor_like()
    if source_id == DEMO_SYNTHETIC_ID:
        src = demo_thor_like(phi_epi=1e9, source_id=DEMO_SYNTHETIC_ID)
        src.label = "Demo epithermal beam (THOR-like spectra, 1e9 n/cm2/s; synthesised, not a facility source)"
        return src
    raise KeyError(f"Unknown BNCT source {source_id}")


BUILTIN_IDS = (DEMO_ID, DEMO_SYNTHETIC_ID)
