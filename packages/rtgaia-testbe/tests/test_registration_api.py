"""影像配準的 API（合成病例 `synth_registration`：已知的剛性 ＋ 平滑形變）：

送出剛性 → 等工作 → 接受換掉對位（`source: auto`）；送出形變 → 指標、地標 TRE → 接受存成病例的配準 → 位移大小、
Jacobian、變形後的影像（暫存圖層）、粗位移場、地標表 → 結構傳到 fixed（位置對）→ 劑量照形變搬過去 →
存成 DIR（下載與存入資料庫）→ 重新開病例：匯入的 DIR 出現在配準清單、位移場跟存的一樣、次要影像照它的剛性部分擺放；
當日影像的劑量計算用存的配準（不重算）。
"""

from __future__ import annotations

import base64
import io
import time
from pathlib import Path

import numpy as np
import pydicom
import pytest
import synth_registration as sr
from rtgaia_core import registration_dicom as rd
from rtgaia_testbe import Session
from synth_dicom import _uid, _write_dose


def _wait(s: Session, url: str, timeout: float = 180.0) -> dict:
    deadline = time.time() + timeout
    while True:
        row = s._get(url)
        if row["status"] in ("done", "failed"):
            return row
        if time.time() > deadline:
            raise TimeoutError(row)
        time.sleep(0.1)


