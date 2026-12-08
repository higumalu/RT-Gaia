"""Varian 動態楔形（Enhanced Dynamic Wedge，EDW）：計畫裡只寫楔形角與方向，機器照射時一片 Y jaw 從全開移到離固定
jaw 0.5 cm，劑量率跟著「分段治療表」（STT）變 —— 這裡把它展開成 jaw 移動的控制點，交給一般的 Monte Carlo 算。

## STT

所有楔形角都從一張跟能量有關的「黃金表」（GSTT，60°）來：θ 的表 ＝ w₆₀·SG(y) ＋ w₀·SG(0)，w₆₀ ＝ tan θ ／ tan 60°、
w₀ ＝ 1 − w₆₀（Varian 的實作；Petti & Siddon 1985 的 universal wedge）。GSTT 的數值廠商沒有公開；它幾乎就是一條指數
SG(s) ＝ e^{c·s}（s：jaw 沿移動方向到中心軸的距離）—— 楔形角的定義（10 cm 深的等劑量線斜 θ）要的正是指數的通量：
c ＝ μ_eff·tan 60°。

一個點 s 在 jaw 經過它之前都照得到，所以它收到的 MU ＝ jaw 到 s 時的累積 MU：
M(s) ＝ A·(w₀ ＋ w₆₀·e^{c·s})；jaw 在起點（全開）時先照 M(s₀)，然後一邊移一邊照到 M(s_end) ＝ 射束的 MU。
中心軸的「MU 分率」M(0)／M(s_end) 就是 EDW 因子的近似（Gibbons 1998 的 MU fraction approximation）。

## c 從哪來

`c` 用公開的實測 EDW 因子擬合（Njeh 2015，JACMP，CC BY 3.0：Varian 2300CD，6 與 20 MV、7 個楔形角 × 4 個射野，
10 cm 深、SSD 100；6 MV 60° 10 × 10 跟 11 個機構的發表值差 < 1%，GSTT 各機器相同）—— 只用 60° 的四個射野擬合，
其他角度是驗證（`public_beam_data/pub-njeh2015-edw.json`）。射束模型可以用 `edw_c_per_cm` 改（自家量測擬合）。
MU 分率忽略了中心軸收到的散射：EDW 因子的 Monte Carlo 驗證見測試。

物理楔形板（STANDARD、MOTORIZED）也在這裡讀：照射模型的楔形配件算（`wedge_filter`），不展開。
"""

from __future__ import annotations

import math
import re
from dataclasses import replace
from typing import Any

import numpy as np

from .delivery import Beam, ControlPoint

FINAL_GAP_MM = 5.0
"""移動的 jaw 停在離固定 jaw 這麼遠的地方。"""
STEP_MM = 2.5
"""展開的控制點間隔（jaw 移動）：指數在 2.5 mm 內線性內插，MU 的誤差 < 0.01%。"""
MAX_ANGLE_DEG = 60.0
MAX_TRAVEL_PAST_CAX_MM = 100.0
"""移動的 jaw 最多越過中心軸 10 cm（Varian 的限制）。"""

C_PER_CM = {6.0: 0.0910, 20.0: 0.0672}
"""公開實測 EDW 因子擬合出的 c（1/cm，等中心平面）；`fit_c` 重算（測試核對）。STANDARD 才有 EDW（FFF 沒有）。"""

ANGLES = (10.0, 15.0, 20.0, 25.0, 30.0, 45.0, 60.0)
"""Varian EDW 可以選的楔形角。"""
ORIENTATIONS = ("IN", "OUT")

_ID = re.compile(r"^\s*EDW\s*(\d+)\s*(IN|OUT)\s*$", re.IGNORECASE)


