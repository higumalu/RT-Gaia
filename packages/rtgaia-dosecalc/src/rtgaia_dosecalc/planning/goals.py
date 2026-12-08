"""條件與目標：使用者設定 target 的目標劑量與 OAR 的耐受劑量，最佳化照著遵守。

## 一條條件（`Goal`）

* `structure`：結構名稱；`structure_id`：對到病例裡的哪一個結構（模板套用時帶出，使用者可改）。
* `metric`：指標，見 `METRICS`。參數放 `params`（例如 Dx% 的 `volume`、Vx 的 `dose_gy`、gEUD 的 `a`）。
* `op` ＋ `value` ＋ `unit`：例如 `<=` 45 `Gy`、`>=` 95 `%`（Vx 的體積百分比）。模板裡的劑量可以寫 `%Rx`（處方的
  百分比），套用到某個 target 的處方時換成 Gy（`resolve`）。
* `role`：`constraint`（硬限制：最佳化一定要滿足；做不到就報告是哪幾條衝突、差多少，不偷偷放寬）或 `objective`
  （目標：滿足所有硬限制之後盡量做好）。目標有 `priority`（1 最高）與 `weight`。

## 指標的定義（跟 DVH 的統計一致：`rtgaia_core.dvh`）

* `max`：近似最大值 D_{near_max_cc}（預設 0.03 cc；0 ＝ 體素最大值）；`min`：近似最小值（同樣以 cc 計）。
* `mean`：平均劑量。
* `dose_at_volume`：D_v —— 至少 v（% 或 cc）的體積收到的劑量。D95 ＝ 劑量分佈的第 5 百分位。
* `volume_at_dose`：V_d —— 收到 ≥ d Gy 的體積（% 或 cc）。
* `geud`：(mean(dᵃ))^(1/a)；a 大（OAR 串聯）接近最大值、a ＝ 1 是平均、a 負（target）偏向冷點。
* `hi`：均勻度指數 (D2 − D98)／D50（ICRU 83）。
* `ci`：Paddick 適形指數 TV_PIV²／(TV × PIV)；PIV 是整個劑量網格裡 ≥ 參考劑量（`params.dose_gy`）的體積。

劑量網格沒有完全蓋住結構（部分覆蓋）時，除了最大值以外的指標都算不出來（`unknown`），跟 DVH 一樣不當成 0 Gy。
"""

from __future__ import annotations

import math
import re
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

ROLES = ("constraint", "objective")
OPS = ("<=", ">=")
NEAR_CC = 0.03
"""近似最大值／最小值的體積（cc），ICRU 83 建議用小體積代替單一體素的最大值。"""

METRICS: dict[str, dict[str, Any]] = {
    "max": {"units": ("Gy", "%Rx"), "params": {"near_max_cc": NEAR_CC}},
    "min": {"units": ("Gy", "%Rx"), "params": {"near_min_cc": NEAR_CC}},
    "mean": {"units": ("Gy", "%Rx"), "params": {}},
    "dose_at_volume": {"units": ("Gy", "%Rx"), "params": {"volume": 95.0, "volume_unit": "%"}},
    "volume_at_dose": {"units": ("%", "cc"), "params": {"dose_gy": 20.0}},
    "geud": {"units": ("Gy", "%Rx"), "params": {"a": 1.0}},
    "hi": {"units": ("",), "params": {}},
    "ci": {"units": ("",), "params": {"dose_gy": 0.0}},
}
DOSE_METRICS = frozenset({"max", "min", "mean", "dose_at_volume", "geud"})
TOLERANCE_GY = 0.005
"""判定達成時容許的捨入誤差（Gy）：顯示到 0.01 Gy，0.005 以內的差當成達成。"""
TOLERANCE_REL = 1e-4


