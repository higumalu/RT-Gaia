"""床板與固定裝置的模型庫（`support_devices`）：清單、新增與刪除（管理者）、放進病例的 CT。

* `GET    /support-devices`                         ：內建（示範）＋ 管理者新增的，含估算的 WET
* `POST   /support-devices`                         ：新增（admin）
* `DELETE /support-devices/{id}`                    ：刪（admin；內建的不能刪）
* `GET    /studies/{id}/support-devices/suggest`    ：這組 CT 的床板上表面與左右中心的建議（身體的背）
* `POST   /studies/{id}/support-devices/insert`     ：放進 CT → 每一層一個結構（SUPPORT、材料覆寫）；
  選配「移除掃到的床」

放進去的結構帶著當時的材料與密度：之後改模型庫不會改到已經放好的結構，舊的劑量結果說得出用了什麼。
"""

from __future__ import annotations

import asyncio
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request

from .. import support_devices as sd
from ..i18n import localized_route_class, translate
from ..limits import run_cpu
from .deps import API, AppState, actor, push_case, session_for_study, state

router = APIRouter(route_class=localized_route_class())
_lock = asyncio.Lock()


async def _items(app: AppState) -> list[dict[str, Any]]:
    doc = await (await app.settings_store_async()).get(sd.SETTINGS_KEY)
    return list((doc or {}).get("items") or [])


def _reject(code: str, problems: list[str], status: int = 422) -> HTTPException:
    msgs = [translate(p) for p in problems]
    return HTTPException(status_code=status, detail={"code": code, "message": "；".join(msgs), "problems": msgs})


async def _all(app: AppState) -> list[dict[str, Any]]:
    return [*sd.builtin_devices(), *await _items(app)]


@router.get(API + "/support-devices")
async def list_devices(app: AppState = Depends(state)) -> Any:
    return [sd.summary(d) for d in await _all(app)]


