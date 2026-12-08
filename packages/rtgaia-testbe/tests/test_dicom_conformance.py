"""建立的 DICOM 物件合不合 PS3.3 的必填與條件必填：

* RTDOSE（C.8.8.3）：DoseSummationType 要求的參照（RT Plan、Fraction Group、Plan Overview）缺了就不寫；
  SpatialTransformOfDose RIGID／NON_RIGID 一定帶 ReferencedSpatialRegistrationSequence（可以是空的）；
  RT Ion Plan 的參照用 RT Ion Plan 的 SOP Class；Operators' Name（Type 2）一定在；讀回來參照都還在。
* 劑量照形變配準搬到另一個解剖再存成 RTDOSE：NON_RIGID、參照用到的 Deformable Spatial Registration（匯入的 DIR
  直接參照；資料庫裡讀回來再運算，參照沿用）、Derivation Code 121367。
* REG：Registration Type Code Sequence 在 Matrix Registration Sequence 的 item 裡（C.20.2）。
* RT Plan：Dose Reference 是 VOLUME 才寫 Referenced ROI Number，不知道 ROI 號就寫 SITE（C.8.8.10）。
"""

from __future__ import annotations

import io
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pydicom
import pytest
import synth_registration as sr
from rtgaia_core import dose_ops
from rtgaia_core import registration_dicom as rd
from rtgaia_core.loaders.rtdose import read_dose_header
from rtgaia_core.rtdose_export import (
    DEFORMABLE_REGISTRATION_SOP_CLASS,
    RT_ION_PLAN_SOP_CLASS,
    PlanOverview,
    build_rtdose,
    conformance_problems,
)
from rtgaia_core.rtstruct import read_identity
from rtgaia_geom import Grid
from rtgaia_testbe import Session
from synth_dicom import _uid, _write_dose

IDENT = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
G = Grid(size=(6, 5, 4), spacing=(3.0, 3.0, 3.0), origin=(-9.0, -6.0, -4.5), direction=IDENT,
         frame_of_reference_uid="1.2.3.4")  # fmt: skip
V = np.random.default_rng(1).uniform(0, 2, (4, 5, 6)).astype(np.float32)


def _dose(**kw):  # type: ignore[no-untyped-def]
    base = dict(values_kji=V, grid=G, study_uid="1.2.9", dose_type="PHYSICAL", summation_type="PLAN",
                plan_sop_uids=["1.2.9.7"], source_dose_sop_uids=[], registration_sop_uids=[], weighted=False,
                composed=False, derivation_description="t", dose_comment="t", series_description="t")  # fmt: skip
    return build_rtdose(**{**base, **kw})


def _roundtrip(ds, tmp_path: Path, name: str = "rd.dcm"):  # type: ignore[no-untyped-def]
    path = tmp_path / name
    ds.save_as(str(path), enforce_file_format=True)
    return path, pydicom.dcmread(str(path))


def test_rtdose_conditional_references_are_enforced() -> None:
    """C.8.8.3：PLAN 要恰好一個計畫、MULTI_PLAN 至少兩個、FRACTION 要 fraction group、PLAN_OVERVIEW 要概要；
    寫不出參照的類型（BEAM、RECORD…）不寫。"""
    with pytest.raises(ValueError, match="PLAN needs exactly one"):
        _dose(plan_sop_uids=[])
    with pytest.raises(ValueError, match="MULTI_PLAN"):
        _dose(summation_type="MULTI_PLAN")
    with pytest.raises(ValueError, match="Fraction Group"):
        _dose(summation_type="FRACTION")
    with pytest.raises(ValueError, match="Plan Overview"):
        _dose(summation_type="PLAN_OVERVIEW", plan_sop_uids=[])
    for st in ("BEAM", "RECORD", "BRACHY", "CONTROL_POINT"):
        with pytest.raises(ValueError, match=st):
            _dose(summation_type=st)
    with pytest.raises(ValueError, match="defined term"):
        _dose(spatial_transform="RIGID_SCALED")
    ds = _dose(summation_type="FRACTION", fraction_group_number=2)
    assert ds.ReferencedRTPlanSequence[0].ReferencedFractionGroupSequence[0].ReferencedFractionGroupNumber == 2
    assert conformance_problems(ds) == []
    assert "OperatorsName" in ds and ds.OperatorsName == "", "RT Series 的 Operators' Name 是 Type 2"


