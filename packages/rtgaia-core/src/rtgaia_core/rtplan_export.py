"""逆向計畫的建議計畫存成 RTPLAN（DICOM PS3.3 C.8.8.9–C.8.8.14；實驗用）。

* **一律標示實驗用、未核可**：`ApprovalStatus = UNAPPROVED`、`RTPlanDescription`／`PlanIntent` 寫明是 RT-Gaia 的建議
  計畫、不可直接用於治療；`RTPlanLabel` 以 `RTG-` 開頭。給使用者在臨床 TPS 匯入、參考、重新計算與修改。
* 射束：step-and-shoot 是 `STATIC`（每個開口兩個控制點，同一個形狀、累積 MU 從 m 到 m ＋ w）；弧與 sliding window
  （出束時葉片在動）是 `DYNAMIC`；jaw 用 ASYMX／ASYMY、葉片 MLCX（雙層：MLCX1 ＋ MLCX2，jaw 寫固定主準直器的虛擬值）
  ＋ `LeafPositionBoundaries`；FFF 寫 `PrimaryFluenceModeSequence`（NON_STANDARD／FFF）。
* `FractionGroupSequence`：分次數、每個射束的 `BeamMeterset`（每次 MU）；`DoseReferenceSequence`：每個 target 的
  處方（`TargetPrescriptionDose`；不知道 ROI 號時 `SITE`）。`ReferencedStructureSetSequence`：計畫用的 RTSTRUCT
  （`RTPlanGeometry` PATIENT 時 PS3.3 C.8.8.9 要求一定要有：呼叫端沒有匯入的那一套就另外匯出一份再給 UID）。
* 電子射束（正向計畫）：`ApplicatorSequence`（ID、類型、開口）、cutout 寫成一個 APERTURE 擋塊（BlockData 是等中心平面的
  輪廓、托架距離、材質、厚度）、第一個控制點寫 SSD；jaw 寫開口的外框（實際位置由施源器決定）。
* 跟 `rtgaia_dosecalc.from_rtplan.read_delivery` 讀得回來（測試會讀回比對）。
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.uid import UID, ExplicitVRLittleEndian

from .dicom_uid import IMPLEMENTATION_VERSION_NAME, implementation_class_uid, new_uid
from .rtstruct import ANONYMOUS_IDENTITY, PHI_TAGS

RTPLAN_SOP_CLASS = UID("1.2.840.10008.5.1.4.1.1.481.5")
RTSTRUCT_SOP_CLASS = UID("1.2.840.10008.5.1.4.1.1.481.3")
EXPERIMENTAL_DESCRIPTION = (
    "EXPERIMENTAL: RT-Gaia suggested plan for reference only. Not approved and not for clinical treatment; "
    "recalculate, review and approve in the clinical TPS."
)


def _ds(x: float) -> str:
    s = f"{x:.6g}"
    return s if len(s) <= 16 else f"{x:.8e}"[:16]


def build_rtplan(
    *,
    delivery: Any,
    frame_of_reference_uid: str,
    study_uid: str,
    prescription: list[dict[str, Any]],
    label: str = "RTG-SUGGEST",
    name: str = "RT-Gaia suggested",
    machine: str = "",
    structure_set_sop_uid: str = "",
    identity: dict[str, str] | None = None,
    operator: str = "",
    description_extra: str = "",
) -> FileDataset:
    """`delivery` 是 `rtgaia_dosecalc.delivery.Delivery`（每個射束 step-and-shoot 的控制點）。
    `identity` None ＝ 匿名。"""
    now = dt.datetime.now()
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = RTPLAN_SOP_CLASS
    meta.MediaStorageSOPInstanceUID = new_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    meta.ImplementationClassUID = implementation_class_uid()
    meta.ImplementationVersionName = IMPLEMENTATION_VERSION_NAME
    ds = FileDataset("", {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID = RTPLAN_SOP_CLASS
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.InstanceCreationDate = now.strftime("%Y%m%d")
    ds.InstanceCreationTime = now.strftime("%H%M%S")
    ds.Modality = "RTPLAN"
    ds.Manufacturer = "RT-Gaia"
    ds.ManufacturerModelName = "RT-Gaia (experimental inverse planning)"
    ds.SoftwareVersions = "0.1.0"
    who = identity if identity is not None else ANONYMOUS_IDENTITY
    for tag in PHI_TAGS:
        setattr(ds, tag, who.get(tag, ""))
    ds.StudyInstanceUID = study_uid
    for tag in ("StudyID", "StudyDate", "StudyTime", "StudyDescription", "AccessionNumber", "ReferringPhysicianName"):
        setattr(ds, tag, (identity or {}).get(tag, ""))
    if not ds.StudyDate:
        ds.StudyDate = now.strftime("%Y%m%d")
    if not ds.StudyTime:
        ds.StudyTime = now.strftime("%H%M%S")
    ds.SeriesInstanceUID = new_uid()
    ds.SeriesNumber = 1
    ds.SeriesDescription = "RT-Gaia suggested plan (experimental)"
    ds.InstanceNumber = 1
    ds.OperatorsName = operator[:64]  # RT Series 模組 Type 2：沒有也要寫（空值）
    ds.FrameOfReferenceUID = frame_of_reference_uid
    ds.PositionReferenceIndicator = ""
    # ── RT General Plan ────────────────────────────────────────────────────────
    ds.RTPlanLabel = (label if label.startswith("RTG-") else f"RTG-{label}")[:16]
    ds.RTPlanName = name[:64]
    ds.RTPlanDescription = (EXPERIMENTAL_DESCRIPTION + (f" {description_extra}" if description_extra else ""))[:1024]
    ds.RTPlanDate = now.strftime("%Y%m%d")
    ds.RTPlanTime = now.strftime("%H%M%S")
    ds.PlanIntent = "RESEARCH"
    ds.RTPlanGeometry = "PATIENT"
    ds.ApprovalStatus = "UNAPPROVED"
    if structure_set_sop_uid:
        ref = Dataset()
        ref.ReferencedSOPClassUID = RTSTRUCT_SOP_CLASS
        ref.ReferencedSOPInstanceUID = structure_set_sop_uid
        ds.ReferencedStructureSetSequence = Sequence([ref])
    # ── 處方 ──────────────────────────────────────────────────────────────────
    refs = []
    for i, p in enumerate([p for p in prescription if p.get("dose_gy")], start=1):
        r = Dataset()
        r.DoseReferenceNumber = i
        r.DoseReferenceUID = new_uid()
        # VOLUME 要 Referenced ROI Number（PS3.3 C.8.8.10，Type 1C）：知道參照的 RTSTRUCT 裡的 ROI 號才寫 VOLUME，
        # 否則寫 SITE（臨床部位），結構名在描述裡
        if p.get("roi_number") and structure_set_sop_uid:
            r.DoseReferenceStructureType = "VOLUME"
            r.ReferencedROINumber = int(p["roi_number"])
        else:
            r.DoseReferenceStructureType = "SITE"
        r.DoseReferenceDescription = str(p.get("name") or "")[:64]
        r.DoseReferenceType = "TARGET"
        r.TargetPrescriptionDose = _ds(float(p["dose_gy"]))
        refs.append(r)
    if refs:
        ds.DoseReferenceSequence = Sequence(refs)
    # ── 擺位 ──────────────────────────────────────────────────────────────────
    setup = Dataset()
    setup.PatientSetupNumber = 1
    setup.PatientPosition = delivery.beams[0].patient_position if delivery.beams else "HFS"
    ds.PatientSetupSequence = Sequence([setup])
    # ── 分次 ──────────────────────────────────────────────────────────────────
    fg = Dataset()
    fg.FractionGroupNumber = 1
    fg.NumberOfFractionsPlanned = int(delivery.fractions)
    fg.NumberOfBeams = len(delivery.beams)
    fg.NumberOfBrachyApplicationSetups = 0
    rbs = []
    for b in delivery.beams:
        rb = Dataset()
        rb.ReferencedBeamNumber = int(b.number)
        rb.BeamMeterset = _ds(float(b.mu))
        rbs.append(rb)
    fg.ReferencedBeamSequence = Sequence(rbs)
    ds.FractionGroupSequence = Sequence([fg])
    ds.BeamSequence = Sequence([_beam(b, machine) for b in delivery.beams])
    ds.ApprovalStatus = "UNAPPROVED"
    return ds


def _mlc_devices(b: Any) -> list[tuple[str, list[float]]]:
    """射束的 MLC 裝置與葉片邊界：單層 MLCX；雙層 MLCX1（下層）＋ MLCX2（上層）。"""
    if b.leaf2_boundaries_mm:
        return [("MLCX1", list(b.leaf_boundaries_mm)), ("MLCX2", list(b.leaf2_boundaries_mm))]
    return [("MLCX", list(b.leaf_boundaries_mm))] if b.leaf_boundaries_mm else []


def _moves_while_on(b: Any) -> bool:
    """出束時開口在動（sliding window）：MU 有增加的一段，前後兩個控制點的 jaw 或葉片不一樣。
    step-and-shoot 的開口只在 MU 不變的時候換（同一個累積 MU 的兩個控制點）→ STATIC。"""
    for c0, c1 in zip(b.control_points, b.control_points[1:], strict=False):
        if c1.cumulative_mu - c0.cumulative_mu <= 1e-9:
            continue
        if (c0.mlc_a, c0.mlc_b, c0.mlc2_a, c0.mlc2_b, tuple(c0.jaw_x), tuple(c0.jaw_y)) != (
            c1.mlc_a, c1.mlc_b, c1.mlc2_a, c1.mlc2_b, tuple(c1.jaw_x), tuple(c1.jaw_y)
        ):
            return True
    return False


def _electron(b: Any, bd: Dataset) -> None:
    """電子射束的施源器與 cutout（寫進 `bd`）。"""
    bd.RadiationType = "ELECTRON"
    app = b.applicator or {}
    if app:
        a = Dataset()
        a.ApplicatorID = str(app.get("id") or "")[:16]
        a.ApplicatorType = str(app.get("type") or "ELECTRON_SQUARE")
        if app.get("opening_mm"):
            g = Dataset()
            ox, oy = (float(v) for v in app["opening_mm"])
            circle = app.get("shape") == "circle"
            g.ApplicatorApertureShape = "SYM_CIRCULAR" if circle else ("SYM_SQUARE" if ox == oy else "SYM_RECTANGLE")
            if circle or ox == oy:  # FL：浮點數，不是 DS 字串
                g.ApplicatorOpening = ox
            else:
                g.ApplicatorOpeningX = ox
                g.ApplicatorOpeningY = oy
            a.ApplicatorGeometrySequence = Sequence([g])
        bd.ApplicatorSequence = Sequence([a])
    cut = b.cutout or {}
    if b.aperture_mm and (cut or not app.get("defines_aperture")):
        k = Dataset()
        k.BlockTrayID = "CUTOUT"
        if cut.get("tray_mm"):
            k.SourceToBlockTrayDistance = _ds(float(cut["tray_mm"]))
        k.BlockType = "APERTURE"
        k.BlockDivergence = "PRESENT" if cut.get("divergent", True) else "ABSENT"
        k.BlockMountingPosition = str(cut.get("mounting") or "PATIENT_SIDE")
        k.BlockNumber = 1
        k.MaterialID = str(cut.get("material_id") or "CERROBEND")[:16]
        if cut.get("thickness_mm"):
            k.BlockThickness = _ds(float(cut["thickness_mm"]))
        k.BlockNumberOfPoints = len(b.aperture_mm)
        k.BlockData = [_ds(float(v)) for p in b.aperture_mm for v in p]
        bd.NumberOfBlocks = 1
        bd.BlockSequence = Sequence([k])


def _beam(b: Any, machine: str) -> Dataset:
    bd = Dataset()
    bd.BeamNumber = int(b.number)
    bd.BeamName = str(b.name)[:64]
    bd.BeamDescription = "RT-Gaia suggested plan (experimental)"
    arc = any(abs(((c.gantry_deg - b.control_points[0].gantry_deg + 180) % 360) - 180) > 1e-3 for c in b.control_points)
    bd.BeamType = "DYNAMIC" if arc or _moves_while_on(b) else "STATIC"
    bd.RadiationType = "PHOTON"
    bd.TreatmentMachineName = (machine or b.machine or "RT-Gaia")[:16]
    bd.PrimaryDosimeterUnit = "MU"
    bd.SourceAxisDistance = _ds(float(b.sad_mm))
    bd.TreatmentDeliveryType = "TREATMENT"
    wedge = getattr(b, "wedge", None)
    bd.NumberOfWedges = 1 if wedge else 0
    if wedge:
        # 動態楔形（Varian EDW）：控制點是靜態的，jaw 的移動由機器照 STT 做；ID 帶方向（IN ＝ Y1 移動）。
        # 物理楔形板：照讀進來的種類、ID、方向寫回
        physical = wedge.get("type") == "PHYSICAL"
        w = Dataset()
        w.WedgeNumber = 1
        w.WedgeType = ("MOTORIZED" if wedge.get("motorized") else "STANDARD") if physical else "DYNAMIC"
        w.WedgeID = str(wedge["wedge_id"])
        w.WedgeAngle = _ds(float(wedge["angle_deg"]))
        w.WedgeOrientation = _ds(float(wedge["orientation_deg"]) if physical
                                 else (0.0 if wedge["moving"] == "Y1" else 180.0))  # fmt: skip
        bd.WedgeSequence = Sequence([w])
    bd.NumberOfCompensators = 0
    bd.NumberOfBoli = 0
    bd.NumberOfBlocks = 0
    bd.ReferencedPatientSetupNumber = 1
    electron = getattr(b, "radiation_type", "PHOTON") == "ELECTRON"
    if electron:
        _electron(b, bd)
    elif str(b.fluence_mode).upper() == "FFF":
        fm = Dataset()
        fm.FluenceMode = "NON_STANDARD"
        fm.FluenceModeID = "FFF"
        bd.PrimaryFluenceModeSequence = Sequence([fm])
    else:
        fm = Dataset()
        fm.FluenceMode = "STANDARD"
        bd.PrimaryFluenceModeSequence = Sequence([fm])
    devices = []
    for kind in ("ASYMX", "ASYMY"):
        d = Dataset()
        d.RTBeamLimitingDeviceType = kind
        d.NumberOfLeafJawPairs = 1
        devices.append(d)
    for kind, bounds in _mlc_devices(b):
        d = Dataset()
        d.RTBeamLimitingDeviceType = kind
        d.NumberOfLeafJawPairs = len(bounds) - 1
        d.LeafPositionBoundaries = [_ds(float(v)) for v in bounds]
        devices.append(d)
    bd.BeamLimitingDeviceSequence = Sequence(devices)
    total = float(b.mu) or 1.0
    cpts = b.control_points
    steps = [((y.gantry_deg - x.gantry_deg + 180) % 360) - 180 for x, y in zip(cpts, cpts[1:], strict=False)]
    direction = "CW" if sum(steps) >= 0 else "CC"
    bd.FinalCumulativeMetersetWeight = _ds(1.0)
    cps = []
    for i, cp in enumerate(b.control_points):
        c = Dataset()
        c.ControlPointIndex = i
        c.CumulativeMetersetWeight = _ds(min(1.0, float(cp.cumulative_mu) / total))
        positions = []
        for kind, vals in (("ASYMX", list(cp.jaw_x)), ("ASYMY", list(cp.jaw_y))):
            p = Dataset()
            p.RTBeamLimitingDeviceType = kind
            p.LeafJawPositions = [_ds(float(v)) for v in vals]
            positions.append(p)
        for (kind, _bounds), (la, lb) in zip(_mlc_devices(b), ((cp.mlc_a, cp.mlc_b), (cp.mlc2_a, cp.mlc2_b)),
                                             strict=False):  # fmt: skip
            if la is None or lb is None:
                continue
            p = Dataset()
            p.RTBeamLimitingDeviceType = kind
            p.LeafJawPositions = [_ds(float(v)) for v in [*la, *lb]]
            positions.append(p)
        c.BeamLimitingDevicePositionSequence = Sequence(positions)
        if arc and i > 0:
            c.GantryAngle = _ds(float(cp.gantry_deg))
            c.GantryRotationDirection = direction if i < len(b.control_points) - 1 else "NONE"
        if i == 0:
            c.NominalBeamEnergy = _ds(float(b.energy_mv))
            c.GantryAngle = _ds(float(cp.gantry_deg))
            c.GantryRotationDirection = direction if arc else "NONE"
            c.BeamLimitingDeviceAngle = _ds(float(cp.collimator_deg))
            c.BeamLimitingDeviceRotationDirection = "NONE"
            c.PatientSupportAngle = _ds(float(cp.couch_deg))
            c.PatientSupportRotationDirection = "NONE"
            c.TableTopEccentricAngle = "0"
            c.TableTopEccentricRotationDirection = "NONE"
            c.IsocenterPosition = [_ds(float(v)) for v in b.isocenter_lps]
            if electron and getattr(b, "ssd_mm", None):
                c.SourceToSurfaceDistance = _ds(float(b.ssd_mm))
        prev_in = b.control_points[i - 1].wedge_in if i > 0 else None
        if wedge and (i == 0 or (cp.wedge_in is not None and cp.wedge_in != prev_in)):
            wp = Dataset()
            wp.ReferencedWedgeNumber = 1
            wp.WedgePosition = "OUT" if cp.wedge_in is False else "IN"
            c.WedgePositionSequence = Sequence([wp])
        cps.append(c)
    bd.NumberOfControlPoints = len(cps)
    bd.ControlPointSequence = Sequence(cps)
    return bd
