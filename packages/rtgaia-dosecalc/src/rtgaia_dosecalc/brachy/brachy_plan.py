"""近接治療的 RT Plan（PS3.3 C.8.8.15 RT Brachy Application Setups）→ `BrachyDelivery`：射源、通道、停留點與時間。

## 讀什麼

* `BrachyTreatmentType`（HDR／MDR／PDR／LDR；MANUAL 拒算）、`BrachyTreatmentTechnique`（PERMANENT ＝ 永久植入）。
* `SourceSequence`：同位素、型號、`ReferenceAirKermaRate`（µGy h⁻¹ at 1 m，數值上 ＝ U）、強度的參考日期時間、半衰期。
* `ApplicationSetupSequence` → `ChannelSequence`：`ChannelTotalTime`（秒）、`FinalCumulativeTimeWeight`、
  `BrachyControlPointSequence`（`CumulativeTimeWeight`、`ControlPoint3DPosition`、`ControlPointRelativePosition`）、
  施源器、傳輸管、步進、PDR 的脈衝數。

## 停留時間

控制點兩兩一段：累積時間權重的差 ÷ `FinalCumulativeTimeWeight` × `ChannelTotalTime`。兩點同一個位置 ＝ 停留
（HDR 的標準寫法：每個停留位置一對控制點）；位置不同而權重有增加 ＝ 射源邊移動邊照射，照 ≤ 1 mm 一步拆成停留點、
時間平均分。PDR：`ChannelTotalTime` 當作一個脈衝，× `NumberOfPulses`（記在 `conventions`）。

## 射源方向

停留點的軸 ＝ 通道路徑在那一點的切線（前後不同位置的控制點）；指向 `ControlPointRelativePosition` 變大的方向
（Varian／Elekta 的相對位置從接頭端量，大的那邊是尖端 —— 記在 `conventions`）；沒有相對位置就指向第一個控制點。
只有一個位置的通道（種子）沒有方向 → 引擎用 1D。

## 擋下的（列原因）

不是 PATIENT 幾何（施源器座標）、MANUAL、射源強度不是空氣比釋動能率（β 射源的 DOSE_RATE_WATER）、沒有射源強度、
控制點只有相對位置（要施源器幾何才能定位）、通道參照不存在的射源、權重遞減、FinalCumulativeTimeWeight ≤ 0。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from .isotopes import ISOTOPES, normalize_name

NOT_BRACHY_PLAN = "不是近接治療計畫"
SUPPORTED_TYPES = ("HDR", "MDR", "PDR", "LDR")
SAME_POSITION_MM = 0.01
MOVING_STEP_MM = 1.0


def _f(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _s(v: Any) -> str:
    return str(v).strip() if v is not None else ""


def _i(v: Any) -> int | None:
    try:
        return None if v is None or v == "" else int(v)
    except (TypeError, ValueError):
        return None


def _datetime(date: Any, time: Any) -> str | None:
    """DICOM DA ＋ TM → ISO 8601（沒有日期回 None；時間缺當 00:00）。"""
    d = _s(date)
    if len(d) != 8 or not d.isdigit():
        return None
    t = _s(time).split(".")[0].ljust(6, "0")[:6]
    if not t.isdigit():
        t = "000000"
    try:
        return datetime(int(d[:4]), int(d[4:6]), int(d[6:8]), int(t[:2]), int(t[2:4]), int(t[4:6])).isoformat()
    except ValueError:
        return None


@dataclass
class BrachySourceInfo:
    number: int
    isotope: str
    model_id: str = ""
    manufacturer: str = ""
    description: str = ""
    source_type: str = ""
    active_length_mm: float | None = None
    active_diameter_mm: float | None = None
    air_kerma_rate: float = 0.0
    """參考空氣比釋動能率（µGy h⁻¹ at 1 m ＝ U）—— 在 `reference_datetime` 那時候。"""
    reference_datetime: str | None = None
    half_life_days: float | None = None


@dataclass
class Dwell:
    position_mm: list[float]
    time_s: float
    """一個分次的照射時間（PDR 已乘脈衝數）。"""
    axis: list[float] | None = None
    """射源軸（單位向量，指向尖端）；None ＝ 方向不明。"""


@dataclass
class Channel:
    number: int
    setup_number: int
    source_number: int
    total_time_s: float
    movement: str = ""
    pulses: int | None = None
    pulse_interval_s: float | None = None
    applicator: str = ""
    applicator_type: str = ""
    step_mm: float | None = None
    transfer_tube_mm: float | None = None
    length_mm: float | None = None
    dwells: list[Dwell] = field(default_factory=list)
    path_mm: list[list[float]] = field(default_factory=list)
    """控制點的位置（依序，去掉連續重複）—— 畫通道用。"""


@dataclass
class BrachyDelivery:
    plan_label: str
    plan_sop_uid: str
    treatment_type: str
    technique: str
    fractions: int
    sources: list[BrachySourceInfo]
    channels: list[Channel]
    setups: list[dict[str, Any]] = field(default_factory=list)
    plan_datetime: str | None = None
    conventions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def permanent(self) -> bool:
        return self.technique == "PERMANENT"

    @property
    def dwell_count(self) -> int:
        return sum(len(c.dwells) for c in self.channels)

    @property
    def total_time_s(self) -> float:
        return float(sum(d.time_s for c in self.channels for d in c.dwells))

    def source(self, number: int) -> BrachySourceInfo:
        return next(s for s in self.sources if s.number == number)

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_wire(cls, d: dict[str, Any]) -> BrachyDelivery:
        return cls(
            plan_label=d.get("plan_label", ""), plan_sop_uid=d.get("plan_sop_uid", ""),
            treatment_type=d["treatment_type"], technique=d.get("technique", ""), fractions=int(d["fractions"]),
            sources=[BrachySourceInfo(**s) for s in d["sources"]],
            channels=[Channel(**{**c, "dwells": [Dwell(**w) for w in c["dwells"]]}) for c in d["channels"]],
            setups=list(d.get("setups") or []), plan_datetime=d.get("plan_datetime"),
            conventions=list(d.get("conventions") or []), warnings=list(d.get("warnings") or []),
        )  # fmt: skip


def is_brachy(ds: Any) -> bool:
    return bool(ds.get("ApplicationSetupSequence")) or bool(_s(ds.get("BrachyTreatmentType")))


def _source(item: Any, problems: list[str]) -> BrachySourceInfo | None:
    number = _i(item.get("SourceNumber"))
    if number is None:
        problems.append("射源沒有 SourceNumber")
        return None
    units = _s(item.get("SourceStrengthUnits")).upper()
    if units and units != "AIR_KERMA_RATE":
        problems.append(f"射源 {number} 的強度單位是 {units}：只支援空氣比釋動能率（AIR_KERMA_RATE）")
        return None
    rakr = _f(item.get("ReferenceAirKermaRate"))
    if rakr is None or rakr <= 0:
        problems.append(f"射源 {number} 沒有參考空氣比釋動能率（ReferenceAirKermaRate）")
        return None
    iso = normalize_name(_s(item.get("SourceIsotopeName")))
    return BrachySourceInfo(
        number=number, isotope=iso, model_id=_s(item.get("SourceModelID")),
        manufacturer=_s(item.get("SourceManufacturer")), description=_s(item.get("SourceDescription")),
        source_type=_s(item.get("SourceType")).upper(), active_length_mm=_f(item.get("ActiveSourceLength")),
        active_diameter_mm=_f(item.get("ActiveSourceDiameter")), air_kerma_rate=float(rakr),
        reference_datetime=_datetime(item.get("SourceStrengthReferenceDate"), item.get("SourceStrengthReferenceTime")),
        half_life_days=_f(item.get("SourceIsotopeHalfLife")),
    )  # fmt: skip


def _unit(v: np.ndarray) -> list[float] | None:
    n = float(np.linalg.norm(v))
    return [float(x) / n for x in v] if n > 1e-9 else None


def _channel(item: Any, setup_number: int, ttype: str, sources: dict[int, BrachySourceInfo],
             problems: list[str], conventions: set[str]) -> Channel | None:  # fmt: skip
    number = _i(item.get("ChannelNumber")) or 0
    src_no = _i(item.get("ReferencedSourceNumber"))
    if src_no is None or src_no not in sources:
        problems.append(f"通道 {number} 參照的射源 {src_no} 不在 SourceSequence 裡")
        return None
    total = _f(item.get("ChannelTotalTime")) or 0.0
    pulses = _i(item.get("NumberOfPulses"))
    ch = Channel(
        number=number, setup_number=setup_number, source_number=src_no, total_time_s=total,
        movement=_s(item.get("SourceMovementType")).upper(), pulses=pulses,
        pulse_interval_s=_f(item.get("PulseRepetitionInterval")),
        applicator=_s(item.get("SourceApplicatorID")) or _s(item.get("SourceApplicatorName")),
        applicator_type=_s(item.get("SourceApplicatorType")), step_mm=_f(item.get("SourceApplicatorStepSize")),
        transfer_tube_mm=_f(item.get("TransferTubeLength")), length_mm=_f(item.get("ChannelLength")),
    )  # fmt: skip
    cps = list(item.get("BrachyControlPointSequence") or [])
    if not cps:
        return ch
    pos: list[np.ndarray] = []
    rel: list[float | None] = []
    weights: list[float] = []
    for cp in cps:
        p = cp.get("ControlPoint3DPosition")
        if p is None or len(p) != 3:
            problems.append(f"通道 {number} 的控制點沒有 3D 位置（只有相對位置要施源器幾何才能定位）")
            return None
        pos.append(np.asarray([float(x) for x in p]))
        rel.append(_f(cp.get("ControlPointRelativePosition")))
        w = _f(cp.get("CumulativeTimeWeight"))
        weights.append(w if w is not None else (weights[-1] if weights else 0.0))
    final = _f(item.get("FinalCumulativeTimeWeight"))
    final = final if final is not None else weights[-1]
    if any(b < a - 1e-9 for a, b in zip(weights, weights[1:], strict=False)):
        problems.append(f"通道 {number} 的累積時間權重有遞減")
        return None
    if total > 0 and final <= 0:
        problems.append(f"通道 {number} 的 FinalCumulativeTimeWeight 不是正的")
        return None
    scale = total / final if final > 0 else 0.0
    if ttype == "PDR":
        if not pulses:
            problems.append(f"通道 {number}：PDR 計畫沒有 NumberOfPulses")
            return None
        scale *= pulses
        conventions.add("PDR：ChannelTotalTime 當作一個脈衝的時間 × NumberOfPulses")
    # 路徑（去掉連續重複）與尖端方向
    path: list[np.ndarray] = []
    path_rel: list[float | None] = []
    for p, r in zip(pos, rel, strict=True):
        if not path or np.linalg.norm(p - path[-1]) > SAME_POSITION_MM:
            path.append(p)
            path_rel.append(r)
    ch.path_mm = [[float(x) for x in p] for p in path]
    tip_sign = 1.0
    known = [(i, r) for i, r in enumerate(path_rel) if r is not None]
    if len(path) > 1:
        if len(known) >= 2 and known[-1][1] != known[0][1]:
            # 相對位置變大的方向是尖端；路徑照順序走 → 跟順序同向就 +1
            tip_sign = 1.0 if (known[-1][1] - known[0][1]) * (known[-1][0] - known[0][0]) > 0 else -1.0
            conventions.add("射源方向：尖端在 ControlPointRelativePosition 變大的那一端")
        else:
            tip_sign = -1.0
            conventions.add("射源方向：沒有相對位置，尖端當作第一個控制點那一端")

    def axis_at(p: np.ndarray) -> list[float] | None:
        if len(path) < 2:
            return None
        i = int(np.argmin([np.linalg.norm(p - q) for q in path]))
        a, b = path[max(0, i - 1)], path[min(len(path) - 1, i + 1)]
        v = _unit(b - a)
        return [tip_sign * x for x in v] if v is not None else None

    for k in range(len(cps) - 1):
        dt = (weights[k + 1] - weights[k]) * scale
        if dt <= 0:
            continue
        a, b = pos[k], pos[k + 1]
        span = float(np.linalg.norm(b - a))
        if span <= SAME_POSITION_MM:
            ch.dwells.append(Dwell([float(x) for x in a], float(dt), axis_at(a)))
            continue
        conventions.add("射源移動中照射的時間：沿路徑每 ≤ 1 mm 一個停留點平均分")
        n = max(1, int(np.ceil(span / MOVING_STEP_MM)))
        v = _unit(b - a)
        ax = [tip_sign * x for x in v] if v is not None else None
        for m in range(n):
            q = a + (b - a) * ((m + 0.5) / n)
            ch.dwells.append(Dwell([float(x) for x in q], float(dt / n), ax))
    return ch


def read_brachy_plan(path: str | Path) -> tuple[BrachyDelivery | None, list[str]]:
    """讀得進來 → (計畫, [])；不是近接治療 → (None, [NOT_BRACHY_PLAN])；不支援 → (None, 原因)。"""
    import pydicom

    ds = pydicom.dcmread(str(path), stop_before_pixels=True)
    if not is_brachy(ds):
        return None, [NOT_BRACHY_PLAN]
    problems: list[str] = []
    conventions: set[str] = set()
    warnings: list[str] = []
    ttype = _s(ds.get("BrachyTreatmentType")).upper()
    technique = _s(ds.get("BrachyTreatmentTechnique")).upper()
    geometry = _s(ds.get("RTPlanGeometry")).upper()
    if geometry and geometry != "PATIENT":
        problems.append(f"RTPlanGeometry 是 {geometry}：只支援病人座標（PATIENT）")
    if ttype not in SUPPORTED_TYPES:
        problems.append(f"近接治療種類 {ttype or '（沒寫）'} 不支援：只支援 {'/'.join(SUPPORTED_TYPES)}")
    sources: dict[int, BrachySourceInfo] = {}
    for item in ds.get("SourceSequence") or []:
        s = _source(item, problems)
        if s is not None:
            sources[s.number] = s
    if not sources and not problems:
        problems.append("計畫裡沒有射源（SourceSequence）")
    for s in sources.values():
        if s.isotope not in ISOTOPES:
            problems.append(f"射源 {s.number} 的同位素 {s.isotope or '（沒寫）'} 不認得")
    channels: list[Channel] = []
    setups: list[dict[str, Any]] = []
    for setup in ds.get("ApplicationSetupSequence") or []:
        number = _i(setup.get("ApplicationSetupNumber")) or 0
        chans = list(setup.get("ChannelSequence") or [])
        setups.append({
            "number": number, "name": _s(setup.get("ApplicationSetupName")),
            "type": _s(setup.get("ApplicationSetupType")),
            "manufacturer": _s(setup.get("ApplicationSetupManufacturer")),
            "total_reference_air_kerma": _f(setup.get("TotalReferenceAirKerma")), "channels": len(chans),
        })  # fmt: skip
        for item in chans:
            if item.get("ChannelShieldSequence"):
                warnings.append(f"通道 {_i(item.get('ChannelNumber'))} 有遮蔽：TG-43 不考慮")
            if sources:
                ch = _channel(item, number, ttype, sources, problems, conventions)
                if ch is not None:
                    channels.append(ch)
    if not setups:
        problems.append("計畫裡沒有 ApplicationSetupSequence")
    fgs = list(ds.get("FractionGroupSequence") or [])
    fractions = _i(fgs[0].get("NumberOfFractionsPlanned")) if fgs else None
    if len(fgs) > 1:
        warnings.append(f"計畫有 {len(fgs)} 個分次組：只算第一個")
    if technique == "PERMANENT":
        fractions = 1
    if not problems and not any(c.dwells for c in channels):
        problems.append("計畫裡沒有任何停留時間（所有通道的時間都是 0）")
    if problems:
        return None, problems
    plan = BrachyDelivery(
        plan_label=_s(ds.get("RTPlanLabel")), plan_sop_uid=_s(ds.get("SOPInstanceUID")), treatment_type=ttype,
        technique=technique, fractions=int(fractions or 1), sources=sorted(sources.values(), key=lambda s: s.number),
        channels=channels, setups=setups, plan_datetime=_datetime(ds.get("RTPlanDate"), ds.get("RTPlanTime")),
        conventions=sorted(conventions), warnings=warnings,
    )  # fmt: skip
    return plan, []


def channel_summary(plan: BrachyDelivery) -> list[dict[str, Any]]:
    """計畫面板與計算摘要：每個通道的停留點數、時間、施源器。"""
    return [
        {
            "number": c.number, "setup_number": c.setup_number, "source_number": c.source_number,
            "applicator": c.applicator, "applicator_type": c.applicator_type, "movement": c.movement,
            "step_mm": c.step_mm, "dwells": len(c.dwells), "time_s": round(sum(d.time_s for d in c.dwells), 3),
            "pulses": c.pulses,
        }
        for c in plan.channels
    ]  # fmt: skip
