"""形變配準（DIR，SimpleITK 的 diffeomorphic demons，Apache 2.0）與它的用途：變形的計畫 CT（當天的解剖、計畫 CT
的 HU）、結構傳到當天、當天的劑量映回計畫的解剖（累積）。

## 空間與方向

全部在**計畫 CT 的網格**上（先剛性對位，`daily_image` 的虛擬 CT 就是 fixed）：
* fixed ＝ 當日影像（HU 已對齊到計畫 CT，視野外是計畫 CT 本身 → 那裡沒有力、位移 ≈ 0）；moving ＝ 計畫 CT。
* DVF u(x)（mm，世界座標的 x／y／z 分量，(z, y, x, 3)）：當天的點 x 對應到計畫的點 x ＋ u(x)（拉回）。
  - 變形的計畫 CT：CT_day(x) ＝ CT(x ＋ u(x))；結構：mask_day(x) ＝ mask(x ＋ u(x))。
  - 當天的劑量映回計畫的解剖：D_plan(y) ＝ D_day(x)，y ＝ x ＋ u(x) → 要反變換 v(y)（`invert`），
    D_plan(y) ＝ D_day(y ＋ v(y))。

## demons

多解析度（縮 4／2／1 倍）、每層 `ITERATIONS`；強度先夾在 −1000…2000
HU。demons 假設兩邊同一個強度（同模態）—— CBCT 先做 HU 的直方圖對齊（`daily_image`）。位移場每一層平滑
`SMOOTH_VOXELS`、每步最多 `MAX_STEP_VOXELS`。

`method`：`auto`（有 GPU → 配準引擎 `registration.engine` 的 GPU demons；沒有 → SimpleITK）、`demons`（引擎，
GPU 或 CPU）、`sitk-demons`（SimpleITK 的 DiffeomorphicDemonsRegistrationFilter，CPU）。兩種實作同一組參數。
`warp`、`invert` 也交給引擎（有 GPU 就在 GPU 上算）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

SHRINK = (4, 2, 1)
ITERATIONS = (80, 50, 25)
SMOOTH_VOXELS = 1.5
"""位移場的高斯平滑（每一層的體素單位）：正則化 —— 以前用 2 mm ÷ 間距，粗的那層只剩 0.2 個體素、幾乎沒有平滑，
真實的肺（4D-Lung）位移跑到 20 mm、脊椎被拉歪、HU 差反而變大。"""
MAX_STEP_VOXELS = 2.0
"""每次更新最多走幾個體素（大位移時不要一步跳過頭）。"""
CLAMP_HU = (-1000.0, 2000.0)


@dataclass
class DeformResult:
    dvf: np.ndarray
    """(z, y, x, 3) mm：當天的點 x → 計畫的點 x ＋ u(x)（世界座標的 x、y、z 分量）。"""
    seconds: float
    rms_before: float
    rms_after: float
    """變形前後 fixed 與（變形的）moving 的 HU 均方根差（比對區域裡）。"""
    max_mm: float
    jacobian_min: float
    """位移場的 Jacobian 行列式最小值（≤ 0 ＝ 摺疊；diffeomorphic demons 理論上不會）。"""


def _image(array: np.ndarray, grid: Any) -> Any:
    from .auto_registration import to_image

    return to_image(array, grid)


def _field_image(dvf: np.ndarray, grid: Any) -> Any:
    import SimpleITK as sitk

    f = sitk.GetImageFromArray(np.ascontiguousarray(dvf, dtype=np.float64), isVector=True)
    f.SetSpacing([float(v) for v in grid.spacing])
    f.SetOrigin([float(v) for v in grid.origin])
    f.SetDirection([float(v) for v in grid.direction])
    return f


DEMONS_METHODS = ("auto", "demons", "sitk-demons")


def demons(fixed: np.ndarray, moving: np.ndarray, grid: Any, *, region: np.ndarray | None = None,
           progress: Any = None, method: str = "auto") -> DeformResult:  # fmt: skip
    """兩組都在 `grid` 上的 HU（(z, y, x)）→ DVF。`region`：rms 的比對區域（None ＝ 全部；力不受限）。
    `progress(fraction)` 可選。"""
    if method not in DEMONS_METHODS:
        raise ValueError(f"method 要是 {'、'.join(DEMONS_METHODS)}（收到 {method}）")
    if method == "auto":
        from .registration.engine import devices

        method = "demons" if devices()["gpu"] else "sitk-demons"
    if method == "demons":
        from .registration import engine

        return engine.register_deformable(
            fixed, moving, grid, method="demons", region=region,
            params={"shrink": SHRINK, "iterations": ITERATIONS, "sigma_diff": SMOOTH_VOXELS,
                    "max_step_voxels": MAX_STEP_VOXELS, "clamp": CLAMP_HU, "mask_metric": False},
            progress=(lambda f, _msg="": progress(f)) if progress is not None else None,
        )  # fmt: skip
    return _sitk_demons(fixed, moving, grid, region=region, progress=progress)


def _sitk_demons(fixed: np.ndarray, moving: np.ndarray, grid: Any, *, region: np.ndarray | None = None,
                 progress: Any = None) -> DeformResult:  # fmt: skip
    import time

    import SimpleITK as sitk

    t0 = time.time()
    lo, hi = CLAMP_HU
    f_full = _image(np.clip(fixed, lo, hi), grid)
    m_full = _image(np.clip(moving, lo, hi), grid)
    field = None
    smallest = min(f_full.GetSize())
    levels = [s for s in SHRINK if smallest // s >= 8] or [1]
    for li, s in enumerate(levels):
        f_l = sitk.Shrink(f_full, [s] * 3) if s > 1 else f_full
        m_l = sitk.Shrink(m_full, [s] * 3) if s > 1 else m_full
        f_l = sitk.SmoothingRecursiveGaussian(f_l, 0.5 * s * float(min(grid.spacing))) if s > 1 else f_l
        m_l = sitk.SmoothingRecursiveGaussian(m_l, 0.5 * s * float(min(grid.spacing))) if s > 1 else m_l
        init = None
        if field is not None:
            init = sitk.Resample(field, f_l, sitk.Transform(), sitk.sitkLinear, 0.0, field.GetPixelID())
        flt = sitk.DiffeomorphicDemonsRegistrationFilter()
        flt.SetNumberOfIterations(ITERATIONS[min(li + SHRINK.index(levels[0]), len(ITERATIONS) - 1)])
        flt.SetSmoothDisplacementField(True)
        flt.SetStandardDeviations(SMOOTH_VOXELS)
        flt.SetMaximumUpdateStepLength(MAX_STEP_VOXELS)
        flt.SetUseImageSpacing(True)
        field = flt.Execute(f_l, m_l, init) if init is not None else flt.Execute(f_l, m_l)
        if progress is not None:
            progress((li + 1) / len(levels))
    assert field is not None
    if field.GetSize() != f_full.GetSize():
        field = sitk.Resample(field, f_full, sitk.Transform(), sitk.sitkLinear, 0.0, field.GetPixelID())
    dvf = sitk.GetArrayFromImage(field).astype(np.float32)
    warped = warp(moving, grid, dvf)
    sel = (region if region is not None else np.ones(fixed.shape, dtype=bool)) & np.isfinite(warped)  # 網格外不算
    rms = lambda a: float(np.sqrt(np.mean((np.clip(a, lo, hi)[sel] - np.clip(fixed, lo, hi)[sel]) ** 2)))  # noqa: E731
    jac = sitk.GetArrayFromImage(sitk.DisplacementFieldJacobianDeterminant(_field_image(dvf, grid)))
    return DeformResult(
        dvf=dvf, seconds=round(time.time() - t0, 2), rms_before=round(rms(moving), 2), rms_after=round(rms(warped), 2),
        max_mm=round(float(np.linalg.norm(dvf, axis=-1).max()), 2), jacobian_min=round(float(jac.min()), 3),
    )  # fmt: skip


def warp(values: np.ndarray, grid: Any, dvf: np.ndarray, *, order: int = 1, outside: float = np.nan) -> np.ndarray:
    """values(x ＋ u(x))：計畫空間的影像／劑量／遮罩拉到當天的解剖（同一個網格）。`order` 0 給遮罩。"""
    from .registration import engine

    return engine.warp(values, grid, dvf, order=order, outside=outside)


def invert(dvf: np.ndarray, grid: Any, *, iterations: int = 20) -> np.ndarray:
    """反變換 v：y ＋ v(y) 是 y 在當天的位置（固定點迭代 v(y) ＝ −u(y ＋ v(y))；平滑、不摺疊的場收斂很快）。"""
    from .registration import engine

    return engine.invert(dvf, grid, iterations=iterations)


def propagate_mask(
    block: np.ndarray, offset_ijk: tuple[int, int, int], mask_grid: Any, dvf: np.ndarray, dvf_grid: Any,
) -> tuple[np.ndarray, tuple[int, int, int]] | None:  # fmt: skip
    """計畫的結構（`block` (k, j, i)、`offset_ijk`，在 `mask_grid` 上）拉到當天的解剖：mask_day(x) ＝ mask(x ＋ u(x))
    （線性內插 ≥ 0.5）。區域 ＝ 結構的外框外擴最大位移；一層一層算（身體這種大結構也不會一次吃掉記憶體）。
    回 (新的 block, 新的 offset)；整個空了 → None。"""
    from scipy.ndimage import map_coordinates

    size = np.asarray(mask_grid.size, dtype=int)  # (i, j, k)
    sp = np.asarray(mask_grid.spacing, dtype=np.float64)
    reach = float(np.linalg.norm(dvf, axis=-1).max()) if dvf.size else 0.0
    margin = np.ceil(reach / sp).astype(int) + 2
    off = np.asarray(offset_ijk, dtype=int)
    bsize = np.asarray(block.shape[::-1], dtype=int)  # (i, j, k)
    lo = np.maximum(0, off - margin)
    hi = np.minimum(size, off + bsize + margin)
    to_world = mask_grid.index_to_world_matrix
    to_dvf = dvf_grid.world_to_index_matrix
    to_mask = mask_grid.world_to_index_matrix
    src = np.asarray(block, dtype=np.float32)
    jj, ii = np.mgrid[lo[1] : hi[1], lo[0] : hi[0]].astype(np.float64)
    out = np.zeros((hi[2] - lo[2], hi[1] - lo[1], hi[0] - lo[0]), dtype=np.uint8)
    for n, k in enumerate(range(lo[2], hi[2])):
        ijk = np.stack([ii.ravel(), jj.ravel(), np.full(ii.size, float(k)), np.ones(ii.size)])
        world = to_world @ ijk
        di = to_dvf @ world
        u = np.stack([map_coordinates(dvf[..., c], [di[2], di[1], di[0]], order=1, mode="constant", cval=0.0)
                      for c in range(3)])  # fmt: skip
        moved = world.copy()
        moved[:3] += u
        mi = to_mask @ moved
        rel = mi[:3] - off[:, None]  # 相對 block 的 (i, j, k)
        val = map_coordinates(src, [rel[2], rel[1], rel[0]], order=1, mode="constant", cval=0.0)
        out[n] = (val.reshape(ii.shape) >= 0.5).astype(np.uint8)
    if not out.any():
        return None
    kk, jy, ix = np.nonzero(out)
    k0, j0, i0 = int(kk.min()), int(jy.min()), int(ix.min())
    cropped = np.ascontiguousarray(out[k0 : kk.max() + 1, j0 : jy.max() + 1, i0 : ix.max() + 1])
    return cropped, (int(lo[0]) + i0, int(lo[1]) + j0, int(lo[2]) + k0)
