"""Agent 視覺可行性實驗：多模態模型看「給 agent 看的圖」（切面＋mm 刻度），能否找到器官、看出輪廓錯誤、估出配準偏移。

不動 RT-Gaia；只讀公開資料、畫圖、問模型、跟真值比。

考題（`--tasks`）：
* `locate`：TotalSegmentator（CC BY 4.0）的 CT。第 1 輪給軸向拼圖＋過身體中心的冠狀／矢狀，要器官裡的一點（mm）；
  之後每輪在它的點畫紅十字、給過那一點的三個切面，問「在不在器官裡」並可修正，最多 `--rounds` 輪。
  分數：點在不在器官裡、離器官多遠（mm），以及模型說「在裡面」時對不對（迴圈能不能自己停對）。
* `errors`：同一批 CT，器官輪廓故意弄錯一塊（`leak` 多包了旁邊的組織、`miss` 少包了一塊，半徑 `--blob-mm` 的球），
  或不改（`none`）。給過器官的軸向拼圖＋冠狀／矢狀（黃色輪廓），問錯的種類與該點的位置。分數：種類對不對、
  點有沒有落在錯的那一塊（外擴 5 mm）。
* `register`：RIRE training_001（CC BY 3.0 US）的 CT 與 MR（T1、T2、PD），MR 先照 fiducial 真值放好，再套一個
  已知的剛性偏移（平移 ±`--shift` mm、一半的題加 ±`--rot` 度旋轉）。給融合圖（CT 綠、MR 洋紅）與棋盤格，問 MR 要
  移多少；套用後重畫再問，最多 `--rounds` 輪。分數：頭部的平均殘差（mm），以及模型說「對齊了」時的殘差。

模型（`--models`，逗號分隔 `後端:模型`）：
* `claude:<model>`：Claude Code CLI（`claude -p`，圖直接放在訊息裡；關掉工具、MCP、設定檔，只剩模型）。
* `agy:<model>`：Antigravity CLI（`agy -p`，給圖檔路徑，模型用 view_file 看）。
* `ollama:<model>[@<思考強度>]`：本機 ollama（`/api/chat`，圖放在訊息裡；`--ollama-url`）。
* `openai:<model>[@<reasoning_effort>]`：OpenAI 相容伺服器（llama-server、vLLM；`--openai-url`）。

    uv run --no-sync python scripts/agent-vision-probe.py --render-only --out /tmp/avp
    uv run --no-sync python scripts/agent-vision-probe.py \\
        --models claude:claude-opus-5-5,agy:gemini-4-neon-medium,ollama:qwen3.5:9b --n 24 --out OUT

資料：`--totalseg`（預設 `.rtgaia/validation-data/segmentation/totalseg-small/`，解開的 `sNNNN/ct.nii.gz` 與
`sNNNN/segmentations/*.nii.gz`）、`--rire`（預設 `.rtgaia/validation-data/registration/rire/`）。
答法（`--answer`）：`mm` 讀圖上的刻度回病人座標；`image` 在圖上指位置（第幾張圖＋0–1000 的相對座標，開源模型多半是
這樣訓練定位的），程式用畫圖時記下的每個切面的位置換算成 mm（配準題兩種答法都回 mm 位移）。

結果：`OUT/<模型>.jsonl`（每題一列，含每一輪的回答與分數）、`OUT/summary.json`、`OUT/summary.md`、`OUT/images/`。
"""

from __future__ import annotations

import argparse
import base64
import functools
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TOTALSEG = ROOT / ".rtgaia" / "validation-data" / "segmentation" / "totalseg-small"
DEFAULT_RIRE = ROOT / ".rtgaia" / "validation-data" / "registration" / "rire"
DEFAULT_MODELS = "claude:claude-opus-5-5,agy:gemini-4-neon-medium,ollama:qwen3.5:9b"
SPACING_MM = 1.5
SOFT_TISSUE = (40.0, 400.0)  # 窗位、窗寬（HU）
HEAD_CT = (300.0, 1600.0)
ERROR_HIT_MM = 5.0
CALL_TIMEOUT_S = 600
_DRAW_LOCK = threading.Lock()
_CT_LOCK = threading.Lock()

# TotalSegmentator 的檔名 → 問題裡的名稱（難度由易到難大致排序）
ORGANS = {
    "liver": "liver",
    "spleen": "spleen",
    "kidney_left": "left kidney",
    "kidney_right": "right kidney",
    "urinary_bladder": "urinary bladder",
    "heart": "heart",
    "aorta": "aorta",
    "stomach": "stomach",
    "gallbladder": "gallbladder",
    "pancreas": "pancreas",
    "esophagus": "esophagus",
    "thyroid_gland": "thyroid gland",
    "duodenum": "duodenum",
    "prostate": "prostate",
    "adrenal_gland_left": "left adrenal gland",
    "adrenal_gland_right": "right adrenal gland",
}
ERROR_ORGANS = ("liver", "spleen", "kidney_left", "kidney_right", "stomach", "pancreas")

COORDS = (
    "All images use patient coordinates in millimetres (DICOM LPS): x increases toward the patient's LEFT "
    "(to the right of the image in axial and coronal views), y increases toward POSTERIOR (down in axial views, "
    "to the right in sagittal views), z increases toward the HEAD (up in coronal and sagittal views). The axis "
    "ticks are labelled in mm; read coordinates from them. Each panel is titled with the coordinate of its plane."
)
POINT = (
    "Point at locations on the images instead of giving coordinates: say which image (1 = the first image) and "
    "where on it, as x from the left edge and y from the top edge of that whole image, each from 0 to 1000."
)
SYSTEM = "You are a careful radiology image analyst. Answer with the requested JSON only, no other text."


# ---------------------------------------------------------------- 體積（軸對齊的 LPS 網格）


@dataclass
class Vol:
    """`arr[k, j, i]`，世界（LPS mm）＝ `origin + (i, j, k) * spacing`；方向是單位矩陣。"""

    arr: np.ndarray
    origin: np.ndarray
    spacing: np.ndarray

    def world(self, ijk: np.ndarray) -> np.ndarray:
        return self.origin + np.asarray(ijk, dtype=np.float64) * self.spacing

    def index(self, xyz: Any) -> np.ndarray:
        return (np.asarray(xyz, dtype=np.float64) - self.origin) / self.spacing

    def like(self, arr: np.ndarray) -> Vol:
        return Vol(arr, self.origin, self.spacing)

    def at(self, xyz: Any) -> Any:
        i, j, k = np.rint(self.index(xyz)).astype(int)
        if not (0 <= k < self.arr.shape[0] and 0 <= j < self.arr.shape[1] and 0 <= i < self.arr.shape[2]):
            return None
        return self.arr[k, j, i]