@dataclass
class Goal:
    structure: str
    metric: str
    op: str
    value: float
    unit: str = "Gy"
    role: str = "objective"
    priority: int = 2
    weight: float = 1.0
    params: dict[str, Any] = field(default_factory=dict)
    structure_id: str = ""
    goal_id: str = ""
    source: str = ""
    """這條的出處（模板與文獻），使用者自己加的是空的。"""
    note: str = ""

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)

    def label(self) -> str:
        """「Dmax(0.03cc) ≤ 45 Gy」這類簡短的文字（報告、說明用；介面自己組多語言的版本）。"""
        p = self.params
        if self.metric == "max":
            cc = float(p.get("near_max_cc", NEAR_CC))
            name = f"D{cc:g}cc" if cc > 0 else "Dmax"
        elif self.metric == "min":
            cc = float(p.get("near_min_cc", NEAR_CC))
            name = f"Dmin({cc:g}cc)" if cc > 0 else "Dmin"
        elif self.metric == "mean":
            name = "Dmean"
        elif self.metric == "dose_at_volume":
            name = f"D{float(p.get('volume', 95)):g}{'cc' if p.get('volume_unit') == 'cc' else '%'}"
        elif self.metric == "volume_at_dose":
            name = f"V{float(p.get('dose_gy', 0)):g}Gy"
        elif self.metric == "geud":
            name = f"gEUD(a={float(p.get('a', 1)):g})"
        else:
            name = self.metric.upper()
        unit = f" {self.unit}" if self.unit else ""
        return f"{self.structure} {name} {'≤' if self.op == '<=' else '≥'} {self.value:g}{unit}"


def new_goal_id() -> str:
    return uuid.uuid4().hex[:12]


def check_goal(d: Any) -> tuple[Goal | None, list[str]]:
    """前端送來的一條 → `Goal`；不合格的列出全部原因。"""
    problems: list[str] = []
    if not isinstance(d, dict):
        return None, ["條件的格式不對"]
    metric = str(d.get("metric") or "")
    spec = METRICS.get(metric)
    if spec is None:
        return None, [f"不認得的指標 {metric or '(缺)'}"]
    op = str(d.get("op") or "")
    if op not in OPS:
        problems.append(f"比較要是 ≤ 或 ≥（{op}）")
    role = str(d.get("role") or "objective")
    if role not in ROLES:
        problems.append(f"角色要是硬限制或目標（{role}）")
    unit = str(d.get("unit") if d.get("unit") is not None else spec["units"][0])
    if unit not in spec["units"]:
        problems.append(f"{metric} 的單位要是 {' / '.join(u or '-' for u in spec['units'])}（{unit}）")
    try:
        value = float(d.get("value"))
        if not math.isfinite(value):
            raise ValueError
    except (TypeError, ValueError):
        problems.append("數值不對")
        value = 0.0
    params = {**spec["params"], **(d.get("params") or {})}
    for k, v in list(params.items()):
        if k == "volume_unit":
            if v not in ("%", "cc"):
                problems.append(f"體積的單位要是 % 或 cc（{v}）")
            continue
        try:
            params[k] = float(v)
            if not math.isfinite(params[k]):
                raise ValueError
        except (TypeError, ValueError):
            problems.append(f"參數 {k} 不對")
    if metric == "dose_at_volume" and params.get("volume_unit", "%") == "%" and not 0 <= params["volume"] <= 100:
        problems.append("體積百分比要在 0–100")
    if metric == "volume_at_dose" and unit == "%" and not 0 <= value <= 100:
        problems.append("體積百分比要在 0–100")
    if metric == "geud" and params.get("a") == 0:
        problems.append("gEUD 的 a 不能是 0")
    if metric in DOSE_METRICS and unit == "Gy" and value < 0:
        problems.append("劑量不能是負的")
    structure = str(d.get("structure") or "").strip()
    if not structure:
        problems.append("缺結構名稱")
    try:
        priority = int(d.get("priority") or 2)
        weight = float(d.get("weight") if d.get("weight") is not None else 1.0)
    except (TypeError, ValueError):
        problems.append("優先序或權重不對")
        priority, weight = 2, 1.0
    if not 1 <= priority <= 5:
        problems.append("優先序要在 1–5")
    if not weight > 0 or not math.isfinite(weight):
        problems.append("權重要大於 0")
    if problems:
        return None, problems
    return (
        Goal(
            structure=structure,
            metric=metric,
            op=op,
            value=value,
            unit=unit,
            role=role,
            priority=priority,
            weight=weight,
            params=params,
            structure_id=str(d.get("structure_id") or ""),
            goal_id=str(d.get("goal_id") or "") or new_goal_id(),
            source=str(d.get("source") or ""),
            note=str(d.get("note") or ""),
        ),
        [],
    )


