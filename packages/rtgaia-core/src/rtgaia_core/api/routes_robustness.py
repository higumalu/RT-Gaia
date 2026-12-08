"""劑量計算工作的穩健性評估（送算時帶 `robustness`，引擎算好每個情境的劑量）。

* `POST /studies/{study_id}/dosecalc/{job_id}/robustness`      ：`{goals?, prescription?, goalset_id?,
  structure_ids?, serial_structure_ids?, prescription_gy?}` → 評估（每個情境的條件、情境通過率、DVH 帶、逐體素
  最小／最大的指標、最差情境、EPTN 報告表）；結果存在工作裡
* `GET  /studies/{study_id}/dosecalc/{job_id}/robustness`      ：最近一次的評估
* `POST /studies/{study_id}/dosecalc/{job_id}/robustness/load` ：`{kind: voxel_min|voxel_max|worst|scenario, index?}`
  → 暫存劑量（跟「載入結果」同一套，只有自己看得到）

條件的來源依序：請求帶的 `goals` → `goalset_id` → 病例裡最近的條件組（自己的優先）→ 預設（每個有處方的靶區
D98 ≥ 95%、D2 ≤ 107%）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request

from .. import planning
from .. import robustness as rb
from ..i18n import localized_route_class, translate
from ..limits import run_cpu
from .deps import API, AppState, actor, readable_structure, state
from .routes_dosecalc import PROTON_INFO_KEYS, _grid_host, _job, _reject, _session, dose_type_label, result_dose_type

router = APIRouter(route_class=localized_route_class())
LOAD_KINDS = ("voxel_min", "voxel_max", "worst", "scenario")
NOT_WITH = ("model_sensitivity", "decompose", "deformable")


def attach_spec(raw: Any, inp: Any, summary: dict[str, Any]) -> None:
    """送算時的 `robustness` → 檢查 → 放進計算封包的選項與工作摘要（不合理 → 422）。"""
    spec, problems = rb.check_spec(raw, proton=inp.engine == "proton")
    if spec is None:
        raise _reject("BAD_ROBUSTNESS", problems)
    clash = [k for k in NOT_WITH if inp.options.get(k)]
    if clash:
        raise _reject("BAD_ROBUSTNESS", [f"穩健性情境不能跟 {', '.join(clash)} 一起算"])
    inp.options["robustness"] = spec
    summary["robustness"] = spec


def _out(job: Any) -> Path:
    return Path(job.request["work_dir"]) / "out"


def _dose_grid(job: Any) -> Any:
    from rtgaia_geom import Grid

    doc = json.loads((Path(job.request["work_dir"]) / "in" / "input.json").read_text(encoding="utf-8"))
    return Grid.from_wire(doc["dose_grid"])


async def _done_job(app: AppState, session: Any, job_id: str, request: Request) -> tuple[Any, dict[str, Any]]:
    from rtgaia_dosecalc import robustness as engine_rb

    job = await _job(app, session, job_id, request)
    if job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "message": translate("計算還沒完成")})
    doc = await run_cpu(engine_rb.read, _out(job))
    if doc is None:
        raise HTTPException(status_code=409, detail={"code": "NO_SCENARIOS",
                                                     "message": translate("這個劑量計算沒有算穩健性情境")})  # fmt: skip
    return job, doc


async def _goals(app: AppState, session: Any, body: dict[str, Any], request: Request,
                 rows: list[dict[str, Any]], plan_rx: float | None) -> tuple[list[Any], str]:  # fmt: skip
    """條件與來源（`request`／`goalset:<名稱>`／`default`）。"""
    if body.get("goals") is not None:
        checked, problems = planning.check_goalset({"goals": body.get("goals") or [],
                                                    "prescription": body.get("prescription") or []})  # fmt: skip
        if checked is None:
            raise _reject("BAD_GOALS", problems)
        return rb.resolve_goals(checked), "request"
    store = await app.planning_store_async()
    items = await store.list(session.case.case_id, "goalset")
    gid = body.get("goalset_id")
    if gid:
        item = next((i for i in items if i.item_id == gid), None)
        if item is None:
            raise HTTPException(status_code=404, detail={"code": "NO_ITEM", "item_id": gid})
    else:
        user = actor(request)
        mine = [i for i in items if i.owner == user]
        pool = mine or items
        item = max(pool, key=lambda i: i.updated_at or i.created_at) if pool else None
    if item is not None:
        goals = rb.resolve_goals(item.body)
        if goals:
            return goals, f"goalset:{item.name}"
    rx_in = body.get("prescription_gy")
    rx = float(rx_in) if isinstance(rx_in, int | float) and not isinstance(rx_in, bool) and rx_in > 0 else plan_rx
    targets = []
    for r in rows:
        if r["role"] != "target":
            continue
        dose = r.get("dose_in_name_gy") or rx
        if dose:
            targets.append((r["structure_id"], r["name"], float(dose)))
    return rb.default_goals(targets), "default"


def _plan_rx(session: Any, plan_sop: str) -> float | None:
    from .routes_plan import plan_beams_cached

    for p in session.dataset.plans:
        if str(p.get("sop_instance_uid") or "") != plan_sop:
            continue
        try:
            rx = [float(x) for x in plan_beams_cached(str(p["path"])).get("prescription_gy") or [] if x]
        except Exception:  # noqa: BLE001 - 讀不到處方就只用結構名稱裡的
            return None
        return max(rx) if rx else None
    return None


@router.post(API + "/studies/{study_id}/dosecalc/{job_id}/robustness")
async def evaluate_robustness(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                              app: AppState = Depends(state)) -> Any:  # fmt: skip
    from rtgaia_dosecalc import robustness as engine_rb

    from ..dosecalc_report import role_of

    session = _session(app, request, study_id)
    job, doc = await _done_job(app, session, job_id, request)
    grid = await run_cpu(_dose_grid, job)
    rows = []
    for r in planning.structure_rows(session):
        role = role_of(r)
        if role is not None:
            rows.append({**r, "role": role})
    explicit_ids = body.get("structure_ids")
    serial_ids = body.get("serial_structure_ids")
    if explicit_ids is not None and (not isinstance(explicit_ids, list) or len(explicit_ids) > rb.MAX_STRUCTURES):
        raise _reject("BAD_STRUCTURES", [f"structure_ids 要是最多 {rb.MAX_STRUCTURES} 個結構 id"])
    if serial_ids is not None and not isinstance(serial_ids, list):
        raise _reject("BAD_STRUCTURES", ["serial_structure_ids 要是結構 id 的清單"])
    summary = job.request.get("summary") or {}
    plan_rx = await run_cpu(_plan_rx, session, str(summary.get("plan_sop_uid") or ""))
    goals, source = await _goals(app, session, body, request, rows, plan_rx)
    wanted = {str(x) for x in explicit_ids} if explicit_ids is not None else None
    goal_ids = {g.structure_id for g in goals}
    # 身體只在有條件用到時才列（體素多、取樣慢）
    pick = [r for r in rows if r["structure_id"] in goal_ids
            or (r["role"] != "body" and (wanted is None or r["structure_id"] in wanted))]  # fmt: skip
    pick.sort(key=lambda r: (r["structure_id"] not in goal_ids, r["role"] != "target"))
    serial = {str(x) for x in serial_ids} if serial_ids is not None else None
    objs: dict[str, Any] = {}
    structures = []
    for r in pick[: rb.MAX_STRUCTURES]:
        try:
            objs[r["structure_id"]] = readable_structure(session, r["structure_id"], None, request)
        except HTTPException:
            continue  # 看不到的（別人的暫存結果）不列
        structures.append({"structure_id": r["structure_id"], "name": r["name"],
                           "role": "target" if r["role"] == "target" else "oar",
                           "serial": r["role"] == "oar" and rb.is_serial(r, serial), "color_rgb": r.get("color_rgb"),
                           "roi_type": r.get("roi_type")})  # fmt: skip
    goals = [g for g in goals if g.structure_id in objs]
    fg = next((f for f in session.frame_groups if f.frame_of_reference_uid == grid.frame_of_reference_uid), None)
    to_p = fg.matrix if fg is not None else np.eye(4)
    out = _out(job)
    sids = [s["structure_id"] for s in structures]

    def work() -> dict[str, Any]:
        def sample(dose: np.ndarray) -> dict[str, Any]:
            return planning.structure_doses(session, sids, dose, grid, to_p, lambda sid: objs[sid])

        noise_doc = doc.get("noise") or {}
        files = noise_doc.get("files") or {}
        noise = None
        if files.get("sigma_difference"):
            noise = {"sigma_difference": np.load(out / files["sigma_difference"]),
                     "sigma_nominal": np.load(out / files["sigma_nominal"]) if files.get("sigma_nominal") else None,
                     "extreme_factor": noise_doc.get("extreme_factor")}  # fmt: skip
            if noise["sigma_nominal"] is None:
                noise["sigma_nominal"] = np.zeros_like(noise["sigma_difference"])
        rep = rb.evaluate(
            scenarios=doc["scenarios"], load=lambda row: engine_rb.load_dose(out, row),
            voxel_min=np.load(out / doc["voxel_min"]), voxel_max=np.load(out / doc["voxel_max"]), sample=sample,
            structures=structures, goals=goals, dose_volume=lambda d: planning.dose_volume_fn(d, grid),
            goals_source=source, noise=noise,
        )  # fmt: skip
        rep["noise"] = {k: v for k, v in noise_doc.items() if k != "files"} or None
        rep["spec"] = doc.get("spec")
        rep["histories_per_scenario"] = doc.get("histories_per_scenario")
        rep["correlated_sampling"] = doc.get("correlated_sampling")
        return rep

    report = await run_cpu(work)
    report["job_id"] = job_id
    report["generated_by"] = actor(request)

    def store(fresh: Any) -> bool:
        fresh.request["robustness"] = report
        return True

    await app.mutate_job(job_id, store)
    request.state.audit_detail = {"dosecalc_robustness": {"job_id": job_id, "pass_rate": report["pass_rate"]}}
    return report


@router.get(API + "/studies/{study_id}/dosecalc/{job_id}/robustness")
async def get_robustness(study_id: str, job_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    session = _session(app, request, study_id)
    job = await _job(app, session, job_id, request)
    report = job.request.get("robustness")
    if not report:
        raise HTTPException(status_code=404, detail={"code": "NO_ROBUSTNESS",
                                                     "message": translate("還沒有穩健性評估")})  # fmt: skip
    return report


LOAD_TEXT = {"voxel_min": "robust voxel-min", "voxel_max": "robust voxel-max"}
LOAD_WARNING = {
    "voxel_min": "逐體素最小：每個體素取所有情境裡最低的劑量，不是實際會發生的劑量分佈（評估 CTV 覆蓋用）",
    "voxel_max": "逐體素最大：每個體素取所有情境裡最高的劑量，不是實際會發生的劑量分佈（評估熱點與串聯器官用）",
}


@router.post(API + "/studies/{study_id}/dosecalc/{job_id}/robustness/load", status_code=201)
async def load_robustness(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                          app: AppState = Depends(state)) -> Any:  # fmt: skip
    from rtgaia_dosecalc import robustness as engine_rb

    from .routes_dose_ops import _register_derived, _result_row

    session = _session(app, request, study_id)
    job, doc = await _done_job(app, session, job_id, request)
    kind = body.get("kind")
    if kind not in LOAD_KINDS:
        raise _reject("BAD_KIND", [f"kind 要是 {' / '.join(LOAD_KINDS)}"])
    out = _out(job)
    rows = {int(r["index"]): r for r in doc["scenarios"]}
    warnings: list[str] = []
    if kind in LOAD_TEXT:
        path = out / doc[kind]
        values = await run_cpu(lambda: np.load(path).astype(np.float32))
        text_kind = LOAD_TEXT[kind]
        warnings.append(LOAD_WARNING[kind])
    else:
        if kind == "worst":
            worst = (job.request.get("robustness") or {}).get("worst_scenario")
            if not worst:
                raise HTTPException(status_code=409, detail={"code": "NO_ROBUSTNESS",
                                                             "message": translate("還沒有穩健性評估")})  # fmt: skip
            index = int(worst["index"])
        else:
            index = body.get("index")
            if isinstance(index, bool) or not isinstance(index, int) or index not in rows:
                raise _reject("BAD_INDEX", ["index 要是情境的編號"])
        row = rows[index]
        values = await run_cpu(engine_rb.load_dose, out, row)
        text_kind = f"scenario {index} ({row.get('label')})" + (" worst" if kind == "worst" else "")
    summary = job.request.get("summary") or {}
    try:
        result_info = json.loads((out / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        result_info = {}
    # DoseType 與名稱照標稱的載入（質子 Gy(RBE) ＝ EFFECTIVE）
    dose_type = result_dose_type(summary, result_info)
    grid = await run_cpu(_dose_grid, job)
    ct = session.dataset.series_by_id(summary["ct_series_id"])
    host = _grid_host(ct, grid)
    label = f"{summary.get('plan_label') or 'plan'} {summary.get('engine') or ''}".rstrip()
    label = f"{label}{dose_type_label(summary, result_info)} {text_kind}"
    proton = summary.get("particle") == "proton"
    info = {"job_id": job_id, "engine": result_info.get("engine"), "robustness": kind, "spec": doc.get("spec"),
            **({k: result_info.get(k) for k in PROTON_INFO_KEYS if k != "letd"} if proton else {})}  # fmt: skip
    leaf = {"label": label, "sop_instance_uid": "", "dose_type": dose_type, "summation_type": "PLAN",
            "plan_sop_uids": [summary.get("plan_sop_uid")], "result_dose_type": dose_type,
            "computed": info}  # fmt: skip
    series = await _register_derived(
        app, session, actor(request), values=np.ascontiguousarray(values, dtype=np.float32), node=leaf, text=label,
        grid_series=host, warnings=warnings, registration_sops=[],
        extra={"op": "dosecalc", "a": None, "b": None, "k": None, "dosecalc": info, "beam": None},
        params_override={"summation_type": "PLAN"},
    )  # fmt: skip
    request.state.audit_detail = {"dosecalc_robustness_load": {"job_id": job_id, "kind": kind,
                                                               "series": series.series_id}}  # fmt: skip
    return {"results": [{**_result_row(series), "layer_id": f"dose:{series.series_id}"}]}