def load_lps(path: Path, ref: Any = None, spacing: float = SPACING_MM, label: bool = False) -> tuple[Vol, Any]:
    """NIfTI → 軸對齊 LPS 網格（`ref` 給了就用它的網格）。回 (Vol, 參考影像)。"""
    import SimpleITK as sitk

    img = sitk.ReadImage(str(path))
    if ref is None:
        corners = [
            img.TransformContinuousIndexToPhysicalPoint([a * (s - 1) for a, s in zip(c, img.GetSize(), strict=True)])
            for c in np.ndindex(2, 2, 2)
        ]
        lo, hi = np.min(corners, axis=0), np.max(corners, axis=0)
        size = [int(np.floor((h - lo_) / spacing)) + 1 for lo_, h in zip(lo, hi, strict=True)]
        ref = sitk.Image(size, sitk.sitkUInt8)
        ref.SetOrigin([float(v) for v in lo])
        ref.SetSpacing([spacing] * 3)
    interp = sitk.sitkNearestNeighbor if label else sitk.sitkLinear
    out = sitk.Resample(img, ref, sitk.Transform(), interp, 0.0 if label else -1024.0)
    arr = sitk.GetArrayFromImage(out)
    arr = arr > 0 if label else arr.astype(np.float32)
    return Vol(arr, np.asarray(ref.GetOrigin(), dtype=np.float64), np.asarray(ref.GetSpacing(), dtype=np.float64)), ref


# ---------------------------------------------------------------- 畫圖


def snap(vol: Vol, plane: str, c: float) -> float:
    """切面實際所在的座標（最近的體素層）。"""
    ax = {"axial": 2, "coronal": 1, "sagittal": 0}[plane]
    n = vol.arr.shape[2 - ax]
    return float(vol.origin[ax] + np.clip(round((c - vol.origin[ax]) / vol.spacing[ax]), 0, n - 1) * vol.spacing[ax])


def _plane(vol: Vol, plane: str, c: float) -> tuple[np.ndarray, tuple[float, float, float, float], str]:
    """切面影像（列 ＝ 畫面由上往下）、imshow 的 extent（mm）、標題。"""
    o, s, (nz, ny, nx) = vol.origin, vol.spacing, vol.arr.shape
    xe = (o[0] - s[0] / 2, o[0] + (nx - 0.5) * s[0])
    ye = (o[1] - s[1] / 2, o[1] + (ny - 0.5) * s[1])
    ze = (o[2] - s[2] / 2, o[2] + (nz - 0.5) * s[2])
    if plane == "axial":
        k = int(np.clip(round((c - o[2]) / s[2]), 0, nz - 1))
        return vol.arr[k], (xe[0], xe[1], ye[1], ye[0]), f"axial z = {o[2] + k * s[2]:.1f}"
    if plane == "coronal":
        j = int(np.clip(round((c - o[1]) / s[1]), 0, ny - 1))
        return vol.arr[::-1, j, :], (xe[0], xe[1], ze[0], ze[1]), f"coronal y = {o[1] + j * s[1]:.1f}"
    i = int(np.clip(round((c - o[0]) / s[0]), 0, nx - 1))
    return vol.arr[::-1, :, i], (ye[0], ye[1], ze[0], ze[1]), f"sagittal x = {o[0] + i * s[0]:.1f}"


def _centers(ext: tuple[float, float, float, float], shape: tuple[int, ...]) -> tuple[np.ndarray, np.ndarray]:
    """切面像素中心的 mm 座標：欄由左到右、列由上（extent 的 top）到下。"""
    h = ext[0] + (np.arange(shape[1]) + 0.5) * (ext[1] - ext[0]) / shape[1]
    v = ext[3] + (np.arange(shape[0]) + 0.5) * (ext[2] - ext[3]) / shape[0]
    return h, v


def _axes_labels(ax: Any, plane: str) -> None:
    from matplotlib.ticker import MultipleLocator

    for axis in (ax.xaxis, ax.yaxis):
        axis.set_major_locator(MultipleLocator(50))
        axis.set_minor_locator(MultipleLocator(10))
    ax.tick_params(labelsize=7, length=3)
    ax.tick_params(which="minor", length=1.5)
    ax.grid(True, which="major", color="white", alpha=0.3, linewidth=0.5)
    h, v = {"axial": ("x", "y"), "coronal": ("x", "z"), "sagittal": ("y", "z")}[plane]
    ax.set_xlabel(f"{h} (mm)", fontsize=7, labelpad=1)
    ax.set_ylabel(f"{v} (mm)", fontsize=7, labelpad=1)
    lr = {"axial": ("R", "L", "A", "P"), "coronal": ("R", "L", "H", "F"), "sagittal": ("A", "P", "H", "F")}[plane]
    kw = {"transform": ax.transAxes, "color": "yellow", "fontsize": 8, "weight": "bold"}
    ax.text(0.01, 0.5, lr[0], ha="left", va="center", **kw)
    ax.text(0.99, 0.5, lr[1], ha="right", va="center", **kw)
    ax.text(0.5, 0.99, lr[2], ha="center", va="top", **kw)
    ax.text(0.5, 0.01, lr[3], ha="center", va="bottom", **kw)


def _gray(img: np.ndarray, window: tuple[float, float]) -> np.ndarray:
    lv, w = window
    return np.clip((img - (lv - w / 2)) / w, 0.0, 1.0)


@dataclass
class Panel:
    plane: str
    c: float  # 切面的座標（mm）
    crop: tuple[float, float, float, float] | None = None  # 顯示範圍 (h0, h1, v0, v1) mm


def draw(
    path: Path,
    vol: Vol,
    panels: list[Panel],
    cols: int,
    *,
    window: tuple[float, float] = SOFT_TISSUE,
    contours: list[tuple[Vol, str]] = (),
    marker: np.ndarray | None = None,
    rgb: Callable[..., np.ndarray] | None = None,
    title: str = "",
    panel_in: float = 3.6,
) -> Path:
    """`panels` 排成 `cols` 欄；`contours`：(遮罩, 顏色) 畫邊界；`marker`：紅十字（世界 mm）；`rgb(plane, c)` 給了就
    用它畫（融合圖）而不是灰階。pyplot 不是執行緒安全的：一次畫一張。"""
    with _DRAW_LOCK:
        return _draw(
            path,
            vol,
            panels,
            cols,
            window=window,
            contours=contours,
            marker=marker,
            rgb=rgb,
            title=title,
            panel_in=panel_in,
        )


