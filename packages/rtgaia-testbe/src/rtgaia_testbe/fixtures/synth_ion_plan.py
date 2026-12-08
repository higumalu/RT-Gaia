"""合成的 RT Ion Plan（質子 PBS）—— 零 PHI、完全確定性；放在 `synth_plan` 的水假體病例裡（同一個空間）。

* 兩個側野：機架 90°（病人左）與 270°，等中心在原點（PTV_60 的中心），HFS、2 次。
* 每個射束 8 層，105–140 MeV（每 5 MeV）；spot 在等中心平面 5 mm 格點、半徑 35 mm 的圓裡；深的層權重大
  （像 SOBP 的遠端層）。BeamMeterset 300 MU。
* `variant` 切換研究整理的寫法變體（`IonVariant`）：權重相對／絕對、MU／NP、NumberOfPaintings、range shifter
  （RS57，每層的 RangeShifterSettings）、snout 在射束裡移動、機器名稱。

`write(case, for_uid, sop_uid, variant, name)` 寫進 `case.root / "RP"`，回傳寫出的路徑與每個射束的期望值。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from .synth4d import Case, _base, _save, uid

RT_ION_PLAN_SOP = "1.2.840.10008.5.1.4.1.1.481.8"
ENERGIES_MEV = tuple(105.0 + 5.0 * k for k in range(8))
SPOT_STEP_MM = 5.0
FIELD_RADIUS_MM = 35.0
BEAM_MU = 300.0
PROTONS_PER_MU = 1.0e8
SNOUT_MM = 300.0


@dataclass
class IonVariant:
    weights: str = "absolute"
    """`absolute`：權重就是 meterset（Final ＝ BeamMeterset）；`relative`：Final ＝ 1。"""
    unit: str = "MU"
    paintings: int = 1
    range_shifter: bool = False
    snout_moves: bool = False
    machine: str = "SYNTH-PBS"
    gantries: tuple[float, ...] = (90.0, 270.0)
    extra: dict[str, Any] = field(default_factory=dict)


def spot_grid() -> list[tuple[float, float]]:
    n = int(FIELD_RADIUS_MM // SPOT_STEP_MM)
    pts = []
    for j in range(-n, n + 1):
        for i in range(-n, n + 1):
            x, y = i * SPOT_STEP_MM, j * SPOT_STEP_MM
            if math.hypot(x, y) <= FIELD_RADIUS_MM + 1e-9:
                pts.append((x, y))
    return pts


def layer_shares() -> list[float]:
    """每層佔射束 meterset 的比例：深（高能）的層大。"""
    raw = [1.0 + 0.6 * k for k in range(len(ENERGIES_MEV))]
    return [r / sum(raw) for r in raw]


def _beam(number: int, gantry: float, v: IonVariant) -> tuple[Dataset, float]:
    b = Dataset()
    b.BeamNumber = number
    b.BeamName = f"G{int(gantry):03d}"
    b.BeamType = "STATIC"
    b.RadiationType = "PROTON"
    b.ScanMode = "MODULATED"
    b.TreatmentDeliveryType = "TREATMENT"
    b.TreatmentMachineName = v.machine
    b.Manufacturer = "Synthetic"
    b.PrimaryDosimeterUnit = v.unit
    b.VirtualSourceAxisDistances = [2000.0, 1800.0]
    snout = Dataset()
    snout.SnoutID = "SNOUT-M"
    b.SnoutSequence = Sequence([snout])
    b.NumberOfWedges = 0
    b.NumberOfCompensators = 0
    b.NumberOfBoli = 0
    b.NumberOfBlocks = 0
    b.NumberOfRangeShifters = 1 if v.range_shifter else 0
    if v.range_shifter:
        rs = Dataset()
        rs.RangeShifterNumber = 1
        rs.RangeShifterID = "RS57"
        rs.RangeShifterType = "BINARY"
        b.RangeShifterSequence = Sequence([rs])
    b.NumberOfLateralSpreadingDevices = 0
    b.NumberOfRangeModulators = 0
    b.PatientSupportType = "TABLE"
    meterset = BEAM_MU if v.unit == "MU" else BEAM_MU * PROTONS_PER_MU
    final = meterset if v.weights == "absolute" else 1.0
    spots = spot_grid()
    cps = []
    cum = 0.0
    for k, (energy, share) in enumerate(zip(ENERGIES_MEV, layer_shares(), strict=True)):
        layer_w = final * share
        weights = [layer_w / len(spots)] * len(spots)
        for half in (0, 1):
            cp = Dataset()
            cp.ControlPointIndex = len(cps)
            cp.NominalBeamEnergy = energy
            cp.CumulativeMetersetWeight = cum if half == 0 else cum + layer_w
            cp.ScanSpotTuneID = "3.0"
            cp.NumberOfScanSpotPositions = len(spots)
            cp.ScanSpotPositionMap = [c for p in spots for c in p]
            cp.ScanSpotMetersetWeights = weights if half == 0 else [0.0] * len(spots)
            cp.ScanningSpotSize = [8.0, 8.0]
            cp.NumberOfPaintings = v.paintings
            if len(cps) == 0:
                cp.GantryAngle = gantry
                cp.GantryRotationDirection = "NONE"
                cp.BeamLimitingDeviceAngle = 0.0
                cp.PatientSupportAngle = 0.0
                cp.PatientSupportRotationDirection = "NONE"
                cp.IsocenterPosition = [0.0, 0.0, 0.0]
                cp.TableTopPitchAngle = 0.0
                cp.TableTopRollAngle = 0.0
            if len(cps) == 0 or (v.snout_moves and half == 0):
                cp.SnoutPosition = SNOUT_MM + (20.0 * k if v.snout_moves else 0.0)
            if v.range_shifter and half == 0:
                st = Dataset()
                st.ReferencedRangeShifterNumber = 1
                st.RangeShifterSetting = "IN"
                st.IsocenterToRangeShifterDistance = 250.0
                st.RangeShifterWaterEquivalentThickness = 57.0
                cp.RangeShifterSettingsSequence = Sequence([st])
            cps.append(cp)
        cum += layer_w
    b.IonControlPointSequence = Sequence(cps)
    b.NumberOfControlPoints = len(cps)
    b.FinalCumulativeMetersetWeight = final
    b.ReferencedPatientSetupNumber = 1
    return b, meterset


def write(case: Case, for_uid: str, sop_uid: str, variant: IonVariant | None = None,
          name: str = "RP.synthPBS.dcm") -> tuple[Path, dict[str, Any]]:  # fmt: skip
    v = variant or IonVariant()
    ds = _base(case, sop_class=RT_ION_PLAN_SOP, sop_uid=sop_uid, modality="RTPLAN",
               series_uid=uid(f"ionplan-series-{name}", case.case_id), series_number=902,
               description="synth proton PBS plan", for_uid=for_uid)  # fmt: skip
    ds.RTPlanLabel = "SYNTH-PBS"
    ds.RTPlanName = "synth PBS"
    ds.RTPlanGeometry = "PATIENT"
    setup = Dataset()
    setup.PatientSetupNumber = 1
    setup.PatientPosition = "HFS"
    ds.PatientSetupSequence = Sequence([setup])
    ref = Dataset()
    ref.DoseReferenceNumber = 1
    ref.DoseReferenceUID = uid("ionplan-doseref", case.case_id)
    ref.DoseReferenceStructureType = "VOLUME"
    ref.DoseReferenceType = "TARGET"
    ref.TargetPrescriptionDose = 60.0
    ds.DoseReferenceSequence = Sequence([ref])
    beams, metersets = [], []
    for i, g in enumerate(v.gantries, start=1):
        b, m = _beam(i, g, v)
        beams.append(b)
        metersets.append(m)
    ds.IonBeamSequence = Sequence(beams)
    fg = Dataset()
    fg.FractionGroupNumber = 1
    fg.NumberOfFractionsPlanned = 2
    fg.NumberOfBeams = len(beams)
    refs = []
    for i, m in enumerate(metersets, start=1):
        rb = Dataset()
        rb.ReferencedBeamNumber = i
        rb.BeamMeterset = m
        refs.append(rb)
    fg.ReferencedBeamSequence = Sequence(refs)
    ds.FractionGroupSequence = Sequence([fg])
    path = case.root / "RP" / name
    _save(ds, path)
    return path, {"spots_per_layer": len(spot_grid()), "layers": len(ENERGIES_MEV), "meterset": metersets[0],
                  "unit": v.unit, "beams": len(beams)}  # fmt: skip
