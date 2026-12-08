"""nnInteractive plugin（契約 v1）：在 ROI 編輯裡用點、框、塗抹、套索互動式分割，結果直接寫進目前選的結構。

一個互動 session ＝ 一個宿主 job（callback 模式）：

1. 介面在使用者第一次用工具時 `POST /api/v1/plugins/nninteractive/run`（`params.mask_grid` ＝ 結構的 MaskGrid）。
2. `run()` 抓影像（不在 MaskGrid 上就線性取樣過去）、載模型（用到才上 GPU），進度回報 `ready`，然後等：
   使用者結束（`POST /sessions/{job}/close`）、閒置超過 `RTGAIA_NNI_IDLE_S`（預設 600 秒）或取消 → 放掉顯存、job 完成。
3. 每次互動走自訂端點（宿主代理 `/api/v1/modules/nninteractive/…`，帶 `X-RTGaia-Actor`／`X-RTGaia-Role`）：
   `POST /sessions/{job}/seed`（以結構目前的 mask 重新起始）、`POST /sessions/{job}/interact` → 這次改到的區塊。
   只有開 session 的那個使用者能用。

區塊與 mask 的線路格式：`box` ＝ `[[k0, k1], [j0, j1], [i0, i1]]`（MaskGrid 的索引、半開）；`bits` ＝ 區塊內 `(k, j, i)`
順序的 0／1 以 `numpy.packbits(bitorder="little")` 打包再 base64。

環境：`RTGAIA_NNI_ENGINE`（nninteractive｜fake）、`RTGAIA_NNI_DEVICE`（gpu｜cpu）、`RTGAIA_NNI_SESSIONS`（同時幾個
session，預設 2）、`RTGAIA_NNI_IDLE_S`、`RTGAIA_NNI_MODEL`（模型 id，預設 nnInteractive 推薦的）、
`NNINTERACTIVE_MODEL_DIR`（權重放哪，預設 `~/.nninteractive`）。
"""

from __future__ import annotations

import base64
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from engine import ENGINE_ID, Box, Session, crop_slices, open_session, soup
from fastapi import HTTPException, Request
from rtgaia_geom import Grid
from rtgaia_plugin_sdk import PluginApp, RunContext, grids_equal, require_role

PLUGIN_ID = "nninteractive"
VERSION = "0.1.6"
UI_DIR = Path(__file__).parent / "ui" / "dist"
IDLE_S = float(os.environ.get("RTGAIA_NNI_IDLE_S", "600"))
SESSIONS = max(1, int(os.environ.get("RTGAIA_NNI_SESSIONS", "2")))
MAX_BOX_VOXELS = 64_000_000
"""一次送進來的 seed／塗抹區塊上限（512 × 512 × 244）。"""


# ── 線路格式 ──────────────────────────────────────────────────────────────────
def pack(mask: np.ndarray) -> str:
    flat = np.ascontiguousarray(mask, dtype=np.uint8).ravel() > 0
    return base64.b64encode(np.packbits(flat, bitorder="little")).decode()


def unpack(bits: str, shape: tuple[int, ...]) -> np.ndarray:
    n = int(np.prod(shape))
    raw = np.frombuffer(base64.b64decode(bits), dtype=np.uint8)
    if raw.size != (n + 7) // 8:
        raise HTTPException(422, {"code": "PL-SCHEMA", "message": f"bits hold {raw.size * 8} voxels, box has {n}"})
    return np.unpackbits(raw, bitorder="little")[:n].reshape(shape).astype(bool)


def check_box(box: Any, shape: tuple[int, ...], *, slice_axis: bool = False) -> Box:
    """`[[k0, k1], [j0, j1], [i0, i1]]` 在體積裡、非空；`slice_axis` 時恰好有一軸只有一格（2D 的提示）。"""
    try:
        out = [[int(a), int(b)] for a, b in box]
    except (TypeError, ValueError) as exc:
        msg = "box must be [[k0, k1], [j0, j1], [i0, i1]]"
        raise HTTPException(422, {"code": "PL-SCHEMA", "message": msg}) from exc
    if len(out) != 3 or any(not 0 <= a < b <= n for (a, b), n in zip(out, shape, strict=True)):
        raise HTTPException(422, {"code": "PL-SCHEMA", "message": f"box {out} is outside the image {list(shape)}"})
    if slice_axis and sum(b - a == 1 for a, b in out) < 1:
        raise HTTPException(422, {"code": "PL-SCHEMA", "message": "a box, scribble or lasso lies on one slice"})
    if int(np.prod([b - a for a, b in out])) > MAX_BOX_VOXELS:
        raise HTTPException(413, {"code": "PL-QUOTA", "message": "box too large"})
    return out


