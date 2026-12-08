"""配準存成 DICOM 與讀回：剛性 → Spatial Registration（REG，1.2.840.10008.5.1.4.1.1.66.1）；形變 →
Deformable Spatial Registration（1.2.840.10008.5.1.4.1.1.66.3，PS3.3 C.20.3）。

## 方向（PS3.3 C.20.2.1.1、C.20.3.1.1）

* REG：`RegistrationSequence` 每個 item 的矩陣把 item 的 FoR（來源）轉到 REG 物件自己的 FoR（登錄的參考空間）。
  我們寫 REG 的 FoR ＝ fixed、moving 那個 item 的矩陣 ＝ A（moving → fixed），fixed 自己一個單位矩陣的 item。
* DIR：作用在**登錄空間**（REG 物件的 FoR ＝ fixed）的座標上、依序「Pre Deformation 矩陣 → 加上形變格點的位移 →
  Post Deformation 矩陣」，得到**來源空間**（`SourceFrameOfReferenceUID` ＝ moving）的座標：
  x_moving ＝ Post·(Pre·x ＋ D(x))；D 在格點（登錄空間的 `ImagePositionPatient`、`ImageOrientationPatient`、
  `GridResolution`）上，格點之間內插。我們的配準（`registration_map`）是 x_moving ＝ A⁻¹·(x ＋ u(x))，所以
  - 存檔：Pre ＝ I、D ＝ u、Post ＝ A⁻¹（剛性 → `RIGID`）；
  - 讀檔：A ＝ (Post·Pre)⁻¹、u ＝ L⁻¹·D（L ＝ Pre 的 3×3；Pre 是單位矩陣時 u ＝ D）。
* `VectorGridData`：float32、little endian，每個格點 (x, y, z) 三個值，i 最快、再 j、再 k（C.20.3.1.3）；
  (NaN, NaN, NaN) ＝ 這一點沒有定義。第三軸 ＝ row × column（我們的網格是左手系時把 k 反過來寫）。
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pydicom
from pydicom.dataset import Dataset, FileDataset, FileMetaDataset
from pydicom.uid import UID, ExplicitVRLittleEndian
from rtgaia_geom import Grid

from .dicom_uid import IMPLEMENTATION_VERSION_NAME, implementation_class_uid, new_uid
from .rtstruct import ANONYMOUS_IDENTITY, PHI_TAGS, _has_non_ascii

SPATIAL_REGISTRATION_SOP = UID("1.2.840.10008.5.1.4.1.1.66.1")
DEFORMABLE_REGISTRATION_SOP = UID("1.2.840.10008.5.1.4.1.1.66.3")
CT_IMAGE_SOP = "1.2.840.10008.5.1.4.1.1.2"
METHOD_CODE = ("125024", "Image Content-based Alignment")
"""CID 7100（RCS Registration Method）：以影像內容算出的配準。"""
ORTHO_TOL = 1e-5


def _ds(x: float) -> str:
    s = f"{float(x):.10g}"
    return s if len(s) <= 16 else f"{float(x):.6e}"


def _code(value: tuple[str, str]) -> Dataset:
    c = Dataset()
    c.CodeValue, c.CodingSchemeDesignator, c.CodeMeaning = value[0], "DCM", value[1]
    return c


def matrix_type(m: np.ndarray) -> str:
    r = np.asarray(m, dtype=np.float64)[:3, :3]
    if np.allclose(r.T @ r, np.eye(3), atol=ORTHO_TOL) and np.linalg.det(r) > 0:
        return "RIGID"
    return "AFFINE"


def _matrix_item(m: np.ndarray) -> Dataset:
    it = Dataset()
    it.FrameOfReferenceTransformationMatrixType = matrix_type(m)
    it.FrameOfReferenceTransformationMatrix = [_ds(v) for v in np.asarray(m, dtype=np.float64).reshape(-1)]
    return it


def _image_refs(series: Any) -> list[Dataset]:
    out = []
    for sop in getattr(series, "slice_sop_uids", ()) or ():
        r = Dataset()
        r.ReferencedSOPClassUID = str(getattr(series, "sop_class_uid", "") or CT_IMAGE_SOP)
        r.ReferencedSOPInstanceUID = str(sop)
        out.append(r)
    return out


def _series_uid(series: Any) -> str:
    return str((getattr(series, "meta", None) or {}).get("series_instance_uid") or "")


def _base(sop_class: UID, *, fixed: Any, study_uid: str, identity: dict[str, str] | None, description: str,
          label: str, operator: str) -> FileDataset:  # fmt: skip
    now = dt.datetime.now()
    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = sop_class
    meta.MediaStorageSOPInstanceUID = new_uid()
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    meta.ImplementationClassUID = implementation_class_uid()
    meta.ImplementationVersionName = IMPLEMENTATION_VERSION_NAME
    ds = FileDataset("", {}, file_meta=meta, preamble=b"\0" * 128)
    ds.SOPClassUID = sop_class
    ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
    ds.InstanceCreationDate, ds.InstanceCreationTime = now.strftime("%Y%m%d"), now.strftime("%H%M%S")
    ds.Modality = "REG"
    # Enhanced General Equipment（DIR 的 IOD 裡是必填）
    ds.Manufacturer = "RT-Gaia"
    ds.ManufacturerModelName = "RT-Gaia"
    ds.DeviceSerialNumber = "RTGAIA"
    ds.SoftwareVersions = "0.1.0"
    who = identity if identity is not None else ANONYMOUS_IDENTITY
    for tag in PHI_TAGS:
        setattr(ds, tag, who.get(tag, ""))
    ds.StudyInstanceUID = study_uid
    ds.StudyID = ""
    ds.ReferringPhysicianName = ""
    ds.AccessionNumber = ""
    for tag in ("StudyID", "StudyDate", "StudyTime", "StudyDescription", "AccessionNumber",
                "ReferringPhysicianName"):  # fmt: skip
        if identity is not None and identity.get(tag):
            setattr(ds, tag, identity[tag])
    if not getattr(ds, "StudyDate", ""):
        ds.StudyDate = now.strftime("%Y%m%d")
    if not getattr(ds, "StudyTime", ""):
        ds.StudyTime = now.strftime("%H%M%S")
    ds.SeriesInstanceUID = new_uid()
    ds.SeriesNumber = 1
    ds.SeriesDate, ds.SeriesTime = now.strftime("%Y%m%d"), now.strftime("%H%M%S")
    ds.SeriesDescription = description[:64]
    ds.ContentDate, ds.ContentTime = now.strftime("%Y%m%d"), now.strftime("%H%M%S")
    ds.InstanceNumber = 1
    ds.ContentLabel = label[:16].upper().replace(" ", "_") or "RTGAIA_REG"
    ds.ContentDescription = description[:64]
    ds.ContentCreatorName = (operator or "RT-Gaia")[:64]
    if operator:
        ds.OperatorsName = operator[:64]
    ds.FrameOfReferenceUID = fixed.frame_of_reference_uid
    ds.PositionReferenceIndicator = ""
    return ds


def _common_refs(ds: Dataset, series: list[Any]) -> None:
    """Common Instance Reference：參照的序列與影像。"""
    rows = []
    for s in series:
        uid = _series_uid(s)
        refs = _image_refs(s)
        if not uid or not refs:
            continue
        r = Dataset()
        r.SeriesInstanceUID = uid
        items = []
        for x in refs:
            it = Dataset()
            it.ReferencedSOPClassUID, it.ReferencedSOPInstanceUID = x.ReferencedSOPClassUID, x.ReferencedSOPInstanceUID
            items.append(it)
        r.ReferencedInstanceSequence = items
        rows.append(r)
    if rows:
        ds.ReferencedSeriesSequence = rows


def _finish(ds: FileDataset) -> FileDataset:
    if _has_non_ascii(ds):
        ds.SpecificCharacterSet = "ISO_IR 192"
    return ds


def build_spatial_registration(
    *, fixed: Any, moving: Any, matrix: np.ndarray, study_uid: str, identity: dict[str, str] | None = None,
    description: str = "RT-Gaia registration", operator: str = "",
) -> FileDataset:  # fmt: skip
    """剛性：REG 的 FoR ＝ fixed；moving 的 item 帶 A（moving → fixed）、fixed 的 item 帶單位矩陣。"""
    ds = _base(SPATIAL_REGISTRATION_SOP, fixed=fixed, study_uid=study_uid, identity=identity, description=description,
               label="RTGAIA_REG", operator=operator)  # fmt: skip
    items = []
    for series, m in ((moving, np.asarray(matrix, dtype=np.float64)), (fixed, np.eye(4))):
        it = Dataset()
        it.FrameOfReferenceUID = series.frame_of_reference_uid
        refs = _image_refs(series)
        if refs:
            it.ReferencedImageSequence = refs
        mreg = Dataset()
        # PS3.3 C.20.2：Registration Type Code Sequence 在 Matrix Registration Sequence 的 item 裡（Type 2）
        mreg.RegistrationTypeCodeSequence = [_code(METHOD_CODE)]
        mreg.MatrixSequence = [_matrix_item(m)]
        it.MatrixRegistrationSequence = [mreg]
        items.append(it)
    ds.RegistrationSequence = items
    _common_refs(ds, [moving, fixed])
    return _finish(ds)


def build_deformable_registration(
    *, fixed: Any, moving: Any, matrix: np.ndarray, dvf: np.ndarray, grid: Grid, study_uid: str,
    identity: dict[str, str] | None = None, description: str = "RT-Gaia deformable registration", operator: str = "",
) -> FileDataset:  # fmt: skip
    """形變：REG 的 FoR ＝ fixed（`grid` 也在 fixed 的空間）；Pre ＝ I、格點 ＝ u、Post ＝ A⁻¹。"""
    if grid.frame_of_reference_uid != fixed.frame_of_reference_uid:
        raise ValueError("deformation grid is not in the fixed frame of reference")
    ds = _base(DEFORMABLE_REGISTRATION_SOP, fixed=fixed, study_uid=study_uid, identity=identity,
               description=description, label="RTGAIA_DIR", operator=operator)  # fmt: skip
    d = grid.direction_matrix
    row, col, kdir = d[:, 0], d[:, 1], d[:, 2]
    vec = np.asarray(dvf, dtype=np.float32)
    origin = np.asarray(grid.origin, dtype=np.float64)
    if float(np.dot(np.cross(row, col), kdir)) < 0:
        # 左手系：DICOM 的第三軸是 row × col → 從最後一層開始寫
        vec = vec[::-1]
        origin = origin + kdir * float(grid.spacing[2]) * (grid.size[2] - 1)
    it = Dataset()
    it.SourceFrameOfReferenceUID = moving.frame_of_reference_uid
    refs = _image_refs(moving)
    if refs:
        it.ReferencedImageSequence = refs
    it.RegistrationTypeCodeSequence = [_code(METHOD_CODE)]
    pre = Dataset()
    pre.FrameOfReferenceTransformationMatrixType = "RIGID"
    pre.FrameOfReferenceTransformationMatrix = [_ds(v) for v in np.eye(4).reshape(-1)]
    it.PreDeformationMatrixRegistrationSequence = [pre]
    it.PostDeformationMatrixRegistrationSequence = [_matrix_item(np.linalg.inv(np.asarray(matrix, dtype=np.float64)))]
    g = Dataset()
    g.ImagePositionPatient = [_ds(v) for v in origin]
    g.ImageOrientationPatient = [_ds(v) for v in (*row, *col)]
    g.GridDimensions = [int(v) for v in grid.size]
    g.GridResolution = [float(v) for v in grid.spacing]
    g.VectorGridData = np.ascontiguousarray(vec, dtype="<f4").tobytes()
    it.DeformableRegistrationGridSequence = [g]
    ds.DeformableRegistrationSequence = [it]
    _common_refs(ds, [moving, fixed])
    return _finish(ds)


# ── 讀 ────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DeformableItem:
    """DIR 的一個 item，換成我們的約定（見模組說明）。"""

    sop_instance_uid: str
    series_instance_uid: str
    index: int
    fixed_frame_of_reference_uid: str
    """登錄空間（REG 物件的 FoR）。"""
    moving_frame_of_reference_uid: str
    """來源空間（`SourceFrameOfReferenceUID`）。"""
    matrix: np.ndarray
    """A：moving → fixed（row-major）＝ (Post·Pre)⁻¹。"""
    matrix_type: str
    grid: Grid | None
    dvf: np.ndarray | None
    """(z, y, x, 3) mm，在 `grid` 上；沒有格點（只有矩陣）→ None。"""
    series_date: str
    label: str


def _matrix_of(seq: Any) -> np.ndarray:
    if not seq:
        return np.eye(4)
    vals = [float(v) for v in seq[0].FrameOfReferenceTransformationMatrix]
    if len(vals) != 16:
        raise ValueError("FrameOfReferenceTransformationMatrix must have 16 values")
    return np.asarray(vals, dtype=np.float64).reshape(4, 4)


def read_deformable_registration(path: str | Path, *, with_vectors: bool = True) -> list[DeformableItem]:
    """讀 DIR 檔 → 每個 item 一個 `DeformableItem`（`with_vectors=False` 只讀矩陣與網格，不解向量）。"""
    ds = pydicom.dcmread(str(path))
    if str(ds.get("SOPClassUID", "")) != str(DEFORMABLE_REGISTRATION_SOP) and not ds.get(
        "DeformableRegistrationSequence"
    ):
        raise ValueError("not a Deformable Spatial Registration")
    target = str(ds.get("FrameOfReferenceUID", "") or "")
    out: list[DeformableItem] = []
    for n, it in enumerate(ds.get("DeformableRegistrationSequence", []) or []):
        source = str(it.get("SourceFrameOfReferenceUID", "") or "")
        pre = _matrix_of(it.get("PreDeformationMatrixRegistrationSequence"))
        post = _matrix_of(it.get("PostDeformationMatrixRegistrationSequence"))
        a = np.linalg.inv(post @ pre)
        grid, dvf = None, None
        gseq = it.get("DeformableRegistrationGridSequence")
        if gseq:
            g = gseq[0]
            iop = [float(v) for v in g.ImageOrientationPatient]
            row, col = np.asarray(iop[:3]), np.asarray(iop[3:])
            kdir = np.cross(row, col)
            nx, ny, nz = (int(v) for v in g.GridDimensions)
            res = [float(v) for v in g.GridResolution]
            direction = np.stack([row, col, kdir], axis=1)
            grid = Grid(size=(nx, ny, nz), spacing=(res[0], res[1], res[2]),  # type: ignore[arg-type]
                        origin=tuple(float(v) for v in g.ImagePositionPatient),  # type: ignore[arg-type]
                        direction=tuple(float(v) for v in direction.reshape(-1)),  # type: ignore[arg-type]
                        frame_of_reference_uid=target)  # fmt: skip
            if with_vectors:
                raw = np.frombuffer(bytes(g.VectorGridData), dtype="<f4")
                if raw.size != nx * ny * nz * 3:
                    raise ValueError("VectorGridData length does not match GridDimensions")
                d = raw.reshape(nz, ny, nx, 3).astype(np.float32)
                lin = pre[:3, :3]
                if not np.allclose(lin, np.eye(3), atol=1e-9):
                    d = (d.reshape(-1, 3) @ np.linalg.inv(lin).T).reshape(d.shape).astype(np.float32)
                dvf = np.ascontiguousarray(d)
        out.append(DeformableItem(
            sop_instance_uid=str(ds.get("SOPInstanceUID", "") or ""),
            series_instance_uid=str(ds.get("SeriesInstanceUID", "") or ""), index=n,
            fixed_frame_of_reference_uid=target, moving_frame_of_reference_uid=source, matrix=a,
            matrix_type=matrix_type(a), grid=grid, dvf=dvf, series_date=str(ds.get("SeriesDate", "") or ""),
            label=str(ds.get("SeriesDescription", "") or ds.get("ContentLabel", "") or ""),
        ))  # fmt: skip
    return out