def test_rtdose_brachy_summation_needs_application_setups() -> None:
    """近接治療的 BRACHY（只算部分 Application Setup）：分次組裡要有 Referenced Brachy Application Setup Sequence。
    重算的近接治療劑量存成 PLAN（整份計畫），引用 RT Plan —— 那個是合格的。"""
    from pydicom.dataset import Dataset
    from pydicom.sequence import Sequence

    ds = _dose(summation_type="FRACTION", fraction_group_number=1)
    ds.DoseSummationType = "BRACHY"
    assert any("Brachy Application Setup" in p for p in conformance_problems(ds))
    ref = Dataset()
    ref.ReferencedBrachyApplicationSetupNumber = 1
    fg = ds.ReferencedRTPlanSequence[0].ReferencedFractionGroupSequence[0]
    fg.ReferencedBrachyApplicationSetupSequence = Sequence([ref])
    assert conformance_problems(ds) == []
    assert conformance_problems(_dose()) == []


def test_rtdose_spatial_transform_and_references_round_trip(tmp_path: Path) -> None:
    """NON_RIGID ＋ DIR 的參照（SOP Class 照寫）＋ 121367；RIGID 沒有物件可參照 → 空的序列（Type 2C）；
    沒有轉換 → NONE、沒有序列；RT Ion Plan 的參照用 RT Ion Plan 的 SOP Class。讀回來參照都還在。"""
    ds = _dose(spatial_transform="NON_RIGID", deformable=True,
               registration_refs=[(str(DEFORMABLE_REGISTRATION_SOP_CLASS), "1.2.9.9")],
               plan_sop_classes={"1.2.9.7": str(RT_ION_PLAN_SOP_CLASS)})  # fmt: skip
    path, back = _roundtrip(ds, tmp_path)
    assert back.SpatialTransformOfDose == "NON_RIGID"
    ref = back.ReferencedSpatialRegistrationSequence[0]
    assert (ref.ReferencedSOPClassUID, ref.ReferencedSOPInstanceUID) == (DEFORMABLE_REGISTRATION_SOP_CLASS, "1.2.9.9")
    assert [c.CodeValue for c in back.DerivationCodeSequence] == ["121367"]
    assert back.ReferencedRTPlanSequence[0].ReferencedSOPClassUID == RT_ION_PLAN_SOP_CLASS
    h = read_dose_header(path)
    assert h.spatial_transform == "NON_RIGID"
    assert h.registration_refs == ((DEFORMABLE_REGISTRATION_SOP_CLASS, "1.2.9.9"),)
    assert dict(h.plan_sop_classes) == {"1.2.9.7": RT_ION_PLAN_SOP_CLASS}
    _, rigid = _roundtrip(_dose(spatial_transform="RIGID"), tmp_path, "rigid.dcm")
    assert rigid.SpatialTransformOfDose == "RIGID" and len(rigid.ReferencedSpatialRegistrationSequence) == 0
    assert "ReferencedSpatialRegistrationSequence" in rigid
    _, plain = _roundtrip(_dose(), tmp_path, "plain.dcm")
    assert plain.SpatialTransformOfDose == "NONE" and "ReferencedSpatialRegistrationSequence" not in plain
    assert plain.ReferencedRTPlanSequence[0].ReferencedSOPClassUID == "1.2.840.10008.5.1.4.1.1.481.5"


def test_plan_overview_for_a_dose_without_a_plan_object(tmp_path: Path) -> None:
    """沒有計畫物件（BNCT）：PLAN_OVERVIEW ＋ Plan Overview Sequence，不參照 RT Plan。"""
    ov = PlanOverview(label="BNCT-ABC123", fractions=1, image_refs=(("1.2.840.10008.5.1.4.1.1.2", "1.2.9.1.1"),),
                      prescriptions=(("PTV D95", 20.0),))  # fmt: skip
    _, back = _roundtrip(_dose(dose_type="EFFECTIVE", summation_type="PLAN_OVERVIEW", plan_sop_uids=[],
                               plan_overview=ov), tmp_path)  # fmt: skip
    assert back.DoseSummationType == "PLAN_OVERVIEW" and "ReferencedRTPlanSequence" not in back
    it = back.PlanOverviewSequence[0]
    assert it.PlanOverviewIndex == 1 and it.RTPlanLabel == "BNCT-ABC123" and it.NumberOfFractionsIncluded == 1
    assert it.ReferencedImageSequence[0].ReferencedSOPInstanceUID == "1.2.9.1.1"
    assert it.PrescriptionOverviewSequence[0].TotalPrescriptionDose == pytest.approx(20.0)
    assert "TreatmentSite" in it and len(it.TreatmentSiteCodeSequence) == 0
    assert conformance_problems(back) == []


