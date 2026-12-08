"""配準的幾何：一個配準（剛性 ＋ 選配的形變）怎麼把點、影像、劑量、結構從一個空間搬到另一個。

## 約定（存起來的配準、DICOM 匯入的都換成這一種）

* `matrix` A：moving 世界 → fixed 世界（row-major 4×4，剛性；匯入的 DIR 可能是仿射）。
* `dvf` u：在 `grid`（fixed 的空間）上，(z, y, x, 3) mm、世界座標的分量；**拉回**：fixed 的點 x 對應到 moving 的點
  A⁻¹(x ＋ u(x))。網格外、或向量是 NaN 的點 ＝ 形變沒有定義（不退回只用剛性，結果是 NaN／不在結構裡）。
* 反方向（moving 的點 y → fixed）：z ＝ A·y，x ＝ z ＋ v(z)，v 是 u 的反變換（`engine.invert`，在同一個網格上）。

這跟 DICOM Deformable Spatial Registration（PS3.3 C.20.3）一樣是「登錄空間（fixed）的點 → 來源空間（moving）的
點」：來源點 ＝ Post·(Pre·x ＋ D(x))。存檔時 Pre ＝ I、D ＝ u、Post ＝ A⁻¹；讀檔時 A ＝ (Post·Pre)⁻¹、
u ＝ Pre 的 3×3⁻¹ · D（見 `registration_dicom`）。

影像、劑量、結構一律在**目的地的網格**上取樣：目的地的每個點找回來源的點（拉回）、來源上三線性（結構 ≥ 0.5）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
from rtgaia_geom import Grid
from scipy.ndimage import map_coordinates

CHUNK_POINTS = 2_000_000
"""一次映射幾個點（每個點約 100 bytes 的暫存）。"""


def _homog(pts: np.ndarray, m: np.ndarray) -> np.ndarray:
    return pts @ m[:3, :3].T + m[:3, 3]


def sample_field(field_zyx3: np.ndarray, grid: Grid, world: np.ndarray) -> np.ndarray:
    """向量場在世界座標點（(n, 3)）上的三線性值；網格外 NaN。"""
    idx = _homog(world, grid.world_to_index_matrix)
    coords = [idx[:, 2], idx[:, 1], idx[:, 0]]
    out = np.empty((len(world), 3), dtype=np.float64)
    for c in range(3):
        out[:, c] = map_coordinates(field_zyx3[..., c], coords, order=1, mode="constant", cval=np.nan)
    # 網格邊上的點（索引剛好 0 或 n−1，浮點誤差一點點出界）不算網格外
    size = np.asarray(grid.size, dtype=np.float64)
    inside = np.all((idx >= -1e-3) & (idx <= size - 1 + 1e-3), axis=1)
    bad = ~np.isfinite(out).all(axis=1) & inside
    if bad.any():
        clipped = np.clip(idx[bad], 0, size - 1)
        cc = [clipped[:, 2], clipped[:, 1], clipped[:, 0]]
        for c in range(3):
            out[bad, c] = map_coordinates(field_zyx3[..., c], cc, order=1, mode="nearest")
    return out


@dataclass
class Registration:
    """一個配準（剛性 ＋ 選配的形變），見模組說明。"""

    registration_id: str
    fixed_frame_of_reference_uid: str
    moving_frame_of_reference_uid: str
    matrix: np.ndarray
    dvf: np.ndarray | None = None
    grid: Grid | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    shared: dict[str, Any] | None = field(default=None, repr=False)
    """跟同一個位移場的其他 `Registration` 共用的快取（反變換只算一次；`registration_store` 給）。"""
    _inverse: np.ndarray | None = field(default=None, repr=False)

    @property
    def deformable(self) -> bool:
        return self.dvf is not None and self.grid is not None

    @property
    def matrix_inv(self) -> np.ndarray:
        return np.linalg.inv(self.matrix)

    def inverse_field(self) -> np.ndarray:
        """v：u 的反變換（同一個網格；NaN 的地方先當 0 算、之後照原本的 NaN 標回去）。算一次留著。"""
        if self._inverse is None and self.shared is not None:
            self._inverse = self.shared.get("inverse")
        if self._inverse is None:
            from .registration import engine

            assert self.dvf is not None and self.grid is not None
            bad = ~np.isfinite(self.dvf).all(axis=-1)
            v = np.asarray(engine.invert(np.nan_to_num(self.dvf, nan=0.0), self.grid), dtype=np.float32)
            if bad.any():
                v[bad] = np.nan
            self._inverse = v
            if self.shared is not None:
                self.shared["inverse"] = v
        return self._inverse

    def fixed_to_moving(self, world: np.ndarray, *, deformable: bool = True) -> np.ndarray:
        """fixed 世界的點 (n, 3) → moving 世界；形變沒有定義的點 NaN。"""
        p = np.asarray(world, dtype=np.float64).reshape(-1, 3)
        if deformable and self.deformable:
            assert self.dvf is not None and self.grid is not None
            p = p + sample_field(self.dvf, self.grid, p)
        return _homog(p, self.matrix_inv)

    def moving_to_fixed(self, world: np.ndarray, *, deformable: bool = True) -> np.ndarray:
        """moving 世界的點 (n, 3) → fixed 世界；形變沒有定義的點 NaN。"""
        z = _homog(np.asarray(world, dtype=np.float64).reshape(-1, 3), self.matrix)
        if deformable and self.deformable:
            assert self.grid is not None
            z = z + sample_field(self.inverse_field(), self.grid, z)
        return z

    def mapper(self, direction: str) -> Any:
        """`to_fixed`：目的地是 fixed → 函式把 fixed 的點換成 moving 的點（拉回）；`to_moving` 反過來。"""
        if direction == "to_fixed":
            return self.fixed_to_moving
        if direction == "to_moving":
            return self.moving_to_fixed
        raise ValueError(direction)


def _grid_points(grid: Grid, k: int) -> np.ndarray:
    nx, ny = grid.size[0], grid.size[1]
    jj, ii = np.mgrid[0:ny, 0:nx].astype(np.float64)
    ijk = np.stack([ii.ravel(), jj.ravel(), np.full(ii.size, float(k))], axis=1)
    return _homog(ijk, grid.index_to_world_matrix)


def resample_mapped(values: np.ndarray, src_grid: Grid, dst_grid: Grid, dst_to_src: Any, *, order: int = 1,
                    outside: float = np.nan) -> np.ndarray:  # fmt: skip
    """`values`（在 `src_grid`）拉到 `dst_grid`：目的地的每個點經 `dst_to_src`（(n, 3) 世界 → (n, 3) 世界）找回來源。
    一層一層算（大網格不一次吃掉記憶體）。對應不到（NaN）或來源網格外 → `outside`。"""
    src = np.asarray(values, dtype=np.float32)
    out = np.empty((dst_grid.size[2], dst_grid.size[1], dst_grid.size[0]), dtype=np.float32)
    w2i = src_grid.world_to_index_matrix
    for k in range(dst_grid.size[2]):
        pts = dst_to_src(_grid_points(dst_grid, k))
        idx = _homog(pts, w2i)
        ok = np.isfinite(idx).all(axis=1)
        idx[~ok] = -10.0
        v = map_coordinates(src, [idx[:, 2], idx[:, 1], idx[:, 0]], order=order, mode="constant", cval=outside,
                            prefilter=False)  # fmt: skip
        v[~ok] = outside
        out[k] = v.reshape(dst_grid.size[1], dst_grid.size[0])
    return out


def propagate_block(
    block: np.ndarray, offset_ijk: tuple[int, int, int], src_grid: Grid, dst_grid: Grid, dst_to_src: Any,
    src_to_dst_rigid: np.ndarray, reach_mm: float,
) -> tuple[np.ndarray, tuple[int, int, int]] | None:  # fmt: skip
    """結構（`block` (k, j, i)、`offset_ijk`，在 `src_grid` 上）拉到 `dst_grid`：mask_dst(x) ＝ mask_src(map(x))
    （三線性 ≥ 0.5）。範圍：結構外框的角經剛性部分 `src_to_dst_rigid` 搬過去、外擴 `reach_mm`（最大位移）。
    回 (block, offset)；空了 → None。"""
    off = np.asarray(offset_ijk, dtype=np.float64)
    bsize = np.asarray(block.shape[::-1], dtype=np.float64)
    corners = np.array([[i, j, k] for i in (0, 1) for j in (0, 1) for k in (0, 1)], dtype=np.float64)
    src_idx = off - 0.5 + corners * bsize
    world = _homog(_homog(src_idx, src_grid.index_to_world_matrix), src_to_dst_rigid)
    dst_idx = _homog(world, dst_grid.world_to_index_matrix)
    margin = reach_mm / np.asarray(dst_grid.spacing, dtype=np.float64) + 2.0
    size = np.asarray(dst_grid.size, dtype=int)
    lo = np.clip(np.floor(dst_idx.min(axis=0) - margin).astype(int), 0, size)
    hi = np.clip(np.ceil(dst_idx.max(axis=0) + margin).astype(int) + 1, 0, size)
    if np.any(hi <= lo):
        return None
    src = np.asarray(block, dtype=np.float32)
    w2i = src_grid.world_to_index_matrix
    i2w = dst_grid.index_to_world_matrix
    jj, ii = np.mgrid[lo[1] : hi[1], lo[0] : hi[0]].astype(np.float64)
    out = np.zeros((hi[2] - lo[2], hi[1] - lo[1], hi[0] - lo[0]), dtype=np.uint8)
    for n, k in enumerate(range(lo[2], hi[2])):
        ijk = np.stack([ii.ravel(), jj.ravel(), np.full(ii.size, float(k))], axis=1)
        pts = dst_to_src(_homog(ijk, i2w))
        idx = _homog(pts, w2i) - off
        ok = np.isfinite(idx).all(axis=1)
        idx[~ok] = -10.0
        val = map_coordinates(src, [idx[:, 2], idx[:, 1], idx[:, 0]], order=1, mode="constant", cval=0.0,
                              prefilter=False)  # fmt: skip
        val[~ok] = 0.0
        out[n] = (val.reshape(ii.shape) >= 0.5).astype(np.uint8)
    if not out.any():
        return None
    kk, jy, ix = np.nonzero(out)
    k0, j0, i0 = int(kk.min()), int(jy.min()), int(ix.min())
    cropped = np.ascontiguousarray(out[k0 : kk.max() + 1, j0 : jy.max() + 1, i0 : ix.max() + 1])
    return cropped, (int(lo[0]) + i0, int(lo[1]) + j0, int(lo[2]) + k0)


def max_displacement(reg: Registration) -> float:
    if not reg.deformable:
        return 0.0
    assert reg.dvf is not None
    mag = np.linalg.norm(np.nan_to_num(reg.dvf, nan=0.0), axis=-1)
    return float(mag.max()) if mag.size else 0.0


# ── 顯示 ─────────────────────────────────────────────────────────────────────


def magnitude(reg: Registration) -> np.ndarray:
    """|u|（mm，在形變網格上；沒有定義的點 NaN）。"""
    assert reg.dvf is not None
    return np.linalg.norm(reg.dvf, axis=-1).astype(np.float32)


def jacobian_map(reg: Registration) -> np.ndarray:
    """det(I ＋ ∇u)（< 1 收縮、> 1 擴張、≤ 0 摺疊；沒有定義的點 NaN）。"""
    from .registration import engine

    assert reg.dvf is not None and reg.grid is not None
    bad = ~np.isfinite(reg.dvf).all(axis=-1)
    jac = np.asarray(engine.jacobian(np.nan_to_num(reg.dvf, nan=0.0), reg.grid), dtype=np.float32)
    jac[bad] = np.nan
    return jac


def jacobian_stats(jac: np.ndarray) -> dict[str, Any]:
    v = jac[np.isfinite(jac)]
    if not v.size:
        return {"jacobian_min": None, "jacobian_max": None, "jacobian_negative_fraction": None}
    return {"jacobian_min": round(float(v.min()), 4), "jacobian_max": round(float(v.max()), 4),
            "jacobian_negative_fraction": round(float((v <= 0).mean()), 6)}  # fmt: skip


def coarse_field(reg: Registration, max_per_axis: int = 48) -> tuple[np.ndarray, Grid]:
    """顯示用的粗位移場（變形網格線）：每軸最多 `max_per_axis` 個點（整數倍抽樣，原點不變）。"""
    assert reg.dvf is not None and reg.grid is not None
    step = [max(1, int(np.ceil(n / max_per_axis))) for n in reg.grid.size]  # (i, j, k)
    sub = np.ascontiguousarray(reg.dvf[:: step[2], :: step[1], :: step[0]], dtype=np.float32)
    g = Grid(
        size=(int(sub.shape[2]), int(sub.shape[1]), int(sub.shape[0])),
        spacing=tuple(float(s) * k for s, k in zip(reg.grid.spacing, step, strict=True)),  # type: ignore[arg-type]
        origin=reg.grid.origin, direction=reg.grid.direction,
        frame_of_reference_uid=reg.grid.frame_of_reference_uid,
    )  # fmt: skip
    return sub, g


# ── 地標（TG-132 TRE）──────────────────────────────────────────────────────────


def landmark_pairs(measurements: Any, reg: Registration, to_primary: dict[str, np.ndarray]) -> list[dict[str, Any]]:
    """病例裡這兩個空間之間的地標對 → `[{label, fixed（fixed 世界）, moving（moving 世界）}]`。

    地標量測：`frameOfReferenceUid` ＝ 移動點的空間、`pairFrameOfReferenceUid` ＝ 固定點的空間（通常是 primary）；
    任一邊不是這個配準的空間時經 FrameGroup 換過去。"""
    fixed_for, moving_for = reg.fixed_frame_of_reference_uid, reg.moving_frame_of_reference_uid
    eye = np.eye(4)
    items = measurements.values() if isinstance(measurements, dict) else measurements
    out: list[dict[str, Any]] = []
    for m in items or []:
        if not isinstance(m, dict) or m.get("kind") != "landmark":
            continue
        pts = [float(v) for v in m.get("points") or []]
        if len(pts) != 6:
            continue
        a_for, b_for = str(m.get("frameOfReferenceUid") or ""), str(m.get("pairFrameOfReferenceUid") or "")
        a, b = np.asarray(pts[:3]), np.asarray(pts[3:])
        if a_for == moving_for:
            mov, fix, fix_for = a, b, b_for
        elif b_for == moving_for:
            mov, fix, fix_for = b, a, a_for
        else:
            continue
        if fix_for != fixed_for:
            if fix_for not in to_primary or fixed_for not in to_primary:
                continue
            fix = _homog(fix[None], np.linalg.inv(to_primary.get(fixed_for, eye)) @ to_primary[fix_for])[0]
        out.append({"measurement_id": m.get("measurementId"), "label": str(m.get("label") or ""),
                    "fixed": fix.tolist(), "moving": mov.tolist()})  # fmt: skip
    return out


def _stats(d: np.ndarray) -> dict[str, Any]:
    d = d[np.isfinite(d)]
    if not d.size:
        return {"n": 0, "mean": None, "sd": None, "max": None, "p95": None}
    return {"n": int(d.size), "mean": round(float(d.mean()), 3), "sd": round(float(d.std()), 3),
            "max": round(float(d.max()), 3), "p95": round(float(np.percentile(d, 95)), 3)}  # fmt: skip


def landmark_tre(pairs: list[dict[str, Any]], reg: Registration, current_moving_to_fixed: np.ndarray | None = None,
                 ) -> dict[str, Any]:  # fmt: skip
    """每一對：固定點經配準找回 moving 的點，跟移動點的距離（mm）。`current`：目前病例的對位（FrameGroup）；
    `rigid`：這個配準的剛性部分；`deformable`：剛性 ＋ 形變（形變沒有定義的點 NaN）。"""
    if not pairs:
        return {"pairs": [], "summary": {}}
    f = np.asarray([p["fixed"] for p in pairs], dtype=np.float64)
    m = np.asarray([p["moving"] for p in pairs], dtype=np.float64)
    cols: dict[str, np.ndarray] = {}
    if current_moving_to_fixed is not None:
        cols["current"] = np.linalg.norm(_homog(f, np.linalg.inv(current_moving_to_fixed)) - m, axis=1)
    cols["rigid"] = np.linalg.norm(reg.fixed_to_moving(f, deformable=False) - m, axis=1)
    if reg.deformable:
        cols["deformable"] = np.linalg.norm(reg.fixed_to_moving(f) - m, axis=1)
    rows = []
    for n, p in enumerate(pairs):
        vals = {k: (round(float(v[n]), 3) if np.isfinite(v[n]) else None) for k, v in cols.items()}
        rows.append({"measurement_id": p.get("measurement_id"), "label": p["label"], **vals})
    return {"pairs": rows, "summary": {k: _stats(v) for k, v in cols.items()}}


# ── 當日影像的劑量計算 ─────────────────────────────────────────────────────────


def daily_dvf(reg: Registration, work: Grid, plan_for: str, daily_for: str,
              plan_to_daily: np.ndarray) -> tuple[np.ndarray, float]:  # fmt: skip
    """劑量計算（當日影像）要的位移場：在 `work`（計畫 CT 的空間）上，當天的解剖在計畫座標的點 x → 計畫 CT 的點
    x ＋ u(x)。`plan_to_daily`：計畫世界 → 當日影像世界（病例目前的對位，虛擬 CT 就是照它擺的）。
    配準是「當日 fixed、計畫 moving」或反過來都可以。回 (u, 沒有定義、當成 0 的比例)。"""
    if reg.fixed_frame_of_reference_uid == daily_for and reg.moving_frame_of_reference_uid == plan_for:
        to_plan = reg.fixed_to_moving
    elif reg.fixed_frame_of_reference_uid == plan_for and reg.moving_frame_of_reference_uid == daily_for:
        to_plan = reg.moving_to_fixed
    else:
        raise ValueError("registration does not connect the plan CT and the daily image")
    out = np.zeros((work.size[2], work.size[1], work.size[0], 3), dtype=np.float32)
    undefined = 0
    for k in range(work.size[2]):
        x = _grid_points(work, k)
        p = to_plan(_homog(x, plan_to_daily)) - x
        bad = ~np.isfinite(p).all(axis=1)
        undefined += int(bad.sum())
        p[bad] = 0.0
        out[k] = p.reshape(work.size[1], work.size[0], 3)
    return out, undefined / max(work.voxel_count, 1)
