"""劑量計算結果的評估（質子為主）：結構的 LET 統計、驗證 CT（當日影像）重算的重新計畫觸發。

* `GET  /studies/{study_id}/dosecalc/replan-templates`      ：內建的觸發範本 ＋ 這個病例的結構角色建議
* `POST /studies/{study_id}/dosecalc/{job_id}/let-stats`    ：`{dose_threshold_gy?}` → 每個結構的 LETd 統計與 LVH
  （質子結果才有 LETd）；存在工作裡（`let_stats`）
* `POST /studies/{study_id}/dosecalc/{job_id}/triggers`     ：`{template_id, reference?, roles?, prescription_gy?}` →
  重算的劑量 vs 原計畫的劑量照範本判定；存在工作裡（`triggers`）

`reference`：`auto`（預設：同一份計畫、算在計畫 CT 上、最近完成的劑量計算；沒有就用 TPS 劑量）、`tps`，或另一個
劑量計算工作的 id。形變配準的工作用「映回計畫解剖」的劑量配計畫的結構；剛性的直接用當天的劑量配計畫的結構。
"""

from __future__ import annotations

from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request

from .. import dosecalc_jobs
from .. import replan_triggers as rt
from ..i18n import localized_route_class, translate
from ..limits import run_cpu
from .deps import API, AppState, actor, state
from .routes_dosecalc import KIND, _job, _reject, _session

router = APIRouter(route_class=localized_route_class())
MAX_STRUCTURES = 80
REFERENCE_SEARCH_LIMIT = 200


def _to_primary(session: Any, for_uid: str) -> np.ndarray:
    fg = next((f for f in session.frame_groups if f.frame_of_reference_uid == for_uid), None)
    return fg.matrix if fg is not None else np.eye(4)


def _plan_rows(session: Any, for_uid: str | None) -> list[dict[str, Any]]:
    """計畫空間裡的結構（不含形變配準傳到當天的「(DIR)」結構）。"""
    from .. import planning as pl

    rows = [r for r in pl.structure_rows(session) if not str(r.get("name") or "").endswith("(DIR)")]
    return [r for r in rows if for_uid is None or r.get("frame_of_reference_uid") in (None, for_uid)]


def _targets(session: Any, request: Request, rows: list[dict[str, Any]]) -> list[Any]:
    from ..dvh import DvhTarget
    from .deps import readable_structure

    out = []
    for r in rows[:MAX_STRUCTURES]:
        try:
            st = readable_structure(session, r["structure_id"], None, request)
        except Exception:  # noqa: BLE001 - 帶時間軸的、看不到的：不列
            continue
        out.append(DvhTarget(structure_id=st.structure_id, name=st.name, color_rgb=st.color_rgb, block=st.block,
                             offset_ijk=tuple(int(v) for v in st.offset_ijk),  # type: ignore[arg-type]
                             grid=session.mask_grid_for(st.frame_of_reference_uid).grid,
                             to_primary=_to_primary(session, st.frame_of_reference_uid)))  # fmt: skip
    return out


def _plan_rx(session: Any, job: Any) -> float | None:
    """計畫的處方（Gy，全部分次）：RT Ion Plan 的 TargetPrescriptionDose（最大的那個）；沒有 → None。"""
    summary = job.request.get("summary") or {}
    try:
        inp = dosecalc_jobs.CalcInput.read(job.request["work_dir"] + "/in")
        raw = (inp.options.get("ion_delivery") or {}).get("prescription_gy") or []
    except FileNotFoundError:
        raw = []
    if not raw:
        plan = next((p for p in session.dataset.plans
                     if str(p.get("sop_instance_uid") or "") == summary.get("plan_sop_uid")), None)  # fmt: skip
        raw = (plan or {}).get("prescription_gy") or []
    vals = [float(x) for x in raw if isinstance(x, int | float) and x > 0]
    return max(vals) if vals else None


@router.get(API + "/studies/{study_id}/dosecalc/replan-templates")
async def replan_templates(study_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    session = _session(app, request, study_id)
    rows = _plan_rows(session, None)
    return {
        "templates": rt.TEMPLATES,
        "roles": rt.suggest_roles(rows, None),
        "structures": [{k: r.get(k) for k in ("structure_id", "name", "roi_type", "standard_name",
                                              "frame_of_reference_uid", "dose_in_name_gy")} for r in rows],
    }  # fmt: skip


def _read(session: Any, job: Any) -> tuple[Any, Any]:
    """結果（只在身體與體外的實體物件報劑量，同載入）與輸入。"""
    try:
        res, inp = dosecalc_jobs.read_result(job), dosecalc_jobs.CalcInput.read(job.request["work_dir"] + "/in")
        return dosecalc_jobs.reported(session, job.request.get("summary") or {}, inp.dose_grid, res), inp
    except FileNotFoundError as exc:
        gone = translate("計算結果已經不在了（資料目錄被清掉）")
        raise HTTPException(status_code=410, detail={"code": "RESULT_GONE", "message": gone}) from exc


def _done(job: Any) -> None:
    if job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "message": translate("計算還沒完成")})