def parse_wedge(item: Any) -> tuple[dict[str, Any] | None, str | None]:
    """RTPLAN 的一個 `WedgeSequence` 項目 → `(楔形, 拒算原因)`。

    動態楔形（`WedgeType` DYNAMIC）：ID 要是 Varian 的 `EDW<角度>IN|OUT`（IN ＝ Y1 移動、OUT ＝ Y2 移動）→
    `{type: EDW, angle_deg, moving, wedge_id}`；認不出方向的拒算。物理楔形板（STANDARD、MOTORIZED）→
    `{type: PHYSICAL, wedge_id, angle_deg, orientation_deg, motorized}`（算的時候對射束模型的配件）。"""
    kind = str(getattr(item, "WedgeType", "") or "").strip().upper()
    wid = str(getattr(item, "WedgeID", "") or "").strip()
    try:
        angle = float(item.WedgeAngle)
    except (AttributeError, TypeError, ValueError):
        angle = float("nan")
    if kind in ("STANDARD", "MOTORIZED"):
        try:
            orientation = float(item.WedgeOrientation)
        except (AttributeError, TypeError, ValueError):
            return None, f"物理楔形板 {wid or '(沒有 ID)'}：缺 WedgeOrientation"
        if not (0.0 < angle <= 90.0):
            return None, f"物理楔形板 {wid or '(沒有 ID)'} 的角度 {angle:g}° 不合理"
        return {"type": "PHYSICAL", "wedge_id": wid.upper(), "angle_deg": angle,
                "orientation_deg": orientation % 360.0, "motorized": kind == "MOTORIZED"}, None  # fmt: skip
    if kind != "DYNAMIC":
        return None, f"楔形的種類 {kind or '(缺)'}：只認 DYNAMIC、STANDARD、MOTORIZED"
    m = _ID.match(wid)
    if not m:
        return None, f"動態楔形 {wid or '(沒有 ID)'}：認不出哪一片 jaw 在動（只認 Varian 的 EDW…IN／EDW…OUT）"
    if not (0.0 < angle <= MAX_ANGLE_DEG):
        return None, f"動態楔形的角度 {angle:g}°：要在 0–60°"
    return {"type": "EDW", "angle_deg": angle, "moving": "Y1" if m.group(2).upper() == "IN" else "Y2",
            "wedge_id": wid.upper()}, None  # fmt: skip


def make_wedge(angle_deg: float, orientation: str) -> dict[str, Any]:
    """計畫自己加的 EDW（逆向計畫的 3D 順形）：跟 `parse_wedge` 讀進來的同一個形狀。IN ＝ Y1 移動、OUT ＝ Y2 移動。"""
    o = orientation.upper()
    return {"type": "EDW", "angle_deg": float(angle_deg), "moving": "Y1" if o == "IN" else "Y2",
            "wedge_id": f"EDW{int(round(angle_deg))}{o}"}  # fmt: skip


def weight60(angle_deg: float) -> float:
    return math.tan(math.radians(angle_deg)) / math.tan(math.radians(60.0))


def coefficient(energy_mv: float, fluence_mode: str, model: dict[str, Any] | None = None) -> tuple[float | None, str]:
    """這個射束的 c（1/cm）與來源；沒有 → (None, 原因)。"""
    if model and model.get("edw_c_per_cm"):
        return float(model["edw_c_per_cm"]), "beam model"
    if str(fluence_mode).upper() != "STANDARD":
        return None, "FFF 沒有動態楔形"
    for e, c in C_PER_CM.items():
        if abs(e - float(energy_mv)) < 0.5:
            return c, "Njeh 2015 (CC BY 3.0), fitted to 60° EDW factors"
    return None, f"{energy_mv:g} MV 沒有動態楔形的資料（公開資料只有 6 與 20 MV；可在射束模型填 edw_c_per_cm）"


def mu_fraction(angle_deg: float, s_start_mm: float, s_end_mm: float, c_per_cm: float, s_mm: float = 0.0) -> float:
    """點 s 收到的 MU ÷ 射束的 MU（MU 分率）；s 在起點之前（jaw 一開始就擋住）→ 0。"""
    if s_mm < s_start_mm:
        return 0.0
    w60 = weight60(angle_deg)
    w0 = 1.0 - w60
    c = c_per_cm / 10.0
    return (w0 + w60 * math.exp(c * min(s_mm, s_end_mm))) / (w0 + w60 * math.exp(c * s_end_mm))