def test_chain_spatial_transform_and_save_problems() -> None:
    """運算鏈：DIR 的「套用 REG」→ NON_RIGID ＋ 配準；剛性 → RIGID；資料庫裡已轉換過的劑量沿用參照。
    FRACTION 沒有 fraction group、RECORD 這類 → 不能存。"""
    leaf = {"label": "d", "sop_instance_uid": "1.1", "summation_type": "PLAN", "plan_sop_uids": ["9.9"]}
    dir_node = {"op": "transform", "a": leaf, "b": None,
                "transform": {"kind": "DIR", "reg_id": "dicom:5.5:0", "sop_instance_uid": "5.5", "label": "DIR"}}
    rigid_node = {"op": "transform", "a": leaf, "b": None, "transform": {"kind": "current", "sop_instance_uid": None}}
    assert dose_ops.spatial_transform_of(leaf) == ("NONE", [])
    kind, regs = dose_ops.spatial_transform_of({"op": "add", "a": dir_node, "b": rigid_node})
    assert kind == "NON_RIGID" and [r["sop_instance_uid"] for r in regs] == ["5.5"]
    assert regs[0]["sop_class_uid"] == dose_ops.DEFORMABLE_REGISTRATION_SOP
    assert dose_ops.spatial_transform_of(rigid_node) == ("RIGID", [])
    saved = {**leaf, "spatial_transform": "NON_RIGID",
             "registration_refs": [[dose_ops.DEFORMABLE_REGISTRATION_SOP, "7.7"]]}
    kind, regs = dose_ops.spatial_transform_of({"op": "mul", "a": saved, "b": None, "k": 2})
    assert kind == "NON_RIGID" and regs[0]["sop_instance_uid"] == "7.7"
    assert dose_ops.save_problem(leaf) is None
    assert "fraction group" in str(dose_ops.save_problem({**leaf, "summation_type": "FRACTION"}))
    assert dose_ops.save_problem({**leaf, "summation_type": "FRACTION", "fraction_group_number": 1}) is None
    assert "RECORD" in str(dose_ops.save_problem({**leaf, "summation_type": "RECORD"}))
    assert dose_ops.save_problem({**leaf, "plan_sop_uids": []}) == dose_ops.NO_PLAN_PROBLEM


def test_spatial_registration_type_code_inside_matrix_registration() -> None:
    s = SimpleNamespace(frame_of_reference_uid="1.2.3.4", slice_sop_uids=("1.2.9.1.1",),
                        sop_class_uid="1.2.840.10008.5.1.4.1.1.2", meta={"series_instance_uid": "1.2.9.1"})
    m = SimpleNamespace(frame_of_reference_uid="1.2.3.5", slice_sop_uids=("1.2.9.2.1",),
                        sop_class_uid="1.2.840.10008.5.1.4.1.1.2", meta={"series_instance_uid": "1.2.9.2"})
    ds = rd.build_spatial_registration(fixed=s, moving=m, matrix=np.eye(4), study_uid="1.2.9")
    for it in ds.RegistrationSequence:
        assert "RegistrationTypeCodeSequence" not in it
        assert it.MatrixRegistrationSequence[0].RegistrationTypeCodeSequence[0].CodeValue == "125024"


def test_rtplan_dose_reference_site_without_roi_number() -> None:
    from rtgaia_core.rtplan_export import build_rtplan

    d = SimpleNamespace(beams=[], fractions=2)
    ds = build_rtplan(delivery=d, frame_of_reference_uid="1.2.3", study_uid="1.2.4",
                      prescription=[{"name": "PTV", "dose_gy": 60.0}])  # fmt: skip
    r = ds.DoseReferenceSequence[0]
    assert r.DoseReferenceStructureType == "SITE" and "ReferencedROINumber" not in r and "OperatorsName" in ds
    ds = build_rtplan(delivery=d, frame_of_reference_uid="1.2.3", study_uid="1.2.4", structure_set_sop_uid="1.2.5",
                      prescription=[{"name": "PTV", "dose_gy": 60.0, "roi_number": 3}])  # fmt: skip
    r = ds.DoseReferenceSequence[0]
    assert r.DoseReferenceStructureType == "VOLUME" and r.ReferencedROINumber == 3


