"""物理楔形板（實體的金屬楔形）：射束模型的配件 —— 材質、在機頭裡的高度、沿楔形方向的厚度輪廓。

## 模型（`model["accessories"]["wedges"]`，不在 `params` 裡：開放野的 MU 校正不受影響）

每個楔形板 `{"wedge_id", "angle_deg", "material", "z_mm", "s_mm", "t_mm", "motorized"?}`：
* `z_mm`：射源到楔形板中間平面的距離；
* `s_mm`：等中心平面上沿楔形方向的位置（薄端 → 厚端遞增）、`t_mm`：那條射線穿過的金屬厚度（物理 mm，沿射束軸）；
  輪廓外面：薄端以外 0（沒有楔形）、厚端以外照最後一點。

## 方向

RTPLAN 的 `WedgeOrientation`（度）是楔形板座標相對於射束限制裝置座標轉的角度；IEC 61217 的楔形板座標裡薄端朝 +Y。
所以 θ ＝ 0 時厚度沿 −Y_BLD 增加，θ 讓這個方向在 BLD 的 xy 平面轉 θ（逆時針）。這是照標準的推論，廠商的實際計畫
還沒對過。

## 劑量

GPU Monte Carlo：射線在楔形板中間平面的位置投影到等中心平面 → 厚度 → 能量相依的衰減（NIST 的 μ/ρ），光子被吸收
就結束；電子污染碰到楔形板就停。CCCS：通量乘能譜平均的穿透率（克馬加權；硬化不算進能譜）。楔形板自己的散射不模擬
（量測的楔形因子裡有幾 %）；OpenTOPAS 引擎還不支援。

## 擬合

`fit_thickness`：空氣中（迷你假體）有楔形 ÷ 沒有楔形的剖面 ＝ 穿透率 → 每一點用模型的能譜反推厚度（能譜平均的
穿透隨厚度單調遞減，二分法）。

## 示範楔形板（`demo_wedges`）

15／30／45／60°，鐵；等中心平面 20 cm 寬（±100 mm），穿透 ∝ exp(−c_θ·s)、c_θ ＝ c₆₀·tan θ／tan 60°，c₆₀ 用 EDW
同一個擬合（`edw.C_PER_CM`，水裡的有效衰減 × tan 60°）—— 等劑量線在 10 cm 深斜 θ 的那種通量；只是示範的幾何，
不是任何廠商的。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

NIST_MU_RHO: dict[str, tuple[tuple[float, float], ...]] = {
    # 總衰減（含同調散射），cm²/g；NIST XCOM（Hubbell & Seltzer 的表）
    "iron": (
        (0.1, 0.3717), (0.15, 0.1964), (0.2, 0.146), (0.3, 0.1099), (0.4, 0.094), (0.5, 0.08414), (0.6, 0.07704),
        (0.8, 0.06699), (1.0, 0.05995), (1.25, 0.0535), (1.5, 0.04883), (2.0, 0.04265), (3.0, 0.03621),
        (4.0, 0.03312), (5.0, 0.03146), (6.0, 0.03057), (8.0, 0.02991), (10.0, 0.02994),
    ),
    "lead": (
        (0.1, 5.549), (0.15, 2.014), (0.2, 0.9985), (0.3, 0.4031), (0.4, 0.2323), (0.5, 0.1614), (0.6, 0.1248),
        (0.8, 0.0887), (1.0, 0.07102), (1.25, 0.05876), (1.5, 0.05222), (2.0, 0.04606), (3.0, 0.04234),
        (4.0, 0.04197), (5.0, 0.04272), (6.0, 0.04391), (8.0, 0.04675), (10.0, 0.04972),
    ),
}  # fmt: skip
DENSITY = {"iron": 7.874, "lead": 11.35, "copper": 8.96}
MATERIALS = ("iron", "lead", "copper")
WATER_MU_EN_RHO = (
    # 水的質能吸收係數 μ_en/ρ（cm²/g；NIST）：克馬加權用
    (0.1, 0.02546), (0.15, 0.02764), (0.2, 0.02967), (0.3, 0.03192), (0.4, 0.03279), (0.5, 0.03299),
    (0.6, 0.03284), (0.8, 0.03206), (1.0, 0.03103), (1.25, 0.02965), (1.5, 0.02833), (2.0, 0.02608),
    (3.0, 0.02281), (4.0, 0.02066), (5.0, 0.01915), (6.0, 0.01806), (8.0, 0.01658), (10.0, 0.01566),
)  # fmt: skip
DEMO_ANGLES = (15.0, 30.0, 45.0, 60.0)
DEMO_HALF_MM = 100.0
DEMO_Z_MM = 560.0
"""示範楔形板的高度（射源到中間平面）：典型的配件槽位置。"""


def _loglog(table: tuple[tuple[float, float], ...], e: Any) -> np.ndarray:
    x = np.log([v for v, _ in table])
    y = np.log([m for _, m in table])
    return np.exp(np.interp(np.log(np.clip(np.asarray(e, dtype=np.float64), table[0][0], table[-1][0])), x, y))


def mu_per_mm(material: str, e: Any) -> np.ndarray:
    """線衰減係數（1／mm）。"""
    if material == "copper":
        from .beam_models import NIST_CU_MU_RHO

        table = NIST_CU_MU_RHO
    else:
        table = NIST_MU_RHO[material]
    return _loglog(table, e) * DENSITY[material] / 10.0


@dataclass
class WedgeSpec:
    wedge_id: str
    angle_deg: float
    material: str
    z_mm: float
    s_mm: np.ndarray
    t_mm: np.ndarray
    motorized: bool = False

    def thickness(self, s: Any) -> np.ndarray:
        s = np.asarray(s, dtype=np.float64)
        t = np.interp(s, self.s_mm, self.t_mm, left=0.0, right=float(self.t_mm[-1]))
        return np.where(s < self.s_mm[0], 0.0, t)

    def to_doc(self) -> dict[str, Any]:
        return {"wedge_id": self.wedge_id, "angle_deg": self.angle_deg, "material": self.material, "z_mm": self.z_mm,
                "s_mm": [round(float(v), 3) for v in self.s_mm], "t_mm": [round(float(v), 4) for v in self.t_mm],
                "motorized": self.motorized}  # fmt: skip


def check_spec(doc: Any) -> tuple[WedgeSpec | None, str | None]:
    """模型裡的一個楔形板 → `WedgeSpec`；不合格回原因。"""
    if not isinstance(doc, dict):
        return None, "楔形板的格式不對"
    try:
        s = np.asarray(doc["s_mm"], dtype=np.float64)
        t = np.asarray(doc["t_mm"], dtype=np.float64)
        spec = WedgeSpec(wedge_id=str(doc["wedge_id"]), angle_deg=float(doc["angle_deg"]),
                         material=str(doc.get("material") or "iron"), z_mm=float(doc["z_mm"]), s_mm=s, t_mm=t,
                         motorized=bool(doc.get("motorized", False)))  # fmt: skip
    except (KeyError, TypeError, ValueError):
        return None, "楔形板要有 wedge_id、angle_deg、z_mm、s_mm、t_mm"
    if spec.material not in MATERIALS:
        return None, f"楔形板的材質 {spec.material}：只有 {'、'.join(MATERIALS)}"
    if len(s) < 2 or len(s) != len(t) or np.any(np.diff(s) <= 0) or np.any(t < 0) or not np.all(np.isfinite(t)):
        return None, f"楔形板 {spec.wedge_id} 的厚度輪廓不對（位置要遞增、厚度 ≥ 0）"
    if not 0 < spec.z_mm < 1000:
        return None, f"楔形板 {spec.wedge_id} 的高度 {spec.z_mm:g} mm 不合理"
    return spec, None


def specs(model: dict[str, Any]) -> list[WedgeSpec]:
    out = []
    for doc in (model.get("accessories") or {}).get("wedges") or []:
        spec, _why = check_spec(doc)
        if spec is not None:
            out.append(spec)
    return out


def match(model: dict[str, Any], wedge: dict[str, Any]) -> tuple[WedgeSpec | None, str | None]:
    """計畫的楔形板 → 射束模型的配件：ID 一樣優先，其次角度一樣（電動楔形看 `motorized`）。"""
    cands = specs(model)
    wid = str(wedge.get("wedge_id") or "").strip().upper()
    hit = next((c for c in cands if c.wedge_id.upper() == wid), None) if wid else None
    if hit is None:
        motor = bool(wedge.get("motorized"))
        hit = next((c for c in cands if abs(c.angle_deg - float(wedge.get("angle_deg") or -1)) < 0.5
                    and c.motorized == motor), None)  # fmt: skip
    if hit is None:
        return None, (f"射束模型「{model.get('name') or model.get('model_id')}」沒有楔形板 "
                      f"{wid or '(沒有 ID)'}（{float(wedge.get('angle_deg') or 0):g}°）")  # fmt: skip
    return hit, None


def axis(orientation_deg: float) -> tuple[float, float]:
    """厚度增加的方向（BLD 的 xy 單位向量）：θ ＝ 0 時 −Y，逆時針轉 θ。"""
    a = math.radians(orientation_deg)
    return (math.sin(a), -math.cos(a))


def kerma_weights(energies: Any, weights: Any) -> tuple[np.ndarray, np.ndarray]:
    """能譜（光子通量）→ 克馬加權（E·μ_en/ρ 水）：迷你假體量的是這個。"""
    e = np.asarray(energies, dtype=np.float64)
    w = np.asarray(weights, dtype=np.float64) * e * _loglog(WATER_MU_EN_RHO, e)
    return e, w / w.sum()


def transmission(material: str, thickness_mm: Any, energies: Any, weights: Any) -> np.ndarray:
    """能譜平均（克馬加權）的穿透率。"""
    e, w = kerma_weights(energies, weights)
    mu = mu_per_mm(material, e)
    t = np.asarray(thickness_mm, dtype=np.float64)
    return np.tensordot(np.exp(-np.multiply.outer(t, mu)), w, axes=([-1], [0]))


def transmission_map(spec: WedgeSpec, orientation_deg: float, x: Any, y: Any, energies: Any, weights: Any,
                     sad: float = 1000.0) -> np.ndarray:  # fmt: skip
    """等中心平面上 (x, y)（BLD）的穿透率；沿射線的斜度忽略（等中心平面的座標直接換成楔形板上的位置）。"""
    ax, ay = axis(orientation_deg)
    s = np.asarray(x) * ax + np.asarray(y) * ay
    t = spec.thickness(s)
    flat = t.ravel()
    uniq, inv = np.unique(np.round(flat, 2), return_inverse=True)
    return transmission(spec.material, uniq, energies, weights)[inv].reshape(t.shape)


def fit_thickness(s_mm: Any, ratio: Any, energies: Any, weights: Any, material: str = "iron") -> np.ndarray:
    """空氣中的穿透比（有楔形 ÷ 沒有）→ 每一點的厚度（mm）；比 ≥ 1 的地方是 0。"""
    r = np.clip(np.asarray(ratio, dtype=np.float64), 1e-4, None)
    out = np.zeros_like(r)
    for i, target in enumerate(r):
        if target >= 1.0:
            continue
        lo, hi = 0.0, 1.0
        while float(transmission(material, hi, energies, weights)) > target:
            hi *= 2.0
            if hi > 1e4:
                break
        for _ in range(60):
            mid = 0.5 * (lo + hi)
            if float(transmission(material, mid, energies, weights)) > target:
                lo = mid
            else:
                hi = mid
        out[i] = 0.5 * (lo + hi)
    return out


def demo_wedges(energy_mv: float, energies: Any, weights: Any) -> list[dict[str, Any]]:
    """示範楔形板（見模組說明）：每個角度一個，鐵、高度 `DEMO_Z_MM`（每次回新的一份；算過的留著）。"""
    import copy

    key = (float(energy_mv), tuple(float(v) for v in energies), tuple(float(v) for v in weights))
    if key not in _DEMO_CACHE:
        _DEMO_CACHE[key] = _demo_wedges(*key)
    return copy.deepcopy(_DEMO_CACHE[key])


_DEMO_CACHE: dict[tuple[Any, ...], list[dict[str, Any]]] = {}


def _demo_wedges(energy_mv: float, energies: Any, weights: Any) -> list[dict[str, Any]]:
    from .edw import C_PER_CM

    c60 = C_PER_CM[min(C_PER_CM, key=lambda k: abs(k - energy_mv))] / 10.0  # 1／mm
    s = np.linspace(-DEMO_HALF_MM, DEMO_HALF_MM, 41)
    out = []
    for angle in DEMO_ANGLES:
        c = c60 * math.tan(math.radians(angle)) / math.tan(math.radians(60.0))
        t = fit_thickness(s, np.exp(-c * (s - s[0])), energies, weights, "iron")
        out.append(WedgeSpec(wedge_id=f"DEMO{int(angle)}", angle_deg=angle, material="iron", z_mm=DEMO_Z_MM, s_mm=s,
                             t_mm=t).to_doc())  # fmt: skip
    return out
