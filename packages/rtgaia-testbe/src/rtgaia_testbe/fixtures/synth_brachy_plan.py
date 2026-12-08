"""合成的近接治療 RT Plan（HDR Ir-192，子宮頸癌的 tandem ＋ 兩個 ovoid 那種排法）—— 零 PHI、完全確定性；放在
`synth_plan` 的水假體病例裡（同一個空間，原點附近都是水：肺在 x < −60 mm、骨在 y 40–60 mm）。

* 射源：Ir-192，型號 `RTG-DEMO-HDR`（對到內建的示範射源資料），參考空氣比釋動能率 40 700 µGy h⁻¹ at 1 m
  （約 10 Ci），參考日期 2026-10-01 12:00；計畫日期 2026-10-15 09:00（衰變 13.875 天，× 0.878）。
* 通道 1「tandem」：x ＝ y ＝ 0，尖端在 z ＝ +30 mm，往 −z 每 5 mm 一個停留位置（11 個），時間 6–16 s。
* 通道 2、3「ovoid」：x ＝ ±20 mm、y ＝ 0，尖端在 z ＝ −15 mm，3 個停留位置（5 mm 一步），每個 10 s。
* 每個停留位置一對控制點（同一個位置，累積時間權重增加）；位置之間權重不變（移動不算時間）；權重是秒
  （Final ＝ ChannelTotalTime）。`ControlPointRelativePosition` 從接頭端量（通道長 1200 mm，尖端最大）。
* 2 個分次。

`BrachyVariant` 切換寫法與不支援的情況（給讀取器的邊界測試）：相對權重、沒有相對位置、PDR、永久植入的種子、
控制點沒有 3D 位置、β 射源的強度單位、MANUAL、移動中照射、射源沒寫強度。

`write(case, for_uid, sop_uid, variant, name)` 寫進 `case.root / "RP"`，回 (路徑, 期望值)。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from .synth4d import Case, _base, _save, uid

RTPLAN_SOP = "1.2.840.10008.5.1.4.1.1.481.5"
RAKR_UGY_H = 40700.0
SOURCE_DATE = ("20261001", "120000")
PLAN_DATE = ("20261015", "090000")
FRACTIONS = 2
CHANNEL_LENGTH_MM = 1200.0
TANDEM = {"x": 0.0, "tip_z": 30.0, "times": [6.0, 8.0, 10.0, 12.0, 14.0, 16.0, 14.0, 12.0, 10.0, 8.0, 6.0]}
OVOID_TIMES = [10.0, 10.0, 10.0]
OVOID_X = (20.0, -20.0)
OVOID_TIP_Z = -15.0
STEP_MM = 5.0


@dataclass
class BrachyVariant:
    weights: str = "seconds"
    """`seconds`：累積權重就是秒（Final ＝ ChannelTotalTime）；`relative`：Final ＝ 1。"""
    relative_positions: bool = True
    treatment_type: str = "HDR"
    """HDR、PDR（每個通道 3 個脈衝）、LDR、MANUAL（不支援）。"""
    seeds: bool = False
    """永久植入的種子（LDR、PERMANENT、I-125、每個種子一個通道一個位置）。"""
    no_3d: bool = False
    strength_units: str = "AIR_KERMA_RATE"
    moving: bool = False
    """tandem 改成射源邊移動邊照射（兩個控制點、位置不同、權重增加）。"""
    no_strength: bool = False


SEED_POSITIONS = [(-10.0, 0.0, -10.0), (10.0, 0.0, -10.0), (0.0, -10.0, 0.0), (0.0, 10.0, 0.0), (0.0, 0.0, 10.0)]
SEED_RAKR = 0.5


def _source(v: BrachyVariant) -> Dataset:
    s = Dataset()
    s.SourceNumber = 1
    s.SourceType = "CYLINDER" if not v.seeds else "LINE"
    s.SourceManufacturer = "RT-Gaia (demo)"
    s.SourceModelID = "RTG-DEMO-HDR" if not v.seeds else "RTG-DEMO-SEED"
    s.ActiveSourceDiameter = 0.6
    s.ActiveSourceLength = 3.5 if not v.seeds else 3.0
    s.SourceIsotopeName = "Ir-192" if not v.seeds else "I-125"
    s.SourceIsotopeHalfLife = 73.83 if not v.seeds else 59.4
    s.SourceStrengthUnits = v.strength_units
    if not v.no_strength:
        s.ReferenceAirKermaRate = RAKR_UGY_H if not v.seeds else SEED_RAKR
    s.SourceStrengthReferenceDate, s.SourceStrengthReferenceTime = SOURCE_DATE
    return s


def _cp(index: int, pos: tuple[float, float, float], weight: float, rel: float | None, v: BrachyVariant) -> Dataset:
    cp = Dataset()
    cp.ControlPointIndex = index
    if rel is not None and v.relative_positions:
        cp.ControlPointRelativePosition = round(rel, 3)
    if not v.no_3d:
        cp.ControlPoint3DPosition = [round(x, 3) for x in pos]
    cp.CumulativeTimeWeight = round(weight, 6)
    return cp


def _channel(number: int, positions: list[tuple[float, float, float]], times: list[float], tip_z: float,
             v: BrachyVariant, applicator: str) -> Dataset:  # fmt: skip
    total = float(sum(times))
    scale = 1.0 / total if v.weights == "relative" and total > 0 else 1.0
    c = Dataset()
    c.ChannelNumber = number
    c.ChannelLength = CHANNEL_LENGTH_MM
    c.ChannelTotalTime = total
    c.SourceMovementType = "STEPWISE" if not v.seeds else "FIXED"
    if v.treatment_type == "PDR":
        c.NumberOfPulses = 3
        c.PulseRepetitionInterval = 3600.0
    c.SourceApplicatorNumber = number
    c.SourceApplicatorID = applicator
    c.SourceApplicatorType = "RIGID" if not v.seeds else "FLEXIBLE"
    c.SourceApplicatorStepSize = STEP_MM
    c.TransferTubeNumber = number
    c.TransferTubeLength = 1000.0
    c.ReferencedSourceNumber = 1
    cps = []
    w = 0.0
    if v.moving and number == 1:
        a, b = positions[0], positions[-1]
        cps.append(_cp(0, a, 0.0, CHANNEL_LENGTH_MM - (tip_z - a[2]), v))
        cps.append(_cp(1, b, total * scale, CHANNEL_LENGTH_MM - (tip_z - b[2]), v))
    else:
        for p, t in zip(positions, times, strict=True):
            rel = CHANNEL_LENGTH_MM - (tip_z - p[2])
            cps.append(_cp(len(cps), p, w, rel, v))
            w += t * scale
            cps.append(_cp(len(cps), p, w, rel, v))
    c.NumberOfControlPoints = len(cps)
    c.FinalCumulativeTimeWeight = round(w if not (v.moving and number == 1) else total * scale, 6)
    c.BrachyControlPointSequence = Sequence(cps)
    return c


def write(case: Case, for_uid: str, sop_uid: str, variant: BrachyVariant | None = None,
          name: str = "RP.synthHDR.dcm") -> tuple[Path, dict[str, Any]]:  # fmt: skip
    v = variant or BrachyVariant()
    ds = _base(
        case, sop_class=RTPLAN_SOP, sop_uid=sop_uid, modality="RTPLAN",
        series_uid=uid("brachy-series", case.case_id, name), series_number=910,
        description="synth HDR brachy plan" if not v.seeds else "synth seed implant", for_uid=for_uid,
    )  # fmt: skip
    ds.RTPlanLabel = "SYNTH-HDR" if not v.seeds else "SYNTH-SEEDS"
    ds.RTPlanName = "synth HDR T&O" if not v.seeds else "synth seeds"
    ds.RTPlanDate, ds.RTPlanTime = PLAN_DATE
    ds.RTPlanGeometry = "PATIENT"
    ds.BrachyTreatmentTechnique = "INTRACAVITARY" if not v.seeds else "PERMANENT"
    ds.BrachyTreatmentType = v.treatment_type if not v.seeds else "LDR"
    machine = Dataset()
    machine.TreatmentMachineName = "SYNTH-HDR-AL" if not v.seeds else "MANUAL-SEEDS"
    machine.Manufacturer = "RT-Gaia (demo)"
    ds.TreatmentMachineSequence = Sequence([machine])
    ds.SourceSequence = Sequence([_source(v)])
    setup = Dataset()
    setup.ApplicationSetupType = "FLETCHER_SUIT" if not v.seeds else "PERINEAL"
    setup.ApplicationSetupNumber = 1
    setup.ApplicationSetupName = "synth tandem and ovoids" if not v.seeds else "synth seeds"
    channels = []
    expected_channels = []
    if v.seeds:
        for i, p in enumerate(SEED_POSITIONS):
            channels.append(_channel(i + 1, [p], [1.0], p[2], v, f"seed {i + 1}"))
            expected_channels.append({"number": i + 1, "dwells": 1, "time_s": 1.0})
    else:
        tz = TANDEM["tip_z"]
        tandem = [(TANDEM["x"], 0.0, tz - STEP_MM * k) for k in range(len(TANDEM["times"]))]
        channels.append(_channel(1, tandem, list(TANDEM["times"]), tz, v, "tandem"))
        expected_channels.append({"number": 1, "dwells": len(tandem), "time_s": float(sum(TANDEM["times"])),
                                  "positions": tandem, "times": list(TANDEM["times"])})  # fmt: skip
        for k, x in enumerate(OVOID_X):
            ov = [(x, 0.0, OVOID_TIP_Z - STEP_MM * j) for j in range(len(OVOID_TIMES))]
            channels.append(_channel(2 + k, ov, list(OVOID_TIMES), OVOID_TIP_Z, v, f"ovoid {'LR'[k]}"))
            expected_channels.append({"number": 2 + k, "dwells": len(ov), "time_s": float(sum(OVOID_TIMES)),
                                      "positions": ov, "times": list(OVOID_TIMES)})  # fmt: skip
    setup.ChannelSequence = Sequence(channels)
    ds.ApplicationSetupSequence = Sequence([setup])
    fg = Dataset()
    fg.FractionGroupNumber = 1
    fg.NumberOfFractionsPlanned = FRACTIONS if not v.seeds else 1
    fg.NumberOfBeams = 0
    fg.NumberOfBrachyApplicationSetups = 1
    ref = Dataset()
    ref.ReferencedBrachyApplicationSetupNumber = 1
    fg.ReferencedBrachyApplicationSetupSequence = Sequence([ref])
    ds.FractionGroupSequence = Sequence([fg])
    path = case.root / "RP" / name
    _save(ds, path)
    return path, {"channels": expected_channels, "fractions": int(fg.NumberOfFractionsPlanned)}


def decay_to_plan_date() -> float:
    """參考日期到計畫日期的衰變（Ir-192，73.83 天）。"""
    days = 13.0 + 21.0 / 24.0
    return float(np.exp(-np.log(2.0) * days / 73.83))


TPS_GRID = {"size": (61, 61, 51), "spacing": 2.0, "origin": (-60.0, -60.0, -45.0)}


def write_tps_dose(case: Case, for_uid: str, plan_sop: str, plan_path: Path, number: int = 6) -> str:
    """「TPS」劑量的佔位：用 RT-Gaia 自己的 TG-43 **1D**（點射源近似）在 2 mm 網格上算這份計畫 —— 跟引擎預設的
    2D 線射源在射源軸附近不同，γ 有意義但不是獨立的 TPS。PLAN、PHYSICAL、引用這份計畫。回 series UID。"""
    from rtgaia_dosecalc.brachy import engine, sources, tg43
    from rtgaia_dosecalc.brachy.brachy_plan import read_brachy_plan
    from rtgaia_geom import Grid

    from .synth4d import AXIAL, RTDOSE_SOP, _pixel_module

    plan, problems = read_brachy_plan(plan_path)
    assert plan is not None, problems
    datasets = {s.number: sources.match_source(s.isotope, s.model_id, s.manufacturer)[0] for s in plan.sources}
    states, _ = engine.source_states(plan, datasets, None)  # type: ignore[arg-type]
    nx, ny, nz = TPS_GRID["size"]
    sp = float(TPS_GRID["spacing"])
    grid = Grid(size=(nx, ny, nz), spacing=(sp, sp, sp), origin=TPS_GRID["origin"],
                direction=(1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0), frame_of_reference_uid=for_uid)  # fmt: skip
    dose = np.zeros((nz, ny, nx))
    for n, dw in engine.dwell_arrays(plan, states).items():
        dose += tg43.dose_on_grid(states[n].dataset, grid, dw, mode="1d", use_gpu=False)[0]
    dose *= plan.fractions
    scale = float(dose.max()) / 4.0e9
    series_uid = uid("dose", case.case_id, "tps-brachy")
    ds = _base(case, sop_class=RTDOSE_SOP, sop_uid=uid("dose-sop", case.case_id, "tps-brachy"), modality="RTDOSE",
               series_uid=series_uid, series_number=number, description="synth TPS brachy dose",
               for_uid=for_uid)  # fmt: skip
    ds.ImageOrientationPatient = list(AXIAL)
    ds.ImagePositionPatient = list(TPS_GRID["origin"])
    ds.PixelSpacing = [sp, sp]
    ds.GridFrameOffsetVector = [k * sp for k in range(nz)]
    ds.NumberOfFrames = nz
    ds.FrameIncrementPointer = 0x3004000C
    ds.DoseUnits = "GY"
    ds.DoseType = "PHYSICAL"
    ds.DoseSummationType = "PLAN"
    _pixel_module(ds, ny, nx)
    ds.BitsAllocated, ds.BitsStored, ds.HighBit = 32, 32, 31
    ds.DoseGridScaling = f"{scale:.10g}"
    ds.PixelData = np.round(dose / scale).astype(np.uint32).tobytes()
    rp = Dataset()
    rp.ReferencedSOPClassUID = RTPLAN_SOP
    rp.ReferencedSOPInstanceUID = plan_sop
    ds.ReferencedRTPlanSequence = Sequence([rp])
    _save(ds, case.root / "RD" / "RD.tps-brachy.dcm")
    case.series.append({"series_instance_uid": series_uid, "description": "synth TPS brachy dose", "role": "rtdose",
                        "summation": "PLAN", "beam": None, "file": "RD/RD.tps-brachy.dcm",
                        "max_gy": float(dose.max())})  # fmt: skip
    return series_uid
