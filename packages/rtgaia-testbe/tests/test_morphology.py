"""外擴／內縮、開閉運算（FFT 卷積）與多結構布林。

FFT 的結果要跟定義（距離轉換：離結構多遠）一模一樣；方向要照病人座標；碰到網格邊的結構內縮時不被吃掉。
"""

from __future__ import annotations

import time

import numpy as np
import pytest
from rtgaia_core import morphology as mo
from scipy import ndimage

AXIAL = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)


def _sphere(shape: tuple[int, int, int], spacing: tuple[float, float, float], radius_mm: float) -> np.ndarray:
    k, j, i = np.meshgrid(*[np.arange(n) * spacing[2 - d] for d, n in enumerate(shape)], indexing="ij")
    c = [(n - 1) * spacing[2 - d] / 2 for d, n in enumerate(shape)]
    return (((k - c[0]) ** 2 + (j - c[1]) ** 2 + (i - c[2]) ** 2) <= radius_mm**2).astype(np.uint8)


@pytest.mark.parametrize("margin_mm", [2.0, 5.0, 12.0])
def test_fft_dilate_and_erode_match_the_distance_transform(margin_mm: float) -> None:
    # 卷積只是換個算法：結果要跟定義（體素中心到結構的距離 ≤ 邊距）一個體素都不差，非等向體素也一樣
    sp = (1.0, 1.0, 3.0)
    sph = _sphere((50, 120, 120), sp, 20.0)
    kernel = mo.ellipsoid([(margin_mm, margin_mm)] * 3, sp)
    # 距離轉換的 sampling 是 (k, j, i) 的 mm
    grown = (ndimage.distance_transform_edt(1 - sph, sampling=(3, 1, 1)) <= margin_mm + 1e-6).astype(np.uint8)
    shrunk = (ndimage.distance_transform_edt(sph, sampling=(3, 1, 1)) > margin_mm + 1e-6).astype(np.uint8)
    assert np.array_equal(mo.dilate(sph, kernel), grown)
    assert np.array_equal(mo.erode(sph, kernel), shrunk)


# 半徑 10 mm 的球在 3 mm 切片上只有三片多，體素化本身就粗：隨機擺 12 次量到最多差 7.8%；其他 ≤ 1.5%
@pytest.mark.parametrize(("radius", "margin_mm", "tol"), [(20.0, 10.0, 0.02), (10.0, 5.0, 0.08), (30.0, 3.0, 0.02)])
def test_margin_matches_drawing_the_bigger_or_smaller_shape(radius: float, margin_mm: float, tol: float) -> None:
    # 半徑 r 的球外擴 m ≈ 直接畫半徑 r + m 的球（內縮反過來）
    sp = (1.5, 1.5, 3.0)
    shape = (54, 106, 106)
    every = {d: margin_mm for d in mo.DIRECTIONS}
    for got, want in (
        (mo.margin(_sphere(shape, sp, radius), sp, AXIAL, every), _sphere(shape, sp, radius + margin_mm)),
        (mo.margin(_sphere(shape, sp, radius + margin_mm), sp, AXIAL, every, shrink=True), _sphere(shape, sp, radius)),
    ):
        assert abs(got.sum() / want.sum() - 1) <= tol
        assert 2 * np.count_nonzero(got & want) / (got.sum() + want.sum()) >= 0.94