def resolve(goal: Goal, rx_gy: float | None) -> Goal:
    """`%Rx` → Gy（套用到某個處方）；`ci` 的參考劑量沒給 → 處方。沒有處方又要換算 → `ValueError`。"""
    g = Goal(**{**asdict(goal), "params": dict(goal.params)})
    if g.unit == "%Rx":
        if not rx_gy:
            raise ValueError(f"{goal.structure}：用處方的百分比，但沒有處方劑量")
        g.value = round(g.value / 100.0 * rx_gy, 4)
        g.unit = "Gy"
    if g.metric == "ci" and not g.params.get("dose_gy"):
        if not rx_gy:
            raise ValueError(f"{goal.structure}：適形指數需要參考劑量")
        g.params["dose_gy"] = rx_gy
    return g


def resolve_rx(goals: list[Goal], prescription: list[dict[str, Any]]) -> tuple[list[Goal], list[str]]:
    """一組條件裡的 `%Rx` 全部換成 Gy：有處方的 target 用自己的處方，其他（OAR、身體）用最高的處方（跟模板一樣）。
    最佳化與評估只認 Gy —— 沒換的 `%Rx` 會被當成 Gy（100 %Rx 變成 100 Gy）。沒有處方又用了 `%Rx` → 列在第二個回傳值。"""
    own = {str(p["structure_id"]): float(p["dose_gy"])
           for p in prescription if p.get("structure_id") and p.get("dose_gy")}  # fmt: skip
    top = max(own.values(), default=None)
    out: list[Goal] = []
    problems: list[str] = []
    for g in goals:
        try:
            out.append(resolve(g, own.get(g.structure_id, top)) if g.unit == "%Rx" else g)
        except ValueError as exc:
            problems.append(str(exc))
    return out, problems


# ── 指標 ──────────────────────────────────────────────────────────────────────


def dose_at_volume_cc(doses: np.ndarray, voxel_cc: float, cc: float) -> float:
    """至少 `cc` 的體積收到的劑量（劑量由高往低累積體積，到 cc 為止的那個體素的劑量）。"""
    if doses.size == 0:
        return float("nan")
    d = np.sort(doses)[::-1]
    n = int(math.ceil(cc / voxel_cc - 1e-9)) if voxel_cc > 0 else 1
    return float(d[min(max(n, 1), d.size) - 1])


def near_min_cc(doses: np.ndarray, voxel_cc: float, cc: float) -> float:
    if doses.size == 0:
        return float("nan")
    d = np.sort(doses)
    n = int(math.ceil(cc / voxel_cc - 1e-9)) if voxel_cc > 0 else 1
    return float(d[min(max(n, 1), d.size) - 1])


def geud(doses: np.ndarray, a: float) -> float:
    if doses.size == 0:
        return float("nan")
    d = np.clip(doses.astype(np.float64), 1e-6, None)
    if a > 0:
        m = float(d.max())
        return float(m * np.mean((d / m) ** a) ** (1.0 / a))
    return float(np.mean(d**a) ** (1.0 / a))


