"""基準題：假體 × 射束 × 物理設定 × 判定。每一題標明檢驗哪些物理過程（`spec.PROCESSES`）。

分級：
* L1 單一過程：薄板後的一次質子能譜（漲落）、角分佈與位置（多重散射）、穿透率（核反應流失）。
* L2 水中鉛筆束：IDD（R80／R90、遠端落差、峰／入射比、逐點、γ）、多深度的側向 σ 與 halo、能量去向、依粒子
  分解、LETd。
* L3 異質：骨／肺／鈦／空氣板；側向界面後的射程。
（L0 物理資料表對 NIST PSTAR 在物理表產生之後加；L4 體素化病人與合成計畫在計分做完之後加。）

每一題用哪幾種物理設定（`modes`）跑：`em` 只驗電磁輸運，`full` 驗全部（含核反應）。

容許值的依據寫在每個 Check 的 rationale；統計量照「參考解的統計誤差比容許值小一個數量級」來定。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field

import numpy as np

from .checks import Check
from .model import ExitBins, Medium, PencilBeam, Phantom

WATER = Medium("water", 1.0, nist="G4_WATER")
BONE = Medium("bone", 1.85, nist="G4_BONE_CORTICAL_ICRP")
LUNG = Medium("lung", 0.26, nist="G4_LUNG_ICRP")
AIR = Medium("air", 0.00120479, nist="G4_AIR")
TITANIUM = Medium("titanium", 4.54, nist="G4_Ti")


def slab_phantom(layers: list[tuple[Medium, float]], *, dz: float, lateral: tuple[int, float] = (1, 400.0),
                 lateral_y: tuple[int, float] | None = None) -> Phantom:  # fmt: skip
    """沿 z 的板：`layers` ＝ [(材質, 厚度 mm)]；側向 `lateral` ＝ (格數, 格寬 mm)。"""
    media: list[Medium] = []
    for m, _ in layers:
        if m not in media:
            media.append(m)
    nz = int(round(sum(t for _, t in layers) / dz))
    nx, dx = lateral
    ny, dy = lateral_y or lateral
    idx = np.zeros((nz, ny, nx), dtype=np.uint16)
    z0 = 0.0
    zc = (np.arange(nz) + 0.5) * dz
    for m, t in layers:
        idx[(zc >= z0) & (zc < z0 + t)] = media.index(m)
        z0 += t
    return Phantom((nz, ny, nx), (dz, dy, dx), media, idx)


def lateral_interface_phantom(*, insert: Medium, z0: float, thickness: float, depth: float, dz: float, nx: int,
                              dx: float, ny_width: float) -> Phantom:  # fmt: skip
    """水中，x < 0 那一半在 [z0, z0 + thickness) 換成 `insert`（側向界面）。y 只有一格（寬 `ny_width`）。"""
    nz = int(round(depth / dz))
    idx = np.zeros((nz, 1, nx), dtype=np.uint16)
    zc = (np.arange(nz) + 0.5) * dz
    xc = (np.arange(nx) - (nx - 1) / 2) * dx
    sel_z = (zc >= z0) & (zc < z0 + thickness)
    idx[np.ix_(sel_z, [0], xc < 0)] = 1
    return Phantom((nz, 1, nx), (dz, ny_width, dx), [WATER, insert], idx)


@dataclass(frozen=True)
class Case:
    id: str
    level: str
    title: str
    processes: tuple[str, ...]
    phantom: Callable[[], Phantom]
    beam: PencilBeam
    modes: tuple[str, ...]
    histories: int
    """參考解的歷史數。受測引擎至少用同樣多。"""
    checks: tuple[Check, ...]
    checks_by_mode: dict[str, tuple[str, ...]] = field(default_factory=dict)
    """某些判定只在某些物理設定有意義（例如依粒子分解只在 full）；沒列的判定每個設定都做。"""
    exit_bins: ExitBins | None = None

    def checks_for(self, mode: str) -> tuple[Check, ...]:
        return tuple(c for c in self.checks if mode in self.checks_by_mode.get(c.id, (mode,)))


# ---------- 共用的判定 ----------

R_TOL = 0.1
R_WHY = (
    "Range: clinical range requirements are about 1 mm; two MC codes should agree to 0.1 mm (0.5 mm bins, interpolated)"
)


def idd_checks(*, letd: bool = True) -> tuple[Check, ...]:
    out = [
        Check("r80", "r80", R_TOL, "mm", R_WHY),
        Check("r90", "r90", R_TOL, "mm", R_WHY),
        Check(
            "falloff",
            "falloff",
            0.1,
            "mm",
            "Distal fall-off (R20−R80) = range straggling + energy spread; 0.1 mm is about 2–3% of it",
        ),
        Check(
            "peak_entrance",
            "peak_entrance",
            0.01,
            "relative",
            "The peak-to-entrance ratio is sensitive to nuclear losses and fluctuations; 1%",
        ),
        Check(
            "idd_pointwise",
            "idd_pointwise",
            0.01,
            "relative",
            (
                "Pointwise from the entrance to the peak 1% (local dose) + 3σ (the accepted 1% level between MC "
                "codes); the distal edge is judged by R80/R90, fall-off and γ"
            ),
            {"from_mm": 0.0, "until_fraction": 0.9},
        ),
        Check(
            "idd_gamma",
            "idd_gamma",
            0.99,
            "pass rate",
            "Whole IDD (including the distal edge) γ 1%/0.5 mm ≥ 99%",
            {"dose": 0.01, "dta_mm": 0.5},
        ),
        Check(
            "budget",
            "budget",
            0.002,
            "÷ incident",
            "Each energy budget term within 0.2% of the incident energy + 3σ: a missing or extra process shows up",
        ),
        Check(
            "category",
            "category",
            0.005,
            "of total deposit",
            "Per-particle fractions within 0.5%: secondary particle dose must be right",
        ),
        Check(
            "self_budget_closure",
            "self_budget_closure",
            1e-4,
            "÷ incident",
            "The energy budget must close (no unbooked sink)",
        ),
        Check("self_categories_sum", "self_categories_sum", 1e-9, "÷ peak", "The categories sum to the total deposit"),
        Check("self_lost", "self_lost", 0.5, "count", "Stuck navigation (reference) or stack overflow (GPU) must be 0"),
    ]
    if letd:
        why = (
            "Proton LETd (by depth) up to the distal R20 within 3% (a common level in the TOPAS community; the "
            "distal edge matters most clinically)"
        )
        out.append(Check("letd", "letd", 0.03, "relative", why, {"until_fraction": 0.2}))
    return tuple(out)


_FULL_ONLY = ("full",)
DW_WATER = Check(
    "dw_water",
    "dw_equals_edep",
    1e-6,
    "relative",
    "All water: dose-to-water ≡ deposit (every deposit category is converted)",
)
DW_CHECK = Check(
    "dw_pointwise",
    "dw_pointwise",
    0.01,
    "relative",
    (
        "Dose-to-water depth curve (per-step stopping power ratio), pointwise 1% from the entrance to the peak: it "
        "differs most from dose-to-medium in bone and metal"
    ),
    {"until_fraction": 0.9},
)


def _idd_case(cid: str, energy: float, depth: float, title: str) -> Case:
    return Case(
        id=cid, level="L2", title=title,
        processes=("ionisation", "delta", "straggling", "mcs", "nuclear_elastic", "nuclear_inelastic",
                   "secondary_ions", "neutrons", "gammas", "activation"),
        phantom=lambda: slab_phantom([(WATER, depth)], dz=0.5), beam=PencilBeam(energy_mev=energy),
        modes=("em", "full"), histories=1_000_000, checks=(*idd_checks(), DW_WATER),
        checks_by_mode={"category": _FULL_ONLY},
    )  # fmt: skip


CASES: tuple[Case, ...] = (
    # ---------- L1 單一過程 ----------
    Case(
        id="thin-water-100",
        level="L1",
        title=(
            "150 MeV through 10 cm of water: exit spectrum (fluctuations), angle and position (multiple scattering), "
            "transmission (nuclear losses)"
        ),
        processes=("ionisation", "straggling", "mcs", "nuclear_inelastic", "nuclear_elastic"),
        phantom=lambda: slab_phantom([(WATER, 100.0)], dz=5.0),
        beam=PencilBeam(energy_mev=150.0),
        modes=("em", "full"),
        histories=500_000,
        exit_bins=ExitBins(n_e=3000, e_max_mev=150.0, n_t=300, t_max_rad=0.15, n_x=300, x_max_mm=15.0),
        checks=(
            Check(
                "exit_e_mean",
                "exit_energy_mean",
                0.05,
                "MeV",
                "Mean exit energy = stopping power integral; 0.05 MeV ≈ 0.1 mm of water",
            ),
            Check(
                "exit_e_sd",
                "exit_energy_sd",
                0.02,
                "relative",
                "Energy straggling (Bohr σ about 1.5 MeV) 2%: MC codes should agree at this level",
            ),
            Check(
                "exit_theta",
                "exit_theta_sigma",
                0.02,
                "relative",
                (
                    "Multiple scattering angle σ (core) 2%: the Highland formula itself is about ±11%; MC codes "
                    "should agree to 2%"
                ),
            ),
            Check("exit_x", "exit_x_sigma", 0.02, "relative", "Exit lateral displacement σ (core) 2%"),
            Check(
                "exit_transmission",
                "exit_transmission",
                0.003,
                "÷ histories",
                "Primary proton transmission: about 9% nuclear loss (10 cm of water), within 0.3%",
            ),
        ),
    ),  # fmt: skip
    Case(
        id="thin-water-70",
        level="L1",
        title="70 MeV through 36 mm of water (about 23 MeV at the exit): low-energy straggling, where Tmax is"
        " comparable to the delta threshold and the fluctuation formulas differ",
        processes=("ionisation", "straggling", "mcs", "delta"),
        phantom=lambda: slab_phantom([(WATER, 36.0)], dz=2.0),
        beam=PencilBeam(energy_mev=70.0),
        modes=("em",),
        histories=1_000_000,
        exit_bins=ExitBins(n_e=800, e_max_mev=40.0, n_t=300, t_max_rad=0.3, n_x=300, x_max_mm=6.0),
        checks=(
            Check(
                "exit_e_mean",
                "exit_energy_mean",
                0.05,
                "MeV",
                "Mean exit energy = stopping power integral; at low energy 0.05 MeV ≈ 0.02 mm of water",
            ),
            Check(
                "exit_e_sd",
                "exit_energy_sd",
                0.02,
                "relative",
                "Energy straggling 2%: the low-energy fluctuation model",
            ),
            Check("exit_theta", "exit_theta_sigma", 0.02, "relative", "Low-energy multiple scattering angle σ 2%"),
        ),
    ),  # fmt: skip
    Case(
        id="thin-ti-10",
        level="L1",
        title="150 MeV through 1 cm of titanium: high-Z multiple scattering and energy loss",
        processes=("ionisation", "straggling", "mcs", "nuclear_inelastic"),
        phantom=lambda: slab_phantom([(TITANIUM, 10.0)], dz=1.0),
        beam=PencilBeam(energy_mev=150.0),
        modes=("em", "full"),
        histories=500_000,
        exit_bins=ExitBins(n_e=3000, e_max_mev=150.0, n_t=300, t_max_rad=0.15, n_x=300, x_max_mm=1.5),
        checks=(
            Check("exit_e_mean", "exit_energy_mean", 0.05, "MeV", "Titanium stopping power (I value 233 eV)"),
            Check("exit_e_sd", "exit_energy_sd", 0.02, "relative", "Energy straggling 2%"),
            Check("exit_theta", "exit_theta_sigma", 0.02, "relative", "High-Z multiple scattering angle σ 2%"),
            Check(
                "exit_x",
                "exit_x_sigma",
                0.03,
                "relative",
                "Exit lateral displacement σ 3% (small displacement, larger relative error)",
            ),
            Check("exit_transmission", "exit_transmission", 0.003, "÷ histories", "Primary proton transmission"),
        ),
    ),  # fmt: skip
    # ---------- L2 水中鉛筆束 ----------
    _idd_case("water-idd-70", 70.0, 60.0, "70 MeV pencil beam, water: IDD and energy budget"),
    _idd_case("water-idd-150", 150.0, 180.0, "150 MeV pencil beam, water: IDD and energy budget"),
    _idd_case(
        "water-idd-230", 230.0, 360.0, ("230 MeV pencil beam, water: IDD and energy budget (largest nuclear losses)")
    ),
    Case(
        id="water-lateral-150",
        level="L2",
        title="150 MeV, σ 3 mm, water: lateral σ with depth, halo",
        processes=("mcs", "nuclear_elastic", "nuclear_inelastic", "secondary_ions"),
        phantom=lambda: slab_phantom([(WATER, 170.0)], dz=2.0, lateral=(121, 1.0), lateral_y=(1, 400.0)),
        beam=PencilBeam(energy_mev=150.0, sigma_x_mm=3.0, sigma_y_mm=3.0),
        modes=("em", "full"),
        histories=1_000_000,
        checks=(
            Check("sigma_20", "lateral_sigma", 0.02, "relative", "Lateral core σ 2%", {"depth_mm": 20.0}),
            Check("sigma_80", "lateral_sigma", 0.02, "relative", "Lateral core σ 2%", {"depth_mm": 80.0}),
            Check(
                "sigma_140",
                "lateral_sigma",
                0.02,
                "relative",
                "Lateral core σ 2% (near the end of range, largest scattering)",
                {"depth_mm": 140.0},
            ),
            Check(
                "halo_80",
                "halo",
                0.05,
                "relative",
                (
                    "Fraction beyond 15 mm off axis (halo from nuclear reactions and large-angle scattering; about "
                    "1–3%) within 5% relative"
                ),
                {"depth_mm": 80.0, "radius_mm": 15.0},
            ),
            Check(
                "halo_140", "halo", 0.05, "relative", ("As above, 140 mm deep"), {"depth_mm": 140.0, "radius_mm": 15.0}
            ),
            Check("self_budget_closure", "self_budget_closure", 1e-4, "÷ incident", "The energy budget must close"),
        ),
    ),  # fmt: skip
    Case(
        id="water-lateral-narrow-150",
        level="L2",
        title=(
            "150 MeV, σ 0.5 mm, water: lateral σ dominated by multiple scattering (a wide beam dilutes scattering "
            "errors)"
        ),
        processes=("mcs",),
        phantom=lambda: slab_phantom([(WATER, 160.0)], dz=2.0, lateral=(121, 0.5), lateral_y=(1, 400.0)),
        beam=PencilBeam(energy_mev=150.0, sigma_x_mm=0.5, sigma_y_mm=0.5),
        modes=("em", "full"),
        histories=1_000_000,
        checks=(
            Check("sigma_40", "lateral_sigma", 0.02, "relative", "Lateral core σ 2%", {"depth_mm": 40.0}),
            Check("sigma_100", "lateral_sigma", 0.02, "relative", "Lateral core σ 2%", {"depth_mm": 100.0}),
            Check(
                "sigma_140",
                "lateral_sigma",
                0.02,
                "relative",
                "Lateral core σ 2% (scattering dominates the spot)",
                {"depth_mm": 140.0},
            ),
        ),
    ),  # fmt: skip
    # ---------- L3 異質 ----------
    Case(
        id="slab-bone-lung",
        level="L3",
        title="150 MeV, water 30 | bone 20 | lung 40 | water: interfaces and low density",
        processes=("ionisation", "straggling", "mcs", "nuclear_inelastic"),
        phantom=lambda: slab_phantom([(WATER, 30.0), (BONE, 20.0), (LUNG, 40.0), (WATER, 120.0)], dz=0.5),
        beam=PencilBeam(energy_mev=150.0),
        modes=("em", "full"),
        histories=1_000_000,
        checks=(*(c for c in idd_checks(letd=False) if c.id not in ("category", "peak_entrance")), DW_CHECK),
    ),  # fmt: skip
    Case(
        id="slab-titanium",
        level="L3",
        title="150 MeV, water 20 | titanium 5 | water: high-Z metal",
        processes=("ionisation", "straggling", "mcs", "nuclear_inelastic"),
        phantom=lambda: slab_phantom([(WATER, 20.0), (TITANIUM, 5.0), (WATER, 160.0)], dz=0.5),
        beam=PencilBeam(energy_mev=150.0),
        modes=("em", "full"),
        histories=1_000_000,
        checks=(*(c for c in idd_checks(letd=False) if c.id not in ("category", "peak_entrance")), DW_CHECK),
    ),  # fmt: skip
    Case(
        id="slab-air",
        level="L3",
        title="150 MeV, water 20 | air 30 | water: air cavity",
        processes=("ionisation", "mcs"),
        phantom=lambda: slab_phantom([(WATER, 20.0), (AIR, 30.0), (WATER, 160.0)], dz=0.5),
        beam=PencilBeam(energy_mev=150.0),
        modes=("em", "full"),
        histories=1_000_000,
        checks=tuple(c for c in idd_checks(letd=False) if c.id not in ("category", "peak_entrance")),
    ),  # fmt: skip
    Case(
        id="lateral-bone-edge",
        level="L3",
        title="150 MeV, σ 5 mm aimed at the edge of a 2 cm bone block: range splitting behind the interface",
        processes=("ionisation", "mcs", "straggling"),
        phantom=lambda: lateral_interface_phantom(
            insert=BONE, z0=20.0, thickness=20.0, depth=180.0, dz=1.0, nx=61, dx=1.0, ny_width=400.0
        ),  # fmt: skip
        beam=PencilBeam(energy_mev=150.0, sigma_x_mm=5.0, sigma_y_mm=5.0),
        modes=("em", "full"),
        histories=1_000_000,
        checks=(
            Check(
                "range_map",
                "range_map",
                0.3,
                "mm",
                "R80 of each column (short behind bone, long behind water, mixed at the edge) within 0.3 mm + 3σ",
                {"x_range_mm": (-12.0, 12.0), "column_threshold": 0.2},
            ),
            Check(
                "dose_pointwise",
                "dose_pointwise",
                0.02,
                "÷ peak",
                (
                    "Each (x, z) point within 2% of the peak + 3σ for ≥ 98% of points (room for the high-gradient "
                    "interface edge)"
                ),
                {"threshold": 0.1, "min_pass_rate": 0.98},
            ),
            Check("self_budget_closure", "self_budget_closure", 1e-4, "÷ incident", "The energy budget must close"),
        ),
    ),  # fmt: skip
)


def by_id(cid: str) -> Case:
    for c in CASES:
        if c.id == cid:
            return c
    raise KeyError(cid)
