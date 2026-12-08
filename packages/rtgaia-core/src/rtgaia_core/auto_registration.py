"""自動剛性配準（SimpleITK，Apache 2.0）：兩組影像（CT、CBCT、MR…）的 6 自由度剛性變換。

做法（ITK 的標準組合）：Mattes 互資訊（50 個 bin，不同模態、CBCT 的 HU 不準也適用）、VersorRigid3D、
regular-step 梯度下降（參數尺度由物理位移估）、多解析度（縮 4／2／1 倍、平滑 2／1／0 mm）、隨機取樣 10%
（固定種子 → 可重現）。起點：目前的變換（有 REG 或手動調過）或兩組影像強度的質心對齊；起點之後先粗搜平移
（縮 4 倍、±`COARSE_RANGE_MM` 每 `COARSE_STEP_MM` 窮舉）—— CBCT 的視野只拍到一部分時質心差好幾公分，梯度法
從那裡會收斂到錯的地方。

`fixed_mask`／`moving_mask`：只在這個區域算相似度（`body_mask`：身體 ＋ 邊緣、扣掉視野外）—— CBCT 視野外常填 0
（不是空氣），不遮掉的話互資訊會被視野邊緣拉走。

回的矩陣：moving 自己的世界座標 → fixed 的世界座標（row-major 4×4），跟 `FrameGroup.matrix` 同一個方向（fixed 是
primary 時直接就是 moving 的 `transform_to_primary`）。

`method`：`auto`（有 GPU → 配準引擎 `registration.engine` 的 GPU 剛性配準，同一套做法：Mattes 互資訊、多解析度、
粗搜平移、遮罩；沒有 GPU → SimpleITK）、`engine`（引擎，GPU 或 CPU）、`sitk`（SimpleITK）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

SHRINK = (4, 2, 1)
SMOOTH_MM = (2.0, 1.0, 0.0)
SAMPLING = 0.10
SEED = 20261021
MAX_ITERATIONS = 200
COARSE_RANGE_MM = 48.0
COARSE_STEP_MM = 8.0
COARSE_SHRINK = 4
MIN_VOXELS = 8
HISTOGRAM_BINS = 50
CLAMP_HU = (-1000.0, 2000.0)
"""強度先夾在這個範圍：金屬、CT 視野外的填值不要把直方圖撐開。"""


class RegistrationError(ValueError):
    """影像不能配準（對比不夠、重疊太少）。"""


@dataclass
class RigidResult:
    matrix: np.ndarray
    """(4, 4) row-major：moving 世界 → fixed 世界。"""
    metric: float
    iterations: int
    stop: str
    initial: str
    """`given`（目前的變換）｜`moments`（質心對齊）。"""
    seconds: float = 0.0
    history: list[float] = field(default_factory=list)

    @property
    def translation_mm(self) -> list[float]:
        return [float(v) for v in self.matrix[:3, 3]]

    @property
    def rotation_deg(self) -> float:
        """旋轉的總角度（度）。"""
        c = (float(np.trace(self.matrix[:3, :3])) - 1.0) / 2.0
        return float(np.degrees(np.arccos(np.clip(c, -1.0, 1.0))))


def to_image(array: np.ndarray, grid: Any) -> Any:
    """(z, y, x) 陣列 ＋ `Grid` → SimpleITK 影像（方向、間距、原點照 grid；ITK 的方向矩陣也是「第 c 欄 ＝
    第 c 個索引軸」）。"""
    import SimpleITK as sitk

    img = sitk.GetImageFromArray(np.ascontiguousarray(array, dtype=np.float32))
    img.SetSpacing([float(v) for v in grid.spacing])
    img.SetOrigin([float(v) for v in grid.origin])
    img.SetDirection([float(v) for v in grid.direction])
    return img


def _affine_of(transform: Any) -> np.ndarray:
    """SimpleITK 的剛性變換（fixed 點 → moving 點）→ 4×4。"""
    import SimpleITK as sitk

    t = sitk.VersorRigid3DTransform(transform) if not isinstance(transform, sitk.VersorRigid3DTransform) else transform
    m = np.eye(4)
    m[:3, :3] = np.asarray(t.GetMatrix(), dtype=np.float64).reshape(3, 3)
    c = np.asarray(t.GetCenter(), dtype=np.float64)
    m[:3, 3] = np.asarray(t.GetTranslation(), dtype=np.float64) + c - m[:3, :3] @ c
    return m


def outside_view(array: np.ndarray) -> np.ndarray:
    """影像視野外的填值：等於角落最常見的值（≤ −500 或剛好 0）、而且跟邊界相連的區域（CBCT 的圓柱視野外常填 0、
    −1000、−1024 或 −3024；視野裡的空氣有雜訊，不會剛好等於填值）。"""
    from scipy import ndimage

    a = np.asarray(array)
    corners = a[np.ix_([0, -1], [0, -1], [0, -1])].ravel()
    vals, counts = np.unique(corners, return_counts=True)
    fill = float(vals[np.argmax(counts)])
    if not (fill <= -500.0 or fill == 0.0):
        return np.zeros(a.shape, dtype=bool)  # 角落是組織範圍的值：不是填值（沒有視野外）
    lab, _n = ndimage.label(np.isclose(a, fill))
    border = np.unique(np.concatenate([lab[0].ravel(), lab[-1].ravel(), lab[:, 0].ravel(), lab[:, -1].ravel(),
                                       lab[:, :, 0].ravel(), lab[:, :, -1].ravel()]))  # fmt: skip
    return np.isin(lab, border[border > 0])


def body_mask(array: np.ndarray, grid: Any, *, margin_mm: float = 10.0) -> np.ndarray:
    """相似度要算的區域：HU > −500（身體、床板、固定器），扣掉視野外的填值（跟邊界相連、等於角落值的區域 ——
    CBCT 視野外常填 0 或 −1000），再外擴 `margin_mm`（皮膚邊緣的空氣也算進來，邊界才對得準）。"""
    a = np.asarray(array)
    outside = outside_view(a)
    body = (a > -500.0) & ~outside
    import SimpleITK as sitk

    # 外擴用 ITK 的球形核（C++）：scipy 的大結構元素在 512² 的 CT 上要好幾分鐘
    r = [max(1, int(round(margin_mm / float(s)))) for s in grid.spacing]  # (x, y, z)
    img = sitk.GetImageFromArray(body.astype(np.uint8))
    grown = sitk.GetArrayFromImage(sitk.BinaryDilate(img, r, sitk.sitkBall, 0, 1)).astype(bool)
    return grown & ~outside


def _shrink_limit(f_img: Any, m_img: Any, shrink: int) -> int:
    """縮小倍數的上限：縮完每一軸至少 `MIN_VOXELS` 格（ITK 的遞迴高斯要 ≥ 4 格；太小的影像不縮）。"""
    smallest = min(min(f_img.GetSize()), min(m_img.GetSize()))
    return max(1, min(shrink, smallest // MIN_VOXELS))


def _coarse_translation(f_img: Any, m_img: Any, tx: Any, f_mask: Any, m_mask: Any) -> Any:
    """起點附近窮舉平移（旋轉不動）：縮 `COARSE_SHRINK` 倍、Mattes 互資訊；回最好的那個（新的變換）。"""
    import SimpleITK as sitk

    k = _shrink_limit(f_img, m_img, COARSE_SHRINK)
    f_s = sitk.Shrink(f_img, [k] * 3)
    m_s = sitk.Shrink(m_img, [k] * 3)
    reg = sitk.ImageRegistrationMethod()
    reg.SetMetricAsMattesMutualInformation(numberOfHistogramBins=32)
    reg.SetMetricSamplingStrategy(reg.RANDOM)
    reg.SetMetricSamplingPercentage(0.5, SEED)
    # 粗搜只用 moving 的遮罩（扣掉 CBCT 視野外的填值）：兩邊都只剩身體時，平移到範圍邊上、兩個身體只剩一角重疊，
    # 少數樣本的互資訊反而最高（合成假體從質心開始會被拉到 ±48 mm 的角落）
    del f_mask
    if m_mask is not None:
        reg.SetMetricMovingMask(sitk.Shrink(m_mask, [k] * 3))
    reg.SetInterpolator(sitk.sitkLinear)
    n = int(round(COARSE_RANGE_MM / COARSE_STEP_MM))
    reg.SetOptimizerAsExhaustive([0, 0, 0, n, n, n], stepLength=COARSE_STEP_MM)
    reg.SetOptimizerScales([1.0, 1.0, 1.0, 1.0, 1.0, 1.0])
    start = sitk.VersorRigid3DTransform(tx)
    reg.SetInitialTransform(start, inPlace=False)
    try:
        best = reg.Execute(f_s, m_s)
    except RuntimeError:
        return start  # 縮小後對比不夠（直方圖撐不開）：從原本的起點走
    inner = best.GetNthTransform(0) if isinstance(best, sitk.CompositeTransform) else best
    return sitk.VersorRigid3DTransform(inner)


def rigid(
    fixed: np.ndarray, fixed_grid: Any, moving: np.ndarray, moving_grid: Any, *,
    initial_moving_to_fixed: np.ndarray | None = None, fixed_mask: np.ndarray | None = None,
    moving_mask: np.ndarray | None = None, progress: Any = None, method: str = "auto",
) -> RigidResult:  # fmt: skip
    """`fixed`、`moving` 是 (z, y, x) 的 HU（或任何強度）；`initial_moving_to_fixed`：起點（None ＝ 質心對齊）。"""
    if method not in RIGID_METHODS:
        raise ValueError(f"method 要是 {'、'.join(RIGID_METHODS)}（收到 {method}）")
    if method == "auto":
        from .registration.engine import devices

        method = "engine" if devices()["gpu"] else "sitk"
    if method == "engine":
        from .registration import engine

        lo, hi = CLAMP_HU
        return engine.register_rigid(
            np.clip(fixed, lo, hi), fixed_grid, np.clip(moving, lo, hi), moving_grid,
            initial=initial_moving_to_fixed, fixed_mask=fixed_mask, moving_mask=moving_mask, metric="mi", dof=6,
            progress=(lambda f, _msg="": progress(f)) if progress is not None else None,
        )  # fmt: skip
    return _sitk_rigid(fixed, fixed_grid, moving, moving_grid, initial_moving_to_fixed=initial_moving_to_fixed,
                       fixed_mask=fixed_mask, moving_mask=moving_mask, progress=progress)  # fmt: skip


RIGID_METHODS = ("auto", "engine", "sitk")


def _sitk_rigid(
    fixed: np.ndarray, fixed_grid: Any, moving: np.ndarray, moving_grid: Any, *,
    initial_moving_to_fixed: np.ndarray | None = None, fixed_mask: np.ndarray | None = None,
    moving_mask: np.ndarray | None = None, progress: Any = None,
) -> RigidResult:  # fmt: skip
    import time

    import SimpleITK as sitk

    t0 = time.time()
    lo, hi = CLAMP_HU
    f_img = to_image(np.clip(fixed, lo, hi), fixed_grid)
    m_img = to_image(np.clip(moving, lo, hi), moving_grid)
    tx = sitk.VersorRigid3DTransform()
    if initial_moving_to_fixed is not None:
        # ITK 的變換是 fixed → moving：起點的反矩陣
        inv = np.linalg.inv(np.asarray(initial_moving_to_fixed, dtype=np.float64))
        centre = np.asarray(f_img.TransformContinuousIndexToPhysicalPoint([(s - 1) / 2 for s in f_img.GetSize()]))
        tx.SetCenter(centre.tolist())
        tx.SetMatrix(inv[:3, :3].ravel().tolist())
        tx.SetTranslation((inv[:3, :3] @ centre + inv[:3, 3] - centre).tolist())
        how = "given"
    else:
        tx = sitk.VersorRigid3DTransform(sitk.CenteredTransformInitializer(
            f_img, m_img, sitk.VersorRigid3DTransform(), sitk.CenteredTransformInitializerFilter.MOMENTS))  # fmt: skip
        how = "moments"
    f_mask = sitk.Cast(to_image(np.asarray(fixed_mask, dtype=np.uint8), fixed_grid), sitk.sitkUInt8) \
        if fixed_mask is not None else None
    m_mask = sitk.Cast(to_image(np.asarray(moving_mask, dtype=np.uint8), moving_grid), sitk.sitkUInt8) \
        if moving_mask is not None else None
    if COARSE_RANGE_MM > 0:
        tx = _coarse_translation(f_img, m_img, tx, f_mask, m_mask)
    reg = sitk.ImageRegistrationMethod()
    reg.SetMetricAsMattesMutualInformation(numberOfHistogramBins=HISTOGRAM_BINS)
    reg.SetMetricSamplingStrategy(reg.RANDOM)
    reg.SetMetricSamplingPercentage(SAMPLING, SEED)
    if f_mask is not None:
        reg.SetMetricFixedMask(f_mask)
    if m_mask is not None:
        reg.SetMetricMovingMask(m_mask)
    reg.SetInterpolator(sitk.sitkLinear)
    reg.SetOptimizerAsRegularStepGradientDescent(
        learningRate=1.0, minStep=1e-4, numberOfIterations=MAX_ITERATIONS, relaxationFactor=0.5,
        gradientMagnitudeTolerance=1e-8,
    )  # fmt: skip
    reg.SetOptimizerScalesFromPhysicalShift()
    reg.SetShrinkFactorsPerLevel([_shrink_limit(f_img, m_img, s) for s in SHRINK])
    reg.SetSmoothingSigmasPerLevel(list(SMOOTH_MM))
    reg.SmoothingSigmasAreSpecifiedInPhysicalUnitsOn()
    reg.SetInitialTransform(tx, inPlace=False)
    history: list[float] = []
    total = MAX_ITERATIONS * len(SHRINK)

    def on_iteration() -> None:
        history.append(float(reg.GetMetricValue()))
        if progress is not None:
            progress(min(0.99, len(history) / total))

    reg.AddCommand(sitk.sitkIterationEvent, on_iteration)
    try:
        final = reg.Execute(f_img, m_img)
    except RuntimeError as exc:
        raise RegistrationError(f"配準失敗：影像在比對區域裡的對比不夠（{str(exc).splitlines()[-1][:120]}）") from exc
    # Execute 回的是合成變換（只有一個）：取出剛性那個
    inner = final.GetNthTransform(0) if isinstance(final, sitk.CompositeTransform) else final
    fixed_to_moving = _affine_of(inner)
    return RigidResult(
        matrix=np.linalg.inv(fixed_to_moving), metric=float(reg.GetMetricValue()),
        iterations=int(reg.GetOptimizerIteration()), stop=str(reg.GetOptimizerStopConditionDescription()),
        initial=how, seconds=round(time.time() - t0, 2), history=history,
    )  # fmt: skip
