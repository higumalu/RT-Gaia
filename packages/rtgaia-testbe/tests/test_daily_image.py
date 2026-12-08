"""在當日影像（CBCT）上算劑量：照對位重取樣到計畫 CT 網格的虛擬 CT —— 視野外用計畫 CT 補、HU 三種處理
（直方圖對齊、校正曲線、分區覆寫）、沒對位拒算；API 帶 `image_series_id` 的劑量計算。"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
from rtgaia_core import daily_image as di
from rtgaia_geom import FrameGroup, Grid, RegistrationInfo

IDENT = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def _series(sid: str, grid: Grid, values: np.ndarray, modality: str = "CT") -> SimpleNamespace:
    return SimpleNamespace(series_id=sid, grid=grid, frame_of_reference_uid=grid.frame_of_reference_uid,
                           modality=modality, kind="image", image=lambda g, f, v=values: v)  # fmt: skip


def _case(shift: tuple[float, float, float], source: str = "REG"):  # type: ignore[no-untyped-def]
    """計畫 CT 40×40×20（2.5 mm）：水 0 HU 的圓柱 ＋ 骨 1000；CBCT：同解剖但 HU ＝ 0.8 × CT − 60、半徑 30 mm 的視野
    （外面填 −1000），空間 B 相對 A 平移 `shift`。"""
    g_ct = Grid(size=(40, 40, 20), spacing=(2.5, 2.5, 2.5), origin=(-50.0, -50.0, -25.0), direction=IDENT,
                frame_of_reference_uid="A")  # fmt: skip
    z, y, x = np.mgrid[0:20, 0:40, 0:40].astype(float)
    X, Y = -50 + 2.5 * x, -50 + 2.5 * y
    ct = np.where(np.hypot(X, Y) < 40, 0.0, -1000.0)
    ct[np.hypot(X - 10, Y) < 6] = 1000.0
    m = np.eye(4)
    m[:3, 3] = shift  # B → A
    origin_b = (-50.0 - shift[0], -50.0 - shift[1], -25.0 - shift[2])
    g_cb = Grid(size=(40, 40, 20), spacing=(2.5, 2.5, 2.5), origin=origin_b, direction=IDENT,
                frame_of_reference_uid="B")  # fmt: skip
    cb = np.where(np.hypot(X, Y) < 30, 0.8 * ct - 60.0, -1000.0)  # 同一個解剖、B 的座標：體素一一對應
    fg = [FrameGroup.primary_of("A", "ct"),
          FrameGroup.secondary_rigid("B", "cbct", m, registration=RegistrationInfo(source=source))]  # fmt: skip
    session = SimpleNamespace(frame_groups=fg)
    return session, _series("ct", g_ct, ct.astype(np.float32)), _series("cbct", g_cb, cb.astype(np.float32), "CBCT")


def test_virtual_ct_maps_the_cbct_onto_the_plan_ct_and_fills_outside_the_view() -> None:
    session, ct, cb = _case((5.0, 0.0, 0.0))
    hu_ct = ct.image(None, 0)
    out, info = di.virtual_ct(session, ct, cb, ct_hu=hu_ct, hu_method="histogram", image_calibration=None,
                              ct_calibration={})  # fmt: skip
    assert info["registration"] == "REG" and 0.4 < info["fov_body_fraction"] < 0.8
    z, y, x = np.mgrid[0:20, 0:40, 0:40].astype(float)
    r = np.hypot(-50 + 2.5 * x, -50 + 2.5 * y)
    inner = r < 25
    # 直方圖對齊：CBCT 的 0.8·CT − 60 換回計畫 CT 的 HU（骨 1000、水 0）
    assert np.abs(out[inner] - hu_ct[inner]).max() < 60.0
    outside = (r > 33) & (r < 38)
    assert np.array_equal(out[outside], hu_ct[outside]), "視野外照計畫 CT"


def test_override_and_calibration_methods() -> None:
    from rtgaia_dosecalc import ct_calibration as cc

    session, ct, cb = _case((0.0, 0.0, 0.0))
    hu_ct = ct.image(None, 0)
    out, info = di.virtual_ct(session, ct, cb, ct_hu=hu_ct, hu_method="override", image_calibration=None,
                              ct_calibration={})  # fmt: skip
    vals = set(np.unique(out[hu_ct > -500]).tolist())
    assert vals <= {-1000.0, -750.0, 20.0, 700.0, 0.0, 1000.0} and {20.0, 700.0} <= vals
    assert [c["name"] for c in info["override_classes"]] == ["air", "lung", "soft_tissue", "bone"]
    cal = cc.builtin_calibration()
    same, _ = di.virtual_ct(session, ct, cb, ct_hu=hu_ct, hu_method="calibration", image_calibration=cal,
                            ct_calibration=cal)  # fmt: skip
    z, y, x = np.mgrid[0:20, 0:40, 0:40].astype(float)
    inner = np.hypot(-50 + 2.5 * x, -50 + 2.5 * y) < 25
    assert np.allclose(same[inner], cb.image(None, 0)[inner], atol=2.0), "同一條曲線 → HU 不變"
    with pytest.raises(di.DailyImageError) as e:
        di.virtual_ct(session, ct, cb, ct_hu=hu_ct, hu_method="calibration", image_calibration=None, ct_calibration=cal)
    assert e.value.code == "NO_CALIBRATION"
    with pytest.raises(di.DailyImageError) as e:
        di.virtual_ct(session, ct, cb, ct_hu=hu_ct, hu_method="guess", image_calibration=None, ct_calibration=cal)
    assert e.value.code == "BAD_HU_METHOD"


def test_unregistered_image_in_another_space_is_rejected() -> None:
    session, ct, cb = _case((0.0, 0.0, 0.0), source="none")
    with pytest.raises(di.DailyImageError) as e:
        di.virtual_ct(session, ct, cb, ct_hu=ct.image(None, 0), hu_method="histogram", image_calibration=None,
                      ct_calibration={})  # fmt: skip
    assert e.value.code == "NOT_REGISTERED"


def test_api_calculates_on_the_cbct(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_testbe import Session
    from synth_dicom import write_synth_case

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    import pydicom

    synth = write_synth_case(tmp_path / "case")
    # 合成計畫的 AP 射束只為讀取器的測試而寫（控制點不完整）：拿掉，只算弧
    plan_path = tmp_path / "case" / "plan_0" / "plan.dcm"
    ds = pydicom.dcmread(plan_path)
    ds.BeamSequence = [b for b in ds.BeamSequence if b.BeamName != "AP"]
    fg = ds.FractionGroupSequence[0]
    fg.ReferencedBeamSequence = [r for r in fg.ReferencedBeamSequence if r.ReferencedBeamNumber != 3]
    ds.save_as(plan_path)
    sel = {"image_series_uids": [synth.plan_ct.series_uid, synth.cbct.series_uid], "plan_uids": [synth.plan_uid],
           "registration_uids": [synth.reg_uid]}  # fmt: skip
    with Session(library_root=str(tmp_path / "case"), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        groups = s.grids(webgl2=False, tier="C")["frame_groups"]
        cbct = next(f["series_id"] for f in groups if f["role"] == "secondary")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        body = {"plan_sop_uid": synth.plan_sop_uid, "engine": "pipeline-test", "grid": "ct"}
        job = s._post(base, {**body, "image_series_id": cbct, "hu_method": "override"})
        d = job["summary"]["daily_image"]
        assert d["image_series_id"] == cbct and d["hu_method"] == "override" and d["registration"] == "REG"
        with pytest.raises(RuntimeError, match="BAD_HU_METHOD"):
            s._post(base, {**body, "image_series_id": cbct, "hu_method": "guess"})
        with pytest.raises(RuntimeError, match="NO_IMAGE"):
            s._post(base, {**body, "image_series_id": "nope"})
        plain = s._post(base, body)
        assert plain["summary"]["daily_image"] is None
