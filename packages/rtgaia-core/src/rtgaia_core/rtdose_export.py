"""劑量運算結果存成 RTDOSE（DICOM PS3.3 2026d C.8.8.3、PS3.16 CID 7220）。

* **負值只能是 `DoseType=ERROR`**（C.8.8.3.4.6：`PixelRepresentation=0001H` 只在 ERROR 時允許）；RTDOSE 沒有
  Rescale Intercept，只有乘法的 `DoseGridScaling`，所以不能用位移把負值藏起來。
* 像素一律 32 位元（`BitsAllocated` 只能 16／32；32 位元讓 Dmax 的量化誤差 < 1e-9 倍）。
* 沒有資料的點（NaN，B 沒蓋到）寫 0 —— DICOM 沒有「無資料」的劑量值；`DerivationDescription` 寫明。
* 衍生紀錄用標準欄位：`DerivationCodeSequence`（DCM 121370 加減、121378 乘除權重、121367 經形變配準）、
  `ReferencedInstanceSequence`（每個來源劑量，用途 DCM 121372）。運算鏈寫在 `DerivationDescription`
  （ST，1024；General Reference 模組的欄位，RT Dose IOD 沒有這個模組 → 標準延伸）與 `DoseComment`（LO，64，截短）。
* **空間轉換**（C.8.8.3、C.8.8.3.5）：劑量經過轉換才算出來時 `SpatialTransformOfDose` 寫 `RIGID`（只用了剛性，
  C.20.2.1.2 的定義）或 `NON_RIGID`（其他，例如形變配準）；這時 `ReferencedSpatialRegistrationSequence`
  （Type 2C）一定要有，列出用到的 Spatial Registration／Deformable Spatial Registration（沒有 DICOM 物件可參照
  ——例如病例目前的對位、算劑量時臨時做的形變——就是空的序列）。沒有轉換 ＝ `NONE`。
* **DoseSummationType 的條件參照**（C.8.8.3）：PLAN、MULTI_PLAN、FRACTION、BEAM… 要有 `ReferencedRTPlanSequence`
  （MULTI_PLAN 至少兩個、其餘恰好一個；Referenced SOP Class 照計畫是 RT Plan 或 RT Ion Plan）；FRACTION／
  FRACTION_SESSION 還要 `ReferencedFractionGroupSequence`；沒有計畫物件的劑量（例如 BNCT）用 `PLAN_OVERVIEW` ＋
  `PlanOverviewSequence`（計畫標籤、分次數、算劑量的影像）。`build_rtdose` 最後用 `conformance_problems` 檢查一次，
  不合就丟 `ValueError`（寧可不寫，也不要寫出不合規的檔案）。
* `DoseType`、`DoseUnits`、`DoseSummationType` 由運算決定、不在可改標籤裡。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

import numpy as np
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.uid import UID, ExplicitVRLittleEndian
from rtgaia_geom.grid import Grid

from .dicom_uid import IMPLEMENTATION_VERSION_NAME, implementation_class_uid, new_uid
from .rtstruct import ANONYMOUS_IDENTITY, EDITABLE_TAGS, PHI_TAGS, _has_non_ascii

RTDOSE_SOP_CLASS = UID("1.2.840.10008.5.1.4.1.1.481.2")
RTPLAN_SOP_CLASS = UID("1.2.840.10008.5.1.4.1.1.481.5")
RT_ION_PLAN_SOP_CLASS = UID("1.2.840.10008.5.1.4.1.1.481.8")
RTSTRUCT_SOP_CLASS = UID("1.2.840.10008.5.1.4.1.1.481.3")
SPATIAL_REGISTRATION_SOP_CLASS = UID("1.2.840.10008.5.1.4.1.1.66.1")
DEFORMABLE_REGISTRATION_SOP_CLASS = UID("1.2.840.10008.5.1.4.1.1.66.3")

DOSE_EDITABLE_TAGS: dict[str, tuple[str, int]] = {
    k: v for k, v in EDITABLE_TAGS.items() if not k.startswith("StructureSet")
}
"""沿用 RS 匯出那份白名單，去掉只屬於結構集的欄位。"""

CODE_COMPOSED = ("121370", "Composed from prior doses")
CODE_WEIGHTED = ("121378", "Composed with weighting for fractions delivered")
CODE_SOURCE_DOSE = ("121372", "Source dose for composing current dose")
CODE_DEFORMABLE = ("121367", "Composed from deformable registration")
"""CID 7220（RT Dose Derivation）。"""

SPATIAL_TRANSFORMS = ("NONE", "RIGID", "NON_RIGID")
"""SpatialTransformOfDose 的 Defined Terms（PS3.3 C.8.8.3）。"""
PLAN_REQUIRED = frozenset({"PLAN", "MULTI_PLAN", "FRACTION", "BEAM", "BRACHY", "FRACTION_SESSION", "BEAM_SESSION",
                           "BRACHY_SESSION", "CONTROL_POINT"})  # fmt: skip
"""這些 DoseSummationType 必須有 ReferencedRTPlanSequence（C.8.8.3）。"""
FRACTION_GROUP_REQUIRED = frozenset({"FRACTION", "BEAM", "BRACHY", "FRACTION_SESSION", "BEAM_SESSION",
                                     "BRACHY_SESSION", "CONTROL_POINT"})  # fmt: skip
WRITABLE_SUMMATION = ("PLAN", "MULTI_PLAN", "FRACTION", "FRACTION_SESSION", "PLAN_OVERVIEW")
"""`build_rtdose` 寫得出必要參照的 DoseSummationType（射束、控制點、近接、照射記錄的參照不寫）。"""

UINT32_MAX = 2**32 - 1
INT32_MAX = 2**31 - 1


def validate_dose_tags(tags: dict[str, Any]) -> dict[str, str]:
    """同 `rtstruct.validate_tags`，白名單換成 `DOSE_EDITABLE_TAGS`。"""
    from .rtstruct import validate_tags

    bad = [k for k in tags if k not in DOSE_EDITABLE_TAGS]
    if bad:
        raise ValueError("；".join(f"{k} 不在可改的標籤清單" for k in bad))
    return validate_tags(tags)


def _ds(x: float) -> str:
    """DS 最多 16 字元。"""
    s = f"{float(x):.10g}"
    return s if len(s) <= 16 else f"{float(x):.6e}"


def encode_dose(values_kji: np.ndarray, *, signed: bool) -> tuple[np.ndarray, float]:
    """Gy（float，可能有 NaN）→ (32 位元像素, DoseGridScaling)。`signed=False` 時不得有負值。"""
    v = np.nan_to_num(np.asarray(values_kji, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)
    if not signed and v.size and float(v.min()) < 0:
        raise ValueError("有負值的劑量只能存成 DoseType=ERROR（有號像素）")
    peak = float(np.abs(v).max()) if v.size else 0.0
    limit = INT32_MAX if signed else UINT32_MAX
    if peak <= 0:
        scaling = 1.0
    else:
        # DS 會被格式化（有效位數有限）→ 用格式化之後的值算像素，並確保 peak/scaling 不超過上限
        scaling = float(_ds(peak / limit * (1 + 1e-6)))
        while peak / scaling > limit:
            scaling = float(_ds(scaling * (1 + 1e-5)))
    pixels = np.rint(v / scaling)
    if signed:
        return np.clip(pixels, -INT32_MAX, INT32_MAX).astype(np.int32), scaling
    return np.clip(pixels, 0, UINT32_MAX).astype(np.uint32), scaling


def _code(value: tuple[str, str]) -> Dataset:
    c = Dataset()
    c.CodeValue = value[0]
    c.CodingSchemeDesignator = "DCM"
    c.CodeMeaning = value[1]
    return c


def _ref(sop_class: str, sop_uid: str) -> Dataset:
    """SOP Instance Reference Macro（PS3.3 Table 10-11）。"""
    it = Dataset()
    it.ReferencedSOPClassUID = sop_class
    it.ReferencedSOPInstanceUID = sop_uid
    return it


@dataclass(frozen=True)
class PlanOverview:
    """沒有 RT Plan 物件的劑量用的計畫概要（`DoseSummationType=PLAN_OVERVIEW` 的 `PlanOverviewSequence`）。"""

    label: str
    """RT Plan Label（SH，16）。"""
    fractions: int
    """Number of Fractions Included。"""
    image_refs: tuple[tuple[str, str], ...] = ()
    """算劑量的影像：(SOP Class UID, SOP Instance UID)。跟 `structure_set_sop_uid` 至少要有一個。"""
    structure_set_sop_uid: str = ""
    prescriptions: tuple[tuple[str, float], ...] = ()
    """(標籤, 總處方劑量 Gy)：Prescription Overview Sequence。"""
    treatment_site: str = ""


def conformance_problems(ds: Dataset) -> list[str]:
    """RTDOSE 的必填與條件必填（PS3.3 A.18.3 的模組、C.8.8.3 RT Dose 模組）：缺了什麼。空 ＝ 都有。"""
    out: list[str] = []
    type1 = ("SOPClassUID", "SOPInstanceUID", "StudyInstanceUID", "Modality", "SeriesInstanceUID",
             "FrameOfReferenceUID", "DoseUnits", "DoseType", "DoseSummationType")  # fmt: skip
    type2 = ("PatientName", "PatientID", "PatientBirthDate", "PatientSex", "StudyDate", "StudyTime",
             "ReferringPhysicianName", "StudyID", "AccessionNumber", "SeriesNumber", "OperatorsName",
             "PositionReferenceIndicator", "Manufacturer", "InstanceNumber")  # fmt: skip
    out += [f"{k} (Type 1) missing or empty" for k in type1 if not str(ds.get(k, "") or "")]
    out += [f"{k} (Type 2) missing" for k in type2 if k not in ds]
    if "PixelData" in ds:
        pixel = ("SamplesPerPixel", "PhotometricInterpretation", "BitsAllocated", "BitsStored", "HighBit",
                 "PixelRepresentation", "DoseGridScaling")  # fmt: skip
        out += [f"{k} (Type 1C) missing" for k in pixel if k not in ds]
        if int(ds.get("NumberOfFrames", 1) or 1) > 1 and "GridFrameOffsetVector" not in ds:
            out.append("GridFrameOffsetVector (Type 1C) missing for multi-frame dose")
    st = str(ds.get("DoseSummationType", "") or "")
    plans = list(ds.get("ReferencedRTPlanSequence", []) or [])
    if st in PLAN_REQUIRED:
        if st == "MULTI_PLAN" and len(plans) < 2:
            out.append("MULTI_PLAN needs two or more Referenced RT Plan Sequence items")
        elif st != "MULTI_PLAN" and len(plans) != 1:
            out.append(f"{st} needs exactly one Referenced RT Plan Sequence item")
        for it in plans:
            if not it.get("ReferencedSOPClassUID") or not it.get("ReferencedSOPInstanceUID"):
                out.append("Referenced RT Plan Sequence item without SOP Class/Instance UID")
            if st in FRACTION_GROUP_REQUIRED and len(it.get("ReferencedFractionGroupSequence", []) or []) != 1:
                out.append(f"{st} needs one Referenced Fraction Group Sequence item")
            if st in ("BRACHY", "BRACHY_SESSION"):
                # 近接治療的分次組裡要列算了哪些 Application Setup（Type 1C）
                for fg in it.get("ReferencedFractionGroupSequence", []) or []:
                    if not fg.get("ReferencedBrachyApplicationSetupSequence"):
                        out.append(f"{st} needs Referenced Brachy Application Setup Sequence in the fraction group")
    if st == "RECORD" and not ds.get("ReferencedTreatmentRecordSequence"):
        out.append("RECORD needs Referenced Treatment Record Sequence")
    overview = list(ds.get("PlanOverviewSequence", []) or [])
    if st == "PLAN_OVERVIEW" and not overview:
        out.append("PLAN_OVERVIEW needs Plan Overview Sequence")
    for it in overview:
        needed = ("PlanOverviewIndex", "RTPlanLabel", "TreatmentSite", "TreatmentSiteCodeSequence",
                  "PrescriptionOverviewSequence")  # fmt: skip
        out += [f"Plan Overview: {k} missing" for k in needed if k not in it]
        if st in ("PLAN_OVERVIEW", "PLAN", "MULTI_PLAN") and "NumberOfFractionsIncluded" not in it:
            out.append("Plan Overview: Number of Fractions Included (Type 1C) missing")
        if not it.get("ReferencedStructureSetSequence") and not it.get("ReferencedImageSequence"):
            out.append("Plan Overview: needs Referenced Structure Set Sequence or Referenced Image Sequence")
    transform = str(ds.get("SpatialTransformOfDose", "") or "")
    if transform and transform not in SPATIAL_TRANSFORMS:
        out.append(f"SpatialTransformOfDose {transform} is not a defined term")
    if transform in ("RIGID", "NON_RIGID") and "ReferencedSpatialRegistrationSequence" not in ds:
        out.append("Referenced Spatial Registration Sequence (Type 2C) missing")
    codes = {str(c.get("CodeValue", "")) for c in ds.get("DerivationCodeSequence", []) or []}
    if "121377" in codes and ds.get("DoseType") != "EFFECTIVE":
        out.append("derivation 121377 requires DoseType EFFECTIVE")
    return out


def build_rtdose(
    *,
    values_kji: np.ndarray,
    grid: Grid,
    study_uid: str,
    dose_type: str,
    summation_type: str,
    plan_sop_uids: list[str],
    source_dose_sop_uids: list[str],
    registration_sop_uids: list[str],
    weighted: bool,
    composed: bool,
    derivation_description: str,
    dose_comment: str,
    series_description: str,
    identity: dict[str, str] | None = None,
    tags: dict[str, str] | None = None,
    operator: str = "",
    plan_sop_classes: dict[str, str] | None = None,
    spatial_transform: str | None = None,
    registration_refs: list[tuple[str, str]] | None = None,
    deformable: bool = False,
    fraction_group_number: int | None = None,
    plan_overview: PlanOverview | None = None,
) -> FileDataset:
    """組出 RTDOSE。`values_kji` 是 Gy（`(k, j, i)`，NaN ＝ 沒資料 → 寫 0）。`identity` None ＝ 匿名。

    * `plan_sop_classes`：計畫 SOP → 它的 SOP Class（RT Ion Plan 要寫對）；沒列的當 RT Plan。
    * `spatial_transform`：`NONE`／`RIGID`／`NON_RIGID`；None ＝ 有 `registration_sop_uids` 就 RIGID、否則 NONE。
    * `registration_refs`：(SOP Class, SOP Instance) —— 用到的 REG／DIR（`registration_sop_uids` 當 Spatial
      Registration 一起列）。`deformable`：加 DCM 121367。
    * `fraction_group_number`：FRACTION／FRACTION_SESSION 的 Referenced Fraction Group Number。
    * `plan_overview`：`summation_type=PLAN_OVERVIEW` 時必給。
    不合 PS3.3 的必要參照 → `ValueError`。"""
    if summation_type not in WRITABLE_SUMMATION:
        raise ValueError(f"DoseSummationType {summation_type}: the references it requires are not written")
    if spatial_transform is not None and spatial_transform not in SPATIAL_TRANSFORMS:
        raise ValueError(f"SpatialTransformOfDose {spatial_transform} is not a defined term")
    signed = dose_type == "ERROR"
    pixels, scaling = encode_dose(values_kji, signed=signed)
    now = dt.datetime.now()
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = RTDOSE_SOP_CLASS
    file_meta.MediaStorageSOPInstanceUID = new_uid()
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    file_meta.ImplementationClassUID = implementation_class_uid()
    file_meta.ImplementationVersionName = IMPLEMENTATION_VERSION_NAME

    ds = FileDataset("", {}, file_meta=file_meta, preamble=b"\0" * 128)
    ds.SOPClassUID = RTDOSE_SOP_CLASS
    ds.SOPInstanceUID = file_meta.MediaStorageSOPInstanceUID
    ds.InstanceCreationDate = now.strftime("%Y%m%d")
    ds.InstanceCreationTime = now.strftime("%H%M%S")
    ds.Modality = "RTDOSE"
    ds.Manufacturer = "RT-Gaia"
    ds.ManufacturerModelName = "RT-Gaia"
    ds.SoftwareVersions = "0.1.0"

    who = identity if identity is not None else ANONYMOUS_IDENTITY
    for tag in PHI_TAGS:
        setattr(ds, tag, who.get(tag, ""))
    ds.StudyInstanceUID = study_uid
    ds.StudyID = ""
    ds.ReferringPhysicianName = ""
    ds.AccessionNumber = ""
    if identity is not None:
        for tag in (
            "StudyID",
            "StudyDate",
            "StudyTime",
            "StudyDescription",
            "AccessionNumber",
            "ReferringPhysicianName",
        ):
            if identity.get(tag):
                setattr(ds, tag, identity[tag])
    if not getattr(ds, "StudyDate", ""):
        ds.StudyDate = now.strftime("%Y%m%d")
    if not getattr(ds, "StudyTime", ""):
        ds.StudyTime = now.strftime("%H%M%S")
    ds.SeriesInstanceUID = new_uid()
    ds.SeriesNumber = 1
    ds.SeriesDate = now.strftime("%Y%m%d")
    ds.SeriesTime = now.strftime("%H%M%S")
    ds.SeriesDescription = series_description[:64]
    ds.ContentDate = now.strftime("%Y%m%d")
    ds.ContentTime = now.strftime("%H%M%S")
    ds.InstanceNumber = 1
    ds.OperatorsName = operator[:64]  # RT Series 模組 Type 2：沒有也要寫（空值）
    ds.FrameOfReferenceUID = grid.frame_of_reference_uid
    ds.PositionReferenceIndicator = ""

    # ── 幾何（Image Plane ＋ Multi-frame）──────────────────────────────────────
    d = np.asarray(grid.direction, dtype=np.float64).reshape(3, 3)
    row_dir, col_dir, k_dir = d[:, 0], d[:, 1], d[:, 2]
    ni, nj, nk = (int(v) for v in grid.size)
    ds.ImagePositionPatient = [_ds(v) for v in grid.origin]
    ds.ImageOrientationPatient = [_ds(v) for v in (*row_dir, *col_dir)]
    ds.PixelSpacing = [_ds(grid.spacing[1]), _ds(grid.spacing[0])]
    ds.SliceThickness = _ds(grid.spacing[2])
    # 相對編碼（首項 0）；第三軸與 row×col 反向時位移是負的（loaders/rtdose 會把它翻回來）
    sign = 1.0 if float(np.dot(np.cross(row_dir, col_dir), k_dir)) >= 0 else -1.0
    ds.GridFrameOffsetVector = [_ds(sign * k * float(grid.spacing[2])) for k in range(nk)]
    ds.NumberOfFrames = nk
    ds.FrameIncrementPointer = 0x3004000C
    ds.Rows = nj
    ds.Columns = ni
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 32
    ds.BitsStored = 32
    ds.HighBit = 31
    ds.PixelRepresentation = 1 if signed else 0

    # ── RT Dose ────────────────────────────────────────────────────────────────
    ds.DoseUnits = "GY"
    ds.DoseType = dose_type
    ds.DoseSummationType = summation_type
    ds.DoseGridScaling = _ds(scaling)
    ds.DoseComment = dose_comment[:64]
    if plan_sop_uids:
        items = []
        for u in plan_sop_uids:
            it = _ref((plan_sop_classes or {}).get(u) or RTPLAN_SOP_CLASS, u)
            if summation_type in FRACTION_GROUP_REQUIRED and fraction_group_number is not None:
                fg = Dataset()
                fg.ReferencedFractionGroupNumber = int(fraction_group_number)
                it.ReferencedFractionGroupSequence = [fg]
            items.append(it)
        ds.ReferencedRTPlanSequence = items
    if plan_overview is not None:
        ds.PlanOverviewSequence = [_plan_overview_item(plan_overview)]
    refs_reg = [(str(SPATIAL_REGISTRATION_SOP_CLASS), u) for u in registration_sop_uids]
    for c, u in registration_refs or []:
        if u and u not in {x[1] for x in refs_reg}:
            refs_reg.append((c, u))
    transform = spatial_transform or ("RIGID" if refs_reg else "NONE")
    ds.SpatialTransformOfDose = transform
    if transform != "NONE":
        # Type 2C：RIGID／NON_RIGID 時一定要有；沒有 DICOM 物件可參照時是空的序列
        ds.ReferencedSpatialRegistrationSequence = [_ref(c, u) for c, u in refs_reg]

    # ── 衍生紀錄 ───────────────────────────────────────────────────────────────
    codes = []
    if composed:
        codes.append(_code(CODE_COMPOSED))
    if weighted:
        codes.append(_code(CODE_WEIGHTED))
    if deformable:
        codes.append(_code(CODE_DEFORMABLE))
    if codes:
        ds.DerivationCodeSequence = codes
    ds.DerivationDescription = derivation_description[:1024]
    refs = []
    for u in source_dose_sop_uids:
        if not u:
            continue
        it = Dataset()
        it.ReferencedSOPClassUID = RTDOSE_SOP_CLASS
        it.ReferencedSOPInstanceUID = u
        it.PurposeOfReferenceCodeSequence = [_code(CODE_SOURCE_DOSE)]
        refs.append(it)
    if refs:
        ds.ReferencedInstanceSequence = refs

    for key, value in (tags or {}).items():
        if key == "SeriesNumber":
            ds.SeriesNumber = int(value) if value else 1
        else:
            setattr(ds, key, value)
    if _has_non_ascii(ds):
        ds.SpecificCharacterSet = "ISO_IR 192"

    ds.PixelData = np.ascontiguousarray(pixels).astype(pixels.dtype.newbyteorder("<")).tobytes()
    problems = conformance_problems(ds)
    if problems:
        raise ValueError("RTDOSE would not conform to PS3.3: " + "; ".join(problems))
    return ds


def _plan_overview_item(p: PlanOverview) -> Dataset:
    """Plan Overview Sequence 的一個 item（PS3.3 C.8.8.3）。"""
    it = Dataset()
    it.PlanOverviewIndex = 1
    it.RTPlanLabel = p.label[:16]
    it.NumberOfFractionsIncluded = int(p.fractions)
    it.TreatmentSite = p.treatment_site[:64]
    it.TreatmentSiteCodeSequence = []
    rx = []
    for label, gy in p.prescriptions:
        r = Dataset()
        r.EntityLongLabel = label[:256]
        r.TotalPrescriptionDose = float(gy)  # FL
        rx.append(r)
    it.PrescriptionOverviewSequence = rx
    if p.structure_set_sop_uid:
        it.ReferencedStructureSetSequence = [_ref(str(RTSTRUCT_SOP_CLASS), p.structure_set_sop_uid)]
    if p.image_refs:
        it.ReferencedImageSequence = [_ref(c, u) for c, u in p.image_refs]
    return it
