"""RIRE 的 CT 與 MR（MetaImage）→ DICOM，給配準教學影片用：CT 一個 study、MR 一個 study，各自的 Frame of Reference
（兩台機器，沒有 REG），CT 另附 RTSTRUCT（Brain、External；結構傳到 MR 那一段用）。

    uv run python scripts/demo/rire_dicom.py --out data/demo-registration/rire

資料：RIRE（Vanderbilt；CC BY 3.0 US），下載與讀檔的注意事項見 `scripts/validate-registration-mr-ct.py`。座標照原樣：
原點是第一個體素的中心、方向照 `header.ascii`，所以 MR 一開始跟 CT 差約 3 公分、4°（兩次掃描之間病人的位置）——
跟真的不同機器的影像一樣要配準。UID 由病例與序列名稱決定（重跑結果相同）。
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
SEQUENCES = {"ct": ("CT", "CT head"), "mr_T1": ("MR", "MR T1"), "mr_T2": ("MR", "MR T2")}
SOP_CLASS = {"CT": "1.2.840.10008.5.1.4.1.1.2", "MR": "1.2.840.10008.5.1.4.1.1.4"}
STUDY = {"CT": ("20260301", "CT head (RIRE)"), "MR": ("20260302", "MR brain (RIRE)")}
WINDOW = {"CT": (40.0, 120.0), "MR": (450.0, 900.0)}


def _validation() -> Any:
    spec = importlib.util.spec_from_file_location("validate_mr_ct", ROOT / "scripts" / "validate-registration-mr-ct.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _uid(*parts: object) -> str:
    from pydicom.uid import generate_uid

    return str(generate_uid(entropy_srcs=["rtgaia-demo-rire", *map(str, parts)]))


def write_series(arr: np.ndarray, grid: Any, folder: Path, *, case: str, name: str, modality: str,
                 description: str, number: int) -> dict[str, Any]:  # fmt: skip
    """一組影像（每片一個檔）；回 {series_uid, study_uid, for_uid, sop_uids}。"""
    from pydicom.dataset import FileDataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian

    folder.mkdir(parents=True, exist_ok=True)
    date, study_desc = STUDY[modality]
    study_uid, for_uid = _uid(case, modality, "study"), _uid(case, modality, "for")
    series_uid = _uid(case, name, "series")
    d = np.asarray(grid.direction, dtype=np.float64).reshape(3, 3)
    sx, sy, sz = (float(v) for v in grid.spacing)
    if modality == "CT":
        pixels, intercept = np.clip(np.rint(arr) + 1024, 0, 65535).astype(np.uint16), -1024.0
    else:
        pixels, intercept = np.clip(np.rint(arr), 0, 65535).astype(np.uint16), 0.0
    sops = []
    for k in range(arr.shape[0]):
        sop = _uid(case, name, "slice", k)
        sops.append(sop)
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = SOP_CLASS[modality]
        meta.MediaStorageSOPInstanceUID = sop
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds = FileDataset("", {}, file_meta=meta, preamble=b"\0" * 128)
        ds.SOPClassUID, ds.SOPInstanceUID, ds.Modality = SOP_CLASS[modality], sop, modality
        ds.PatientName, ds.PatientID, ds.PatientBirthDate, ds.PatientSex = f"RIRE^{case}", f"RIRE-{case}", "", "O"
        ds.PatientPosition = "HFS"
        ds.StudyInstanceUID, ds.StudyID, ds.StudyDate, ds.StudyTime = study_uid, modality, date, "090000"
        ds.StudyDescription, ds.AccessionNumber, ds.ReferringPhysicianName = study_desc, "", ""
        ds.SeriesInstanceUID, ds.SeriesNumber, ds.SeriesDate, ds.SeriesTime = series_uid, number, date, "091000"
        ds.SeriesDescription, ds.Manufacturer = description, "RIRE (Vanderbilt)"
        ds.FrameOfReferenceUID, ds.PositionReferenceIndicator = for_uid, ""
        ds.ImageType = ["ORIGINAL", "PRIMARY", "AXIAL"]
        ds.InstanceNumber = k + 1
        ds.ImageOrientationPatient = [float(v) for v in (*d[:, 0], *d[:, 1])]
        ds.ImagePositionPatient = [round(float(v), 4) for v in grid.index_to_world([0.0, 0.0, float(k)])]
        ds.PixelSpacing = [sy, sx]
        ds.SliceThickness = sz
        ds.Rows, ds.Columns = int(arr.shape[1]), int(arr.shape[2])
        ds.SamplesPerPixel, ds.PhotometricInterpretation = 1, "MONOCHROME2"
        ds.BitsAllocated, ds.BitsStored, ds.HighBit, ds.PixelRepresentation = 16, 16, 15, 0
        ds.RescaleIntercept, ds.RescaleSlope = intercept, 1.0
        if modality == "CT":
            ds.RescaleType = "HU"
        ds.WindowCenter, ds.WindowWidth = WINDOW[modality]
        ds.PixelData = np.ascontiguousarray(pixels[k]).tobytes()
        ds.save_as(folder / f"{modality}.{k + 1:03d}.dcm", enforce_file_format=True)
    return {"series_uid": series_uid, "study_uid": study_uid, "for_uid": for_uid, "sop_uids": sops}


def brain(ct: np.ndarray, grid: Any) -> np.ndarray:
    """顱骨圍起來的軟組織，每一片各自算：骨頭（> 250 HU）用半徑約 9 mm 的圓閉合（顱底的孔與縫合起來）後補洞、
    扣掉骨頭、只留 −100～150 HU 最大的一塊、往內縮約 2 mm。跟驗證腳本的 `brain_mask` 不同，這裡只在片內縮：
    4 mm 厚的片在 3D 裡縮 4 mm 會吃掉好幾片。"""
    from scipy import ndimage

    sp = float(min(grid.spacing[:2]))
    rad = int(round(9.0 / sp))
    disk = np.hypot(*np.mgrid[-rad : rad + 1, -rad : rad + 1]) <= rad
    shrink = max(1, int(round(2.0 / sp)))
    out = np.zeros(ct.shape, dtype=bool)
    for k in range(ct.shape[0]):
        bone = ct[k] > 250.0
        inside = ndimage.binary_fill_holes(ndimage.binary_closing(bone, structure=disk))
        soft = ndimage.binary_opening(inside & ~bone & (ct[k] > -100.0) & (ct[k] < 150.0), iterations=2)
        lab, n = ndimage.label(soft)
        if n > 1:
            soft = lab == (int(np.argmax(ndimage.sum(soft, lab, range(1, n + 1)))) + 1)
        out[k] = ndimage.binary_fill_holes(ndimage.binary_erosion(soft, iterations=shrink))
    return out


def external(body: np.ndarray) -> np.ndarray:
    """身體遮罩 → 外輪廓：最大的一塊（頭架、雜點不要），每片補洞（鼻竇、耳道的空氣不算洞）。"""
    from scipy import ndimage

    lab, n = ndimage.label(body)
    if n > 1:
        body = lab == (int(np.argmax(ndimage.sum(body, lab, range(1, n + 1)))) + 1)
    return np.stack([ndimage.binary_fill_holes(body[k]) for k in range(body.shape[0])])


def main() -> int:
    ap = argparse.ArgumentParser(description="RIRE CT / MR to DICOM for the registration tutorial")
    ap.add_argument("--data", type=Path, default=ROOT / ".rtgaia" / "validation-data" / "registration" / "rire")
    ap.add_argument("--case", default="training_001")
    ap.add_argument("--sequences", default="ct,mr_T1", help=f"comma-separated subset of {','.join(SEQUENCES)}")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()
    sys.path[:0] = [str(p) for p in sorted((ROOT / "packages").glob("*/src"))]
    from rtgaia_core import auto_registration as ar
    from rtgaia_core.rtstruct import build_rtstruct

    v = _validation()
    case_dir = args.data / args.case
    out = args.out / args.case
    ct_info = None
    for n, name in enumerate(s.strip() for s in args.sequences.split(",") if s.strip()):
        vol = v.read_volume(case_dir / name)
        if vol is None:
            print(f"missing {case_dir / name}")
            return 1
        modality, description = SEQUENCES[name]
        info = write_series(vol[0], vol[1], out / name, case=args.case, name=name, modality=modality,
                            description=description, number=n + 1)  # fmt: skip
        print(f"{name}: {vol[0].shape[0]} slices → {out / name}")
        if name == "ct":
            ct_info = (vol, info)
    if ct_info is not None:
        (ct, grid), info = ct_info
        # 輪廓在平面上每兩格取一格抽（1.3 mm）：0.65 mm 的外輪廓一條就超過 64 kB，Contour Data 寫不進 DS
        size = ((grid.size[0] + 1) // 2, (grid.size[1] + 1) // 2, grid.size[2])
        spacing = (2 * grid.spacing[0], 2 * grid.spacing[1], grid.spacing[2])
        coarse = v._grid(size, spacing, grid.origin, grid.direction)
        structures = [
            {"structure_id": "brain", "name": "Brain", "color_rgb": [255, 190, 60], "interpreted_type": "ORGAN",
             "mask_dense": brain(ct, grid)[:, ::2, ::2]},
            {"structure_id": "external", "name": "External", "color_rgb": [80, 200, 120],
             "interpreted_type": "EXTERNAL", "mask_dense": external(ar.body_mask(ct, grid))[:, ::2, ::2]},
        ]  # fmt: skip
        identity = {"PatientName": f"RIRE^{args.case}", "PatientID": f"RIRE-{args.case}", "PatientBirthDate": "",
                    "PatientSex": "O", "StudyID": "CT", "StudyDate": STUDY["CT"][0], "StudyTime": "090000",
                    "StudyDescription": STUDY["CT"][1]}  # fmt: skip
        ds = build_rtstruct(structures=structures, grid=coarse, series_uid=info["series_uid"],
                            study_uid=info["study_uid"], frame_of_reference_uid=info["for_uid"], label="CT contours",
                            identity=identity, slice_sop_uids=info["sop_uids"],
                            sop_instance_uid=_uid(args.case, "rtstruct"))  # fmt: skip
        ds.SeriesInstanceUID = _uid(args.case, "rtstruct", "series")
        (out / "rtstruct").mkdir(parents=True, exist_ok=True)
        ds.save_as(out / "rtstruct" / "RS.dcm", enforce_file_format=True)
        print(f"rtstruct: Brain, External → {out / 'rtstruct'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
