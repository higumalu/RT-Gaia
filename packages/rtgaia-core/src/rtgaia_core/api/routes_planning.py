"""逆向計畫（實驗用）：條件與目標。

* `GET    /planning/templates`                          ：內建 ＋ 科部模板
* `POST   /planning/templates`                          ：新增科部模板（admin）
* `PATCH  /planning/templates/{template_id}`            ：改科部模板（admin）
* `DELETE /planning/templates/{template_id}`            ：刪科部模板（admin）

科部模板的寫入只有 admin（`auth.required_role_for`）；病例裡的條件組、評估是個人的工作，看得到病例就能用。
* `GET    /studies/{study_id}/planning/context`         ：結構（含 TG-263 標準名稱、是不是 target）、計畫與處方
* `POST   /studies/{study_id}/planning/suggest`         ：`{template_id, plan_sop_uid?, prescription?}` → 一份條件組
* `GET    /studies/{study_id}/planning/items?kind=`     ：這個病例的條件組／情境（大家的；只有擁有者能改）
* `POST   /studies/{study_id}/planning/items`           ：`{kind, name, body}` 新增
* `PATCH  /studies/{study_id}/planning/items/{item_id}` ：`{name, body, version}` 改（擁有者）
* `DELETE /studies/{study_id}/planning/items/{item_id}` ：刪（擁有者）
* `POST   /studies/{study_id}/planning/evaluate`        ：`{goals, dose_series_ids, prescription?, frame?}` →
  每份劑量每條的值與達成（`%Rx` 的條件要給處方）
* `POST   /studies/{study_id}/planning/beam-setup`      ：`{scenario, prescription}` → 在影像上擺射束用的幾何
* `GET    /studies/{study_id}/planning/drr`             ：任意機架／准直器／床角的 BEV（DRR ＋ 結構投影）

科部模板存在 `app_setting` 的 `planning_templates`；病例的條件組在 `planning_item`。

知識導向計畫（`planning_kbp`）：
* `GET    /planning/kbp/models`                          ：科部的模型（摘要）
* `GET    /planning/kbp/candidates`                      ：資料庫裡可以建模型的病例
* `POST   /planning/kbp/models`                          ：`{name, dose_uids}` → 建模型的工作（admin）
* `DELETE /planning/kbp/models/{model_id}`               ：刪模型（admin）
* `POST   /studies/{study_id}/planning/kbp/predict`      ：`{model_id, rx_gy}` → 每個器官做得到的劑量與建議的目標
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from .. import dose_ops, planning
from ..i18n import localized_route_class, translate
from ..limits import run_cpu
from ..planning_store import KINDS, PlanningChanged, new_item
from .deps import API, AppState, actor, job_finished, readable_dose, readable_structure, session_for_study, state
from .routes_structures import _agent_marker

router = APIRouter(route_class=localized_route_class())
_lock = asyncio.Lock()
MAX_ITEMS_PER_CASE = 200


def _reject(code: str, problems: list[str], status: int = 422) -> HTTPException:
    msgs = [translate(p) for p in problems]
    return HTTPException(status_code=status, detail={"code": code, "message": "；".join(msgs), "problems": msgs})


def _session(app: AppState, request: Request, study_id: str) -> Any:
    try:
        return session_for_study(app, request, study_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STUDY", "study_id": study_id}) from exc


# ── 模板 ──────────────────────────────────────────────────────────────────────


async def _user_templates(app: AppState) -> list[dict[str, Any]]:
    doc = await (await app.settings_store_async()).get(planning.TEMPLATES_KEY)
    return list((doc or {}).get("items") or [])


def _template_wire(t: dict[str, Any]) -> dict[str, Any]:
    return {**t, "name": translate(t["name"]) if t.get("builtin") else t["name"]}


@router.get(API + "/planning/templates")
async def list_templates(app: AppState = Depends(state)) -> Any:
    from rtgaia_dosecalc.planning import templates as tp

    users = await _user_templates(app)
    return {
        "templates": [_template_wire(t) for t in [*tp.builtin_templates(), *users]],
        "note": translate(tp.TEMPLATE_NOTE),
    }


def _check_template(body: Any) -> tuple[dict[str, Any] | None, list[str]]:
    from rtgaia_dosecalc.planning import goals as gl

    if not isinstance(body, dict) or not str(body.get("name") or "").strip():
        return None, ["模板要有名稱"]
    out: dict[str, Any] = {"name": str(body["name"]).strip()[:200], "site": str(body.get("site") or "")[:40],
                           "fractionation": str(body.get("fractionation") or "")[:40]}  # fmt: skip
    problems: list[str] = []
    for key in ("goals", "target_goals", "external_goals"):
        rows = body.get(key)
        if rows is None:
            continue
        if not isinstance(rows, list) or len(rows) > planning.MAX_GOALS:
            return None, [f"{key} 的格式不對"]
        checked = []
        for i, g in enumerate(rows):
            goal, why = gl.check_goal(g)
            if goal is None:
                problems += [f"第 {i + 1} 條：{w}" for w in why]
            else:
                d = goal.to_wire()
                d.pop("structure_id", None)
                d.pop("goal_id", None)
                checked.append(d)
        out[key] = checked
    if problems:
        return None, problems
    return out, []


@router.post(API + "/planning/templates", status_code=201)
async def create_template(body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    tpl, problems = _check_template(body)
    if tpl is None:
        raise _reject("BAD_TEMPLATE", problems)
    user = actor(request)
    async with _lock:
        items = await _user_templates(app)
        rec = {**tpl, "template_id": f"dept:{uuid.uuid4().hex[:10]}", "builtin": False, "created_by": user}
        items.append(rec)
        await (await app.settings_store_async()).put(planning.TEMPLATES_KEY, {"items": items}, updated_by=user)
    request.state.audit_detail = {"planning_template": {"action": "create", "template_id": rec["template_id"]}}
    return rec


@router.patch(API + "/planning/templates/{template_id}")
async def update_template(
    template_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)
) -> Any:
    tpl, problems = _check_template(body)
    if tpl is None:
        raise _reject("BAD_TEMPLATE", problems)
    user = actor(request)
    async with _lock:
        items = await _user_templates(app)
        cur = next((x for x in items if x["template_id"] == template_id), None)
        if cur is None:
            raise HTTPException(status_code=404, detail={"code": "NO_TEMPLATE", "template_id": template_id})
        cur.update(tpl)
        await (await app.settings_store_async()).put(planning.TEMPLATES_KEY, {"items": items}, updated_by=user)
    request.state.audit_detail = {"planning_template": {"action": "update", "template_id": template_id}}
    return cur


@router.delete(API + "/planning/templates/{template_id}", status_code=204)
async def delete_template(template_id: str, request: Request, app: AppState = Depends(state)) -> Response:
    user = actor(request)
    async with _lock:
        items = await _user_templates(app)
        rest = [x for x in items if x["template_id"] != template_id]
        if len(rest) == len(items):
            raise HTTPException(status_code=404, detail={"code": "NO_TEMPLATE", "template_id": template_id})
        await (await app.settings_store_async()).put(planning.TEMPLATES_KEY, {"items": rest}, updated_by=user)
    request.state.audit_detail = {"planning_template": {"action": "delete", "template_id": template_id}}
    return Response(status_code=204)


# ── 病例：結構、處方、建議 ────────────────────────────────────────────────────


def _plans(session: Any) -> list[dict[str, Any]]:
    from .routes_plan import plan_beams_cached

    out = []
    for p in session.dataset.plans:
        try:
            info = plan_beams_cached(str(p["path"]))
        except Exception:  # noqa: BLE001 - 讀不到的計畫只是不列處方
            info = {}
        out.append(
            {
                "plan_sop_uid": p.get("sop_instance_uid"),
                "label": p.get("label") or info.get("label") or "",
                "frame_of_reference_uid": p.get("frame_of_reference_uid"),
                "prescription_gy": list(info.get("prescription_gy") or []),
                "fractions": info.get("fractions_planned"),
            }
        )
    return out


@router.get(API + "/studies/{study_id}/planning/context")
async def planning_context(study_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    from rtgaia_dosecalc import beam_models
    from rtgaia_dosecalc.planning import templates as tp

    from .. import beam_model_jobs

    session = _session(app, request, study_id)
    structures = planning.structure_rows(session)
    plans = await run_cpu(lambda: _plans(session))
    users = [u for u in await beam_model_jobs.items(app) if u.get("status") == "active"]
    machines = [
        {"model_id": m["model_id"], "name": m["name"], "demo": bool(m.get("demo")), "energy_mv": m["energy_mv"],
         "fluence_mode": m["fluence_mode"], "mlc_devices": list(m.get("mlc_devices") or []),
         "machines": list(u.get("machines") or []) if u else []}
        for m, u in [*((u["model"], u) for u in users), *((m, None) for m in beam_models.builtin_models())]
    ]  # fmt: skip
    return {
        "machines": machines,
        "structures": structures,
        "plans": [
            {**p, "suggested_prescription": tp.infer_prescription(structures, p["prescription_gy"])} for p in plans
        ],
        "suggested_prescription": tp.infer_prescription(structures, plans[0]["prescription_gy"] if plans else None),
    }


@router.post(API + "/studies/{study_id}/planning/suggest")
async def planning_suggest(
    study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)
) -> Any:
    """`{template_id, prescription?: [{structure_id, dose_gy}], fractions?, plan_sop_uid?}` → 照模板建議的條件（對不到的
    結構列出來）。模板清單在 GET /planning/templates；沒給處方就從計畫與結構名稱推。"""
    from rtgaia_dosecalc.planning import templates as tp

    session = _session(app, request, study_id)
    template = tp.find_template(str(body.get("template_id") or ""), await _user_templates(app))
    if template is None:
        raise HTTPException(status_code=404, detail={"code": "NO_TEMPLATE", "template_id": body.get("template_id")})
    structures = planning.structure_rows(session)
    rx = body.get("prescription")
    if rx is None:
        plans = await run_cpu(lambda: _plans(session))
        plan = next((p for p in plans if p["plan_sop_uid"] == body.get("plan_sop_uid")), plans[0] if plans else None)
        rx = tp.infer_prescription(structures, plan["prescription_gy"] if plan else None)
        fractions = plan["fractions"] if plan else None
    else:
        fractions = body.get("fractions")
    checked, problems = planning.check_goalset({"prescription": rx, "goals": [], "fractions": fractions})
    if checked is None:
        raise _reject("BAD_PRESCRIPTION", problems)
    # 只給 structure_id 的處方（API、Agent）：名稱照病例的結構補上，target 的條件才有結構名稱
    names = {s["structure_id"]: s["name"] for s in structures}
    for p in checked["prescription"]:
        p["name"] = p["name"] or names.get(p["structure_id"], "")
    out = tp.suggest(template, structures, checked["prescription"], checked.get("fractions"))
    for g in out["goals"]:
        g["source"] = translate(g["source"]) if g.get("source") else ""
    return {
        **out,
        "template_name": translate(out["template_name"]) if template.get("builtin") else out["template_name"],
        "fractions": checked["fractions"],
        "problems": [translate(p) for p in out["problems"]],
        "note": translate(out["note"]),
    }


# ── 病例：條件組與情境 ───────────────────────────────────────────────────────


def _item_wire(item: Any, user: str) -> dict[str, Any]:
    return {**item.to_wire(), "mine": item.owner == user}


@router.get(API + "/studies/{study_id}/planning/items")
async def list_items(study_id: str, request: Request, kind: str | None = None, app: AppState = Depends(state)) -> Any:
    session = _session(app, request, study_id)
    store = await app.planning_store_async()
    user = actor(request)
    return {"items": [_item_wire(i, user) for i in await store.list(session.case.case_id, kind)]}


def _check_item(kind: str, body: Any) -> dict[str, Any]:
    if kind not in KINDS:
        raise _reject("BAD_KIND", [f"不認得的種類 {kind}"])
    if kind == "goalset":
        checked, problems = planning.check_goalset(body)
        if checked is None:
            raise _reject("BAD_GOALSET", problems)
        return checked
    if kind == "bnct":
        from ..bnct_jobs import check_plan

        plan, problems = check_plan(body)
        if plan is None:
            raise _reject("BAD_BNCT_PLAN", problems)
        return plan
    if not isinstance(body, dict):
        raise _reject("BAD_SCENARIO", ["情境的格式不對"])
    return body


@router.post(API + "/studies/{study_id}/planning/items", status_code=201)
async def create_item(study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    """存條件組或情境：`{kind: "goalset"|"scenario"|"bnct", name, body}`。條件組的 body：`{prescription: [{structure_id,
    dose_gy}], fractions, goals: [{structure_id, metric, op, value, unit, role, priority, params}]}`；
    metric 是 max、min、mean、dose_at_volume（params.volume、volume_unit）、volume_at_dose（params.dose_gy）、
    geud（params.a）、hi、ci；op 是 <= 或 >=；unit 是 Gy、%Rx（照處方換成 Gy 存）、% 或 cc；
    role 是 constraint 或 objective。
    現成的條件先用 POST …/planning/suggest（模板＋處方）拿。"""
    session = _session(app, request, study_id)
    kind = str(body.get("kind") or "")
    if kind == "goalset" and body.get("body") is None:
        where = "條件組放在 body 欄位：{kind: goalset, name, body: {prescription, goals, fractions}}"
        raise _reject("BAD_GOALSET", [where])
    content = _check_item(kind, body.get("body"))
    marker = _agent_marker(request)
    if marker is not None:
        content["agent"] = marker  # Agent 建的：清單上標出來，「復原這次執行」會刪
    name = str(body.get("name") or "").strip()[:200] or translate("未命名")
    store = await app.planning_store_async()
    if len(await store.list(session.case.case_id)) >= MAX_ITEMS_PER_CASE:
        raise _reject("TOO_MANY", [f"一個病例最多 {MAX_ITEMS_PER_CASE} 筆"])
    user = actor(request)
    saved = await store.put(new_item(session.case.case_id, kind, user, name, content))
    request.state.audit_detail = {"planning_item": {"action": "create", "item_id": saved.item_id, "kind": kind}}
    return _item_wire(saved, user)


async def _own_item(app: AppState, session: Any, item_id: str, request: Request) -> Any:
    store = await app.planning_store_async()
    try:
        item = await store.get(item_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_ITEM", "item_id": item_id}) from exc
    if item.case_id != session.case.case_id:
        raise HTTPException(status_code=404, detail={"code": "NO_ITEM", "item_id": item_id})
    if item.owner != actor(request):
        raise HTTPException(
            status_code=403,
            detail={"code": "NOT_OWNER", "message": translate("只有建立的人能改；可以複製一份成自己的")},
        )
    return store, item


@router.patch(API + "/studies/{study_id}/planning/items/{item_id}")
async def update_item(
    study_id: str, item_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)
) -> Any:
    session = _session(app, request, study_id)
    store, item = await _own_item(app, session, item_id, request)
    if body.get("version") is not None and int(body["version"]) != item.version:
        raise HTTPException(status_code=409, detail={"code": "CHANGED", "message": translate("別處改過了，請重新讀取")})
    if "body" in body:
        was = item.body.get("agent")
        item.body = _check_item(item.kind, body["body"])
        marker = _agent_marker(request)
        if marker is not None:
            item.body["agent"] = marker
        elif was:
            item.body["agent"] = {**was, "human_edited": True}  # Agent 建的、人改過：復原時不替人丟掉
    if "name" in body:
        item.name = str(body.get("name") or "").strip()[:200] or item.name
    try:
        saved = await store.put(item)
    except PlanningChanged as exc:
        raise HTTPException(
            status_code=409, detail={"code": "CHANGED", "message": translate("別處改過了，請重新讀取")}
        ) from exc
    request.state.audit_detail = {"planning_item": {"action": "update", "item_id": item_id, "kind": item.kind}}
    return _item_wire(saved, actor(request))


@router.delete(API + "/studies/{study_id}/planning/items/{item_id}", status_code=204)
async def delete_item(study_id: str, item_id: str, request: Request, app: AppState = Depends(state)) -> Response:
    session = _session(app, request, study_id)
    store, item = await _own_item(app, session, item_id, request)
    await store.delete(item_id)
    request.state.audit_detail = {"planning_item": {"action": "delete", "item_id": item_id, "kind": item.kind}}
    return Response(status_code=204)


# ── 評估 ──────────────────────────────────────────────────────────────────────

MAX_EVALUATE_DOSES = 8


@router.post(API + "/studies/{study_id}/planning/evaluate")
async def planning_evaluate(
    study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)
) -> Any:
    """每份劑量 × 每條條件：值、達成狀態、餘裕。結構經 `readable_structure`（別人的暫存結果看不到）。"""
    from rtgaia_dosecalc.planning import goals as gl

    session = _session(app, request, study_id)
    checked, problems = planning.check_goalset(
        {"goals": body.get("goals") or [], "prescription": body.get("prescription") or []}
    )
    if checked is None:
        raise _reject("BAD_GOALS", problems)
    goals = [gl.check_goal(g)[0] for g in checked["goals"]]
    ids = [str(x) for x in body.get("dose_series_ids") or [] if x]
    if not ids:
        raise _reject("NO_DOSE", ["沒有選劑量"])
    if len(ids) > MAX_EVALUATE_DOSES:
        raise _reject("TOO_MANY_DOSES", [f"一次最多 {MAX_EVALUATE_DOSES} 份劑量"])
    frame = body.get("frame")
    doses = []
    for sid in ids:
        s2, series = readable_dose(app, sid, request)
        if s2 is not session:
            raise HTTPException(status_code=404, detail={"code": "NO_SERIES", "series_id": sid})
        if (why := dose_ops.not_dose_problem(series)) is not None:
            raise _reject("NOT_DOSE", [why])
        if str(series.params.get("units") or "").strip().upper() != "GY":
            raise _reject("DOSE_UNITS_UNSUPPORTED", ["劑量的單位不是 Gy，不做換算"])
        doses.append(series)
    structure_ids = sorted({g.structure_id for g in goals if g and g.structure_id})
    for sid in structure_ids:
        readable_structure(session, sid, frame, request)  # 看不到的整批 404，不默默略過

    def to_primary(for_uid: str) -> np.ndarray:
        fg = next((f for f in session.frame_groups if f.frame_of_reference_uid == for_uid), None)
        return fg.matrix if fg is not None else np.eye(4)

    def work() -> list[dict[str, Any]]:
        out = []
        for series in doses:
            dose = np.asarray(series.image(series.grid, 0), dtype=np.float32)
            if dose.size and np.isfinite(dose).any() and float(np.nanmin(dose)) < 0:
                out.append({"series_id": series.series_id, "error": translate("這是差值（有負值），不評估條件")})
                continue
            sd = planning.structure_doses(
                session, structure_ids, dose, series.grid, to_primary(series.frame_of_reference_uid),
                lambda sid: session.structure(sid, frame),
            )  # fmt: skip
            results = gl.evaluate([g for g in goals if g], sd, planning.dose_volume_fn(dose, series.grid))
            out.append(
                {
                    "series_id": series.series_id,
                    "results": [{**r, "reason": translate(r["reason"]) if r["reason"] else None} for r in results],
                    "summary": gl.summary(results, [g for g in goals if g]),
                }
            )
        return out

    return {"doses": await run_cpu(work)}


# ── 在影像上擺射束 ────────────────────────────────────────────────────────────


@router.post(API + "/studies/{study_id}/planning/beam-setup")
async def planning_beam_setup(
    study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)
) -> Any:
    """`{scenario, prescription}` → 等中心、擺位、SAD、沒寫射束時會用的方向、CT 的病人座標 → primary。"""
    from .. import planning_jobs
    from ..dosecalc_jobs import PrepareError

    session = _session(app, request, study_id)
    rx = [p for p in body.get("prescription") or [] if isinstance(p, dict) and p.get("structure_id")]
    for p in rx:
        readable_structure(session, str(p["structure_id"]), None, request)
    try:
        scenario = planning_jobs.check_scenario(body.get("scenario") or {})
        return await run_cpu(lambda: planning_jobs.beam_setup(session, scenario, rx))
    except PrepareError as exc:
        raise _reject(exc.code, exc.problems) from exc


@router.get(API + "/studies/{study_id}/planning/drr")
async def planning_drr(
    study_id: str,
    request: Request,
    iso: str = Query(..., description="等中心（CT 的病人座標 mm）：x,y,z"),
    gantry: float = Query(..., ge=0.0, le=360.0),
    collimator: float = Query(0.0, ge=-360.0, le=360.0),
    couch: float = Query(0.0, ge=-360.0, le=360.0),
    position: str = Query("HFS"),
    sad: float = Query(1000.0, ge=500.0, le=2000.0),
    ct: str = Query(..., description="CT 的 series_id（`beam-setup` 回的）"),
    size: int = Query(192, ge=64, le=384),
    half: float = Query(150.0, gt=10.0, le=400.0),
    preset: str = Query("high"),
    wc: float = Query(0.5, ge=0.0, le=1.0),
    ww: float = Query(1.0, gt=0.0, le=2.0),
    structure_ids: str = Query("", description="逗號分隔：要投影的結構（最多 12 個）"),
    app: AppState = Depends(state),
) -> Any:
    """還沒最佳化的射束的 BEV：DRR ＋ 結構投影（跟計畫面板的 BEV 同一套）。"""
    from ..drr import DRR_PRESETS, UnsupportedGeometry, check_geometry
    from .routes_plan import BevView, render_bev

    if preset not in DRR_PRESETS:
        raise HTTPException(status_code=422, detail={"code": "BAD_PRESET", "allowed": list(DRR_PRESETS)})
    try:
        iso_mm = [float(v) for v in iso.split(",")]
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "BAD_ISO", "message": "等中心要是三個數字"}) from exc
    if len(iso_mm) != 3:
        raise HTTPException(status_code=422, detail={"code": "BAD_ISO", "message": "等中心要是三個數字"})
    session = _session(app, request, study_id)
    series = next((s for s in session.dataset.image_series if s.series_id == ct and s.modality == "CT"), None)
    if series is None:
        raise HTTPException(status_code=404, detail={"code": "NO_CT", "series_id": ct})
    try:
        check_geometry({}, position)
    except UnsupportedGeometry as exc:
        raise HTTPException(status_code=422, detail={"code": "DRR_UNSUPPORTED_GEOMETRY", "message": str(exc)}) from exc
    ids = [s for s in structure_ids.split(",") if s][:12]
    structures = [readable_structure(session, sid, None, request) for sid in ids]
    fg = next((f for f in session.frame_groups if f.frame_of_reference_uid == series.frame_of_reference_uid), None)
    m = fg.matrix if fg is not None else np.eye(4)
    view = BevView(iso=iso_mm, gantry_deg=gantry % 360.0, collimator_deg=collimator % 360.0, couch_deg=couch % 360.0,
                   position=position, sad_mm=sad, size=size, half_mm=half, preset=preset, wc=wc, ww=ww)  # fmt: skip
    return await run_cpu(lambda: render_bev(session, series, m, view, structures))


# ── 最佳化工作 ────────────────────────────────────────────────────────────────

JOB_KIND = "planning"


@router.post(API + "/studies/{study_id}/planning/jobs", status_code=202)
async def submit_planning(study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    """`{scenario, goalset}`（條件組可以是 `goalset_item_id`）→ `planning` job。
    scenario：`{technique: imrt|vmat|3dcrt|dca|electron|impt,
    arcs: [{start_deg, stop_deg, direction: cw|ccw, collimator_deg}] 或 beams: [{gantry_deg, …}],
    isocenter: plan|target|[x, y, z], machine: {beam_model_id},
    options: {calc_spacing_mm, candidates（可照射的建議數，預設 3）, …}}`；
    不認得的欄位回 422 BAD_SCENARIO（說該放哪裡）。"""
    from .. import beam_model_jobs, planning_jobs
    from ..dosecalc_jobs import PrepareError
    from ..jobs import new_job
    from .routes_ct_calibration import _items as calibration_items

    session = _session(app, request, study_id)
    user = actor(request)
    if body.get("goalset_item_id"):
        store = await app.planning_store_async()
        try:
            item = await store.get(str(body["goalset_item_id"]))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"code": "NO_ITEM"}) from exc
        if item.case_id != session.case.case_id or item.kind != "goalset":
            raise HTTPException(status_code=404, detail={"code": "NO_ITEM"})
        raw = item.body
    else:
        raw = body.get("goalset")
    goalset, problems = planning.check_goalset(raw)
    if goalset is None:
        raise _reject("BAD_GOALSET", problems)
    try:
        scenario = planning_jobs.check_scenario(body.get("scenario") or {})
        calibrations = await calibration_items(app)
        user_models = await beam_model_jobs.items(app)
        inp, summary = await run_cpu(
            lambda: planning_jobs.prepare(
                session, goalset=goalset, scenario=scenario, calibrations=calibrations, user_models=user_models
            )
        )
    except PrepareError as exc:
        raise _reject(exc.code, exc.problems) from exc
    summary["name"] = str(body.get("name") or "").strip()[:200]
    marker = _agent_marker(request)
    if marker is not None:
        summary["agent"] = marker
    request_doc = {"study_id": study_id, "summary": summary, "goalset": goalset, "scenario": scenario}
    job = new_job(session.case.case_id, JOB_KIND, request_doc, requested_by=user)
    work = planning_jobs.new_work_dir(job.job_id)
    job.request["work_dir"] = str(work)
    await run_cpu(inp.write, work / "in")
    await (await app.job_queue_async()).enqueue(job)
    session.case.jobs[job.job_id] = job.to_wire()
    request.state.audit_detail = {"planning": {"job_id": job.job_id, "technique": scenario["technique"]}}
    return _job_row(job)


def _translate_result(res: dict[str, Any]) -> dict[str, Any]:
    out = dict(res)
    out["notes"] = [translate(n) for n in res.get("notes") or []]
    out["anchors"] = [{**a, "label": translate(a["label"])} for a in res.get("anchors") or []]
    out["axes"] = [{**a, "label": translate(a["label"])} for a in res.get("axes") or []]
    out["candidates"] = []
    for c in res.get("candidates") or []:
        c = {**c, "evaluation": [{**e, "reason": translate(e["reason"]) if e.get("reason") else None}
                                 for e in c.get("evaluation") or []]}  # fmt: skip
        if c.get("label"):
            c["label"] = translate(c["label"])
        if isinstance(c.get("electron"), dict):
            c["electron"] = {**c["electron"], "notes": [translate(n) for n in c["electron"].get("notes") or []]}
        if isinstance(c.get("impt"), dict) and isinstance(c["impt"].get("plan_check"), dict):
            pc = c["impt"]["plan_check"]
            c["impt"] = {**c["impt"], "plan_check": {**pc, "fails": [translate(f) for f in pc.get("fails") or []]}}
        if isinstance(c.get("normalization"), dict) and c["normalization"].get("reason"):
            c["normalization"] = {**c["normalization"], "reason": translate(c["normalization"]["reason"])}
        out["candidates"].append(c)
    return out


def _job_row(job: Any) -> dict[str, Any]:
    res = (job.result or {}).get("planning")
    return {
        **job.to_wire(),
        "summary": job.request.get("summary") or {},
        "goalset": job.request.get("goalset") or {},
        "scenario": job.request.get("scenario") or {},
        "loaded": dict(job.request.get("loaded") or {}),
        "progress": (job.result or {}).get("progress") or "",
        "planning": _translate_result(res) if res else None,
    }


@router.get(API + "/studies/{study_id}/planning/jobs")
async def list_planning(study_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    session = _session(app, request, study_id)
    user = actor(request)
    jobs = await (await app.job_queue_async()).list(session.case.case_id, limit=200)
    # 載入的候選劑量是暫存的（伺服器重啟、病例關掉就沒了）：只報還在的
    alive = {s.series_id for s in session.case.derived_doses(user)}
    rows = [_job_row(j) for j in jobs if j.kind == JOB_KIND and j.requested_by == user]
    for r in rows:
        r["loaded"] = {k: v for k, v in r["loaded"].items() if v in alive}
    return {"jobs": rows}


async def _planning_job(app: AppState, session: Any, job_id: str, request: Request) -> Any:
    job = await (await app.job_queue_async()).get(job_id)
    if job is None or job.kind != JOB_KIND or job.case_id != session.case.case_id or job.requested_by != actor(request):
        raise HTTPException(status_code=404, detail={"code": "NO_JOB", "job_id": job_id})
    return job


@router.delete(API + "/studies/{study_id}/planning/jobs/{job_id}", status_code=204)
async def cancel_planning(study_id: str, job_id: str, request: Request, app: AppState = Depends(state)) -> Response:
    """取消還在跑的最佳化。已經結束的回 409 JOB_FINISHED（工作留在清單，不會刪）。"""
    from datetime import UTC, datetime

    from ..jobs import TERMINAL

    session = _session(app, request, study_id)
    job = await _planning_job(app, session, job_id, request)
    if job.status in TERMINAL:
        raise job_finished(job)
    now = datetime.now(UTC).isoformat(timespec="seconds")

    def cancel(fresh: Any) -> bool:
        if fresh.status in TERMINAL:
            return False
        fresh.status, fresh.phase, fresh.error, fresh.finished_at = "failed", "failed", "cancelled", now
        return True

    await app.mutate_job(job_id, cancel)
    request.state.audit_detail = {"planning_cancel": {"job_id": job_id}}
    return Response(status_code=204)


@router.post(API + "/studies/{study_id}/planning/jobs/{job_id}/candidates/{candidate_id}/load", status_code=201)
async def load_candidate(
    study_id: str, job_id: str, candidate_id: str, request: Request, app: AppState = Depends(state)
) -> Any:
    """候選計畫的劑量 → 暫存劑量（只有自己看得到）；標示實驗用與還不能照射（理想通量）。"""
    from pathlib import Path

    from rtgaia_dosecalc.planning.package import read_result
    from rtgaia_geom import Grid

    from .routes_dose_ops import _register_derived, _result_row, register_air_dose
    from .routes_dosecalc import _grid_host

    session = _session(app, request, study_id)
    user = actor(request)
    job = await _planning_job(app, session, job_id, request)
    if job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "message": translate("計算還沒完成")})
    out = Path(job.request["work_dir"]) / "out"
    try:
        res = await run_cpu(lambda: read_result(out))
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=410,
            detail={"code": "RESULT_GONE", "message": translate("計算結果已經不在了（資料目錄被清掉）")},
        ) from exc
    cand = next((c for c in res.get("candidates") or [] if c["candidate_id"] == candidate_id), None)
    if cand is None or not candidate_id.isalnum():
        raise HTTPException(status_code=404, detail={"code": "NO_CANDIDATE", "candidate_id": candidate_id})
    dose = await run_cpu(lambda: np.load(out / candidate_id / "dose.npy"))
    air_file = out / candidate_id / "dose_air.npy"
    air = await run_cpu(lambda: np.load(air_file)) if air_file.exists() else None
    summary = job.request.get("summary") or {}
    ct = session.dataset.series_by_id(summary["ct_series_id"])
    host = _grid_host(ct, Grid.from_wire(res["calc_grid"]))
    from rtgaia_dosecalc.planning import EXPERIMENTAL_LABEL

    warnings = [EXPERIMENTAL_LABEL]
    if not cand.get("deliverable"):
        warnings.append("理想通量：還沒有葉片序列，不能照射")
    if (summary.get("beam_model") or {}).get("demo"):
        warnings.append("用的是示範射束模型：不代表任何實機")
    if not cand.get("feasible", True):
        warnings.append("有硬限制沒有達成（見最佳化的報告）")
    name = summary.get("name") or "RT-Gaia"
    label = f"{name} {candidate_id} ({res.get('engine')})"
    info = {"job_id": job_id, "candidate_id": candidate_id, "engine": res.get("engine"),
            "engine_version": res.get("engine_version"), "beam_model": summary.get("beam_model"),
            "experimental": True, "deliverable": bool(cand.get("deliverable"))}  # fmt: skip
    dose_type = "EFFECTIVE" if cand.get("kind") == "impt" else "PHYSICAL"  # 質子：Gy(RBE)（RBE 1.1）
    leaf = {
        "label": label, "sop_instance_uid": "", "dose_type": dose_type, "summation_type": "PLAN",
        "plan_sop_uids": [summary["plan_sop_uid"]] if summary.get("plan_sop_uid") else [],
        "result_dose_type": dose_type, "computed": info,
    }  # fmt: skip
    extra = {"op": "planning", "a": None, "b": None, "k": None, "planning": info, "beam": None}
    marker = _agent_marker(request)
    if marker is not None:
        extra["agent"] = marker
    air_ref = await register_air_dose(app, session, user, air=air, dose=dose, text=label, grid_series=host, extra=extra)
    series = await _register_derived(
        app, session, user, values=np.ascontiguousarray(dose, dtype=np.float32), node=leaf, text=label,
        grid_series=host, warnings=[translate(w) for w in warnings], registration_sops=[], extra=extra,
        params_override={"summation_type": "PLAN", **({"air_ref": air_ref} if air_ref else {})},
    )  # fmt: skip

    def mark(fresh: Any) -> bool:
        loaded = dict(fresh.request.get("loaded") or {})
        loaded[candidate_id] = series.series_id
        fresh.request["loaded"] = loaded
        return True

    await app.mutate_job(job_id, mark)
    request.state.audit_detail = {"planning_load": {"job_id": job_id, "candidate_id": candidate_id}}
    return {**_result_row(series), "layer_id": f"dose:{series.series_id}"}


@router.post(API + "/studies/{study_id}/planning/jobs/{job_id}/candidates/{candidate_id}/save", status_code=202)
async def save_candidate(
    study_id: str,
    job_id: str,
    candidate_id: str,
    body: dict[str, Any],
    request: Request,
    app: AppState = Depends(state),
) -> Any:
    """可照射的建議計畫 → RTPLAN（實驗用、未核可）。`{purpose: download｜library, anonymize?}`；檔案在 API 行程組好，
    交給匯出 job（下載、匯出紀錄、送到節點、存入資料庫都走 RS／RTDOSE 匯出那一套）。"""
    import hashlib
    import io
    import json
    from pathlib import Path

    import pydicom
    from rtgaia_dosecalc.delivery import Delivery

    from ..jobs import new_job
    from ..rtplan_export import build_rtplan
    from ..rtstruct import read_identity

    session = _session(app, request, study_id)
    user = actor(request)
    job = await _planning_job(app, session, job_id, request)
    if job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "message": translate("計算還沒完成")})
    purpose = body.get("purpose", "download")
    if purpose not in ("download", "library"):
        raise _reject("BAD_PURPOSE", ["purpose 必須是 download 或 library"])
    save_to_library = purpose == "library"
    if save_to_library and not app.library_root:
        raise _reject("NO_LIBRARY", ["沒有設定資料庫目錄，不能存入資料庫"])
    out = Path(job.request["work_dir"]) / "out"
    ion_path = out / candidate_id / "ion_delivery.json"
    ion = candidate_id.isalnum() and ion_path.exists()
    if not candidate_id.isalnum() or not (ion or (out / candidate_id / "delivery.json").exists()):
        raise HTTPException(status_code=404, detail={"code": "NO_DELIVERABLE", "candidate_id": candidate_id,
                                                     "message": translate("這個候選沒有可以照射的計畫")})  # fmt: skip
    if ion:
        from rtgaia_dosecalc.proton.ion_plan import IonDelivery

        delivery = IonDelivery.from_wire(json.loads(ion_path.read_text(encoding="utf-8")))
    else:
        delivery = Delivery.from_wire(json.loads((out / candidate_id / "delivery.json").read_text(encoding="utf-8")))
    summary = job.request.get("summary") or {}
    ct = session.dataset.series_by_id(summary["ct_series_id"])
    want_identity = save_to_library or body.get("anonymize") is False
    identity = None
    if want_identity:
        if not ct.source_path:
            if save_to_library:
                raise _reject("NO_IDENTITY", ["假體沒有真實病人識別，不能存入資料庫"])
        else:
            identity = await asyncio.to_thread(read_identity, ct.source_path)
    goalset = job.request.get("goalset") or {}
    rs_uid = _referenced_structure_set(session, goalset)
    rs_job = None
    if not rs_uid:
        # RT Plan Geometry PATIENT 一定要參照 RTSTRUCT（PS3.3 C.8.8.9.1）：條件用的結構不是同一套匯入的 RTSTRUCT
        # → 把它們匯出成一份新的 RTSTRUCT（同目的、同匿名），計畫參照它
        rs_uid, rs_job = await _export_plan_structures(app, session, goalset, ct, save_to_library=save_to_library,
                                                       anonymize=identity is None, user=user)  # fmt: skip
    name = str(summary.get("name") or "")
    label = f"RTG-{job_id[-6:]}-{candidate_id}"
    extra = f"Job {job_id}, candidate {candidate_id}; beam model {(summary.get('beam_model') or {}).get('name')}"

    def work() -> bytes:
        if ion:
            from ..rt_ion_plan_export import build_rt_ion_plan

            ds = build_rt_ion_plan(
                delivery=delivery, frame_of_reference_uid=ct.frame_of_reference_uid,
                study_uid=str(ct.meta.get("study_instance_uid") or session.dataset.study_id),
                prescription=list(goalset.get("prescription") or []), label=label,
                name=(name or "RT-Gaia suggested IMPT")[:64], identity=identity, operator=user, description_extra=extra,
                structure_set_sop_uid=rs_uid or "",
            )  # fmt: skip
            buf = io.BytesIO()
            ds.save_as(buf, enforce_file_format=True)
            return buf.getvalue()
        ds = build_rtplan(
            delivery=delivery, frame_of_reference_uid=ct.frame_of_reference_uid,
            study_uid=str(ct.meta.get("study_instance_uid") or session.dataset.study_id),
            prescription=list(goalset.get("prescription") or []), label=label,
            name=(name or "RT-Gaia suggested")[:64], identity=identity, operator=user, description_extra=extra,
            structure_set_sop_uid=rs_uid or "",
        )  # fmt: skip
        buf = io.BytesIO()
        ds.save_as(buf, enforce_file_format=True)
        return buf.getvalue()

    data = await run_cpu(work)
    exp = new_job(
        session.case.case_id, "export",
        {"format": "rtplan", "save_to_library": save_to_library, "anonymize": identity is None,
         "derived_text": f"RT-Gaia suggested plan {label} (experimental)", "planning_job": job_id,
         "candidate_id": candidate_id},
        requested_by=user,
    )  # fmt: skip
    back = pydicom.dcmread(io.BytesIO(data), stop_before_pixels=True)
    exp.request["prebuilt_blob_key"] = app.export_blobs_put(exp.job_id, data)
    exp.request["prebuilt_result"] = {
        "result_uid": str(back.SOPInstanceUID), "series_instance_uid": str(back.SeriesInstanceUID),
        "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "anonymized": identity is None,
        "plan_label": label, "derived_text": f"RT-Gaia suggested plan {label} (experimental)",
        "source_patient_id": ct.meta.get("patient_id"),
        **({"patient_id": identity["PatientID"]} if identity is not None else {}),
    }  # fmt: skip
    await (await app.job_queue_async()).enqueue(exp)
    session.case.jobs[exp.job_id] = exp.to_wire()
    dose_job = None
    if save_to_library:
        # 計畫的劑量一起存（參照這份 RTPLAN）：重新開啟病例後就能拿獨立重算跟它比 γ、DVH
        dose_job = await _save_candidate_dose(app, session, job, candidate_id, out, ct, identity, user,
                                              plan_sop=str(back.SOPInstanceUID), label=label,
                                              dose_type="EFFECTIVE" if ion else "PHYSICAL",
                                              plan_sop_class=str(back.SOPClassUID))  # fmt: skip
    request.state.audit_detail = {"planning_save": {"job_id": job_id, "candidate_id": candidate_id, "purpose": purpose}}
    return {"job_id": exp.job_id, "case_id": exp.case_id, "status": exp.status, "plan_label": label,
            **({"dose_job_id": dose_job} if dose_job else {}),
            **({"structure_set_job_id": rs_job} if rs_job else {})}  # fmt: skip


def _goal_structure_ids(goalset: dict[str, Any]) -> list[str]:
    ids = [g.get("structure_id") for g in goalset.get("goals") or []]
    ids += [p.get("structure_id") for p in goalset.get("prescription") or []]
    return [str(x) for x in dict.fromkeys(ids) if x]


async def _export_plan_structures(
    app: AppState, session: Any, goalset: dict[str, Any], ct: Any, *, save_to_library: bool, anonymize: bool, user: str
) -> tuple[str | None, str | None]:
    """條件與處方的結構（計畫 CT 的空間裡的）→ RTSTRUCT 匯出工作，SOP Instance UID 先指定好給計畫參照。
    回 (SOP Instance UID, 工作 id)；沒有結構 → (None, None)。"""
    from ..dicom_uid import new_uid
    from ..jobs import new_job

    ids = []
    for sid in _goal_structure_ids(goalset):
        try:
            st = session.structure(sid)
        except KeyError:
            continue
        if st.frame_of_reference_uid == ct.frame_of_reference_uid:
            ids.append(sid)
    if not ids:
        return None, None
    sop = new_uid()
    exp = new_job(session.case.case_id, "export",
                  {"format": "rtstruct", "structure_ids": ids,
                   "target_frame_of_reference_uid": ct.frame_of_reference_uid, "save_to_library": save_to_library,
                   "anonymize": anonymize, "sop_instance_uid": sop},
                  requested_by=user)  # fmt: skip
    await (await app.job_queue_async()).enqueue(exp)
    session.case.jobs[exp.job_id] = exp.to_wire()
    return sop, str(exp.job_id)


async def _save_candidate_dose(
    app: AppState, session: Any, job: Any, candidate_id: str, out: Any, ct: Any, identity: dict[str, str] | None,
    user: str, *, plan_sop: str, label: str, dose_type: str = "PHYSICAL", plan_sop_class: str = "",
) -> str:  # fmt: skip
    """候選的劑量（計算網格、整個療程 Gy）→ RTDOSE（PLAN、參照剛存的計畫；RT Ion Plan 的 SOP Class 照寫）→
    存入資料庫的匯出工作；回工作 id。"""
    import hashlib
    import io
    from datetime import UTC, datetime

    import pydicom
    from rtgaia_dosecalc.planning.package import read_result
    from rtgaia_geom import Grid

    from ..jobs import new_job
    from ..rtdose_export import build_rtdose

    res = await run_cpu(lambda: read_result(out))
    summary = job.request.get("summary") or {}
    bm = summary.get("beam_model") or {}
    text = (f"RT-Gaia inverse planning {label} (experimental): {res.get('engine')} {res.get('engine_version') or ''}"
            f" | beam model {bm.get('name')}" + (" (demo)" if bm.get("demo") else ""))  # fmt: skip
    date = datetime.now(UTC).strftime("%Y%m%d")

    def work() -> bytes:
        ds = build_rtdose(
            values_kji=np.load(out / candidate_id / "dose.npy").astype(np.float32),
            grid=Grid.from_wire(res["calc_grid"]),
            study_uid=str(ct.meta.get("study_instance_uid") or session.dataset.study_id), dose_type=dose_type,
            summation_type="PLAN", plan_sop_uids=[plan_sop], source_dose_sop_uids=[], registration_sop_uids=[],
            plan_sop_classes={plan_sop: plan_sop_class} if plan_sop_class else None,
            weighted=False, composed=False, derivation_description=text[:1024], dose_comment=label,
            series_description=f"{translate('RT-Gaia 逆向計畫')} {label} {date}"[:64], identity=identity, operator=user,
        )  # fmt: skip
        buf = io.BytesIO()
        ds.save_as(buf, enforce_file_format=True)
        return buf.getvalue()

    data = await run_cpu(work)
    exp = new_job(
        session.case.case_id, "export",
        {"format": "rtdose", "save_to_library": True, "anonymize": identity is None, "derived_text": text,
         "planning_job": job.job_id, "candidate_id": candidate_id},
        requested_by=user,
    )  # fmt: skip
    back = pydicom.dcmread(io.BytesIO(data), stop_before_pixels=True)
    exp.request["prebuilt_blob_key"] = app.export_blobs_put(exp.job_id, data)
    exp.request["prebuilt_result"] = {
        "result_uid": str(back.SOPInstanceUID), "series_instance_uid": str(back.SeriesInstanceUID),
        "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "anonymized": identity is None,
        "derived_text": text, "source_patient_id": ct.meta.get("patient_id"),
        **({"patient_id": identity["PatientID"]} if identity is not None else {}),
    }  # fmt: skip
    await (await app.job_queue_async()).enqueue(exp)
    session.case.jobs[exp.job_id] = exp.to_wire()
    return str(exp.job_id)


def _referenced_structure_set(session: Any, goalset: dict[str, Any]) -> str | None:
    """條件與處方用到的結構都來自同一套匯入的 RTSTRUCT（唯讀、沒改過）→ 它的 SOPInstanceUID；
    來自工作集（畫過、改過）或好幾套 → None（TPS 要自己對結構）。"""
    ids = {g.get("structure_id") for g in goalset.get("goals") or []} | {
        p.get("structure_id") for p in goalset.get("prescription") or []
    }
    sets = set()
    for sid in ids - {None, ""}:
        try:
            sets.add(session.structure(sid).structure_set_id)
        except KeyError:
            continue
    if len(sets) != 1:
        return None
    ss = session.case.structure_set(next(iter(sets)))
    if not ss or ss.get("kind", "import") != "import":
        return None
    return ss.get("sop_instance_uid") or None


def _weights(body: dict[str, Any]) -> dict[str, float]:
    raw = body.get("weights")
    if not isinstance(raw, dict) or not raw or len(raw) > 10:
        raise _reject("BAD_WEIGHTS", ["weights 要是 {錨點: 權重}"])
    out = {}
    for k, v in raw.items():
        try:
            out[str(k)] = max(0.0, float(v))
        except (TypeError, ValueError) as exc:
            raise _reject("BAD_WEIGHTS", ["權重要是數字"]) from exc
    if not any(v > 0 for v in out.values()):
        raise _reject("BAD_WEIGHTS", ["權重都是 0"])
    return out


@router.post(API + "/studies/{study_id}/planning/jobs/{job_id}/navigate")
async def navigate_planning(
    study_id: str, job_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)
) -> Any:
    """錨點的凸組合（`{weights: {f0: 0.5, f1: 0.5}}`）→ 每條條件的值（理想通量、CCCS；即時算）。"""
    from pathlib import Path

    from rtgaia_dosecalc.planning import navigate

    session = _session(app, request, study_id)
    job = await _planning_job(app, session, job_id, request)
    if job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "message": translate("計算還沒完成")})
    weights = _weights(body)
    goalset = job.request.get("goalset") or {}
    goals = list(goalset.get("goals") or [])
    rx = list(goalset.get("prescription") or [])
    try:
        out = await run_cpu(lambda: navigate.evaluate(Path(job.request["work_dir"]), goals, weights, rx))
    except KeyError as exc:
        raise _reject("BAD_WEIGHTS", [str(exc).strip("'\"")]) from exc
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=410,
            detail={"code": "RESULT_GONE", "message": translate("計算結果已經不在了（資料目錄被清掉）")},
        ) from exc
    out["evaluation"] = [
        {**e, "reason": translate(e["reason"]) if e.get("reason") else None} for e in out["evaluation"]
    ]
    return out


@router.post(API + "/studies/{study_id}/planning/jobs/{job_id}/navigate/deliver", status_code=202)
async def deliver_navigated(
    study_id: str, job_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)
) -> Any:
    """導航點 → 新的 `planning` job：錨點的通量依 λ 混合 → 葉片序列、DAO、Monte Carlo（不再做通量最佳化）。"""
    from pathlib import Path

    from .. import planning_jobs
    from ..dosecalc_jobs import PrepareError
    from ..jobs import new_job

    session = _session(app, request, study_id)
    user = actor(request)
    parent = await _planning_job(app, session, job_id, request)
    if parent.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "message": translate("計算還沒完成")})
    weights = _weights(body)
    summary = {**(parent.request.get("summary") or {}), "name": str(body.get("name") or "").strip()[:200],
               "navigated_from": job_id, "weights": weights}  # fmt: skip
    scenario = {**(parent.request.get("scenario") or {}), "navigate": {"from": job_id, "weights": weights}}
    goalset = parent.request.get("goalset") or {}
    req = {"study_id": study_id, "summary": summary, "goalset": goalset, "scenario": scenario}
    job = new_job(session.case.case_id, JOB_KIND, req, requested_by=user)
    work = planning_jobs.new_work_dir(job.job_id)
    job.request["work_dir"] = str(work)
    try:
        await run_cpu(lambda: planning_jobs.navigate_package(Path(parent.request["work_dir"]), work, weights))
    except PrepareError as exc:
        raise _reject(exc.code, exc.problems) from exc
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=410,
            detail={"code": "RESULT_GONE", "message": translate("計算結果已經不在了（資料目錄被清掉）")},
        ) from exc
    await (await app.job_queue_async()).enqueue(job)
    session.case.jobs[job.job_id] = job.to_wire()
    request.state.audit_detail = {"planning_navigate": {"job_id": job.job_id, "from": job_id, "weights": weights}}
    return _job_row(job)


# ── 知識導向計畫（KBP）─────────────────────────────────────────────────────────


@router.get(API + "/planning/kbp/models")
async def list_kbp_models(app: AppState = Depends(state)) -> Any:
    from .. import planning_kbp as kb

    return {"models": [kb.summary(m) for m in await kb.models(app)]}


@router.get(API + "/planning/kbp/candidates")
async def kbp_candidates(app: AppState = Depends(state)) -> Any:
    """資料庫裡可以拿來建模型的病例：RTDOSE → RTPLAN → RTSTRUCT → 影像連得起來的。"""
    from .. import planning_kbp as kb

    try:
        index = await app.library_index_async()
    except KeyError as exc:
        raise _reject("NO_LIBRARY", ["沒有設定資料庫目錄"]) from exc
    return {"cases": kb.candidates(index)}


@router.post(API + "/planning/kbp/models", status_code=202)
async def build_kbp_model(body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    """`{name, dose_uids}` → 建模型的工作（管理者）；完成後存成科部的模型。"""
    from .. import planning_kbp as kb
    from ..jobs import new_job

    name = str(body.get("name") or "").strip()[:120]
    uids = [str(u) for u in body.get("dose_uids") or []]
    if not name:
        raise _reject("BAD_KBP", ["模型要有名稱"])
    if not uids or len(uids) > kb.MAX_CASES:
        MAX_CASES = kb.MAX_CASES
        raise _reject("BAD_KBP", [f"病例要 1–{MAX_CASES} 個"])
    user = actor(request)
    job = new_job("", kb.KIND, {"name": name, "dose_uids": uids, "model_id": kb.new_model_id()}, requested_by=user)
    await (await app.job_queue_async()).enqueue(job)
    request.state.audit_detail = {"planning_kbp": {"action": "build", "job_id": job.job_id, "cases": len(uids)}}
    return {"job_id": job.job_id, "model_id": job.request["model_id"], "status": job.status}


@router.delete(API + "/planning/kbp/models/{model_id}", status_code=204)
async def delete_kbp_model(model_id: str, request: Request, app: AppState = Depends(state)) -> Response:
    from .. import planning_kbp as kb

    async with _lock:
        items = await kb.models(app)
        if not any(m["model_id"] == model_id for m in items):
            raise HTTPException(status_code=404, detail={"code": "NO_KBP_MODEL", "model_id": model_id})
        await kb.save_models(app, [m for m in items if m["model_id"] != model_id], actor(request))
    request.state.audit_detail = {"planning_kbp": {"action": "delete", "model_id": model_id}}
    return Response(status_code=204)


@router.post(API + "/studies/{study_id}/planning/kbp/predict")
async def kbp_predict(study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    """`{model_id, rx_gy, fractions?}` → 每個器官（TG-263 名稱對得上模型的）做得到的劑量與建議的目標（實驗用）。
    有分次就只比同一類分次的病例；target 比這個病例小太多的病例不當依據（`rtgaia_dosecalc.planning.kbp`）。"""
    from .. import planning_kbp as kb

    session = _session(app, request, study_id)
    model = next((m for m in await kb.models(app) if m["model_id"] == body.get("model_id")), None)
    if model is None:
        raise HTTPException(status_code=404, detail={"code": "NO_KBP_MODEL", "model_id": body.get("model_id")})
    try:
        rx = float(body.get("rx_gy"))
    except (TypeError, ValueError) as exc:
        raise _reject("NO_PRESCRIPTION", ["要有處方劑量"]) from exc
    if not 0 < rx < 200:
        raise _reject("NO_PRESCRIPTION", ["要有處方劑量"])
    try:
        fx = body.get("fractions")
        fractions = int(fx) if isinstance(fx, (int, float)) and fx > 0 else None
        out = await run_cpu(lambda: kb.predict(model, kb.session_items(session), rx, fractions))
    except kb.KbpError as exc:
        raise _reject(exc.code, exc.problems) from exc
    out["goals"] = [{**g, "source": translate(g["source"])} for g in out["goals"]]
    return {**out, "model": kb.summary(model)}
