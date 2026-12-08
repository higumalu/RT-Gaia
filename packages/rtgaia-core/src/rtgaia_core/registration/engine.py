"""影像配準引擎（剛性／仿射＋形變），GPU（CuPy）加速、沒有 GPU 時用 NumPy／SciPy 跑同一份演算法。

## 介面

* `devices()`：{"gpu": bool, "reason": str, "name": str}。
* `register_rigid(fixed, fixed_grid, moving, moving_grid, …)` → `RigidResult`：`matrix` 是 moving 世界 → fixed
  世界（row-major 4×4，跟 `auto_registration`、`FrameGroup.matrix` 同方向）。方法見 `rigid` 模組。
* `register_deformable(fixed, moving, grid, method=…)` → `DeformableResult`：兩組影像在同一個 `grid` 上（moving
  已經剛性重取樣到 fixed 的網格）。`dvf` 是 (z, y, x, 3) float32、世界座標 (x, y, z) 分量的 mm：fixed 的點 x 對應到
  moving 的點 x ＋ u(x)（拉回；跟 `deformable` 一樣）。
  - `demons`：diffeomorphic demons（ESM 對稱力），同模態（CT–CT、直方圖對齊後的 CBCT）；`demons` 模組。
  - `bspline`：三次 B-spline FFD ＋ 彎曲能量，相似度 `mi`／`lncc`／`mse`（`params["metric"]`）；每一趟限制係數保證
    不摺疊；`bspline` 模組。不同模態時互資訊會靠扭曲解剖拉高（MR → CT 的腦沒動也被拉好幾 mm）→ 用 `mind`。
  - `mind`：MIND-SSC 描述子上的 demons，不同模態（MR → CT）；`mind` 模組。
* `warp`、`invert`、`jacobian`：位移場的套用、反變換、Jacobian 行列式（GPU 上分段算，大網格也不會吃光記憶體）。
* `landmark_tre`：地標的目標配準誤差（mm）。

`device`：`auto`（有 GPU 就用；GPU 記憶體不夠 → 改用 CPU）、`gpu`、`cpu`。`progress(fraction, message)` 可選。
同一個輸入的結果是確定的：取樣用固定種子、GPU 上不用浮點 atomic（見 `_backend`）。GPU 與 CPU 的結果只差浮點
誤差（單精度內插）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..auto_registration import RegistrationError
from ..auto_registration import RigidResult as _BaseRigid
from ..deformable import DeformResult as _BaseDeform
from . import _field as fld
from ._backend import Backend, is_out_of_memory, resolve
from ._backend import devices as _devices

METHODS = ("demons", "bspline", "mind")
RMS_CLAMP = (-1000.0, 2000.0)
WARP_CHUNK_VOXELS = 8_000_000
"""`warp`、`jacobian` 在 GPU 上一次處理的體素數上限（座標陣列 3 × 4 bytes × 這個數）。"""


@dataclass
class RigidResult(_BaseRigid):
    device: str = "cpu"
    metric_name: str = "mi"
    dof: int = 6
    levels: list[dict[str, Any]] = field(default_factory=list)
    """每一層：shrink、samples、iterations、metric、stop、seconds。"""
    coarse: dict[str, Any] | None = None
    """粗搜平移：shift_mm、metric_before、metric_after、evaluations。"""


@dataclass
class DeformableResult(_BaseDeform):
    jacobian_negative_fraction: float = 0.0
    """Jacobian 行列式 ≤ 0（摺疊）的體素比例。"""
    device: str = "cpu"
    method: str = "demons"
    iterations: int = 0
    params: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)


def devices() -> dict[str, Any]:
    return _devices()


def _with_fallback(device: str, fn: Any) -> Any:
    """在選到的裝置上跑 `fn(backend)`；`auto` 時 GPU 記憶體不夠 → 放掉、改用 CPU。"""
    b = resolve(device)
    try:
        return fn(b)
    except Exception as exc:
        if b.gpu and str(device or "auto").lower() == "auto" and is_out_of_memory(exc):
            b.free()
            return fn(Backend(False))
        raise
    finally:
        b.free()


def register_rigid(
    fixed: np.ndarray, fixed_grid: Any, moving: np.ndarray, moving_grid: Any, *, initial: np.ndarray | None = None,
    fixed_mask: np.ndarray | None = None, moving_mask: np.ndarray | None = None, metric: str = "mi", dof: int = 6,
    device: str = "auto", progress: Any = None,
) -> RigidResult:  # fmt: skip
    """剛性（`dof=6`）或仿射（`dof=12`）配準；`initial`：起點 moving → fixed（None ＝ 強度質心對齊）。"""
    from . import rigid as rg

    t0 = time.time()

    def go(b: Backend) -> dict[str, Any]:
        return rg.run(b, np.asarray(fixed, dtype=np.float32), fixed_grid, np.asarray(moving, dtype=np.float32),
                      moving_grid, initial=initial, fixed_mask=fixed_mask, moving_mask=moving_mask, metric=metric,
                      dof=int(dof), progress=progress) | {"device": b.name}  # fmt: skip

    try:
        out = _with_fallback(device, go)
    except rg.RigidFailed as exc:
        raise RegistrationError(f"配準失敗：{exc}") from exc
    hist = [v for lv in out["levels"] for v in lv.history]
    return RigidResult(
        matrix=out["matrix"], metric=float(out["metric"]), iterations=int(out["iterations"]), stop=str(out["stop"]),
        initial=out["initial"], seconds=round(time.time() - t0, 2), history=hist, device=out["device"],
        metric_name=metric, dof=int(dof), coarse=out["coarse"],
        levels=[{"shrink": lv.shrink, "samples": lv.samples, "iterations": lv.iterations, "metric": lv.metric,
                 "stop": lv.stop, "seconds": lv.seconds} for lv in out["levels"]],
    )  # fmt: skip


GENERIC_PARAMS = ("iterations", "smoothing_sigma", "max_step_voxels", "control_point_spacing_mm", "regularization")
"""跨方法的通用參數（介面送的）：換成各方法自己的參數；對這個方法沒有意義的就不用（列在 `ignored`）。
* `iterations`：最細那一層的迭代次數（demons 的粗層照預設的比例放大；B-spline 每一趟最多這麼多次）。
* `smoothing_sigma`：demons 位移場的高斯平滑（體素）。`max_step_voxels`：demons 每步最多幾個體素。
* `control_point_spacing_mm`：B-spline 最細一層的控制點間距（粗的層 2 倍、4 倍）。
* `regularization`：B-spline 的彎曲能量權重。"""


def method_params(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    """方法的預設參數蓋上 `params`：方法自己的 key 或 `GENERIC_PARAMS`；其他的 → ValueError。"""
    if method not in METHODS:
        raise ValueError(f"method 要是 {'、'.join(METHODS)}（收到 {method}）")
    base = dict(_module(method).DEFAULTS)
    ignored: list[str] = []
    for k, v in (params or {}).items():
        native = k in base and (k != "iterations" or isinstance(v, list | tuple))
        if k in GENERIC_PARAMS and not native:
            if not _apply_generic(method, base, k, v):
                ignored.append(k)
            continue
        if k not in base:
            raise ValueError(f"{method} 沒有參數 {k}")
        base[k] = v
    if ignored:
        base["ignored"] = sorted(ignored)
    return base


def _apply_generic(method: str, p: dict[str, Any], key: str, value: Any) -> bool:
    v = float(value)
    if key == "iterations":
        n = max(1, int(round(v)))
        if method in ("demons", "mind"):
            last = float(p["iterations"][-1]) or 1.0
            p["iterations"] = tuple(max(1, int(round(it * n / last))) for it in p["iterations"])
        else:
            p["iterations"] = n
        return True
    if method == "demons" and key == "smoothing_sigma":
        p["sigma_diff"] = v
        return True
    if method == "demons" and key == "max_step_voxels":
        p["max_step_voxels"] = v
        return True
    if method == "bspline" and key == "control_point_spacing_mm":
        n = len(p["shrink"])
        p["control_mm"] = tuple(v * 2 ** (n - 1 - i) for i in range(n))
        return True
    if method == "bspline" and key == "regularization":
        p["bending"] = v
        return True
    return False


def _module(method: str) -> Any:
    from . import bspline, demons, mind

    return {"demons": demons, "bspline": bspline, "mind": mind}[method]


def _rms(a: np.ndarray, fixed: np.ndarray, sel: np.ndarray) -> float:
    lo, hi = RMS_CLAMP
    return float(np.sqrt(np.mean((np.clip(a, lo, hi)[sel] - np.clip(fixed, lo, hi)[sel]) ** 2))) if sel.any() else 0.0


def register_deformable(
    fixed: np.ndarray, moving: np.ndarray, grid: Any, *, method: str = "demons", region: np.ndarray | None = None,
    params: dict[str, Any] | None = None, device: str = "auto", progress: Any = None,
) -> DeformableResult:  # fmt: skip
    """形變配準（兩組都在 `grid` 上）。`region`：比對區域（相似度、rms 只算這裡；None ＝ 全部）。"""
    t0 = time.time()
    p = method_params(method, params)
    f = np.asarray(fixed, dtype=np.float32)
    m = np.asarray(moving, dtype=np.float32)
    if f.shape != m.shape or f.shape != tuple(grid.size)[::-1]:
        raise ValueError("fixed、moving 要在同一個網格上")
    sel = np.asarray(region, dtype=bool) if region is not None else np.ones(f.shape, dtype=bool)

    def go(b: Backend) -> dict[str, Any]:
        s, n_iter, hist = _module(method).run(b, f, m, grid, region, p, progress)
        sp = fld.spacing_kji(grid)
        jac = fld.jacobian_det(b, s, sp)
        out = {
            "dvf": fld.to_world(b, s, grid), "iterations": n_iter, "history": hist, "device": b.name,
            "jacobian_min": float(jac.min()), "jacobian_negative": float((jac <= 0).mean()),
        }  # fmt: skip
        return out

    out = _with_fallback(device, go)
    dvf = out["dvf"]
    warped = warp(m, grid, dvf, outside=np.nan, device=device)
    # 前後都只比位移後還落在網格裡的點：網格外（moving 沒有資料，例如頭腳兩端隨呼吸移出去的層）不算差異
    sel = sel & np.isfinite(warped)
    if progress is not None:
        progress(1.0, "done")
    return DeformableResult(
        dvf=dvf, seconds=round(time.time() - t0, 2), rms_before=round(_rms(m, f, sel), 2),
        rms_after=round(_rms(warped, f, sel), 2), max_mm=round(float(np.linalg.norm(dvf, axis=-1).max()), 2),
        jacobian_min=round(out["jacobian_min"], 3), jacobian_negative_fraction=float(out["jacobian_negative"]),
        device=out["device"], method=method, iterations=int(out["iterations"]), params=_jsonable(p),
        history=out["history"],
    )  # fmt: skip


def _jsonable(p: dict[str, Any]) -> dict[str, Any]:
    return {k: list(v) if isinstance(v, tuple) else v for k, v in p.items()}


def _chunks(nz: int, per_slice: int) -> list[tuple[int, int]]:
    step = max(1, WARP_CHUNK_VOXELS // max(1, per_slice))
    return [(k, min(nz, k + step)) for k in range(0, nz, step)]


def warp(values: np.ndarray, grid: Any, dvf: np.ndarray, *, order: int = 1, outside: float = np.nan,
         device: str = "auto") -> np.ndarray:  # fmt: skip
    """values(x ＋ u(x))（同一個網格）：影像／劑量／遮罩拉到 fixed 的解剖。`order` 0 給遮罩、1 線性、3 三次。"""

    def go(b: Backend) -> np.ndarray:
        xp = b.xp
        v = b.asarray(values)
        sp = fld.spacing_kji(grid)
        spv = xp.asarray(sp, dtype=xp.float32).reshape(3, 1, 1, 1)
        nz, ny, nx = values.shape
        src = b.ndi.spline_filter(v, order=order, mode="mirror") if order > 1 else v
        out = np.empty(values.shape, dtype=np.float32)
        for k0, k1 in _chunks(nz, ny * nx):
            u = fld.to_axis(b, dvf[k0:k1], grid)
            base = xp.indices((k1 - k0, ny, nx), dtype=xp.float32)
            base[0] += k0
            coords = base + u / spv
            # 網格範圍（體素的外緣，−0.5…n − 0.5）裡用最近的邊界值，外面才是 `outside` —— 不然邊界那一層的
            # 位移只要往外一點點（−0.01 體素）就整片變成 `outside`
            out_of = xp.zeros(coords.shape[1:], dtype=bool)
            for a, n in enumerate(values.shape):
                out_of |= (coords[a] < -0.5) | (coords[a] > n - 0.5)
                coords[a] = xp.clip(coords[a], 0.0, n - 1.0)
            r = b.ndi.map_coordinates(src, coords, order=order, mode="nearest", prefilter=False)
            r = xp.where(out_of, xp.asarray(outside, dtype=r.dtype), r)
            out[k0:k1] = b.numpy(r)
        return out

    return _with_fallback(device, go)


def invert(dvf: np.ndarray, grid: Any, *, iterations: int = 20, device: str = "auto") -> np.ndarray:
    """反變換 v：y ＋ v(y) 是 y 在 fixed 的位置（v(y) ＝ −u(y ＋ v(y)) 固定點迭代，u 用三次 B-spline 內插、收斂就停；
    格點上的 v 在平滑的場上誤差 < 0.01 mm，見 `_field.invert_field`）。"""

    def go(b: Backend) -> np.ndarray:
        u = fld.to_axis(b, dvf, grid)
        return fld.to_world(b, fld.invert_field(b, u, fld.spacing_kji(grid), int(iterations)), grid)

    return _with_fallback(device, go)


def jacobian(dvf: np.ndarray, grid: Any, device: str = "auto") -> np.ndarray:
    """det(I ＋ ∇u)（(z, y, x) float32；≤ 0 ＝ 摺疊）。"""

    def go(b: Backend) -> np.ndarray:
        u = fld.to_axis(b, dvf, grid)
        return b.numpy(fld.jacobian_det(b, u, fld.spacing_kji(grid))).astype(np.float32)

    return _with_fallback(device, go)


def _stats(err: np.ndarray) -> dict[str, float]:
    if err.size == 0:
        return {"mean": 0.0, "sd": 0.0, "median": 0.0, "p95": 0.0, "max": 0.0}
    return {"mean": round(float(err.mean()), 3), "sd": round(float(err.std()), 3),
            "median": round(float(np.median(err)), 3), "p95": round(float(np.percentile(err, 95)), 3),
            "max": round(float(err.max()), 3)}  # fmt: skip


def landmark_tre(fixed_pts_mm: Any, moving_pts_mm: Any, dvf: np.ndarray | None = None, grid: Any = None,
                 matrix: np.ndarray | None = None) -> dict[str, Any]:  # fmt: skip
    """地標的目標配準誤差：fixed 的點 p 照配準對應到 moving 的 q̂ ＝ M⁻¹(p ＋ u(p))（`matrix` 是 moving → fixed、
    `dvf` 在 fixed 的 `grid` 上；都沒給 ＝ 恆等），跟 moving 的地標比 |q̂ − q|（mm）。
    回 {n, mean, sd, median, p95, max, before: {…}}；`before` 是恆等變換的誤差（|p − q|）。"""
    from scipy.ndimage import map_coordinates

    p = np.asarray(fixed_pts_mm, dtype=np.float64).reshape(-1, 3)
    q = np.asarray(moving_pts_mm, dtype=np.float64).reshape(-1, 3)
    if p.shape != q.shape:
        raise ValueError("fixed、moving 的地標數量要一樣")
    mapped = p.copy()
    if dvf is not None:
        if grid is None:
            raise ValueError("給了 dvf 也要給 grid")
        ijk = grid.world_to_index(p) if p.size else p
        coords = [ijk[:, 2], ijk[:, 1], ijk[:, 0]]
        u = np.stack([map_coordinates(np.asarray(dvf[..., c], dtype=np.float64), coords, order=1, mode="nearest")
                      for c in range(3)], axis=1)  # fmt: skip
        mapped = mapped + u
    if matrix is not None:
        inv = np.linalg.inv(np.asarray(matrix, dtype=np.float64))
        mapped = mapped @ inv[:3, :3].T + inv[:3, 3]
    err = np.linalg.norm(mapped - q, axis=1)
    before = np.linalg.norm(p - q, axis=1)
    return {"n": int(len(err)), **_stats(err), "before": _stats(before)}