# ── 形變搬過去的劑量存成 RTDOSE（API）─────────────────────────────────────────


def _wait_job(s: Session, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while True:
        j = s._get(f"/api/v1/jobs/{job_id}")
        if j["status"] in ("done", "failed"):
            return j
        assert time.time() < deadline, j
        time.sleep(0.05)


def _write_dir_case(root: Path) -> tuple[sr.SynthPair, str, str, str]:
    """配準的合成病例 ＋ moving 上的劑量（參照一份計畫）＋ 資料庫裡的一份 DIR（moving → fixed，真值的位移場）。"""
    pair = sr.write_pair(root)
    c = np.asarray(pair.sphere_moving)
    size, sp = (20, 20, 14), (3.0, 3.0, 3.0)
    origin = tuple(float(v) for v in c - (np.asarray(size) - 1) / 2 * np.asarray(sp))
    dose_uid = _uid("series", "conformdose")
    plan_sop = _uid("plan", "conformref")
    _write_dose(root / "moving" / "dose.dcm", pair.moving, series_uid=dose_uid, plan_sop=plan_sop,  # type: ignore[arg-type]
                origin=origin, spacing=sp, size=size, peak_gy=2.0)  # fmt: skip
    g = Grid(size=(28, 28, 18), spacing=(6.0, 6.0, 6.0), origin=(-81.0, -81.0, -51.0), direction=IDENT,
             frame_of_reference_uid=pair.fixed.frame_of_reference_uid)  # fmt: skip
    nk, nj, ni = g.size[2], g.size[1], g.size[0]
    k, j, i = np.mgrid[0:nk, 0:nj, 0:ni].astype(float)
    world = g.index_to_world(np.stack([i, j, k], -1).reshape(-1, 3))
    dvf = sr.true_u(world).reshape(nk, nj, ni, 3).astype(np.float32)

    def series(img):  # type: ignore[no-untyped-def]
        return SimpleNamespace(frame_of_reference_uid=img.frame_of_reference_uid, slice_sop_uids=tuple(img.sop_uids),
                               sop_class_uid="1.2.840.10008.5.1.4.1.1.2", meta={"series_instance_uid": img.series_uid})

    ct = str(next(pair.fixed.directory.glob("*.dcm")))
    ds = rd.build_deformable_registration(fixed=series(pair.fixed), moving=series(pair.moving),
                                          matrix=sr.rigid_matrix(), dvf=dvf, grid=g, study_uid=pair.fixed.study_uid,
                                          identity=read_identity(ct))  # fmt: skip
    ds.save_as(str(root / "moving" / "dir.dcm"), enforce_file_format=True)
    return pair, dose_uid, str(ds.SeriesInstanceUID), str(ds.SOPInstanceUID)


def test_deformably_mapped_dose_references_the_registration(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """劑量照匯入的 DIR 搬到 fixed 的解剖 → 存入資料庫的 RTDOSE：SpatialTransformOfDose NON_RIGID、參照那份 DIR
    （SOP Class Deformable Spatial Registration）、121367、DerivationDescription 寫明；重新開病例、拿它再運算存檔，
    參照沿用。"""
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    pair, dose_uid, dir_series, dir_sop = _write_dir_case(tmp_path / "case")
    sel = {"image_series_uids": [pair.fixed.series_uid, pair.moving.series_uid], "registration_uids": [dir_series],
           "dose_uids": [dose_uid], "primary_series_uid": pair.fixed.series_uid}  # fmt: skip
    with Session(library_root=str(tmp_path / "case"), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        ops = f"/api/v1/studies/{s.study_id}/dose-ops"
        opts = s._get(f"{ops}/transforms", series_id=dose_uid)["transforms"]
        dir_opt = next(o for o in opts if o["kind"] == "DIR")
        assert dir_opt["sop_instance_uid"] == dir_sop and dir_opt["problem"] is None
        moved = s._post(f"{ops}/transform", {"series_id": dose_uid, "transform_id": dir_opt["transform_id"]})
        assert moved["spatial_transform"] == "NON_RIGID" and moved["save_problem"] is None
        assert [r["sop_instance_uid"] for r in moved["spatial_registrations"]] == [dir_sop]
        job = s._post(f"/api/v1/dose/{moved['series_id']}/save", {"purpose": "library"})
        assert job["registration_exports"] == [], "匯入的 DIR 已經在資料庫裡：不用另外匯出"
        done = _wait_job(s, job["job_id"])
        assert done["status"] == "done" and done["spatial_transform"] == "NON_RIGID", done
        ds = pydicom.dcmread(io.BytesIO(s._client.get(done["download_url"], headers=s._headers).content))
        assert ds.SpatialTransformOfDose == "NON_RIGID"
        ref = ds.ReferencedSpatialRegistrationSequence[0]
        assert (ref.ReferencedSOPClassUID, ref.ReferencedSOPInstanceUID) == (rd.DEFORMABLE_REGISTRATION_SOP, dir_sop)
        assert "121367" in {c.CodeValue for c in ds.DerivationCodeSequence}
        assert "deformably mapped" in ds.DerivationDescription and dir_sop in ds.DerivationDescription
        assert ds.FrameOfReferenceUID == pair.fixed.frame_of_reference_uid
        assert conformance_problems(ds) == []
        saved_series = done["series_instance_uid"]
    # 重新開病例：存好的劑量（在 fixed 的空間）× 2 → 存檔仍是 NON_RIGID、參照同一份 DIR
    sel2 = {**sel, "dose_uids": [saved_series]}
    with Session(library_root=str(tmp_path / "case"), user="dr") as s2:
        s2.load_case(sel2, webgl2=False, tier="C")
        doubled = s2._post(f"/api/v1/studies/{s2.study_id}/dose-ops", {"op": "mul", "a": saved_series, "k": 2})
        assert doubled["spatial_transform"] == "NON_RIGID"
        done2 = _wait_job(s2, s2._post(f"/api/v1/dose/{doubled['series_id']}/save", {})["job_id"])
        ds2 = pydicom.dcmread(io.BytesIO(s2._client.get(done2["download_url"], headers=s2._headers).content))
        assert ds2.SpatialTransformOfDose == "NON_RIGID"
        assert ds2.ReferencedSpatialRegistrationSequence[0].ReferencedSOPInstanceUID == dir_sop
        assert {c.CodeValue for c in ds2.DerivationCodeSequence} >= {"121378", "121367"}


def test_plan_structures_exported_with_the_uid_the_plan_references(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """建議計畫（RT Plan Geometry PATIENT）一定要參照 RTSTRUCT（C.8.8.9.1）：條件用的結構不是同一套匯入的 RTSTRUCT
    時，伺服器先指定 SOP Instance UID、把結構匯出成 RTSTRUCT —— 匯出來的檔案就是那個 UID；使用者的匯出請求不能指定。"""
    import functools

    from rtgaia_core.api.routes_planning import _export_plan_structures
    from synth_dicom import write_synth_case

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    synth = write_synth_case(tmp_path / "case")
    sel = {"image_series_uids": [synth.plan_ct.series_uid], "structure_set_uids": [synth.plan_rs_uid]}
    with Session(library_root=str(tmp_path / "case"), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        app = s._app.state.rtgaia
        server = app.store.by_study(s.study_id, user="dr")
        sids = [sid for sid, _ in server.structures][:2]
        ct = server.dataset.primary
        call = functools.partial(_export_plan_structures, app, server, {"goals": [{"structure_id": x} for x in sids]},
                                 ct, save_to_library=False, anonymize=True, user="dr")  # fmt: skip
        sop, job_id = s._client.portal.call(call)
        assert sop and job_id
        done = _wait_job(s, job_id)
        assert done["status"] == "done", done
        rs = pydicom.dcmread(io.BytesIO(s._client.get(done["download_url"], headers=s._headers).content))
        assert rs.Modality == "RTSTRUCT" and rs.SOPInstanceUID == sop and len(rs.StructureSetROISequence) == len(sids)
        assert "OperatorsName" in rs
        # 使用者的匯出請求帶 sop_instance_uid → 不理（伺服器自己給 UID）
        mine = s._post(f"/api/v1/studies/{s.study_id}/export", {"structure_ids": sids[:1], "sop_instance_uid": sop})
        other = _wait_job(s, mine["job_id"])
        assert other["status"] == "done" and other["result_uid"] != sop