@router.post(API + "/support-devices", status_code=201)
async def create_device(body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    draft, problems = sd.check_device(body)
    if draft is None:
        raise _reject("BAD_DEVICE", problems)
    user = actor(request)
    async with _lock:
        items = await _items(app)
        rec = sd.new_record(draft, user=user)
        items.append(rec)
        await (await app.settings_store_async()).put(sd.SETTINGS_KEY, {"items": items}, updated_by=user)
    request.state.audit_detail = {"support_device": {"action": "create", "device_id": rec["device_id"],
                                                     "name": rec["name"]}}  # fmt: skip
    return sd.summary(rec)


@router.delete(API + "/support-devices/{device_id}")
async def delete_device(device_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    if any(d["device_id"] == device_id for d in sd.builtin_devices()):
        raise _reject("BUILTIN", ["內建的裝置不能刪"])
    user = actor(request)
    async with _lock:
        items = await _items(app)
        keep = [d for d in items if d["device_id"] != device_id]
        if len(keep) == len(items):
            raise HTTPException(status_code=404, detail={"code": "NO_DEVICE", "device_id": device_id})
        await (await app.settings_store_async()).put(sd.SETTINGS_KEY, {"items": keep}, updated_by=user)
    request.state.audit_detail = {"support_device": {"action": "delete", "device_id": device_id}}
    return {"deleted": device_id}


def _ct_and_position(session: Any, series_id: str | None, position: str | None) -> tuple[Any, str]:
    from .routes_plan import plan_beams_cached

    cts = [s for s in session.dataset.image_series if str(s.modality).upper() == "CT" and s.temporal_group_id is None]
    ct = next((s for s in cts if s.series_id == series_id), None) if series_id else (cts[0] if cts else None)
    if ct is None:
        raise _reject("NO_CT", ["病例裡沒有這組 CT（床板要放在靜態的 CT 上）"])
    if not position:
        position = "HFS"
        for p in session.dataset.plans:
            if str(p.get("frame_of_reference_uid") or "") == ct.frame_of_reference_uid:
                try:
                    position = (plan_beams_cached(str(p["path"])).get("patient_positions") or ["HFS"])[0]
                except Exception:  # noqa: BLE001 - 讀不了計畫就用預設的仰臥
                    pass
                break
    try:
        sd.down_sign(position)
    except ValueError as exc:
        raise _reject("BAD_POSITION", [str(exc)]) from exc
    return ct, position.upper()


def _body(session: Any, ct: Any, grid: Any, hu: np.ndarray) -> tuple[np.ndarray, str]:
    """身體：有 EXTERNAL 結構就用它，不然從 HU 找。"""
    from ..planning_jobs import rasterize

    ext = next((e for e in session.structure_list()
                if str(e.get("interpreted_type") or "").upper() == "EXTERNAL"
                and e.get("frame_count") in (None, 1) and not e.get("temporal_group_id")), None)  # fmt: skip
    if ext is not None:
        return rasterize(session, ext["structure_id"], grid, ct.frame_of_reference_uid), str(ext.get("name"))
    return sd.body_mask_from_hu(hu), ""


def _hu_on(ct: Any, grid: Any) -> np.ndarray:
    from ..dose_ops import resample_onto

    hu = np.asarray(ct.image(ct.grid, 0), dtype=np.float32)
    if grid == ct.grid:
        return hu
    eye = np.eye(4)
    return np.nan_to_num(resample_onto(hu, ct.grid, eye, grid, eye), nan=-1000.0)


@router.get(API + "/studies/{study_id}/support-devices/suggest")
async def suggest(study_id: str, request: Request, series_id: str | None = None, position: str | None = None,
                  app: AppState = Depends(state)) -> Any:  # fmt: skip
    session = session_for_study(app, request, study_id)
    ct, pos = _ct_and_position(session, series_id, position)
    grid = session.mask_grid_for(ct.frame_of_reference_uid).grid

    def work() -> dict[str, Any]:
        hu = _hu_on(ct, grid)
        body, ext = _body(session, ct, grid, hu)
        return {**sd.suggest_top(grid, body, pos), "position": pos, "series_id": ct.series_id,
                "body_from": ext or "hu"}  # fmt: skip

    try:
        return await run_cpu(work)
    except ValueError as exc:
        raise _reject("NO_BODY", [str(exc)]) from exc


@router.post(API + "/studies/{study_id}/support-devices/insert", status_code=201)
async def insert(study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    """`device_id`、選配 `series_id`、`position`、`top_mm`／`center_mm`（沒給用建議值）、`z_center_mm`（有長度的板）、
    `remove_below`（預設 true）。"""
    from rtgaia_geom import Provenance
    from rtgaia_geom.hashing import payload_content_hash

    from ..state import MODULE_VERSION, StructureState, StructureVersion
    from .routes_structures import _target_work_set, announce_new_work_set

    session = session_for_study(app, request, study_id)
    user = actor(request)
    device = next((d for d in await _all(app) if d["device_id"] == body.get("device_id")), None)
    if device is None:
        raise _reject("NO_DEVICE", ["模型庫裡沒有這個裝置"], 404)
    ct, pos = _ct_and_position(session, body.get("series_id"), body.get("position"))
    for_uid = ct.frame_of_reference_uid
    grid = session.mask_grid_for(for_uid).grid
    remove = bool(body.get("remove_below", True))

    def work() -> tuple[list[tuple[dict[str, Any], np.ndarray]], dict[str, Any]]:
        hu = _hu_on(ct, grid)
        bmask, ext = _body(session, ct, grid, hu)
        place = sd.suggest_top(grid, bmask, pos) if body.get("top_mm") is None or body.get("center_mm") is None else {}
        top = float(body["top_mm"]) if body.get("top_mm") is not None else place["top_mm"]
        center = float(body["center_mm"]) if body.get("center_mm") is not None else place["center_mm"]
        zc = float(body["z_center_mm"]) if body.get("z_center_mm") is not None else None
        pieces = sd.device_masks(grid, device, pos, top, center, zc)
        if remove:
            union = np.zeros(bmask.shape, dtype=bool)
            for _p, m in pieces:
                union |= m
            air = {"name": "Couch removal", "material": None, "density": sd.AIR_DENSITY}
            pieces.append((air, sd.removal_mask(grid, pos, top, union, bmask)))
        return pieces, {"top_mm": top, "center_mm": center, "z_center_mm": zc, "body_from": ext or "hu"}

    try:
        pieces, where = await run_cpu(work)
    except ValueError as exc:
        raise _reject("CANNOT_PLACE", [str(exc)]) from exc
    sets_before = len(session.case.structure_sets)
    set_id = _target_work_set(session, request, for_uid, None)
    created, empty = [], []
    prefix = str(device["name"]).replace(" (demo)", "")[:40]
    for piece, mask in pieces:
        cut = sd.crop(mask)
        name = f"{prefix} - {piece['name']}"[:64] if piece.get("material") else str(piece["name"])
        if cut is None:
            empty.append(name)
            continue
        block, offset = cut
        size = (int(block.shape[2]), int(block.shape[1]), int(block.shape[0]))
        override = ({"property": "MATERIAL", "material": piece["material"], "value": float(piece["density"]),
                     "source": "device"} if piece.get("material")
                    else {"property": "MASS_DENSITY", "value": sd.AIR_DENSITY, "source": "device"})  # fmt: skip
        sid = session.case.unique_structure_id("couch1" if piece.get("material") else "couch_removal1", sep="_")
        st = StructureState(
            structure_id=sid, name=name, color_rgb=(150, 150, 170) if piece.get("material") else (90, 90, 90),
            frame_of_reference_uid=for_uid, offset_ijk=offset, size_ijk=size, block=block,
            content_hash=payload_content_hash(offset_ijk=offset, size_ijk=size, data=block.tobytes(), prefix="mh_"),
            provenance=Provenance(source="import", module_version=f"{MODULE_VERSION}+device"),
            status="under_review", tg263_code=None, interpreted_type="SUPPORT", density_override=override,
            default_visible=True, structure_set_id=set_id, created_by=user, updated_by=user,
        )  # fmt: skip
        note = f"device {device['device_id']} top {where['top_mm']:.1f} mm"
        st.versions[0] = StructureVersion(**{**st.versions[0].__dict__, "kind": "copy", "note": note})
        session.structures[st.key] = st
        created.append({"structure_id": sid, "name": name, "voxels": int(block.sum()), "density_override": override})
    session.case.touch()
    await announce_new_work_set(app, session, sets_before)
    for c in created:
        layer = next(x for x in session.layers() if x["contentRef"] == c["structure_id"])
        await push_case(app, session, "layer.add", layer)
    ids = [c["structure_id"] for c in created]
    detail = {"device_id": device["device_id"], **where, "structures": ids}
    request.state.audit_detail = {"support_device_insert": detail}
    return {"created": created, "empty": empty, "position": pos, **where, "device": sd.summary(device)}
