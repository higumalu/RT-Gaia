"""IMPT 的建議計畫存成 RT Ion Plan（DICOM PS3.3 C.8.8.25，SOP 1.2.840.10008.5.1.4.1.1.481.8；實驗用）。

* 檔頭、處方、參照的 RTSTRUCT、實驗用與未核可的標示都跟光子的 `rtplan_export.build_rtplan` 一樣（共用那一段）。
* `IonBeamSequence`：PROTON、`ScanMode` MODULATED、射束的單位（IMPT 是 MU；NP 照寫）、`VirtualSourceAxisDistances`、
  `SnoutSequence`、`RangeShifterSequence`（BINARY）；沒有擋塊、補償器、射程調制器。
* 每個能量層一對控制點（C.8.8.25.7）：第一點有 `ScanSpotPositionMap`、`ScanSpotMetersetWeights`（絕對 MU：
  `FinalCumulativeMetersetWeight` ＝ `BeamMeterset`，IHE-RO TPPC-ION 的寫法）、`ScanningSpotSize`（FWHM）、
  `NumberOfPaintings` 1、range shifter 的設定（IN、到等中心的距離、WET）；第二點同樣的能量、權重全 0。
* 跟 `rtgaia_dosecalc.proton.ion_plan.read_ion_plan` 讀得回來、`plan_check` 檢查得過（測試會讀回比對）。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from pydicom.dataset import Dataset, FileDataset
from pydicom.sequence import Sequence
from pydicom.uid import UID

from .rtplan_export import _ds, build_rtplan

RT_ION_PLAN_SOP_CLASS = UID("1.2.840.10008.5.1.4.1.1.481.8")


def build_rt_ion_plan(
    *,
    delivery: Any,
    frame_of_reference_uid: str,
    study_uid: str,
    prescription: list[dict[str, Any]],
    label: str = "RTG-IMPT",
    name: str = "RT-Gaia suggested IMPT",
    structure_set_sop_uid: str = "",
    identity: dict[str, str] | None = None,
    operator: str = "",
    description_extra: str = "",
) -> FileDataset:
    """`delivery` 是 `rtgaia_dosecalc.proton.ion_plan.IonDelivery`（每個 spot 每次的 meterset，單位照射束的 `unit`）。
    `identity` None ＝ 匿名。"""
    ds = build_rtplan(
        delivery=SimpleNamespace(beams=[], fractions=int(delivery.fractions)),
        frame_of_reference_uid=frame_of_reference_uid, study_uid=study_uid, prescription=prescription, label=label,
        name=name,
        structure_set_sop_uid=structure_set_sop_uid, identity=identity, operator=operator,
        description_extra=description_extra,
    )  # fmt: skip
    ds.file_meta.MediaStorageSOPClassUID = RT_ION_PLAN_SOP_CLASS
    ds.SOPClassUID = RT_ION_PLAN_SOP_CLASS
    ds.SeriesDescription = "RT-Gaia suggested ion plan (experimental)"
    del ds.BeamSequence
    position = delivery.beams[0].patient_position if delivery.beams else "HFS"
    ds.PatientSetupSequence[0].PatientPosition = position
    fg = ds.FractionGroupSequence[0]
    fg.NumberOfBeams = len(delivery.beams)
    refs = []
    for b in delivery.beams:
        rb = Dataset()
        rb.ReferencedBeamNumber = int(b.number)
        rb.BeamMeterset = _ds(float(b.beam_meterset))
        refs.append(rb)
    fg.ReferencedBeamSequence = Sequence(refs)
    ds.IonBeamSequence = Sequence([_ion_beam(b) for b in delivery.beams])
    return ds


def _ion_beam(b: Any) -> Dataset:
    bd = Dataset()
    bd.BeamNumber = int(b.number)
    bd.BeamName = str(b.name)[:64]
    bd.BeamDescription = "RT-Gaia suggested plan (experimental)"
    bd.BeamType = "STATIC"
    bd.RadiationType = "PROTON"
    bd.ScanMode = "MODULATED"
    bd.TreatmentMachineName = (b.machine or "RT-Gaia")[:16]
    bd.Manufacturer = "RT-Gaia"
    bd.PrimaryDosimeterUnit = str(getattr(b, "unit", "") or "MU").upper()  # IMPT 一律 MU；NP 的計畫照原單位寫
    bd.TreatmentDeliveryType = "TREATMENT"
    bd.VirtualSourceAxisDistances = [float(v) for v in b.virtual_sad_mm]
    snout = Dataset()
    snout.SnoutID = b.snout_id or "SNOUT"
    bd.SnoutSequence = Sequence([snout])
    bd.NumberOfWedges = 0
    bd.NumberOfCompensators = 0
    bd.NumberOfBoli = 0
    bd.NumberOfBlocks = 0
    bd.NumberOfRangeModulators = 0
    bd.NumberOfLateralSpreadingDevices = 0
    shifters = list(b.range_shifters or [])
    bd.NumberOfRangeShifters = len(shifters)
    if shifters:
        seq = []
        for r in shifters:
            d = Dataset()
            d.RangeShifterNumber = int(r.get("number") or 1)
            d.RangeShifterID = str(r.get("id") or "")
            d.RangeShifterType = str(r.get("type") or "BINARY")
            seq.append(d)
        bd.RangeShifterSequence = Sequence(seq)
    bd.PatientSupportType = "TABLE"
    bd.ReferencedPatientSetupNumber = 1
    total = float(b.beam_meterset)
    bd.FinalCumulativeMetersetWeight = _ds(total)
    cps = []
    cum = 0.0
    for lay in b.layers:
        w = [float(v) for v in lay.meterset]
        pos = [float(c) for p in lay.positions_mm for c in p]
        layer_sum = sum(w)
        for half in (0, 1):
            c = Dataset()
            c.ControlPointIndex = len(cps)
            c.NominalBeamEnergy = _ds(float(lay.nominal_mev))
            c.CumulativeMetersetWeight = _ds(min(total, cum if half == 0 else cum + layer_sum))
            if lay.tune_id:
                c.ScanSpotTuneID = str(lay.tune_id)[:16]
            c.NumberOfScanSpotPositions = len(w)
            c.ScanSpotPositionMap = pos
            c.ScanSpotMetersetWeights = w if half == 0 else [0.0] * len(w)
            if lay.spot_fwhm_mm:
                c.ScanningSpotSize = [float(v) for v in lay.spot_fwhm_mm]
            c.NumberOfPaintings = int(lay.paintings or 1)
            if not cps:
                c.GantryAngle = _ds(float(b.gantry_deg))
                c.GantryRotationDirection = "NONE"
                c.BeamLimitingDeviceAngle = _ds(float(b.collimator_deg))
                c.BeamLimitingDeviceRotationDirection = "NONE"
                c.PatientSupportAngle = _ds(float(b.couch_deg))
                c.PatientSupportRotationDirection = "NONE"
                c.TableTopPitchAngle = 0.0
                c.TableTopPitchRotationDirection = "NONE"
                c.TableTopRollAngle = 0.0
                c.TableTopRollRotationDirection = "NONE"
                c.IsocenterPosition = [_ds(float(v)) for v in b.isocenter_lps]
                if lay.snout_position_mm is not None:
                    c.SnoutPosition = float(lay.snout_position_mm)
            rs = lay.range_shifter
            if half == 0 and (rs or shifters):
                st = Dataset()
                st.ReferencedRangeShifterNumber = int((rs or {}).get("number") or 1)
                st.RangeShifterSetting = "IN" if rs else "OUT"
                if rs:
                    if rs.get("isocenter_distance_mm") is not None:
                        st.IsocenterToRangeShifterDistance = float(rs["isocenter_distance_mm"])
                    if rs.get("wet_mm") is not None:
                        st.RangeShifterWaterEquivalentThickness = float(rs["wet_mm"])
                c.RangeShifterSettingsSequence = Sequence([st])
            cps.append(c)
        cum += layer_sum
    bd.IonControlPointSequence = Sequence(cps)
    bd.NumberOfControlPoints = len(cps)
    return bd