def _draw(
    path: Path,
    vol: Vol,
    panels: list[Panel],
    cols: int,
    *,
    window: tuple[float, float],
    contours: list[tuple[Vol, str]],
    marker: np.ndarray | None,
    rgb: Callable[..., np.ndarray] | None,
    title: str,
    panel_in: float,
) -> Path:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    rows = (len(panels) + cols - 1) // cols
    fig, axes = plt.subplots(
        rows, cols, figsize=(panel_in * cols, panel_in * rows + (0.3 if title else 0)), squeeze=False, facecolor="black"
    )
    for ax in axes.ravel()[len(panels) :]:
        ax.axis("off")
    for ax, p in zip(axes.ravel(), panels, strict=False):
        img, ext, name = _plane(vol, p.plane, p.c)
        if rgb is not None:
            ax.imshow(rgb(p.plane, p.c), extent=ext, interpolation="bilinear")
        else:
            ax.imshow(_gray(img, window), cmap="gray", vmin=0, vmax=1, extent=ext, interpolation="bilinear")
        for mask, color in contours:
            m, mext, _ = _plane(mask, p.plane, p.c)
            if m.any():
                h, v = _centers(mext, m.shape)
                ax.contour(h, v, m.astype(np.float32), levels=[0.5], colors=color, linewidths=1.0)
        if marker is not None:
            hv = {"axial": (0, 1), "coronal": (0, 2), "sagittal": (1, 2)}[p.plane]
            ax.plot(marker[hv[0]], marker[hv[1]], marker="+", color="red", markersize=18, markeredgewidth=2)
            ax.plot(marker[hv[0]], marker[hv[1]], marker="o", color="red", markersize=10, fillstyle="none")
        if p.crop is not None:
            ax.set_xlim(p.crop[0], p.crop[1])
            ax.set_ylim(p.crop[3], p.crop[2]) if p.plane == "axial" else ax.set_ylim(p.crop[2], p.crop[3])
        ax.set_facecolor("black")
        ax.set_title(f"{name} mm", fontsize=8, color="white", pad=2)
        for spine in ax.spines.values():
            spine.set_color("gray")
        ax.tick_params(colors="white", which="both")
        ax.xaxis.label.set_color("white")
        ax.yaxis.label.set_color("white")
        _axes_labels(ax, p.plane)
    if title:
        fig.suptitle(title, color="white", fontsize=9)
    fig.tight_layout(pad=0.4)
    path.parent.mkdir(parents=True, exist_ok=True)
    dpi = 110
    fig.canvas.draw()  # 套用等比例後的切面位置
    w, h = fig.get_size_inches() * dpi
    k = dpi / fig.dpi
    layout = []
    for ax, p in zip(axes.ravel(), panels, strict=False):
        bb = ax.get_window_extent()
        layout.append(
            {
                "plane": p.plane,
                "c": snap(vol, p.plane, p.c),
                "px": [bb.x0 * k, h - bb.y1 * k, bb.x1 * k, h - bb.y0 * k],  # 左、上、右、下（圖的像素，原點左上）
                "xlim": list(ax.get_xlim()),
                "ylim": list(ax.get_ylim()),  # (下緣, 上緣) 的 mm
            }
        )
    fig.savefig(path, dpi=dpi, facecolor="black")
    plt.close(fig)
    path.with_suffix(".json").write_text(json.dumps({"size": [round(w), round(h)], "panels": layout}))
    return path


def image_point(path: Path, x: float, y: float) -> np.ndarray | None:
    """圖上的點（0–1000，原點左上）→ 世界 mm；落在切面外 → None。第三個座標是那個切面的位置。"""
    meta = json.loads(path.with_suffix(".json").read_text())
    u, v = x / 1000 * meta["size"][0], y / 1000 * meta["size"][1]
    for p in meta["panels"]:
        left, top, right, bottom = p["px"]
        if left <= u <= right and top <= v <= bottom:
            hv = (
                p["xlim"][0] + (u - left) / (right - left) * (p["xlim"][1] - p["xlim"][0]),
                p["ylim"][0] + (bottom - v) / (bottom - top) * (p["ylim"][1] - p["ylim"][0]),
            )
            out = np.zeros(3)
            ax = {"axial": (0, 1, 2), "coronal": (0, 2, 1), "sagittal": (1, 2, 0)}[p["plane"]]
            out[ax[0]], out[ax[1]], out[ax[2]] = hv[0], hv[1], p["c"]
            return out
    return None


def body_box(vol: Vol, hu: float = -500.0, margin_mm: float = 10.0) -> np.ndarray:
    """身體（HU > hu）的外框（世界 mm）[[x0,x1],[y0,y1],[z0,z1]]。"""
    k, j, i = np.nonzero(vol.arr > hu)
    lo = vol.world([i.min(), j.min(), k.min()]) - margin_mm
    hi = vol.world([i.max(), j.max(), k.max()]) + margin_mm
    return np.stack([lo, hi], axis=1)


def crop_for(plane: str, box: np.ndarray) -> tuple[float, float, float, float]:
    h, v = {"axial": (0, 1), "coronal": (0, 2), "sagittal": (1, 2)}[plane]
    return (box[h][0], box[h][1], box[v][0], box[v][1])


def overview(
    out: Path,
    vol: Vol,
    box: np.ndarray,
    zs: np.ndarray,
    center: np.ndarray,
    *,
    cols: int = 4,
    contours: list[tuple[Vol, str]] = (),
    stem: str,
) -> list[Path]:
    """軸向拼圖＋過 `center` 的冠狀與矢狀。"""
    a = draw(
        out / f"{stem}-axial.png",
        vol,
        [Panel("axial", float(z), crop_for("axial", box)) for z in zs],
        cols,
        contours=contours,
        panel_in=2.9,
    )
    b = draw(
        out / f"{stem}-cor-sag.png",
        vol,
        [
            Panel("coronal", float(center[1]), crop_for("coronal", box)),
            Panel("sagittal", float(center[0]), crop_for("sagittal", box)),
        ],
        2,
        contours=contours,
        panel_in=5.0,
    )
    return [a, b]


# ---------------------------------------------------------------- 模型


def parse_json(text: str) -> dict[str, Any] | None:
    for m in reversed(list(re.finditer(r"\{[^{}]*\}", text or "", re.S))):
        try:
            v = json.loads(m.group(0))
        except json.JSONDecodeError:
            continue
        if isinstance(v, dict):
            return v
    return None


class Backend:
    name: str

    def ask(self, images: list[Path], prompt: str) -> dict[str, Any]:
        raise NotImplementedError


class Claude(Backend):
    def __init__(self, model: str) -> None:
        self.model, self.name = model, f"claude:{model}"

    def ask(self, images: list[Path], prompt: str) -> dict[str, Any]:
        content: list[dict[str, Any]] = [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": "image/png",
                    "data": base64.b64encode(p.read_bytes()).decode(),
                },
            }
            for p in images
        ]
        content.append({"type": "text", "text": prompt})
        msg = json.dumps({"type": "user", "message": {"role": "user", "content": content}})
        cmd = [
            "claude",
            "-p",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
            "--tools",
            "",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--disable-slash-commands",
            "--setting-sources",
            "",
            "--exclude-dynamic-system-prompt-sections",
            "--model",
            self.model,
            "--system-prompt",
            SYSTEM,
        ]
        with tempfile.TemporaryDirectory() as cwd:
            r = subprocess.run(cmd, input=msg + "\n", capture_output=True, text=True, timeout=CALL_TIMEOUT_S, cwd=cwd)
        for line in reversed(r.stdout.splitlines()):
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("type") == "result":
                return {
                    "text": d.get("result") or "",
                    "cost_usd": d.get("total_cost_usd"),
                    "models": list(d.get("modelUsage") or {}),
                    "error": d.get("is_error") and d.get("result"),
                }
        return {"text": "", "error": (r.stderr or r.stdout)[-500:]}