# ── sessions ─────────────────────────────────────────────────────────────────
@dataclass
class Live:
    job_id: str
    actor: str
    status: str = "loading"
    """loading → ready → closed；載入失敗 → failed。"""
    error: str | None = None
    engine: Session | None = None
    shape: tuple[int, int, int] | None = None
    interactions: int = 0
    last_used: float = field(default_factory=time.monotonic)
    closed: threading.Event = field(default_factory=threading.Event)
    lock: threading.Lock = field(default_factory=threading.Lock)


LIVE: dict[str, Live] = {}
LIVE_LOCK = threading.Lock()


def _mask_grid(params: dict[str, Any], frame_of_reference_uid: str) -> Grid | None:
    g = params.get("mask_grid")
    if not isinstance(g, dict):
        return None
    return Grid(size=tuple(int(v) for v in g["size"]), spacing=tuple(float(v) for v in g["spacing"]),  # type: ignore[arg-type]
                origin=tuple(float(v) for v in g["origin"]), direction=tuple(float(v) for v in g["direction"]),  # type: ignore[arg-type]
                frame_of_reference_uid=frame_of_reference_uid)  # fmt: skip


def _onto(volume: np.ndarray, grid: Grid, target: Grid) -> np.ndarray:
    """影像不在結構的 MaskGrid 上（同一個 FoR 的另一組影像）→ 線性取樣到 MaskGrid；外面填影像的最小值。"""
    import SimpleITK as sitk
    from rtgaia_plugin_sdk.geometry import to_sitk

    reference = to_sitk(np.zeros(tuple(reversed(target.size)), dtype=np.float32), target)
    out = sitk.Resample(to_sitk(volume.astype(np.float32), grid), reference, sitk.Transform(), sitk.sitkLinear,
                        float(volume.min()))  # fmt: skip
    return sitk.GetArrayFromImage(out)


def run(ctx: RunContext) -> None:
    actor = str(ctx.request.get("actor", {}).get("username") or "")
    live = Live(job_id=ctx.job_id, actor=actor)
    with LIVE_LOCK:
        LIVE[ctx.job_id] = live
    try:
        ctx.progress(5, "loading image")
        volume, grid = ctx.fetch_image()
        target = _mask_grid(ctx.params, grid.frame_of_reference_uid)
        if target is not None and grids_equal(target, grid) is not None:
            ctx.progress(15, "resampling onto the structure grid")
            volume = _onto(volume, grid, target)
        ctx.progress(25, "loading model")
        engine = open_session(volume)
        with live.lock:
            live.engine, live.shape, live.status = engine, tuple(volume.shape), "ready"  # type: ignore[assignment]
        ctx.progress(50, "ready")
        ctx.audit("nninteractive.session", {"engine": ENGINE_ID, "device": engine.device, "shape": list(volume.shape)})
        while not live.closed.wait(1.0):
            ctx.check_cancelled()
            if time.monotonic() - live.last_used > IDLE_S:
                break
    except Exception as exc:
        live.status, live.error = "failed", f"{type(exc).__name__}: {exc}"
        raise
    finally:
        with live.lock:
            if live.engine is not None:
                live.engine.close()
                live.engine = None
            if live.status != "failed":  # 失敗的留著，介面讀得到原因
                live.status = "closed"
                with LIVE_LOCK:
                    LIVE.pop(ctx.job_id, None)
        if live.interactions:
            ctx.audit("nninteractive.session.end", {"interactions": live.interactions})


MANIFEST: dict[str, Any] = {
    "id": PLUGIN_ID,
    "version": VERSION,
    "api_version": "1",
    "label": "nnInteractive",
    "description": "互動式 3D 分割：在 ROI 編輯裡用點、框、塗抹、套索，結果直接寫進目前選的結構（可復原）。"
    "模型 nnInteractive（MIC-DKFZ），權重 CC BY-NC-SA 4.0（非商業）。",
    "icon": "✋",
    "licenses": ["Apache-2.0"],
    "soup": soup(),
    "required_role": "contourer",
    "capabilities": ["read-image", "audit"],
    "inputs": {
        "image": {"required": True, "format": "nifti"},
        "params_schema": {
            "type": "object",
            "properties": {
                "mask_grid": {
                    "type": "object",
                    "title": "Grid of the structure being drawn (MaskGrid)",
                    "description": "The image is resampled onto it if needed; prompts and results use its indices",
                    "required": ["size", "spacing", "origin", "direction"],
                    "properties": {
                        "size": {"type": "array", "items": {"type": "integer"}, "minItems": 3, "maxItems": 3},
                        "spacing": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                        "origin": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
                        "direction": {"type": "array", "items": {"type": "number"}, "minItems": 9, "maxItems": 9},
                    },
                },
            },
        },
    },
    # 結果不走 ImportBundle：介面直接寫進使用者正在畫的結構（跟筆刷一樣）
    "outputs": {"kinds": ["structures"], "encodings": ["json-mask"]},
    "execution": {"timeout_s": 4 * 3600, "progress": "callback", "concurrency": SESSIONS},
}
if UI_DIR.is_dir():
    MANIFEST["ui"] = {
        "bundle": "/ui/index.js",
        "sdk_version": "^0.1.3",
        "trust": "host-equivalent",
        "panels": [f"{PLUGIN_ID}.panel"],
    }

