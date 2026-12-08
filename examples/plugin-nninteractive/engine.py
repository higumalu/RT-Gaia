"""互動式分割引擎：一個 session ＝ 一組影像 ＋ 一個目標物件（目前畫的那個結構）。

| 引擎（`RTGAIA_NNI_ENGINE`） | 做什麼 |
|---|---|
| `nninteractive`（預設） | nnInteractive（MIC-DKFZ）。開 session 時才把模型載上 GPU，session 結束就放掉 |
| `fake` | 不用模型：點 → 強度差 `FAKE_WINDOW` 內、`FAKE_RADIUS` 格內相連的區域；框、套索、塗抹 → 那一片（測試用） |

座標一律是體積的索引 `(k, j, i)`（跟 `rtgaia_plugin_sdk` 讀出來的陣列同一個順序；nnInteractive 在體素空間工作，
軸的順序只要前後一致）。區塊是半開區間 `[[k0, k1], [j0, j1], [i0, i1]]`。

每個互動回傳**這一次改到的區塊**（沒改 → None），呼叫端讀 `target[區塊]` 送回去。
"""

from __future__ import annotations

import os
import threading
from typing import Any

import numpy as np

Box = list[list[int]]

ENGINE_ID = os.environ.get("RTGAIA_NNI_ENGINE", "nninteractive")
FAKE_WINDOW = 150.0
FAKE_RADIUS = 20
GPU_LOCK = threading.Lock()
"""同一張卡上一次只跑一個預測（每個 session 的顯存高峰約 6–10 GB；兩個同時跑會一起被擠掉）。"""

SOUP_NNI: list[dict[str, Any]] = [
    {"name": "nnInteractive", "version": ">=2.7,<3", "license": "Apache-2.0", "kind": "library",
     "url": "https://github.com/MIC-DKFZ/nnInteractive"},
    {"name": "nnInteractive_v1.0 weights", "version": "1.0", "license": "CC-BY-NC-SA-4.0", "kind": "model-weights",
     "url": "https://huggingface.co/MIC-DKFZ/nnInteractive"},
    {"name": "nnU-Net (nnunetv2)", "version": ">=2.7", "license": "Apache-2.0", "kind": "library",
     "url": "https://github.com/MIC-DKFZ/nnUNet"},
    {"name": "PyTorch", "version": "!=2.9.*", "license": "BSD-3-Clause", "kind": "library", "url": "https://pytorch.org"},
]  # fmt: skip


def box_of(mask: np.ndarray) -> Box | None:
    """mask 有內容的外框（半開）；空 → None。"""
    if not mask.any():
        return None
    out = []
    for axis in range(3):
        other = tuple(a for a in range(3) if a != axis)
        nz = np.flatnonzero(mask.any(axis=other))
        out.append([int(nz[0]), int(nz[-1]) + 1])
    return out


def union(a: Box | None, b: Box | None) -> Box | None:
    if a is None:
        return b
    if b is None:
        return a
    return [[min(x[0], y[0]), max(x[1], y[1])] for x, y in zip(a, b, strict=True)]


def crop_slices(box: Box) -> tuple[slice, slice, slice]:
    return (slice(box[0][0], box[0][1]), slice(box[1][0], box[1][1]), slice(box[2][0], box[2][1]))


class Session:
    """一個目標物件的互動狀態。`target` 是整個體積的 uint8 mask（numpy；就地更新）。"""

    target: np.ndarray
    device: str = "cpu"
    scribble_thickness: list[int] = [2, 2, 2]

    def seed(self, mask: np.ndarray) -> None:
        raise NotImplementedError

    def point(self, kji: tuple[int, int, int], positive: bool) -> Box | None:
        raise NotImplementedError

    def bbox(self, box: Box, positive: bool) -> Box | None:
        raise NotImplementedError

    def scribble(self, crop: np.ndarray, box: Box, positive: bool) -> Box | None:
        raise NotImplementedError

    def lasso(self, crop: np.ndarray, box: Box, positive: bool) -> Box | None:
        raise NotImplementedError

    def close(self) -> None:
        pass


