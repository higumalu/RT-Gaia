"""BNCT（研究用）：參數組、引擎、計畫的計算工作、照射當天的重算、載入劑量、匯出 RTDOSE 與報告。

* `GET    /bnct/parameter-sets`                           ：內建的 CBE／RBE 參數組（附來源）與預設的一組
* `GET    /bnct/engines`                                  ：輸運引擎（合成的示範分量圖；之後的 Geant4 引擎）
* `GET    /studies/{study_id}/bnct/context`               ：結構（含猜的組織類別、是不是 target）
* `POST   /studies/{study_id}/bnct/boron`                 ：`{boron}` → 有效血硼（含曲線、說明）
* `POST   /studies/{study_id}/bnct/directions`            ：`{plan}` → 候選射束方向的排序（快速估計）
* `POST   /studies/{study_id}/bnct/jobs`                  ：`{name, plan | plan_item_id}` → `bnct` job
* `GET    /studies/{study_id}/bnct/jobs`                  ：自己的工作與結果摘要
* `DELETE /studies/{study_id}/bnct/jobs/{job_id}`         ：取消
* `POST   /studies/{study_id}/bnct/jobs/{job_id}/evaluate`：覆寫（當天的血硼、參數組、照射量…）→ 只重算後處理
* `POST   /studies/{study_id}/bnct/jobs/{job_id}/load`    ：（可帶覆寫）→ 加權劑量、各分量、物理劑量、不確定度
  載成暫存劑量
* `POST   /studies/{study_id}/bnct/jobs/{job_id}/export`  ：`{component, anonymize, overrides}` → RTDOSE（匯出工作）
* `GET    /studies/{study_id}/bnct/jobs/{job_id}/report`  ：`?format=json｜text` 驗算報告

計畫本身存在 `planning_item`（種類 `bnct`，走 `/studies/{id}/planning/items`）。DICOM 沒有 BNCT 的 IOD：
加權劑量存成 RTDOSE（DoseType EFFECTIVE），模型與參數寫在 DerivationDescription 與報告裡。
"""

from __future__ import annotations

import asyncio
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from ..i18n import localized_route_class, translate
from ..limits import run_cpu
from .deps import API, AppState, actor, job_finished, session_for_study, state

router = APIRouter(route_class=localized_route_class())

COMPONENT_LABELS = {"total": "Gy-Eq", "boron": "boron Gy-Eq", "nitrogen": "nitrogen Gy-Eq", "fast": "fast n Gy-Eq",
                    "photon": "photon Gy-Eq", "physical": "physical Gy"}  # fmt: skip
EXPORT_COMPONENTS = tuple(COMPONENT_LABELS)
UNCERTAINTY_DISPLAY_MAX_PERCENT = 30.0


def _reject(code: str, problems: list[str], status: int = 422) -> HTTPException:
    msgs = [translate(p) for p in problems]
    return HTTPException(status_code=status, detail={"code": code, "message": "；".join(msgs), "problems": msgs})