@router.post(API + "/studies/{study_id}/dosecalc/{job_id}/let-stats")
async def let_stats(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                    app: AppState = Depends(state)) -> Any:  # fmt: skip
    from .. import dosecalc_report as rep
    from .. import let_stats as ls
    from .. import planning as pl

    session = _session(app, request, study_id)
    job = await _job(app, session, job_id, request)
    _done(job)
    thr = body.get("dose_threshold_gy")
    if thr is not None and (isinstance(thr, bool) or not isinstance(thr, int | float) or not 0 <= float(thr) <= 500):
        raise _reject("BAD_THRESHOLD", ["dose_threshold_gy 要是 0–500 的數字"])
    res, inp = await run_cpu(_read, session, job)
    if res.letd_kev_um is None:
        raise _reject("NO_LETD", ["這個結果沒有 LETd（只有質子的劑量計算有）"])
    grid = inp.dose_grid
    rows = [(r, rep.role_of(r)) for r in pl.structure_rows(session)]
    rows = [(r, role) for r, role in rows if role is not None]
    rows.sort(key=lambda x: {"target": 0, "body": 2}.get(x[1], 1))
    targets = _targets(session, request, [r for r, _ in rows])
    roles = {r["structure_id"]: role for r, role in rows}
    to_p = _to_primary(session, grid.frame_of_reference_uid)
    out = await run_cpu(lambda: ls.compute(dose=res.dose_gy, letd=res.letd_kev_um, grid=grid, to_primary=to_p,
                                           structures=[(t, roles[t.structure_id]) for t in targets],
                                           threshold_gy=None if thr is None else float(thr)))  # fmt: skip
    out["job_id"] = job_id
    out["definition"] = (res.info.get("letd") or {}).get("definition")
    out["generated_at"] = rt.now()

    def store(fresh: Any) -> bool:
        fresh.request["let_stats"] = out
        return True

    await app.mutate_job(job_id, store)
    request.state.audit_detail = {"dosecalc_let_stats": {"job_id": job_id}}
    return out


async def _reference(app: AppState, session: Any, job: Any, ref: str) -> dict[str, Any]:
    """原計畫的劑量：`auto`／`tps`／工作 id → `{kind, values, grid, label, job_id?, series_id?}`。"""
    summary = job.request.get("summary") or {}
    plan_sop = summary.get("plan_sop_uid")
    if ref not in ("auto", "tps"):
        other = await (await app.job_queue_async()).get(ref)
        if other is None or other.kind != KIND or other.case_id != session.case.case_id or other.status != "done":
            raise _reject("BAD_REFERENCE", ["reference 要是 auto、tps 或這個病例裡完成的劑量計算工作"])
        if (other.request.get("summary") or {}).get("plan_sop_uid") != plan_sop or other.job_id == job.job_id:
            raise _reject("BAD_REFERENCE", ["參考的劑量計算要是同一份計畫的另一個工作"])
        res, inp = await run_cpu(_read, session, other)
        label = f"{summary.get('plan_label') or 'plan'} {res.info.get('engine')} ({other.job_id[:8]})"
        return {"kind": "job", "job_id": other.job_id, "values": res.dose_gy, "grid": inp.dose_grid, "label": label}
    if ref == "auto":
        jobs = await (await app.job_queue_async()).list(session.case.case_id, limit=REFERENCE_SEARCH_LIMIT)
        cands = [j for j in jobs if j.kind == KIND and j.status == "done" and j.job_id != job.job_id
                 and (j.request.get("summary") or {}).get("plan_sop_uid") == plan_sop
                 and not (j.request.get("summary") or {}).get("daily_image")
                 and (j.request.get("summary") or {}).get("particle") == summary.get("particle")]  # fmt: skip
        cands.sort(key=lambda j: str(j.finished_at or j.requested_at or ""), reverse=True)
        for c in cands:
            try:
                return await _reference(app, session, job, c.job_id)
            except HTTPException:
                continue
    tps_id = summary.get("tps_dose_series_id")
    tps = session.dataset.series_by_id(tps_id) if tps_id else None
    if tps is None:
        raise _reject("NO_REFERENCE", ["沒有原計畫的劑量可以比：先在計畫 CT 上算一次，或載入 TPS 劑量"])
    values = await run_cpu(lambda: np.asarray(tps.image(tps.grid, 0), dtype=np.float32))
    return {"kind": "tps", "series_id": tps.series_id, "values": values, "grid": tps.grid,
            "label": str((tps.meta or {}).get("series_description") or "TPS dose")}  # fmt: skip


