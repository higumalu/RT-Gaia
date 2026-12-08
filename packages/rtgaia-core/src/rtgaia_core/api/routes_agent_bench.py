"""Agent 專用通道（外部 agent 經 MCP）：開了一次執行之後，用這次執行的金鑰看圖、下提示、交代。

* `GET  /agent/runs/{id}/overview`：軸向切片總覽（標切片號碼）。
* `GET  /agent/runs/{id}/view`：一張切片（軸向、冠狀或矢狀，可放大）＋0–1000 刻度＋輪廓＋先前的提示。
* `POST /agent/runs/{id}/aim`：先瞄準 —— 落點（點、框、套索或塗抹，加入或排除）→ 三個方向通過它的圖＋檢查；
  沒被擋下才有瞄準編號。
* `POST /agent/runs/{id}/prompt`：執行瞄準過的提示（要說三個方向各看到什麼）→ nnInteractive → 寫進結構
  （agent 標記、版本備註）；回結果的三面圖、3D 摘要與警告。
* `POST /agent/runs/{id}/op`：結構運算（外輪廓 `body`、填洞、去離島、平滑）；算一步、可以退回。
* `POST /agent/runs/{id}/undo`：退回最後一個提示，或退回到第 N 步之後。
* `GET  /agent/runs/{id}/inspect`：結構現在的三面圖＋3D 摘要與警告。
* `POST /agent/runs/{id}/finish`：交代（可靠／要看／沒做）並結束這次執行。

這次執行的背景 session 在它的金鑰第一次發請求時就開好（`run_gate`），一般的 API（建結構、結構清單、結構檢查）
因此不必有人開著這個病例；後端重啟後也一樣重開。

只有**這次執行的金鑰**能用（`Authorization: Bearer`）。人在面板按暫停 → 這次執行的請求回 409 `AGENT_RUN_PAUSED`
（`run_gate`，認證中介層呼叫）；按停止 → 金鑰作廢。每個請求也算一次「還活著」（沒消息超過 `stale_minutes` 記成停止）。
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from ..agent import aim, automodel, workbench
from ..agent.store import ENDED, AgentRun, AgentStep, now
from ..i18n import localized_route_class, translate
from .deps import API, AppState, actor, push_case, state

router = APIRouter(route_class=localized_route_class())

TOUCH_SECONDS = 30.0
"""通道執行的請求多久記一次「還活著」（不必每個請求都寫 DB）。"""


def _grant(request: Request) -> Any:
    principal = getattr(request.state, "principal", None)
    return getattr(principal, "agent", None)


async def _own_run(app: AppState, run_id: str, request: Request) -> AgentRun:
    """這次執行的金鑰才能用工作台；執行要還在跑。"""
    grant = _grant(request)
    if grant is None or grant.run_id != run_id:
        raise HTTPException(
            status_code=403, detail={"code": "NOT_THIS_RUN", "message": "要用這次執行的金鑰（start_run 回的）"}
        )
    try:
        run = await (await app.agent_store_async()).get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_RUN", "message": "沒有這次執行"}) from exc
    if run.status in ENDED:
        raise HTTPException(status_code=409, detail={"code": "RUN_ENDED", "message": "這次執行已經結束"})
    return run


def _bench_error(exc: workbench.BenchError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message})


def _role(request: Request) -> str:
    return str(getattr(getattr(request.state, "principal", None), "role", "contourer"))


async def _bench(app: AppState, run: AgentRun, request: Request) -> tuple[workbench.Bench, Any]:
    try:
        return await workbench.session_for(app, run, user=actor(request), role=_role(request))
    except workbench.BenchError as exc:
        raise _bench_error(exc) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_CASE", "message": str(exc)}) from exc


async def _log(app: AppState, run_id: str, kind: str, payload: dict[str, Any], image: bytes | None = None) -> None:
    await (await app.agent_store_async()).add_step(
        AgentStep(
            run_id=run_id,
            seq=0,
            at=now(),
            kind=kind,
            payload=payload,
            image=image,
            image_type="image/png" if image else None,
        )
    )


@router.get(API + "/agent/runs/{run_id}/overview")
async def bench_overview(
    run_id: str,
    request: Request,
    every: int = Query(5, ge=1, le=50),
    cols: int = Query(5, ge=1, le=10),
    window: str | None = Query(None),
    app: AppState = Depends(state),
) -> dict[str, Any]:
    run = await _own_run(app, run_id, request)
    _b, session = await _bench(app, run, request)
    try:
        image, meta = workbench.render_overview(session, every=every, cols=cols, window=window)
    except workbench.BenchError as exc:
        raise _bench_error(exc) from exc
    await _log(app, run_id, "look", {"action": "overview", "note": f"every {every}"}, image)
    return {"image": base64.b64encode(image).decode(), "media_type": "image/png", **meta}


@router.get(API + "/agent/runs/{run_id}/view")
async def bench_view(
    run_id: str,
    request: Request,
    slice: int = Query(..., ge=1),  # noqa: A002 - 跟介面、MCP 一樣叫 slice
    plane: str = Query("axial"),
    structure_id: str | None = Query(None),
    window: str | None = Query(None),
    x: float | None = Query(None),
    y: float | None = Query(None),
    fov_mm: float | None = Query(None, ge=20, le=600),
    app: AppState = Depends(state),
) -> dict[str, Any]:
    run = await _own_run(app, run_id, request)
    b, session = await _bench(app, run, request)
    center = (x, y) if x is not None and y is not None else None
    try:
        image, meta = workbench.render_view(
            session,
            b,
            slice_no=slice,
            plane=plane,
            structure_id=structure_id,
            window=window,
            center=center,
            fov_mm=fov_mm if center is not None else None,
        )
    except workbench.BenchError as exc:
        raise _bench_error(exc) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STRUCTURE", "message": str(exc)}) from exc
    name = (meta.get("structure") or {}).get("name")
    await _log(app, run_id, "look", {"roi": name, "action": "view", "plane": plane, "slice": slice}, image)
    return {"image": base64.b64encode(image).decode(), "media_type": "image/png", **meta}


def _editable(session: Any, structure_id: str, request: Request) -> Any:
    from .routes_structures import _approved_locked, _require_editable

    try:
        st = session.structure(structure_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STRUCTURE", "message": str(exc)}) from exc
    _require_editable(session, st, request)
    if _approved_locked(session, structure_id, None):
        raise HTTPException(status_code=409, detail={"code": "APPROVED_LOCKED", "message": "已簽核的結構不能改"})
    return st


MAX_POINTS = 200


def _points(value: Any) -> list[tuple[float, float]] | None:
    """套索、塗抹的路徑 `[[x, y], …]`（刻度座標）。"""
    if value is None:
        return None
    try:
        pts = [(float(p[0]), float(p[1])) for p in value]
    except (TypeError, ValueError, IndexError, KeyError) as exc:
        raise HTTPException(
            status_code=422, detail={"code": "BAD_PROMPT", "message": "points 要是 [[x, y], …]（圖上的刻度）"}
        ) from exc
    if len(pts) > MAX_POINTS:
        raise HTTPException(status_code=422, detail={"code": "BAD_PROMPT", "message": f"points 最多 {MAX_POINTS} 個"})
    return pts


def _num(body: dict[str, Any], key: str) -> float | None:
    value = body.get(key)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail={"code": "BAD_PROMPT", "message": f"{key} 要是數字"}) from exc


@router.post(API + "/agent/runs/{run_id}/aim")
async def bench_aim(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """先瞄準：`{structure_id, plane, slice, x, y, [x2, y2], [shape, points], positive, expect_slices, fov_mm,
    window}` → 三個方向通過落點的圖、落點的 HU、在不在身體裡、落在哪些結構裡、`blocks`／`warnings`；沒被擋下才有
    `aim_id`。套索、塗抹：`shape` ＝ lasso｜scribble，`points` ＝ 同一片上的刻度座標 `[[x, y], …]`。"""
    run = await _own_run(app, run_id, request)
    body = await request.json()
    structure_id = str(body.get("structure_id") or "")
    b, session = await _bench(app, run, request)
    _editable(session, structure_id, request)
    expect = body.get("expect_slices")
    if expect is not None and not (isinstance(expect, list) and len(expect) == 2):
        raise HTTPException(
            status_code=422, detail={"code": "BAD_EXPECT", "message": "expect_slices 要是 [從, 到]（軸向切片號碼）"}
        )
    points = _points(body.get("points"))
    x, y = _num(body, "x"), _num(body, "y")
    if (x is None or y is None) and points:
        x, y = points[0]
    if x is None or y is None:
        raise HTTPException(status_code=422, detail={"code": "BAD_PROMPT", "message": "要有 x、y（圖上的刻度）"})
    plane = str(body.get("plane") or "axial")
    try:
        image, meta = workbench.aim_at(
            session,
            b,
            structure_id=structure_id,
            plane=plane,
            slice_no=int(body.get("slice") or 0),
            x=x,
            y=y,
            x2=_num(body, "x2"),
            y2=_num(body, "y2"),
            points=points,
            shape=body.get("shape"),
            positive=body.get("positive", True) is not False,
            expect_slices=(int(expect[0]), int(expect[1])) if expect is not None else None,
            fov_mm=_num(body, "fov_mm"),
            window=body.get("window"),
        )
    except workbench.BenchError as exc:
        raise _bench_error(exc) from exc
    action = meta["kind"] if meta["kind"] != "point" else ("include" if meta["positive"] else "exclude")
    await _log(
        app,
        run_id,
        "aim",
        {
            "roi": meta["structure"]["name"],
            "structure_id": structure_id,
            "action": action,
            "plane": plane,
            "slice": int(body.get("slice") or 0),
            "at": [body.get(k) for k in ("x", "y", "x2", "y2")],
            "positive": meta["positive"],
            "points": points,
            "slices": meta["slices"],
            "world": meta["world"],
            "hu": meta["hu_near"]["mean"],
            "blocks": [x["code"] for x in meta["blocks"]],
            "warnings": [x["code"] for x in meta["warnings"]],
            "aim_id": meta["aim_id"],
            "expect_slices": meta["expect_slices"],
            "note": str(body.get("why") or "")[:500],
        },
        image,
    )
    return {"image": base64.b64encode(image).decode(), "media_type": "image/png", **meta}


SEE_PLANES = ("axial", "coronal", "sagittal")


@router.post(API + "/agent/runs/{run_id}/prompt")
async def bench_prompt(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """執行瞄準過的提示：`{aim_id, see: {axial, coronal, sagittal}, why}`。回體積、結果的三面圖、3D 摘要與警告。"""
    from .routes_structures import _note_human_edit

    run = await _own_run(app, run_id, request)
    body = await request.json()
    aim_id = str(body.get("aim_id") or "")
    see = body.get("see") if isinstance(body.get("see"), dict) else {}
    missing = [p for p in SEE_PLANES if not str(see.get(p) or "").strip()]
    if not aim_id:
        raise HTTPException(
            status_code=422, detail={"code": "NO_AIM", "message": "先 aim（瞄準），再用它回的 aim_id 執行"}
        )
    if missing:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "SEE_REQUIRED",
                "message": "see 要寫出三個方向（axial、coronal、sagittal）在十字的位置各看到什麼",
                "missing": missing,
            },
        )
    b, session = await _bench(app, run, request)
    pending = next((a for a in b.aims.values() if a.aim_id == aim_id), None)
    if pending is not None:
        _editable(session, pending.structure_id, request)
    budgets = (await app.agent_config())["budgets"]
    try:
        out = await workbench.prompt(app, session, b, aim_id=aim_id, max_steps=int(budgets["steps_per_roi"]))
    except workbench.BenchError as exc:
        raise _bench_error(exc) from exc
    st = out["structure"]
    shot = out["shot"]
    if out["changed"]:
        _note_human_edit(st, request)
        await push_case(
            app,
            session,
            "mask.updated",
            {"structureId": st.structure_id, "frameIndex": st.frame_index, "contentHash": st.content_hash},
        )
    after = round(out["after_cc"], 2)
    image, info = workbench.look(session, b, structure_id=st.structure_id, center=out["center"])
    await _log(
        app,
        run_id,
        "act",
        {
            "roi": st.name,
            "structure_id": st.structure_id,
            "action": shot.kind,
            "n": shot.n,
            "lo": list(shot.lo),
            "hi": list(shot.hi),
            "positive": shot.positive,
            "path": [list(v) for v in shot.path] or None,
            "changed": out["changed"],
            "slices": info.get("slices"),
            "see": {p: str(see.get(p))[:300] for p in SEE_PLANES},
            "volume_after": after,
            "warnings": [x["code"] for x in info["warnings"]],
            "note": str(body.get("why") or "")[:500],
        },
    )
    result = {
        "structure_id": st.structure_id,
        "name": st.name,
        "step": shot.n,
        "changed": out["changed"],
        "volume_before_cc": round(out["before_cc"], 2),
        "volume_cc": after,
        "prompts_left": max(0, int(budgets["steps_per_roi"]) - b.prompts.get(st.structure_id, 0)),
        **{k: v for k, v in info.items() if k != "structure"},
    }
    if image is not None:
        result.update(image=base64.b64encode(image).decode(), media_type="image/png")
    return result


@router.post(API + "/agent/runs/{run_id}/op")
async def bench_op(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """結構運算：`{structure_id, op, params, why}`（op ＝ body｜fill_holes｜remove_islands｜smooth）。
    外輪廓（Body／External）用 `body`，不必用 nnInteractive 一點一點圈。回體積、三面圖、3D 摘要與警告。"""
    from .routes_structures import _note_human_edit

    run = await _own_run(app, run_id, request)
    body = await request.json()
    structure_id = str(body.get("structure_id") or "")
    b, session = await _bench(app, run, request)
    _editable(session, structure_id, request)
    params = body.get("params") if isinstance(body.get("params"), dict) else {}
    try:
        op = str(body.get("op") or "")
        out = await workbench.operate(session, b, structure_id=structure_id, op=op, params=params)
    except workbench.BenchError as exc:
        raise _bench_error(exc) from exc
    st = out["structure"]
    shot = out["shot"]
    if shot.changed:
        _note_human_edit(st, request)
        await push_case(
            app,
            session,
            "mask.updated",
            {"structureId": st.structure_id, "frameIndex": st.frame_index, "contentHash": st.content_hash},
        )
    after = round(out["after_cc"], 2)
    # 外輪廓要看整個身體（預設的 160 mm 只看得到中間）
    image, info = workbench.look(session, b, structure_id=st.structure_id, fov_mm=500.0 if op == "body" else None)
    await _log(
        app,
        run_id,
        "act",
        {
            "roi": st.name,
            "structure_id": st.structure_id,
            "action": "op",
            "op": str(body.get("op")),
            "n": shot.n,
            "lo": list(shot.lo),
            "hi": list(shot.hi),
            "changed": shot.changed,
            "slices": info.get("slices"),
            "volume_after": after,
            "warnings": [x["code"] for x in info["warnings"]],
            "note": str(body.get("why") or "")[:500],
        },
        image,
    )
    result = {
        "structure_id": st.structure_id,
        "name": st.name,
        "step": shot.n,
        "changed": shot.changed,
        "volume_before_cc": round(out["before_cc"], 2),
        "volume_cc": after,
        **{k: v for k, v in info.items() if k != "structure"},
    }
    if image is not None:
        result.update(image=base64.b64encode(image).decode(), media_type="image/png")
    return result


@router.post(API + "/agent/runs/{run_id}/auto_contour")
async def bench_auto_contour(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """自動圈選模型畫 OAR：`{structures: [{structure_id, name}], why}`（結構先 create_structure 建好）。模型跑一次，
    每個結構寫進去算一步（可以退回、不算提示的預算）；模型沒涵蓋的名稱放在 `missing`。回每個的體積與 3D 摘要、警告
    （沒有圖：要看就 inspect）。"""
    from .routes_agent import _wanted
    from .routes_structures import _note_human_edit

    run = await _own_run(app, run_id, request)
    body = await request.json()
    pairs = _wanted(body)
    b, session = await _bench(app, run, request)
    for sid, _name in pairs:
        _editable(session, sid, request)
    principal = getattr(request.state, "principal", None)
    user, role = actor(request), str(principal.role) if principal is not None else "admin"
    avail = await automodel.available(app, user=user, role=role)
    matched = {sid: tg for sid, name in pairs if (tg := automodel.match(name, avail))}
    missing = [name for sid, name in pairs if sid not in matched]
    if not matched:
        return {"items": [], "missing": missing, "model_rois": sorted(avail)}
    try:
        masks, meta = await automodel.segment(
            app, session, user=user, role=role, wanted={tg: avail[tg] for tg in set(matched.values())}
        )
    except automodel.AutoModelError as exc:
        raise HTTPException(status_code=503, detail={"code": exc.code, "message": translate(str(exc))}) from exc
    items = []
    for sid, tg in matched.items():
        out = await workbench.put_mask(session, b, structure_id=sid, mask=masks[tg])
        st, shot = out["structure"], out["shot"]
        if shot.changed:
            _note_human_edit(st, request)
            await push_case(
                app,
                session,
                "mask.updated",
                {"structureId": st.structure_id, "frameIndex": st.frame_index, "contentHash": st.content_hash},
            )
        info = workbench.summary_now(session, b, structure_id=sid)
        after = round(out["after_cc"], 2)
        await _log(
            app,
            run_id,
            "act",
            {
                "roi": st.name,
                "structure_id": sid,
                "action": "model",
                "model_roi": tg,
                "n": shot.n,
                "lo": list(shot.lo),
                "hi": list(shot.hi),
                "changed": shot.changed,
                "volume_after": after,
                "warnings": [x["code"] for x in info.get("warnings", [])],
                "note": str(body.get("why") or "")[:500],
            },
            None,
        )
        items.append(
            {
                "structure_id": sid,
                "name": st.name,
                "model_roi": tg,
                "step": shot.n,
                "volume_cc": after,
                **{k: v for k, v in info.items() if k in ("slices", "extent_mm", "pieces", "warnings")},
            }
        )
    return {"items": items, "missing": missing, **meta}


@router.post(API + "/agent/runs/{run_id}/undo")
async def bench_undo(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """退回：`{structure_id, to_step, why}`（沒給 to_step ＝ 最後一個提示；0 ＝ 全部）。之後有人改過就不退。
    結構沒有警告時要寫 why（哪裡不對）。"""
    from .routes_structures import _note_human_edit

    run = await _own_run(app, run_id, request)
    body = await request.json()
    structure_id = str(body.get("structure_id") or "")
    b, session = await _bench(app, run, request)
    _editable(session, structure_id, request)
    to_step = body.get("to_step")
    if not str(body.get("why") or "").strip():
        # 沒有警告還要退回：先說出哪裡不對（小模型常把好的結果當成漏出去）
        try:
            # 只有提醒（太小、比猜的長）不算漏出去
            warnings = workbench.warnings_now(session, b, structure_id=structure_id)
            clean = all(w["code"] in aim.NOTE_WARNINGS for w in warnings)
        except workbench.BenchError as exc:
            raise _bench_error(exc) from exc
        if clean:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "WHY_REQUIRED",
                    "message": "結構現在沒有漏出去的警告：退回要在 why 寫出哪裡不對（哪個方向、多出或少了什麼）",
                },
            )
    try:
        out = await workbench.undo(
            session, b, structure_id=structure_id, to_step=None if to_step is None else int(to_step)
        )
    except workbench.BenchError as exc:
        raise _bench_error(exc) from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail={"code": "BAD_STEP", "message": str(exc)}) from exc
    st = out["structure"]
    if out["changed"]:
        _note_human_edit(st, request)
        await push_case(
            app,
            session,
            "mask.updated",
            {"structureId": st.structure_id, "frameIndex": st.frame_index, "contentHash": st.content_hash},
        )
    after = round(out["after_cc"], 2)
    await _log(
        app,
        run_id,
        "act",
        {
            "roi": st.name,
            "structure_id": structure_id,
            "action": "undo",
            "undone": out["undone"],
            "volume_after": after,
            "note": str(body.get("why") or "")[:500],
        },
    )
    return {
        "structure_id": structure_id,
        "name": st.name,
        "undone": out["undone"],
        "volume_before_cc": round(out["before_cc"], 2),
        "volume_cc": after,
    }


@router.get(API + "/agent/runs/{run_id}/inspect")
async def bench_inspect(
    run_id: str,
    request: Request,
    structure_id: str = Query(...),
    fov_mm: float | None = Query(None, ge=20, le=600),
    window: str | None = Query(None),
    app: AppState = Depends(state),
) -> dict[str, Any]:
    """結構現在的樣子：三個方向通過它的中心的圖＋3D 摘要（範圍、幾塊、碰到邊、超出預期）與警告。"""
    run = await _own_run(app, run_id, request)
    b, session = await _bench(app, run, request)
    try:
        image, info = workbench.look(session, b, structure_id=structure_id, fov_mm=fov_mm, window=window)
    except workbench.BenchError as exc:
        raise _bench_error(exc) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STRUCTURE", "message": str(exc)}) from exc
    await _log(app, run_id, "look", {"roi": info["structure"]["name"], "action": "inspect"}, image)
    out = dict(info)
    if image is not None:
        out.update(image=base64.b64encode(image).decode(), media_type="image/png")
    return out


@router.post(API + "/agent/runs/{run_id}/finish")
async def bench_finish(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """交代並結束：`{status: done|failed, report: {reliable, check, todo}, note}`。"""
    await _own_run(app, run_id, request)
    body = await request.json()
    status = str(body.get("status") or "done")
    if status not in ("done", "failed"):
        raise HTTPException(status_code=422, detail={"code": "BAD_STATUS", "message": "status 要是 done 或 failed"})
    report = body.get("report") if isinstance(body.get("report"), dict) else {}
    if len(str(report)) > 64 * 1024:
        raise HTTPException(status_code=422, detail={"code": "TOO_LARGE", "field": "report"})
    note = str(body.get("note") or "")[:2000]

    def change(run: AgentRun) -> None:
        if run.status in ENDED:
            raise HTTPException(status_code=409, detail={"code": "RUN_ENDED", "message": "這次執行已經結束"})
        run.status, run.ended_at, run.report = status, now(), report
        if status == "failed":
            run.error = note or "外部 Agent 回報失敗"
        elif note:
            run.stats = {**(run.stats or {}), "note": note}

    store = await app.agent_store_async()
    run = await store.change_run(run_id, change)
    await end_run(app, run)
    return {"run": run.to_wire()}


async def end_run(app: AppState, run: AgentRun) -> None:
    """執行結束的收尾（不論誰結束的）：金鑰作廢、工作台收掉。"""
    store = await app.agent_store_async()
    if run.token_id:
        tok = await store.get_token(run.token_id)
        await store.revoke(run.token_id, now())
        if tok is not None:
            app.forget_agent_token(tok.token_hash)
    await workbench.close(app, run.run_id)


_touched: dict[str, float] = {}


async def run_gate(app: AppState, principal: Any, method: str, path: str) -> JSONResponse | None:
    """通道執行的金鑰發出的每個請求：暫停中就擋（查狀態除外）；順便記「還活著」。"""
    grant = getattr(principal, "agent", None)
    if grant is None or not grant.run_id:
        return None
    try:
        run = await (await app.agent_store_async()).get_run(grant.run_id)
    except KeyError:
        return None
    if run.runner != "mcp":
        return None
    if run.status == "paused" and not (method == "GET" and path == f"{API}/agent/runs/{run.run_id}"):
        return JSONResponse(
            status_code=409,
            content={
                "code": "AGENT_RUN_PAUSED",
                "message": translate("人暫停了這次執行；等人按了繼續再接著做（可以查執行狀態）"),
            },
        )
    if run.status == "running" and app.store.slot_session(principal.username, run.run_id) is None:
        # 背景 session 先開好：外部 agent 用一般 API（建結構、讀結構清單…）時，
        # 沒人開著這個病例、或後端重啟過，也找得到病例
        try:
            await workbench.session_for(app, run, user=principal.username, role=principal.role)
        except (workbench.BenchError, KeyError):
            pass
    t = datetime.now(UTC).timestamp()
    if run.status == "running" and t - _touched.get(run.run_id, 0.0) >= TOUCH_SECONDS:
        _touched[run.run_id] = t
        await (await app.agent_store_async()).change_run(run.run_id, lambda r: None)
    return None