def metric_value(
    goal: Goal, doses: np.ndarray, voxel_cc: float, dose_volume_cc: Callable[[float], float] | None = None
) -> float:
    """這條指標在這組體素劑量上的值（單位跟 `goal.unit` 一致；`%Rx` 要先 `resolve`）。"""
    p = goal.params
    d = np.asarray(doses, dtype=np.float64)
    d = d[np.isfinite(d)]  # 空氣（NaN）不算：跟檢視器的 DVH 一樣
    if d.size == 0:
        return float("nan")
    m = goal.metric
    if m == "max":
        cc = float(p.get("near_max_cc", NEAR_CC))
        return float(d.max()) if cc <= 0 else dose_at_volume_cc(d, voxel_cc, cc)
    if m == "min":
        cc = float(p.get("near_min_cc", NEAR_CC))
        return float(d.min()) if cc <= 0 else near_min_cc(d, voxel_cc, cc)
    if m == "mean":
        return float(d.mean())
    if m == "dose_at_volume":
        v = float(p.get("volume", 95.0))
        if p.get("volume_unit") == "cc":
            return dose_at_volume_cc(d, voxel_cc, v)
        return float(np.percentile(d, 100.0 - v))
    if m == "volume_at_dose":
        frac = float((d >= float(p.get("dose_gy", 0.0))).mean())
        return frac * 100.0 if goal.unit == "%" else frac * d.size * voxel_cc
    if m == "geud":
        return geud(d, float(p.get("a", 1.0)))
    if m == "hi":
        d50 = float(np.percentile(d, 50))
        return (float(np.percentile(d, 98)) - float(np.percentile(d, 2))) / d50 if d50 > 0 else float("nan")
    if m == "ci":
        ref = float(p.get("dose_gy") or 0.0)
        if ref <= 0 or dose_volume_cc is None:
            return float("nan")
        tv = d.size * voxel_cc
        tv_piv = float((d >= ref).sum()) * voxel_cc
        piv = dose_volume_cc(ref)
        return tv_piv * tv_piv / (tv * piv) if tv > 0 and piv > 0 else 0.0
    raise ValueError(f"不認得的指標 {m}")


def judge(goal: Goal, value: float) -> dict[str, Any]:
    """`{value, status, margin}`：margin 正 ＝ 達成且還有餘裕（≤ 的是 目標 − 值、≥ 的是 值 − 目標）。"""
    if value is None or not math.isfinite(value):
        return {"value": None, "status": "unknown", "margin": None}
    margin = (goal.value - value) if goal.op == "<=" else (value - goal.value)
    tol = (TOLERANCE_GY if goal.unit == "Gy" else 0.0) + TOLERANCE_REL * abs(goal.value)
    return {"value": float(value), "status": "pass" if margin >= -tol else "fail", "margin": float(margin)}


@dataclass
class StructureDoses:
    """一個結構裡每個體素的劑量（Gy）＋ 體素體積；`partial` ＝ 劑量網格沒有完全蓋住。"""

    doses: np.ndarray
    voxel_cc: float
    partial: bool = False
    near_max: Callable[[float, float], float] | None = None
    """抽樣過的大結構（身體）：`(cc, 點上的值)` → 用計算網格每個體素的子取樣點算的近似最大值（點太稀，熱點會落在
    點之間）；最大劑量取兩者較大的。"""
    inner: tuple[str, ...] = ()
    """抽樣過的大結構裡面的其他結構：檢視器的點包含它們的點，最大劑量不會比它們低（不然器官比身體還熱）。"""


def evaluate(
    goals: list[Goal],
    structures: dict[str, StructureDoses],
    dose_volume_cc: Callable[[float], float] | None = None,
) -> list[dict[str, Any]]:
    """每條條件的值與達成狀態。`structures` 用 structure_id 當鍵；找不到結構 → `unknown` 並說明。"""
    out = []
    for g in goals:
        sd = structures.get(g.structure_id)
        if sd is None:
            out.append({"goal_id": g.goal_id, "value": None, "status": "unknown", "margin": None,
                        "reason": "沒有對到結構"})  # fmt: skip
            continue
        if sd.partial and not (g.metric == "max" and g.op == ">="):
            # 劑量網格外的劑量不知道：最大值只能說「至少這麼多」→ 只有 Dmax ≥ … 判得出來
            out.append({"goal_id": g.goal_id, "value": None, "status": "unknown", "margin": None,
                        "reason": "劑量網格沒有完全蓋住這個結構"})  # fmt: skip
            continue
        value = metric_value(g, sd.doses, sd.voxel_cc, dose_volume_cc)
        if g.metric == "max" and sd.near_max is not None and math.isfinite(value):
            value = max(value, sd.near_max(float(g.params.get("near_max_cc", NEAR_CC)), value))
            for sid in sd.inner:
                o = structures.get(sid)
                if o is not None and not o.partial and o.doses.size:
                    value = max(value, metric_value(g, o.doses, o.voxel_cc))
        res = judge(g, value)
        out.append({"goal_id": g.goal_id, **res, "reason": None})
    return out