class Agy(Backend):
    def __init__(self, model: str) -> None:
        self.model, self.name = model, f"agy:{model}"

    def ask(self, images: list[Path], prompt: str) -> dict[str, Any]:
        files = "\n".join(f"Image {n}: {p}" for n, p in enumerate(images, 1))
        text = (
            f"Open and look at these image files with view_file (do not do anything else):\n{files}\n\n{SYSTEM}\n\n"
            f"{prompt}"
        )
        cmd = ["agy", "--output-format", "json", "--disable-slash-commands", "--model", self.model, f"-p={text}"]
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=CALL_TIMEOUT_S, cwd=images[0].parent, stdin=subprocess.DEVNULL
        )
        try:
            d = json.loads(r.stdout)
        except json.JSONDecodeError:
            return {"text": "", "error": (r.stderr or r.stdout)[-500:]}
        return {
            "text": d.get("response") or "",
            "usage": d.get("usage"),
            "turns": d.get("num_turns"),
            "error": d.get("error") if d.get("status") != "SUCCESS" else None,
        }


class Ollama(Backend):
    """`model@level`：思考強度（false／low／medium／…）；不寫就是不思考。"""

    NUM_CTX = 32768  # 服務預設的 context 很長，會吃掉一大塊顯示卡記憶體；這裡的圖跟提示用不到這麼多

    def __init__(self, model: str, url: str) -> None:
        self.name = f"ollama:{model}"
        model, _, think = model.partition("@")
        self.model, self.url = model, url.rstrip("/")
        self.think: bool | str = False if think in ("", "false") else think

    def ask(self, images: list[Path], prompt: str) -> dict[str, Any]:
        req = {
            "model": self.model,
            "stream": False,
            "think": self.think,
            "options": {"temperature": 0, "num_ctx": self.NUM_CTX},
            "messages": [
                {"role": "system", "content": SYSTEM},
                {
                    "role": "user",
                    "content": prompt,
                    "images": [base64.b64encode(p.read_bytes()).decode() for p in images],
                },
            ],
        }
        r = urllib.request.Request(
            f"{self.url}/api/chat", json.dumps(req).encode(), {"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(r, timeout=CALL_TIMEOUT_S) as resp:
            d = json.load(resp)
        return {"text": d.get("message", {}).get("content", ""), "error": d.get("error")}


class OpenAICompat(Backend):
    """`model@effort`：`reasoning_effort`（none／low／…）；不寫就用伺服器的預設。"""

    def __init__(self, model: str, url: str) -> None:
        self.name = f"openai:{model}"
        model, _, effort = model.partition("@")
        self.model, self.url, self.effort = model, url.rstrip("/"), effort or None

    def ask(self, images: list[Path], prompt: str) -> dict[str, Any]:
        content: list[dict[str, Any]] = [
            {
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{base64.b64encode(p.read_bytes()).decode()}"},
            }
            for p in images
        ]
        content.append({"type": "text", "text": prompt})
        req: dict[str, Any] = {
            "model": self.model,
            "temperature": 0,
            "messages": [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}],
        }
        if self.effort:
            req["reasoning_effort"] = self.effort
            req["chat_template_kwargs"] = {"reasoning_effort": self.effort}
        r = urllib.request.Request(
            f"{self.url}/chat/completions", json.dumps(req).encode(), {"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(r, timeout=CALL_TIMEOUT_S) as resp:
            d = json.load(resp)
        msg = (d.get("choices") or [{}])[0].get("message", {})
        return {
            "text": msg.get("content") or "",
            "reasoning": msg.get("reasoning_content") or "",
            "error": d.get("error"),
            "usage": d.get("usage"),
        }


def backend(spec: str, ollama_url: str, openai_url: str = "http://127.0.0.1:8080/v1") -> Backend:
    kind, _, model = spec.partition(":")
    if kind == "claude":
        return Claude(model)
    if kind == "agy":
        return Agy(model)
    if kind == "ollama":
        return Ollama(model, ollama_url)
    if kind == "openai":
        return OpenAICompat(model, openai_url)
    raise SystemExit(f"unknown backend: {spec}")


def ask(b: Backend | None, images: list[Path], prompt: str) -> dict[str, Any]:
    """問一次；`b` 是 None（`--render-only`）時不問。"""
    if b is None:
        return {"text": "", "json": None, "seconds": 0.0}
    t0 = time.time()
    try:
        r = b.ask(images, prompt)
    except Exception as e:  # noqa: BLE001 —— 逾時、行程失敗：記下來、這一題算錯
        r = {"text": "", "error": f"{type(e).__name__}: {e}"}
    r["seconds"] = round(time.time() - t0, 1)
    r["json"] = parse_json(r.get("text", ""))
    return r


def point_of(j: dict[str, Any] | None, images: list[Path] | None = None) -> np.ndarray | None:
    """回答 → 世界 mm。`images` 給了：回答是 {"image", "x", "y"}（圖上 0–1000），換算；否則是 {"x", "y", "z"} mm。"""
    try:
        if images is not None:
            n = int(j["image"])  # type: ignore[index]
            if not 1 <= n <= len(images):
                return None
            return image_point(images[n - 1], float(j["x"]), float(j["y"]))  # type: ignore[index]
        return np.array([float(j["x"]), float(j["y"]), float(j["z"])])  # type: ignore[index]
    except (TypeError, KeyError, ValueError):
        return None


# ---------------------------------------------------------------- 資料：TotalSegmentator


@functools.lru_cache(maxsize=4)
def _ct(folder: Path) -> tuple[Vol, Any]:
    return load_lps(folder / "ct.nii.gz")


@dataclass
class Subject:
    sid: str
    folder: Path

    def ct(self) -> tuple[Vol, Any]:
        with _CT_LOCK:  # 幾個模型的執行緒同時要同一個病例：只讀一次
            return _ct(self.folder)

    def mask(self, organ: str) -> Vol:
        ct, ref = self.ct()
        return load_lps(self.folder / "segmentations" / f"{organ}.nii.gz", ref, label=True)[0]


def subjects(root: Path) -> list[Subject]:
    found = sorted(p.parent for p in root.glob("**/ct.nii.gz") if (p.parent / "segmentations").is_dir())
    return [Subject(p.name, p) for p in found]


def organ_ok(path: Path, min_cc: float = 2.0) -> bool:
    """有、夠大、整個在視野裡（沒碰到上下邊界）。看原本的 NIfTI（TotalSegmentator 是軸向切的：陣列第 0 軸 ＝ 頭腳）。"""
    import SimpleITK as sitk

    img = sitk.ReadImage(str(path))
    arr = sitk.GetArrayViewFromImage(img) > 0
    if arr.sum() * float(np.prod(img.GetSpacing())) / 1000.0 < min_cc:
        return False
    zs = np.nonzero(arr.any(axis=(1, 2)))[0]
    return bool(zs.min() > 0 and zs.max() < arr.shape[0] - 1)


def distance_mm(mask: Vol, p: np.ndarray | None) -> float | None:
    """點到遮罩的距離（在裡面 ＝ 0）。"""
    if p is None:
        return None
    if mask.at(p):
        return 0.0
    k, j, i = np.nonzero(mask.arr)
    w = mask.world(np.stack([i, j, k], axis=1))
    return round(float(np.min(np.linalg.norm(w - p, axis=1))), 1)


def pick_items(subs: list[Subject], organs: list[str], n: int, seed: int) -> list[tuple[Subject, str]]:
    """輪流挑器官，每個器官隨機找一個「器官完整在視野裡」的病例。"""
    rng = np.random.default_rng(seed)
    items: list[tuple[Subject, str]] = []
    tried: set[tuple[str, str]] = set()
    order = list(rng.permutation(len(subs)))
    while len(items) < n and len(tried) < len(subs) * len(organs):
        organ = organs[len(items) % len(organs)]
        for idx in order:
            s = subs[int(idx)]
            if (s.sid, organ) in tried:
                continue
            tried.add((s.sid, organ))
            f = s.folder / "segmentations" / f"{organ}.nii.gz"
            if f.is_file() and organ_ok(f):
                items.append((s, organ))
                break
        else:
            organs = [o for o in organs if o != organ] or organs
        order = list(np.roll(order, 1))
    return items


# ---------------------------------------------------------------- 考題：找器官


def task_locate(
    b: Backend | None,
    items: list[tuple[Subject, str]],
    out: Path,
    rounds: int,
    start: int = 0,
    answer: str = "mm",
) -> list[dict[str, Any]]:
    on_image = answer == "image"
    where = '{"image": <n>, "x": <0-1000>, "y": <0-1000>}' if on_image else '{"x": <mm>, "y": <mm>, "z": <mm>}'
    res = []
    for n, (s, organ) in enumerate(items, start):
        ct, _ = s.ct()
        mask = s.mask(organ)
        box = body_box(ct)
        center = box.mean(axis=1)
        zs = np.linspace(box[2][0] + 15, box[2][1] - 15, 12)
        stem = f"locate-{n:02d}-{s.sid}-{organ}"
        imgs = overview(out, ct, box, zs, center, stem=stem)
        label = ORGANS[organ]
        prompt = (
            f"{POINT if on_image else COORDS}\n\nImage 1: axial CT slices spread over the body. Image 2: a coronal "
            f"and a sagittal CT slice through the centre of the body.\n\nGive one point inside the patient's "
            f"{label}, well inside the organ and away from its edges. Reply with JSON only: {where}"
        )
        turns = []
        r = ask(b, imgs, prompt)
        p = point_of(r["json"], imgs if on_image else None)
        turns.append(
            {
                "round": 1,
                "answer": r["json"],
                "raw": r.get("text", "")[-400:],
                "error": r.get("error"),
                "seconds": r["seconds"],
                "cost_usd": r.get("cost_usd"),
                "point_mm": None if p is None else [round(float(v), 1) for v in p],
                "inside": bool(mask.at(p)) if p is not None else False,
                "distance_mm": distance_mm(mask, p),
            }
        )
        for rnd in range(2, rounds + 1):
            if p is None or b is None:
                break
            near = draw(
                out / f"{stem}-r{rnd}.png",
                ct,
                [
                    Panel(pl, float(p[ax]), crop_for(pl, box))
                    for pl, ax in (("axial", 2), ("coronal", 1), ("sagittal", 0))
                ],
                3,
                marker=p,
                panel_in=4.2,
            )
            prev = "" if on_image else f" x={p[0]:.1f}, y={p[1]:.1f}, z={p[2]:.1f} mm,"
            prompt2 = (
                f"{POINT if on_image else COORDS}\n\nImages 1 and 2 are the same overview as before. Image 3: "
                f"axial, coronal and sagittal slices through your previous point,{prev} marked with a red cross."
                f"\n\nIs the red cross inside the patient's {label}? Reply with JSON only: "
                f'{{"inside": true|false, {where[1:]} -- the same point if it is inside, otherwise a corrected '
                "point inside the organ."
            )
            shown = [*imgs, near]
            r = ask(b, shown, prompt2)
            said = (r["json"] or {}).get("inside")
            truth_prev = bool(mask.at(p))
            q = point_of(r["json"], shown if on_image else None) if said is not True else p
            turns.append(
                {
                    "round": rnd,
                    "answer": r["json"],
                    "raw": r.get("text", "")[-400:],
                    "error": r.get("error"),
                    "seconds": r["seconds"],
                    "cost_usd": r.get("cost_usd"),
                    "said_inside": said,
                    "prev_inside": truth_prev,
                    "point_mm": None if q is None else [round(float(v), 1) for v in q],
                    "inside": bool(mask.at(q)) if q is not None else False,
                    "distance_mm": distance_mm(mask, q),
                }
            )
            p = q
            if said is True:
                break
        res.append(
            {
                "task": "locate",
                "subject": s.sid,
                "organ": organ,
                "turns": turns,
                "first_inside": turns[0]["inside"],
                "final_inside": turns[-1]["inside"],
                "first_mm": turns[0]["distance_mm"],
                "final_mm": turns[-1]["distance_mm"],
            }
        )
    return res


# ---------------------------------------------------------------- 考題：輪廓錯誤


def corrupt(ct: Vol, mask: Vol, kind: str, radius_mm: float, rng: np.random.Generator) -> tuple[Vol, Vol]:
    """回 (弄錯的遮罩, 錯的那一塊)。球心挑在器官中段 60% 的邊界上；改變太少就換一個。"""
    from scipy.ndimage import binary_erosion

    m = mask.arr
    edge = m & ~binary_erosion(m)
    zs = np.nonzero(m.any(axis=(1, 2)))[0]
    lo, hi = np.percentile(zs, [20, 80])
    k, j, i = np.nonzero(edge)
    sel = (k >= lo) & (k <= hi)
    k, j, i = k[sel], j[sel], i[sel]
    body = ct.arr > -500
    zz, yy, xx = np.indices(m.shape, sparse=True)
    for _ in range(50):
        c = rng.integers(len(i))
        d2 = (
            ((xx - i[c]) * mask.spacing[0]) ** 2
            + ((yy - j[c]) * mask.spacing[1]) ** 2
            + ((zz - k[c]) * mask.spacing[2]) ** 2
        )
        ball = d2 <= radius_mm**2
        region = ball & body & ~m if kind == "leak" else ball & m
        if region.sum() * float(np.prod(mask.spacing)) >= 2000.0:  # 2 cc
            return mask.like((m | region) if kind == "leak" else (m & ~region)), mask.like(region)
    raise RuntimeError("no visible error region")


def task_errors(
    b: Backend | None,
    items: list[tuple[Subject, str]],
    out: Path,
    radius_mm: float,
    seed: int,
    start: int = 0,
    answer: str = "mm",
) -> list[dict[str, Any]]:
    """第 n 題的錯誤種類與位置只由 (seed, n) 決定：每個模型拿到一樣的題目。"""
    from scipy.ndimage import binary_dilation

    kinds = ["leak", "miss", "leak", "miss", "none"]
    res = []
    for n, (s, organ) in enumerate(items, start):
        rng = np.random.default_rng([seed, n])
        ct, _ = s.ct()
        mask = s.mask(organ)
        kind = kinds[n % len(kinds)]
        shown, region = (
            (mask, mask.like(np.zeros_like(mask.arr))) if kind == "none" else corrupt(ct, mask, kind, radius_mm, rng)
        )
        k, j, i = np.nonzero(shown.arr)
        lo, hi = shown.world([i.min(), j.min(), k.min()]), shown.world([i.max(), j.max(), k.max()])
        box = np.stack([lo - 40, hi + 40], axis=1)
        center = (lo + hi) / 2
        zs = np.linspace(lo[2] + 2, hi[2] - 2, 16)
        stem = f"errors-{n:02d}-{s.sid}-{organ}-{kind}"
        imgs = overview(out, ct, box, zs, center, contours=[(shown, "yellow")], stem=stem)
        label = ORGANS[organ]
        on_image = answer == "image"
        where = '"image": <n>, "x": <0-1000>, "y": <0-1000>' if on_image else '"x": <mm>, "y": <mm>, "z": <mm>'
        prompt = (
            f"{POINT if on_image else COORDS}\n\nThe yellow line is a contour of the patient's {label}. Image 1: "
            "axial CT slices through the organ. Image 2: a coronal and a sagittal slice through its centre.\n\n"
            f"The contour may contain one error: a LEAK (it includes a lump of neighbouring tissue that is not "
            f"{label}) or a MISS (a part of the organ is left outside the contour). It may also be correct. Reply "
            f'with JSON only: {{"error": "leak"|"miss"|"none", {where}}} where the point is in the middle of the '
            "wrong region (leave it out for none)."
        )
        r = ask(b, imgs, prompt)
        said = str((r["json"] or {}).get("error", "")).lower() or None
        p = point_of(r["json"], imgs if on_image else None)
        hit = None
        if kind != "none" and p is not None:
            grown = region.like(binary_dilation(region.arr, iterations=int(round(ERROR_HIT_MM / SPACING_MM))))
            hit = bool(grown.at(p))
        res.append(
            {
                "task": "errors",
                "subject": s.sid,
                "organ": organ,
                "truth": kind,
                "said": said,
                "correct": said == kind,
                "point_hit": hit,
                "point_mm": None if p is None else [round(float(v), 1) for v in p],
                "answer": r["json"],
                "raw": r.get("text", "")[-400:],
                "error": r.get("error"),
                "seconds": r["seconds"],
                "cost_usd": r.get("cost_usd"),
                "region_cc": round(float(region.arr.sum() * np.prod(region.spacing)) / 1000, 1),
            }
        )
    return res


# ---------------------------------------------------------------- 考題：配準


def _rire() -> Any:
    spec = importlib.util.spec_from_file_location(
        "rire_validation", ROOT / "scripts" / "validate-registration-mr-ct.py"
    )
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    sys.modules[spec.name] = mod  # type: ignore[union-attr]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def _sample(arr: np.ndarray, grid: Any, world: np.ndarray, fill: float) -> np.ndarray:
    from scipy.ndimage import map_coordinates

    w2i = np.asarray(grid.world_to_index_matrix, dtype=np.float64).reshape(4, 4)
    idx = world @ w2i[:3, :3].T + w2i[:3, 3]
    return map_coordinates(arr, [idx[:, 2], idx[:, 1], idx[:, 0]], order=1, cval=fill).astype(np.float32)


@dataclass
class RegCase:
    name: str
    ct: Vol  # 顯示用的軸對齊網格
    mr_arr: np.ndarray
    mr_grid: Any
    gold: np.ndarray  # CT 世界 → MR 世界
    head: np.ndarray  # 頭部的點（CT 世界）
    center: np.ndarray
    box: np.ndarray

    def mr_display(self, a: np.ndarray) -> Vol:
        """MR 目前放在 `a`（MR 內容在 CT 世界的位置 ＝ a · 真值位置）。"""
        nz, ny, nx = self.ct.arr.shape
        kk, jj, ii = np.meshgrid(np.arange(nz), np.arange(ny), np.arange(nx), indexing="ij")
        w = self.ct.world(np.stack([ii.ravel(), jj.ravel(), kk.ravel()], axis=1))
        inv = np.linalg.inv(a)
        w = w @ inv[:3, :3].T + inv[:3, 3]
        w = w @ self.gold[:3, :3].T + self.gold[:3, 3]
        return self.ct.like(_sample(self.mr_arr, self.mr_grid, w, 0.0).reshape(nz, ny, nx))

    def residual(self, a: np.ndarray) -> float:
        moved = self.head @ a[:3, :3].T + a[:3, 3]
        return round(float(np.linalg.norm(moved - self.head, axis=1).mean()), 2)


def rire_cases(root: Path, spacing: float = 1.25) -> list[RegCase]:
    rv = _rire()
    case = root / "training_001"
    ct = rv.read_volume(case / "ct")
    if ct is None:
        return []
    ct_arr, ct_grid = ct
    corners = np.asarray(ct_grid.corners_world, dtype=np.float64)
    lo, hi = corners.min(axis=0), corners.max(axis=0)
    shape = tuple(int(v) for v in np.floor((hi - lo) / spacing)[::-1] + 1)
    disp = Vol(np.zeros(shape, np.float32), lo, np.full(3, spacing))
    kk, jj, ii = np.meshgrid(*(np.arange(n) for n in shape), indexing="ij")
    w = disp.world(np.stack([ii.ravel(), jj.ravel(), kk.ravel()], axis=1))
    disp.arr = _sample(ct_arr, ct_grid, w, -1024.0).reshape(shape)
    head = rv.head_points(ct, 5000)
    box = body_box(disp, margin_mm=15.0)
    out = []
    for seq in ("T1", "T2", "PD"):
        std = case / "transformations" / f"ct_{seq}.standard"
        mr = rv.read_volume(case / f"mr_{seq}")
        if mr is None or not std.is_file():
            continue
        p, q = rv.read_standard(std)
        out.append(
            RegCase(f"training_001/{seq}", disp, mr[0], mr[1], rv.gold_matrix(p, q), head, head.mean(axis=0), box)
        )
    return out


def fusion_images(rc: RegCase, mr: Vol, path: Path) -> list[Path]:
    ct_n = _gray(rc.ct.arr, HEAD_CT)
    pos = mr.arr[mr.arr > 0]
    hi = float(np.percentile(pos, 99)) if pos.size else 1.0
    mr_n = np.clip(mr.arr / max(hi, 1e-6), 0, 1)
    ctv, mrv = rc.ct.like(ct_n), mr.like(mr_n)

    def blend(plane: str, c: float) -> np.ndarray:
        a, _, _ = _plane(ctv, plane, c)
        m, _, _ = _plane(mrv, plane, c)
        return np.stack([m, a, m], axis=-1)

    def checker(plane: str, c: float) -> np.ndarray:
        a, ext, _ = _plane(ctv, plane, c)
        m, _, _ = _plane(mrv, plane, c)
        h, v = _centers(ext, a.shape)
        sq = ((np.floor(h / 20.0)[None, :] + np.floor(v / 20.0)[:, None]) % 2).astype(bool)
        g = np.where(sq, a, m)
        return np.stack([g, g, g], axis=-1)

    c = rc.center
    panels = [
        Panel("axial", float(c[2]), crop_for("axial", rc.box)),
        Panel("coronal", float(c[1]), crop_for("coronal", rc.box)),
        Panel("sagittal", float(c[0]), crop_for("sagittal", rc.box)),
    ]
    a = draw(
        path.with_name(path.stem + "-fusion.png"),
        rc.ct,
        panels,
        3,
        rgb=blend,
        panel_in=4.2,
        title="CT green, MR magenta (grey where they agree)",
    )
    b = draw(
        path.with_name(path.stem + "-checker.png"),
        rc.ct,
        panels,
        3,
        rgb=checker,
        panel_in=4.2,
        title="checkerboard: CT and MR in alternating 20 mm squares",
    )
    return [a, b]


def rigid(rot_deg: np.ndarray, shift: np.ndarray, center: np.ndarray) -> np.ndarray:
    from scipy.spatial.transform import Rotation

    m = np.eye(4)
    m[:3, :3] = Rotation.from_euler("xyz", rot_deg, degrees=True).as_matrix()
    m[:3, 3] = center - m[:3, :3] @ center + shift
    return m


def task_register(
    b: Backend | None,
    cases: list[RegCase],
    n: int,
    out: Path,
    rounds: int,
    shift_mm: float,
    rot_deg: float,
    seed: int,
    start: int = 0,
) -> list[dict[str, Any]]:
    """第 t 題的偏移只由 (seed, t) 決定：每個模型拿到一樣的題目。"""
    res = []
    for t in range(start, start + n):
        rng = np.random.default_rng([seed, 2, t])
        rc = cases[t % len(cases)]
        while True:
            shift = rng.uniform(-shift_mm, shift_mm, 3)
            if np.linalg.norm(shift) >= 8.0:
                break
        rot = rng.uniform(-rot_deg, rot_deg, 3) if t % 2 else np.zeros(3)
        a = rigid(rot, shift, rc.center)
        turns = []
        start = rc.residual(a)
        total = np.zeros(3)
        for rnd in range(1, rounds + 1):
            imgs = fusion_images(rc, rc.mr_display(a), out / f"register-{t:02d}-r{rnd}.png")
            moved = (
                ""
                if rnd == 1
                else (
                    f" The MR has already been moved by your earlier estimates (total dx={total[0]:.1f}, "
                    f"dy={total[1]:.1f}, dz={total[2]:.1f} mm); estimate the remaining correction."
                )
            )
            prompt = (
                f"{COORDS}\n\nThe images show a CT and an MR of the same head in three planes. Image 1: colour "
                "fusion, CT green and MR magenta; where they line up the image looks grey. Image 2: a checkerboard "
                "of CT and MR squares. The MR is misplaced by a rigid shift and possibly a small rotation.{moved}\n\n"
                "Estimate the translation in mm to apply to the MR so that it lines up with the CT. If it is "
                'already aligned within about 2 mm, say so. Reply with JSON only: {"aligned": true|false, '
                '"dx": <mm>, "dy": <mm>, "dz": <mm>}'
            ).replace("{moved}", moved)
            r = ask(b, imgs, prompt)
            j = r["json"] or {}
            before = rc.residual(a)
            try:
                d = np.array([float(j.get("dx", 0)), float(j.get("dy", 0)), float(j.get("dz", 0))])
            except (TypeError, ValueError):
                d = np.zeros(3)
            said = j.get("aligned")
            if b is not None and said is not True and r["json"] is not None:
                step = np.eye(4)
                step[:3, 3] = d
                a = step @ a
                total += d
            turns.append(
                {
                    "round": rnd,
                    "answer": r["json"],
                    "raw": r.get("text", "")[-300:],
                    "error": r.get("error"),
                    "seconds": r["seconds"],
                    "cost_usd": r.get("cost_usd"),
                    "said_aligned": said,
                    "residual_before_mm": before,
                    "residual_after_mm": rc.residual(a),
                }
            )
            if b is None or said is True or r["json"] is None:
                break
        res.append(
            {
                "task": "register",
                "case": rc.name,
                "shift_mm": [round(float(v), 1) for v in shift],
                "rot_deg": [round(float(v), 1) for v in rot],
                "start_mm": start,
                "final_mm": turns[-1]["residual_after_mm"],
                "turns": turns,
            }
        )
    return res


# ---------------------------------------------------------------- 彙整


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    def mean(v: list[float]) -> float | None:
        v = [x for x in v if x is not None]
        return round(float(np.mean(v)), 2) if v else None

    def med(v: list[float]) -> float | None:
        v = [x for x in v if x is not None]
        return round(float(np.median(v)), 2) if v else None

    out: dict[str, Any] = {}
    loc = [r for r in rows if r["task"] == "locate"]
    if loc:
        claims = [t for r in loc for t in r["turns"] if t.get("said_inside") is not None]
        out["locate"] = {
            "n": len(loc),
            "first_inside": mean([float(r["first_inside"]) for r in loc]),
            "final_inside": mean([float(r["final_inside"]) for r in loc]),
            "first_mm_median": med([r["first_mm"] for r in loc]),
            "final_mm_median": med([r["final_mm"] for r in loc]),
            "claim_inside_right": mean([float(t["said_inside"] == t["prev_inside"]) for t in claims]),
            "false_inside": sum(1 for t in claims if t["said_inside"] is True and not t["prev_inside"]),
            "by_organ": {
                o: mean([float(r["final_inside"]) for r in loc if r["organ"] == o])
                for o in dict.fromkeys(r["organ"] for r in loc)
            },
        }
    err = [r for r in rows if r["task"] == "errors"]
    if err:
        out["errors"] = {
            "n": len(err),
            "type_correct": mean([float(r["correct"]) for r in err]),
            "by_truth": {
                k: mean([float(r["correct"]) for r in err if r["truth"] == k]) for k in ("leak", "miss", "none")
            },
            "point_hit_when_error": mean([float(bool(r["point_hit"])) for r in err if r["truth"] != "none"]),
        }
    reg = [r for r in rows if r["task"] == "register"]
    if reg:
        stops = [t for r in reg for t in r["turns"] if t.get("said_aligned") is True]
        out["register"] = {
            "n": len(reg),
            "start_mm_median": med([r["start_mm"] for r in reg]),
            "after_round1_mm_median": med([r["turns"][0]["residual_after_mm"] for r in reg]),
            "final_mm_median": med([r["final_mm"] for r in reg]),
            "final_under_5mm": mean([float(r["final_mm"] < 5.0) for r in reg]),
            "said_aligned_residual_mm": [t["residual_before_mm"] for t in stops],
        }
    secs = [t.get("seconds") for r in rows for t in (r.get("turns") or [r])]
    cost = [t.get("cost_usd") for r in rows for t in (r.get("turns") or [r]) if t.get("cost_usd") is not None]
    errors = sum(1 for r in rows for t in (r.get("turns") or [r]) if t.get("error") or t.get("answer") is None)
    out["calls"] = {
        "n": len(secs),
        "seconds_median": med(secs),
        "cost_usd": round(sum(cost), 2) if cost else None,
        "failed_or_unparsed": errors,
    }
    return out


def markdown(summary: dict[str, dict[str, Any]]) -> str:
    lines = [
        "| 模型 | 找器官 第 1 輪在裡面 | 最後在裡面 | 距離中位數 第 1 輪→最後（mm） | 說「在裡面」對 | 錯誤種類對 | "
        "錯誤點命中 | 配準殘差中位數 起點→第 1 輪→最後（mm） | 最後 < 5 mm | 呼叫數／秒（中位）／費用 |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for name, s in summary.items():
        lo, er, rg, c = s.get("locate", {}), s.get("errors", {}), s.get("register", {}), s.get("calls", {})
        lines.append(
            f"| {name} | {lo.get('first_inside')} | {lo.get('final_inside')} | {lo.get('first_mm_median')}→"
            f"{lo.get('final_mm_median')} | {lo.get('claim_inside_right')} | {er.get('type_correct')} | "
            f"{er.get('point_hit_when_error')} | {rg.get('start_mm_median')}→{rg.get('after_round1_mm_median')}→"
            f"{rg.get('final_mm_median')} | {rg.get('final_under_5mm')} | {c.get('n')}／{c.get('seconds_median')}／"
            f"{c.get('cost_usd')} |"
        )
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n")[0], formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--tasks", default="locate,errors,register")
    ap.add_argument("--models", default=DEFAULT_MODELS)
    ap.add_argument("--n", type=int, default=24, help="questions per task")
    ap.add_argument("--n-register", type=int, default=12)
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--workers", type=int, default=3, help="questions at the same time per model (ollama, openai: 1)")
    ap.add_argument("--blob-mm", type=float, default=15.0)
    ap.add_argument("--shift", type=float, default=25.0)
    ap.add_argument("--rot", type=float, default=5.0)
    ap.add_argument("--seed", type=int, default=20261120)
    ap.add_argument("--totalseg", type=Path, default=DEFAULT_TOTALSEG)
    ap.add_argument("--rire", type=Path, default=DEFAULT_RIRE)
    ap.add_argument("--ollama-url", default="http://127.0.0.1:11434")
    ap.add_argument("--openai-url", default="http://127.0.0.1:8080/v1")
    ap.add_argument("--answer", choices=("mm", "image"), default="mm", help="read mm ticks, or point on the image")
    ap.add_argument("--render-only", action="store_true", help="draw the images, ask no model")
    ap.add_argument("--out", type=Path, required=True)
    args = ap.parse_args()

    tasks = set(args.tasks.split(","))
    specs = [""] if args.render_only else args.models.split(",")
    args.out.mkdir(parents=True, exist_ok=True)
    subs = subjects(args.totalseg) if tasks & {"locate", "errors"} else []
    loc_items = pick_items(subs, list(ORGANS), args.n, args.seed) if "locate" in tasks else []
    err_items = pick_items(subs, list(ERROR_ORGANS), args.n, args.seed + 7) if "errors" in tasks else []
    reg_cases = rire_cases(args.rire) if "register" in tasks else []
    print(
        f"locate {len(loc_items)}, errors {len(err_items)}, register {args.n_register if reg_cases else 0}"
        f" (subjects {len(subs)}, RIRE sequences {len(reg_cases)})",
        flush=True,
    )
    lock = threading.Lock()

    def run(spec: str) -> tuple[str, list[dict[str, Any]]]:
        b = backend(spec, args.ollama_url, args.openai_url) if spec else None
        name = b.name if b else "render-only"
        img = args.out / "images" / re.sub(r"[^A-Za-z0-9._-]+", "_", name)
        rows: list[dict[str, Any]] = []
        jsonl = args.out / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', name)}.jsonl"
        jsonl.unlink(missing_ok=True)

        def keep(rs: list[dict[str, Any]]) -> None:
            with lock, jsonl.open("a") as f:
                for r in rs:
                    f.write(json.dumps({"model": name, **r}, ensure_ascii=False) + "\n")
            rows.extend(rs)

        jobs: list[Callable[[], list[dict[str, Any]]]] = [
            *(
                functools.partial(task_locate, b, [one], img, args.rounds, n, args.answer)
                for n, one in enumerate(loc_items)
            ),
            *(
                functools.partial(task_errors, b, [one], img, args.blob_mm, args.seed, n, args.answer)
                for n, one in enumerate(err_items)
            ),
            *(
                functools.partial(task_register, b, reg_cases, 1, img, args.rounds, args.shift, args.rot, args.seed, t)
                for t in range(args.n_register if reg_cases else 0)
            ),
        ]
        workers = 1 if isinstance(b, Ollama | OpenAICompat) or b is None else args.workers
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for rs in pool.map(lambda job: job(), jobs):
                keep(rs)
        with lock:
            print(f"{name}: done, {len(rows)} questions", flush=True)
        return name, rows

    with ThreadPoolExecutor(max_workers=len(specs)) as pool:
        results = dict(pool.map(run, specs))
    summary = {name: summarize(rows) for name, rows in results.items() if rows}
    (args.out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    (args.out / "summary.md").write_text(markdown(summary))
    print(markdown(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
