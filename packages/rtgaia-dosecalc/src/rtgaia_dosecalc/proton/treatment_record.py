"""RT Ion Beams Treatment Record（PS3.3 C.8.8.26，質子 PBS 的照射記錄）→ 實際照的 `IonDelivery` ＋ spot 對回計畫。

機器 log 重建劑量的通用入口：先讀 DICOM 的記錄（廠商自己的 log 格式之後再加）。

* **對到計畫**：`ReferencedRTPlanSequence` 要指向這份計畫；每個 `TreatmentSessionIonBeamSequence` 項目用
  `ReferencedBeamNumber` 對射束，每個 `IonControlPointDeliverySequence` 控制點用 `ReferencedControlPointIndex` 對到
  計畫的那一層（一對控制點的哪一點都可以）；沒寫的照能量依序對。
* **每個 spot 對回計畫的 spot**：有 `ScanSpotPrescribedIndices`（換過順序時；PS3.3 C.8.8.26 明定從 1 起算，1 ＝ 計畫
  `ScanSpotMetersetWeights` 的第一個 spot；暫停分段、調校 spot 會讓同一個索引出現好幾次，C.8.8.26.2）就照它；
  spot 數跟計畫一樣就照順序；
  不一樣（照到一半停、只寫照到的 spot）就找最近的計畫 spot（`NEAREST_SPOT_MM` 內）。對不到的記成多出來的 spot。
* **量**：`ScanSpotMetersetsDelivered` 是絕對量，單位照 `PrimaryDosimeterUnit`（射束項目的，沒有就用整份的，再沒有就當成
  跟計畫一樣並註明）。跟計畫的單位（MU／NP）不同 → 每一層照射束模型在那個能量的每 MU 質子數換成計畫的單位
  （`MuConversion`；能量不在模型範圍或沒有模型 → 機器設定檔的常數），換算寫在 `BeamRecord.conversion` 與註明裡。
  引擎算劑量時 MU 也是乘同一個每 MU 質子數，所以換過的記錄跟直接用記錄的單位算出來的質子數一樣。
* **位置**：記錄的 `ScanSpotPositionMap` 是實際的位置（等中心平面，IEC BLD）；沒寫 → 用計畫的位置並註明
  （只能比 meterset）。
* **幾何**：射束的機架、床、等中心、range shifter、snout 都照計畫（記錄裡的機架角、床角只拿來比對）；能量用記錄的。
* **合併**：同一個分次的好幾份記錄（例如中斷後接著照的 CONTINUATION）可以一起讀：同一個射束的 spot 加起來。

**擋下的**：不是 RT Ion Beams Treatment Record、參照的不是這份計畫、計畫本身讀不進來、射束不在計畫裡、不是質子、
不是 PBS、沒有逐 spot 的 meterset、spot 位置與 meterset 的個數不合、換過順序卻沒有索引、索引超出範圍、單位不是 MU／NP、
記錄來自不同的分次。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import numpy as np

from .beam_model import ProtonBeamModel
from .ion_plan import PBS_SCAN_MODES, EnergyLayer, IonBeam, IonDelivery, _f, _floats, _s, read_ion_plan

ION_RECORD_SOP_CLASS = "1.2.840.10008.5.1.4.1.1.481.9"
NOT_ION_RECORD = "不是 RT Ion Beams Treatment Record"
ENERGY_TOL_MEV = 0.05
"""記錄的能量跟計畫差超過這個就註明（照樣用記錄的能量重建）。"""
ANGLE_TOL_DEG = 0.5
NEAREST_SPOT_MM = 3.0
"""沒有索引、spot 數又跟計畫不同時：記錄的 spot 要離計畫的 spot 這麼近才算同一個。"""
SUM_TOL = 0.01
"""每 spot 的 meterset 加總跟 `DeliveredPrimaryMeterset` 差超過 1 % 就註明。"""
UNITS = ("MU", "NP")


@dataclass
class MuConversion:
    """MU ↔ NP（質子數）：每 MU 質子數照射束模型在那一層能量的值（引擎算劑量用的同一個數），能量不在模型範圍
    或沒有模型 → 機器設定檔的常數。"""

    model: ProtonBeamModel | None
    machine_id: str
    machine_protons_per_mu: float

    def protons_per_mu(self, nominal_mev: float) -> tuple[float, str]:
        """(每 MU 質子數, 來源 `beam_model`／`machine`)。"""
        if self.model is not None:
            try:
                return float(self.model.interpolate(nominal_mev).protons_per_mu), "beam_model"
            except ValueError:
                pass
        return float(self.machine_protons_per_mu), "machine"

    def factor(self, nominal_mev: float, unit: str, to_unit: str) -> tuple[float, float, str]:
        """`unit` 的 meterset × 回傳的倍率 ＝ `to_unit` 的；(倍率, 每 MU 質子數, 來源)。"""
        per, src = self.protons_per_mu(nominal_mev)
        if unit == to_unit:
            return 1.0, per, src
        return (per if unit == "MU" else 1.0 / per), per, src


def mu_conversion(plan: IonDelivery, model: ProtonBeamModel | None = None,
                  beam_model_id: str | None = None) -> MuConversion:  # fmt: skip
    """計畫用的換算：`model` 沒給就照 `beam_model_id`（沒給 ＝ 內建模型；找不到就只用機器設定檔）。"""
    import json

    from . import beam_model as pbm
    from .machine import machine_for

    if model is None:
        entry, _why = pbm.model_for(beam_model_id)
        if entry is not None:
            model = ProtonBeamModel.from_json(json.dumps(entry["params"]))
    machine, _named = machine_for(plan.machine_names)
    return MuConversion(model=model, machine_id=machine.machine_id, machine_protons_per_mu=machine.protons_per_mu)


@dataclass
class LayerLink:
    """記錄裡的一層（一個有 spot meterset 的控制點）對回計畫。"""

    plan_layer: int
    """計畫射束 `layers` 的索引。"""
    plan_cp: int
    """計畫裡這一層第一個控制點的 `ControlPointIndex`（BEV 用）。"""
    plan_spots: list[int]
    """記錄的每個 spot → 計畫那一層的 spot 索引（0 起）；−1 ＝ 對不到（多出來的）。"""
    mapping: str
    """`indices`（ScanSpotPrescribedIndices）／`order`（照順序）／`nearest`（最近的位置）。"""
    energy_recorded: bool = True
    reordered: bool = False


@dataclass
class BeamRecord:
    """記錄裡的一個射束（一個 `TreatmentSessionIonBeamSequence` 項目）。"""

    record_sop_uid: str
    number: int
    name: str
    unit: str
    fraction: int | None
    delivery_type: str
    termination_status: str
    termination_code: str
    verification_status: str
    specified_meterset: float | None
    delivered_meterset: float | None
    gantry_deg: float | None
    couch_deg: float | None
    positions_recorded: bool
    layers: list[EnergyLayer]
    """實際照的層（位置、meterset 是記錄的；能量是記錄的，沒寫用計畫的）。"""
    links: list[LayerLink]
    """跟 `layers` 一一對應。"""
    spot_fwhm_mm: list[float] | None = None
    """記錄的 spot 大小（FWHM x、y 的平均；`ScanSpotSizesDelivered`）。"""
    spot_time_s: float | None = None
    """最後一個 spot 的時間偏移（`ScanSpotTimeOffset`，換成秒；只是參考）。"""
    recorded_unit: str = ""
    """記錄本身的單位（`unit` 是換算後的，跟計畫一樣）。"""
    conversion: dict[str, Any] | None = None
    """記錄的單位跟計畫不同時的換算：from、to、source（beam_model／machine）、model_id、machine_id、
    protons_per_mu [最小, 最大]、layers（每層的能量與每 MU 質子數）。"""

    @property
    def spot_count(self) -> int:
        return sum(len(lay.meterset) for lay in self.layers)

    @property
    def spot_sum(self) -> float:
        return float(sum(sum(lay.meterset) for lay in self.layers))


@dataclass
class TreatmentRecord:
    record_sop_uids: list[str]
    plan_sop_uid: str
    treatment_date: str
    treatment_time: str
    fraction: int | None
    beams: list[BeamRecord]
    delivered: IonDelivery
    """實際照出去的計畫：照到的射束（計畫的幾何 ＋ 記錄的 spot）；分次數照計畫（劑量是「每次都這樣照」的整個療程）。"""
    notes: list[str] = field(default_factory=list)
    """不擋重建、但要讓人知道的事（單位是推定的、能量或機架角跟計畫不同、沒寫位置、中斷…）。"""
    plan_cps: dict[int, list[int]] = field(default_factory=dict)
    """計畫每個射束每一層的控制點索引（`plan_layer_cps`；BEV 標記用）。"""

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)


def is_ion_record(ds: Any) -> bool:
    return _s(ds.get("SOPClassUID")) == ION_RECORD_SOP_CLASS or bool(ds.get("TreatmentSessionIonBeamSequence"))


def record_header(path: str | Path) -> dict[str, Any]:
    """清單用的摘要（不對計畫）：參照的計畫、日期時間、分次、射束與結束狀態。"""
    import pydicom

    ds = pydicom.dcmread(str(path), stop_before_pixels=True)
    beams = []
    for item in ds.get("TreatmentSessionIonBeamSequence") or []:
        beams.append({
            "number": int(item.ReferencedBeamNumber) if item.get("ReferencedBeamNumber") is not None else None,
            "name": _s(item.get("BeamName")),
            "fraction": int(item.CurrentFractionNumber) if item.get("CurrentFractionNumber") is not None else None,
            "delivery_type": _s(item.get("TreatmentDeliveryType")),
            "termination_status": _s(item.get("TreatmentTerminationStatus")),
            "specified_meterset": _f(item.get("SpecifiedPrimaryMeterset")),
            "delivered_meterset": _f(item.get("DeliveredPrimaryMeterset")),
            "unit": _s(item.get("PrimaryDosimeterUnit")) or _s(ds.get("PrimaryDosimeterUnit")),
        })  # fmt: skip
    return {
        "sop_instance_uid": _s(ds.get("SOPInstanceUID")),
        "sop_class_uid": _s(ds.get("SOPClassUID")),
        "ion": is_ion_record(ds),
        "referenced_plan_sop_uids": [_s(r.get("ReferencedSOPInstanceUID")) for r in ds.get("ReferencedRTPlanSequence")
                                     or []],  # fmt: skip
        "treatment_date": _s(ds.get("TreatmentDate")),
        "treatment_time": _s(ds.get("TreatmentTime")),
        "beams": beams,
    }


def plan_layer_cps(plan_path: str | Path) -> dict[int, list[int]]:
    """計畫每個射束的每一層（有權重的控制點，跟 `read_ion_plan` 的 `layers` 同順序）的 `ControlPointIndex`。"""
    import pydicom

    ds = pydicom.dcmread(str(plan_path), stop_before_pixels=True)
    out: dict[int, list[int]] = {}
    for b in ds.get("IonBeamSequence") or []:
        if b.get("BeamNumber") is None:
            continue
        cps = []
        for n, cp in enumerate(b.get("IonControlPointSequence") or []):
            w = _floats(cp.get("ScanSpotMetersetWeights"))
            if w and any(w):
                cps.append(int(cp.get("ControlPointIndex", n)))
        out[int(b.BeamNumber)] = cps
    return out


def read_treatment_records(paths: list[str | Path] | str | Path, plan_path: str | Path, *,
                           model: ProtonBeamModel | None = None,
                           beam_model_id: str | None = None) -> tuple[TreatmentRecord | None, list[str]]:  # fmt: skip
    """回 `(TreatmentRecord, 問題)`；有任何問題 → None（整份不算）。`paths` 可以是好幾份同一個分次的記錄。
    `model`／`beam_model_id`：單位跟計畫不同時換算用的射束模型（見 `mu_conversion`；跟算劑量用同一個）。"""
    import pydicom

    if isinstance(paths, (str, Path)):
        paths = [paths]
    plan, plan_problems = read_ion_plan(plan_path)
    if plan is None:
        why = "；".join(plan_problems)
        return None, [f"計畫讀不進來：{why}"]
    cps = plan_layer_cps(plan_path)
    conv: MuConversion | None = None
    problems: list[str] = []
    notes: list[str] = []
    beams: list[BeamRecord] = []
    sops: list[str] = []
    dates: list[tuple[str, str]] = []
    for path in paths:
        ds = pydicom.dcmread(str(path), stop_before_pixels=True)
        sop = _s(ds.get("SOPInstanceUID"))
        if _s(ds.get("Modality")) != "RTRECORD" or not is_ion_record(ds):
            problems.append(f"{sop or Path(path).name}：{NOT_ION_RECORD}")
            continue
        sops.append(sop)
        dates.append((_s(ds.get("TreatmentDate")), _s(ds.get("TreatmentTime"))))
        refs = [_s(r.get("ReferencedSOPInstanceUID")) for r in ds.get("ReferencedRTPlanSequence") or []]
        if plan.plan_sop_uid not in refs:
            problems.append(f"{sop}：記錄參照的不是這份計畫")
            continue
        items = list(ds.get("TreatmentSessionIonBeamSequence") or [])
        if not items:
            problems.append(f"{sop}：記錄裡沒有射束")
        for item in items:
            unit = _s(item.get("PrimaryDosimeterUnit")) or _s(ds.get("PrimaryDosimeterUnit"))
            pb = next((b for b in plan.beams if item.get("ReferencedBeamNumber") is not None
                       and b.number == int(item.ReferencedBeamNumber)), None)  # fmt: skip
            if conv is None and pb is not None and unit and unit != pb.unit:
                conv = mu_conversion(plan, model, beam_model_id)
            br, why, info = _beam_record(item, plan, cps, _s(ds.get("PrimaryDosimeterUnit")), sop, conv)
            problems += why
            notes += info
            if br is not None:
                beams.append(br)
    if len(set(sops)) != len(sops):
        problems.append("同一份記錄選了兩次")
    fractions = {b.fraction for b in beams} - {None}
    if len(fractions) > 1:
        fx = "、".join(str(f) for f in sorted(fractions))  # type: ignore[type-var]
        problems.append(f"記錄來自不同的分次（{fx}）：一次只能合併同一個分次的記錄")
    if not beams and not problems:
        problems.append("記錄裡沒有可以用的射束")
    if problems:
        return None, problems
    date, time_ = min(dates) if dates else ("", "")
    return (
        TreatmentRecord(record_sop_uids=sops, plan_sop_uid=plan.plan_sop_uid, treatment_date=date, treatment_time=time_,
                        fraction=next(iter(fractions)) if fractions else None, beams=beams,
                        delivered=delivered_plan(plan, beams), notes=list(dict.fromkeys(notes)),
                        plan_cps=cps),  # fmt: skip
        [],
    )


def delivered_plan(plan: IonDelivery, beams: list[BeamRecord]) -> IonDelivery:
    """照到的射束：計畫的幾何 ＋ 記錄的層；同一個射束（好幾份記錄）的層接在一起。沒照到的射束不列。"""
    by_number: dict[int, IonBeam] = {}
    for br in beams:
        pb = next(b for b in plan.beams if b.number == br.number)
        cur = by_number.get(br.number)
        layers = (cur.layers if cur is not None else []) + list(br.layers)
        total = float(sum(sum(lay.meterset) for lay in layers))
        by_number[br.number] = replace(pb, layers=layers, beam_meterset=total, final_weight=total or 1.0)
    order = [b.number for b in plan.beams if b.number in by_number]
    return replace(plan, beams=[by_number[n] for n in order],
                   conventions={**plan.conventions, "weights": "absolute", "max_paintings": 1,
                                "source": "record"})  # fmt: skip


def _beam_record(item: Any, plan: IonDelivery, cps: dict[int, list[int]], unit_default: str, sop: str,
                 conv: MuConversion | None = None) -> tuple[BeamRecord | None, list[str], list[str]]:  # fmt: skip
    """一個射束項目 → (BeamRecord, 擋下的原因, 註明)。"""
    why: list[str] = []
    info: list[str] = []
    number = int(item.ReferencedBeamNumber) if item.get("ReferencedBeamNumber") is not None else None
    pb = next((b for b in plan.beams if b.number == number), None)
    name = _s(item.get("BeamName")) or (pb.name if pb else f"beam {number}")
    if number is None or pb is None:
        return None, [f"{name}：射束 {number} 不在計畫裡（或不是可以計算的治療射束）"], []
    rt = _s(item.get("RadiationType")) or "PROTON"
    if rt != "PROTON":
        why.append(f"{name}：射束種類 {rt}：只支援質子")
    scan = _s(item.get("ScanMode")) or pb.scan_mode
    if scan not in PBS_SCAN_MODES:
        why.append(f"{name}：掃描方式 {scan}：只支援 PBS（MODULATED）")
    unit = _s(item.get("PrimaryDosimeterUnit")) or unit_default
    if not unit:
        unit = pb.unit
        info.append(f"{name}：記錄沒寫 meterset 單位，當成跟計畫一樣（{unit}）")
    if unit != pb.unit and (unit not in UNITS or pb.unit not in UNITS or conv is None):
        why.append(f"{name}：記錄的單位 {unit} 跟計畫的 {pb.unit} 不同，又不是 MU／NP 之間：換算不了")
    layer_cps = cps.get(number, [])
    cp_to_layer: dict[int, int] = {}
    for k, c in enumerate(layer_cps):
        cp_to_layer.setdefault(c, k)
        cp_to_layer.setdefault(c + 1, k)  # 一對控制點的第二點也算這一層
    layers: list[EnergyLayer] = []
    links: list[LayerLink] = []
    positions_recorded = True
    energy: float | None = None
    tune = ""
    gantry = couch = None
    next_by_energy = 0
    fwhm: list[np.ndarray] = []
    last_time = None
    for i, cp in enumerate(item.get("IonControlPointDeliverySequence") or []):
        if "NominalBeamEnergy" in cp:
            energy = _f(cp.NominalBeamEnergy)
        if "ScanSpotTuneID" in cp:
            tune = _s(cp.ScanSpotTuneID)
        if gantry is None and cp.get("GantryAngle") is not None:
            gantry = _f(cp.GantryAngle)
        if couch is None and cp.get("PatientSupportAngle") is not None:
            couch = _f(cp.PatientSupportAngle)
        mets = _floats(cp.get("ScanSpotMetersetsDelivered"))
        if not mets or not any(mets):
            continue
        n = len(mets)
        pos = _floats(cp.get("ScanSpotPositionMap"))
        if pos and len(pos) != 2 * n:
            why.append(f"{name}：控制點 {i}：spot 位置有 {len(pos) // 2} 個、meterset 有 {n} 個")
            continue
        ref = int(cp.ReferencedControlPointIndex) if cp.get("ReferencedControlPointIndex") is not None else None
        k = cp_to_layer.get(ref) if ref is not None else None
        if k is None:
            # 沒寫（或對不到）控制點索引：照能量依序對
            k = next((j for j in range(next_by_energy, len(pb.layers))
                      if energy is not None and abs(pb.layers[j].nominal_mev - energy) <= ENERGY_TOL_MEV),
                     None)  # fmt: skip
            if k is None:
                why.append(f"{name}：控制點 {i}：對不到計畫的能量層（索引 {ref}、能量 {energy}）")
                continue
        next_by_energy = k + 1
        pl = pb.layers[k]
        if energy is not None and abs(energy - pl.nominal_mev) > ENERGY_TOL_MEV:
            info.append(f"{name}：第 {k + 1} 層的能量 {energy:g} MeV 跟計畫的 {pl.nominal_mev:g} MeV 不同")
        reordered = _s(cp.get("ScanSpotReordered")).upper() == "YES"
        idx = [int(v) for v in _floats(cp.get("ScanSpotPrescribedIndices"))]
        plan_xy = np.asarray(pl.positions_mm, dtype=np.float64).reshape(-1, 2)
        if reordered and len(idx) != n:
            why.append(f"{name}：控制點 {i}：spot 換過順序，但沒有對應的 ScanSpotPrescribedIndices")
            continue
        if idx and len(idx) == n:
            if min(idx) < 1 or max(idx) > len(plan_xy):
                why.append(f"{name}：控制點 {i}：ScanSpotPrescribedIndices 超出計畫的 spot 數（{len(plan_xy)}）")
                continue
            plan_spots, mapping = [v - 1 for v in idx], "indices"
        elif n == len(plan_xy):
            plan_spots, mapping = list(range(n)), "order"
        elif pos:
            plan_spots, mapping = _nearest(np.asarray(pos).reshape(-1, 2), plan_xy), "nearest"
        else:
            why.append(f"{name}：控制點 {i}：spot 數（{n}）跟計畫（{len(plan_xy)}）不同，又沒有位置或索引：對不回計畫")
            continue
        if pos:
            xy = [[pos[2 * s], pos[2 * s + 1]] for s in range(n)]
        else:
            positions_recorded = False
            xy = [[float(plan_xy[s][0]), float(plan_xy[s][1])] if s >= 0 else [0.0, 0.0] for s in plan_spots]
        sizes = _floats(cp.get("ScanSpotSizesDelivered"))
        if len(sizes) == 2 * n:
            fwhm.append(np.asarray(sizes).reshape(-1, 2))
        offsets = _floats(cp.get("ScanSpotTimeOffset"))
        if offsets:
            last_time = max(offsets) if last_time is None else max(last_time, max(offsets))
        layers.append(EnergyLayer(
            nominal_mev=float(energy if energy is not None else pl.nominal_mev), positions_mm=xy,
            meterset=[max(0.0, m) for m in mets], paintings=1, tune_id=tune or pl.tune_id,
            spot_fwhm_mm=[float(v) for v in np.asarray(sizes).reshape(-1, 2).mean(axis=0)] if len(sizes) == 2 * n
            else pl.spot_fwhm_mm, range_shifter=pl.range_shifter, snout_position_mm=pl.snout_position_mm,
            meterset_rate=pl.meterset_rate,
        ))  # fmt: skip
        links.append(LayerLink(plan_layer=k, plan_cp=layer_cps[k] if k < len(layer_cps) else k, plan_spots=plan_spots,
                               mapping=mapping, energy_recorded=energy is not None, reordered=reordered))  # fmt: skip
    if not layers and not why:
        why.append(f"{name}：沒有逐 spot 的 meterset（ScanSpotMetersetsDelivered）：無法重建")
    if why:
        return None, why, info
    if not positions_recorded:
        info.append(f"{name}：記錄沒寫 spot 位置：用計畫的位置（只比得了 meterset）")
    for label, rec, planned in (("機架角", gantry, pb.gantry_deg), ("床角", couch, pb.couch_deg)):
        if rec is not None and abs((rec - planned + 180.0) % 360.0 - 180.0) > ANGLE_TOL_DEG:
            info.append(f"{name}：記錄的{label} {rec:g}° 跟計畫的 {planned:g}° 不同（重建照計畫的幾何）")
    status = _s(item.get("TreatmentTerminationStatus")) or "UNKNOWN"
    if status != "NORMAL":
        code = _s(item.get("TreatmentTerminationCode"))
        info.append(f"{name}：照射結束狀態 {status}（{code}）" if code else f"{name}：照射結束狀態 {status}")
    br = BeamRecord(
        record_sop_uid=sop, number=pb.number, name=name, unit=unit,
        fraction=int(item.CurrentFractionNumber) if item.get("CurrentFractionNumber") is not None else None,
        delivery_type=_s(item.get("TreatmentDeliveryType")) or "TREATMENT", termination_status=status,
        termination_code=_s(item.get("TreatmentTerminationCode")),
        verification_status=_s(item.get("TreatmentVerificationStatus")),
        specified_meterset=_f(item.get("SpecifiedPrimaryMeterset")),
        delivered_meterset=_f(item.get("DeliveredPrimaryMeterset")), gantry_deg=gantry, couch_deg=couch,
        positions_recorded=positions_recorded, layers=layers, links=links,
        spot_fwhm_mm=[float(v) for v in np.concatenate(fwhm).mean(axis=0)] if fwhm else None,
        spot_time_s=None if last_time is None else float(last_time) * 1e-6,
    )  # fmt: skip
    if br.delivered_meterset and abs(br.spot_sum - br.delivered_meterset) > SUM_TOL * br.delivered_meterset:
        info.append(f"{name}：spot 的 meterset 加起來 {br.spot_sum:.4g} 跟 DeliveredPrimaryMeterset "
                    f"{br.delivered_meterset:.4g} 不同")  # fmt: skip
    br.recorded_unit = unit
    if unit != pb.unit and conv is not None:
        br, note = _convert(br, pb.unit, conv)
        info.append(f"{name}：{note}")
    return br, [], info


def _convert(br: BeamRecord, to_unit: str, conv: MuConversion) -> tuple[BeamRecord, str]:
    """記錄的 meterset（每 spot、射束的 specified／delivered）換成 `to_unit`；回 (換過的, 註明)。射束的總量照 spot
    加總換過的比例換（specified 是計畫的總量，層的組成差不多，只是參考）。"""
    layers = []
    rows = []
    sources = set()
    for lay in br.layers:
        f, per, src = conv.factor(lay.nominal_mev, br.unit, to_unit)
        sources.add(src)
        rows.append({"nominal_mev": lay.nominal_mev, "protons_per_mu": per, "source": src})
        layers.append(replace(lay, meterset=[m * f for m in lay.meterset]))
    raw = br.spot_sum
    out = replace(br, layers=layers, unit=to_unit)
    ratio = out.spot_sum / raw if raw > 0 else conv.factor(br.layers[0].nominal_mev, br.unit, to_unit)[0]
    pers = [r["protons_per_mu"] for r in rows]
    source = "beam_model" if sources == {"beam_model"} else "machine" if sources == {"machine"} else "mixed"
    out.conversion = {
        "from": br.unit, "to": to_unit, "source": source,
        "model_id": conv.model.id if conv.model is not None and source != "machine" else None,
        "machine_id": conv.machine_id if source != "beam_model" else None,
        "protons_per_mu": [min(pers), max(pers)], "factor": ratio, "layers": rows,
    }  # fmt: skip
    if br.specified_meterset is not None:
        out.specified_meterset = br.specified_meterset * ratio
    if br.delivered_meterset is not None:
        out.delivered_meterset = br.delivered_meterset * ratio
    lo, hi = min(pers), max(pers)
    per_txt = f"{lo:.4g}" if hi - lo <= 1e-6 * hi else f"{lo:.4g}–{hi:.4g}"
    model_id = conv.model.id if conv.model is not None else ""
    if source == "beam_model":
        by = f"射束模型 {model_id}"
    elif source == "machine":
        by = f"機器設定檔 {conv.machine_id}"
    else:
        by = f"射束模型 {model_id}，範圍外的層用機器設定檔 {conv.machine_id}"
    return out, f"記錄的單位 {br.unit} 換成計畫的 {to_unit}：每 MU 質子數 {per_txt}（{by}，每一層照它的能量）"


def _nearest(rec: np.ndarray, plan: np.ndarray) -> list[int]:
    """記錄的每個 spot → 最近的計畫 spot（`NEAREST_SPOT_MM` 內、一對一；先配最近的）；配不到 −1。"""
    d = np.linalg.norm(rec[:, None, :] - plan[None, :, :], axis=2)
    out = [-1] * len(rec)
    used: set[int] = set()
    for flat in np.argsort(d, axis=None):
        r, p = divmod(int(flat), d.shape[1])
        if d[r, p] > NEAREST_SPOT_MM:
            break
        if out[r] >= 0 or p in used:
            continue
        out[r] = p
        used.add(p)
    return out
