"""Agent 專用通道的工作台：外部 agent（經 MCP）開了一次執行之後，在伺服器上看圖、用 nnInteractive 圈結構。

不靠瀏覽器：
* 每次執行一個**背景 session**（`slot` ＝ 執行 id；不換掉這個人自己開的那一個）。
* `view`／`overview`：伺服器畫圖（`picture.py`、`aim.py`）。軸向、冠狀、矢狀都可以，也可以放大到某一點附近。
  切片號碼 ＝ 檢視器角落顯示的號碼（那個方向的體素索引＋1）。
* **先瞄準再執行**：`aim_at` 把落點（任一方向的切片＋刻度座標，點或框）換成體素，回三個方向通過那一點的圖與檢查
  （`aim.facts`）；明顯錯的（身體外、落在不該重疊的結構裡）不給瞄準編號。`prompt` 只收瞄準編號：瞄準之後結構
  變了就要重瞄。執行 → 後端自己開 nnInteractive session（結構的 MaskGrid）、需要時先以結構目前的輪廓起始、
  送提示 → 改到的區塊用 `apply_edit` 寫進結構（版本、agent 標記由呼叫的路由補）。
* **退回**（`undo`）：每個提示寫入前留下被改到那一塊的原內容；退回 ＝ 寫回去（新的一版）。之後有人改過就不退。
  原內容只在記憶體：後端重啟後退不回去（照說）。
* 每次看圖、瞄準、每個提示與退回記一步（面板「過去的執行」看得到、可以「跟著看」）。
* 執行結束（`close`）：關 nnInteractive session、放掉背景 session。
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from . import aim, picture
from .aim import BenchError, Ijk

PLUGIN_ID = "nninteractive"
READY_TIMEOUT_S = 180.0
VIEW_SIDE = 768
OVERVIEW_TILE = 260


@dataclass
class Live:
    """一個 nnInteractive session（綁影像；換結構時重新起始）。"""

    job_id: str
    series_id: str
    structure_id: str | None = None
    revision: str | None = None
    """上次起始／寫回後結構的 content_hash；結構被別人改過 → 先重新起始。"""


@dataclass
class Aim:
    """驗過的落點（還沒執行）。每個結構只留最新的一個。"""

    aim_id: str
    structure_id: str
    shape: aim.Prompt
    content_hash: str
    """瞄準時結構的內容；執行時不一樣了就要重瞄。"""


@dataclass
class Undo:
    """一個提示寫入前，被改到那一塊的原內容。"""

    lo: Ijk
    hi: Ijk
    before: np.ndarray
    """`(k, j, i)` uint8"""
    after_hash: str


@dataclass
class Bench:
    run_id: str
    user: str
    role: str
    live: Live | None = None
    shots: dict[str, list[aim.Shot]] = field(default_factory=dict)
    """結構 id → 執行過的提示（依序；退回了的標 undone）。"""
    undos: dict[tuple[str, int], Undo] = field(default_factory=dict)
    aims: dict[str, Aim] = field(default_factory=dict)
    expect: dict[str, tuple[int, int]] = field(default_factory=dict)
    """結構 id → 瞄準時說的預期軸向切片範圍。"""
    prompts: dict[str, int] = field(default_factory=dict)
    client_seq: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_benches: dict[str, Bench] = {}


def bench(run_id: str) -> Bench | None:
    return _benches.get(run_id)


async def session_for(app: Any, run: Any, *, user: str, role: str) -> tuple[Bench, Any]:
    """這次執行的工作台與背景 session（沒有就開；閒置被收掉了就重開）。"""
    from ..state import build_session
    from ..tiers import ClientCapability

    if not run.case_id:
        raise BenchError("NO_CASE", "這次執行沒有對應的病例", status=409)
    b = _benches.get(run.run_id)
    if b is None:
        b = _benches[run.run_id] = Bench(run_id=run.run_id, user=user, role=role)
        await _restore(app, b)
    session = app.store.slot_session(user, run.run_id)
    if session is None:
        case = await app.case_async(run.case_id)
        session = build_session(case=case, capability=ClientCapability.from_wire(None), user=user)
        session.slot = run.run_id
        app.store.put(session)
    return b, session


async def _restore(app: Any, b: Bench) -> None:
    """後端重啟後重開工作台：從步驟紀錄找回每個結構用掉的提示（預算）、畫在圖上的點、退回過的、預期範圍。
    退回要的原內容不在紀錄裡（只在記憶體）。"""
    steps = await (await app.agent_store_async()).steps(b.run_id)
    for step in steps:
        p = step.payload or {}
        sid = p.get("structure_id")
        if not sid:
            continue
        if step.kind == "aim" and p.get("expect_slices"):
            lo, hi = (int(v) for v in p["expect_slices"])
            b.expect[sid] = (lo, hi)
            continue
        if step.kind != "act":
            continue
        if p.get("action") == "undo":
            gone = {int(n) for n in p.get("undone") or []}
            for shot in b.shots.get(sid, []):
                if shot.n in gone:
                    shot.undone = True
            continue
        if p.get("action") != "op":
            b.prompts[sid] = b.prompts.get(sid, 0) + 1
        lo, hi = p.get("lo"), p.get("hi")
        if not lo or not hi:
            continue
        b.shots.setdefault(sid, []).append(
            aim.Shot(
                n=int(p.get("n") or len(b.shots.get(sid, [])) + 1),
                kind=str(p.get("action") or "include"),
                lo=(int(lo[0]), int(lo[1]), int(lo[2])),
                hi=(int(hi[0]), int(hi[1]), int(hi[2])),
                changed=bool(p.get("changed", True)),
                positive=p.get("positive", True) is not False,
                path=tuple((int(v[0]), int(v[1]), int(v[2])) for v in p.get("path") or []),
            )
        )


def _primary_image(session: Any, frame_of_reference_uid: str | None = None) -> Any:
    ds = session.dataset
    if frame_of_reference_uid is None:
        return ds.primary
    return ds.image_series_for(frame_of_reference_uid)


def _volume(session: Any, series: Any) -> np.ndarray:
    from ..api.deps import image_volume

    vol, _ = image_volume(session, series.series_id, None)
    return np.asarray(vol)


def _window(name: str | None, series: Any) -> tuple[float, float]:
    if not name or name == "default":
        return tuple(series.default_window)  # type: ignore[return-value]
    if name not in picture.WINDOWS:
        raise BenchError("BAD_WINDOW", f"window 要是 {', '.join(['default', *picture.WINDOWS])}")
    return picture.WINDOWS[name]


def _target(session: Any, structure_id: str) -> Any:
    st = session.structure(structure_id)
    if st.temporal_group_id:
        raise BenchError("TEMPORAL", "nnInteractive 還不支援 4D 的結構")
    return st


def render_view(
    session: Any,
    b: Bench,
    *,
    slice_no: int,
    plane: str = "axial",
    structure_id: str | None = None,
    window: str | None = None,
    center: tuple[float, float] | None = None,
    fov_mm: float | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """一片（任一方向）＋刻度＋輪廓＋先前的提示 → (PNG, 說明)。給了 `center`＋`fov_mm` 就放大到那附近。"""
    target = session.structure(structure_id) if structure_id else None
    series = _primary_image(session, target.frame_of_reference_uid if target else None)
    grid = series.grid
    fr = aim.frame(grid, plane)
    idx = aim.check_slice(fr, slice_no)
    if center is not None:
        for value in center:
            if not 0 <= float(value) <= 1000:
                raise BenchError("BAD_PROMPT", "座標要在 0–1000（圖上的刻度）")
    xr, yr = aim.zoom(fr, center, fov_mm)
    vol = _volume(session, series)
    win = _window(window, series)
    img, drawn = aim.render_plane(
        vol,
        fr,
        idx,
        window=win,
        structures=aim.structures_on(session, grid.frame_of_reference_uid),
        target_id=structure_id,
        marks=aim.marks_on(fr, idx, b.shots.get(structure_id or "", [])),
        x_range=xr,
        y_range=yr,
        side=VIEW_SIDE,
    )
    shown_h = (xr[1] - xr[0]) / 1000.0 * fr.n_h * fr.mm_h
    shown_v = (yr[1] - yr[0]) / 1000.0 * fr.n_v * fr.mm_v
    meta: dict[str, Any] = {
        "plane": plane,
        "slice": int(slice_no),
        "slices": fr.n_s,
        "window": list(win),
        "outlined": drawn,
        "ruler_x": [round(xr[0], 1), round(xr[1], 1)],
        "ruler_y": [round(yr[0], 1), round(yr[1], 1)],
        "shown_mm": [round(shown_h, 1), round(shown_v, 1)],
    }
    if target is not None:
        meta["structure"] = {
            "structure_id": target.structure_id,
            "name": target.name,
            "volume_cc": round(float(target.volume_cc(grid)), 2),
            "on_this_slice": aim.mask_plane(target, fr, idx) is not None,
        }
    return picture.png(img), meta


def render_overview(
    session: Any, *, every: int = 5, cols: int = 5, window: str | None = None
) -> tuple[bytes, dict[str, Any]]:
    """每隔 `every` 片取一張軸向切片排成一張，標上切片號碼。"""
    series = _primary_image(session)
    grid = series.grid
    nk = int(grid.size[2])
    every = max(1, int(every))
    vol = _volume(session, series)
    center, width = _window(window, series)
    rows, cols_px = vol.shape[1], vol.shape[2]
    th, tw = picture.display_size(rows, cols_px, float(grid.spacing[1]), float(grid.spacing[0]), OVERVIEW_TILE)
    picks = list(range(every - 1 if nk >= every else 0, nk, every))
    tiles = [
        (picture.gray_rgb(picture.resized(picture.windowed(vol[k], center, width), th, tw)), str(k + 1)) for k in picks
    ]
    img = picture.mosaic(tiles, max(1, int(cols)), tile_width=OVERVIEW_TILE)
    return picture.png(img), {"slices": nk, "shown": [k + 1 for k in picks]}


# ── nnInteractive ─────────────────────────────────────────────────────────────


def _grid_wire(grid: Any) -> dict[str, Any]:
    return {
        "size": [int(v) for v in grid.size],
        "spacing": [float(v) for v in grid.spacing],
        "origin": [float(v) for v in grid.origin],
        "direction": [float(v) for v in grid.direction],
    }


async def _call(pm: Any, rec: Any, b: Bench, method: str, path: str, body: Any = None) -> tuple[int, Any]:
    raw = b"" if body is None else json.dumps(body).encode()
    r = await pm.proxy(
        rec,
        method=method,
        path=path,
        query="",
        body=raw,
        content_type="application/json" if body is not None else None,
        actor=b.user,
        role=b.role,
    )
    try:
        data = r.json()
    except ValueError:
        data = None
    return r.status_code, data


def _plugin_error(status: int, data: Any) -> BenchError:
    detail = data.get("detail") if isinstance(data, dict) else None
    detail = detail if isinstance(detail, dict) else (data if isinstance(data, dict) else {})
    return BenchError(
        str(detail.get("code") or "PL-ERROR"), str(detail.get("message") or f"nnInteractive 回 {status}"), status=502
    )


async def _ensure_live(app: Any, session: Any, b: Bench, series: Any, mask_grid: Any) -> tuple[Any, Any, Live]:
    from ..plugins import PluginError

    pm = await app.plugins_async()
    try:
        rec = await pm.get_active(PLUGIN_ID)
    except PluginError as exc:
        raise BenchError("NO_NNINTERACTIVE", "伺服器沒有可用的 nnInteractive plugin", status=409) from exc
    if b.live is None:
        # 後端重啟過：這次執行之前開的 session 若還在 plugin 那邊就接著用（不另開一個佔名額）
        known = await _known_live(app, b.run_id)
        if known is not None and known.series_id == series.series_id:
            b.live = known
    if b.live is not None and b.live.series_id == series.series_id:
        status, data = await _call(pm, rec, b, "GET", f"sessions/{b.live.job_id}")
        if status == 200 and isinstance(data, dict) and data.get("status") == "ready":
            return pm, rec, b.live
        b.live = None  # 被 plugin 收掉了（閒置太久）→ 重開
    try:
        job = await pm.start_run(
            rec,
            session=session,
            principal_name=b.user,
            params={"mask_grid": _grid_wire(mask_grid.grid)},
            image_series_id=series.series_id,
            structure_ids=[],
            actor_role=b.role,
        )
    except PluginError as exc:
        raise BenchError(exc.code, str(exc), status=502) from exc
    deadline = time.monotonic() + READY_TIMEOUT_S
    queue = await app.job_queue_async()
    while True:
        await asyncio.sleep(0.4)
        record = await queue.get(job.job_id)
        if record is not None and record.status in ("failed", "done", "cancelled"):
            # 例：plugin 同時能開的 session 滿了（429）→ job 直接失敗，不用等到逾時
            raise BenchError("PL-DOWN", f"nnInteractive 沒有開起來：{record.error or record.status}", status=503)
        status, data = await _call(pm, rec, b, "GET", f"sessions/{job.job_id}")
        if status == 200 and isinstance(data, dict):
            if data.get("status") == "ready":
                break
            if data.get("status") == "failed":
                raise BenchError("PL-DOWN", str(data.get("error") or "nnInteractive 沒有開起來"), status=502)
        elif status != 410:  # 410：plugin 還沒收到這個 job
            raise _plugin_error(status, data)
        if time.monotonic() > deadline:
            raise BenchError("PL-TIMEOUT", "等太久了：nnInteractive 的模型沒有載入", status=504)
    b.live = Live(job_id=job.job_id, series_id=series.series_id)
    await _remember_live(app, b.run_id, b.live)
    return pm, rec, b.live


async def _remember_live(app: Any, run_id: str, live: Live) -> None:
    def keep(run: Any) -> None:
        run.stats = {**(run.stats or {}), "nni": {"job_id": live.job_id, "series_id": live.series_id}}

    await (await app.agent_store_async()).change_run(run_id, keep)


async def _known_live(app: Any, run_id: str) -> Live | None:
    try:
        run = await (await app.agent_store_async()).get_run(run_id)
    except KeyError:
        return None
    nni = (run.stats or {}).get("nni") or {}
    if not nni.get("job_id"):
        return None
    return Live(job_id=str(nni["job_id"]), series_id=str(nni.get("series_id") or ""))


def _pack(mask: np.ndarray) -> str:
    return base64.b64encode(np.packbits(mask.astype(np.uint8).ravel(), bitorder="little").tobytes()).decode()


def _unpack(bits: str, shape: tuple[int, ...]) -> np.ndarray:
    n = int(np.prod(shape))
    flat = np.unpackbits(np.frombuffer(base64.b64decode(bits), dtype=np.uint8), bitorder="little")[:n]
    return flat.reshape(shape).astype(np.uint8)


def _seed_of(dense: np.ndarray) -> dict[str, Any]:
    nz = np.argwhere(dense)
    if nz.size == 0:
        return {"box": None, "bits": ""}
    lo = nz.min(axis=0)
    hi = nz.max(axis=0) + 1
    crop = dense[lo[0] : hi[0], lo[1] : hi[1], lo[2] : hi[2]]
    return {"box": [[int(a), int(c)] for a, c in zip(lo, hi, strict=True)], "bits": _pack(crop)}


def _view_reference(session: Any, grid: Any, plane: str, ijk: Ijk) -> Any:
    """提示所在的那一片（版本的 provenance）。"""
    from rtgaia_geom.provenance import ViewReference

    fr = aim.frame(grid, plane)
    d = np.asarray(grid.direction, dtype=np.float64).reshape(3, 3)
    normal = d[:, fr.s] / max(float(np.linalg.norm(d[:, fr.s])), 1e-9)
    up = -d[:, fr.v] / max(float(np.linalg.norm(d[:, fr.v])), 1e-9)
    if fr.flip_v:
        up = -up
    center = grid.index_to_world([float(v) for v in ijk])
    return ViewReference(
        frame_of_reference_uid=grid.frame_of_reference_uid,
        display_grid_id=session.display_grid.display_grid_id,
        plane_origin=tuple(float(v) for v in np.asarray(center).reshape(-1)[:3]),  # type: ignore[arg-type]
        view_plane_normal=tuple(float(v) for v in normal),  # type: ignore[arg-type]
        view_up=tuple(float(v) for v in up),  # type: ignore[arg-type]
        slab_thickness_mm=0.0,
    )


def _plane_of_box(lo: Ijk, hi: Ijk) -> str:
    """框在哪個方向的切片上（厚度 1 的那個軸）；點 → axial。"""
    for plane in ("axial", "coronal", "sagittal"):
        s = {"axial": 2, "coronal": 1, "sagittal": 0}[plane]
        if hi[s] - lo[s] == 1:
            return plane
    return "axial"


def aim_at(
    session: Any,
    b: Bench,
    *,
    structure_id: str,
    plane: str,
    slice_no: int,
    x: float,
    y: float,
    x2: float | None = None,
    y2: float | None = None,
    points: list[tuple[float, float]] | None = None,
    shape: str | None = None,
    positive: bool = True,
    expect_slices: tuple[int, int] | None = None,
    fov_mm: float | None = None,
    window: str | None = None,
) -> tuple[bytes, dict[str, Any]]:
    """瞄準：落點 → 三個方向通過它的圖＋檢查。沒被擋下 → 記成這個結構的瞄準（換掉先前的），回 `aim_id`。

    形狀：點（x, y）；框（x, y 到 x2, y2）；套索、塗抹（`shape`＋`points`，同一片上的刻度座標）。都可以加入或排除。
    """
    st = _target(session, structure_id)
    series = _primary_image(session, st.frame_of_reference_uid)
    grid = series.grid
    fr = aim.frame(grid, plane)
    if (x2 is None) != (y2 is None):
        raise BenchError("BAD_PROMPT", "框要有 x2、y2（另一個角）")
    if shape in ("lasso", "scribble"):
        if not points:
            raise BenchError("BAD_PROMPT", f"{shape} 要有 points（同一片上的刻度座標 [[x, y], …]）")
        pts = [aim.from_ruler(fr, slice_no, px, py) for px, py in points]
        kind = shape
    elif shape not in (None, "point", "box"):
        raise BenchError("BAD_PROMPT", "shape 要是 point、box、lasso 或 scribble")
    elif x2 is not None and y2 is not None:
        pts = [aim.from_ruler(fr, slice_no, x, y), aim.from_ruler(fr, slice_no, x2, y2)]
        kind = "box"
    else:
        pts = [aim.from_ruler(fr, slice_no, x, y)]
        kind = "point"
    p = aim.shape_of(grid, kind, pts, positive=positive, axis=fr.s)
    if expect_slices is not None:
        a, c = sorted(int(v) for v in expect_slices)
        nk = int(grid.size[2])
        if not (1 <= a <= nk and 1 <= c <= nk):
            raise BenchError("BAD_EXPECT", f"expect_slices 要是 1 到 {nk} 之間的軸向切片號碼")
        b.expect[structure_id] = (a, c)
    vol = _volume(session, series)
    others = aim.structures_on(session, grid.frame_of_reference_uid)
    f = aim.check_prompt(vol, grid, st, others, p)
    shots = list(b.shots.get(structure_id, []))
    n = len(shots) + 1
    image, meta = aim.triptych(
        vol,
        grid,
        p.center,
        window=_window(window, series),
        structures=others,
        target_id=structure_id,
        shots=[*shots, aim.shot_of(0, p)],
        fov_mm=fov_mm or aim.FOV_MM,
    )
    aim_id = None
    if not f["blocks"]:
        aim_id = uuid.uuid4().hex[:8]
        b.aims[structure_id] = Aim(aim_id=aim_id, structure_id=structure_id, shape=p, content_hash=st.content_hash)
    else:
        b.aims.pop(structure_id, None)
    return image, {
        "aim_id": aim_id,
        "step": n,
        "structure": {"structure_id": structure_id, "name": st.name, "volume_cc": round(float(st.volume_cc(grid)), 2)},
        "kind": kind,
        "positive": positive,
        "world": [round(float(v), 2) for v in np.asarray(grid.index_to_world(list(p.center))).reshape(-1)[:3]],
        "expect_slices": list(b.expect[structure_id]) if structure_id in b.expect else None,
        **f,
        **meta,
    }


def _region(st: Any, lo: Ijk, hi: Ijk) -> np.ndarray:
    """結構在 [lo, hi) 那一塊的內容（`(k, j, i)` uint8）。"""
    out = np.zeros((hi[2] - lo[2], hi[1] - lo[1], hi[0] - lo[0]), dtype=np.uint8)
    o, sz = st.offset_ijk, st.size_ijk
    a = [max(lo[n], o[n]) for n in range(3)]
    e = [min(hi[n], o[n] + sz[n]) for n in range(3)]
    if all(a[n] < e[n] for n in range(3)):
        out[a[2] - lo[2] : e[2] - lo[2], a[1] - lo[1] : e[1] - lo[1], a[0] - lo[0] : e[0] - lo[0]] = np.asarray(
            st.block
        )[a[2] - o[2] : e[2] - o[2], a[1] - o[1] : e[1] - o[1], a[0] - o[0] : e[0] - o[0]]
    return out


def _write(session: Any, b: Bench, st: Any, lo: Ijk, hi: Ijk, data: np.ndarray, plane: str, at: Ijk) -> Any:
    """把一塊寫進結構（一版；client 序號接著 session 記的往下 —— 工作台重開過、session 還在時不會被當成亂序）。"""
    mg = session.mask_grid_for(st.frame_of_reference_uid)
    grid = _primary_image(session, st.frame_of_reference_uid).grid
    client_id = f"agent:{b.run_id}"
    done = [v for (_key, cid), v in session.last_client_seq.items() if cid == client_id]
    b.client_seq = max([b.client_seq, *done]) + 1
    return session.apply_edit(
        structure_id=st.structure_id,
        frame_index=None,
        mask_grid_id=mg.mask_grid_id,
        base_content_hash=st.content_hash,
        offset_ijk=lo,
        size_ijk=(hi[0] - lo[0], hi[1] - lo[1], hi[2] - lo[2]),
        data=data,
        view_reference=_view_reference(session, grid, plane, at),
        client_seq=b.client_seq,
        client_id=client_id,
        user=b.user,
    )


async def prompt(
    app: Any,
    session: Any,
    b: Bench,
    *,
    aim_id: str,
    max_steps: int | None = None,
) -> dict[str, Any]:
    """執行瞄準過的提示 → nnInteractive → 寫進結構。回 `{structure, before_cc, after_cc, changed, shot, center}`。"""
    a = next((x for x in b.aims.values() if x.aim_id == aim_id), None)
    if a is None:
        raise BenchError(
            "NO_AIM", "沒有這個瞄準（用過了、被新的瞄準換掉、或被擋下）：先 aim，看過三個方向再執行", status=409
        )
    structure_id = a.structure_id
    st = _target(session, structure_id)
    if st.content_hash != a.content_hash:
        b.aims.pop(structure_id, None)
        raise BenchError("AIM_STALE", "瞄準之後結構變了（下過提示、退回過或有人改過）：重新瞄準", status=409)
    if max_steps is not None and b.prompts.get(structure_id, 0) >= max_steps:
        raise BenchError("BUDGET", f"這個結構的提示已經用完 {max_steps} 次（管理頁的預算）", status=409)
    series = _primary_image(session, st.frame_of_reference_uid)
    grid = series.grid
    mg = session.mask_grid_for(st.frame_of_reference_uid)
    async with b.lock:
        pm, rec, live = await _ensure_live(app, session, b, series, mg)
        st = session.structure(structure_id)
        before = float(st.volume_cc(grid))
        if live.structure_id != structure_id or live.revision != st.content_hash:
            status, data = await _call(pm, rec, b, "POST", f"sessions/{live.job_id}/seed", _seed_of(st.dense(grid)))
            if status != 200:
                raise _plugin_error(status, data)
            live.structure_id, live.revision = structure_id, st.content_hash
        p = a.shape
        box = [[p.lo[2], p.hi[2]], [p.lo[1], p.hi[1]], [p.lo[0], p.hi[0]]]
        if p.kind == "point":
            body: dict[str, Any] = {"kind": "point", "point": [p.lo[2], p.lo[1], p.lo[0]], "positive": p.positive}
        elif p.kind == "box":
            body = {"kind": "bbox", "box": box, "positive": p.positive}
        else:
            assert p.crop is not None
            body = {"kind": p.kind, "box": box, "bits": _pack(p.crop), "positive": p.positive}
        status, data = await _call(pm, rec, b, "POST", f"sessions/{live.job_id}/interact", body)
        if status != 200 or not isinstance(data, dict):
            raise _plugin_error(status, data)
        shots = b.shots.setdefault(structure_id, [])
        changed = data.get("box") is not None
        shot = aim.shot_of(len(shots) + 1, p, changed=changed)
        shots.append(shot)
        b.prompts[structure_id] = b.prompts.get(structure_id, 0) + 1
        b.aims.pop(structure_id, None)
        if changed:
            (k0, k1), (j0, j1), (i0, i1) = data["box"]
            lo, hi = (i0, j0, k0), (i1, j1, k1)
            block = _unpack(str(data.get("bits") or ""), (k1 - k0, j1 - j0, i1 - i0))
            old = _region(st, lo, hi)
            st = _write(session, b, st, lo, hi, block, _plane_of_box(p.lo, p.hi), p.center)
            b.undos[(structure_id, shot.n)] = Undo(lo=lo, hi=hi, before=old, after_hash=st.content_hash)
            live.revision = st.content_hash
    return {
        "structure": st,
        "before_cc": before,
        "after_cc": float(st.volume_cc(grid)),
        "changed": changed,
        "shot": shot,
        "center": p.center,
    }


async def undo(session: Any, b: Bench, *, structure_id: str, to_step: int | None = None) -> dict[str, Any]:
    """退回最後一個提示（`to_step` 給了 → 退回到第 to_step 步之後的樣子；0 ＝ 全部退掉）。

    每一步寫回它寫入前的原內容（一版一版倒著寫；最後跟那一步之前一模一樣）。那之後結構被別的東西改過 → 不退。
    """
    st = _target(session, structure_id)
    live_shots = [s for s in b.shots.get(structure_id, []) if not s.undone]
    if to_step is None:
        targets = live_shots[-1:]
    else:
        if int(to_step) < 0:
            raise BenchError("BAD_STEP", "to_step 要是 0 或以上的步數")
        targets = [s for s in live_shots if s.n > int(to_step)]
    if not targets:
        raise BenchError("NOTHING_TO_UNDO", "沒有可以退回的提示", status=409)
    grid = _primary_image(session, st.frame_of_reference_uid).grid
    async with b.lock:
        st = session.structure(structure_id)
        before = float(st.volume_cc(grid))
        changed = [s for s in targets if s.changed]
        if any((structure_id, s.n) not in b.undos for s in changed):
            raise BenchError(
                "UNDO_LOST",
                "後端重啟過，這幾步寫入前的內容沒有留下：退不回去（人可以用版本歷史）",
                status=409,
            )
        if changed and st.content_hash != b.undos[(structure_id, changed[-1].n)].after_hash:
            raise BenchError(
                "EDITED_SINCE",
                f"{st.name} 在第 {changed[-1].n} 步之後被改過（人或別的工具）：不退，重新看過再決定",
                status=409,
            )
        for s in reversed(changed):
            u = b.undos.pop((structure_id, s.n))
            st = _write(session, b, st, u.lo, u.hi, u.before, _plane_of_box(s.lo, s.hi), s.lo)
        for s in targets:
            s.undone = True
        b.aims.pop(structure_id, None)
    return {
        "structure": st,
        "before_cc": before,
        "after_cc": float(st.volume_cc(grid)),
        "undone": [s.n for s in targets],
        "changed": bool(changed),
    }


AGENT_OPS: tuple[str, ...] = (
    "body",
    "boolean",
    "margin",
    "open",
    "close",
    "fill_holes",
    "remove_islands",
    "smooth",
)
"""Agent 可以直接用的結構運算（不必下提示）：外輪廓用 `body`；推得的結構用 `boolean`（從別的結構合起來）與 `margin`
（外擴／內縮）；其餘是收尾。"""


async def operate(
    session: Any, b: Bench, *, structure_id: str, op: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    """結構運算（例：外輪廓）→ 改到的那一塊寫進結構，跟提示一樣算一步、可以退回；不算提示的預算。"""
    from .. import ops

    if op not in AGENT_OPS:
        raise BenchError("BAD_OP", "op 要是 body、boolean、margin、open、close、fill_holes、remove_islands 或 smooth")
    st = _target(session, structure_id)
    series = _primary_image(session, st.frame_of_reference_uid)
    grid = series.grid
    vol = _volume(session, series)
    ctx = ops.OpContext(other_mask=lambda sid: session.structure(sid).dense(grid), image=lambda: vol)
    async with b.lock:
        st = session.structure(structure_id)
        old = np.asarray(st.dense(grid), dtype=np.uint8)
        try:
            new = await asyncio.to_thread(ops.run_op, ops.get_op(op), old, grid, dict(params or {}), ctx)
        except (KeyError, ValueError) as exc:
            raise BenchError("BAD_OP", str(exc)) from exc
        return _put(session, b, st, grid, old, new)


async def put_mask(session: Any, b: Bench, *, structure_id: str, mask: np.ndarray) -> dict[str, Any]:
    """整個 mask 換成 `mask`（例：自動圈選模型的結果）→ 跟結構運算一樣算一步、可以退回、不算提示的預算。"""
    st = _target(session, structure_id)
    grid = _primary_image(session, st.frame_of_reference_uid).grid
    async with b.lock:
        st = session.structure(structure_id)
        return _put(session, b, st, grid, np.asarray(st.dense(grid), dtype=np.uint8), mask)


def _put(session: Any, b: Bench, st: Any, grid: Any, old: np.ndarray, new: np.ndarray) -> dict[str, Any]:
    """改到的那一塊寫進結構＋存原內容（`Undo`）＋記一步（`Shot` kind op）。呼叫端持有 `b.lock`。"""
    structure_id = st.structure_id
    before = float(st.volume_cc(grid))
    new = (np.asarray(new) > 0).astype(np.uint8)
    diff = np.argwhere(old != new)
    shots = b.shots.setdefault(structure_id, [])
    n = len(shots) + 1
    if diff.size == 0:
        shot = aim.Shot(n=n, kind="op", lo=(0, 0, 0), hi=(1, 1, 1), changed=False)
    else:
        (k0, j0, i0), (k1, j1, i1) = diff.min(axis=0), diff.max(axis=0) + 1
        lo, hi = (int(i0), int(j0), int(k0)), (int(i1), int(j1), int(k1))
        shot = aim.Shot(n=n, kind="op", lo=lo, hi=hi)
        at = aim.center_of(st) or ((i0 + i1) // 2, (j0 + j1) // 2, (k0 + k1) // 2)
        st = _write(session, b, st, lo, hi, new[k0:k1, j0:j1, i0:i1], "axial", at)
        b.undos[(structure_id, n)] = Undo(lo=lo, hi=hi, before=old[k0:k1, j0:j1, i0:i1], after_hash=st.content_hash)
    shots.append(shot)
    b.aims.pop(structure_id, None)
    return {"structure": st, "before_cc": before, "after_cc": float(st.volume_cc(grid)), "shot": shot}


def summary_now(session: Any, b: Bench, *, structure_id: str) -> dict[str, Any]:
    """結構現在的 3D 摘要與警告（不畫圖）。"""
    st = _target(session, structure_id)
    series = _primary_image(session, st.frame_of_reference_uid)
    grid = series.grid
    others = aim.structures_on(session, grid.frame_of_reference_uid)
    neighbours = [o for o in others if o.structure_set_id == st.structure_set_id]
    return aim.summary(_volume(session, series), grid, st, neighbours, expect_slices=b.expect.get(structure_id))


def warnings_now(session: Any, b: Bench, *, structure_id: str) -> list[dict[str, str]]:
    """結構現在的 3D 警告（不畫圖）。"""
    return list(summary_now(session, b, structure_id=structure_id)["warnings"])


def look(
    session: Any,
    b: Bench,
    *,
    structure_id: str,
    center: Ijk | None = None,
    fov_mm: float | None = None,
    window: str | None = None,
) -> tuple[bytes | None, dict[str, Any]]:
    """結構現在的樣子：三個方向通過 `center`（沒給 → 結構的中心）的圖＋3D 摘要與警告。結構是空的 → 沒有圖。"""
    st = _target(session, structure_id)
    series = _primary_image(session, st.frame_of_reference_uid)
    grid = series.grid
    vol = _volume(session, series)
    others = aim.structures_on(session, grid.frame_of_reference_uid)
    neighbours = [o for o in others if o.structure_set_id == st.structure_set_id]
    info = aim.summary(vol, grid, st, neighbours, expect_slices=b.expect.get(structure_id))
    info["structure"] = {"structure_id": structure_id, "name": st.name}
    at = center or aim.center_of(st)
    if at is None:
        return None, info
    image, meta = aim.triptych(
        vol,
        grid,
        at,
        window=_window(window, series),
        structures=others,
        target_id=structure_id,
        shots=b.shots.get(structure_id, []),
        fov_mm=fov_mm or aim.FOV_MM,
    )
    return image, {**info, **meta}


async def close(app: Any, run_id: str) -> None:
    """執行結束：關 nnInteractive session（放掉顯存）、放掉背景 session。

    後端重啟過（工作台不在記憶體）也照執行紀錄關。
    """
    b = _benches.pop(run_id, None)
    if b is None:
        live = await _known_live(app, run_id)
        if live is None:
            return
        try:
            run = await (await app.agent_store_async()).get_run(run_id)
        except KeyError:
            return
        b = Bench(run_id=run_id, user=run.owner, role="contourer", live=live)
    if b.live is not None:
        try:
            pm = await app.plugins_async()
            rec = await pm.get_active(PLUGIN_ID)
            await _call(pm, rec, b, "POST", f"sessions/{b.live.job_id}/close")
        except Exception:  # noqa: BLE001 - plugin 不在了也要收得掉
            pass
    session = app.store.slot_session(b.user, run_id)
    if session is not None:
        # 病例留著（人可能正開著；有 DB 時沒人看的病例由閒置回收處理）
        app.store.release_session(session.session_id, allow_evict=False)