plugin = PluginApp(manifest=MANIFEST, run=run, ui_dir=UI_DIR if UI_DIR.is_dir() else None)
app = plugin.app


def _live(job_id: str, request: Request) -> Live:
    actor = require_role(request, "contourer")
    with LIVE_LOCK:
        live = LIVE.get(job_id)
    if live is None or live.status == "closed":
        raise HTTPException(410, {"code": "PL-DOWN", "message": "the session has ended; start a new one"})
    if live.actor != actor:
        raise HTTPException(403, {"code": "PL-SCOPE", "message": "this session belongs to another user"})
    return live


def _ready(live: Live) -> Session:
    if live.status == "failed":
        raise HTTPException(409, {"code": "PL-DOWN", "message": live.error or "the session failed"})
    if live.status != "ready" or live.engine is None:
        raise HTTPException(409, {"code": "PL-DOWN", "message": "the session is still loading"})
    live.last_used = time.monotonic()
    return live.engine


@app.get("/sessions/{job_id}")
def session_state(job_id: str, request: Request) -> dict[str, Any]:
    live = _live(job_id, request)
    engine = live.engine
    return {"status": live.status, "error": live.error, "shape": live.shape, "interactions": live.interactions,
            "engine": ENGINE_ID, "device": engine.device if engine else None,
            "scribble_thickness": engine.scribble_thickness if engine else None}  # fmt: skip


@app.post("/sessions/{job_id}/seed")
async def session_seed(job_id: str, request: Request) -> dict[str, Any]:
    """以結構目前的 mask 重新起始（清掉之前的互動）。`box` 為 null ＝ 空的結構。"""
    live = _live(job_id, request)
    body = await request.json()
    with live.lock:
        engine = _ready(live)
        mask = np.zeros(engine.target.shape, dtype=np.uint8)
        if body.get("box") is not None:
            box = check_box(body["box"], mask.shape)
            mask[crop_slices(box)] = unpack(str(body.get("bits", "")), tuple(b - a for a, b in box))
        engine.seed(mask)
        return {"voxels": int(engine.target.sum())}


@app.post("/sessions/{job_id}/interact")
async def session_interact(job_id: str, request: Request) -> dict[str, Any]:
    """一個提示 → 這次改到的區塊（`box` 為 null ＝ 沒改）。"""
    live = _live(job_id, request)
    body = await request.json()
    kind = body.get("kind")
    positive = bool(body.get("positive", True))
    with live.lock:
        engine = _ready(live)
        shape = engine.target.shape
        t0 = time.perf_counter()
        if kind == "point":
            try:
                kji = tuple(int(round(float(v))) for v in body["point"])
            except (KeyError, TypeError, ValueError) as exc:
                raise HTTPException(422, {"code": "PL-SCHEMA", "message": "point must be [k, j, i]"}) from exc
            if len(kji) != 3 or any(not 0 <= c < n for c, n in zip(kji, shape, strict=True)):
                raise HTTPException(422, {"code": "PL-SCHEMA", "message": f"point {list(kji)} is outside the image"})
            changed = engine.point(kji, positive)  # type: ignore[arg-type]
        elif kind == "bbox":
            changed = engine.bbox(check_box(body.get("box"), shape, slice_axis=True), positive)
        elif kind in ("scribble", "lasso"):
            box = check_box(body.get("box"), shape, slice_axis=True)
            crop = unpack(str(body.get("bits", "")), tuple(b - a for a, b in box)).astype(np.uint8)
            if not crop.any():
                raise HTTPException(422, {"code": "PL-SCHEMA", "message": f"the {kind} is empty"})
            changed = (engine.scribble if kind == "scribble" else engine.lasso)(crop, box, positive)
        else:
            raise HTTPException(422, {"code": "PL-SCHEMA", "message": "kind must be point, bbox, scribble or lasso"})
        live.interactions += 1
        ms = round(1000.0 * (time.perf_counter() - t0), 1)
        if changed is None:
            return {"box": None, "bits": "", "ms": ms}
        return {"box": changed, "bits": pack(engine.target[crop_slices(changed)]), "ms": ms}


@app.post("/sessions/{job_id}/close", status_code=204)
def session_close(job_id: str, request: Request) -> None:
    try:
        live = _live(job_id, request)
    except HTTPException as exc:
        if exc.status_code == 410:
            return  # 已經結束：關兩次不算錯
        raise
    live.closed.set()
