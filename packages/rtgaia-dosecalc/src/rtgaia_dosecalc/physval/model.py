"""驗證機制共用的資料結構：假體、鉛筆束、物理設定、模擬結果。

參考引擎（`proton.g4ref`，Geant4）與受測引擎（GPU）都實作同一個介面
`simulate(phantom, beam, physics, histories, seed) -> SimResult`，比對的兩邊吃的是同一份體素假體。

座標：假體前表面在 z ＝ 0，x、y 以 0 為中心；射束沿 +z。陣列都是 (nz, ny, nx)。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

CATEGORIES = ("primary", "secondary_proton", "ion", "electron", "other")
"""沉積能量依粒子分：一次粒子、二次質子、其他離子（d、t、³He、α、反衝核）、電子／正子、其他。"""

BUDGET_FIELDS = (
    "incident", "deposit", "out_proton", "out_neutron", "out_gamma", "out_electron", "out_ion", "out_other",
    "q_hadronic", "q_other", "world_deposit", "killed",
)  # fmt: skip
"""能量去向（每個歷史的平均，MeV）：入射 ＝ 沉積 ＋ 離開假體的動能（依粒子）＋ 質量變化（核反應 Q 等）＋ 世界裡的
沉積 ＋ 被截止條件殺掉時帶走的動能。"""

PHYSICS_MODES = ("em", "elastic", "full")
NUCLEAR_MODELS = ("BIC", "BERT", "INCLXX")


@dataclass(frozen=True)
class Medium:
    """材質：Geant4 NIST 材質（`nist`，可改密度）或元素質量分率（`fractions`）。"""

    name: str
    density: float
    """g/cm³。"""
    nist: str | None = None
    fractions: tuple[tuple[str, float], ...] = ()
    mean_ev: float | None = None
    """平均激發能（eV；只給元素組成的材質）：None ＝ 照 Geant4 從元素推。人體組織用凝態規則的值（`patient`）。"""

    def line(self) -> str:
        if self.nist:
            return f"material {self.name} nist {self.nist} {self.density:.6g}"
        comp = " ".join(f"{e} {f:.8g}" for e, f in self.fractions)
        tail = f" I {self.mean_ev:.6g}" if self.mean_ev else ""
        return f"material {self.name} mix {self.density:.6g} {len(self.fractions)} {comp}{tail}"


@dataclass
class Phantom:
    shape: tuple[int, int, int]
    """(nz, ny, nx)。"""
    spacing: tuple[float, float, float]
    """(dz, dy, dx) mm。"""
    media: list[Medium]
    index: np.ndarray
    """(nz, ny, nx) uint16：每個體素的材質（`media` 的順序）。"""
    rho: np.ndarray | None = None
    """(nz, ny, nx) 每個體素自己的密度（g/cm³；病人 CT）；None ＝ 用材質的密度。截面照密度 ÷ 材質的參考密度縮放。"""

    def __post_init__(self) -> None:
        self.index = np.ascontiguousarray(self.index, dtype=np.uint16)
        if self.index.shape != tuple(self.shape):
            raise ValueError(f"index shape {self.index.shape} ≠ {self.shape}")
        if self.index.size and int(self.index.max()) >= len(self.media):
            raise ValueError("index has a medium number beyond media")
        if self.rho is not None:
            self.rho = np.ascontiguousarray(self.rho, dtype=np.float64)
            if self.rho.shape != tuple(self.shape):
                raise ValueError(f"rho shape {self.rho.shape} ≠ {self.shape}")

    @property
    def voxel_volume_cm3(self) -> float:
        dz, dy, dx = self.spacing
        return dz * dy * dx / 1000.0

    def density(self) -> np.ndarray:
        if self.rho is not None:
            return self.rho
        rho = np.array([m.density for m in self.media], dtype=np.float64)
        return rho[self.index]

    def z_centers(self) -> np.ndarray:
        return (np.arange(self.shape[0]) + 0.5) * self.spacing[0]

    def x_centers(self) -> np.ndarray:
        n, d = self.shape[2], self.spacing[2]
        return (np.arange(n) - (n - 1) / 2) * d

    def y_centers(self) -> np.ndarray:
        n, d = self.shape[1], self.spacing[1]
        return (np.arange(n) - (n - 1) / 2) * d

    def digest(self) -> str:
        h = hashlib.sha256()
        h.update(json.dumps([self.shape, self.spacing, [m.line() for m in self.media]]).encode())
        h.update(self.index.tobytes())
        if self.rho is not None:
            h.update(self.rho.tobytes())
        return h.hexdigest()[:16]


@dataclass(frozen=True)
class PencilBeam:
    particle: str = "proton"
    energy_mev: float = 150.0
    sigma_e_mev: float = 0.0
    sigma_x_mm: float = 0.0
    sigma_y_mm: float = 0.0
    sigma_tx_rad: float = 0.0
    sigma_ty_rad: float = 0.0
    cov_x_mm_rad: float = 0.0
    """位置與角度的共變異數（前表面上）：spot 大小隨距離 σ(z)² ＝ σx² ＋ 2·cov·z ＋ σθ²·z²。"""
    cov_y_mm_rad: float = 0.0

    def line(self) -> str:
        return (
            f"beam {self.particle} {self.energy_mev:.9g} {self.sigma_e_mev:.9g} {self.sigma_x_mm:.9g} "
            f"{self.sigma_y_mm:.9g} {self.sigma_tx_rad:.9g} {self.sigma_ty_rad:.9g} {self.cov_x_mm_rad:.9g} "
            f"{self.cov_y_mm_rad:.9g}"
        )


@dataclass(frozen=True)
class Physics:
    mode: str = "full"
    """em（只有電磁）／elastic（＋核彈性）／full（＋非彈性核反應）。"""
    model: str = "BIC"
    """非彈性核反應的模型（full 才有意義）：BIC（參考）、BERT、INCLXX（估核模型帶）。"""
    neutrons: str = "transport"
    """transport：中子照常輸運；kill：產生時記下動能就結束（跟只記帳的引擎比；兩者的差另外量）。"""
    decay: str = "off"
    """活化產物的放射性衰變：off（照射當下的劑量，預設）／on（量延遲衰變的貢獻）。"""

    def __post_init__(self) -> None:
        if self.decay not in ("off", "on"):
            raise ValueError("decay must be off or on")
        if self.neutrons not in ("transport", "kill"):
            raise ValueError("neutrons must be transport or kill")
        if self.mode not in PHYSICS_MODES:
            raise ValueError(f"physics mode must be one of {PHYSICS_MODES}")
        if self.model not in NUCLEAR_MODELS:
            raise ValueError(f"nuclear model must be one of {NUCLEAR_MODELS}")


@dataclass(frozen=True)
class ExitBins:
    """一次粒子在假體後表面的分佈：動能 [0, e_max)、θx [−t_max, t_max)、x [−x_max, x_max)。"""

    n_e: int = 200
    e_max_mev: float = 250.0
    n_t: int = 200
    t_max_rad: float = 0.1
    n_x: int = 200
    x_max_mm: float = 20.0

    def line(self) -> str:
        return f"exit {self.n_e} {self.e_max_mev:.9g} {self.n_t} {self.t_max_rad:.9g} {self.n_x} {self.x_max_mm:.9g}"


@dataclass
class SimResult:
    """每個歷史的平均（÷ 歷史數）。"""

    engine: str
    edep: np.ndarray
    """(nz, ny, nx) MeV／歷史。"""
    edep_sd: np.ndarray
    """同形狀：`edep` 的 1σ（批次法）。"""
    categories: dict[str, np.ndarray]
    """`CATEGORIES` 各自的沉積（MeV／歷史）。"""
    dose_to_water_edep: np.ndarray | None
    """Σ 沉積 × (S/ρ)水 ／ (S/ρ)介質（MeV／歷史）：÷（**介質**密度 × 體素體積）→ dose-to-water
    （D_w ＝ D_m × s_w,m；見 `dose_to_water_gy`）。"""
    letd: np.ndarray | None
    """質子的劑量平均 LET（keV/µm，介質；沒有質子沉積的體素是 NaN）。"""
    budget: dict[str, float]
    """`BUDGET_FIELDS` 每個歷史的平均（MeV）。"""
    budget_sd: dict[str, float]
    letd_sd: np.ndarray | None = None
    """`letd` 的 1σ（批次，delta method）。"""
    exit: dict[str, np.ndarray] = field(default_factory=dict)
    """`energy`、`theta_x`、`x`：(批數, 格數)，每一批「每個歷史」的機率（÷ 該批歷史數，不是 ÷ 出去的粒子數）。"""
    histories: int = 0
    batches: int = 1
    seconds: float = 0.0
    meta: dict[str, Any] = field(default_factory=dict)

    def dose_gy(self, phantom: Phantom) -> np.ndarray:
        """Gy／歷史（dose-to-medium）。1 MeV ＝ 1.602176634e-13 J。"""
        mass_kg = phantom.density() * phantom.voxel_volume_cm3 / 1000.0
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(mass_kg > 0, self.edep * 1.602176634e-13 / mass_kg, 0.0)

    def dose_to_water_gy(self, phantom: Phantom) -> np.ndarray:
        """Gy／歷史（dose-to-water）：D_m × 阻擋本領比 ＝ (Σ 沉積 × s_w,m) ／ (介質密度 × 體積)。"""
        if self.dose_to_water_edep is None:
            raise ValueError("This result has no dose-to-water")
        mass_kg = phantom.density() * phantom.voxel_volume_cm3 / 1000.0
        with np.errstate(divide="ignore", invalid="ignore"):
            return np.where(mass_kg > 0, self.dose_to_water_edep * 1.602176634e-13 / mass_kg, 0.0)

    def idd(self) -> np.ndarray:
        """側向積分的深度沉積（MeV／歷史，每個深度格）。"""
        return self.edep.sum(axis=(1, 2))

    def idd_sd(self) -> np.ndarray:
        # 同一個深度格裡各體素的批次誤差不是獨立的；保守地線性相加（上限）
        return self.edep_sd.sum(axis=(1, 2))

    def to_npz(self, path: Any) -> None:
        arrays: dict[str, np.ndarray] = {"edep": self.edep, "edep_sd": self.edep_sd}
        for k, v in self.categories.items():
            arrays[f"cat_{k}"] = v
        if self.dose_to_water_edep is not None:
            arrays["dw"] = self.dose_to_water_edep
        if self.letd is not None:
            arrays["letd"] = self.letd
        if self.letd_sd is not None:
            arrays["letd_sd"] = self.letd_sd
        for k, v in self.exit.items():
            arrays[f"exit_{k}"] = v
        meta = {
            "engine": self.engine, "budget": self.budget, "budget_sd": self.budget_sd, "histories": self.histories,
            "seconds": self.seconds, "batches": self.batches, "meta": self.meta,
        }  # fmt: skip
        np.savez_compressed(path, __meta__=np.frombuffer(json.dumps(meta).encode(), dtype=np.uint8), **arrays)

    @classmethod
    def from_npz(cls, path: Any) -> SimResult:
        with np.load(path) as z:
            meta = json.loads(bytes(z["__meta__"]).decode())
            cats = {k[4:]: z[k] for k in z.files if k.startswith("cat_")}
            ex = {k[5:]: z[k] for k in z.files if k.startswith("exit_")}
            return cls(
                engine=meta["engine"], edep=z["edep"], edep_sd=z["edep_sd"], categories=cats,
                dose_to_water_edep=z["dw"] if "dw" in z.files else None,
                letd=z["letd"] if "letd" in z.files else None, budget=meta["budget"], budget_sd=meta["budget_sd"],
                letd_sd=z["letd_sd"] if "letd_sd" in z.files else None,
                exit=ex, histories=meta["histories"], seconds=meta["seconds"], batches=meta.get("batches", 1),
                meta=meta["meta"],
            )  # fmt: skip


def spec_key(phantom: Phantom, beam: PencilBeam, physics: Physics, histories: int, seed: int, extra: Any = None) -> str:
    doc = {
        "phantom": phantom.digest(), "beam": asdict(beam), "physics": asdict(physics), "histories": histories,
        "seed": seed, "extra": extra,
    }  # fmt: skip
    return hashlib.sha256(json.dumps(doc, sort_keys=True, default=str).encode()).hexdigest()[:16]
