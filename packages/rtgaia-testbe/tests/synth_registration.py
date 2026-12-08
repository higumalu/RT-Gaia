"""配準的合成病例：fixed CT（空間 A）與 moving CT（空間 B），兩者之間是已知的剛性 ＋ 平滑形變。

真值（跟 `registration_map` 同一個約定）：fixed 的點 x 對應到 moving 的點 A⁻¹(x ＋ u(x))，A 是 moving → fixed 的
剛性、u 是一個高斯形的局部位移（中心 `BUMP_CENTER`、峰值 `BUMP_MM`）。moving 的影像：M(y) ＝ F(x)，x 解
x ＋ u(x) ＝ A·y（固定點迭代）。另外寫一個剛性 REG（A，讓病例一開始就大致對齊）與 moving 上的 RTSTRUCT（球）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from scipy.ndimage import gaussian_filter, map_coordinates
from synth_dicom import SynthImage, _uid, _write_ct, _write_reg, _write_rtstruct

SPACING = (3.0, 3.0, 3.0)
SIZE = (56, 56, 36)
"""(i, j, k)。"""
ORIGIN = (-82.5, -82.5, -52.5)
BUMP_CENTER = (15.0, -5.0, 0.0)
BUMP_SIGMA_MM = 22.0
BUMP_MM = (6.0, -4.0, 2.0)


def rigid_matrix() -> np.ndarray:
    """A：moving → fixed（繞 z 3°、平移 (4, −3, 2) mm）。"""
    a = np.radians(3.0)
    m = np.eye(4)
    m[:3, :3] = [[np.cos(a), -np.sin(a), 0], [np.sin(a), np.cos(a), 0], [0, 0, 1]]
    m[:3, 3] = (4.0, -3.0, 2.0)
    return m


def true_u(world: np.ndarray) -> np.ndarray:
    """(n, 3) fixed 世界 → u（mm）。"""
    d = world - np.asarray(BUMP_CENTER)
    b = np.exp(-np.sum(d * d, axis=-1) / (2 * BUMP_SIGMA_MM**2))
    return b[:, None] * np.asarray(BUMP_MM)[None, :]


def true_fixed_to_moving(world: np.ndarray) -> np.ndarray:
    p = world + true_u(world)
    inv = np.linalg.inv(rigid_matrix())
    return p @ inv[:3, :3].T + inv[:3, 3]


def _points(origin: tuple[float, float, float]) -> np.ndarray:
    ni, nj, nk = SIZE
    k, j, i = np.mgrid[0:nk, 0:nj, 0:ni].astype(float)
    return np.stack([origin[0] + i * SPACING[0], origin[1] + j * SPACING[1], origin[2] + k * SPACING[2]], -1)


def fixed_volume() -> np.ndarray:
    """(k, j, i) HU：身體橢球、骨、肺、一個高對比的圓柱。"""
    p = _points(ORIGIN)
    X, Y, Z = p[..., 0], p[..., 1], p[..., 2]
    a = np.full(X.shape, -1000.0)
    a[(X / 70) ** 2 + (Y / 55) ** 2 + (Z / 60) ** 2 < 1] = 30.0
    a[((X - 22) / 11) ** 2 + ((Y + 8) / 12) ** 2 + (Z / 50) ** 2 < 1] = 900.0
    a[((X + 28) / 16) ** 2 + ((Y - 4) / 20) ** 2 + ((Z - 10) / 25) ** 2 < 1] = -750.0
    a[((X - 5) / 7) ** 2 + ((Y - 30) / 7) ** 2 < 1] = 600.0
    a[((X - 15) / 9) ** 2 + ((Y + 5) / 9) ** 2 + (Z / 9) ** 2 < 1] = 250.0  # 位移的中心有東西可對
    return gaussian_filter(a, 0.8)


def moving_origin() -> tuple[float, float, float]:
    return (-80.0, -84.0, -50.0)


def moving_volume(fixed: np.ndarray) -> np.ndarray:
    """M(y) ＝ F(x)，x ＋ u(x) ＝ A·y。"""
    y = _points(moving_origin()).reshape(-1, 3)
    a = rigid_matrix()
    z = y @ a[:3, :3].T + a[:3, 3]
    x = z.copy()
    for _ in range(30):
        x = z - true_u(x)
    idx = [(x[:, c] - ORIGIN[c]) / SPACING[c] for c in (2, 1, 0)]
    vals = map_coordinates(fixed, idx, order=1, cval=-1000.0)
    return vals.reshape(SIZE[2], SIZE[1], SIZE[0])


@dataclass
class SynthPair:
    root: Path
    fixed: SynthImage
    moving: SynthImage
    reg_uid: str
    rs_uid: str
    sphere_moving: tuple[float, float, float]
    fixed_volume: np.ndarray


def write_pair(root: str | Path) -> SynthPair:
    root = Path(root)
    study = _uid("study", "regpair")
    fixed_vol = fixed_volume()
    moving_vol = moving_volume(fixed_vol)
    # 影像雜訊（真實的 CT 空氣也有雜訊；沒有的話「視野外的填值」偵測會把整片空氣當成視野外）
    rng = np.random.default_rng(20261022)
    fixed_vol = fixed_vol + rng.normal(0.0, 8.0, fixed_vol.shape)
    moving_vol = moving_vol + rng.normal(0.0, 8.0, moving_vol.shape)
    # moving 上的球：它在 fixed 裡的位置是骨旁邊的高對比球（真值經 A⁻¹(x ＋ u(x))）
    center_fixed = np.array([[15.0, -5.0, 0.0]])
    center_moving = tuple(float(v) for v in true_fixed_to_moving(center_fixed)[0])
    fixed = SynthImage(series_uid=_uid("series", "regfixed"), frame_of_reference_uid=_uid("for", "regA"),
                       study_uid=study, origin=ORIGIN, spacing=SPACING, size=SIZE, series_date="20260601",
                       description="Planning CT synthetic", sphere_center_world=(15.0, -5.0, 0.0),
                       sphere_radius_mm=9.0, directory=root / "fixed" / "CT")  # fmt: skip
    moving = SynthImage(series_uid=_uid("series", "regmoving"), frame_of_reference_uid=_uid("for", "regB"),
                        study_uid=study, origin=moving_origin(), spacing=SPACING, size=SIZE, series_date="20260610",
                        description="Rescan CT synthetic", sphere_center_world=center_moving, sphere_radius_mm=9.0,
                        directory=root / "moving" / "CT")  # fmt: skip

    def values(vol: np.ndarray):  # type: ignore[no-untyped-def]
        # 存成無號整數（截距 −1024）：低於 −1024 的雜訊要先截掉，不然會繞回成 +3 萬多的亮點
        def fn(ii, jj, k):  # type: ignore[no-untyped-def]
            return np.clip(np.rint(vol[k][jj, ii]), -1024, None).astype(np.int32)

        return fn

    _write_ct(fixed, model_name="SOMATOM synthetic", value_fn=values(fixed_vol))
    _write_ct(moving, model_name="SOMATOM synthetic", value_fn=values(moving_vol))
    rs_uid = _uid("series", "regmovingrs")
    _write_rtstruct(root / "moving" / "rs.dcm", moving, series_uid=rs_uid, label="RESCAN", roi_names=["BODY", "LESION"])
    reg_uid = _uid("series", "regpairreg")
    _write_reg(root / "moving" / "reg.dcm", target=fixed, source=moving, matrix_b_to_a=rigid_matrix(),
               series_uid=reg_uid)  # fmt: skip
    return SynthPair(root=root, fixed=fixed, moving=moving, reg_uid=reg_uid, rs_uid=rs_uid,
                     sphere_moving=center_moving, fixed_volume=fixed_vol)  # fmt: skip
