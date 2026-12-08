"""影像配準引擎（`rtgaia_core.registration.engine`）：合成假體上的已知答案。

* 剛性／仿射：已知的旋轉 ＋ 平移（mi、ncc、mse）、不同模態（強度非線性重對應）、CBCT 類截斷視野與遮罩、moving 只拍到
  一薄片、給定起點（沒碰過的對位離很遠時改從質心對齊開始）。
* 形變：已知的平滑形變（demons、B-spline mi／lncc／mse），Jacobian > 0（不摺疊），不同模態用 mi／lncc。
* 位移場：反變換的往返、Jacobian 的解析值、非單位方向的網格上 `warp` 的世界座標約定、網格外的值。
* GPU 與 CPU 的誤差一致、同一個輸入的結果每次相同、GPU 記憶體不夠時改用 CPU、通用參數的對應、地標 TRE。
GPU 的部分沒有 GPU 時跳過。
"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_core.auto_registration import RegistrationError, body_mask
from rtgaia_core.registration import engine
from rtgaia_geom import Grid
from scipy.ndimage import gaussian_filter, map_coordinates

IDENT = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
HAS_GPU = bool(engine.devices()["gpu"])
needs_gpu = pytest.mark.skipif(not HAS_GPU, reason="沒有可用的 GPU")
DEVICES = ["cpu", pytest.param("gpu", marks=needs_gpu)]


def _phantom(spacing: tuple[float, float, float] = (2.0, 2.0, 3.0)) -> tuple[np.ndarray, Grid]:
    """身體橢球、骨、肺、高對比的圓柱與小球（192 × 192 × 180 mm）。"""
    size = tuple(int(round(e / s)) for e, s in zip((192.0, 192.0, 180.0), spacing, strict=True))
    origin = tuple(-0.5 * e for e in (192.0, 192.0, 180.0))
    g = Grid(size=size, spacing=spacing, origin=origin, direction=IDENT, frame_of_reference_uid="F")  # type: ignore[arg-type]
    X, Y, Z = _world(g)
    a = np.full(X.shape, -1000.0)
    a[(X / 80) ** 2 + (Y / 60) ** 2 + (Z / 85) ** 2 < 1] = 30.0
    a[((X - 25) / 12) ** 2 + ((Y + 10) / 14) ** 2 + (Z / 70) ** 2 < 1] = 900.0
    a[((X + 30) / 18) ** 2 + ((Y - 5) / 22) ** 2 + ((Z - 20) / 30) ** 2 < 1] = -750.0
    a[((X - 5) / 8) ** 2 + ((Y - 35) / 8) ** 2 < 1] = 600.0
    a[((X - 10) / 7) ** 2 + ((Y + 30) / 7) ** 2 + ((Z + 10) / 7) ** 2 < 1] = 250.0
    a[((X + 45) / 6) ** 2 + ((Y + 20) / 6) ** 2 + ((Z - 30) / 6) ** 2 < 1] = 400.0
    # 組織的紋理（平滑的雜訊，像真的 CT）：均勻區域的中間也有東西可對，形變的誤差才量得出來
    tex = gaussian_filter(np.random.default_rng(7).normal(0.0, 1.0, a.shape), 6.0 / np.asarray(spacing)[::-1])
    a = np.where(a > -900.0, a + 60.0 * tex / max(float(tex.std()), 1e-6), a)
    return gaussian_filter(a, 0.7).astype(np.float32), g


def _world(g: Grid) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    nx, ny, nz = g.size
    k, j, i = np.mgrid[0:nz, 0:ny, 0:nx].astype(float)
    w = np.stack([i, j, k], -1) @ (np.asarray(g.direction).reshape(3, 3) * np.asarray(g.spacing)).T
    w = w + np.asarray(g.origin)
    return w[..., 0], w[..., 1], w[..., 2]


def _rigid(deg: float, t: tuple[float, float, float], axis: str = "z") -> np.ndarray:
    a = np.radians(deg)
    c, s = np.cos(a), np.sin(a)
    m = np.eye(4)
    if axis == "z":
        m[:3, :3] = [[c, -s, 0], [s, c, 0], [0, 0, 1]]
    else:
        m[:3, :3] = [[c, 0, s], [0, 1, 0], [-s, 0, c]]
    m[:3, 3] = t
    return m


def _moving(fixed: np.ndarray, g: Grid, m: np.ndarray, origin: tuple[float, float, float]) -> tuple[np.ndarray, Grid]:
    """moving 世界的點 p 的值 ＝ fixed 在 m·p 的值（m：moving → fixed）。"""
    gm = Grid(size=g.size, spacing=g.spacing, origin=origin, direction=IDENT, frame_of_reference_uid="M")
    pm = np.stack(_world(gm), -1)
    pf = pm @ m[:3, :3].T + m[:3, 3]
    idx = [(pf[..., a] - g.origin[a]) / g.spacing[a] for a in (2, 1, 0)]
    return map_coordinates(fixed, idx, order=1, cval=-1000.0).astype(np.float32), gm


def _error_mm(found: np.ndarray, true: np.ndarray) -> float:
    pts = np.array([[0, 0, 0, 1], [60, 40, 50, 1], [-60, -40, -50, 1], [60, -40, 0, 1]], dtype=float)
    return float(np.max(np.linalg.norm((pts @ found.T - pts @ true.T)[:, :3], axis=1)))


def _bump(g: Grid) -> tuple[np.ndarray, np.ndarray]:
    """平滑的局部位移（峰值 (6, −3, 2) mm、σ 25 mm）。"""
    X, Y, Z = _world(g)
    b = np.exp(-((X - 20) ** 2 + (Y + 5) ** 2 + Z**2) / (2 * 25.0**2))
    return np.stack([6.0 * b, -3.0 * b, 2.0 * b], -1).astype(np.float32), b


def _deformed(spacing: tuple[float, float, float] = (2.0, 2.0, 3.0)):  # type: ignore[no-untyped-def]
    ct, g = _phantom(spacing)
    u, b = _bump(g)
    day = engine.warp(ct, g, u, outside=-1000.0, device="cpu")
    # 位移大、而且看得到東西的地方（身體裡、邊緣附近）才比誤差：均勻組織的中間只有正則化在決定位移
    edges = np.linalg.norm(np.stack(np.gradient(ct)), axis=0) > 20.0
    near = (b > 0.3) & (ct > -500) & edges
    return ct, day, g, u, near


def _dvf_error(dvf: np.ndarray, u: np.ndarray, sel: np.ndarray) -> float:
    return float(np.linalg.norm(dvf - u, axis=-1)[sel].mean())


# ── 剛性／仿射 ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("device", DEVICES)
@pytest.mark.parametrize("metric", ["mi", "ncc", "mse"])
def test_rigid_recovers_a_known_rotation_and_shift(device: str, metric: str) -> None:
    fixed, g = _phantom()
    true = _rigid(4.0, (7.0, -5.0, 9.0))
    moving, gm = _moving(fixed, g, true, (-90.0, -100.0, -80.0))
    moving = moving + np.random.default_rng(0).normal(0, 20, moving.shape).astype(np.float32)
    r = engine.register_rigid(fixed, g, moving, gm, metric=metric, device=device)
    assert r.device == device and r.initial == "moments" and r.metric_name == metric
    assert _error_mm(r.matrix, true) < 0.5, (r.matrix, r.stop)
    assert r.rotation_deg == pytest.approx(4.0, abs=0.2)
    assert [lv["shrink"] for lv in r.levels] == [4, 2, 1] and r.coarse is not None


@pytest.mark.parametrize("device", DEVICES)
def test_affine_recovers_a_rigid_transform(device: str) -> None:
    fixed, g = _phantom()
    true = _rigid(3.0, (-4.0, 6.0, -5.0), axis="y")
    moving, gm = _moving(fixed, g, true, (-96.0, -96.0, -90.0))
    r = engine.register_rigid(fixed, g, moving, gm, dof=12, device=device)
    assert r.dof == 12 and _error_mm(r.matrix, true) < 0.8, r.matrix


@needs_gpu
def test_rigid_across_modalities() -> None:
    """強度非線性、非單調地重對應（MR 類：骨暗、肺亮一點、軟組織最亮）：互資訊照樣對得到；線性變換 NCC 也可以。"""
    fixed, g = _phantom()
    true = _rigid(-3.0, (5.0, 4.0, -6.0))
    moving, gm = _moving(fixed, g, true, (-96.0, -96.0, -90.0))
    hu = np.array([-1000.0, -750.0, 30.0, 250.0, 600.0, 900.0])
    mr = np.array([0.0, 150.0, 900.0, 600.0, 300.0, 80.0])
    remapped = np.interp(moving, hu, mr).astype(np.float32)
    remapped += np.random.default_rng(3).normal(0, 15, remapped.shape).astype(np.float32)
    r = engine.register_rigid(fixed, g, remapped, gm, metric="mi", device="gpu")
    assert _error_mm(r.matrix, true) < 0.8, r.matrix
    linear = (0.5 * moving + 300.0).astype(np.float32)
    r2 = engine.register_rigid(fixed, g, linear, gm, metric="ncc", device="gpu")
    assert _error_mm(r2.matrix, true) < 0.5, r2.matrix


@pytest.mark.parametrize("device", DEVICES)
def test_rigid_truncated_view_with_masks(device: str) -> None:
    """CBCT 類：視野是半徑 70 mm 的圓柱、z 只有中間 60%，視野外填 0；HU ＝ 0.9 × CT ＋ 40。"""
    fixed, g = _phantom()
    true = _rigid(-3.0, (-6.0, 4.0, -7.0))
    moving, gm = _moving(fixed, g, true, (-96.0, -96.0, -90.0))
    moving = 0.9 * moving + 40.0 + np.random.default_rng(1).normal(0, 30, moving.shape).astype(np.float32)
    X, Y, Z = _world(gm)
    fov = (np.hypot(X, Y) < 70.0) & (np.abs(Z) < 54.0)
    moving = np.where(fov, moving, 0.0).astype(np.float32)
    r = engine.register_rigid(fixed, g, moving, gm, fixed_mask=body_mask(fixed, g), moving_mask=body_mask(moving, gm),
                              device=device)  # fmt: skip
    assert _error_mm(r.matrix, true) < 1.0, r.matrix


@pytest.mark.parametrize("device", DEVICES)
def test_rigid_when_the_moving_covers_a_thin_slab(device: str) -> None:
    """moving 只拍到身體一端的一片（z 36～81 mm，身體的 ¼ 不到；MR 只拍頭頂幾公分、CT 拍整顆頭）：fixed 整個身體的
    樣本大多落在 moving 外 —— 只取兩邊都有拍到的部分才對得上。"""
    fixed, g = _phantom()
    true = _rigid(3.0, (6.0, -5.0, 8.0))
    full, gm = _moving(fixed, g, true, (-96.0, -96.0, -90.0))
    k0, k1 = 42, 57  # z ＝ −90 ＋ 3k：36～81 mm
    slab = np.ascontiguousarray(full[k0:k1])
    gs = Grid(size=(gm.size[0], gm.size[1], k1 - k0), spacing=gm.spacing, origin=(-96.0, -96.0, -90.0 + 3.0 * k0),
              direction=IDENT, frame_of_reference_uid="M")  # fmt: skip
    r = engine.register_rigid(fixed, g, slab, gs, fixed_mask=body_mask(fixed, g), moving_mask=body_mask(slab, gs),
                              device=device)  # fmt: skip
    pts = np.array([[0, 0, 60, 1], [30, 20, 70, 1], [-30, -20, 50, 1], [30, -20, 60, 1]], dtype=float)
    err = np.linalg.norm((pts @ r.matrix.T - pts @ true.T)[:, :3], axis=1)
    assert float(err.max()) < 1.5, (r.matrix, r.coarse)


@pytest.mark.parametrize("device", DEVICES)
def test_rigid_from_an_untouched_alignment_far_away(device: str) -> None:
    """病例的對位還是單位矩陣（沒有 REG），兩台機器的原點差 30 公分：從給的起點粗搜搆不到 → 改從質心對齊開始；
    給的起點本來就對（moving 只拍一薄片、質心對齊反而差很多）時照樣對得上。"""
    fixed, g = _phantom()
    true = _rigid(3.0, (250.0, -180.0, 300.0))
    moving, gm = _moving(fixed, g, true, (-346.0, 84.0, -390.0))
    r = engine.register_rigid(fixed, g, moving, gm, initial=np.eye(4), fixed_mask=body_mask(fixed, g),
                              moving_mask=body_mask(moving, gm), device=device)  # fmt: skip
    assert r.initial == "moments" and _error_mm(r.matrix, true) < 0.8, (r.matrix, r.coarse)
    assert r.coarse is not None and set(r.coarse["starts"]) == {"given", "moments"}
    k0, k1 = 42, 57
    slab = np.ascontiguousarray(moving[k0:k1])
    gs = Grid(size=(gm.size[0], gm.size[1], k1 - k0), spacing=gm.spacing,
              origin=(gm.origin[0], gm.origin[1], gm.origin[2] + 3.0 * k0), direction=IDENT,
              frame_of_reference_uid="M")  # fmt: skip
    near = _rigid(1.5, (3.0, -4.0, 5.0)) @ true
    r2 = engine.register_rigid(fixed, g, slab, gs, initial=near, fixed_mask=body_mask(fixed, g),
                               moving_mask=body_mask(slab, gs), device=device)  # fmt: skip
    pts = np.array([[0, 0, 60, 1], [30, 20, 70, 1], [-30, -20, 50, 1], [30, -20, 60, 1]], dtype=float)
    assert float(np.linalg.norm((pts @ r2.matrix.T - pts @ true.T)[:, :3], axis=1).max()) < 1.5, r2.coarse


def test_rigid_from_a_given_start_and_failures() -> None:
    fixed, g = _phantom((4.0, 4.0, 6.0))
    true = _rigid(2.0, (3.0, -2.0, 4.0))
    moving, gm = _moving(fixed, g, true, (-96.0, -96.0, -90.0))
    r = engine.register_rigid(fixed, g, moving, gm, initial=_rigid(1.0, (2.0, -1.0, 3.0)), device="cpu")
    assert r.initial == "given" and _error_mm(r.matrix, true) < 0.8
    tiny = np.zeros(fixed.shape, dtype=bool)
    tiny[5, 5, 5] = True
    with pytest.raises(RegistrationError):
        engine.register_rigid(fixed, g, moving, gm, fixed_mask=tiny, device="cpu")
    with pytest.raises(ValueError):
        engine.register_rigid(fixed, g, moving, gm, metric="lncc", device="cpu")
    with pytest.raises(ValueError):
        engine.register_rigid(fixed, g, moving, gm, dof=7, device="cpu")
    with pytest.raises(ValueError):
        engine.register_rigid(fixed, g, moving, gm, device="tpu")


# ── 形變 ──────────────────────────────────────────────────────────────────────


@needs_gpu
@pytest.mark.parametrize(
    ("method", "metric", "limit"),
    [("demons", None, 0.6), ("bspline", "mi", 0.6), ("bspline", "lncc", 0.7), ("bspline", "mse", 0.6)],
)
def test_deformable_recovers_a_smooth_deformation(method: str, metric: str | None, limit: float) -> None:
    ct, day, g, u, near = _deformed()
    params = {"metric": metric} if metric else None
    r = engine.register_deformable(day, ct, g, method=method, params=params, device="gpu")
    assert r.device == "gpu" and r.method == method and r.iterations > 0
    assert r.dvf.shape == (*ct.shape, 3) and r.dvf.dtype == np.float32
    assert r.rms_after < 0.6 * r.rms_before, (r.rms_before, r.rms_after)
    assert r.jacobian_negative_fraction == 0.0 and r.jacobian_min > 0.5
    err = _dvf_error(r.dvf, u, near)
    assert err < limit, err
    if metric:
        assert r.params["metric"] == metric


@needs_gpu
def test_deformable_across_modalities() -> None:
    """不同模態：強度非單調地重對應（MR 類）→ B-spline mi；HU 有偏差又有平滑的明暗不均（CBCT 的 shading）→
    B-spline lncc（局部互相關只假設窗裡是線性關係；整體的互資訊在這裡比較差）。"""
    ct, day, g, u, near = _deformed()
    hu = np.array([-1000.0, -750.0, 30.0, 250.0, 400.0, 600.0, 900.0])
    mr = np.array([0.0, 150.0, 900.0, 600.0, 500.0, 300.0, 80.0])
    moving = np.interp(ct, hu, mr).astype(np.float32)
    r = engine.register_deformable(day, moving, g, method="bspline", params={"metric": "mi"}, device="gpu")
    assert r.jacobian_negative_fraction == 0.0
    assert _dvf_error(r.dvf, u, near) < 0.8
    X, Y, _Z = _world(g)
    shaded = (0.9 * ct + 40.0 + 80.0 * np.sin(X / 60.0) * np.cos(Y / 70.0)).astype(np.float32)
    r2 = engine.register_deformable(day, shaded, g, method="bspline", params={"metric": "lncc"}, device="gpu")
    assert r2.jacobian_negative_fraction == 0.0
    assert _dvf_error(r2.dvf, u, near) < 0.8


@needs_gpu
def test_mind_across_modalities() -> None:
    """MIND demons：MR 類的非單調強度對應。找回已知形變、沒有形變時幾乎不動；同樣的資料強度 demons 完全失敗。
    （這個假體的強度是一對一重對應，B-spline mi 在這裡也對；真的 MR → CT 沒有一對一，互資訊會扭曲解剖 ——
    那要用 `scripts/validate-registration-mr-ct.py` 在 RIRE 上量。）"""
    ct, day, g, u, near = _deformed()
    hu = np.array([-1000.0, -750.0, 30.0, 250.0, 400.0, 600.0, 900.0])
    mr = np.array([0.0, 150.0, 900.0, 600.0, 500.0, 300.0, 80.0])
    moving = np.interp(ct, hu, mr).astype(np.float32)
    r = engine.register_deformable(day, moving, g, method="mind", device="gpu")
    assert r.method == "mind" and r.iterations > 0 and r.params["sigma_mm"] == 3.0
    assert r.jacobian_negative_fraction == 0.0 and r.jacobian_min > 0.5
    assert _dvf_error(r.dvf, u, near) < 0.7
    still = engine.register_deformable(ct, moving, g, method="mind", device="gpu")
    assert float(np.linalg.norm(still.dvf, axis=-1)[ct > -500].mean()) < 0.4
    demons = engine.register_deformable(day, moving, g, method="demons", device="gpu")
    assert _dvf_error(demons.dvf, u, near) > 5.0


@needs_gpu
@pytest.mark.parametrize(
    ("method", "metric"), [("demons", None), ("bspline", "mi"), ("bspline", "lncc"), ("mind", None)]
)
def test_gpu_and_cpu_agree(method: str, metric: str | None) -> None:
    """GPU 與 CPU 是同一份演算法：單精度內插的差會讓最佳化走的路徑稍微不同，所以比的是兩邊跟真值的誤差。"""
    ct, day, g, u, near = _deformed((4.0, 4.0, 6.0))
    params = {"metric": metric} if metric else None
    rg = engine.register_deformable(day, ct, g, method=method, params=params, device="gpu")
    rc = engine.register_deformable(day, ct, g, method=method, params=params, device="cpu")
    eg, ec = _dvf_error(rg.dvf, u, near), _dvf_error(rc.dvf, u, near)
    assert abs(eg - ec) < 0.15, (eg, ec)
    assert float(np.linalg.norm(rg.dvf - rc.dvf, axis=-1)[ct > -500].mean()) < (0.3 if method == "demons" else 0.5)


@pytest.mark.parametrize("device", DEVICES)
def test_results_are_deterministic(device: str) -> None:
    ct, day, g, _u, _near = _deformed((4.0, 4.0, 6.0))
    for method, params in (("demons", None), ("bspline", {"metric": "mi"}), ("mind", None)):
        a = engine.register_deformable(day, ct, g, method=method, params=params, device=device)
        b = engine.register_deformable(day, ct, g, method=method, params=params, device=device)
        assert np.array_equal(a.dvf, b.dvf), method
    moving, gm = _moving(ct, g, _rigid(2.0, (3.0, -2.0, 4.0)), (-96.0, -96.0, -90.0))
    r1 = engine.register_rigid(ct, g, moving, gm, device=device)
    r2 = engine.register_rigid(ct, g, moving, gm, device=device)
    assert np.array_equal(r1.matrix, r2.matrix)


def test_region_restricts_the_comparison() -> None:
    """區域外的差異不算進相似度與 rms：區域外塞一塊只在 moving 有的東西，結果跟沒有它時一樣好。"""
    ct, day, g, u, near = _deformed((4.0, 4.0, 6.0))
    X, Y, Z = _world(g)
    region = (X < 50.0) & (ct > -900.0)
    moving = ct.copy()
    moving[(X > 60.0) & (np.abs(Y) < 20.0) & (np.abs(Z) < 20.0)] = 1500.0
    r = engine.register_deformable(day, moving, g, method="demons", region=region, device="cpu")
    clean = engine.register_deformable(day, ct, g, method="demons", region=region, device="cpu")
    sel = near & region
    assert _dvf_error(r.dvf, u, sel) < 1.2 and abs(_dvf_error(r.dvf, u, sel) - _dvf_error(clean.dvf, u, sel)) < 0.1
    assert r.rms_before == pytest.approx(clean.rms_before)


def test_rms_ignores_points_moved_off_the_grid() -> None:
    """身體跨過網格的頭腳兩端時，位移把端層的點移出網格（moving 在那裡沒有資料）：rms 不把那些點算成差異。"""
    ct, g0 = _phantom((4.0, 4.0, 6.0))
    ct = np.ascontiguousarray(ct[8:-8])  # 只留中間：身體穿過上下兩端
    g = Grid(size=(g0.size[0], g0.size[1], ct.shape[0]), spacing=g0.spacing,
             origin=(g0.origin[0], g0.origin[1], g0.origin[2] + 8 * g0.spacing[2]), direction=IDENT,
             frame_of_reference_uid="F")  # fmt: skip
    shift = np.zeros((*ct.shape, 3), dtype=np.float32)
    shift[..., 2] = 9.0
    moving = engine.warp(ct, g, shift, device="cpu")  # moving(y) ＝ ct(y ＋ 9 mm)：上面 1.5 層沒有資料
    moving = np.where(np.isfinite(moving), moving, -1000.0).astype(np.float32)
    r = engine.register_deformable(ct, moving, g, method="demons", device="cpu")
    assert r.rms_after < 0.5 * r.rms_before, (r.rms_before, r.rms_after)


# ── 位移場運算 ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("device", DEVICES)
def test_inverse_round_trip(device: str) -> None:
    ct, g = _phantom()
    u, _b = _bump(g)
    v = engine.invert(u, g, device=device)
    body = ct > -500
    # 格點上跟解析的反變換比：y ＝ x ＋ u(x) 解 x（u 是解析的高斯形位移）
    y = np.stack(_world(g), -1)[body]
    x = y.copy()
    for _ in range(60):
        d = x - [20.0, -5.0, 0.0]
        x = y - np.exp(-(d * d).sum(-1) / (2 * 25.0**2))[:, None] * [6.0, -3.0, 2.0]
    assert float(np.linalg.norm(v[body] - (x - y), axis=-1).max()) < 0.01
    # y ＋ v(y) ＋ u(y ＋ v(y)) ＝ y（格點上）；x ＋ u(x) ＋ v(x ＋ u(x)) ＝ x（v 在格點之間線性內插）
    back = v + np.stack([engine.warp(u[..., c], g, v, outside=0.0, device=device) for c in range(3)], axis=-1)
    assert float(np.abs(back[body]).max()) < 0.03
    fwd = u + np.stack([engine.warp(v[..., c], g, u, outside=0.0, device=device) for c in range(3)], axis=-1)
    assert float(np.abs(fwd[body]).max()) < 0.05


@pytest.mark.parametrize("device", DEVICES)
def test_jacobian_of_known_fields(device: str) -> None:
    _ct, g = _phantom((4.0, 4.0, 6.0))
    X, Y, Z = _world(g)
    expand = (0.1 * np.stack([X, Y, Z], -1)).astype(np.float32)  # u ＝ 0.1 x → det ＝ 1.1³
    jac = engine.jacobian(expand, g, device=device)
    assert jac.shape == X.shape and np.allclose(jac, 1.1**3, atol=1e-4)
    fold = np.zeros_like(expand)
    fold[..., 0] = -2.0 * X  # ∂u_x／∂x ＝ −2 → det ＝ −1
    assert np.allclose(engine.jacobian(fold, g, device=device), -1.0, atol=1e-4)


@pytest.mark.parametrize("device", DEVICES)
def test_warp_uses_world_coordinates_on_rotated_grids(device: str) -> None:
    """方向矩陣不是單位矩陣（索引軸 i 沿世界 −y、j 沿世界 +x）：DVF 的分量是世界座標。"""
    g = Grid(size=(20, 24, 10), spacing=(2.0, 3.0, 4.0), origin=(10.0, 30.0, -20.0),
             direction=(0.0, 1.0, 0.0, -1.0, 0.0, 0.0, 0.0, 0.0, 1.0), frame_of_reference_uid="R")  # fmt: skip
    X, Y, Z = _world(g)
    img = (2.0 * X - 3.0 * Y + 0.5 * Z).astype(np.float32)
    dvf = np.zeros((*X.shape, 3), dtype=np.float32)
    dvf[..., 0], dvf[..., 1], dvf[..., 2] = 4.0, -3.0, 2.0  # 世界 mm
    out = engine.warp(img, g, dvf, device=device)
    expected = 2.0 * (X + 4.0) - 3.0 * (Y - 3.0) + 0.5 * (Z + 2.0)
    ijk = g.world_to_index(np.stack([X + 4.0, Y - 3.0, Z + 2.0], -1).reshape(-1, 3)).reshape(*X.shape, 3)
    inside = np.all((ijk > -1e-3) & (ijk < np.asarray(g.size) - 1 + 1e-3), axis=-1)
    assert inside.mean() > 0.6 and np.isfinite(out[inside]).all()
    assert np.allclose(out[inside], expected[inside], atol=1e-3)
    # 網格外（體素外緣再往外）是 `outside`；網格裡沿用邊界值
    far = np.zeros_like(dvf)
    far[..., 2] = 100.0
    assert np.isnan(engine.warp(img, g, far, device=device)).all()
    assert (engine.warp(img, g, far, outside=-5.0, device=device) == -5.0).all()
    edge = np.zeros_like(dvf)
    edge[..., 2] = 1.0  # 0.25 體素：最上面一層落在外緣以內
    assert np.isfinite(engine.warp(img, g, edge, device=device)).all()
    with pytest.raises(ValueError):
        engine.register_deformable(img, img[:, :, :-1], g)


def test_landmark_tre() -> None:
    p = np.array([[0.0, 0.0, 0.0], [10.0, 20.0, 30.0], [-5.0, 5.0, 0.0]])
    m = _rigid(5.0, (3.0, -2.0, 1.0))  # moving → fixed
    inv = np.linalg.inv(m)
    q = p @ inv[:3, :3].T + inv[:3, 3]
    out = engine.landmark_tre(p, q, matrix=m)
    assert out["n"] == 3 and out["max"] < 1e-6 and out["before"]["max"] > 1.0
    # 形變：q ＝ p ＋ 定值位移
    _ct, g = _phantom((4.0, 4.0, 6.0))
    dvf = np.zeros((*_ct.shape, 3), dtype=np.float32)
    dvf[..., 1] = 2.5
    out2 = engine.landmark_tre(p, p + [0.0, 2.5, 0.0], dvf=dvf, grid=g)
    assert out2["mean"] < 1e-6 and out2["before"]["mean"] == pytest.approx(2.5)
    with pytest.raises(ValueError):
        engine.landmark_tre(p, q[:2])
    with pytest.raises(ValueError):
        engine.landmark_tre(p, q, dvf=dvf)


# ── 參數、裝置 ────────────────────────────────────────────────────────────────


def test_generic_parameters_map_to_each_method() -> None:
    d = engine.method_params("demons", {"iterations": 10, "smoothing_sigma": 2.0, "max_step_voxels": 1.0,
                                        "control_point_spacing_mm": 8.0})  # fmt: skip
    assert d["iterations"][-1] == 10 and d["iterations"][0] > d["iterations"][-1]
    assert d["sigma_diff"] == 2.0 and d["max_step_voxels"] == 1.0 and d["ignored"] == ["control_point_spacing_mm"]
    b = engine.method_params("bspline", {"iterations": 30, "control_point_spacing_mm": 8.0, "regularization": 3.0,
                                         "smoothing_sigma": 1.0, "metric": "lncc"})  # fmt: skip
    assert b["iterations"] == 30 and tuple(b["control_mm"]) == (32.0, 16.0, 8.0) and b["bending"] == 3.0
    assert b["metric"] == "lncc" and b["ignored"] == ["smoothing_sigma"]
    assert engine.method_params("demons", {"iterations": [5, 4, 3]})["iterations"] == [5, 4, 3]
    m = engine.method_params("mind", {"iterations": 50, "sigma_mm": 2.0, "regularization": 1.0})
    assert m["iterations"] == (12, 12, 50) and m["sigma_mm"] == 2.0 and m["ignored"] == ["regularization"]
    with pytest.raises(ValueError):
        engine.method_params("demons", {"bending": 1.0})
    with pytest.raises(ValueError):
        engine.method_params("magic")
    _ct, g = _phantom((8.0, 8.0, 12.0))
    with pytest.raises(ValueError):
        engine.register_deformable(_ct, _ct, g, method="bspline", params={"metric": "ncc"}, device="cpu")


def test_device_choice() -> None:
    info = engine.devices()
    assert set(info) >= {"gpu", "reason", "name"}
    _ct, g = _phantom((8.0, 8.0, 12.0))
    if not HAS_GPU:
        with pytest.raises(ValueError):
            engine.jacobian(np.zeros((*_ct.shape, 3), np.float32), g, device="gpu")
    r = engine.register_deformable(_ct, _ct, g, method="demons", params={"iterations": 2}, device="cpu")
    assert r.device == "cpu" and float(np.abs(r.dvf).max()) < 1e-3


@needs_gpu
def test_out_of_memory_falls_back_to_the_cpu(monkeypatch: pytest.MonkeyPatch) -> None:
    from rtgaia_core.registration import demons

    class OutOfMemoryError(Exception):
        pass

    real = demons.run
    calls: list[str] = []

    def fake(b, *args, **kwargs):  # type: ignore[no-untyped-def]
        calls.append(b.name)
        if b.gpu:
            raise OutOfMemoryError("out of memory allocating 12 GB")
        return real(b, *args, **kwargs)

    monkeypatch.setattr(demons, "run", fake)
    ct, day, g, _u, _near = _deformed((8.0, 8.0, 12.0))
    r = engine.register_deformable(day, ct, g, method="demons", params={"iterations": 3}, device="auto")
    assert r.device == "cpu" and calls == ["gpu", "cpu"]
    with pytest.raises(OutOfMemoryError):
        engine.register_deformable(day, ct, g, method="demons", params={"iterations": 3}, device="gpu")


def test_parallel_ndimage_matches_scipy(monkeypatch: pytest.MonkeyPatch) -> None:
    """CPU 上分塊給多個執行緒的內插與濾波，跟 SciPy 一次算的逐位元相同（各種模式、各軸不同 σ、一維的輸出點）。"""
    import scipy.ndimage as ndi
    from rtgaia_core.registration._backend import ParallelNdi

    monkeypatch.setenv("RTGAIA_REGISTRATION_THREADS", "4")
    p = ParallelNdi()
    rng = np.random.default_rng(3)
    for dtype in (np.float32, np.float64):
        v = rng.standard_normal((70, 66, 64)).astype(dtype)
        for sigma in (1.5, [0.0, 2.0, 1.0]):
            for mode in ("nearest", "reflect", "constant"):
                assert np.array_equal(p.gaussian_filter(v, sigma, mode=mode), ndi.gaussian_filter(v, sigma, mode=mode))
        for size in (3, [1, 3, 5]):
            got = p.uniform_filter(v, size, mode="nearest")
            assert np.array_equal(got, ndi.uniform_filter(v, size, mode="nearest"))
        coords = np.indices(v.shape, dtype=np.float32) + rng.uniform(-3, 3, (3, *v.shape)).astype(np.float32)
        for order, prefilter in ((1, True), (3, False), (0, True)):
            for mode in ("nearest", "constant"):
                kw = {"order": order, "mode": mode, "cval": -5.0, "prefilter": prefilter}
                assert np.array_equal(p.map_coordinates(v, coords, **kw), map_coordinates(v, coords, **kw))
        flat = coords.reshape(3, -1)
        assert np.array_equal(p.map_coordinates(v, flat, order=1), map_coordinates(v, flat, order=1))


def test_mind_force_split_matches_one_block(monkeypatch: pytest.MonkeyPatch) -> None:
    """MIND 一次迭代的更新：CPU 分塊（每塊前後多算一格）跟整個體積一塊算的逐位元相同；`_diff` 跟 `np.gradient`
    一樣；GPU 的核心跟 CPU 只差單精度的誤差。"""
    from rtgaia_core.registration import mind
    from rtgaia_core.registration._backend import Backend

    rng = np.random.default_rng(5)
    shape = (40, 90, 80)
    f = np.exp(-rng.random((12, *shape), dtype=np.float32))
    m = np.exp(-rng.random((12, *shape), dtype=np.float32))
    s = (2.0 * rng.standard_normal((3, *shape))).astype(np.float32)
    spl = np.array([3.0, 1.5, 1.5])
    region = (rng.random(shape) > 0.3).astype(np.float32)
    for a in range(3):
        h = float(spl[a])
        assert np.array_equal(mind._diff(f[0], a, h, np.empty_like(f[0])), np.gradient(f[0], h, axis=a))
    b = Backend(False)
    monkeypatch.setenv("RTGAIA_REGISTRATION_THREADS", "1")
    u1, ok1 = mind._force(b, f, mind._gradients(f, spl), m, s, spl, 1.1, region)
    monkeypatch.setenv("RTGAIA_REGISTRATION_THREADS", "6")
    u6, ok6 = mind._force(b, f, mind._gradients(f, spl), m, s, spl, 1.1, region)
    assert np.array_equal(u1, u6) and np.array_equal(ok1, ok6) and 0.3 < ok1.mean() < 0.8
    if HAS_GPU:
        bg = Backend(True)
        ug, okg = mind._force(bg, bg.asarray(f), None, bg.asarray(m), bg.asarray(s), spl, 1.1, bg.asarray(region))
        ug, okg = bg.numpy(ug), bg.numpy(okg)
        assert float((okg != ok1).mean()) < 1e-4
        both = okg & ok1
        assert float(np.abs(ug - u1)[:, both].max()) < 1e-3 * max(float(np.abs(u1).max()), 1.0)
        none = bg.numpy(mind._force(bg, bg.asarray(f), None, bg.asarray(m), bg.asarray(s), spl, 1.1, None)[1])
        assert none.mean() > okg.mean()
