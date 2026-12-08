"""配準的幾何與 DICOM：

* `registration_map`：fixed → moving 與反方向互為反函數；影像／遮罩照已知的位移搬過去。
* DIR（Deformable Spatial Registration）存檔再讀回，向量、矩陣、網格不變；**方向**：DICOM 的
  x_moving ＝ Post·(Pre·x ＋ D(x)) 跟我們的 A⁻¹·(x ＋ u(x)) 對得上（也測 Pre、Post 都不是單位矩陣的檔案）；
  左手系的網格存檔時第三軸反過來。
* 剛性 REG 存檔再用病例的 REG 讀取器讀回同一個矩陣；DIR 檔在病例讀取器裡只取剛性部分。
* 配準工作的子行程本體（`execute`）：合成的剛性 ＋ 形變找得回來，品質指標合理；形變只比對 moving 有拍到的地方。
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pydicom
import pytest
from rtgaia_core import registration_dicom as rd
from rtgaia_core import registration_jobs as rj
from rtgaia_core import registration_map as rmap
from rtgaia_geom import Grid

IDENT = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def _grid(for_uid: str = "1.2.3.4", size=(20, 18, 16), spacing=(4.0, 4.0, 4.0), origin=(-40.0, -36.0, -30.0),
          direction=IDENT) -> Grid:  # fmt: skip
    return Grid(size=size, spacing=spacing, origin=origin, direction=direction, frame_of_reference_uid=for_uid)


def _bump_field(g: Grid, peak=(5.0, -3.0, 2.0), sigma=14.0) -> np.ndarray:
    nk, nj, ni = g.size[2], g.size[1], g.size[0]
    k, j, i = np.mgrid[0:nk, 0:nj, 0:ni].astype(float)
    ijk = np.stack([i, j, k], -1).reshape(-1, 3)
    w = g.index_to_world(ijk)
    b = np.exp(-np.sum(w**2, axis=1) / (2 * sigma**2))
    return (b[:, None] * np.asarray(peak)[None]).reshape(nk, nj, ni, 3).astype(np.float32)


def _rigid(deg: float, t: tuple[float, float, float]) -> np.ndarray:
    a = np.radians(deg)
    m = np.eye(4)
    m[:3, :3] = [[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]]
    m[:3, 3] = t
    return m


def _series(for_uid: str, series_uid: str, n: int = 3) -> SimpleNamespace:
    sops = tuple(f"{series_uid}.{k + 1}" for k in range(n))
    return SimpleNamespace(frame_of_reference_uid=for_uid, slice_sop_uids=sops,
                           sop_class_uid="1.2.840.10008.5.1.4.1.1.2", meta={"series_instance_uid": series_uid})


def test_mapping_round_trip_and_resampling() -> None:
    g = _grid()
    reg = rmap.Registration("r", "F", "M", _rigid(4.0, (3.0, -2.0, 1.0)), dvf=_bump_field(g), grid=g)
    pts = np.array([[0.0, 0.0, 0.0], [5.0, -4.0, 3.0], [-10.0, 8.0, -6.0]])
    m = reg.fixed_to_moving(pts)
    back = reg.moving_to_fixed(m)
    # 反變換在格點上是準的；格點之間兩次三線性內插（4 mm 網格、σ 14 mm 的位移）差約 3% 的位移量
    assert np.allclose(back, pts, atol=0.25), back - pts
    # 只用剛性的部分
    inv = np.linalg.inv(reg.matrix)
    assert np.allclose(reg.fixed_to_moving(pts, deformable=False), pts @ inv[:3, :3].T + inv[:3, 3])
    # 網格外：形變沒有定義 → NaN（不默默退回剛性）
    assert np.isnan(reg.fixed_to_moving(np.array([[500.0, 0.0, 0.0]]))).all()
    # 影像：純平移 3 mm 的拉回
    shift = rmap.Registration("s", "F", "M", np.eye(4), dvf=np.zeros((*g.size[::-1], 3), np.float32) + [3, 0, 0],
                              grid=g)  # fmt: skip
    vol = np.zeros(g.size[::-1], np.float32)
    vol[:, :, 10] = 1.0  # x ＝ −40 ＋ 40 ＝ 0 mm 這一面
    out = rmap.resample_mapped(vol, g, g, shift.fixed_to_moving, outside=0.0)
    # out(x) ＝ vol(x ＋ 3)：0 mm 的那一面出現在 x ＝ −3 mm（索引 9.25：線性內插分在 9 與 10）
    assert out[5, 5, 9] == pytest.approx(0.75) and out[5, 5, 10] == pytest.approx(0.25)


def test_propagate_block_follows_the_mapping() -> None:
    g = _grid()
    reg = rmap.Registration("s", "F", "M", np.eye(4), dvf=np.zeros((*g.size[::-1], 3), np.float32) + [8, 0, 0], grid=g)
    block = np.ones((4, 4, 4), np.uint8)
    out = rmap.propagate_block(block, (10, 8, 6), g, g, reg.fixed_to_moving, reg.matrix, 8.0)
    assert out is not None
    blk, off = out
    # mask(x) ＝ src(x ＋ 8 mm) → 往 −x 移 2 格
    assert off == (8, 8, 6) and blk.shape == (4, 4, 4)


def test_deformable_dicom_round_trip_and_vector_direction(tmp_path: Path) -> None:
    g = _grid("1.2.3.4")
    dvf = _bump_field(g)
    a = _rigid(5.0, (4.0, -3.0, 2.0))
    ds = rd.build_deformable_registration(fixed=_series("1.2.3.4", "1.2.9.1"), moving=_series("1.2.3.5", "1.2.9.2"),
                                          matrix=a, dvf=dvf, grid=g, study_uid="1.2.9")  # fmt: skip
    assert ds.SOPClassUID == rd.DEFORMABLE_REGISTRATION_SOP and ds.Modality == "REG"
    buf = io.BytesIO()
    ds.save_as(buf, enforce_file_format=True)
    path = tmp_path / "dir.dcm"
    path.write_bytes(buf.getvalue())
    raw = pydicom.dcmread(path)
    item = raw.DeformableRegistrationSequence[0]
    assert item.SourceFrameOfReferenceUID == "1.2.3.5" and raw.FrameOfReferenceUID == "1.2.3.4"
    post = np.asarray([float(v) for v in item.PostDeformationMatrixRegistrationSequence[0]
                       .FrameOfReferenceTransformationMatrix]).reshape(4, 4)  # fmt: skip
    assert np.allclose(post, np.linalg.inv(a), atol=1e-8)
    assert len(item.DeformableRegistrationGridSequence[0].VectorGridData) == g.voxel_count * 12
    [back] = rd.read_deformable_registration(path)
    assert back.fixed_frame_of_reference_uid == "1.2.3.4" and back.moving_frame_of_reference_uid == "1.2.3.5"
    assert np.allclose(back.matrix, a, atol=1e-8) and back.matrix_type == "RIGID"
    assert back.grid == g and np.array_equal(back.dvf, dvf)
    # DICOM 的定義直接算：x_moving ＝ Post·(Pre·x ＋ D(x))，D 取格點 → 跟我們的 fixed_to_moving 一樣
    reg = rmap.Registration("r", "1.2.3.4", "1.2.3.5", back.matrix, dvf=back.dvf, grid=back.grid)
    ijk = np.array([[3, 4, 5], [10, 9, 8], [15, 2, 12]], dtype=float)
    x = g.index_to_world(ijk)
    d = np.stack([dvf[int(k), int(j), int(i)] for i, j, k in ijk])
    want = (x + d) @ post[:3, :3].T + post[:3, 3]
    assert np.allclose(reg.fixed_to_moving(x), want, atol=1e-4)


def test_dicom_with_pre_and_post_matrices(tmp_path: Path) -> None:
    """別的系統寫的 DIR：Pre、Post 都不是單位矩陣 → 換成我們的 A、u 之後，每個格點的對應不變。"""
    g = _grid("1.2.3.4")
    dvf = _bump_field(g, peak=(2.0, 1.0, -3.0))
    pre, post = _rigid(-6.0, (2.0, 1.0, 0.0)), _rigid(9.0, (-5.0, 4.0, 3.0))
    ds = rd.build_deformable_registration(fixed=_series("1.2.3.4", "1.2.9.1"), moving=_series("1.2.3.5", "1.2.9.2"),
                                          matrix=np.eye(4), dvf=dvf, grid=g, study_uid="1.2.9")  # fmt: skip
    item = ds.DeformableRegistrationSequence[0]
    item.PreDeformationMatrixRegistrationSequence[0].FrameOfReferenceTransformationMatrix = [
        float(v) for v in pre.reshape(-1)]  # fmt: skip
    item.PostDeformationMatrixRegistrationSequence[0].FrameOfReferenceTransformationMatrix = [
        float(v) for v in post.reshape(-1)]  # fmt: skip
    path = tmp_path / "other.dcm"
    ds.save_as(str(path), enforce_file_format=True)
    [back] = rd.read_deformable_registration(path)
    reg = rmap.Registration("r", "1.2.3.4", "1.2.3.5", back.matrix, dvf=back.dvf, grid=back.grid)
    ijk = np.array([[3, 4, 5], [10, 9, 8]], dtype=float)
    x = g.index_to_world(ijk)
    d = np.stack([dvf[int(k), int(j), int(i)] for i, j, k in ijk])
    px = x @ pre[:3, :3].T + pre[:3, 3] + d
    want = px @ post[:3, :3].T + post[:3, 3]
    assert np.allclose(reg.fixed_to_moving(x), want, atol=1e-4)


def test_left_handed_grid_is_written_along_row_cross_column(tmp_path: Path) -> None:
    left = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, -1.0)
    g = _grid("1.2.3.4", direction=left, origin=(-40.0, -36.0, 30.0))
    dvf = _bump_field(g)
    ds = rd.build_deformable_registration(fixed=_series("1.2.3.4", "1.2.9.1"), moving=_series("1.2.3.5", "1.2.9.2"),
                                          matrix=np.eye(4), dvf=dvf, grid=g, study_uid="1.2.9")  # fmt: skip
    path = tmp_path / "left.dcm"
    ds.save_as(str(path), enforce_file_format=True)
    [back] = rd.read_deformable_registration(path)
    assert back.grid is not None and back.dvf is not None
    assert back.grid.handedness == 1 and back.grid.origin[2] == pytest.approx(30.0 - 4.0 * 15)
    reg_a = rmap.Registration("a", "1.2.3.4", "1.2.3.5", np.eye(4), dvf=dvf, grid=g)
    reg_b = rmap.Registration("b", "1.2.3.4", "1.2.3.5", np.eye(4), dvf=back.dvf, grid=back.grid)
    pts = g.index_to_world(np.array([[3.0, 4.0, 5.0], [12.0, 7.0, 1.5]]))
    assert np.allclose(reg_a.fixed_to_moving(pts), reg_b.fixed_to_moving(pts), atol=1e-4)


def test_rigid_reg_round_trip_through_the_case_reader(tmp_path: Path) -> None:
    from rtgaia_core.loaders.registration import read_registration, resolve

    a = _rigid(7.0, (10.0, -5.0, 3.0))
    ds = rd.build_spatial_registration(fixed=_series("1.2.3.4", "1.2.9.1"), moving=_series("1.2.3.5", "1.2.9.2"),
                                       matrix=a, study_uid="1.2.9")  # fmt: skip
    path = tmp_path / "reg.dcm"
    ds.save_as(str(path), enforce_file_format=True)
    reg = read_registration(path)
    assert not reg.deformable
    found = resolve([reg], source_for="1.2.3.5", primary_for="1.2.3.4")
    assert found is not None and np.allclose(found.matrix_row_major, a, atol=1e-8)
    # DIR 檔：病例讀取器只拿剛性部分（擺放用），標成 DIR
    g = _grid("1.2.3.4")
    dir_ds = rd.build_deformable_registration(fixed=_series("1.2.3.4", "1.2.9.1"), moving=_series("1.2.3.5", "1.2.9.2"),
                                              matrix=a, dvf=_bump_field(g), grid=g, study_uid="1.2.9")  # fmt: skip
    dir_path = tmp_path / "dir.dcm"
    dir_ds.save_as(str(dir_path), enforce_file_format=True)
    reg2 = read_registration(dir_path)
    assert reg2.deformable
    found2 = resolve([reg2], source_for="1.2.3.5", primary_for="1.2.3.4")
    assert found2 is not None and np.allclose(found2.matrix_row_major, a, atol=1e-8)
    assert "DIR" in (found2.info.description or "")


@pytest.mark.parametrize("method", ["demons", "mind"])
def test_execute_recovers_a_synthetic_deformation(tmp_path: Path, method: str) -> None:
    """工作的子行程本體：剛性起點是真值附近（2 mm 偏差），形變找回高斯位移；HU 差變小、Jacobian 沒有摺疊、
    地標的 TRE 形變後比只用剛性小。"""
    import synth_registration as sr

    fixed = sr.fixed_volume().astype(np.float32)
    moving = sr.moving_volume(fixed).astype(np.float32)
    fg = Grid(size=sr.SIZE, spacing=sr.SPACING, origin=sr.ORIGIN, direction=IDENT, frame_of_reference_uid="1.2.3.4")
    mg = Grid(size=sr.SIZE, spacing=sr.SPACING, origin=sr.moving_origin(), direction=IDENT,
              frame_of_reference_uid="1.2.3.5")  # fmt: skip
    a = sr.rigid_matrix()
    start = a.copy()
    start[:3, 3] += (1.5, -1.0, 1.0)
    lm_fixed = np.array([[15.0, -5.0, 0.0], [5.0, 30.0, 0.0], [22.0, -8.0, 20.0]])
    lm_moving = sr.true_fixed_to_moving(lm_fixed)
    pairs = [{"label": f"L{n}", "fixed": f.tolist(), "moving": m.tolist()} for n, (f, m) in
             enumerate(zip(lm_fixed, lm_moving, strict=True))]  # fmt: skip
    inp = tmp_path / "in"
    rj.write_package(tmp_path, {"fixed": fixed, "moving": moving, "region": None, "config": {
        "type": "deformable", "method": method, "start": "current", "rigid": "run", "params": {"grid_mm": 3.0},
        "region": "body", "initial": start.tolist(), "current": start.tolist(), "fixed_grid": fg.to_wire(),
        "moving_grid": mg.to_wire(), "landmarks": pairs, "device": "auto"}})  # fmt: skip
    res = rj.execute(inp, tmp_path / "out")
    assert np.allclose(np.asarray(res["matrix"])[:3, :3], a[:3, :3], atol=0.02)
    d = res["deformable"]
    assert d["method"] == method
    assert d["rms_after"] < d["rms_before"], d
    assert d["jacobian_negative_fraction"] == 0.0 and d["jacobian_min"] > 0
    assert d["max_mm"] > 2.0
    lm = res["landmarks"]["summary"]
    assert lm["deformable"]["mean"] < lm["rigid"]["mean"], lm
    assert lm["deformable"]["mean"] < 2.5, lm
    assert (tmp_path / "out" / "dvf.npy").is_file()
    grid = Grid.from_wire(json.loads((tmp_path / "out" / "dvf_grid.json").read_text()))
    assert grid.frame_of_reference_uid == "1.2.3.4" and grid.spacing[0] == pytest.approx(3.0)
    progress = json.loads((tmp_path / "out" / "progress.json").read_text())
    assert progress["phase"] == "done" and progress["percent"] == 100.0


def test_check_params_rejects_unknown_and_out_of_range() -> None:
    assert rj.check_params({"grid_mm": 2}) == {"grid_mm": 2.0}
    with pytest.raises(rj.PrepareError, match="不認得"):
        rj.check_params({"nope": 1})
    with pytest.raises(rj.PrepareError):
        rj.check_params({"grid_mm": 0.1})
    with pytest.raises(rj.PrepareError):
        rj.check_params({"iterations": True})


def test_daily_dvf_both_directions() -> None:
    """劑量計算要的「當天 → 計畫」位移場：配準是「當天 fixed、計畫 moving」或反過來都得到同一個場。"""
    g = _grid("D")
    dvf = _bump_field(g, peak=(3.0, 0.0, 0.0))
    reg = rmap.Registration("r", "D", "P", np.eye(4), dvf=dvf, grid=g)
    work = _grid("P", size=(10, 9, 8), spacing=(6.0, 6.0, 6.0), origin=(-27.0, -24.0, -21.0))
    u1, undefined = rmap.daily_dvf(reg, work, "P", "D", np.eye(4))
    assert undefined == 0.0
    inv = reg.inverse_field()
    reg2 = rmap.Registration("r2", "P", "D", np.eye(4), dvf=inv, grid=g)
    u2, _ = rmap.daily_dvf(reg2, work, "P", "D", np.eye(4))
    assert np.abs(u1 - u2).max() < 0.15
    with pytest.raises(ValueError):
        rmap.daily_dvf(reg, work, "P", "X", np.eye(4))


def test_moving_coverage_shrinks_the_imaged_part() -> None:
    """moving 有拍到的地方往內縮（每一軸照間距換成格數）；全部拍到 → None；很薄的 moving 縮少一點、再不夠就不縮。"""
    g = Grid(size=(40, 30, 20), spacing=(1.5, 1.5, 2.5), origin=(0.0, 0.0, 0.0),
             direction=(1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0), frame_of_reference_uid="F")  # fmt: skip
    m = np.zeros((20, 30, 40), dtype=np.float32)
    assert rj.moving_coverage(m, g) is None
    m[12:] = np.nan  # 只拍到下面 12 片（30 mm）
    m[:, :, 35:] = np.nan
    cov = rj.moving_coverage(m, g)
    assert cov is not None and cov.shape == m.shape
    # 5 mm：z 縮 2 片、x 縮 3 格；陣列的邊（不是拍到範圍的邊）不縮
    assert cov[:10, :, :32].all() and not cov[10:].any() and not cov[:, :, 32:].any()
    thin = np.full_like(m, np.nan)
    thin[8:11] = 0.0  # 只有 3 片：縮 5 mm 不剩、縮 2.5 mm 剩 1 片（三分之一）
    cov = rj.moving_coverage(thin, g)
    assert cov is not None and cov[9].all() and cov.sum() == 30 * 40