@router.post(API + "/studies/{study_id}/dosecalc/{job_id}/triggers")
async def replan_triggers(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                          app: AppState = Depends(state)) -> Any:  # fmt: skip
    from ..dvh import PARTIAL_TOLERANCE, sample_dose_for_target

    session = _session(app, request, study_id)
    job = await _job(app, session, job_id, request)
    _done(job)
    tpl = rt.template(str(body.get("template_id") or ""))
    if tpl is None:
        raise _reject("BAD_TEMPLATE", [f"template_id 要是 {'、'.join(rt.TEMPLATE_IDS)}"])
    user_roles, problems = rt.check_roles(body.get("roles"))
    if user_roles is None:
        raise _reject("BAD_ROLES", problems)
    rx_in = body.get("prescription_gy")
    if rx_in is not None and (isinstance(rx_in, bool) or not isinstance(rx_in, int | float) or not 0 < rx_in <= 200):
        raise _reject("BAD_PRESCRIPTION", ["prescription_gy 要是 0–200 的數字"])
    ref_key = body.get("reference", "auto")
    if not isinstance(ref_key, str) or not ref_key:
        raise _reject("BAD_REFERENCE", ["reference 要是 auto、tps 或這個病例裡完成的劑量計算工作"])
    summary = job.request.get("summary") or {}
    res, inp = await run_cpu(_read, session, job)
    grid = inp.dose_grid
    reference = await _reference(app, session, job, ref_key)
    dvf = await run_cpu(dosecalc_jobs.read_dvf, job)
    verif = res.dose_gy
    method = "planning_ct" if not summary.get("daily_image") else "rigid"
    if dvf is not None:
        verif = await run_cpu(dosecalc_jobs.map_to_plan_anatomy, res.dose_gy, grid, *dvf)
        method = "dir"
    plan_rx = float(rx_in) if rx_in is not None else _plan_rx(session, job)
    for_uid = grid.frame_of_reference_uid
    rows = _plan_rows(session, for_uid)
    roles = rt.merge_roles(rt.suggest_roles(rows, plan_rx), user_roles)
    wanted = [r for r in rows if (roles.get(r["structure_id"]) or {}).get("role") in ("target", "oar")]
    targets = _targets(session, request, wanted)
    calc_p = _to_primary(session, for_uid)
    ref_p = _to_primary(session, reference["grid"].frame_of_reference_uid)

    def work() -> list[dict[str, Any]]:
        out = []
        for t in targets:
            rx = (roles.get(t.structure_id) or {}).get("rx_gy") or plan_rx
            cc = t.grid.voxel_volume_mm3 / 1000.0
            vn, inn = sample_dose_for_target(t, np.asarray(reference["values"], dtype=np.float32), reference["grid"],
                                             ref_p)  # fmt: skip
            vv, inv = sample_dose_for_target(t, np.asarray(verif, dtype=np.float32), grid, calc_p)
            partial = bool(inn.size and (1 - inn.mean() > PARTIAL_TOLERANCE or 1 - inv.mean() > PARTIAL_TOLERANCE))
            out.append({"structure_id": t.structure_id, "name": t.name, "partial": partial,
                        "nominal": rt.metrics(vn[inn], cc, rx),
                        "verification": rt.metrics(vv[inv], cc, rx)})  # fmt: skip
        return out

    structures = await run_cpu(work)
    ev = rt.evaluate(tpl, structures, roles, plan_rx)
    notes = []
    if method == "planning_ct":
        notes.append("這個劑量計算是算在計畫 CT 上：觸發範本是給驗證 CT／當日影像的重算用的")
    if method == "rigid":
        notes.append("剛性對位：計畫的結構直接套在當天的劑量上（解剖變了，結構沒跟著變）")
    if method == "dir":
        notes.append("形變配準：當天的劑量映回計畫的解剖再配計畫的結構（DIR 的誤差直接進到結果）")
    if (summary.get("beam_model") or {}).get("demo"):
        notes.append("用的是示範射束模型：判定只供流程示範")
    if reference["kind"] == "tps":
        notes.append("原計畫的劑量是 TPS 劑量（不同引擎）：引擎之間的差異也算進變化裡")
    if plan_rx is None:
        notes.append("不知道處方：對處方的條件沒有評估（可以填處方再評估）")
    out = {
        "format_version": 1,
        "generated_at": rt.now(),
        "generated_by": actor(request),
        "job_id": job_id,
        "template": {k: tpl[k] for k in ("template_id", "name", "reference")},
        "criteria": tpl["criteria"],
        "reference": {k: v for k, v in reference.items() if k not in ("values", "grid")},
        "method": method,
        "prescription_gy": plan_rx,
        "roles": {s["structure_id"]: roles.get(s["structure_id"]) for s in structures},
        "structures": structures,
        **ev,
        "notes": notes,
    }

    def store(fresh: Any) -> bool:
        fresh.request["triggers"] = out
        return True

    await app.mutate_job(job_id, store)
    request.state.audit_detail = {"dosecalc_triggers": {"job_id": job_id, "template": tpl["template_id"],
                                                        "overall": ev["overall"]}}  # fmt: skip
    return localize(out)


def localize(ev: dict[str, Any]) -> dict[str, Any]:
    return {**ev, "notes": [translate(str(n)) for n in ev.get("notes") or []]}
