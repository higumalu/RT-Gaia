"""質子 PBS 射束模型：每個能量層在等中心平面（真空等效）的相空間 ＋ 絕對校正。

    能量：平均 E、能量分散 σE（高斯）
    光學（x、y 各一組）：等中心平面上的 σ、角度 σθ、位置－角度共變異數 cov
        → 空氣中的 spot 大小 σ(z)² ＝ σ² ＋ 2·cov·z ＋ σθ²·z²（z 沿射束，等中心 ＝ 0）
    絕對：每 MU 的質子數

這是「用量測到的東西直接描述射束」的模型（跟 TOPAS／MCsquare 常用的 BDL 同一類），不模擬噴嘴：空氣中的 spot 大小
本來就含空氣散射，擬合出來的 σθ 是有效值。從等中心平面到假體表面：光學用真空中的直線傳遞，能量加減這段空氣的
損失（`air_stopping_mev_per_mm`；表面在等中心上游 200 mm 時 150 MeV 約 0.1 MeV ＝ 射程 0.2 mm）。

單一高斯光學的限制：真實噴嘴出來的角分佈帶著上游散射體（真空窗、游離腔）的非高斯尾巴，擬合「空氣中核心 σ」得到的
有效 σθ 讓水中 spot 在低能時寬約 2%（虛擬噴嘴 100 MeV；190 MeV 約 1%）—— 雙高斯 spot 模型之後再做。

座標：z 沿射束、往下游為正、等中心 ＝ 0；單位 MeV、mm、rad。

模型參數都要說得出約束它的資料（`fit` 記在每一層的 `fit_info`）：能量 ← IDD 的 R80、能量分散 ← 遠端落差、
光學 ← 至少三個平面的空氣中 spot 大小、絕對 ← 淺處的劑量面積積。
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any

from ..physval.model import PencilBeam


@dataclass
class Optics:
    sigma_mm: float
    sigma_theta_rad: float
    cov_mm_rad: float = 0.0

    def sigma_at(self, z_mm: float) -> float:
        """距等中心 z（沿射束，往下游為正）的空氣中 spot σ。"""
        return math.sqrt(max(self.sigma_mm**2 + 2 * self.cov_mm_rad * z_mm + self.sigma_theta_rad**2 * z_mm**2, 0.0))

    def moved(self, z_mm: float) -> Optics:
        """真空中傳遞到 z：σ² ＝ σ² ＋ 2cov·z ＋ σθ² z²、cov ＝ cov ＋ σθ²·z、σθ 不變。"""
        return Optics(self.sigma_at(z_mm), self.sigma_theta_rad, self.cov_mm_rad + self.sigma_theta_rad**2 * z_mm)


FORMAT_VERSION = 1
INTERPOLATION_MARGIN_MEV = 0.5
"""能量表兩端外最多容許這麼多（MeV）；再外面就報錯，不默默夾到端點。"""


@dataclass
class Layer:
    nominal_mev: float
    energy_mev: float
    sigma_e_mev: float
    x: Optics
    y: Optics
    protons_per_mu: float = 1.0e8
    fit_info: dict[str, Any] = field(default_factory=dict)
    air_stopping_mev_per_mm: float = 0.0
    """這個能量的質子在空氣（1.205 mg/cm³）的阻擋本領：表面不在等中心時修正能量。"""


@dataclass
class ProtonBeamModel:
    id: str
    name: str
    layers: list[Layer]
    particle: str = "proton"
    source: dict[str, Any] = field(default_factory=dict)
    """來源標記：`kind`（measured／synthetic／literature）、說明；示範模型一律標示範。"""

    def interpolate(self, nominal_mev: float) -> Layer:
        """兩個能量層之間線性內插（能量、能量分散、光學參數、每 MU 質子數）；在能量表外（超過 0.5 MeV）報錯。
        回傳新的物件（改它不會改到模型）。"""
        import copy

        lays = sorted(self.layers, key=lambda lay: lay.nominal_mev)
        noms = [lay.nominal_mev for lay in lays]
        if len(set(noms)) != len(noms):
            raise ValueError("The beam model has duplicate energy layers")
        lo, hi = noms[0], noms[-1]
        if not (lo - INTERPOLATION_MARGIN_MEV <= nominal_mev <= hi + INTERPOLATION_MARGIN_MEV):
            raise ValueError(f"Energy {nominal_mev:g} MeV is outside the beam model's energy table ({lo:g}–{hi:g} MeV)")
        if nominal_mev <= lo:
            return copy.deepcopy(lays[0])
        if nominal_mev >= hi:
            return copy.deepcopy(lays[-1])
        for a, b in zip(lays, lays[1:], strict=False):
            if a.nominal_mev <= nominal_mev <= b.nominal_mev:
                t = (nominal_mev - a.nominal_mev) / (b.nominal_mev - a.nominal_mev)

                def lerp(u: float, v: float, t: float = t) -> float:
                    return u + t * (v - u)

                def opt(p: Optics, q: Optics) -> Optics:
                    return Optics(lerp(p.sigma_mm, q.sigma_mm), lerp(p.sigma_theta_rad, q.sigma_theta_rad),
                                  lerp(p.cov_mm_rad, q.cov_mm_rad))  # fmt: skip

                return Layer(nominal_mev, lerp(a.energy_mev, b.energy_mev), lerp(a.sigma_e_mev, b.sigma_e_mev),
                             opt(a.x, b.x), opt(a.y, b.y), lerp(a.protons_per_mu, b.protons_per_mu),
                             {"interpolated_from": [a.nominal_mev, b.nominal_mev]},
                             lerp(a.air_stopping_mev_per_mm, b.air_stopping_mev_per_mm))  # fmt: skip
        raise AssertionError("unreachable")

    def source_at(self, nominal_mev: float, z_surface_mm: float) -> PencilBeam:
        """假體前表面在 z（距等中心，沿射束；表面在等中心上游就是負的）時的鉛筆束。"""
        lay = self.interpolate(nominal_mev)
        ox, oy = lay.x.moved(z_surface_mm), lay.y.moved(z_surface_mm)
        # 表面在等中心上游（z < 0）：少走了 |z| 的空氣 → 能量比等中心高；下游則低
        energy = lay.energy_mev - lay.air_stopping_mev_per_mm * z_surface_mm
        return PencilBeam(
            particle=self.particle, energy_mev=energy, sigma_e_mev=lay.sigma_e_mev,
            sigma_x_mm=ox.sigma_mm, sigma_y_mm=oy.sigma_mm, sigma_tx_rad=ox.sigma_theta_rad,
            sigma_ty_rad=oy.sigma_theta_rad, cov_x_mm_rad=ox.cov_mm_rad, cov_y_mm_rad=oy.cov_mm_rad,
        )  # fmt: skip

    def to_json(self) -> str:
        doc = {"format_version": FORMAT_VERSION, "units": {"energy": "MeV", "length": "mm", "angle": "rad"},
               "z_convention": "along the beam, downstream positive, isocentre = 0", **asdict(self)}  # fmt: skip
        return json.dumps(doc, ensure_ascii=False, indent=1, default=float)

    @classmethod
    def from_json(cls, text: str) -> ProtonBeamModel:
        d = json.loads(text)
        layers = [
            Layer(
                lay["nominal_mev"],
                lay["energy_mev"],
                lay["sigma_e_mev"],
                Optics(**lay["x"]),
                Optics(**lay["y"]),
                lay.get("protons_per_mu", 1e8),
                lay.get("fit_info", {}),
                lay.get("air_stopping_mev_per_mm", 0.0),
            )  # fmt: skip
            for lay in d["layers"]
        ]
        if d.get("format_version", 1) != FORMAT_VERSION:
            raise ValueError(f"Beam model format version {d.get('format_version')}; only {FORMAT_VERSION} is read here")
        return cls(d["id"], d["name"], layers, d.get("particle", "proton"), d.get("source", {}))


def fit_optics(z_mm: list[float], sigma_mm: list[float]) -> tuple[Optics, dict[str, Any]]:
    """σ(z)² ＝ A ＋ 2Bz ＋ Cz² 的最小平方（≥ 3 個平面）→ 等中心的 σ、cov、σθ，與殘差、參數的不確定度。"""
    import numpy as np

    z = np.asarray(z_mm, dtype=np.float64)
    s2 = np.asarray(sigma_mm, dtype=np.float64) ** 2
    if z.size < 3 or np.ptp(z) <= 0:
        raise ValueError("The optics fit needs spot sizes at three or more distinct planes")
    a = np.stack([np.ones_like(z), 2 * z, z * z], axis=1)
    coef, res, _, _ = np.linalg.lstsq(a, s2, rcond=None)
    A, B, C = (float(v) for v in coef)
    fit = a @ coef
    resid = np.sqrt(np.maximum(fit, 0)) - np.sqrt(s2)
    dof = z.size - 3
    if dof > 0:
        cov = np.linalg.inv(a.T @ a) * float(np.sum((fit - s2) ** 2)) / dof
        sd = {"sigma2_mm2": math.sqrt(max(cov[0, 0], 0)), "cov_mm_rad": math.sqrt(max(cov[1, 1], 0)),
              "theta2_rad2": math.sqrt(max(cov[2, 2], 0))}  # fmt: skip
    else:  # 剛好三個平面：殘差恆為 0，看不出不確定度
        sd = {"sigma2_mm2": math.nan, "cov_mm_rad": math.nan, "theta2_rad2": math.nan}
    info = {
        "planes_mm": [float(v) for v in z], "residual_mm": [float(v) for v in resid],
        "max_residual_mm": float(np.max(np.abs(resid))), "sd": sd,
        "weak": bool(dof <= 0) or float(np.ptp(z)) < 200.0,
    }  # fmt: skip
    if C < 0 or A < 0:
        raise ValueError(
            f"Implausible optics fit (σ² coefficients A = {A:.3g}, C = {C:.3g}): planes too close or bad data"
        )
    if A * C - B * B <= 0:
        raise ValueError(
            f"Implausible optics fit: emittance σ²σθ² − cov² = {A * C - B * B:.3g} ≤ 0 (σ² would be negative at some z)"
        )
    return Optics(math.sqrt(A), math.sqrt(C), B), info


MODELS_DIR = __import__("pathlib").Path(__file__).with_name("models")
DEMO_MODEL_ID = "demo-pbs-synthetic"


def builtin_models() -> list[ProtonBeamModel]:
    """內建的質子射束模型（示範用：虛擬噴嘴的合成資料擬合，不代表任何實機）。"""
    return [ProtonBeamModel.from_json(p.read_text(encoding="utf-8")) for p in sorted(MODELS_DIR.glob("*.json"))]


def model_entry(model: ProtonBeamModel) -> dict[str, Any]:
    """劑量計算封包的 `beam_model`（跟光子的同一組鍵；參數在 `params`）。"""
    lo = min(lay.nominal_mev for lay in model.layers)
    hi = max(lay.nominal_mev for lay in model.layers)
    return {"model_id": model.id, "name": model.name, "demo": model.source.get("kind") != "measured",
            "particle": model.particle, "energy_mv": None, "fluence_mode": None, "energy_range_mev": [lo, hi],
            "params": json.loads(model.to_json())}  # fmt: skip


def model_for(model_id: str | None = None) -> tuple[dict[str, Any] | None, str | None]:
    """計畫用哪個質子模型：指定的，不然內建的示範模型。"""
    models = {m.id: m for m in builtin_models()}
    mid = model_id or DEMO_MODEL_ID
    m = models.get(mid)
    if m is None:
        return None, f"沒有質子射束模型 {mid}"
    return model_entry(m), None