NOISE_SIGMAS = 2.0
"""Monte Carlo 的劑量：沒達成但差距在 2σ（統計不確定度）以內 → `noise_limited`（還不能說做不到，也不算達成）。"""


def noise_sigma(goal: Goal, value: float | None, doses: np.ndarray, rel_sigma: np.ndarray) -> float | None:
    """指標值的統計不確定度（Gy，1σ）的估計：劑量類指標 ＝ 值 × 劑量接近這個值（±2%）的體素的相對不確定度中位數；
    平均 ＝ √Σσ²／N。體積類、HI、CI 不估（None）。"""
    if value is None or not math.isfinite(value) or doses.size == 0:
        return None
    u = np.where(np.isfinite(rel_sigma), rel_sigma, np.nan)
    if goal.metric == "mean":
        s = u * doses
        return float(np.sqrt(np.nansum(s * s)) / doses.size)
    if goal.metric not in ("max", "min", "dose_at_volume", "geud") or goal.unit != "Gy":
        return None
    near = np.abs(doses - value) <= 0.02 * max(abs(value), 1e-6)
    pick = u[near] if near.any() else u
    med = float(np.nanmedian(pick)) if np.isfinite(pick).any() else None
    return med * abs(value) if med is not None else None


def annotate_noise(results: list[dict[str, Any]], goals: list[Goal], sigma: dict[str, float | None]) -> None:
    """就地加 `sigma_gy`、`noise_limited`（沒達成、但 |餘裕| ≤ 2σ）。"""
    for r in results:
        s = sigma.get(r["goal_id"])
        r["sigma_gy"] = s
        r["noise_limited"] = bool(
            r["status"] == "fail" and s is not None and r["margin"] is not None and -r["margin"] <= NOISE_SIGMAS * s
        )


def summary(results: list[dict[str, Any]], goals: list[Goal]) -> dict[str, int]:
    """硬限制與目標各有幾條達成、沒達成、不知道。"""
    by_id = {g.goal_id: g for g in goals}
    out = {f"{r}_{s}": 0 for r in ROLES for s in ("pass", "fail", "unknown")}
    for res in results:
        g = by_id.get(res["goal_id"])
        if g is not None:
            out[f"{g.role}_{res['status']}"] += 1
    return out


_DOSE_IN_NAME = re.compile(r"(?<![\d.])(\d{2,5}(?:[.,]\d+)?)\s*(c?gy)?", re.IGNORECASE)


def dose_from_name(name: str) -> float | None:
    """結構名稱裡的劑量（Gy）：PTV70、PTV_7000（cGy）、PTV_59.4、PTV_50.4Gy、PTV_5400cGy；看不出來 → None。
    後面接 % 的不是劑量（「PTV 20 Gy 80%」的 80% 是處方等劑量線）；有寫單位（Gy、cGy）的優先。"""
    explicit: list[float] = []
    bare: list[float] = []
    for m in _DOSE_IN_NAME.finditer(name):
        if name[m.end() :].lstrip().startswith("%"):
            continue
        raw = m.group(1).replace(",", ".")
        try:
            v = float(raw)
        except ValueError:
            continue
        unit = (m.group(2) or "").lower()
        if unit == "cgy" or (unit != "gy" and v >= 200):
            v /= 100.0
        if 1.0 <= v <= 150.0:
            (explicit if unit else bare).append(v)
    vals = explicit or bare
    return max(vals) if vals else None
