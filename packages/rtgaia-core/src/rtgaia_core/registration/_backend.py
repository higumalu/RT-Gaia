"""GPU（CuPy）／CPU（NumPy＋SciPy）同一份演算法：`Backend.xp` 是陣列模組、`Backend.ndi` 是 ndimage。

GPU 上每一步都是確定的（同一個輸入 → 同一個位元）：內插、高斯濾波、歸約（CUB）與 cuBLAS 都不用浮點 atomic；
直方圖用 64 位元整數的定點權重累加（整數加法的順序不影響結果）。

CPU 上 `ndi` 的內插、高斯與均值濾波分塊給多個執行緒（`threads()`）：SciPy 這幾個函式算的時候放開 GIL；每一塊各自
是完整的輸出（內插：一段輸出點；可分離的濾波：一軸的一維濾波、沿另一軸切塊），結果跟單一執行緒逐位元相同。
"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import numpy as np

FIXED_POINT = float(1 << 20)
"""直方圖權重的定點刻度：權重 × 2²⁰ 取整數（累加 4 千萬點仍遠小於 2⁶³）。"""
PARALLEL_MIN_VOXELS = 262_144
"""小於這個體素數的陣列不分塊（分派的成本比算的還高）。"""

_PROBE: dict[str, Any] | None = None
_LOCK = threading.Lock()
_POOL: ThreadPoolExecutor | None = None
_POOL_SIZE = 0
_IN_WORKER = threading.local()


def threads() -> int:
    """CPU 上用幾個執行緒（`RTGAIA_REGISTRATION_THREADS`，預設這個行程能用的 CPU 數、最多 16：瓶頸是記憶體頻寬，
    再多反而變慢）。"""
    raw = os.environ.get("RTGAIA_REGISTRATION_THREADS", "").strip()
    if raw.isdigit() and int(raw) > 0:
        return int(raw)
    try:
        n = len(os.sched_getaffinity(0))
    except AttributeError:  # 不是 Linux
        n = os.cpu_count() or 1
    return max(1, min(16, n))


def parallel_map(fn: Callable[[Any], Any], items: Iterable[Any]) -> list[Any]:
    """`[fn(x) for x in items]`，分給執行緒池（依序回傳）。已經在池裡的執行緒（巢狀呼叫）或只有一個執行緒時直接跑。"""
    global _POOL, _POOL_SIZE
    work = list(items)
    n = threads()
    if n <= 1 or len(work) <= 1 or getattr(_IN_WORKER, "on", False):
        return [fn(x) for x in work]
    with _LOCK:
        if _POOL is None or _POOL_SIZE != n:
            if _POOL is not None:
                _POOL.shutdown(wait=False)
            _POOL, _POOL_SIZE = ThreadPoolExecutor(max_workers=n, thread_name_prefix="registration"), n
        pool = _POOL

    def run(x: Any) -> Any:
        _IN_WORKER.on = True
        try:
            return fn(x)
        finally:
            _IN_WORKER.on = False

    return list(pool.map(run, work))


def chunks(n: int, parts: int) -> list[slice]:
    """0..n 切成最多 `parts` 段連續的 slice。"""
    parts = max(1, min(int(parts), int(n)))
    edges = np.linspace(0, n, parts + 1).round().astype(int)
    return [slice(int(a), int(b)) for a, b in zip(edges[:-1], edges[1:], strict=True) if b > a]


class ParallelNdi:
    """`scipy.ndimage` 的替身：`map_coordinates`、`gaussian_filter`、`uniform_filter` 分塊平行（逐位元相同）；
    其他函式、不支援的參數組合照原本的跑。"""

    def __init__(self) -> None:
        import scipy.ndimage as ndi

        self._ndi = ndi

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ndi, name)

    def _parts(self) -> int:
        return 2 * threads()

    def map_coordinates(self, input: Any, coordinates: Any, output: Any = None, order: int = 3,  # noqa: A002
                        mode: str = "constant", cval: float = 0.0, prefilter: bool = True) -> Any:  # fmt: skip
        coords = np.asarray(coordinates)
        out_shape = coords.shape[1:]
        if (output is not None or (order > 1 and prefilter) or threads() <= 1 or not out_shape
                or int(np.prod(out_shape)) < PARALLEL_MIN_VOXELS):  # fmt: skip
            return self._ndi.map_coordinates(input, coords, output=output, order=order, mode=mode, cval=cval,
                                             prefilter=prefilter)  # fmt: skip
        src = np.asarray(input)
        out = np.empty(out_shape, dtype=src.dtype)

        def one(sl: slice) -> None:
            out[sl] = self._ndi.map_coordinates(src, coords[:, sl], order=order, mode=mode, cval=cval,
                                                prefilter=prefilter)  # fmt: skip

        parallel_map(one, chunks(out_shape[0], self._parts()))
        return out

    def _separable(self, input: Any, steps: list[tuple[int, Callable[[np.ndarray, int], np.ndarray]]]) -> np.ndarray:
        """依序做每一軸的一維濾波（`steps`：(軸, f(塊, 軸))）；每一軸沿另一條最長的軸切塊。中間結果的型別跟 SciPy
        一樣是輸入的型別。"""
        cur = np.asarray(input)
        if not steps:
            return cur.copy()
        for axis, f in steps:
            other = max((a for a in range(cur.ndim) if a != axis), key=lambda a: cur.shape[a])
            nxt = np.empty(cur.shape, dtype=cur.dtype)

            def one(sl: slice, src: np.ndarray = cur, dst: np.ndarray = nxt, a: int = axis, o: int = other,
                    f: Callable[[np.ndarray, int], np.ndarray] = f) -> None:  # fmt: skip
                idx = tuple(sl if d == o else slice(None) for d in range(src.ndim))
                dst[idx] = f(src[idx], a)

            parallel_map(one, chunks(cur.shape[other], self._parts()))
            cur = nxt
        return cur

    def _simple(self, input: Any, output: Any, mode: Any) -> bool:
        a = np.asarray(input)
        return (output is None and isinstance(mode, str) and a.ndim >= 2 and threads() > 1
                and a.size >= PARALLEL_MIN_VOXELS and a.dtype.kind == "f")  # fmt: skip

    def gaussian_filter(self, input: Any, sigma: Any, order: Any = 0, output: Any = None,  # noqa: A002
                        mode: Any = "reflect", cval: float = 0.0, truncate: float = 4.0, **kw: Any) -> Any:  # fmt: skip
        if kw or not self._simple(input, output, mode) or np.any(np.asarray(order) != 0):
            return self._ndi.gaussian_filter(input, sigma, order=order, output=output, mode=mode, cval=cval,
                                             truncate=truncate, **kw)  # fmt: skip
        nd = np.asarray(input).ndim
        sig = [float(v) for v in (sigma if isinstance(sigma, list | tuple | np.ndarray) else [sigma] * nd)]
        g1 = self._ndi.gaussian_filter1d
        steps = [(a, lambda x, ax, s=s: g1(x, s, axis=ax, mode=mode, cval=cval, truncate=truncate))
                 for a, s in enumerate(sig) if s > 1e-15]  # fmt: skip
        return self._separable(input, steps)

    def uniform_filter(self, input: Any, size: Any = 3, output: Any = None, mode: Any = "reflect",  # noqa: A002
                       cval: float = 0.0, origin: Any = 0, **kw: Any) -> Any:  # fmt: skip
        if kw or not self._simple(input, output, mode) or np.any(np.asarray(origin) != 0):
            return self._ndi.uniform_filter(input, size, output=output, mode=mode, cval=cval, origin=origin, **kw)
        nd = np.asarray(input).ndim
        sizes = [int(v) for v in (size if isinstance(size, list | tuple | np.ndarray) else [size] * nd)]
        u1 = self._ndi.uniform_filter1d
        steps = [(a, lambda x, ax, n=n: u1(x, n, axis=ax, mode=mode, cval=cval)) for a, n in enumerate(sizes) if n > 1]
        return self._separable(input, steps)


def devices() -> dict[str, Any]:
    """GPU 能不能用（結果記住）。"""
    global _PROBE
    with _LOCK:
        if _PROBE is not None:
            return dict(_PROBE)
        try:
            import cupy as cp
            import cupyx.scipy.ndimage  # noqa: F401 - 要能載入

            if cp.cuda.runtime.getDeviceCount() < 1:
                _PROBE = {"gpu": False, "reason": "no NVIDIA GPU", "name": ""}
                return dict(_PROBE)
            props = cp.cuda.runtime.getDeviceProperties(0)
            name = props["name"].decode() if isinstance(props["name"], bytes) else str(props["name"])
            float(cp.arange(4, dtype=cp.float32).sum())  # 驅動、函式庫不符時這裡就會失敗
            _PROBE = {"gpu": True, "reason": "", "name": name}
        except ImportError:
            _PROBE = {"gpu": False, "reason": "CuPy is not installed", "name": ""}
        except Exception as exc:  # noqa: BLE001 - 驅動、函式庫不符等都只是「不能用」的原因
            _PROBE = {"gpu": False, "reason": f"GPU unavailable: {exc}", "name": ""}
        return dict(_PROBE)


class Backend:
    def __init__(self, gpu: bool) -> None:
        self.gpu = gpu
        if gpu:
            import cupy as cp
            import cupyx.scipy.ndimage as ndi

            self.xp: Any = cp
            self.ndi: Any = ndi
        else:
            self.xp = np
            self.ndi = ParallelNdi()

    @property
    def name(self) -> str:
        return "gpu" if self.gpu else "cpu"

    def asarray(self, a: Any, dtype: Any = np.float32) -> Any:
        return self.xp.asarray(a, dtype=dtype)

    def numpy(self, a: Any) -> np.ndarray:
        return self.xp.asnumpy(a) if self.gpu else np.asarray(a)

    def scalar(self, a: Any) -> float:
        return float(a)

    def hist_add(self, n: int, idx: Any, weight: Any) -> Any:
        """長度 `n` 的直方圖：`idx` 位置加 `weight`（0–1 的浮點）；定點整數累加 → 回 float64。"""
        xp = self.xp
        w = xp.rint(weight.astype(xp.float64) * FIXED_POINT)
        if self.gpu:
            h = xp.zeros(n, dtype=xp.uint64)
            xp.add.at(h, idx.astype(xp.int64), w.astype(xp.uint64))
            return h.astype(xp.float64)
        # float64 的整數和在 2⁵³ 以內是精確的：跟 GPU 的整數累加同一個值
        return np.bincount(np.asarray(idx, dtype=np.int64), weights=w, minlength=n)[:n]

    def free(self) -> None:
        """把這次用過的 GPU 記憶體還回去（別的引擎、別的行程也在用這張卡）。"""
        if self.gpu:
            self.xp.get_default_memory_pool().free_all_blocks()


def resolve(device: str) -> Backend:
    """`auto`：有 GPU 就用；`gpu`：一定要 GPU（沒有 → ValueError）；`cpu`。"""
    d = str(device or "auto").lower()
    if d not in ("auto", "gpu", "cpu"):
        raise ValueError(f"device 要是 auto、gpu 或 cpu（收到 {device}）")
    if d == "cpu":
        return Backend(False)
    ok = devices()
    if d == "gpu" and not ok["gpu"]:
        raise ValueError(f"沒有可用的 GPU：{ok['reason']}")
    return Backend(bool(ok["gpu"]))


def is_out_of_memory(exc: BaseException) -> bool:
    name = type(exc).__name__
    return name == "OutOfMemoryError" or "out of memory" in str(exc).lower()
