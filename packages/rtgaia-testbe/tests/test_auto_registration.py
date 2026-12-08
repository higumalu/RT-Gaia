"""自動剛性配準（SimpleITK Mattes 互資訊）：合成假體找回已知的平移 ＋ 旋轉（CT 對 CT、CBCT 類：截斷視野外填 0、
HU 縮放偏移、雜訊）；API 只回提議、接受後 `POST /transforms`（`source: auto`）才改對位。"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_core import auto_registration as ar
from rtgaia_geom import Grid
from scipy.ndimage import gaussian_filter, map_coordinates

IDENT = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def _phantom() -> tuple[np.ndarray, Grid]:
    n = (60, 96, 96)
    g = Grid(size=(96, 96, 60), spacing=(2.0, 2.0, 3.0), origin=(-96.0, -96.0, -90.0), direction=IDENT,
             frame_of_reference_uid="F")  # fmt: skip
    z, y, x = np.mgrid[0 : n[0], 0 : n[1], 0 : n[2]].astype(float)
    X, Y, Z = g.origin[0] + x * 2.0, g.origin[1] + y * 2.0, g.origin[2] + z * 3.0
    a = np.full(n, -1000.0)
    a[(X / 80) ** 2 + (Y / 60) ** 2 + (Z / 85) ** 2 < 1] = 30.0
    a[((X - 25) / 12) ** 2 + ((Y + 10) / 14) ** 2 + (Z / 70) ** 2 < 1] = 900.0  # 骨
    a[((X + 30) / 18) ** 2 + ((Y - 5) / 22) ** 2 + ((Z - 20) / 30) ** 2 < 1] = -750.0  # 肺
    a[((X - 5) / 8) ** 2 + ((Y - 35) / 8) ** 2 < 1] = 600.0
    return gaussian_filter(a, 0.7), g


def _moving(fixed: np.ndarray, g: Grid, m: np.ndarray, origin: tuple[float, float, float]) -> tuple[np.ndarray, Grid]:
    """moving 影像：moving 世界的點 p 的值 ＝ fixed 在 m·p 的值（m：moving → fixed）。"""
    gm = Grid(size=g.size, spacing=g.spacing, origin=origin, direction=IDENT, frame_of_reference_uid="M")
    n = fixed.shape
    z, y, x = np.mgrid[0 : n[0], 0 : n[1], 0 : n[2]].astype(float)
    pm = np.stack([origin[0] + x * g.spacing[0], origin[1] + y * g.spacing[1], origin[2] + z * g.spacing[2]], -1)
    pf = pm @ m[:3, :3].T + m[:3, 3]
    idx = [(pf[..., k] - g.origin[k]) / g.spacing[k] for k in (2, 1, 0)]
    return map_coordinates(fixed, idx, order=1, cval=-1000.0), gm


def _rigid(deg: float, t: tuple[float, float, float]) -> np.ndarray:
    a = np.radians(deg)
    m = np.eye(4)
    m[:3, :3] = [[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]]
    m[:3, 3] = t
    return m


def _error_mm(found: np.ndarray, true: np.ndarray) -> float:
    pts = np.array([[0, 0, 0, 1], [60, 40, 50, 1], [-60, -40, -50, 1], [60, -40, 0, 1]], dtype=float)
    return float(np.max(np.linalg.norm((pts @ found.T - pts @ true.T)[:, :3], axis=1)))


def test_rigid_recovers_a_known_shift_and_rotation() -> None:
    fixed, g = _phantom()
    true = _rigid(4.0, (7.0, -5.0, 9.0))
    moving, gm = _moving(fixed, g, true, (-90.0, -100.0, -80.0))
    moving = moving + np.random.default_rng(0).normal(0, 20, moving.shape)
    r = ar.rigid(fixed, g, moving, gm)
    assert r.initial == "moments"
    assert _error_mm(r.matrix, true) < 0.5, (r.matrix, r.stop)
    assert r.rotation_deg == pytest.approx(4.0, abs=0.2)
    # 從接近的起點（目前的對位）開始也一樣
    near = _rigid(2.0, (5.0, -3.0, 6.0))
    r2 = ar.rigid(fixed, g, moving, gm, initial_moving_to_fixed=near)
    assert r2.initial == "given" and _error_mm(r2.matrix, true) < 0.5


def test_cbct_like_truncated_view_with_shifted_hu() -> None:
    """CBCT 類：視野是半徑 70 mm 的圓柱、z 只有中間 60%，視野外填 0（不是空氣）；HU ＝ 0.9 × CT ＋ 40、雜訊 30。
    遮罩（`body_mask`）把填值扣掉 —— 不遮的話互資訊會被視野邊緣拉走。"""
    fixed, g = _phantom()
    true = _rigid(-3.0, (-6.0, 4.0, -7.0))
    moving, gm = _moving(fixed, g, true, (-96.0, -96.0, -90.0))
    moving = 0.9 * moving + 40.0 + np.random.default_rng(1).normal(0, 30, moving.shape)
    z, y, x = np.mgrid[0 : moving.shape[0], 0 : moving.shape[1], 0 : moving.shape[2]].astype(float)
    r_xy = np.hypot(gm.origin[0] + x * 2.0, gm.origin[1] + y * 2.0)
    fov = (r_xy < 70.0) & (z >= 12) & (z < 48)
    moving = np.where(fov, moving, 0.0)
    mask = ar.body_mask(moving, gm)
    assert not mask[~fov].any(), "視野外的填值不算"
    assert mask[fov & (moving > -500)].all()
    r = ar.rigid(fixed, g, moving, gm, fixed_mask=ar.body_mask(fixed, g), moving_mask=mask)
    assert _error_mm(r.matrix, true) < 1.0, (r.matrix, r.stop)


def test_api_proposes_and_the_accepted_transform_is_marked_auto(tmp_path) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_testbe import Session
    from synth_dicom import write_synth_case

    synth = write_synth_case(tmp_path / "case")
    sel = {"image_series_uids": [synth.plan_ct.series_uid, synth.cbct.series_uid],
           "registration_uids": [synth.reg_uid]}  # fmt: skip
    with Session(library_root=str(tmp_path / "case"), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        sid = s.study_id
        def groups() -> list[dict]:
            return s.grids(webgl2=False, tier="C")["frame_groups"]

        primary = next(f["series_id"] for f in groups() if f["role"] == "primary")
        cbct = next(f["series_id"] for f in groups() if f["role"] == "secondary")
        url = f"/api/v1/studies/{sid}/registration/auto"
        with pytest.raises(RuntimeError, match="BAD_SERIES"):
            s._post(url, {"moving_series_id": primary})
        with pytest.raises(RuntimeError, match="F5"):
            s._post(url, {"moving_series_id": primary, "fixed_series_id": cbct})
        with pytest.raises(RuntimeError, match="NO_SERIES"):
            s._post(url, {"moving_series_id": "nope"})
        with pytest.raises(RuntimeError, match="BAD_START"):
            s._post(url, {"moving_series_id": cbct, "start": "guess"})
        before = next(f for f in groups() if f["series_id"] == cbct)
        # 合成病例的影像太小、幾乎沒有對比：可能配不出來 → 清楚的錯誤（不是 500）、對位不動
        try:
            out = s._post(url, {"moving_series_id": cbct})
            matrix = out["matrix"]
            assert out["fixed_series_id"] == primary and len(matrix) == 16 and out["start"] == "current"
            m = np.asarray(matrix).reshape(4, 4, order="F")
            assert np.allclose(m[:3, :3] @ m[:3, :3].T, np.eye(3), atol=1e-6) and np.linalg.det(m[:3, :3]) > 0
        except RuntimeError as exc:
            assert "REGISTRATION_FAILED" in str(exc)
            matrix = before["transform_to_primary"]
        assert next(f for f in groups() if f["series_id"] == cbct) == before, "只是提議：對位沒變"
        applied = s._post("/api/v1/transforms", {"kind": "rigid", "moving_series_id": cbct, "matrix": matrix,
                                                 "apply_to_frame_group": True, "source": "auto"})  # fmt: skip
        assert applied["frame_group"]["registration"]["source"] == "auto"
