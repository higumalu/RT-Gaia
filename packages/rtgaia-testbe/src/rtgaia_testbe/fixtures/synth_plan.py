"""劑量計算用的合成計畫 —— 零 PHI、完全確定性。

用法：``uv run python -m rtgaia_testbe.fixtures.synth_plan --out data/test_plan``

* CT：空氣裡一塊水（左右 260 mm、前後 180 mm、上下 180 mm），右側（病人右 ＝ LPS −x）有一塊肺（−700 HU），
  中線後方有一根骨（1000 HU）。2 × 2 × 3 mm。
* RTPLAN「SYNTH-6X」：HFS、等中心在原點、2 次；6 MV、Millennium 120 的葉片邊界（中間 40 片 5 mm、兩邊各 10 片 10 mm）
  * 1「AP」：機架 0°，jaw ±50 mm，MLC 開到 ±50 mm（靜態）
  * 2「LAT」：機架 90°（射源在病人左），jaw X ±40、Y ±60，MLC 圍成半徑 40 mm 的圓
  * 3「ARC」：VMAT 181° → 179° 順時針，61 個控制點，jaw ±60，MLC 開口寬度隨機架角變（測內插）
  * MU 200／150／400
* RTDOSE「synth TPS dose」：PLAN、引用這份計畫 —— 只是等中心的一顆高斯（峰值 20 Gy、σ 20 mm、4 mm 網格），
  **不是**這份計畫的劑量；給「重算劑量 → 跟 TPS 比對」的流程用（γ 的數值沒有意義）。
* （`electron=True`）結構多一個 `PTV_E`（前方淺層、半徑 10 mm 的球）；RTPLAN「SYNTH-E9」：9 MeV 電子、機架 0°、
  等中心在前方水面 (0, −90, 0)（SSD 100）、施源器「A10」、圓形 cutout 半徑 30 mm（等中心平面）、200 MU、2 次。
* （`ion=True`）RT Ion Plan「SYNTH-PBS」：質子 PBS 兩個側野（`synth_ion_plan`）；RTDOSE「synth TPS proton dose」：
  PLAN、EFFECTIVE（Gy(RBE)）、引用這份 Ion Plan —— 等中心半徑 35 mm 的平頂球（6 Gy(RBE)、邊緣 3 mm 跌落），同樣
  **不是**這份計畫算出來的劑量，給質子驗算報告與觸發評估的流程用；CT「synth verification CT」：同一個空間，肺
  （G270 的路徑）整塊變成水（積液／塌陷）：G270 的射程短約 56 mm，只有它照得到的靶區那一側劑量明顯不足。
* （`brachy=True`）近接治療 RT Plan「SYNTH-HDR」：HDR Ir-192 的 tandem ＋ 兩個 ovoid（`synth_brachy_plan`）；
  RTDOSE「synth TPS brachy dose」：PLAN、引用這份計畫 —— RT-Gaia 的 TG-43 1D 在 2 mm 網格上算的（不是獨立的 TPS）。
* RTSTRUCT「synth plan RS」（逆向計畫的條件與評估用）：`PTV_60`（等中心半徑 30 mm 的球）、`SpinalCord`（中線後方
  y ＝ 70 mm、半徑 6 mm 的圓柱，|z| ≤ 80）、`Lt Parotid`（(60, 0, 40) 半徑 10 mm 的球）、`BODY`（半徑 88 mm 的圓柱，
  |z| ≤ 85 —— 水塊裡面）。

`expected.json` 寫計畫、CT、TPS 劑量的 UID、射束、分次。
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import numpy as np
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from .synth4d import Case, Geom, _base, _save, _write_ct_series, uid

RTPLAN_SOP = "1.2.840.10008.5.1.4.1.1.481.5"
FRACTIONS = 2
ISO = (0.0, 0.0, 0.0)
ION_TPS_PEAK_GY = 6.0
GEOM = Geom(size=(160, 120, 60), spacing=(2.0, 2.0, 3.0), origin=(-159.0, -119.0, -88.5))
WATER_HALF = (130.0, 90.0, 90.0)
LUNG = ((-120.0, -60.0), (-40.0, 40.0))  # x、y 範圍（mm）
BONE = ((-10.0, 10.0), (40.0, 60.0))
MU = {1: 200.0, 2: 150.0, 3: 400.0}


def leaf_boundaries() -> list[float]:
    """Millennium 120：−200 … −100 每 10 mm、−100 … 100 每 5 mm、100 … 200 每 10 mm（61 個邊界、60 對）。"""
    out = [float(v) for v in range(-200, -100, 10)]
    out += [float(v) for v in range(-100, 100, 5)]
    out += [float(v) for v in range(100, 201, 10)]
    return out


def _hu(k: int) -> np.ndarray:
    x, y, z = GEOM.world(k)
    hu = np.full(x.shape, -1000.0)
    water = (np.abs(x) <= WATER_HALF[0]) & (np.abs(y) <= WATER_HALF[1]) & (np.abs(z) <= WATER_HALF[2])
    hu[water] = 0.0
    lung = water & (x >= LUNG[0][0]) & (x <= LUNG[0][1]) & (y >= LUNG[1][0]) & (y <= LUNG[1][1])
    hu[lung] = -700.0
    bone = water & (x >= BONE[0][0]) & (x <= BONE[0][1]) & (y >= BONE[1][0]) & (y <= BONE[1][1])
    hu[bone] = 1000.0
    return hu


def _hu_verification(k: int) -> np.ndarray:
    """驗證 CT：肺（−700 HU）整塊變成水 —— 兩個對穿野補不回來的變化：G270 穿過肺，水等效厚度多約 56 mm，射程
    停在靶區中間；靶區靠 G270 那一側（G090 的射程本來就到不了）只剩 G090 的低劑量，D95 降一成多。
    （入射面多 10–30 mm 的水只讓 D95 降 1% 以內：那一側靠另一野的平台劑量，對射程不敏感。）"""
    hu = _hu(k)
    hu[hu == -700.0] = 0.0
    return hu


def _mlc_open(bounds: list[float], half_x: float, half_y: float) -> tuple[list[float], list[float]]:
    a, b = [], []
    for lo, hi in zip(bounds, bounds[1:], strict=False):
        mid = (lo + hi) / 2
        if abs(mid) < half_y:
            a.append(-half_x)
            b.append(half_x)
        else:
            a.append(0.0)
            b.append(0.0)
    return a, b


def _mlc_circle(bounds: list[float], r: float) -> tuple[list[float], list[float]]:
    a, b = [], []
    for lo, hi in zip(bounds, bounds[1:], strict=False):
        mid = (lo + hi) / 2
        w = math.sqrt(max(0.0, r * r - mid * mid))
        a.append(-round(w, 2))
        b.append(round(w, 2))
    return a, b


def _devices(bounds: list[float]) -> Sequence:
    seq = []
    for kind, n in (("ASYMX", 1), ("ASYMY", 1), ("MLCX", len(bounds) - 1)):
        d = Dataset()
        d.RTBeamLimitingDeviceType = kind
        d.NumberOfLeafJawPairs = n
        if kind == "MLCX":
            d.LeafPositionBoundaries = bounds
        seq.append(d)
    return Sequence(seq)


def _positions(jx: tuple[float, float], jy: tuple[float, float], mlc: tuple[list[float], list[float]]) -> Sequence:
    out = []
    for kind, values in (("ASYMX", list(jx)), ("ASYMY", list(jy)), ("MLCX", mlc[0] + mlc[1])):
        p = Dataset()
        p.RTBeamLimitingDeviceType = kind
        p.LeafJawPositions = values
        out.append(p)
    return Sequence(out)


def _beam(number: int, name: str, cps: list[dict], bounds: list[float], arc: bool) -> Dataset:
    b = Dataset()
    b.BeamNumber = number
    b.BeamName = name
    b.BeamType = "DYNAMIC" if arc else "STATIC"
    b.RadiationType = "PHOTON"
    b.TreatmentDeliveryType = "TREATMENT"
    b.TreatmentMachineName = "SYNTH-TB"
    b.Manufacturer = "Synthetic"
    b.PrimaryDosimeterUnit = "MU"
    b.SourceAxisDistance = 1000.0
    b.BeamLimitingDeviceSequence = _devices(bounds)
    b.NumberOfWedges = 0
    b.NumberOfCompensators = 0
    b.NumberOfBoli = 0
    b.NumberOfBlocks = 0
    fm = Dataset()
    fm.FluenceMode = "STANDARD"
    b.PrimaryFluenceModeSequence = Sequence([fm])
    b.FinalCumulativeMetersetWeight = 1.0
    b.NumberOfControlPoints = len(cps)
    seq = []
    for i, c in enumerate(cps):
        cp = Dataset()
        cp.ControlPointIndex = i
        cp.CumulativeMetersetWeight = c["weight"]
        if i == 0:
            cp.NominalBeamEnergy = 6.0
            cp.DoseRateSet = 600.0
            cp.GantryRotationDirection = "CW" if arc else "NONE"
            cp.BeamLimitingDeviceAngle = 0.0
            cp.BeamLimitingDeviceRotationDirection = "NONE"
            cp.PatientSupportAngle = 0.0
            cp.PatientSupportRotationDirection = "NONE"
            cp.TableTopEccentricAngle = 0.0
            cp.TableTopPitchAngle = 0.0
            cp.TableTopRollAngle = 0.0
            cp.IsocenterPosition = list(ISO)
        if i == 0 or arc:
            cp.GantryAngle = c["gantry"]
        if i == 0 or "mlc" in c:
            cp.BeamLimitingDevicePositionSequence = _positions(c["jx"], c["jy"], c["mlc"])
        seq.append(cp)
    b.ControlPointSequence = Sequence(seq)
    b.ReferencedPatientSetupNumber = 1
    return b


def _plan(case: Case, for_uid: str, plan_sop: str) -> None:
    ds = _base(
        case,
        sop_class=RTPLAN_SOP,
        sop_uid=plan_sop,
        modality="RTPLAN",
        series_uid=uid("plan-series", case.case_id),
        series_number=900,
        description="synth 6X plan",
        for_uid=for_uid,
    )
    ds.RTPlanLabel = "SYNTH-6X"
    ds.RTPlanName = "synth 6X"
    ds.RTPlanGeometry = "PATIENT"
    setup = Dataset()
    setup.PatientSetupNumber = 1
    setup.PatientPosition = "HFS"
    ds.PatientSetupSequence = Sequence([setup])
    bounds = leaf_boundaries()
    ap = _mlc_open(bounds, 50.0, 50.0)
    lat = _mlc_circle(bounds, 40.0)
    beams = [
        _beam(
            1,
            "AP",
            [
                {"weight": 0.0, "gantry": 0.0, "jx": (-50.0, 50.0), "jy": (-50.0, 50.0), "mlc": ap},
                {"weight": 1.0, "gantry": 0.0},
            ],
            bounds,
            False,
        ),
        _beam(
            2,
            "LAT",
            [
                {"weight": 0.0, "gantry": 90.0, "jx": (-40.0, 40.0), "jy": (-60.0, 60.0), "mlc": lat},
                {"weight": 1.0, "gantry": 90.0},
            ],
            bounds,
            False,
        ),
    ]
    arc_cps = []
    n = 61
    for i in range(n):
        gantry = (181.0 + i * 358.0 / (n - 1)) % 360.0
        half = 20.0 + 15.0 * (1 + math.sin(math.radians(i * 12)))  # 20–50 mm
        arc_cps.append(
            {
                "weight": i / (n - 1),
                "gantry": round(gantry, 3),
                "jx": (-60.0, 60.0),
                "jy": (-60.0, 60.0),
                "mlc": _mlc_open(bounds, half, 40.0),
            }
        )
    beams.append(_beam(3, "ARC", arc_cps, bounds, True))
    ds.BeamSequence = Sequence(beams)
    fg = Dataset()
    fg.FractionGroupNumber = 1
    fg.NumberOfFractionsPlanned = FRACTIONS
    fg.NumberOfBeams = len(beams)
    refs = []
    for number in (1, 2, 3):
        rb = Dataset()
        rb.ReferencedBeamNumber = number
        rb.BeamMeterset = MU[number]
        refs.append(rb)
    fg.ReferencedBeamSequence = Sequence(refs)
    ds.FractionGroupSequence = Sequence([fg])
    _save(ds, case.root / "RP" / "RP.synth6x.dcm")


ELECTRON_MU = 200.0
ELECTRON_TARGET = (0.0, -72.0, 40.0)
ELECTRON_TARGET_RADIUS_MM = 10.0
"""（`electron=True`）前方淺層的 target `PTV_E`：離前方水面（y ＝ −90）8–28 mm（電子正向計畫的測試用）。"""
ELECTRON_ISO = (0.0, -WATER_HALF[1], 0.0)
CUTOUT_RADIUS_MM = 30.0


def _electron_plan(case: Case, for_uid: str, plan_sop: str) -> None:
    ds = _base(
        case,
        sop_class=RTPLAN_SOP,
        sop_uid=plan_sop,
        modality="RTPLAN",
        series_uid=uid("eplan-series", case.case_id),
        series_number=901,
        description="synth 9 MeV electron plan",
        for_uid=for_uid,
    )
    ds.RTPlanLabel = "SYNTH-E9"
    ds.RTPlanName = "synth E9"
    ds.RTPlanGeometry = "PATIENT"
    setup = Dataset()
    setup.PatientSetupNumber = 1
    setup.PatientPosition = "HFS"
    ds.PatientSetupSequence = Sequence([setup])
    b = Dataset()
    b.BeamNumber = 1
    b.BeamName = "E9"
    b.BeamType = "STATIC"
    b.RadiationType = "ELECTRON"
    b.TreatmentDeliveryType = "TREATMENT"
    b.TreatmentMachineName = "SYNTH-TB"
    b.PrimaryDosimeterUnit = "MU"
    b.SourceAxisDistance = 1000.0
    devices = []
    for kind in ("ASYMX", "ASYMY"):
        d = Dataset()
        d.RTBeamLimitingDeviceType = kind
        d.NumberOfLeafJawPairs = 1
        devices.append(d)
    b.BeamLimitingDeviceSequence = Sequence(devices)  # 施源器決定 jaw 的位置；電子的開口看 cutout
    b.NumberOfWedges = 0
    b.NumberOfCompensators = 0
    b.NumberOfBoli = 0
    app = Dataset()
    app.ApplicatorID = "A10"
    app.ApplicatorType = "ELECTRON_SQUARE"
    b.ApplicatorSequence = Sequence([app])
    blk = Dataset()
    blk.BlockTrayID = "CUT1"
    blk.SourceToBlockTrayDistance = 937.0  # 板掛在托架下面（PATIENT_SIDE）13 mm → 下緣 950 mm
    blk.BlockType = "APERTURE"
    blk.BlockDivergence = "PRESENT"
    blk.BlockMountingPosition = "PATIENT_SIDE"
    blk.BlockNumber = 1
    blk.MaterialID = "CERROBEND"
    blk.BlockThickness = 13.0
    n = 36
    blk.BlockNumberOfPoints = n
    pts: list[float] = []
    for i in range(n):
        a = 2 * math.pi * i / n
        pts += [round(CUTOUT_RADIUS_MM * math.cos(a), 3), round(CUTOUT_RADIUS_MM * math.sin(a), 3)]
    blk.BlockData = pts
    b.NumberOfBlocks = 1
    b.BlockSequence = Sequence([blk])
    b.FinalCumulativeMetersetWeight = 1.0
    b.NumberOfControlPoints = 2
    seq = []
    for i in range(2):
        cp = Dataset()
        cp.ControlPointIndex = i
        cp.CumulativeMetersetWeight = float(i)
        if i == 0:
            cp.NominalBeamEnergy = 9.0
            cp.GantryAngle = 0.0
            cp.GantryRotationDirection = "NONE"
            cp.BeamLimitingDeviceAngle = 0.0
            cp.PatientSupportAngle = 0.0
            cp.TableTopPitchAngle = 0.0
            cp.TableTopRollAngle = 0.0
            cp.IsocenterPosition = list(ELECTRON_ISO)
            cp.SourceToSurfaceDistance = 1000.0
            jaws = []
            for kind in ("ASYMX", "ASYMY"):
                p = Dataset()
                p.RTBeamLimitingDeviceType = kind
                p.LeafJawPositions = [-100.0, 100.0]
                jaws.append(p)
            cp.BeamLimitingDevicePositionSequence = Sequence(jaws)
        seq.append(cp)
    b.ControlPointSequence = Sequence(seq)
    b.ReferencedPatientSetupNumber = 1
    ds.BeamSequence = Sequence([b])
    fg = Dataset()
    fg.FractionGroupNumber = 1
    fg.NumberOfFractionsPlanned = FRACTIONS
    fg.NumberOfBeams = 1
    rb = Dataset()
    rb.ReferencedBeamNumber = 1
    rb.BeamMeterset = ELECTRON_MU
    fg.ReferencedBeamSequence = Sequence([rb])
    ds.FractionGroupSequence = Sequence([fg])
    _save(ds, case.root / "RP" / "RP.synthE9.dcm")


def build_plan(root: Path, electron: bool = False, ion: bool = False, brachy: bool = False) -> Case:
    case = Case(
        case_id="plan6x",
        title="水假體（肺、骨）＋ 6X 計畫（AP、LAT、VMAT）",
        modality="CT",
        pattern="dose calculation",
        source=["PS3.3 C.8.8.14 RT Beams Module"],
        root=root,
    )
    case.patient_id = "SYNPLAN-1"
    for_uid = uid("for", case.case_id)
    ct = _write_ct_series(
        case,
        key="ct",
        number=1,
        description="synth plan CT",
        for_uid=for_uid,
        values=_hu,
        image_type=["ORIGINAL", "PRIMARY", "AXIAL"],
        geom=GEOM,
        role="ct",
    )
    plan_sop = uid("plan-sop", case.case_id)
    _plan(case, for_uid, plan_sop)
    from .synth4d import _sphere_at, _write_rtstruct

    def cylinder(cx: float, cy: float, r: float, half_z: float):  # type: ignore[no-untyped-def]
        return lambda z: (cx, cy, z, r) if abs(z) <= half_z else None

    rs = _write_rtstruct(
        case, ct, for_uid=for_uid, key="rs", label="synth plan RS",
        rois=[
            ("PTV_60", "PTV", (255, 0, 0), _sphere_at(ISO, 30.0)),
            ("SpinalCord", "ORGAN", (255, 255, 0), cylinder(0.0, 70.0, 6.0, 80.0)),
            ("Lt Parotid", "ORGAN", (0, 255, 255), _sphere_at((60.0, 0.0, 40.0), 10.0)),
            ("BODY", "EXTERNAL", (0, 255, 0), cylinder(0.0, 0.0, 88.0, 85.0)),
            *([("PTV_E", "PTV", (255, 128, 0), _sphere_at(ELECTRON_TARGET, ELECTRON_TARGET_RADIUS_MM))]
              if electron else []),
        ],
    )  # fmt: skip
    from .synth_beams import _dose, beam_counts

    tps = _dose(
        case, for_uid=for_uid, plan_sop=plan_sop, key="tps", description="synth TPS dose", summation="PLAN",
        counts=beam_counts(20.0, (0.0, 0.0, 0.0)), beam=None, number=3,
    )  # fmt: skip
    case.expected = {
        "plan_sop_instance_uid": plan_sop,
        "plan_series_instance_uid": uid("plan-series", case.case_id),
        "ct_series_instance_uid": ct.series_uid,
        "tps_dose_series_instance_uid": tps,
        "rtstruct_series_instance_uid": rs,
        "frame_of_reference_uid": for_uid,
        "beams": [1, 2, 3],
        "mu": MU,
        "fractions": FRACTIONS,
    }
    if ion:
        from .synth_ion_plan import write as write_ion

        ion_sop = uid("ionplan-sop", case.case_id)
        from .synth_beams import sobp_counts
        from .synth_ion_plan import RT_ION_PLAN_SOP

        write_ion(case, for_uid, ion_sop)
        case.expected["ion_plan_sop_instance_uid"] = ion_sop
        verif = _write_ct_series(
            case, key="vct", number=5, description="synth verification CT", for_uid=for_uid, values=_hu_verification,
            image_type=["ORIGINAL", "PRIMARY", "AXIAL"], geom=GEOM, role="ct", series_time="120000",
        )  # fmt: skip
        case.expected["verification_ct_series_instance_uid"] = verif.series_uid
        case.expected["ion_tps_dose_series_instance_uid"] = _dose(
            case, for_uid=for_uid, plan_sop=ion_sop, key="tps-ion", description="synth TPS proton dose",
            summation="PLAN", counts=sobp_counts(ION_TPS_PEAK_GY, 35.0), beam=None, number=4,
            plan_sop_class=RT_ION_PLAN_SOP, dose_type="EFFECTIVE",
        )  # fmt: skip
        case.expected["ion_plan_series_instance_uid"] = uid("ionplan-series-RP.synthPBS.dcm", case.case_id)
    if brachy:
        from .synth_brachy_plan import write as write_brachy
        from .synth_brachy_plan import write_tps_dose

        bplan = uid("brachyplan-sop", case.case_id)
        bpath, bexp = write_brachy(case, for_uid, bplan)
        case.expected["brachy_plan_sop_instance_uid"] = bplan
        case.expected["brachy_plan_series_instance_uid"] = uid("brachy-series", case.case_id, bpath.name)
        case.expected["brachy"] = bexp
        case.expected["brachy_tps_dose_series_instance_uid"] = write_tps_dose(case, for_uid, bplan, bpath)
    if electron:
        eplan = uid("eplan-sop", case.case_id)
        _electron_plan(case, for_uid, eplan)
        case.expected["electron_plan_sop_instance_uid"] = eplan
    return case


def build(out: Path, electron: bool = False, ion: bool = False, brachy: bool = False) -> Case:
    root = out / "plan6x"
    if root.exists():
        import shutil

        shutil.rmtree(root)
    case = build_plan(root, electron, ion, brachy)
    case.write_expected()
    return case


def main() -> None:
    ap = argparse.ArgumentParser(description="劑量計算用的合成計畫（水假體 ＋ 6X 計畫）—— 零 PHI、完全確定性")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    case = build(args.out)
    print(json.dumps({"patient_id": case.patient_id, "root": str(case.root), **case.expected}, ensure_ascii=False))


if __name__ == "__main__":
    main()
