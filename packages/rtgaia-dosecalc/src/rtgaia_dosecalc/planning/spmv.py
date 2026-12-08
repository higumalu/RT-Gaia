"""確定性的稀疏矩陣 × 向量（GPU）：同一個輸入結果逐位元相同；矩陣只存一份，轉置共用同一份資料。

cuSPARSE 預設的 CSR 乘法不保證逐位元相同（加總順序跟排程有關）；最佳化把這種差放大，同一個情境兩次跑出來的計畫
不一樣（實測子射束權重差到 31 MU）。劑量計算一開始就要求可重現，所以劑量影響矩陣用這個包起來。

存的那個方向（CSR 的列）：每列一個 warp，固定的順序加總。轉置的方向：每個元素加到它的行上 —— 用 64 位元定點整數
的 atomicAdd（整數加法跟順序無關，所以還是逐位元相同），刻度是 2 的冪、由「每行最多幾個元素 × 最大的值 × 最大的輸入」
定，不會溢位、量化誤差 < 輸出最大值的 2⁻⁵⁰。以前兩個方向各存一份 CSR（每個元素 16 bytes，加上轉置時 cuSPARSE 的暫存），
VMAT 細扇區的矩陣（好幾億個元素）在 12 GB 的顯示卡放不下；只存一份 8 bytes，而且兩個方向都比較快。
"""

from __future__ import annotations

import weakref
from typing import Any

import numpy as np

_KERNELS = r"""
extern "C" __global__ void csr_gather(const long long *indptr, const int *indices, const float *data, const float *x,
                                      float *y, long long nrows) {
  long long row = ((long long)blockDim.x * blockIdx.x + threadIdx.x) >> 5;
  int lane = threadIdx.x & 31;
  if (row >= nrows) return;
  double s = 0.0;
  for (long long k = indptr[row] + lane; k < indptr[row + 1]; k += 32) s += (double)data[k] * (double)x[indices[k]];
  for (int off = 16; off > 0; off >>= 1) s += __shfl_down_sync(0xffffffff, s, off);
  if (lane == 0) y[row] = (float)s;
}

extern "C" __global__ void csr_scatter(const long long *indptr, const int *indices, const float *data, const float *x,
                                       unsigned long long *acc, long long nrows, double scale) {
  long long row = ((long long)blockDim.x * blockIdx.x + threadIdx.x) >> 5;
  int lane = threadIdx.x & 31;
  if (row >= nrows) return;
  double xs = (double)x[row] * scale;
  if (xs == 0.0) return;
  for (long long k = indptr[row] + lane; k < indptr[row + 1]; k += 32)
    atomicAdd(&acc[indices[k]], (unsigned long long)__double2ll_rn((double)data[k] * xs));
}

extern "C" __global__ void csr_gather_short(const long long *indptr, const int *indices, const float *data,
                                            const float *x, float *y, long long nrows) {
  long long row = (long long)blockDim.x * blockIdx.x + threadIdx.x;
  if (row >= nrows) return;
  double s = 0.0;
  for (long long k = indptr[row]; k < indptr[row + 1]; k++) s += (double)data[k] * (double)x[indices[k]];
  y[row] = (float)s;
}

extern "C" __global__ void csr_scatter_short(const long long *indptr, const int *indices, const float *data,
                                             const float *x, unsigned long long *acc, long long nrows, double scale) {
  long long row = (long long)blockDim.x * blockIdx.x + threadIdx.x;
  if (row >= nrows) return;
  double xs = (double)x[row] * scale;
  if (xs == 0.0) return;
  for (long long k = indptr[row]; k < indptr[row + 1]; k++)
    atomicAdd(&acc[indices[k]], (unsigned long long)__double2ll_rn((double)data[k] * xs));
}

extern "C" __global__ void fixed_to_float(const unsigned long long *acc, float *y, long long n, double inv) {
  long long i = (long long)blockDim.x * blockIdx.x + threadIdx.x;
  if (i < n) y[i] = (float)((double)(long long)acc[i] * inv);
}
"""
_MOD: Any = None
_STORES: list[weakref.ref] = []
_CLOCK = [0]
OFFLOAD_MIN_BYTES = 64 * 1024**2
"""比這小的矩陣（子取樣的內插）不搬：搬來搬去的時間比省下的記憶體划不來。"""
THREADS = 256
FIXED_BITS = 62
WARP_ROW_NNZ = 16
"""每列平均元素數 ≥ 這個用一個 warp 一列（劑量矩陣：每個子射束上千個），否則一個執行緒一列（子取樣：每點 8 個）。"""


