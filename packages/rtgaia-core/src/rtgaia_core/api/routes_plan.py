"""計畫與射束 —— 只讀：射束清單、治療機、等中心（換到 primary 座標）。

計畫只看不改、不算劑量、不做碰撞檢查、不宣稱照射模擬。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..i18n import localized_route_class, translate
from ..limits import run_cpu
from ..loaders.rtplan import read_beam_control_points, read_plan_beams
from .deps import API, AppState, session_for_study, state

router = APIRouter(route_class=localized_route_class())

_CACHE: dict[str, dict[str, Any]] = {}
"""path → `read_plan_beams` 的結果（RTPLAN 進資料庫後內容不變：同 UID 不同內容會被匯入拒絕）。"""


def plan_beams_cached(path: str) -> dict[str, Any]:
    info = _CACHE.get(path)
    if info is None:
        info = read_plan_beams(path)
        _CACHE[path] = info
    return info


@router.get(API + "/studies/{study_id}/plans")
async def study_plans(study_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    """病例裡的 RTPLAN（選取的 ＋ 載入的劑量參照到的）與射束。等中心多給 `position_primary_mm`：
    經 RTPLAN 那個 FoR 的 FrameGroup 換到 primary；病例裡沒有那個 FoR 的影像 → `null` ＋ `mappable: false`。"""
    try:
        session = session_for_study(app, request, study_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STUDY", "study_id": study_id}) from exc
    plans = list(session.dataset.plans)

    def work() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for p in plans:
            info = plan_beams_cached(str(p["path"]))
            fg = next(
                (f for f in session.frame_groups if f.frame_of_reference_uid == info["frame_of_reference_uid"]), None
            )
            m = fg.matrix if fg is not None else None
            isos = [
                {
                    **iso,
                    "position_primary_mm": (
                        [float(v) for v in (m[:3, :3] @ np.asarray(iso["position_mm"]) + m[:3, 3])]
                        if m is not None
                        else None
                    ),
                }
                for iso in info["isocenters"]
            ]
            extra = {"brachy": brachy_primary(info["brachy"], m)} if info.get("brachy") else {}
            out.append({"plan_id": p["series_instance_uid"], **info, **extra, "isocenters": isos,
                        "mappable": m is not None})  # fmt: skip
        return out

    return {"study_id": study_id, "plans": await run_cpu(work)}


def brachy_primary(b: dict[str, Any], m: np.ndarray | None) -> dict[str, Any]:
    """近接治療的停留點與通道路徑多給 primary 座標（`position_primary_mm`、`path_primary_mm`）；沒有對應 → None。"""

    def to_p(v: list[float]) -> list[float] | None:
        return [float(x) for x in (m[:3, :3] @ np.asarray(v) + m[:3, 3])] if m is not None else None

    return {
        **b,
        "problems": [translate(str(x)) for x in b.get("problems") or []],
        "warnings": [translate(str(x)) for x in b.get("warnings") or []],
        "conventions": [translate(str(x)) for x in b.get("conventions") or []],
        "channels": [
            {**c, "dwells": [{**d, "position_primary_mm": to_p(d["position_mm"])} for d in c["dwells"]],
             "path_primary_mm": [to_p(v) for v in c["path_mm"]] if m is not None else None}
            for c in b.get("channels") or []
        ],
    }  # fmt: skip


_CP_CACHE: dict[tuple[str, int], dict[str, Any]] = {}


@router.get(API + "/studies/{study_id}/plans/{plan_id}/beams/{beam_number}")
async def beam_control_points(
    study_id: str, plan_id: str, beam_number: int, request: Request, app: AppState = Depends(state)
) -> Any:
    """一個射束每個控制點的完整狀態（往後帶）—— 機架／准直器／床角、累積 MU、ΔMU、MU/°、jaw、MLC；
    裝置定義含葉片邊界（`boundaries_mm`）。給 BEV／MLC 開口圖與控制點時間軸。"""
    try:
        session = session_for_study(app, request, study_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STUDY", "study_id": study_id}) from exc
    plan = next((p for p in session.dataset.plans if p["series_instance_uid"] == plan_id), None)
    if plan is None:
        raise HTTPException(status_code=404, detail={"code": "NO_PLAN", "plan_id": plan_id})
    key = (str(plan["path"]), int(beam_number))

    def work() -> dict[str, Any]:
        info = _CP_CACHE.get(key)
        if info is None:
            info = read_beam_control_points(key[0], key[1])
            _CP_CACHE[key] = info
        return info

    try:
        out = await run_cpu(work)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_BEAM", "beam_number": beam_number}) from exc
    # 每個 CP 的射源位置（primary）、機架旋轉軸 —— 2D 的弧刻度用（幾何只在伺服器算一次）
    track = await run_cpu(lambda: _track(session, plan, out))
    return {"study_id": study_id, "plan_id": plan_id, **out, "track": track}


@router.get(API + "/studies/{study_id}/plans/{plan_id}/ion-check")
async def ion_plan_check(
    study_id: str, plan_id: str, request: Request, machine_id: str | None = Query(default=None),
    app: AppState = Depends(state),
) -> Any:  # fmt: skip
    """質子 PBS 計畫（RT Ion Plan）的一致性與可照射性檢查：對照機器設定檔（指定 `machine_id`，不然依機器名稱挑，
    都沒有就用示範機器）。讀不進來的計畫也回 200，原因列在 `checks`（status `fail`）。"""
    from rtgaia_dosecalc.proton.plan_check import check_plan

    try:
        session = session_for_study(app, request, study_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STUDY", "study_id": study_id}) from exc
    plan = next((p for p in session.dataset.plans if p["series_instance_uid"] == plan_id), None)
    if plan is None:
        raise HTTPException(status_code=404, detail={"code": "NO_PLAN", "plan_id": plan_id})
    try:
        out = await run_cpu(lambda: check_plan(str(plan["path"]), machine_id))
    except KeyError as exc:
        raise HTTPException(status_code=422, detail={"code": "NO_MACHINE", "message": translate(str(exc))}) from exc
    out["checks"] = [{**c, "detail": translate(c["detail"])} for c in out["checks"]]
    return {"study_id": study_id, "plan_id": plan_id, **out}


def _plan_frame(session: Any, plan: dict[str, Any]) -> tuple[dict[str, Any], np.ndarray | None, str]:
    """(read_plan_beams 的結果, RTPLAN FoR → primary 的矩陣或 None, 病人擺位)。"""
    info = plan_beams_cached(str(plan["path"]))
    fg = next((f for f in session.frame_groups if f.frame_of_reference_uid == info["frame_of_reference_uid"]), None)
    position = (info.get("patient_positions") or ["HFS"])[0]
    return info, (fg.matrix if fg is not None else None), position


def _track(session: Any, plan: dict[str, Any], cps: dict[str, Any]) -> dict[str, Any] | None:
    from ..beam_geometry import beam_track

    info, m, position = _plan_frame(session, plan)
    beam = next((b for b in info["beams"] if b["number"] == cps["number"]), None)
    if m is None or beam is None or beam["isocenter_mm"] is None:
        return None
    return beam_track(cps, beam["isocenter_mm"], position, m)


def beam_primitives_for(session: Any, layer: dict[str, Any]) -> dict[str, Any] | None:
    """3D 的 `{renderer: 'beams', plan_id, beam_number?, cp?}` → `{renderer: 'primitives', lines, polys}`
    （primary 座標）。計畫不在病例裡或它的 FoR 沒有影像 → None（不畫，不報錯：3D 其他圖層照常）。"""
    from ..beam_geometry import beam_primitives

    plan = next((p for p in session.dataset.plans if p["series_instance_uid"] == layer.get("plan_id")), None)
    if plan is None:
        return None
    info, m, position = _plan_frame(session, plan)
    if m is None or info.get("technique") == "gamma_knife":
        return None  # Gamma Knife 的 shot 不是射束，3D 不畫線（等中心照樣標）
    beams = []
    for b in info["beams"]:
        if b["number"] is None or b["isocenter_mm"] is None:
            continue
        key = (str(plan["path"]), int(b["number"]))
        cps = _CP_CACHE.get(key)
        if cps is None:
            cps = read_beam_control_points(key[0], key[1])
            _CP_CACHE[key] = cps
        beams.append(
            {"number": b["number"], "is_treatment": b["is_treatment"], "iso_lps": b["isocenter_mm"], "cps": cps}
        )
    current = None
    if layer.get("beam_number") is not None:
        current = (int(layer["beam_number"]), int(layer.get("cp") or 0))
    prim = beam_primitives(beams, current, position, m)
    return {"renderer": "primitives", "key": f"beams:{layer.get('plan_id')}", **prim}


# ── DRR 當 BEV 背景 ＋ 結構投影 ──────────────────────────────────────────

_MU_CACHE: dict[str, tuple[np.ndarray, Any]] = {}
"""CT series_id → (μ 體積〔降採樣 2 倍〕, 網格)。一個病例通常只有一兩組 CT。"""
_DRR_CACHE: dict[tuple[Any, ...], np.ndarray] = {}
_DRR_CACHE_MAX = 96
_SURFACE_CACHE: dict[str, np.ndarray] = {}


@router.get(API + "/studies/{study_id}/plans/{plan_id}/beams/{beam_number}/drr")
async def beam_drr(
    study_id: str,
    plan_id: str,
    beam_number: int,
    request: Request,
    cp: int = Query(0, ge=0),
    size: int = Query(192, ge=64, le=384),
    half: float = Query(150.0, gt=10.0, le=400.0, description="BEV 半邊（mm，等中心平面）"),
    preset: str = Query("high", description="soft｜high｜raw｜custom"),
    wc: float = Query(0.5, ge=0.0, le=1.0),
    ww: float = Query(1.0, gt=0.0, le=2.0),
    structure_ids: str = Query("", description="逗號分隔：要投影的結構（最多 12 個）"),
    app: AppState = Depends(state),
) -> Any:
    """這個射束在 `cp` 的 DRR（BEV 座標，跟著准直器轉）＋ 結構投影輪廓。
    不支援的幾何（機架俯仰、床 pitch／roll、擺位）→ 422 `DRR_UNSUPPORTED_GEOMETRY`；
    計畫的 FoR 沒有 CT → 422 `DRR_NO_CT`。"""
    from ..drr import DRR_PRESETS, UnsupportedGeometry, check_geometry
    from .deps import readable_structure

    if preset not in DRR_PRESETS:
        raise HTTPException(status_code=422, detail={"code": "BAD_PRESET", "allowed": list(DRR_PRESETS)})
    try:
        session = session_for_study(app, request, study_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STUDY", "study_id": study_id}) from exc
    plan = next((p for p in session.dataset.plans if p["series_instance_uid"] == plan_id), None)
    if plan is None:
        raise HTTPException(status_code=404, detail={"code": "NO_PLAN", "plan_id": plan_id})
    info, m, position = _plan_frame(session, plan)
    beam = next((b for b in info["beams"] if b["number"] == beam_number), None)
    if beam is None or beam["isocenter_mm"] is None:
        raise HTTPException(status_code=404, detail={"code": "NO_BEAM", "beam_number": beam_number})
    ct = next(
        (
            s
            for s in session.dataset.image_series
            if s.frame_of_reference_uid == info["frame_of_reference_uid"] and s.modality == "CT"
        ),
        None,
    ) or next(
        (s for s in session.dataset.image_series if s.frame_of_reference_uid == info["frame_of_reference_uid"]), None
    )
    if ct is None or m is None:
        raise HTTPException(
            status_code=422,
            detail={"code": "DRR_NO_CT", "message": "病例裡沒有這個計畫的 Frame of Reference 的影像，算不了 DRR"},
        )
    ids = [s for s in structure_ids.split(",") if s][:12]
    structures = [readable_structure(session, sid, None, request) for sid in ids]
    key = (str(plan["path"]), int(beam_number))
    cps = _CP_CACHE.get(key)
    if cps is None:
        cps = await run_cpu(lambda: read_beam_control_points(key[0], key[1]))
        _CP_CACHE[key] = cps
    if not cps["control_points"]:
        raise HTTPException(status_code=422, detail={"code": "NO_CONTROL_POINTS", "beam_number": beam_number})
    i = max(0, min(len(cps["control_points"]) - 1, int(cp)))
    c = cps["control_points"][i]
    try:
        check_geometry(c, position)
    except UnsupportedGeometry as exc:
        raise HTTPException(status_code=422, detail={"code": "DRR_UNSUPPORTED_GEOMETRY", "message": str(exc)}) from exc
    g, k, f = float(c["gantry_deg"] or 0.0), float(c["collimator_deg"] or 0.0), float(c["couch_deg"] or 0.0)
    sad = float(cps.get("sad_mm") or 1000.0)
    view = BevView(iso=beam["isocenter_mm"], gantry_deg=g, collimator_deg=k, couch_deg=f, position=position, sad_mm=sad,
                   size=size, half_mm=half, preset=preset, wc=wc, ww=ww)  # fmt: skip
    out = await run_cpu(lambda: render_bev(session, ct, m, view, structures))
    return {**out, "cp": i}


@dataclass(frozen=True)
class BevView:
    """一張 BEV：等中心（CT 的病人座標）、機架／准直器／床角、擺位、SAD、影像大小、視野、對比。"""

    iso: Any
    gantry_deg: float
    collimator_deg: float
    couch_deg: float
    position: str
    sad_mm: float
    size: int
    half_mm: float
    preset: str
    wc: float
    ww: float


def render_bev(
    session: Any, ct: Any, ct_to_primary: np.ndarray, view: BevView, structures: list[Any]
) -> dict[str, Any]:
    """DRR（BEV 座標，跟著准直器轉）＋ 結構投影輪廓 —— 臨床計畫的射束與逆向計畫擺的射束共用（CPU 工作）。"""
    import base64

    from ..drr import apply_preset, attenuation_volume, drr, project_structure, surface_points
    from ..render3d import encode_png

    v = view
    # 結構在自己的 FoR → primary → CT 的 FoR
    ct_from_primary = np.linalg.inv(ct_to_primary)

    def struct_to_ct(st: Any) -> np.ndarray:
        fg = next((x for x in session.frame_groups if x.frame_of_reference_uid == st.frame_of_reference_uid), None)
        return ct_from_primary @ (fg.matrix if fg is not None else np.eye(4))

    mu = _MU_CACHE.get(ct.series_id)
    if mu is None:
        mu = attenuation_volume(np.asarray(ct.image(ct.grid, 0)), ct.grid)
        _MU_CACHE.clear()  # 只留一組（CT 換了就換）
        _MU_CACHE[ct.series_id] = mu
    iso = tuple(round(float(x), 2) for x in v.iso)
    dkey = (ct.series_id, iso, round(v.gantry_deg, 2), round(v.collimator_deg, 2), round(v.couch_deg, 2), v.size,
            round(v.half_mm, 1), v.position, round(v.sad_mm, 1))  # fmt: skip
    integral = _DRR_CACHE.get(dkey)
    if integral is None:
        integral = drr(
            mu[0], mu[1], iso_world=v.iso, gantry_deg=v.gantry_deg, collimator_deg=v.collimator_deg,
            couch_deg=v.couch_deg, position=v.position, sad_mm=v.sad_mm, size=v.size, half_mm=v.half_mm,
        )  # fmt: skip
        if len(_DRR_CACHE) >= _DRR_CACHE_MAX:
            _DRR_CACHE.pop(next(iter(_DRR_CACHE)))
        _DRR_CACHE[dkey] = integral
    gray = apply_preset(integral, v.preset, (v.wc, v.ww))
    png = encode_png(np.repeat(gray[:, :, None], 3, axis=2))
    contours = []
    for st in structures:
        pts = _SURFACE_CACHE.get(st.content_hash)
        if pts is None:
            grid = session.mask_grid_for(st.frame_of_reference_uid).grid
            pts = surface_points(st.block, st.offset_ijk, grid)
            _SURFACE_CACHE[st.content_hash] = pts
        mm = struct_to_ct(st)
        world = pts @ mm[:3, :3].T + mm[:3, 3] if len(pts) else pts
        contours.append(
            {
                "structure_id": st.structure_id,
                "name": st.name,
                "color_rgb": list(st.color_rgb),
                "polylines": project_structure(
                    world, iso_world=v.iso, gantry_deg=v.gantry_deg, collimator_deg=v.collimator_deg,
                    couch_deg=v.couch_deg, position=v.position, sad_mm=v.sad_mm, size=v.size, half_mm=v.half_mm,
                ),  # fmt: skip
            }
        )
    return {
        "png_base64": base64.b64encode(png).decode("ascii"),
        "size": v.size,
        "half_mm": v.half_mm,
        "preset": v.preset,
        "gantry_deg": v.gantry_deg,
        "collimator_deg": v.collimator_deg,
        "couch_deg": v.couch_deg,
        "position": v.position,
        "ct_series_id": ct.series_id,
        "contours": contours,
    }