def _session(app: AppState, request: Request, study_id: str) -> Any:
    try:
        return session_for_study(app, request, study_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STUDY", "study_id": study_id}) from exc


def _gone() -> HTTPException:
    message = translate("計算結果已經不在了（資料目錄被清掉）")
    return HTTPException(status_code=410, detail={"code": "RESULT_GONE", "message": message})


@router.get(API + "/bnct/parameter-sets")
async def parameter_sets() -> Any:
    from rtgaia_dosecalc.bnct import weighting as wt

    return {"sets": [p.to_wire() for p in wt.builtin_sets()], "default": wt.DEFAULT_SET_ID,
            "uncertainty_defaults": wt.UNCERTAINTY_DEFAULTS}  # fmt: skip


@router.get(API + "/bnct/engines")
async def engines() -> Any:
    from rtgaia_dosecalc.bnct import boron as bo
    from rtgaia_dosecalc.bnct import component_maps as cm
    from rtgaia_dosecalc.bnct.run import engine_status

    rows = [{**e, "reason": translate(e["reason"]) if e.get("reason") else None} for e in engine_status()]
    return {
        "engines": rows,
        "sources": [{"source_id": cm.DEMO_SOURCE_ID, "demo": True, "engines": ["synthetic", "g4bnct"],
                     "monitor": {"unit": "MU", "rate_mu_per_min": cm.DEMO_EPI_FLUX / cm.FLUENCE_PER_MU * 60.0}}],
        "boron_methods": list(bo.METHODS),
        "default_boron_method": bo.DEFAULT_METHOD,
        "default_planning_ppm": bo.DEFAULT_PLANNING_PPM,
        "default_infusion": bo.STEBORONINE_SCHEDULE,
        "tissues": list(bo.TISSUES),
    }  # fmt: skip


@router.get(API + "/studies/{study_id}/bnct/context")
async def bnct_context(study_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    from .. import bnct_jobs

    session = _session(app, request, study_id)
    has_ct = any(str(s.modality).upper() == "CT" for s in session.dataset.image_series)
    return {"structures": bnct_jobs.structure_context(session), "has_ct": has_ct}


@router.post(API + "/studies/{study_id}/bnct/boron")
async def bnct_boron(study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    from rtgaia_dosecalc.bnct import boron as bo

    _session(app, request, study_id)
    settings, problems = bo.check_settings(body.get("boron"))
    if settings is None:
        raise _reject("BAD_BORON", problems)
    eff = await run_cpu(lambda: bo.effective_blood_ppm(settings))
    out = eff.to_wire()
    out["notes"] = [translate(n) for n in out["notes"]]
    return out


def _plan(body: Any) -> dict[str, Any]:
    from .. import bnct_jobs

    plan, problems = bnct_jobs.check_plan(body)
    if plan is None:
        raise _reject("BAD_BNCT_PLAN", problems)
    return plan


@router.post(API + "/studies/{study_id}/bnct/directions")
async def bnct_directions(study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    from .. import bnct_jobs
    from ..dosecalc_jobs import PrepareError

    session = _session(app, request, study_id)
    plan = _plan(body.get("plan"))
    try:
        return await run_cpu(lambda: bnct_jobs.directions(session, plan))
    except PrepareError as exc:
        raise _reject(exc.code, exc.problems) from exc


async def _plan_from_item(app: AppState, session: Any, item_id: str) -> dict[str, Any]:
    store = await app.planning_store_async()
    try:
        item = await store.get(item_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_ITEM"}) from exc
    if item.case_id != session.case.case_id or item.kind != "bnct":
        raise HTTPException(status_code=404, detail={"code": "NO_ITEM"})
    return dict(item.body)


@router.post(API + "/studies/{study_id}/bnct/jobs", status_code=202)
async def submit_bnct(study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    from .. import bnct_jobs
    from ..dosecalc_jobs import PrepareError
    from ..jobs import new_job

    session = _session(app, request, study_id)
    user = actor(request)
    item_id = str(body.get("plan_item_id") or "")
    plan = _plan(await _plan_from_item(app, session, item_id) if item_id else body.get("plan"))
    if plan["engine"] != "synthetic":
        from rtgaia_dosecalc.bnct.run import engine_status

        e = next((x for x in engine_status() if x["name"] == plan["engine"]), None)
        if e is None or not e["ready"]:
            raise _reject("ENGINE_NOT_READY", [str((e or {}).get("reason") or "BNCT 輸運引擎還沒有安裝")])
    job = new_job(session.case.case_id, bnct_jobs.KIND, {"study_id": study_id}, requested_by=user)
    work = bnct_jobs.new_work_dir(job.job_id)
    try:
        summary = await run_cpu(lambda: bnct_jobs.prepare(session, plan, work))
    except PrepareError as exc:
        raise _reject(exc.code, exc.problems) from exc
    summary["name"] = str(body.get("name") or "").strip()[:200]
    summary["plan_item_id"] = str(body.get("plan_item_id") or "") or None
    job.request.update({"work_dir": str(work), "summary": summary, "plan": plan})
    await (await app.job_queue_async()).enqueue(job)
    session.case.jobs[job.job_id] = job.to_wire()
    request.state.audit_detail = {"bnct": {"job_id": job.job_id, "engine": plan["engine"],
                                           "parameter_set": plan["parameter_set_id"]}}  # fmt: skip
    return _row(job)


def _translate_result(res: dict[str, Any]) -> dict[str, Any]:
    out = dict(res)
    out["notes"] = [translate(n) for n in res.get("notes") or []]
    if isinstance(res.get("boron"), dict):
        out["boron"] = {**res["boron"], "notes": [translate(n) for n in res["boron"].get("notes") or []]}
    return out


def _row(job: Any) -> dict[str, Any]:
    res = (job.result or {}).get("bnct")
    return {
        **job.to_wire(),
        "summary": job.request.get("summary") or {},
        "plan": job.request.get("plan") or {},
        "loaded": list(job.request.get("loaded") or []),
        "bnct": _translate_result(res) if res else None,
    }


@router.get(API + "/studies/{study_id}/bnct/jobs")
async def list_bnct(study_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    from .. import bnct_jobs

    session = _session(app, request, study_id)
    user = actor(request)
    jobs = await (await app.job_queue_async()).list(session.case.case_id, limit=200)
    alive = {s.series_id for s in session.case.derived_doses(user)}
    rows = [_row(j) for j in jobs if j.kind == bnct_jobs.KIND and j.requested_by == user]
    for r in rows:
        r["loaded"] = [x for x in r["loaded"] if x in alive]
    return {"jobs": rows}


async def _job(app: AppState, session: Any, job_id: str, request: Request, *, done: bool = True) -> Any:
    from .. import bnct_jobs

    job = await (await app.job_queue_async()).get(job_id)
    if job is None or job.kind != bnct_jobs.KIND or job.case_id != session.case.case_id \
            or job.requested_by != actor(request):  # fmt: skip
        raise HTTPException(status_code=404, detail={"code": "NO_JOB", "job_id": job_id})
    if done and job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "message": translate("計算還沒完成")})
    return job


@router.delete(API + "/studies/{study_id}/bnct/jobs/{job_id}", status_code=204)
async def cancel_bnct(study_id: str, job_id: str, request: Request, app: AppState = Depends(state)) -> Response:
    """取消還在跑的BNCT 計算。已經結束的回 409 JOB_FINISHED（工作留在清單，不會刪）。"""
    from datetime import UTC, datetime

    from ..jobs import TERMINAL

    session = _session(app, request, study_id)
    job = await _job(app, session, job_id, request, done=False)
    if job.status in TERMINAL:
        raise job_finished(job)
    now = datetime.now(UTC).isoformat(timespec="seconds")

    def cancel(fresh: Any) -> bool:
        if fresh.status in TERMINAL:
            return False
        fresh.status, fresh.phase, fresh.error, fresh.finished_at = "failed", "failed", "cancelled", now
        return True

    await app.mutate_job(job_id, cancel)
    request.state.audit_detail = {"bnct_cancel": {"job_id": job_id}}
    return Response(status_code=204)


async def _reevaluate(job: Any, body: dict[str, Any], *, with_maps: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    from .. import bnct_jobs

    overrides, problems = bnct_jobs.check_overrides(body or {}, job.request.get("plan") or {})
    if overrides is None:
        raise _reject("BAD_OVERRIDES", problems)
    try:
        return await run_cpu(lambda: bnct_jobs.reevaluate(job, overrides, with_maps=with_maps))
    except FileNotFoundError as exc:
        raise _gone() from exc


@router.post(API + "/studies/{study_id}/bnct/jobs/{job_id}/evaluate")
async def evaluate_bnct(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                        app: AppState = Depends(state)) -> Any:  # fmt: skip
    """照射當天：新的血硼（或量測的時間序列）、換參數組、改照射量 → 只重跑後處理（不重算輸運）。"""
    session = _session(app, request, study_id)
    job = await _job(app, session, job_id, request)
    result, _ = await _reevaluate(job, body, with_maps=False)
    return _translate_result(result)


def _host(session: Any, job: Any) -> Any:
    from .. import bnct_jobs
    from .routes_dosecalc import _grid_host

    summary = job.request.get("summary") or {}
    ct = session.dataset.series_by_id(summary["ct_series_id"])
    return _grid_host(ct, bnct_jobs.calc_grid_of(job))


def _warnings(job: Any, result: dict[str, Any]) -> list[str]:
    from rtgaia_dosecalc.bnct import DEMO_SOURCE_LABEL, RESEARCH_LABEL

    out = [RESEARCH_LABEL]
    if (job.request.get("summary") or {}).get("demo") or (result.get("transport") or {}).get("demo"):
        out.append(DEMO_SOURCE_LABEL)
    if (result.get("transport") or {}).get("synthetic"):
        out.append("合成的分量圖（解析的深度曲線，不是輸運）：只用來看流程")
    return out + [str(n) for n in result.get("notes") or []]


@router.post(API + "/studies/{study_id}/bnct/jobs/{job_id}/load", status_code=201)
async def load_bnct(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                    app: AppState = Depends(state)) -> Any:  # fmt: skip
    """加權劑量（Gy-Eq，EFFECTIVE）＋ 四個加權分量 ＋ 物理劑量（Gy）＋ 不確定度（%）→ 暫存劑量（只有自己看得到）。"""
    from .routes_dose_ops import _register_derived, _result_row

    session = _session(app, request, study_id)
    user = actor(request)
    job = await _job(app, session, job_id, request)
    result, arrays = await _reevaluate(job, body or {}, with_maps=True)
    if not arrays:
        raise _reject("NO_EXPOSURE", [*(result.get("notes") or []), "算不出照射量，沒有劑量可以載入"])
    host = _host(session, job)
    summary = job.request.get("summary") or {}
    name = summary.get("name") or "BNCT"
    info = {"job_id": job_id, "engine": (result.get("transport") or {}).get("engine"),
            "source_id": (result.get("transport") or {}).get("source_id"), "parameter_label": result["parameter_label"],
            "blood_ppm": result["blood_ppm"], "monitor": result["exposure"]["monitor"], "research": True,
            "demo": bool(summary.get("demo"))}  # fmt: skip
    warnings = _warnings(job, result)
    created = []
    for key in ("total", "boron", "nitrogen", "fast", "photon", "physical"):
        text = f"{name} BNCT {COMPONENT_LABELS[key]}"
        dose_type = "PHYSICAL" if key == "physical" else "EFFECTIVE"
        leaf = {"label": text, "sop_instance_uid": "", "dose_type": dose_type, "summation_type": "PLAN",
                "plan_sop_uids": [], "result_dose_type": dose_type, "computed": info}  # fmt: skip
        series = await _register_derived(
            app, session, user, values=np.ascontiguousarray(arrays[key], dtype=np.float32), node=leaf, text=text,
            grid_series=host, warnings=[translate(w) for w in warnings], registration_sops=[],
            extra={"op": "bnct", "a": None, "b": None, "k": None, "bnct": {**info, "component": key}, "beam": None},
        )  # fmt: skip
        created.append(series)
    unc = arrays.get("uncertainty")
    if unc is not None:
        text = f"{name} BNCT 1σ"
        series = await _register_derived(
            app, session, user, values=np.ascontiguousarray(unc * 100.0, dtype=np.float32), text=text,
            node={"label": text, "sop_instance_uid": "", "dose_type": "", "summation_type": "", "plan_sop_uids": [],
                  "result_dose_type": "", "computed": info},
            grid_series=host, warnings=[], registration_sops=[],
            extra={"op": "bnct", "a": None, "b": None, "k": None, "bnct": {**info, "component": "uncertainty"},
                   "beam": None},
            params_override={"quantity": "uncertainty", "units": "PERCENT", "dose_scale": "uncertainty",
                             "dose_type": "", "summation_type": "", "referenced_plan_sop_uids": [],
                             "max_gy": UNCERTAINTY_DISPLAY_MAX_PERCENT, "min_gy": 0.0,
                             "max_percent": UNCERTAINTY_DISPLAY_MAX_PERCENT, "threshold_percent": 10.0},
        )  # fmt: skip
        created.append(series)
    loaded = [s.series_id for s in created]

    def mark(fresh: Any) -> bool:
        fresh.request["loaded"] = list(fresh.request.get("loaded") or []) + loaded
        return True

    await app.mutate_job(job_id, mark)
    request.state.audit_detail = {"bnct_load": {"job_id": job_id, "series": loaded}}
    return {"results": [{**_result_row(s), "layer_id": f"dose:{s.series_id}"} for s in created],
            "bnct": _translate_result(result)}  # fmt: skip


def derivation_text(job: Any, result: dict[str, Any], component: str) -> str:
    """DerivationDescription（ST，1024）：模型、參數組、血硼、組織比、射源、引擎、照射量。"""
    t = result.get("transport") or {}
    e = result.get("exposure") or {}
    tr = result.get("tumour_ratio")
    parts = [
        "RT-Gaia BNCT (research use, not for treatment)",
        f"component {component}" + (" (physical, Gy)" if component == "physical" else " (fixed-weight Gy-Eq)"),
        "D_w = CBE*(T/B)*C_blood*D_B + RBE_N*D_N + RBE_H*D_H + w_g*D_g",
        str(result.get("parameter_label") or ""),
        f"blood boron {result.get('blood_ppm'):.2f} ppm ({(result.get('boron') or {}).get('method')})",
        f"tumour/blood {tr:.2f}" if tr is not None else "tumour/blood: parameter-set default",
        f"source {t.get('source_id')}" + (" (demo)" if t.get("demo") else ""),
        f"engine {t.get('engine')} {t.get('engine_version') or ''}".strip(),
        f"exposure {e.get('monitor'):.1f} {e.get('unit') or 'MU'}" if e.get("monitor") else "exposure -",
        f"job {job.job_id}",
    ]
    return " | ".join(parts)[:1024]


def plan_overview(job: Any, session: Any, ct: Any, label: str, component: str) -> Any:
    """RTDOSE 的計畫概要（`PlanOverviewSequence`，PS3.3 C.8.8.3）：標籤、1 次照射、算劑量的 CT 每一片；
    加權劑量（`total`）帶處方（總劑量 Gy-Eq ＝ DoseType EFFECTIVE 的單位）。CT 沒有 SOP UID → None。"""
    from ..rtdose_export import PlanOverview

    sop_class = str(getattr(ct, "sop_class_uid", "") or "1.2.840.10008.5.1.4.1.1.2")
    images = tuple((sop_class, str(u)) for u in dict.fromkeys(getattr(ct, "slice_sop_uids", ()) or ()) if u)
    if not images:
        return None
    rx = (job.request.get("plan") or {}).get("prescription") or {}
    prescriptions: tuple[tuple[str, float], ...] = ()
    if component == "total" and rx.get("dose_gy_eq"):
        try:
            name = session.structure(str(rx["structure_id"])).name
        except KeyError:
            name = str(rx.get("structure_id") or "target")
        prescriptions = ((f"{name} {rx.get('metric') or ''}".strip(), float(rx["dose_gy_eq"])),)
    return PlanOverview(label=label, fractions=1, image_refs=images, prescriptions=prescriptions)


@router.post(API + "/studies/{study_id}/bnct/jobs/{job_id}/export", status_code=202)
async def export_bnct(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                      app: AppState = Depends(state)) -> Any:  # fmt: skip
    """加權劑量（或一個分量）→ RTDOSE（下載；匯出紀錄）。沒有 BNCT 的 DICOM IOD：DoseType EFFECTIVE（物理劑量
    PHYSICAL），模型與參數寫在 DerivationDescription。BNCT 沒有 RT Plan 物件可參照 → `DoseSummationType=PLAN_OVERVIEW`
    （PS3.3 C.8.8.3：唯一不必參照 RT Plan、改用 `PlanOverviewSequence` 描述計畫的類型）：計畫標籤、單次照射、
    算劑量的 CT 影像，加權劑量另寫處方。"""
    import hashlib
    import io
    from datetime import UTC, datetime

    import pydicom

    from .. import bnct_jobs
    from ..jobs import new_job
    from ..rtdose_export import build_rtdose
    from ..rtstruct import read_identity

    session = _session(app, request, study_id)
    user = actor(request)
    job = await _job(app, session, job_id, request)
    component = str(body.get("component") or "total")
    if component not in EXPORT_COMPONENTS:
        raise _reject("BAD_COMPONENT", [f"component 要是 {', '.join(EXPORT_COMPONENTS)}"])
    if "anonymize" in body and not isinstance(body["anonymize"], bool):
        raise _reject("BAD_ANONYMIZE", ["anonymize 必須是布林"])
    result, arrays = await _reevaluate(job, body.get("overrides") or {}, with_maps=True)
    if not arrays:
        raise _reject("NO_EXPOSURE", ["算不出照射量，沒有劑量可以匯出"])
    summary = job.request.get("summary") or {}
    ct = session.dataset.series_by_id(summary["ct_series_id"])
    identity = None
    if body.get("anonymize") is False and ct.source_path:
        identity = await asyncio.to_thread(read_identity, ct.source_path)
    grid = await run_cpu(lambda: bnct_jobs.calc_grid_of(job))
    text = derivation_text(job, result, component)
    dose_type = "PHYSICAL" if component == "physical" else "EFFECTIVE"
    date = datetime.now(UTC).strftime("%Y%m%d")
    label = f"BNCT-{job_id[-6:]}"
    overview = plan_overview(job, session, ct, label, component)
    if overview is None:
        raise _reject("NO_IMAGE_REFERENCE", ["CT 沒有 DICOM 影像可參照：寫不出 RTDOSE 的計畫概要"])

    def work() -> bytes:
        ds = build_rtdose(
            values_kji=np.asarray(arrays[component], dtype=np.float32), grid=grid,
            study_uid=str(ct.meta.get("study_instance_uid") or session.dataset.study_id), dose_type=dose_type,
            summation_type="PLAN_OVERVIEW", plan_sop_uids=[], source_dose_sop_uids=[], registration_sop_uids=[],
            plan_overview=overview, weighted=False, composed=False, derivation_description=text,
            dose_comment=f"RT-Gaia BNCT {COMPONENT_LABELS[component]} (research)",
            series_description=f"BNCT {COMPONENT_LABELS[component]} {label} {date}"[:64], identity=identity,
            operator=user,
        )  # fmt: skip
        buf = io.BytesIO()
        ds.save_as(buf, enforce_file_format=True)
        return buf.getvalue()

    data = await run_cpu(work)
    exp = new_job(session.case.case_id, "export",
                  {"format": "rtdose", "save_to_library": False, "anonymize": identity is None, "derived_text": text,
                   "bnct_job": job_id, "component": component}, requested_by=user)  # fmt: skip
    back = pydicom.dcmread(io.BytesIO(data), stop_before_pixels=True)
    exp.request["prebuilt_blob_key"] = app.export_blobs_put(exp.job_id, data)
    exp.request["prebuilt_result"] = {
        "result_uid": str(back.SOPInstanceUID), "series_instance_uid": str(back.SeriesInstanceUID),
        "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "anonymized": identity is None,
        "dose_type": dose_type, "summation_type": "PLAN_OVERVIEW",
        "series_description": str(back.get("SeriesDescription", "")),
        "derived_text": text, "source_patient_id": ct.meta.get("patient_id"),
        **({"patient_id": identity["PatientID"]} if identity is not None else {}),
    }  # fmt: skip
    await (await app.job_queue_async()).enqueue(exp)
    session.case.jobs[exp.job_id] = exp.to_wire()
    request.state.audit_detail = {"bnct_export": {"job_id": job_id, "component": component}}
    return {"job_id": exp.job_id, "case_id": exp.case_id, "status": exp.status, "label": label}


@router.get(API + "/studies/{study_id}/bnct/jobs/{job_id}/report")
async def report_bnct(study_id: str, job_id: str, request: Request, format: str = "json",
                      app: AppState = Depends(state)) -> Any:  # fmt: skip
    from rtgaia_dosecalc.bnct import report as rp

    from .. import bnct_jobs

    session = _session(app, request, study_id)
    job = await _job(app, session, job_id, request)
    try:
        result = await run_cpu(lambda: bnct_jobs.read_result(job))
    except FileNotFoundError as exc:
        raise _gone() from exc
    summary = job.request.get("summary") or {}
    doc = rp.build(plan=job.request.get("plan") or {}, summary=summary, result=result, job_id=job_id,
                   name=summary.get("name") or "")  # fmt: skip
    if format == "text":
        return Response(content=rp.to_text(doc, translate), media_type="text/plain; charset=utf-8")
    doc["labels"] = [translate(x) for x in doc["labels"]]
    doc["notes"] = [translate(x) for x in doc.get("notes") or []]
    return doc