def _mod() -> Any:
    global _MOD
    if _MOD is None:
        import cupy as cp

        _MOD = cp.RawModule(code=_KERNELS)
    return _MOD


class _Store:
    """一份 CSR（列 × 行）：int64 的 indptr、int32 的 indices、float32 的值。

    GPU 記憶體不夠時可以搬到主記憶體（`offload`），下次乘法時自動搬回來（`_ensure`）；搬回來放不下就先把最久沒用的
    其他矩陣搬出去。顯示卡小（例如 8 GB）時，通量最佳化與開口最佳化的兩個大矩陣不必同時在 GPU 上。"""

    def __init__(self, indptr: Any, indices: Any, data: Any, shape: tuple[int, int]) -> None:
        import cupy as cp

        self.indptr = cp.asarray(indptr).astype(cp.int64, copy=False)
        self.indices = cp.asarray(indices).astype(cp.int32, copy=False)
        self.data = cp.asarray(data).astype(cp.float32, copy=False)
        self.shape = (int(shape[0]), int(shape[1]))
        self._bound: float | None = None
        self._host: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        self.used = _tick()
        _STORES.append(weakref.ref(self))

    @property
    def nbytes(self) -> int:
        if self._host is not None:
            return int(sum(a.nbytes for a in self._host))
        return int(self.indptr.nbytes + self.indices.nbytes + self.data.nbytes)

    @property
    def on_gpu(self) -> bool:
        return self._host is None

    def offload(self) -> None:
        if self._host is not None:
            return
        import cupy as cp

        self._host = (cp.asnumpy(self.indptr), cp.asnumpy(self.indices), cp.asnumpy(self.data))
        self.indptr = self.indices = self.data = None
        cp.get_default_memory_pool().free_all_blocks()

    def arrays(self) -> tuple[Any, Any, Any]:
        """(indptr, indices, data)，保證在 GPU 上。"""
        self._ensure()
        return self.indptr, self.indices, self.data

    def _ensure(self) -> None:
        self.used = _tick()
        if self._host is None:
            return
        import cupy as cp

        try:
            arrays = [cp.asarray(a) for a in self._host]
        except cp.cuda.memory.OutOfMemoryError:
            make_room(keep=self)
            arrays = [cp.asarray(a) for a in self._host]
        self.indptr, self.indices, self.data = arrays
        self._host = None

    def column_bound(self) -> float:
        """每一行的 |值| 加起來的上限（每行最多幾個元素 × 最大的 |值|）：轉置方向定點刻度用。整數計數，確定性的。"""
        import cupy as cp

        if self._bound is None:
            self._ensure()
            if self.data.size == 0:
                self._bound = 0.0
            else:
                most = int(cp.bincount(self.indices, minlength=self.shape[1]).max())
                self._bound = float(cp.abs(self.data).max()) * most
        return self._bound

    def _launch(self, name: str) -> tuple[Any, tuple[int], tuple[int]]:
        n = self.shape[0]
        if self.data.size >= WARP_ROW_NNZ * max(n, 1):
            return _mod().get_function(name), ((n * 32 + THREADS - 1) // THREADS,), (THREADS,)
        return _mod().get_function(name + "_short"), ((n + THREADS - 1) // THREADS,), (THREADS,)

    def gather(self, x: Any) -> Any:
        import cupy as cp

        self._ensure()
        n = self.shape[0]
        y = cp.zeros(n, dtype=cp.float32)
        if n and self.data.size:
            fn, grid, block = self._launch("csr_gather")
            fn(grid, block, (self.indptr, self.indices, self.data, x, y, np.int64(n)))
        return y

    def scatter(self, x: Any) -> Any:
        import cupy as cp

        self._ensure()
        n_out, n = self.shape[1], self.shape[0]
        y = cp.zeros(n_out, dtype=cp.float32)
        bound = self.column_bound() * float(cp.abs(x).max()) if n and self.data.size else 0.0
        if not np.isfinite(bound):
            y.fill(np.nan)  # 跟存的方向一樣讓 NaN／inf 傳下去，不要靜靜地變 0
            return y
        if bound <= 0.0:
            return y
        scale = 2.0 ** np.floor(np.log2(2.0**FIXED_BITS / bound))
        acc = cp.zeros(n_out, dtype=cp.uint64)
        fn, grid, block = self._launch("csr_scatter")
        fn(grid, block, (self.indptr, self.indices, self.data, x, acc, np.int64(n), np.float64(scale)))
        _mod().get_function("fixed_to_float")(((n_out + THREADS - 1) // THREADS,), (THREADS,),
                                              (acc, y, np.int64(n_out), np.float64(1.0 / scale)))  # fmt: skip
        return y


class DetCSR:
    """確定性乘法的稀疏矩陣：`@ x`、`.T`（共用同一份資料的轉置）、`.shape`、`.nnz`。
    `DetCSR(csr)` 存那個 CSR 本身；`DetCSR.with_transpose(At)` 存 Aᵀ 的 CSR、回 A。"""

    def __init__(self, csr: Any = None, *, _store: _Store | None = None, _transposed: bool = False) -> None:
        if _store is None:
            _store = _Store(csr.indptr, csr.indices, csr.data, csr.shape)
        self._store = _store
        self._transposed = _transposed
        s = _store.shape
        self.shape = (s[1], s[0]) if _transposed else s
        self.nnz = int(_store.data.size)  # 建的時候一定在 GPU 上

    @classmethod
    def with_transpose(cls, transposed: Any) -> DetCSR:
        """從 Aᵀ 的 CSR 建 A（不轉置、不複製：A 的乘法用定點累加）。"""
        return cls(transposed).T

    @classmethod
    def from_arrays(cls, indptr: Any, indices: Any, data: Any, shape: tuple[int, int]) -> DetCSR:
        return cls(_store=_Store(indptr, indices, data, shape))

    def __matmul__(self, x: Any) -> Any:
        import cupy as cp

        x = cp.ascontiguousarray(x, dtype=cp.float32)
        if x.ndim != 1 or x.shape[0] != self.shape[1]:
            raise ValueError(f"矩陣 {self.shape} 乘不了長度 {x.shape} 的向量")
        return self._store.scatter(x) if self._transposed else self._store.gather(x)

    @property
    def T(self) -> DetCSR:  # noqa: N802 - 跟 scipy／cupy 一樣的名字
        return DetCSR(_store=self._store, _transposed=not self._transposed)

    def tocsr(self) -> DetCSR:
        return self

    @property
    def nbytes(self) -> int:
        return self._store.nbytes


def _tick() -> int:
    _CLOCK[0] += 1
    return _CLOCK[0]


def _live() -> list[_Store]:
    out = []
    for ref in list(_STORES):
        st = ref()
        if st is None:
            _STORES.remove(ref)
        else:
            out.append(st)
    return out


def make_room(keep: _Store | None = None) -> int:
    """把 GPU 上其他夠大的矩陣搬到主記憶體（最久沒用的先）；回搬出去的 bytes。全部搬（不看還差多少）：
    搬一個 4 GB 的矩陣約 0.3 秒，比一次一次試配置簡單可靠。"""
    import cupy as cp

    moved = 0
    for st in sorted(_live(), key=lambda s: s.used):
        if st is keep or not st.on_gpu or st.nbytes < OFFLOAD_MIN_BYTES:
            continue
        moved += st.nbytes
        st.offload()
    cp.get_default_memory_pool().free_all_blocks()
    return moved