def expand(beam: Beam, c_per_cm: float) -> tuple[Beam | None, str | None]:
    """把 EDW 射束展開成 jaw 移動的控制點；射束本身要是靜態的（jaw、MLC、機架都不動）。"""
    w = beam.wedge
    if not w:
        return beam, None
    cps = beam.control_points
    first = cps[0]
    static = all(
        c.jaw_x == first.jaw_x and c.jaw_y == first.jaw_y and c.mlc_a == first.mlc_a and c.mlc_b == first.mlc_b
        and abs(c.gantry_deg - first.gantry_deg) < 1e-6
        for c in cps
    )  # fmt: skip
    if not static:
        return None, "動態楔形的射束裡 jaw、MLC 或機架有動：不知道怎麼疊"
    y1, y2 = first.jaw_y
    if w["moving"] == "Y1":  # Y1 從 −y 往 +y 移，停在 y2 − 0.5 cm；s ＝ y
        s0, s1 = y1, y2 - FINAL_GAP_MM
    else:  # Y2 從 +y 往 −y 移，停在 y1 ＋ 0.5 cm；s ＝ −y
        s0, s1 = -y2, -y1 - FINAL_GAP_MM
    if s1 <= s0:
        return None, f"射野 Y 方向太窄（{y2 - y1:g} mm）：動態楔形要比 {FINAL_GAP_MM:g} mm 寬"
    if s1 > MAX_TRAVEL_PAST_CAX_MM:
        return None, "動態楔形的 jaw 要越過中心軸超過 10 cm：機器做不到"
    n = max(1, int(np.ceil((s1 - s0) / STEP_MM)))
    stops = np.linspace(s0, s1, n + 1)
    frac = [mu_fraction(w["angle_deg"], s0, s1, c_per_cm, float(s)) for s in stops]

    def at(s: float, cum: float) -> ControlPoint:
        jaw_y = (s, y2) if w["moving"] == "Y1" else (y1, -s)
        return replace(first, cumulative_mu=cum * beam.mu, jaw_y=(float(jaw_y[0]), float(jaw_y[1])))

    out = [at(float(stops[0]), 0.0)]  # jaw 全開、還沒照
    out += [at(float(s), f) for s, f in zip(stops, frac, strict=True)]  # 先照開野那一份，再一邊移一邊照
    out[-1] = replace(out[-1], cumulative_mu=beam.mu)
    return replace(beam, control_points=out), None


def fit_c(field_cm: list[float], factors: list[float]) -> float:
    """60° 的 EDW 因子（對稱方形射野）→ c（1/cm）：ln(因子) ＝ −c·(半寬 − 0.5 cm)，最小平方過原點。"""
    x = np.array([f / 2.0 - FINAL_GAP_MM / 10.0 for f in field_cm])
    y = -np.log(np.asarray(factors, dtype=np.float64))
    return float((x @ y) / (x @ x))


def expand_delivery(delivery: Any, model: dict[str, Any]) -> tuple[Any, list[dict[str, Any]], list[str]]:
    """整份計畫的動態楔形展開、物理楔形板對射束模型的配件：回 (展開後的 Delivery, 每個楔形的說明, 拒算原因)。"""
    from . import wedge_filter

    beams, notes, problems = [], [], []
    for b in delivery.beams:
        if not b.wedge:
            beams.append(b)
            continue
        if b.wedge.get("type") == "PHYSICAL":
            spec, why = wedge_filter.match(model, b.wedge)
            if spec is None:
                problems.append(f"{b.name}：{why}")
                continue
            beams.append(b)
            notes.append({"beam": b.name, **b.wedge, "model_wedge_id": spec.wedge_id, "material": spec.material,
                          "wedge_in_control_points": sum(1 for c in b.control_points if c.wedge_in is not False)})
            continue
        c, source = coefficient(b.energy_mv, b.fluence_mode, model)
        if c is None:
            problems.append(f"{b.name}：{source}")
            continue
        out, why = expand(b, c)
        if out is None:
            problems.append(f"{b.name}：{why}")
            continue
        beams.append(out)
        notes.append({"beam": b.name, **b.wedge, "c_per_cm": c, "source": source,
                      "control_points": len(out.control_points)})  # fmt: skip
    return replace(delivery, beams=beams), notes, problems
