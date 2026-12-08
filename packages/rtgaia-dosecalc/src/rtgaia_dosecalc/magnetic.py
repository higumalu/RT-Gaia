"""MR-Linac（研究用）：均勻靜磁場 —— 光子劑量計算時二次電子受 Lorentz 力（GPU Monte Carlo 的 `transport.cu`）。

## 座標

磁場固定在機房（磁鐵不跟機架轉）：方向用 IEC fixed 座標（+X 從床尾看向機架時往右、+Y 往機架、+Z 往上）。病人裡的
方向 ＝ `PATIENT_TO_LPS[擺位] · R_z(−床角) · B`（跟 `delivery.bld_to_lps` 同一套；MR-Linac 的床角都是 0）。

## 預設

* `unity`：Elekta Unity，1.5 T，沿 IEC −Y（孔洞軸；HFS 時從頭往腳）。射束永遠垂直於磁場。
* `mridian`：ViewRay MRIdian，0.35 T，沿孔洞軸（IEC ±Y）。**正負號是假設的**（廠商文件沒有公開）—— 0.35 T 的側向
  偏移小，但不對稱的方向會反過來；需要時用 `direction_iec` 自己指定。

射束模型：公開資料沒有 MR-Linac 的射束資料（Unity 7 MV FFF、MRIdian 6 MV FFF 都沒有 CC BY 的量測）→ 用示範的 FFF
模型（標成示範）。MR-Linac 的機頭、低溫恆溫器（cryostat）的衰減與散射都沒有模擬。

## 物理與驗證（數字見使用說明「MR-Linac (research)」）

帶電粒子每一步沿螺旋前進（方向繞 B 轉 κ·L，κ ＝ 0.2998·B／p）；每一步繞 B 最多轉 `transport.FIELD_MAX_ANGLE_RAD`。
Fano 測試（均勻每單位質量、等向的電子射源；Bouchard & Bielajew 2015 指出有磁場時射源要等向）、迴旋半徑、水–空氣–水
的電子回流效應（ERE）與側向偏移對 OpenTOPAS（Geant4 DipoleMagnet）都在 `test_gpumc_magnetic.py`。
CCCS 的核是在沒有磁場的水裡算的 → 有磁場時不能用；OpenTOPAS 的病人計算還沒接磁場 → 只有 GPU 引擎。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from .delivery import PATIENT_TO_LPS, _rot_z

MAX_STRENGTH_T = 3.0
"""接受的最大磁場（T）：臨床 MR-Linac 0.35–1.5 T；研究用到 3 T（Fano 測試驗過）。"""

PRESETS: dict[str, dict[str, Any]] = {
    "unity": {"name": "Elekta Unity 1.5 T", "strength_t": 1.5, "direction_iec": (0.0, -1.0, 0.0)},
    "mridian": {"name": "ViewRay MRIdian 0.35 T", "strength_t": 0.35, "direction_iec": (0.0, -1.0, 0.0),
                "assumed_sign": True},
}  # fmt: skip

AXES = {"+X": (1.0, 0.0, 0.0), "-X": (-1.0, 0.0, 0.0), "+Y": (0.0, 1.0, 0.0), "-Y": (0.0, -1.0, 0.0),
        "+Z": (0.0, 0.0, 1.0), "-Z": (0.0, 0.0, -1.0)}  # fmt: skip


@dataclass(frozen=True)
class MagneticField:
    strength_t: float
    direction_iec: tuple[float, float, float]
    """單位向量（IEC fixed）。"""
    preset: str | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"strength_t": self.strength_t, "direction_iec": list(self.direction_iec)}
        if self.preset:
            out["preset"] = self.preset
            out["name"] = PRESETS[self.preset]["name"]
            if PRESETS[self.preset].get("assumed_sign"):
                out["assumed_sign"] = True
        return out

    @staticmethod
    def from_wire(doc: dict[str, Any]) -> MagneticField:
        f, problems = parse(doc)
        if f is None:
            raise ValueError("；".join(problems))
        return f

    def lps_vector(self, couch_deg: float, patient_position: str) -> np.ndarray:
        """病人 LPS 裡的磁場向量（T）。"""
        if patient_position not in PATIENT_TO_LPS:
            raise ValueError(f"不支援的病人擺位 {patient_position}")
        d = PATIENT_TO_LPS[patient_position] @ _rot_z(-couch_deg) @ np.asarray(self.direction_iec, dtype=np.float64)
        return self.strength_t * d


def parse(doc: Any) -> tuple[MagneticField | None, list[str]]:
    """`{preset?, strength_t?, direction_iec?}` → 磁場；`direction_iec` 可以是 "+Y" 這類軸名或三個數字。
    給了 preset 又給強度或方向 → 以給的為準（例如換正負號）。不合法 → (None, 問題清單)。"""
    if not isinstance(doc, dict):
        return None, ["magnetic_field 要是物件：{preset, strength_t, direction_iec}"]
    names, axes = "/".join(PRESETS), "/".join(AXES)
    preset = doc.get("preset")
    base: dict[str, Any] = {}
    if preset is not None:
        if preset not in PRESETS:
            return None, [f"magnetic_field.preset 要是 {names}"]
        base = PRESETS[preset]
    strength = doc.get("strength_t", base.get("strength_t"))
    if isinstance(strength, bool) or not isinstance(strength, int | float) or not math.isfinite(float(strength)):
        return None, ["magnetic_field.strength_t 要是數字（T）"]
    if not 0 < float(strength) <= MAX_STRENGTH_T:
        return None, [f"磁場強度要在 0–{MAX_STRENGTH_T:g} T 之間（不含 0）"]
    direction = doc.get("direction_iec", base.get("direction_iec"))
    if isinstance(direction, str):
        if direction.upper() not in AXES:
            return None, [f"magnetic_field.direction_iec 要是 {axes} 或三個數字"]
        vec = np.asarray(AXES[direction.upper()])
    elif isinstance(direction, list | tuple) and len(direction) == 3 and all(
        isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(float(v)) for v in direction
    ):
        vec = np.asarray(direction, dtype=np.float64)
    else:
        return None, [f"magnetic_field.direction_iec 要是 {axes} 或三個數字"]
    n = float(np.linalg.norm(vec))
    if n < 1e-9:
        return None, ["磁場方向不能是零向量"]
    unit = tuple(float(v) for v in vec / n)
    # 換了強度或方向就不再是那個預設（記錄照實際用的）
    same = preset is not None and abs(float(strength) - base["strength_t"]) < 1e-9 and np.allclose(
        unit, base["direction_iec"]
    )
    return MagneticField(float(strength), unit, preset if same else None), []  # type: ignore[arg-type]


def from_options(options: dict[str, Any]) -> MagneticField | None:
    """計算選項裡的 `magnetic_field`（wire）→ 磁場；沒有 → None。"""
    doc = options.get("magnetic_field")
    return MagneticField.from_wire(doc) if doc else None


def describe(wire: dict[str, Any]) -> str:
    """「1.5 T 沿 IEC −Y（Elekta Unity 1.5 T）」：結果標籤與說明用。"""
    d = np.asarray(wire["direction_iec"], dtype=float)
    axis = next((k for k, v in AXES.items() if np.allclose(d, v)), None)
    where = f"IEC {axis}" if axis else "IEC (" + ", ".join(f"{v:.2f}" for v in d) + ")"
    name = f" ({wire['name']})" if wire.get("name") else ""
    return f"{float(wire['strength_t']):g} T along {where}{name}"


NOTE = ("MR-Linac (research): photon dose in a static magnetic field (Lorentz force on secondary electrons, GPU Monte "
        "Carlo). The beam model is a demo FFF model, not a measured MR-Linac beam; the cryostat and MR-Linac head are "
        "not modelled.")  # fmt: skip
NOTE_SIGN = "The field direction sign of this preset is assumed (not published); check it for your machine."
