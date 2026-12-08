"""RT Ion Plan（PS3.3 C.8.8.25，質子 PBS）→ `IonDelivery`：每個射束的能量層、spot 位置與每 spot 的 meterset。

語意（C.8.8.25.7）：每個能量層一對控制點，第一點的 `ScanSpotMetersetWeights` 總和 ＝ 這一對之間累積權重的差，
第二點全為 0。控制點只寫有變的欄位 → 往後帶。

每個 spot 的絕對量 ＝ `BeamMeterset` × 權重 ÷ `FinalCumulativeMetersetWeight`（標準沒寫換算，各家 conformance
statement 都是這樣；權重本身就是絕對 meterset 時 —— IHE-RO TPPC-ION 的要求 —— 兩者相等，結果一樣）。單位照
`PrimaryDosimeterUnit`：MU 或 NP（質子數）。

**寫法的變體**（讀得進來，記在 `conventions`，計畫檢查會列出）：相對／絕對權重、`NumberOfPaintings` > 1（每一遍
照權重 ÷ paintings）、snout 在射束裡會動、MU／NP、一對控制點以外的寫法（第二點也有權重 → 拒算）。

**擋下的**：非 PROTON（碳等重離子之後）、不是 PBS（`ScanMode` 不是 MODULATED／MODULATED_SPEC：被動散射、均勻掃描）、
擋塊、補償器、射程調制器、楔形、弧（機架或床在射束裡會動）、spot 位置與權重的個數不合、沒有 MU、擺位不認得。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..delivery import PATIENT_TO_LPS

ION_PLAN_SOP_CLASS = "1.2.840.10008.5.1.4.1.1.481.8"
PBS_SCAN_MODES = ("MODULATED", "MODULATED_SPEC")
CARRIED = (("GantryAngle", "gantry"), ("BeamLimitingDeviceAngle", "coll"), ("PatientSupportAngle", "couch"),
           ("CumulativeMetersetWeight", "weight"), ("NominalBeamEnergy", "energy"), ("SnoutPosition", "snout"),
           ("MetersetRate", "rate"))  # fmt: skip
"""控制點裡往後帶的數值欄位 → 狀態的鍵。"""
NOT_ION_PLAN = "不是 RT Ion Plan"
ANGLE_TOL = 1e-3
WEIGHT_TOL = 1e-4
"""一對控制點的累積權重差與 spot 權重和的容許相對誤差。"""


def _f(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _s(v: Any) -> str:
    return str(v).strip() if v is not None else ""


def _floats(v: Any) -> list[float]:
    """多值欄位 → list（只有一個值時 pydicom 給的是單一數字）。"""
    if v is None:
        return []
    if isinstance(v, (int, float)):
        return [float(v)]
    return [float(x) for x in v]


@dataclass
class EnergyLayer:
    nominal_mev: float
    positions_mm: list[list[float]]
    """每個 spot 在等中心平面的 (x, y)（IEC BLD，mm）。"""
    meterset: list[float]
    """每個 spot 的絕對量（全部 paintings 加總；單位照射束的 `unit`）。"""
    paintings: int = 1
    tune_id: str = ""
    spot_fwhm_mm: list[float] | None = None
    """計畫寫的 spot 大小（FWHM，x、y；只供參考）。"""
    range_shifter: dict[str, Any] | None = None
    """這一層用的 range shifter：`id`、`setting`、`isocenter_distance_mm`、`wet_mm`。"""
    snout_position_mm: float | None = None
    meterset_rate: float | None = None


@dataclass
class IonBeam:
    number: int
    name: str
    radiation_type: str
    machine: str
    unit: str
    """`MU` ／ `NP`。"""
    beam_meterset: float
    final_weight: float
    virtual_sad_mm: tuple[float, float]
    isocenter_lps: tuple[float, float, float]
    patient_position: str
    gantry_deg: float
    collimator_deg: float
    couch_deg: float
    layers: list[EnergyLayer]
    scan_mode: str = "MODULATED"
    snout_id: str = ""
    range_shifters: list[dict[str, Any]] = field(default_factory=list)
    """射束定義的 range shifter：`number`、`id`、`type`（ANALOG／BINARY）。"""
    lateral_spreading: list[str] = field(default_factory=list)

    @property
    def total_meterset(self) -> float:
        return float(sum(sum(lay.meterset) for lay in self.layers))

    @property
    def spot_count(self) -> int:
        return sum(len(lay.meterset) for lay in self.layers)


@dataclass
class IonDelivery:
    beams: list[IonBeam]
    fractions: int
    plan_label: str = ""
    plan_sop_uid: str = ""
    machine_names: list[str] = field(default_factory=list)
    conventions: dict[str, Any] = field(default_factory=dict)
    """這份計畫的寫法：`weights`（absolute／relative）、`max_paintings`、`snout_moves`、`units`、`tune_ids`。"""
    prescription_gy: list[float] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_wire(cls, d: dict[str, Any]) -> IonDelivery:
        beams = []
        for b in d["beams"]:
            layers = [EnergyLayer(**lay) for lay in b["layers"]]
            beams.append(IonBeam(**{**b, "layers": layers, "virtual_sad_mm": tuple(b["virtual_sad_mm"]),
                                    "isocenter_lps": tuple(b["isocenter_lps"])}))  # fmt: skip
        return cls(**{**d, "beams": beams})


def is_ion_plan(ds: Any) -> bool:
    return _s(ds.get("SOPClassUID")) == ION_PLAN_SOP_CLASS or bool(ds.get("IonBeamSequence"))


def read_ion_plan(path: str | Path) -> tuple[IonDelivery | None, list[str]]:
    """回 `(IonDelivery, 問題)`；有任何問題 → None（整份不算）。"""
    import pydicom

    ds = pydicom.dcmread(str(path), stop_before_pixels=True)
    if _s(ds.get("Modality")) != "RTPLAN" or not is_ion_plan(ds):
        return None, [NOT_ION_PLAN]
    problems: list[str] = []
    fgs = list(ds.get("FractionGroupSequence") or [])
    if not fgs:
        return None, ["計畫沒有 fraction group"]
    if len(fgs) > 1:
        problems.append("計畫有不只一個 fraction group：只支援一個")
    fg = fgs[0]
    fractions = int(fg.get("NumberOfFractionsPlanned") or 0) or 1
    refs = [rb for rb in fg.get("ReferencedBeamSequence") or [] if rb.get("ReferencedBeamNumber") is not None]
    meterset = {int(rb.ReferencedBeamNumber): _f(rb.get("BeamMeterset")) for rb in refs}
    setups = {int(p.PatientSetupNumber): _s(p.get("PatientPosition"))
              for p in ds.get("PatientSetupSequence") or [] if p.get("PatientSetupNumber") is not None}  # fmt: skip
    beams: list[IonBeam] = []
    for b in ds.get("IonBeamSequence") or []:
        number = int(b.BeamNumber) if b.get("BeamNumber") is not None else None
        name = _s(b.get("BeamName")) or f"beam {number}"
        if (_s(b.get("TreatmentDeliveryType")) or "TREATMENT") != "TREATMENT":
            continue
        if number is None or number not in meterset:
            continue
        beam, why = _beam(b, number, name, meterset[number], setups)
        problems += [f"{name}：{w}" for w in why]
        if beam is not None:
            beams.append(beam)
    if not beams and not problems:
        problems.append("計畫裡沒有可以計算的治療射束")
    if problems:
        return None, problems
    absolute = all(abs(b.final_weight - b.beam_meterset) <= WEIGHT_TOL * max(b.beam_meterset, 1.0) for b in beams)
    conventions = {
        "weights": "absolute" if absolute else "relative",
        "max_paintings": max(lay.paintings for b in beams for lay in b.layers),
        "snout_moves": any(len({lay.snout_position_mm for lay in b.layers} - {None}) > 1 for b in beams),
        "units": sorted({b.unit for b in beams}),
        "tune_ids": sorted({lay.tune_id for b in beams for lay in b.layers} - {""}),
    }
    rx = [_f(r.get("TargetPrescriptionDose")) for r in ds.get("DoseReferenceSequence") or []]
    return (
        IonDelivery(beams=beams, fractions=fractions, plan_label=_s(ds.get("RTPlanLabel")),
                    plan_sop_uid=_s(ds.get("SOPInstanceUID")), machine_names=sorted({b.machine for b in beams} - {""}),
                    conventions=conventions, prescription_gy=[x for x in rx if x is not None]),  # fmt: skip
        [],
    )


def _beam(b: Any, number: int, name: str, mu: float | None,
          setups: dict[int, str]) -> tuple[IonBeam | None, list[str]]:  # fmt: skip
    why: list[str] = []
    rt = _s(b.get("RadiationType"))
    if rt != "PROTON":
        why.append(f"射束種類 {rt or '(缺)'}：只支援質子")
    scan = _s(b.get("ScanMode"))
    for attr, label in (("NumberOfBlocks", "擋塊"), ("NumberOfCompensators", "補償器"),
                        ("NumberOfRangeModulators", "射程調制器"), ("NumberOfWedges", "楔形")):  # fmt: skip
        if int(b.get(attr) or 0) > 0:
            why.append(f"有{label}：還不支援")
    unit = _s(b.get("PrimaryDosimeterUnit")) or "MU"
    if unit not in ("MU", "NP"):
        why.append(f"meterset 單位 {unit}：只支援 MU 與 NP")
    if mu is None or mu <= 0:
        why.append("沒有 meterset（fraction group 的 BeamMeterset）")
    position = setups.get(int(b.get("ReferencedPatientSetupNumber") or 0), "") or (
        next(iter(setups.values())) if len(setups) == 1 else "")  # fmt: skip
    if position not in PATIENT_TO_LPS:
        why.append(f"病人擺位 {position or '(缺)'}：只支援 HFS／HFP／FFS／FFP")
    final = _f(b.get("FinalCumulativeMetersetWeight"))
    if final is None or final <= 0:
        why.append("FinalCumulativeMetersetWeight 無效")
    vsad = [float(v) for v in b.get("VirtualSourceAxisDistances") or []]
    shifters = [{"number": int(r.get("RangeShifterNumber") or 0), "id": _s(r.get("RangeShifterID")),
                 "type": _s(r.get("RangeShifterType"))} for r in b.get("RangeShifterSequence") or []]  # fmt: skip
    snout = next((_s(s.get("SnoutID")) for s in b.get("SnoutSequence") or []), "")
    spreading = [_s(d.get("LateralSpreadingDeviceID")) for d in b.get("LateralSpreadingDeviceSequence") or []]
    state: dict[str, Any] = {"gantry": None, "coll": None, "couch": None, "weight": None, "energy": None,
                             "iso": None, "snout": None, "rs": None, "tune": "", "fwhm": None, "paint": 1,
                             "rate": None, "scan": scan}  # fmt: skip
    cps = list(b.get("IonControlPointSequence") or [])
    rows: list[dict[str, Any]] = []
    for cp in cps:
        for attr, key in CARRIED:
            if attr in cp:
                state[key] = _f(cp.get(attr))
        if cp.get("IsocenterPosition") is not None:
            state["iso"] = tuple(float(v) for v in cp.IsocenterPosition)
        if "ScanSpotTuneID" in cp:
            state["tune"] = _s(cp.ScanSpotTuneID)
        if cp.get("ScanningSpotSize") is not None:
            state["fwhm"] = [float(v) for v in cp.ScanningSpotSize]
        if "NumberOfPaintings" in cp:
            state["paint"] = int(cp.NumberOfPaintings or 1)
        if "ScanMode" in cp:
            state["scan"] = _s(cp.ScanMode)
        for r in cp.get("RangeShifterSettingsSequence") or []:
            state["rs"] = {"number": int(r.get("ReferencedRangeShifterNumber") or 0),
                           "setting": _s(r.get("RangeShifterSetting")),
                           "isocenter_distance_mm": _f(r.get("IsocenterToRangeShifterDistance")),
                           "wet_mm": _f(r.get("RangeShifterWaterEquivalentThickness"))}  # fmt: skip
        pos = _floats(cp.get("ScanSpotPositionMap"))
        weights = _floats(cp.get("ScanSpotMetersetWeights"))
        rows.append({**state, "positions": pos, "weights": weights})
    if not rows:
        why.append("沒有控制點")
    elif any(r["gantry"] is None or r["weight"] is None for r in rows):
        why.append("控制點缺機架角或累積權重")
    if state["scan"] not in PBS_SCAN_MODES:
        why.append(f"掃描方式 {state['scan'] or '(缺)'}：只支援 PBS（MODULATED）")
    for key, label in (("gantry", "機架角"), ("couch", "床角"), ("coll", "准直器角")):
        if len({round(float(r[key] or 0.0) % 360.0, 3) for r in rows}) > 1:
            why.append(f"{label}在射束裡會變（弧）：還不支援")
    if state["iso"] is None:
        why.append("沒有等中心（IsocenterPosition）")
    layers: list[EnergyLayer] = []
    if not why:
        assert final is not None and mu is not None
        for i, r in enumerate(rows):
            if not r["weights"] or not any(r["weights"]):
                continue
            n = len(r["weights"])
            if len(r["positions"]) != 2 * n:
                why.append(f"控制點 {i}：spot 位置有 {len(r['positions']) // 2} 個、權重有 {n} 個")
                continue
            nxt = rows[i + 1] if i + 1 < len(rows) else None
            if nxt is None or nxt["energy"] != r["energy"]:
                why.append(f"控制點 {i}：權重不在一對控制點的第一點（後面沒有同能量的控制點）")
                continue
            diff = float(nxt["weight"]) - float(r["weight"])
            if abs(diff - sum(r["weights"])) > WEIGHT_TOL * max(final, 1e-9) + 1e-9:
                why.append(f"控制點 {i}：spot 權重和 {sum(r['weights']):g} 不等於累積權重差 {diff:g}")
                continue
            rs = r["rs"]
            if rs is not None:
                known = next((s for s in shifters if s["number"] == rs["number"]), None)
                rs = {**rs, "id": known["id"] if known else ""}
                if rs["setting"].upper() in ("OUT", ""):
                    rs = None
            layers.append(EnergyLayer(
                nominal_mev=float(r["energy"]), positions_mm=[[r["positions"][2 * k], r["positions"][2 * k + 1]]
                                                              for k in range(n)],
                meterset=[mu * x / final for x in r["weights"]], paintings=int(r["paint"]), tune_id=r["tune"],
                spot_fwhm_mm=r["fwhm"], range_shifter=rs, snout_position_mm=r["snout"], meterset_rate=r["rate"],
            ))  # fmt: skip
        if not layers and not why:
            why.append("沒有任何 spot 有權重")
    if why:
        return None, why
    first = rows[0]
    return (
        IonBeam(number=number, name=name, radiation_type=rt, machine=_s(b.get("TreatmentMachineName")), unit=unit,
                beam_meterset=float(mu), final_weight=float(final),  # type: ignore[arg-type]
                virtual_sad_mm=(vsad[0], vsad[1]) if len(vsad) == 2 else (vsad[0], vsad[0]) if vsad else (0.0, 0.0),
                isocenter_lps=state["iso"], patient_position=position, gantry_deg=float(first["gantry"]) % 360.0,
                collimator_deg=float(first["coll"] or 0.0), couch_deg=float(first["couch"] or 0.0) % 360.0,
                layers=layers, scan_mode=state["scan"], snout_id=snout, range_shifters=shifters,
                lateral_spreading=spreading),  # fmt: skip
        [],
    )