class FakeSession(Session):
    def __init__(self, image: np.ndarray) -> None:
        self.image = np.asarray(image, dtype=np.float32)
        self.target = np.zeros(self.image.shape, dtype=np.uint8)

    def seed(self, mask: np.ndarray) -> None:
        self.target[...] = mask > 0

    def _apply(self, region: np.ndarray, sl: tuple[slice, ...], positive: bool) -> Box | None:
        before = self.target[sl].copy()
        if positive:
            self.target[sl][region] = 1
        else:
            self.target[sl][region] = 0
        changed = box_of(before != self.target[sl])
        if changed is None:
            return None
        return [[c[0] + s.start, c[1] + s.start] for c, s in zip(changed, sl, strict=True)]

    def point(self, kji: tuple[int, int, int], positive: bool) -> Box | None:
        from scipy import ndimage

        lo = [max(0, c - FAKE_RADIUS) for c in kji]
        hi = [min(n, c + FAKE_RADIUS + 1) for c, n in zip(kji, self.image.shape, strict=True)]
        sl = tuple(slice(a, b) for a, b in zip(lo, hi, strict=True))
        local = tuple(c - a for c, a in zip(kji, lo, strict=True))
        if positive:
            sub = self.image[sl]
            near = np.abs(sub - sub[local]) <= FAKE_WINDOW
        else:
            near = self.target[sl] > 0  # 負的點：去掉點所在的那一塊
            if not near[local]:
                return None
        lab, _ = ndimage.label(near)
        return self._apply(lab == lab[local], sl, positive)

    def bbox(self, box: Box, positive: bool) -> Box | None:
        sl = crop_slices(box)
        return self._apply(np.ones(self.target[sl].shape, dtype=bool), sl, positive)

    def scribble(self, crop: np.ndarray, box: Box, positive: bool) -> Box | None:
        return self._apply(crop > 0, crop_slices(box), positive)

    lasso = scribble


class NNInteractiveSession(Session):
    """nnInteractive 的 `nnInteractiveInferenceSession`：建立時載模型（約 2 秒）、`close()` 放掉顯存。"""

    def __init__(self, image: np.ndarray) -> None:
        import torch
        from nnInteractive.inference.inference_session import nnInteractiveInferenceSession
        from nnInteractive.model_management import ensure_model_available, get_default_model_id

        self._torch = torch
        use_gpu = os.environ.get("RTGAIA_NNI_DEVICE", "gpu") == "gpu" and torch.cuda.is_available()
        self.device = "gpu" if use_gpu else "cpu"
        path = ensure_model_available(os.environ.get("RTGAIA_NNI_MODEL") or get_default_model_id())
        self.session = nnInteractiveInferenceSession(
            device=torch.device("cuda:0" if use_gpu else "cpu"), use_torch_compile=False, verbose=False,
            torch_n_threads=min(16, os.cpu_count() or 4), do_autozoom=True,
        )  # fmt: skip
        self.session.initialize_from_trained_model_folder(str(path))
        # 原始的值照給（不要開窗、不要正規化、不要轉 uint8：nnInteractive 的說明）
        self.session.set_image(np.asarray(image)[None])
        self.target = np.zeros(image.shape, dtype=np.uint8)
        self.session.set_target_buffer(self.target)
        self.scribble_thickness = [int(v) for v in getattr(self.session, "preferred_scribble_thickness", [2, 2, 2])]

    @staticmethod
    def _box(changed: Any) -> Box | None:
        return None if changed is None else [[int(a), int(b)] for a, b in changed]

    def seed(self, mask: np.ndarray) -> None:
        with GPU_LOCK:
            self.session.add_initial_seg_interaction((mask > 0).astype(np.uint8), run_prediction=False)

    def point(self, kji: tuple[int, int, int], positive: bool) -> Box | None:
        with GPU_LOCK:
            return self._box(self.session.add_point_interaction(kji, include_interaction=positive))

    def bbox(self, box: Box, positive: bool) -> Box | None:
        with GPU_LOCK:
            return self._box(self.session.add_bbox_interaction(box, include_interaction=positive))

    def scribble(self, crop: np.ndarray, box: Box, positive: bool) -> Box | None:
        with GPU_LOCK:
            return self._box(
                self.session.add_scribble_interaction(
                    crop.astype(np.uint8), include_interaction=positive, interaction_bbox=box
                )
            )

    def lasso(self, crop: np.ndarray, box: Box, positive: bool) -> Box | None:
        with GPU_LOCK:
            return self._box(
                self.session.add_lasso_interaction(
                    crop.astype(np.uint8), include_interaction=positive, interaction_bbox=box
                )
            )

    def close(self) -> None:
        self.session = None  # type: ignore[assignment]
        if self.device == "gpu":
            import gc

            gc.collect()
            self._torch.cuda.empty_cache()


def open_session(image: np.ndarray) -> Session:
    if ENGINE_ID == "fake":
        return FakeSession(image)
    if ENGINE_ID != "nninteractive":
        raise RuntimeError(f"unknown RTGAIA_NNI_ENGINE {ENGINE_ID!r} (nninteractive or fake)")
    return NNInteractiveSession(image)


def soup() -> list[dict[str, Any]]:
    return [] if ENGINE_ID == "fake" else SOUP_NNI
