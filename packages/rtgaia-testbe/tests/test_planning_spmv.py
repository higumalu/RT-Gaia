"""劑量影響矩陣的乘法：只存一份 CSR、兩個方向都對、逐位元可重現、搬到主記憶體再搬回來結果一樣（顯示卡記憶體小時用）。"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc

needs_gpu = pytest.mark.skipif(not gpumc.status()["ready"], reason="沒有 GPU")


def _matrix(shape: tuple[int, int], density: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    m = rng.random(shape) * (rng.random(shape) < density) * rng.choice([-1.0, 1.0], shape)
    return m.astype(np.float32)


@needs_gpu
@pytest.mark.parametrize(
    ("shape", "density"),
    [((3000, 400), 0.05), ((50000, 30), 0.0002), ((20, 9000), 0.3)],  # 長列（warp 一列）、很短的列（執行緒一列）、寬
)
def test_both_directions_match_float64_and_repeat_bitwise(shape, density) -> None:  # type: ignore[no-untyped-def]
    import cupy as cp
    import cupyx.scipy.sparse as cps
    from rtgaia_dosecalc.planning.spmv import DetCSR

    m = _matrix(shape, density, 1)
    rng = np.random.default_rng(2)
    x = rng.normal(size=shape[1]).astype(np.float32)
    g = rng.normal(size=shape[0]).astype(np.float32)
    a = DetCSR(cps.csr_matrix(cp.asarray(m)))
    want_y, want_z = m.astype(np.float64) @ x, m.T.astype(np.float64) @ g
    y, z = cp.asnumpy(a @ cp.asarray(x)), cp.asnumpy(a.T @ cp.asarray(g))
    assert np.allclose(y, want_y, rtol=1e-5, atol=1e-6 * np.abs(want_y).max())
    assert np.allclose(z, want_z, rtol=1e-5, atol=1e-6 * np.abs(want_z).max()), "轉置方向（定點累加）"
    for _ in range(3):
        assert (cp.asnumpy(a.T @ cp.asarray(g)) == z).all(), "原子加法用整數：順序不同結果也逐位元相同"
    b = DetCSR.with_transpose(cps.csr_matrix(cp.asarray(np.ascontiguousarray(m.T))))
    assert b.shape == shape and b.T.shape == (shape[1], shape[0])
    assert np.allclose(cp.asnumpy(b @ cp.asarray(x)), want_y, rtol=1e-5, atol=1e-6 * np.abs(want_y).max())
    assert b.nbytes < 9 * b.nnz + 8 * (shape[1] + 1) + 1, "只存一份：每個元素 8 bytes（＋ indptr）"


@needs_gpu
def test_nan_reaches_the_output_in_both_directions() -> None:
    import cupy as cp
    import cupyx.scipy.sparse as cps
    from rtgaia_dosecalc.planning.spmv import DetCSR

    a = DetCSR(cps.csr_matrix(cp.asarray(np.eye(50, dtype=np.float32))))
    x = cp.full(50, np.nan, dtype=cp.float32)
    assert bool(cp.isnan(a @ x).all()) and bool(cp.isnan(a.T @ x).all())


@needs_gpu
def test_matrices_move_to_host_and_come_back_unchanged() -> None:
    import cupy as cp
    import cupyx.scipy.sparse as cps
    from rtgaia_dosecalc.planning import spmv

    m = (np.random.default_rng(3).random((20000, 3000)) < 0.3).astype(np.float32)  # 約 144 MB：夠大才會被搬
    a = spmv.DetCSR(cps.csr_matrix(cp.asarray(m)))
    small = spmv.DetCSR(cps.csr_matrix(cp.asarray(np.eye(10, dtype=np.float32))))
    x = cp.ones(3000, dtype=cp.float32)
    g = cp.ones(20000, dtype=cp.float32)
    y0, z0 = a @ x, a.T @ g
    moved = spmv.make_room()
    assert moved >= a.nbytes and not a._store.on_gpu, "大矩陣搬到主記憶體"
    assert small._store.on_gpu, "小的不搬"
    assert bool((a @ x == y0).all()) and a._store.on_gpu, "用到時自動搬回來、結果一樣"
    assert bool((a.T @ g == z0).all())
    spmv.make_room(keep=a._store)
    assert a._store.on_gpu, "正在用的那個不搬"