def _wait_job(s: Session, job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while True:
        j = s._get(f"/api/v1/jobs/{job_id}")
        if j["status"] in ("done", "failed"):
            return j
        if time.time() > deadline:
            raise TimeoutError(j)
        time.sleep(0.05)


def _write_case(root: Path) -> tuple[sr.SynthPair, str]:
    pair = sr.write_pair(root)
    c = np.asarray(pair.sphere_moving)
    size, sp = (20, 20, 14), (3.0, 3.0, 3.0)
    origin = tuple(float(v) for v in c - (np.asarray(size) - 1) / 2 * np.asarray(sp))
    dose_uid = _uid("series", "regmovingdose")
    _write_dose(root / "moving" / "dose.dcm", pair.moving, series_uid=dose_uid, plan_sop=None, origin=origin,  # type: ignore[arg-type]
                spacing=sp, size=size, peak_gy=2.0)  # fmt: skip
    return pair, dose_uid


def _matrix_error_mm(found: np.ndarray, true: np.ndarray) -> float:
    pts = np.array([[0, 0, 0, 1], [50, 30, 30, 1], [-50, -30, -30, 1]], dtype=float)
    return float(np.max(np.linalg.norm((pts @ found.T - pts @ true.T)[:, :3], axis=1)))


def test_registration_end_to_end(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    pair, dose_uid = _write_case(tmp_path / "case")
    sel = {"image_series_uids": [pair.fixed.series_uid, pair.moving.series_uid], "registration_uids": [pair.reg_uid],
           "primary_series_uid": pair.fixed.series_uid,
           "structure_set_uids": [pair.rs_uid], "dose_uids": [dose_uid]}  # fmt: skip
    with Session(library_root=str(tmp_path / "case"), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        sid = s.study_id
        base = f"/api/v1/studies/{sid}/registrations"

        def groups() -> list[dict]:
            return s.grids(webgl2=False, tier="C")["frame_groups"]

        fixed_id = next(f["series_id"] for f in groups() if f["role"] == "primary")
        moving_id = next(f["series_id"] for f in groups() if f["role"] == "secondary")
        listing = s._get(base)
        assert listing["registrations"] == [] and "gpu" in listing["devices"]
        for body, code in [
            ({"moving_series_id": moving_id, "type": "affine"}, "BAD_TYPE"),
            ({"moving_series_id": fixed_id}, "BAD_SERIES"),
            ({"moving_series_id": moving_id, "params": {"nope": 1}}, "BAD_PARAMS"),
            ({"moving_series_id": moving_id, "type": "deformable", "method": "magic"}, "BAD_METHOD"),
            ({"moving_series_id": moving_id, "region": "no_such_structure"}, "NO_STRUCTURE"),
        ]:
            with pytest.raises(RuntimeError, match=code):
                s._post(base, body)

        # ── 剛性：從質心對齊開始（REG 的對位不算），找回真值 ─────────────────────
        job = s._post(base, {"moving_series_id": moving_id, "type": "rigid", "start": "moments"})
        assert job["summary"]["type"] == "rigid" and job["status"] == "queued"
        row = _wait(s, f"{base}/jobs/{job['job_id']}")
        assert row["status"] == "done", row
        res = row["registration"]
        assert _matrix_error_mm(np.asarray(res["matrix"]), sr.rigid_matrix()) < 2.0, res
        acc = s._post(f"{base}/jobs/{job['job_id']}/accept", {})
        assert acc["frame_group"]["registration"]["source"] == "auto"
        assert acc["registration"]["kind"] == "rigid" and acc["registration"]["source"] == "auto"
        again = s._post(f"{base}/jobs/{job['job_id']}/accept", {"apply_to_frame_group": False})
        assert again["registration"]["registration_id"] == acc["registration"]["registration_id"], "接受兩次是同一個"

        # 地標：病灶中心（fixed 的真值位置 ↔ moving 的真值位置）
        fixed_for = next(f["frame_of_reference_uid"] for f in groups() if f["role"] == "primary")
        moving_for = next(f["frame_of_reference_uid"] for f in groups() if f["role"] == "secondary")
        p_fixed = [15.0, -5.0, 0.0]
        p_moving = [float(v) for v in pair.sphere_moving]
        s.create_measurement({"kind": "landmark", "label": "L1", "frameOfReferenceUid": moving_for,
                              "pairFrameOfReferenceUid": fixed_for, "points": p_moving + p_fixed, "viewReference": None,
                              "provenance": {"source": "user-edit", "parent_hash": None, "module_version": "0.1.0",
                                             "view_reference": None,
                                             "created_at": "2026-10-22T00:00:00Z"}})  # fmt: skip

        # ── 形變：沿用目前（剛剛接受的）對位，再做形變 ─────────────────────────────
        job2 = s._post(base, {"moving_series_id": moving_id, "type": "deformable", "rigid": "current",
                              "params": {"grid_mm": 3.0}})  # fmt: skip
        row2 = _wait(s, f"{base}/jobs/{job2['job_id']}")
        assert row2["status"] == "done", row2
        d = row2["registration"]["deformable"]
        assert d["rms_after"] < d["rms_before"] and d["jacobian_negative_fraction"] == 0.0, d
        lm = row2["registration"]["landmarks"]["summary"]
        assert lm["deformable"]["mean"] < lm["rigid"]["mean"], lm
        acc2 = s._post(f"{base}/jobs/{job2['job_id']}/accept", {"label": "rescan DIR"})
        assert "frame_group" not in acc2, "形變預設不換對位"
        reg = acc2["registration"]
        reg_id = reg["registration_id"]
        assert reg["kind"] == "deformable" and reg["label"] == "rescan DIR" and reg["grid"]["spacing"] == [3.0] * 3
        assert {r["registration_id"] for r in s._get(base)["registrations"]} >= {reg_id}

        # 顯示：位移大小、Jacobian、變形後的影像
        mag = s._post(f"{base}/{reg_id}/display", {"what": "magnitude"})
        assert mag["quantity"] == "displacement" and mag["summary"]["max_gy"] > 2.0
        jac = s._post(f"{base}/{reg_id}/display", {"what": "jacobian"})
        assert jac["quantity"] == "displacement" and 0 < jac["summary"]["min_gy"] <= 1.0 <= jac["summary"]["max_gy"]
        img = s._post(f"{base}/{reg_id}/display", {"what": "warped_image"})
        assert img["layer_id"].startswith("image:")
        warped = s.image(img["series_id"])
        assert warped is not None
        with pytest.raises(RuntimeError, match="BAD_WHAT"):
            s._post(f"{base}/{reg_id}/display", {"what": "nope"})

        # 粗位移場
        f = s._get(f"{base}/{reg_id}/field")
        n = f["grid"]["size"]
        data = np.frombuffer(base64.b64decode(f["data"]), dtype="<f4").reshape(n[2], n[1], n[0], 3)
        assert np.isfinite(data).all() and f["max_mm"] > 2.0

        # 地標表
        t = s._get(f"{base}/{reg_id}/landmarks")
        assert len(t["pairs"]) == 1 and t["pairs"][0]["deformable"] < t["pairs"][0]["rigid"], t

        # ── 結構：moving 的病灶 → fixed 的解剖，中心在真值附近 ────────────────────────
        structs = {x["name"]: x for x in s._get(f"/api/v1/studies/{sid}/structures")}
        lesion = next(v for k, v in structs.items() if k.endswith("LESION"))
        out = s._post(f"{base}/{reg_id}/propagate", {"structure_ids": [lesion["structure_id"]]})
        assert len(out["created"]) == 1, out
        new_id = out["created"][0]["structure_id"]
        header, arr = s.mask(new_id)
        assert header["frame_of_reference_uid"] == fixed_for
        mg = s._app.state.rtgaia.store.by_study(sid, user="dr").mask_grid_for(fixed_for).grid
        kk, jj, ii = np.nonzero(arr)
        centre = mg.index_to_world(np.stack([ii, jj, kk], 1).mean(0) + np.asarray(header["offset_ijk"]))
        assert np.linalg.norm(centre - np.asarray(p_fixed)) < 3.0, centre
        with pytest.raises(RuntimeError, match="BAD_STRUCTURES"):
            s._post(f"{base}/{reg_id}/propagate", {"structure_ids": []})

        # ── 劑量：moving 的劑量照形變搬到 fixed ──────────────────────────────────────
        ops = f"/api/v1/studies/{sid}/dose-ops"
        opts = s._get(f"{ops}/transforms", series_id=dose_uid)["transforms"]
        dir_opt = next(o for o in opts if o["kind"] == "DIR" and o["reg_id"] == reg_id)
        assert dir_opt["target_frame_of_reference_uid"] == fixed_for and dir_opt["problem"] is None
        moved = s._post(f"{ops}/transform", {"series_id": dose_uid, "transform_id": dir_opt["transform_id"]})
        assert moved["frame_of_reference_uid"] == fixed_for
        assert moved["summary"]["max_gy"] == pytest.approx(2.0, rel=0.1)

        # ── 存成 DIR：下載 ＋ 存入資料庫 ─────────────────────────────────────────────
        exp = s._post(f"{base}/{reg_id}/export", {"purpose": "download"})
        done = _wait_job(s, exp["job_id"])
        assert done["status"] == "done", done
        raw = s._client.get(done["download_url"], headers=s._headers).content
        ds = pydicom.dcmread(io.BytesIO(raw))
        assert ds.SOPClassUID == rd.DEFORMABLE_REGISTRATION_SOP and ds.FrameOfReferenceUID == fixed_for
        assert ds.DeformableRegistrationSequence[0].SourceFrameOfReferenceUID == moving_for
        rigid_id = acc["registration"]["registration_id"]
        exp_rigid = _wait_job(s, s._post(f"{base}/{rigid_id}/export", {})["job_id"])
        ds_rigid = pydicom.dcmread(io.BytesIO(s._client.get(exp_rigid["download_url"], headers=s._headers).content))
        assert ds_rigid.SOPClassUID == rd.SPATIAL_REGISTRATION_SOP
        lib = _wait_job(s, s._post(f"{base}/{reg_id}/export", {"purpose": "library"})["job_id"])
        assert lib["status"] == "done" and lib["saved_to_library"] is True, lib
        dir_series = lib["series_instance_uid"]
        # 資料頁：DIR 掛在 moving 影像底下、方向指向 fixed
        rows = s.catalog_rt(pair.moving.series_uid)
        dir_row = next(r for r in rows if r["series_instance_uid"] == dir_series)
        assert dir_row["direction"]["deformable"] is True
        assert dir_row["direction"]["to_series_uid"] == pair.fixed.series_uid
        recs = s._get("/api/v1/export-records", case_id=s.case_id)["items"]
        assert {r["kind"] for r in recs if r["export_id"] in (exp["job_id"], lib["job_id"])} == {"reg"}
        stored_field = data

        # 刪掉存的配準
        s._delete(f"{base}/{rigid_id}")
        assert rigid_id not in {r["registration_id"] for r in s._get(base)["registrations"]}
        s._post(f"{base}/jobs/{job2['job_id']}/accept", {})  # 已接受：還是同一個
        with pytest.raises(RuntimeError, match="NO_REGISTRATION"):
            s._delete(f"{base}/nope")

    # ── 重新開病例：只選 DIR（不選剛性 REG）→ 次要影像照它的剛性部分擺放、配準清單有它 ────────────
    sel2 = {"image_series_uids": [pair.fixed.series_uid, pair.moving.series_uid], "registration_uids": [dir_series],
            "primary_series_uid": pair.fixed.series_uid,
            "structure_set_uids": [pair.rs_uid]}  # fmt: skip
    with Session(library_root=str(tmp_path / "case"), user="dr2") as s2:
        s2.load_case(sel2, webgl2=False, tier="C")
        base2 = f"/api/v1/studies/{s2.study_id}/registrations"
        fg = next(f for f in s2.grids(webgl2=False, tier="C")["frame_groups"] if f["role"] == "secondary")
        assert fg["registration"]["source"] == "REG" and "DIR" in fg["registration"]["description"]
        regs = s2._get(base2)["registrations"]
        imported = next(r for r in regs if r["source"] == "dicom")
        assert imported["kind"] == "deformable" and imported["moving_series_id"] is not None
        f2 = s2._get(f"{base2}/{imported['registration_id']}/field")
        n2 = f2["grid"]["size"]
        data2 = np.frombuffer(base64.b64decode(f2["data"]), dtype="<f4").reshape(n2[2], n2[1], n2[0], 3)
        assert np.allclose(data2, stored_field, atol=1e-5), "匯入的位移場 ＝ 存的"
        with pytest.raises(RuntimeError, match="READ_ONLY"):
            s2._delete(f"{base2}/{imported['registration_id']}")
        aligned = s2._post(f"{base2}/{imported['registration_id']}/align", {})
        assert aligned["frame_group"]["registration"]["source"] == "auto"


def test_dosecalc_uses_a_stored_registration(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """當日影像的劑量計算選病例裡存的形變配準：不重算 demons，摘要記著配準、載入後有映回計畫解剖的劑量。存成 RTDOSE
    時配準跟著匯出；資料庫那一份被刪掉之後重新匯出；RTDOSE 建不出來就不匯出配準。"""
    from synth_dicom import write_synth_case

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    synth = write_synth_case(tmp_path / "case")
    # 合成計畫的 AP 射束缺控制點欄位（流程測試引擎不收）：拿掉它（同 test_deformable）
    plan_path = tmp_path / "case" / "plan_0" / "plan.dcm"
    ds = pydicom.dcmread(plan_path)
    ds.BeamSequence = [b for b in ds.BeamSequence if b.BeamName != "AP"]
    fg = ds.FractionGroupSequence[0]
    fg.ReferencedBeamSequence = [r for r in fg.ReferencedBeamSequence if r.ReferencedBeamNumber != 3]
    ds.save_as(plan_path)
    sel = {"image_series_uids": [synth.plan_ct.series_uid, synth.cbct.series_uid], "plan_uids": [synth.plan_uid],
           "registration_uids": [synth.reg_uid], "structure_set_uids": [synth.plan_rs_uid]}  # fmt: skip
    with Session(library_root=str(tmp_path / "case"), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        cbct = next(f["series_id"] for f in s.grids(webgl2=False, tier="C")["frame_groups"] if f["role"] == "secondary")
        base = f"/api/v1/studies/{s.study_id}/registrations"
        # 計畫 CT（fixed）← CBCT（moving）；合成影像很小：剛性沿用 REG
        job = s._post(base, {"moving_series_id": cbct, "type": "deformable", "rigid": "current", "region": "none"})
        row = _wait(s, f"{base}/jobs/{job['job_id']}")
        assert row["status"] == "done", row
        reg_id = s._post(f"{base}/jobs/{job['job_id']}/accept", {})["registration"]["registration_id"]
        calc = f"/api/v1/studies/{s.study_id}/dosecalc"
        body = {"plan_sop_uid": synth.plan_sop_uid, "engine": "pipeline-test", "grid": "ct", "image_series_id": cbct}
        with pytest.raises(RuntimeError, match="BAD_REGISTRATION"):
            s._post(calc, {**body, "registration_id": "nope"})
        out = s._post(calc, {**body, "registration_id": reg_id, "hu_method": "override"})
        d = out["summary"]["daily_image"]["deformable"]
        assert d["registration_id"] == reg_id and "rms_before" not in d, "用存的、不重算"
        deadline = time.time() + 120
        while True:
            r = next(j for j in s._get(calc)["jobs"] if j["job_id"] == out["job_id"])
            if r["status"] in ("done", "failed"):
                break
            assert time.time() < deadline
            time.sleep(0.2)
        assert r["status"] == "done", r
        loaded = s._post(f"{calc}/{out['job_id']}/load", {})["results"]
        mapped = next(x for x in loaded if "plan anatomy (DIR)" in x["text"])
        # 映回計畫解剖的劑量存成 RTDOSE：NON_RIGID，參照用到的配準 —— 還沒存成 DICOM → 跟著匯出一份到資料庫
        # （PS3.3 C.8.8.3）；之後再存就參照同一份，不再匯出
        assert mapped["spatial_transform"] == "NON_RIGID"
        assert [r["reg_id"] for r in mapped["spatial_registrations"]] == [reg_id]
        saved = s._post(f"/api/v1/dose/{mapped['series_id']}/save", {"purpose": "library"})
        [companion] = saved["registration_exports"]
        assert companion["registration_id"] == reg_id
        reg_done = _wait_job(s, companion["job_id"])
        assert reg_done["status"] == "done" and reg_done["saved_to_library"] is True, reg_done
        assert reg_done["sop_class_uid"] == rd.DEFORMABLE_REGISTRATION_SOP
        dose_done = _wait_job(s, saved["job_id"])
        assert dose_done["status"] == "done", dose_done
        ds = pydicom.dcmread(io.BytesIO(s._client.get(dose_done["download_url"], headers=s._headers).content))
        assert ds.SpatialTransformOfDose == "NON_RIGID" and "121367" in {c.CodeValue for c in ds.DerivationCodeSequence}
        ref = ds.ReferencedSpatialRegistrationSequence[0]
        assert ref.ReferencedSOPInstanceUID == companion["sop_instance_uid"] == reg_done["result_uid"]
        assert ref.ReferencedSOPClassUID == rd.DEFORMABLE_REGISTRATION_SOP
        entry = next(r for r in s._get(base)["registrations"] if r["registration_id"] == reg_id)
        assert entry["sop_instance_uid"] == companion["sop_instance_uid"], "存入資料庫的那一份記在配準上"
        again = s._post(f"/api/v1/dose/{mapped['series_id']}/save", {})
        assert again["registration_exports"] == []
        ds2 = pydicom.dcmread(io.BytesIO(s._client.get(_wait_job(s, again["job_id"])["download_url"],
                                                       headers=s._headers).content))  # fmt: skip
        assert ds2.ReferencedSpatialRegistrationSequence[0].ReferencedSOPInstanceUID == companion["sop_instance_uid"]
        # 資料庫裡那一份被刪掉之後再存：不能參照不存在的物件
        gone = s._client.delete(f"/api/v1/catalog/series/{reg_done['series_instance_uid']}", params={"force": "true"},
                                headers=s._headers)  # fmt: skip
        assert gone.status_code == 200, gone.text
        save_url = f"/api/v1/dose/{mapped['series_id']}/save"

        def export_jobs() -> set[str]:
            return {j["job_id"] for j in s._get("/api/v1/jobs") if j["kind"] == "export"}

        # RTDOSE 建不出來 → 配準也不匯出（不留下沒人參照的檔）
        before = export_jobs()
        with monkeypatch.context() as m:
            m.setattr("rtgaia_core.rtdose_export.build_rtdose", lambda **_kw: (_ for _ in ()).throw(ValueError("no")))
            with pytest.raises(RuntimeError):
                s._post(save_url, {"purpose": "library"})
        assert export_jobs() == before
        third = s._post(save_url, {"purpose": "library"})
        [renewed] = third["registration_exports"]
        assert renewed["registration_id"] == reg_id and renewed["sop_instance_uid"] != companion["sop_instance_uid"]
        assert _wait_job(s, renewed["job_id"])["status"] == "done"
        ds3 = pydicom.dcmread(io.BytesIO(s._client.get(_wait_job(s, third["job_id"])["download_url"],
                                                       headers=s._headers).content))  # fmt: skip
        assert ds3.ReferencedSpatialRegistrationSequence[0].ReferencedSOPInstanceUID == renewed["sop_instance_uid"]
        entry = next(r for r in s._get(base)["registrations"] if r["registration_id"] == reg_id)
        assert entry["sop_instance_uid"] == renewed["sop_instance_uid"]
