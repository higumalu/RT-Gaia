"""形變配準（SimpleITK diffeomorphic demons）：合成假體找回已知的平滑形變、反變換一致、劑量映回計畫的解剖還原；
API 的劑量計算帶 `deformable`：變形的計畫 CT 上算、載入時多一份映回計畫解剖的劑量。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest
from rtgaia_core import deformable as de
from rtgaia_core import dosecalc_jobs
from test_auto_registration import _phantom


def _bump(g, shape):  # type: ignore[no-untyped-def]
    nz, ny, nx = shape
    z, y, x = np.mgrid[0:nz, 0:ny, 0:nx].astype(float)
    X, Y, Z = g.origin[0] + x * g.spacing[0], g.origin[1] + y * g.spacing[1], g.origin[2] + z * g.spacing[2]
    b = np.exp(-((X - 20) ** 2 + (Y + 5) ** 2 + Z**2) / (2 * 25.0**2))
    u = np.zeros((*shape, 3), np.float32)
    u[..., 0], u[..., 1] = 6.0 * b, -3.0 * b
    return u, b


def test_demons_recovers_a_smooth_deformation_and_its_inverse() -> None:
    ct, g = _phantom()
    u, b = _bump(g, ct.shape)
    day = de.warp(ct, g, u, outside=-1000.0)
    r = de.demons(day, ct, g)
    assert r.rms_after < 0.65 * r.rms_before and r.jacobian_min > 0.3  # 正則化讓銳利的骨邊留一點差
    near = (ct > -500) & (b > 0.3)
    err = np.linalg.norm(r.dvf - u, axis=-1)[near]
    assert float(err.mean()) < 1.2 and float(np.percentile(err, 95)) < 2.0
    assert np.array_equal(de.warp(ct, g, np.zeros_like(u)), ct.astype(np.float32)), "零位移 ＝ 不變"
    v = de.invert(u, g)
    back = v + np.stack([de.warp(u[..., c], g, v, outside=0.0) for c in range(3)], axis=-1)
    assert float(np.abs(back[ct > -500]).max()) < 0.05, "y ＋ v(y) ＋ u(y ＋ v(y)) ＝ y"


def test_dose_of_the_day_maps_back_to_the_plan_anatomy() -> None:
    """計畫解剖上的劑量 P；當天的解剖（u）上看到的是 D_day(x) ＝ P(x ＋ u(x)) → 映回 ＝ P（形變區域裡）。"""
    ct, g = _phantom()
    u, b = _bump(g, ct.shape)
    nz, ny, nx = ct.shape
    z, y, x = np.mgrid[0:nz, 0:ny, 0:nx].astype(float)
    plan = (60.0 * np.exp(-(((x - 55) * 2.0) ** 2 + ((y - 45) * 2.0) ** 2) / (2 * 30.0**2))).astype(np.float32)
    day = de.warp(plan, g, u)
    back = dosecalc_jobs.map_to_plan_anatomy(day, g, u, g)
    inner = (b > 0.2) & np.isfinite(back)
    assert np.abs(back[inner] - plan[inner]).max() < 0.5, "Gy"
    assert np.abs(day[inner] - plan[inner]).max() > 2.0, "形變本身會讓劑量差好幾 Gy"


def test_structures_propagate_to_the_day() -> None:
    """球（半徑 15 mm、中心 (10, −5, 0)）、位移場處處 u ＝ (4, 0, −3) mm：當天的球 ＝ mask(x ＋ u) → 中心移到 c − u。
    結構在自己的網格（1 mm）、位移場在粗的網格（2.5 mm）。"""
    from rtgaia_geom import Grid

    ident = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    mg = Grid(size=(80, 80, 60), spacing=(1.0, 1.0, 1.0), origin=(-30.0, -40.0, -30.0), direction=ident,
              frame_of_reference_uid="A")  # fmt: skip
    dg = Grid(size=(40, 40, 30), spacing=(2.5, 2.5, 2.5), origin=(-45.0, -55.0, -40.0), direction=ident,
              frame_of_reference_uid="A")  # fmt: skip
    k, j, i = np.mgrid[0:60, 0:80, 0:80].astype(float)
    X, Y, Z = -30 + i, -40 + j, -30 + k
    full = ((X - 10) ** 2 + (Y + 5) ** 2 + Z**2 <= 15**2).astype(np.uint8)
    kk, jj, ii = np.nonzero(full)
    off = (int(ii.min()), int(jj.min()), int(kk.min()))
    block = full[kk.min() : kk.max() + 1, jj.min() : jj.max() + 1, ii.min() : ii.max() + 1]
    dvf = np.zeros((30, 40, 40, 3), np.float32)
    dvf[..., 0], dvf[..., 2] = 4.0, -3.0
    out = de.propagate_mask(block, off, mg, dvf, dg)
    assert out is not None
    nb, (oi, oj, ok) = out
    kz, jy, ix = np.nonzero(nb)
    centre = (-30 + oi + ix.mean(), -40 + oj + jy.mean(), -30 + ok + kz.mean())
    assert centre == pytest.approx((6.0, -5.0, 3.0), abs=0.2)
    assert int(nb.sum()) == pytest.approx(int(block.sum()), rel=0.02), "體積不變"
    assert de.propagate_mask(block, off, mg, np.full_like(dvf, 500.0), dg) is None, "推到網格外 → 空的"


def test_api_deformable_dose_on_the_cbct(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import pydicom
    from rtgaia_testbe import Session
    from synth_dicom import write_synth_case

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    synth = write_synth_case(tmp_path / "case")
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
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        body = {"plan_sop_uid": synth.plan_sop_uid, "engine": "pipeline-test", "grid": "ct"}
        with pytest.raises(RuntimeError, match="DEFORMABLE_NEEDS_IMAGE"):
            s._post(base, {**body, "deformable": True})
        with pytest.raises(RuntimeError, match="DEFORMABLE_HU"):
            s._post(base, {**body, "deformable": True, "image_series_id": cbct, "hu_method": "override"})
        job = s._post(base, {**body, "deformable": True, "image_series_id": cbct})
        d = job["summary"]["daily_image"]
        assert d["hu_method"] == "histogram" and d["deformable"]["grid_mm"] == dosecalc_jobs.DEFORMABLE_SPACING_MM
        import time

        deadline = time.time() + 120
        while True:
            row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job["job_id"])
            if row["status"] in ("done", "failed"):
                break
            assert time.time() < deadline
            time.sleep(0.2)
        assert row["status"] == "done", row
        loaded = s._post(f"{base}/{job['job_id']}/load", {})["results"]
        labels = [r["text"] for r in loaded]
        assert any("plan anatomy (DIR)" in x for x in labels), labels
        # 結構傳到當天
        structs = {x["name"]: x["structure_id"] for x in s._get(f"/api/v1/studies/{s.study_id}/structures")}
        ptv = structs["PTV"]
        out = s._post(f"{base}/{job['job_id']}/propagate", {"structure_ids": [ptv]})
        assert out["created"][0]["name"] == "PTV (DIR)" or out["empty"] == ["PTV"]
        with pytest.raises(RuntimeError, match="BAD_STRUCTURES"):
            s._post(f"{base}/{job['job_id']}/propagate", {"structure_ids": []})
        plain = s._post(base, body)
        with pytest.raises(RuntimeError, match="NO_DVF|NOT_DONE"):
            s._post(f"{base}/{plain['job_id']}/propagate", {"structure_ids": [ptv]})
        disp = next(r for r in loaded if "|u| mm" in r["text"])
        assert disp["quantity"] == "displacement"
        layers = {lay["contentRef"]: lay for lay in s.state.get("layers") or []}
        if disp["series_id"] in layers:
            assert layers[disp["series_id"]]["kind"] == "displacement"


LUNG = Path(__file__).resolve().parents[3] / "data" / "demo" / "4dlung" / "4d_lung" / "113_HM10395"


@pytest.mark.skipif(not LUNG.is_dir(), reason="要 data/demo/4dlung（4D-Lung #113，CC BY，不在 repo 裡）")
def test_4d_lung_phase_00_to_50() -> None:
    """真實的 4D CT（TCIA 4D-Lung #113，CC BY）：0% 相位變形到 50%，把 0% 的輪廓傳過去跟 50% 的輪廓比。
    肺的密度在吸氣／吐氣之間本來就會變，HU 差不適合評估肺的 DIR —— 用結構：
    Tumor Dice 至少 +0.05、LN Dice 至少 +0.15 且重心誤差 < 2 mm、脊椎（各相位的輪廓相同）移動 < 2 mm。
    2026-10-21：Tumor 0.762 → 0.845（重心 4.1 → 3.6 mm）、LN 0.518 → 0.787（4.73 → 1.13 mm）、
    脊椎 1.0 → 0.89（1.45 mm）。"""
    import pydicom
    import SimpleITK as sitk
    from rtgaia_core.dose_ops import resample_onto
    from rtgaia_core.loaders.rtstruct import read_rtstruct
    from rtgaia_geom import Grid

    study = sorted(p for p in LUNG.iterdir() if p.is_dir())[0]
    rs: dict[str, tuple[Path, str]] = {}
    for p in study.rglob("*.dcm"):
        ds = pydicom.dcmread(p, stop_before_pixels=True)
        if ds.Modality == "RTSTRUCT":
            phase = str(ds.StructureSetROISequence[0].ROIName).split("_c")[-1]
            ref = ds.ReferencedFrameOfReferenceSequence[0].RTReferencedStudySequence[0]
            rs[phase] = (p, str(ref.RTReferencedSeriesSequence[0].SeriesInstanceUID))
    reader = sitk.ImageSeriesReader()
    dirs = sorted({str(q.parent) for q in study.rglob("*.dcm")})

    def ct(uid: str) -> tuple[np.ndarray, Grid]:
        d = next(d for d in dirs if uid in (reader.GetGDCMSeriesIDs(d) or []))
        reader.SetFileNames(reader.GetGDCMSeriesFileNames(d, uid))
        img = reader.Execute()
        g = Grid(size=img.GetSize(), spacing=img.GetSpacing(), origin=img.GetOrigin(), direction=img.GetDirection(),
                 frame_of_reference_uid="F")  # fmt: skip
        return sitk.GetArrayFromImage(img).astype(np.float32), g

    a00, g00 = ct(rs["00"][1])
    a50, g50 = ct(rs["50"][1])
    work = dosecalc_jobs.ct_extent_grid(g00, dosecalc_jobs.DEFORMABLE_SPACING_MM)
    eye = np.eye(4)
    moving = np.nan_to_num(resample_onto(a00, g00, eye, work, eye), nan=-1000.0)
    fixed = np.nan_to_num(resample_onto(a50, g50, eye, work, eye), nan=-1000.0)
    dvf = de.demons(fixed, moving, work).dvf

    def full(block: np.ndarray, off: tuple[int, int, int], g: Grid) -> np.ndarray:
        m = np.zeros(tuple(g.size)[::-1], dtype=bool)
        i, j, k = off
        m[k : k + block.shape[0], j : j + block.shape[1], i : i + block.shape[2]] = block > 0
        return m

    def com(m: np.ndarray) -> np.ndarray:
        k, j, i = np.nonzero(m)
        return np.asarray(g00.spacing) * np.array([i.mean(), j.mean(), k.mean()])

    def dice(a: np.ndarray, b: np.ndarray) -> float:
        return float(2 * (a & b).sum() / (a.sum() + b.sum()))

    got = {}
    for roi in ("Tumor", "LN", "Vertebra"):
        s00 = read_rtstruct(rs["00"][0], g00, strict_frame_of_reference=False, only={f"{roi}_c00"})[0]
        s50 = read_rtstruct(rs["50"][0], g50, strict_frame_of_reference=False, only={f"{roi}_c50"})[0]
        ref, before = full(s50.block, s50.offset_ijk, g50), full(s00.block, s00.offset_ijk, g00)
        out = de.propagate_mask(s00.block, tuple(s00.offset_ijk), g00, dvf, work)
        assert out is not None, roi
        after = full(out[0], out[1], g00)
        got[roi] = (dice(before, ref), dice(after, ref), float(np.linalg.norm(com(after) - com(ref))),
                    float(np.linalg.norm(com(after) - com(before))))  # fmt: skip
    assert got["Tumor"][1] >= got["Tumor"][0] + 0.05, got
    assert got["LN"][1] >= got["LN"][0] + 0.15 and got["LN"][2] < 2.0, got
    assert got["Vertebra"][3] < 2.0, got