def test_each_direction_follows_the_patient() -> None:
    cube = np.zeros((40, 60, 60), np.uint8)
    cube[15:25, 20:40, 20:40] = 1

    def extent(m: np.ndarray) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
        k, j, i = (np.flatnonzero(m.any(axis=ax)) for ax in ((1, 2), (0, 2), (0, 1)))
        return (int(i.min()), int(i.max())), (int(j.min()), int(j.max())), (int(k.min()), int(k.max()))

    # LPS：右 ＝ −x（i 變小）、前 ＝ −y、頭 ＝ +z
    assert extent(mo.margin(cube, (1, 1, 1), AXIAL, {"right": 10})) == ((10, 39), (20, 39), (15, 24))
    assert extent(mo.margin(cube, (1, 1, 1), AXIAL, {"left": 10})) == ((20, 49), (20, 39), (15, 24))
    assert extent(mo.margin(cube, (1, 1, 1), AXIAL, {"anterior": 5})) == ((20, 39), (15, 39), (15, 24))
    assert extent(mo.margin(cube, (1, 1, 1), AXIAL, {"superior": 6, "inferior": 2})) == ((20, 39), (20, 39), (13, 30))
    # 方向餘弦反過來（i 往病人的右）：右還是右
    flipped = (-1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    assert extent(mo.margin(cube, (1, 1, 1), flipped, {"right": 10})) == ((20, 49), (20, 39), (15, 24))
    # 內縮只縮那一邊
    assert extent(mo.margin(cube, (1, 1, 1), AXIAL, {"posterior": 4}, shrink=True)) == ((20, 39), (20, 35), (15, 24))


def test_shrink_keeps_slices_at_the_edge_of_the_grid() -> None:
    # 外輪廓碰到掃描頭腳兩端：內縮 5 mm 不能把兩端的切片吃掉
    body = np.zeros((10, 40, 40), np.uint8)
    body[:, 5:35, 5:35] = 1
    out = mo.margin(body, (1, 1, 1), AXIAL, {d: 5 for d in mo.DIRECTIONS}, shrink=True)
    assert out[0].sum() == out[9].sum() == 20 * 20


def test_open_removes_thin_spurs_and_close_fills_narrow_gaps() -> None:
    ball = {d: 2.0 for d in mo.DIRECTIONS}
    blob = _sphere((30, 60, 60), (1, 1, 1), 12.0)
    spur = blob.copy()
    spur[15, 30, 42:58] = 1  # 1 體素寬的突出
    opened = mo.open_close(spur, (1, 1, 1), AXIAL, ball, close=False)
    assert opened[15, 30, 50] == 0 and opened[15, 30, 30] == 1
    two = np.zeros((20, 40, 60), np.uint8)
    two[5:15, 10:30, 10:29] = 1
    two[5:15, 10:30, 31:50] = 1  # 中間 2 mm 的縫（左右方向）
    closed = mo.open_close(two, (1, 1, 1), AXIAL, ball, close=True)
    assert closed[10, 20, 29] == closed[10, 20, 30] == 1
    assert closed[10, 20, 5] == 0  # 外面沒有長出去


def test_open_and_close_take_a_ball_with_six_lengths() -> None:
    two = np.zeros((20, 40, 60), np.uint8)
    two[5:15, 10:30, 10:29] = 1
    two[5:15, 10:30, 31:50] = 1  # 左右方向 2 mm 的縫
    # 左右設 0：球在左右方向沒有長度，補不起左右方向的縫；前後頭腳再大也一樣
    no_lr = {"right": 0, "left": 0, "anterior": 3, "posterior": 3, "superior": 3, "inferior": 3}
    assert mo.open_close(two, (1, 1, 1), AXIAL, no_lr, close=True)[10, 20, 29] == 0
    # 只有左右 2 mm：補得起
    lr = {"right": 2, "left": 2, "anterior": 0, "posterior": 0, "superior": 0, "inferior": 0}
    assert mo.open_close(two, (1, 1, 1), AXIAL, lr, close=True)[10, 20, 29] == 1
    # 頭腳方向 1 體素厚的薄片：頭腳設 0 的開運算留下它，頭腳 2 mm 就去掉
    slab = np.zeros((20, 40, 40), np.uint8)
    slab[10, 5:35, 5:35] = 1
    flat = {"right": 3, "left": 3, "anterior": 3, "posterior": 3, "superior": 0, "inferior": 0}
    assert mo.open_close(slab, (1, 1, 1), AXIAL, flat, close=False)[10, 20, 20] == 1
    assert mo.open_close(slab, (1, 1, 1), AXIAL, {**flat, "superior": 2, "inferior": 2}, close=False).sum() == 0
    with pytest.raises(ValueError):
        mo.open_close(slab, (1, 1, 1), AXIAL, {d: 0.0 for d in mo.DIRECTIONS}, close=False)


def test_bad_margins_are_refused() -> None:
    with pytest.raises(ValueError):
        mo.margins_from({"margin_mm": -1})
    with pytest.raises(ValueError):
        mo.margins_from({"margin_mm": 5, "right_mm": 150})
    assert mo.margins_from({"margin_mm": 5, "left_mm": 0, "superior_mm": ""}) == {
        "right": 5,
        "left": 0,
        "anterior": 5,
        "posterior": 5,
        "superior": 5,
        "inferior": 5,
    }


def test_large_margins_stay_fast() -> None:
    # 40 mm 在 1 × 1 × 2.5 mm 上是約 27 萬個體素的結構元素；逐點掃會卡很久，FFT 只看網格大小
    big = np.zeros((80, 300, 300), np.uint8)
    big[20:60, 80:220, 80:220] = 1
    t = time.perf_counter()
    out = mo.margin(big, (1.0, 1.0, 2.5), AXIAL, {d: 40 for d in mo.DIRECTIONS})
    assert time.perf_counter() - t < 20
    assert out[40, 150, 41] == 1 and out[40, 150, 39] == 0


# ── API ────────────────────────────────────────────────────────────────────


def _volume(driver, sid: str) -> float:  # type: ignore[no-untyped-def]
    return next(s for s in driver.structures() if s["structure_id"] == sid)["volume_cc"]


def test_margin_turns_gtv_into_ctv(driver) -> None:  # type: ignore[no-untyped-def]
    # 假體：GTV 半徑 20 mm、CTV 30 mm（同心）；GTV 外擴 10 mm ＝ CTV
    driver.load("phantom:overlap_set")
    ctv = _volume(driver, "ctv")
    out = driver.postprocess("gtv", "margin", mode="expand", margin_mm=10)
    assert out["op"] == "margin"
    assert _volume(driver, "gtv") == pytest.approx(ctv, rel=0.03)
    driver.postprocess("gtv", "margin", mode="shrink", margin_mm=10)
    assert _volume(driver, "gtv") == pytest.approx(4 / 3 * np.pi * 2.0**3, rel=0.05)
    driver.postprocess("gtv", "open", radius_mm=2)
    driver.postprocess("gtv", "close", radius_mm=2, superior_mm=0, inferior_mm=0)
    assert _volume(driver, "gtv") == pytest.approx(4 / 3 * np.pi * 2.0**3, rel=0.05)


def test_boolean_takes_several_structures(driver) -> None:  # type: ignore[no-untyped-def]
    driver.load("phantom:overlap_set")
    lungs = _volume(driver, "lungs")
    body = _volume(driver, "body")
    lung_r = _volume(driver, "lung_r")
    # 左肺 ∪ 右肺 ＝ 雙肺；外輪廓 − 左右肺 ＝ 外輪廓 − 雙肺
    driver.postprocess("lung_l", "boolean", other_structure_ids=["lung_r"], mode="union")
    assert _volume(driver, "lung_l") == pytest.approx(lungs, abs=0.01)
    driver.postprocess("body", "boolean", other_structure_ids=["gtv", "lung_r"], mode="subtract")
    assert _volume(driver, "body") == pytest.approx(body - lung_r - _volume(driver, "gtv"), abs=0.01)
    # 舊寫法（一個 other_structure_id）照舊
    driver.postprocess("ptv", "boolean", other_structure_id="ctv", mode="intersect")
    assert _volume(driver, "ptv") == pytest.approx(_volume(driver, "ctv"), abs=0.01)


def test_boolean_without_other_structures_is_refused(client, driver) -> None:  # type: ignore[no-untyped-def]
    driver.load("phantom:overlap_set")
    r = client.post("/api/v1/structures/gtv/postprocess", json={"op": "boolean", "params": {"mode": "union"}})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "BAD_PARAMS"
