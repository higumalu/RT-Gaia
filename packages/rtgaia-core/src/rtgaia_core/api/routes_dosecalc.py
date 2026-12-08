"""劑量計算（重算 TPS 的計畫）：引擎清單、送出、工作清單、載回結果、取消。

* `GET    /dosecalc/engines`                         ：這台機器上能用的引擎、射束模型
* `GET    /dosecalc/beam-models`                     ：內建射束模型的完整參數與 MU 校正（管理頁）
* `POST   /studies/{study_id}/dosecalc`              ：`{plan_sop_uid, engine?, histories?, grid?, calc_spacing_mm?,
  beam_model_id?, model_sensitivity?, robustness?, treatment_record_sop?, dose_quantity?, rbe?}`
  （`model_sensitivity`：用擬合裡一樣好的其他參數重算，GPU 才有；`robustness`：穩健性情境，見 `routes_robustness`；
  `treatment_record_sop`：質子 PBS 用照射記錄實際照的 spot 重建；`dose_quantity`（to water／to medium）與 `rbe`
  （1 ＝ 物理劑量，預設 1.1）只給質子計畫；`magnetic_field`：MR-Linac 的靜磁場
  `{preset?, strength_t?, direction_iec?}`，只有 GPU Monte Carlo、只給光子計畫，見 `rtgaia_dosecalc.magnetic`）
  → `dosecalc` job
* `GET    /studies/{study_id}/dosecalc`              ：這個病例的劑量計算工作（狀態、摘要、載回了沒）
* `POST   /studies/{study_id}/dosecalc/{job_id}/load`：完成的結果 → 暫存劑量（只有發起的人看得到）
* `DELETE /studies/{study_id}/dosecalc/{job_id}`     ：取消（排隊中或計算中）

準備封包（讀 CT 體素、寫磁碟）在 CPU 預算裡跑；計算本身在 worker 的子行程。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from .. import dosecalc_jobs
from ..i18n import localized_route_class, translate
from ..jobs import TERMINAL, new_job
from ..limits import run_cpu
from .deps import API, AppState, actor, job_finished, session_for_study, state
from .routes_structures import _agent_marker

router = APIRouter(route_class=localized_route_class())
KIND = "dosecalc"


def _session(app: AppState, request: Request, study_id: str) -> Any:
    try:
        return session_for_study(app, request, study_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STUDY", "study_id": study_id}) from exc


def _reject(code: str, problems: list[str]) -> HTTPException:
    msgs = [translate(p) for p in problems]
    return HTTPException(status_code=422, detail={"code": code, "message": "；".join(msgs), "problems": msgs})


@router.get(API + "/dosecalc/engines")
async def dosecalc_engines(app: AppState = Depends(state)) -> Any:
    from rtgaia_dosecalc import beam_models, engines, magnetic

    from .. import beam_model_jobs

    rows = await run_cpu(engines.available)
    users = [r for r in await beam_model_jobs.items(app) if r["status"] in ("active", "draft")]
    return {
        "engines": [{**e, "reason": translate(str(e.get("reason") or "")),
                     **({"mc_reason": translate(str(e["mc_reason"]))} if e.get("mc_reason") else {})} for e in rows],
        "beam_models": [
            {**{k: m[k] for k in ("model_id", "name", "demo", "energy_mv", "fluence_mode")}, "status": "builtin"}
            for m in beam_models.builtin_models()
        ]
        + [
            {
                **{k: r["model"][k] for k in ("model_id", "name", "energy_mv", "fluence_mode")},
                "demo": bool(r["model"].get("demo")),
                "status": r["status"],
            }
            for r in users
        ],
        # MR-Linac（研究用）的磁場預設；只有 GPU Monte Carlo 能算
        "magnetic_field_presets": [
            {"preset": k, **{key: v[key] for key in ("name", "strength_t")}, "direction_iec": list(v["direction_iec"]),
             "assumed_sign": bool(v.get("assumed_sign"))}
            for k, v in magnetic.PRESETS.items()
        ],
    }


@router.get(API + "/dosecalc/brachy-sources")
async def dosecalc_brachy_sources() -> Any:
    """近接治療的射源資料庫（TG-43 參數表；內建的示範射源 ＋ 本機目錄的共識資料）：摘要，不含表。"""
    from rtgaia_dosecalc.brachy import sources

    rows = await run_cpu(lambda: [s.summary() for s in sources.library().values()])
    return {"sources": sorted(rows, key=lambda r: (r["isotope"], r["demo"], r["name"]))}


@router.get(API + "/dosecalc/beam-models")
async def dosecalc_beam_models(app: AppState = Depends(state)) -> Any:
    """內建射束模型的完整參數 ＋ 這台機器上做過的 MU 校正（每 MU 歷史數、參考條件的深度劑量）；擬合出來的模型
    （`user_models`：參數 ＋ 狀態與擬合摘要）—— 管理頁「射束模型」。"""
    from rtgaia_dosecalc import beam_models
    from rtgaia_dosecalc.engines import topas

    from .. import beam_model_jobs

    cache = dosecalc_jobs.work_root() / "calibration"
    users = await beam_model_jobs.items(app)
    return {
        "engine_version": topas.ENGINE_VERSION,
        "models": [
            _beam_model_row(m, await run_cpu(lambda m=m: topas.cached_calibration(m, cache)))
            for m in beam_models.builtin_models()
        ],
        "user_models": [
            {
                **_beam_model_row(r["model"], await run_cpu(lambda m=r["model"]: topas.cached_calibration(m, cache))),
                **beam_model_jobs.summary(r),
            }
            for r in reversed(users)
        ],
    }


COLLIMATOR_KIND = {"jaw_x": "jaw", "jaw_y": "jaw", "fixed_x": "fixed", "fixed_y": "fixed"}


def _beam_model_row(m: dict[str, Any], cal: dict[str, Any] | None) -> dict[str, Any]:
    from rtgaia_dosecalc import beam_models

    p = m["params"]
    energies, weights = [float(x) for x in p["spectrum_mev"]], [float(x) for x in p["spectrum_weights"]]
    calibrated = None
    if cal is not None:
        dd = [float(x) for x in cal.get("depth_dose_gy") or []]
        step = float(cal.get("depth_step_mm") or 2.0)
        peak = max(dd) if dd else 0.0
        calibrated = {
            "engine_version": cal.get("engine_version"),
            "histories": cal.get("histories"),
            "dmax_mm": cal.get("dmax_mm"),
            "histories_per_mu": cal.get("histories_per_mu"),
            "pdd": [[(i + 0.5) * step, v / peak] for i, v in enumerate(dd)] if peak > 0 else [],
        }
    return {
        "model_id": m["model_id"],
        "name": m["name"],
        "demo": bool(m.get("demo")),
        "energy_mv": m["energy_mv"],
        "fluence_mode": m["fluence_mode"],
        "mlc_devices": list(m.get("mlc_devices") or []),
        "mlc_family": m.get("mlc_family"),
        "model_hash": beam_models.model_hash(m),
        "reference": m.get("reference") or "",
        "limitations": [translate(x) for x in m.get("limitations") or []],
        "spectrum": {
            "energies_mev": energies,
            "weights": weights,
            "mean_mev": sum(e * w for e, w in zip(energies, weights, strict=True)) / max(1e-12, sum(weights)),
        },
        "focal_spot_sigma_mm": p.get("focal_spot_sigma_mm"),
        "angular_sigma_deg": p.get("angular_sigma_deg"),
        "extra_focal": p.get("extra_focal"),
        "electron_contamination": p.get("electron_contamination"),
        "monitor_backscatter": p.get("monitor_backscatter"),
        "field_margin_mm": p.get("field_margin_mm"),
        "collimators": [
            {"device": name, "kind": COLLIMATOR_KIND.get(name, "mlc"), **spec}
            for name, spec in p["collimators"].items()
        ],
        "calibration": m["calibration"],
        "calibrated": calibrated,
    }


@router.post(API + "/studies/{study_id}/dosecalc", status_code=202)
async def submit_dosecalc(study_id: str, body: dict[str, Any], request: Request, app: AppState = Depends(state)) -> Any:
    from .routes_ct_calibration import _items as calibration_items

    session = _session(app, request, study_id)
    user = actor(request)
    plan_sop = body.get("plan_sop_uid")
    if not isinstance(plan_sop, str) or not plan_sop:
        raise _reject("NO_PLAN", ["plan_sop_uid 必填"])
    options: dict[str, Any] = {}
    histories = body.get("histories")
    if histories is not None:
        if isinstance(histories, bool) or not isinstance(histories, int) or not 1_000 <= histories <= 5_000_000_000:
            raise _reject("BAD_HISTORIES", ["histories 要是 1,000–5,000,000,000 的整數"])
        options["histories"] = histories
    grid = body.get("grid", "tps")
    if grid not in ("tps", "ct"):
        raise _reject("BAD_GRID", ["grid 要是 tps 或 ct"])
    options["grid"] = grid
    spacing = body.get("calc_spacing_mm", dosecalc_jobs.DEFAULT_CALC_SPACING_MM)
    if spacing is not None and (
        isinstance(spacing, bool) or not isinstance(spacing, int | float) or not 1 <= spacing <= 10
    ):
        raise _reject("BAD_CALC_SPACING", ["calc_spacing_mm 要是 1–10 的數字，或 null（跟輸出網格相同）"])
    options["calc_spacing_mm"] = float(spacing) if spacing is not None else None
    sensitivity = body.get("model_sensitivity", False)
    if not isinstance(sensitivity, bool):
        raise _reject("BAD_MODEL_SENSITIVITY", ["model_sensitivity 要是 true 或 false"])
    if sensitivity:
        options["model_sensitivity"] = True
    decompose = body.get("decompose", False)
    if not isinstance(decompose, bool):
        raise _reject("BAD_DECOMPOSE", ["decompose 要是 true 或 false"])
    if decompose:
        options["decompose"] = True
    overrides = body.get("density_overrides", True)
    if not isinstance(overrides, bool):
        raise _reject("BAD_DENSITY_OVERRIDES", ["density_overrides 要是 true 或 false"])
    options["density_overrides"] = overrides
    deformable = body.get("deformable", False)
    if not isinstance(deformable, bool):
        raise _reject("BAD_DEFORMABLE", ["deformable 要是 true 或 false"])
    if deformable:
        options["deformable"] = True
    registration_id = body.get("registration_id")
    if registration_id is not None:
        if not isinstance(registration_id, str) or not registration_id:
            raise _reject("BAD_REGISTRATION", ["registration_id 要是病例裡形變配準的 id"])
        options["registration_id"] = registration_id
        options["deformable"] = True
    image_id = body.get("image_series_id")
    if image_id is not None:
        if not isinstance(image_id, str) or not image_id:
            raise _reject("BAD_IMAGE", ["image_series_id 要是影像的 id"])
        options["image_series_id"] = image_id
    hu_method = body.get("hu_method")
    if hu_method is not None:
        from .. import daily_image

        if hu_method not in daily_image.HU_METHODS:
            raise _reject("BAD_HU_METHOD", [f"hu_method 要是 {'、'.join(daily_image.HU_METHODS)}"])
        options["hu_method"] = hu_method
    quantity = body.get("dose_quantity")
    if quantity is not None:
        if quantity not in dosecalc_jobs.PROTON_DOSE_QUANTITIES:
            raise _reject("BAD_DOSE_QUANTITY", ["dose_quantity 要是 to water 或 to medium"])
        options["dose_quantity"] = quantity
    rbe = body.get("rbe")
    if rbe is not None:
        lo, hi = dosecalc_jobs.PROTON_RBE_RANGE
        if isinstance(rbe, bool) or not isinstance(rbe, int | float) or not lo <= float(rbe) <= hi:
            raise _reject("BAD_RBE", [f"rbe 要是 {lo:g}–{hi:g} 的數字（1 ＝ 物理劑量）"])
        options["rbe"] = float(rbe)
    field = body.get("magnetic_field")
    if field not in (None, False):
        from rtgaia_dosecalc import magnetic

        parsed, why = magnetic.parse(field)
        if parsed is None:
            raise _reject("BAD_MAGNETIC_FIELD", why)
        options["magnetic_field"] = parsed.to_wire()
    model_id = body.get("beam_model_id")
    if model_id is not None:
        if not isinstance(model_id, str) or not 1 <= len(model_id) <= 64:
            raise _reject("BAD_BEAM_MODEL", ["beam_model_id 要是射束模型的 id"])
        options["beam_model_id"] = model_id
    options.update(brachy_options(body))
    record_sops = body.get("treatment_record_sop")
    if record_sops is not None:
        # 照射記錄重建：記錄的 spot 取代計畫的（質子 PBS）
        from .routes_treatment_records import resolve_records

        plan = next((p for p in session.dataset.plans if str(p.get("sop_instance_uid") or "") == plan_sop), None)
        if plan is None:
            raise _reject("NO_PLAN", ["病例裡沒有這份計畫"])
        options["treatment_records"] = await resolve_records(app, plan, record_sops)
    calibrations = await calibration_items(app)
    from .. import beam_model_jobs

    user_models = await beam_model_jobs.items(app)
    extras: dict[str, Any] = {}
    try:
        engine = dosecalc_jobs.engine_choice(body.get("engine"))
        inp, summary = await run_cpu(
            lambda: dosecalc_jobs.prepare(
                session, plan_sop_uid=plan_sop, engine=engine, calibrations=calibrations, options=options,
                user_models=user_models, extras=extras,
            )
        )  # fmt: skip
    except dosecalc_jobs.PrepareError as exc:
        raise _reject(exc.code, exc.problems) from exc
    if body.get("robustness") not in (None, False):
        from .routes_robustness import attach_spec

        attach_spec(body["robustness"], inp, summary)  # 穩健性情境：擺位 × 射程，同一個工作裡算
    marker = _agent_marker(request)
    if marker is not None:
        summary["agent"] = marker  # 「復原這次執行」取消還在跑的
    job = new_job(session.case.case_id, KIND, {"study_id": study_id, "summary": summary}, requested_by=user)
    work = dosecalc_jobs.work_root() / job.job_id
    job.request["work_dir"] = str(work)
    await run_cpu(inp.write, work / "in")
    if "dvf" in extras:
        await run_cpu(dosecalc_jobs.write_dvf, work, extras["dvf"], extras["dvf_grid"])
    await (await app.job_queue_async()).enqueue(job)
    session.case.jobs[job.job_id] = job.to_wire()
    request.state.audit_detail = {"dosecalc": {"job_id": job.job_id, "plan_sop_uid": plan_sop, "engine": engine}}
    return {**job.to_wire(), "summary": _summary_wire(summary)}


def brachy_options(body: dict[str, Any]) -> dict[str, Any]:
    """近接治療計畫的選項：`brachy_model`（tg43／mc）、`tg43_mode`（2d／1d）、`treatment_datetime`（ISO 日期時間，
    射源強度衰變到這時候）、`brachy_source_id`（指定射源資料）。其他種類的計畫不看這些選項。"""
    from datetime import datetime

    out: dict[str, Any] = {}
    model = body.get("brachy_model")
    if model is not None:
        if model not in ("tg43", "mc"):
            raise _reject("BAD_BRACHY_MODEL", ["brachy_model 要是 tg43 或 mc"])
        out["brachy_model"] = model
    mode = body.get("tg43_mode")
    if mode is not None:
        if mode not in ("2d", "1d"):
            raise _reject("BAD_TG43_MODE", ["tg43_mode 要是 2d 或 1d"])
        out["tg43_mode"] = mode
    when = body.get("treatment_datetime")
    if when is not None:
        try:
            out["treatment_datetime"] = datetime.fromisoformat(str(when)).replace(tzinfo=None).isoformat()
        except ValueError as exc:
            why = ["treatment_datetime 要是 ISO 日期時間（例如 2026-10-22T09:30）"]
            raise _reject("BAD_TREATMENT_DATETIME", why) from exc
    source_id = body.get("brachy_source_id")
    if source_id is not None:
        if not isinstance(source_id, str) or not 1 <= len(source_id) <= 64:
            raise _reject("BAD_BRACHY_SOURCE", ["brachy_source_id 要是射源資料的 id"])
        out["brachy_source_id"] = source_id
    return out


def _summary_wire(s: dict[str, Any]) -> dict[str, Any]:
    out = {**s, "calibration_reason": translate(str(s.get("calibration_reason") or ""))}
    if s.get("treatment_record"):
        rec = s["treatment_record"]
        out["treatment_record"] = {**rec, "notes": [translate(str(n)) for n in rec.get("notes") or []]}
    if s.get("brachy"):
        b = s["brachy"]
        out["brachy"] = {**b, "warnings": [translate(str(n)) for n in b.get("warnings") or []],
                         "conventions": [translate(str(n)) for n in b.get("conventions") or []]}  # fmt: skip
    return out


def _row(job: Any) -> dict[str, Any]:
    return {
        **job.to_wire(),
        "summary": _summary_wire(job.request.get("summary") or {}),
        "loaded": list(job.request.get("loaded") or []),
        "report": job.request.get("report"),
        "delivery_comparison": job.request.get("delivery_comparison"),
        "let_stats": job.request.get("let_stats"),
        "triggers": _localize_triggers(job.request.get("triggers")),
    }


def _localize_triggers(ev: dict[str, Any] | None) -> dict[str, Any] | None:
    if not ev:
        return None
    from .routes_dosecalc_review import localize

    return localize(ev)


@router.get(API + "/studies/{study_id}/dosecalc")
async def list_dosecalc(study_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    session = _session(app, request, study_id)
    jobs = await (await app.job_queue_async()).list(session.case.case_id, limit=200)
    # 暫存劑量只在記憶體裡（伺服器重啟、病例關掉就沒了）：工作記的「已載入」只報還在的，不然介面去要已經不在的劑量
    alive = {s.series_id for s in session.case.derived_doses(actor(request))}
    rows = [_row(j) for j in jobs if j.kind == KIND]
    for r in rows:
        r["loaded"] = [x for x in r["loaded"] if x in alive]
    return {"jobs": rows}


async def _job(app: AppState, session: Any, job_id: str, request: Request) -> Any:
    job = await (await app.job_queue_async()).get(job_id)
    if job is None or job.kind != KIND or job.case_id != session.case.case_id:
        raise HTTPException(status_code=404, detail={"code": "NO_JOB", "job_id": job_id})
    if job.requested_by != actor(request):
        raise HTTPException(status_code=404, detail={"code": "NO_JOB", "job_id": job_id})
    return job


REPORT_LIST_LIMIT = 500
"""一個病例最多看最近幾個工作找報告。"""


async def _case_job(app: AppState, session: Any, job_id: str) -> Any:
    """病例裡的劑量計算工作，不限發起人（驗算報告的讀與簽核：簽核的人通常不是算的人）。"""
    job = await (await app.job_queue_async()).get(job_id)
    if job is None or job.kind != KIND or job.case_id != session.case.case_id:
        raise HTTPException(status_code=404, detail={"code": "NO_JOB", "job_id": job_id})
    return job


@router.get(API + "/studies/{study_id}/dosecalc/{job_id}/report")
async def get_dosecalc_report(study_id: str, job_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    """病例裡任何一份驗算報告（含簽核）；簽核的人用它看報告。"""
    session = _session(app, request, study_id)
    job = await _case_job(app, session, job_id)
    report = job.request.get("report")
    if not report:
        raise HTTPException(status_code=404, detail={"code": "NO_REPORT", "message": translate("還沒有驗算報告")})
    return _localize(report)


@router.get(API + "/studies/{study_id}/dosecalc-reports")
async def list_dosecalc_reports(study_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    """病例裡所有的驗算報告（摘要：誰算的、結論、簽核）—— 簽核的人從這裡找要簽的。"""
    session = _session(app, request, study_id)
    queue = await app.job_queue_async()
    jobs = await queue.list(session.case.case_id, limit=REPORT_LIST_LIMIT)
    out = []
    for j in jobs:
        rep = j.request.get("report") if j.kind == KIND else None
        if rep:
            plan = (j.request.get("summary") or {}).get("plan_label")
            out.append({"job_id": j.job_id, "requested_by": j.requested_by, "plan_label": plan,
                        "overall": rep.get("overall"), "generated_at": rep.get("generated_at"),
                        "review": rep.get("review")})  # fmt: skip
    return {"reports": sorted(out, key=lambda r: str(r["generated_at"]), reverse=True)}


@router.delete(API + "/studies/{study_id}/dosecalc/{job_id}", status_code=204)
async def cancel_dosecalc(study_id: str, job_id: str, request: Request, app: AppState = Depends(state)) -> Response:
    """取消還在跑的劑量計算。已經結束的回 409 JOB_FINISHED（工作留在清單，不會刪）。"""
    session = _session(app, request, study_id)
    job = await _job(app, session, job_id, request)
    if job.status in TERMINAL:
        raise job_finished(job)
    now = datetime.now(UTC).isoformat(timespec="seconds")

    def cancel(fresh: Any) -> bool:
        if fresh.status in TERMINAL:
            return False
        fresh.status, fresh.phase, fresh.error, fresh.finished_at = "failed", "failed", "cancelled", now
        return True

    await app.mutate_job(job_id, cancel)
    request.state.audit_detail = {"dosecalc_cancel": {"job_id": job_id}}
    return Response(status_code=204)


@router.post(API + "/studies/{study_id}/dosecalc/{job_id}/load", status_code=201)
async def load_dosecalc(study_id: str, job_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    from .routes_dose_ops import _register_derived, _result_row, register_air_dose

    session = _session(app, request, study_id)
    user = actor(request)
    job = await _job(app, session, job_id, request)
    if job.status != "done":
        raise HTTPException(
            status_code=409, detail={"code": "NOT_DONE", "status": job.status, "message": translate("計算還沒完成")}
        )
    summary = job.request.get("summary") or {}
    try:
        res = await run_cpu(dosecalc_jobs.read_result, job)
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=410,
            detail={"code": "RESULT_GONE", "message": translate("計算結果已經不在了（資料目錄被清掉）")},
        ) from exc
    ct = session.dataset.series_by_id(summary["ct_series_id"])
    grid = dosecalc_jobs.CalcInput.read(job.request["work_dir"] + "/in").dose_grid
    host = _grid_host(ct, grid)
    res = await run_cpu(lambda: dosecalc_jobs.reported(session, summary, grid, res))
    unc = dosecalc_jobs.uncertainty_summary(res.dose_gy, res.uncertainty)
    proton = summary.get("particle") == "proton"
    dose_type = result_dose_type(summary, res.info)
    if proton:
        res.info.setdefault("particle", "proton")
    marker = _agent_marker(request)
    info = {
        **({"agent": marker} if marker is not None else {}),  # 經 Agent 載入的：「復原這次執行」會丟掉
        "job_id": job_id,
        "engine": res.info.get("engine"),
        "engine_version": res.info.get("engine_version"),
        "histories": res.info.get("histories"),
        "seconds": res.info.get("seconds"),
        "beam_model": summary.get("beam_model"),
        "calibration": {k: (summary.get("calibration") or {}).get(k) for k in ("calibration_id", "name", "demo")},
        "calibration_fallback": summary.get("calibration_fallback"),
        "uncertainty": unc,
        "dose_quantity": res.info.get("dose_quantity"),
        "notes": list(res.info.get("notes") or []),
        **({k: res.info.get(k) for k in PROTON_INFO_KEYS} if proton else {}),
        **({"magnetic_field": res.info.get("magnetic_field") or summary.get("magnetic_field")}
           if summary.get("magnetic_field") else {}),
    }
    warnings: list[str] = []
    if (summary.get("beam_model") or {}).get("demo"):
        warnings.append("用的是示範射束模型：不代表任何實機")
    if summary.get("calibration_fallback"):
        warnings.append("CT 用的是內建的通用校正曲線（示範用）")
    elif (summary.get("calibration") or {}).get("demo"):
        warnings.append("CT 校正曲線標為示範用：不是這台 CT 的實測")
    if res.info.get("engine") == "pipeline-test":
        warnings.append("流程測試引擎：不是劑量計算")
    warnings += [str(n) for n in res.info.get("notes") or [] if str(n) not in warnings]
    if proton:
        warnings += dosecalc_jobs.proton_warnings(res.info)
    label = f"{summary.get('plan_label') or 'plan'} {res.info.get('engine')}"
    label += dose_type_label(summary, res.info)
    if summary.get("magnetic_field"):
        label += f" B {float(summary['magnetic_field']['strength_t']):g} T"  # MR-Linac 的磁場
    if summary.get("daily_image"):
        label += f" on {summary['daily_image'].get('modality') or 'image'}"  # 算在當日影像上的
    created = []
    extra = {"op": "dosecalc", "a": None, "b": None, "k": None, "dosecalc": info, "beam": None}
    air_ref = await register_air_dose(
        app, session, user, air=res.air_dose_gy, dose=res.dose_gy, text=label, grid_series=host, extra=extra
    )
    parts = [(None, res.dose_gy, label)] + [
        (n, v, f"{label} beam {n}") for n, v in sorted(res.per_beam_gy.items()) if len(res.per_beam_gy) > 1
    ]
    # 依來源分的劑量（要求分解時）：原射源、機頭散射、電子污染、準直器穿透 —— 加起來 ＝ 總劑量
    parts += [(None, res.components_gy[k], f"{label} {COMPONENT_LABELS.get(k, k)}")
              for k in COMPONENT_ORDER if k in res.components_gy]  # fmt: skip
    for number, values, text in parts:
        leaf = {
            "label": text,
            "sop_instance_uid": "",
            "dose_type": dose_type,
            "summation_type": "PLAN" if number is None else "BEAM",
            "plan_sop_uids": [summary["plan_sop_uid"]],
            "result_dose_type": dose_type,
            "computed": info,
        }
        series = await _register_derived(
            app,
            session,
            user,
            values=np.ascontiguousarray(values, dtype=np.float32),
            node=leaf,
            text=text,
            grid_series=host,
            warnings=warnings,
            registration_sops=[],
            extra={"op": "dosecalc", "a": None, "b": None, "k": None, "dosecalc": info, "beam": number},
            params_override={
                "summation_type": "PLAN" if number is None else "BEAM",
                **({"referenced_beams": [[1, int(number)]]} if number is not None else {}),
                **({"air_ref": air_ref} if air_ref and number is None and values is res.dose_gy else {}),
                **({"particle": "proton", "rbe": info.get("rbe")} if proton else {}),
            },
        )
        created.append(series)
    sigma = dosecalc_jobs.uncertainty_map(res.dose_gy, res.uncertainty)
    if sigma is not None:
        text = f"{label} 1σ"
        series = await _register_derived(
            app,
            session,
            user,
            values=sigma,
            node={**leaf, "label": text, "summation_type": "", "dose_type": "", "result_dose_type": ""},
            text=text,
            grid_series=host,
            warnings=[],
            registration_sops=[],
            extra={"op": "dosecalc", "a": None, "b": None, "k": None, "dosecalc": info, "beam": None},
            params_override={
                "quantity": "uncertainty",
                "units": "PERCENT",
                "dose_scale": "uncertainty",
                "dose_type": "",
                "summation_type": "",
                "referenced_plan_sop_uids": [],
                "max_gy": dosecalc_jobs.UNCERTAINTY_DISPLAY_MAX_PERCENT,
                "min_gy": 0.0,
                "max_percent": dosecalc_jobs.UNCERTAINTY_DISPLAY_MAX_PERCENT,
                "threshold_percent": dosecalc_jobs.UNCERTAINTY_NOISY_PERCENT,
            },
        )
        created.append(series)
    letd = dosecalc_jobs.letd_map(res.dose_gy, res.letd_kev_um) if res.letd_kev_um is not None else None
    if letd is not None:
        # 質子的 LETd（keV/µm）：自己的 kind，不是劑量（不進 DVH、不能運算、不存成 RTDOSE）
        text = f"{label} LETd"
        series = await _register_derived(
            app, session, user, values=letd, text=text, grid_series=host, warnings=[], registration_sops=[],
            node={**leaf, "label": text, "summation_type": "", "dose_type": "", "result_dose_type": ""},
            extra={"op": "dosecalc", "a": None, "b": None, "k": None, "dosecalc": info, "beam": None},
            params_override={
                "quantity": "letd", "units": "KEV_UM", "dose_scale": "letd", "dose_type": "", "summation_type": "",
                "referenced_plan_sop_uids": [], "max_gy": dosecalc_jobs.LETD_DISPLAY_MAX_KEV_UM, "min_gy": 0.0,
                "max_kev_um": dosecalc_jobs.LETD_DISPLAY_MAX_KEV_UM,
                "threshold_kev_um": dosecalc_jobs.LETD_LINE_KEV_UM,
                "min_dose_fraction": dosecalc_jobs.LETD_MIN_DOSE_FRACTION,
                "definition": (res.info.get("letd") or {}).get("definition"),
            },
        )  # fmt: skip
        created.append(series)
    dvf = await run_cpu(dosecalc_jobs.read_dvf, job)
    if dvf is not None:
        # 形變配準：當天的劑量映回計畫的解剖（累積、跟計畫比用）
        mapped = await run_cpu(dosecalc_jobs.map_to_plan_anatomy, res.dose_gy, grid, *dvf)
        text = f"{label} → plan anatomy (DIR)"
        # 存成 RTDOSE：SpatialTransformOfDose NON_RIGID；用的是病例裡存的配準就參照它（PS3.3 C.8.8.3）
        reg_used = ((summary.get("daily_image") or {}).get("deformable") or {}).get("registration_id")
        node = {**leaf, "label": text, "summation_type": "PLAN", "spatial_transform": "NON_RIGID",
                **({"registration_id": str(reg_used)} if reg_used else {})}  # fmt: skip
        series = await _register_derived(
            app, session, user, values=mapped, node=node, text=text,
            grid_series=host, registration_sops=[],
            warnings=[*warnings, "形變映射：當天的劑量照形變配準映回計畫 CT 的解剖（DIR 的誤差直接進到這份劑量）"],
            extra={"op": "dosecalc", "a": None, "b": None, "k": None, "dosecalc": info, "beam": None, "dir": True},
            params_override={"summation_type": "PLAN"},
        )  # fmt: skip
        created.append(series)
        # 位移大小（mm，當天的解剖上）：DVF 的顯示
        mag = await run_cpu(dosecalc_jobs.displacement_magnitude, grid, *dvf)
        text = f"{label} DIR |u| mm"
        series = await _register_derived(
            app, session, user, values=mag, text=text, grid_series=host, warnings=[], registration_sops=[],
            node={**leaf, "label": text, "summation_type": "", "dose_type": "", "result_dose_type": ""},
            extra={"op": "dosecalc", "a": None, "b": None, "k": None, "dosecalc": info, "beam": None, "dir": True},
            params_override={
                "quantity": "displacement", "units": "MM", "dose_scale": "displacement", "dose_type": "",
                "summation_type": "", "referenced_plan_sop_uids": [],
                "max_gy": dosecalc_jobs.DISPLACEMENT_DISPLAY_MAX_MM, "min_gy": 0.0,
                "max_mm": dosecalc_jobs.DISPLACEMENT_DISPLAY_MAX_MM,
                "threshold_mm": dosecalc_jobs.DISPLACEMENT_LINE_MM,
            },
        )  # fmt: skip
        created.append(series)
    job_loaded = [s.series_id for s in created]

    def mark(fresh: Any) -> bool:
        fresh.request["loaded"] = list(fresh.request.get("loaded") or []) + job_loaded
        return True

    await app.mutate_job(job_id, mark)
    request.state.audit_detail = {"dosecalc_load": {"job_id": job_id, "series": job_loaded}}
    return {"results": [{**_result_row(s), "layer_id": f"dose:{s.series_id}"} for s in created]}


PROPAGATE_MAX = 40
"""一次最多傳幾個結構到當天。"""


@router.post(API + "/studies/{study_id}/dosecalc/{job_id}/propagate", status_code=201)
async def propagate_structures(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                               app: AppState = Depends(state)) -> Any:  # fmt: skip
    """形變配準的工作：計畫的結構拉到當天的解剖（`deformable.propagate_mask`）→ 新的結構「名稱 (DIR)」（待審、
    來源 post-process、版本說明記工作與來源）。當天的劑量配當天的結構看 DVH；結構還在計畫的空間裡。
    病例裡存的形變配準傳結構走 `/registrations/{id}/propagate`（同一個建結構的方式）。"""
    from .. import deformable
    from .deps import readable_structure
    from .routes_registration import add_propagated_structure, announce_structures

    session = _session(app, request, study_id)
    job = await _job(app, session, job_id, request)
    if job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "status": job.status,
                                                     "message": translate("計算還沒完成")})  # fmt: skip
    dvf = await run_cpu(dosecalc_jobs.read_dvf, job)
    if dvf is None:
        raise _reject("NO_DVF", ["這個劑量計算沒有做形變配準"])
    ids = body.get("structure_ids")
    if not isinstance(ids, list) or not ids or len(ids) > PROPAGATE_MAX or not all(isinstance(x, str) for x in ids):
        raise _reject("BAD_STRUCTURES", [f"structure_ids 要是 1–{PROPAGATE_MAX} 個結構 id"])
    created, empty = [], []
    sets_before = len(session.case.structure_sets)
    for sid in dict.fromkeys(ids):
        src = readable_structure(session, sid, None, request)
        grid = session.mask_grid_for(src.frame_of_reference_uid).grid
        out = await run_cpu(deformable.propagate_mask, src.block, tuple(src.offset_ijk), grid, *dvf)
        if out is None:
            empty.append(src.name)
            continue
        created.append(await add_propagated_structure(app, session, request, src, out[0], out[1],
                                                      src.frame_of_reference_uid, f"DIR {job_id}"))  # fmt: skip
    await announce_structures(app, session, created, sets_before)
    new_ids = [c["structure_id"] for c in created]
    request.state.audit_detail = {"dosecalc_propagate": {"job_id": job_id, "structures": new_ids}}
    return {"created": created, "empty": empty}


@router.post(API + "/studies/{study_id}/dosecalc/{job_id}/report")
async def dosecalc_report(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                          app: AppState = Depends(state)) -> Any:  # fmt: skip
    """驗算報告：重算劑量對病例裡參照這份計畫的 TPS 劑量 —— γ、DVH 指標差、高劑量區比值、點劑量、不確定度、條件
    （`dosecalc_report`）。結果存在工作裡（之後的簽核看它），也回給呼叫端。"""
    from .. import dosecalc_report as rep
    from .. import gamma as gm
    from .. import planning as pl
    from ..dvh import DvhTarget
    from .deps import readable_structure

    session = _session(app, request, study_id)
    job = await _job(app, session, job_id, request)
    if job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "message": translate("計算還沒完成")})
    criteria, problems = rep.check_criteria(body.get("criteria"))
    if criteria is None:
        raise _reject("BAD_CRITERIA", problems)
    summary = job.request.get("summary") or {}
    tps_id = summary.get("tps_dose_series_id")
    tps = session.dataset.series_by_id(tps_id) if tps_id else None
    if tps is None:
        raise _reject("NO_TPS_DOSE", ["病例裡沒有參照這份計畫的 TPS 劑量：驗算報告要拿它比"])
    gcrit, why = gm.check_criteria({k: criteria["gamma"][k] for k in ("dose_pct", "dta_mm", "threshold_pct",
                                                                       "normalization")})  # fmt: skip
    if gcrit is None:
        raise _reject("BAD_CRITERIA", [why or ""])
    try:
        res = await run_cpu(dosecalc_jobs.read_result, job)
    except FileNotFoundError as exc:
        gone = translate("計算結果已經不在了（資料目錄被清掉）")
        raise HTTPException(status_code=410, detail={"code": "RESULT_GONE", "message": gone}) from exc
    inp = dosecalc_jobs.CalcInput.read(job.request["work_dir"] + "/in")
    grid = inp.dose_grid
    res = await run_cpu(lambda: dosecalc_jobs.reported(session, summary, grid, res))

    def to_primary(for_uid: str) -> np.ndarray:
        fg = next((f for f in session.frame_groups if f.frame_of_reference_uid == for_uid), None)
        return fg.matrix if fg is not None else np.eye(4)

    rows = [(r, rep.role_of(r)) for r in pl.structure_rows(session)]
    rows = [(r, role) for r, role in rows if role is not None]
    rows.sort(key=lambda x: {"target": 0, "body": 2}.get(x[1], 1))
    structures = []
    for r, role in rows[: rep.MAX_STRUCTURES]:
        try:
            st = readable_structure(session, r["structure_id"], None, request)
        except Exception:  # noqa: BLE001 - 帶時間軸的、看不到的：不列
            continue
        structures.append((DvhTarget(structure_id=st.structure_id, name=st.name, color_rgb=st.color_rgb,
                                     block=st.block, offset_ijk=tuple(int(v) for v in st.offset_ijk),  # type: ignore[arg-type]
                                     grid=session.mask_grid_for(st.frame_of_reference_uid).grid,
                                     to_primary=to_primary(st.frame_of_reference_uid)), role))  # fmt: skip
    calc_to_p = to_primary(grid.frame_of_reference_uid)
    tps_to_p = to_primary(tps.frame_of_reference_uid)
    plan_to_p = to_primary(grid.frame_of_reference_uid)
    isocenters = []
    beams = list(inp.delivery.beams)
    if inp.options.get("ion_delivery"):
        from rtgaia_dosecalc.proton.ion_plan import IonDelivery

        beams = list(IonDelivery.from_wire(inp.options["ion_delivery"]).beams)  # 質子：計畫在選項裡
    for b in beams:
        w = plan_to_p @ np.array([*b.isocenter_lps, 1.0])
        isocenters.append((b.name, (float(w[0]), float(w[1]), float(w[2]))))
    keys = ("plan_label", "engine", "beam_model", "calibration", "calibration_fallback", "calibration_reason",
            "density_overrides", "density_overrides_enabled", "wedges", "bolus", "fractions", "total_mu", "dose_grid",
            "calc_spacing_mm", "daily_image", "particle")  # fmt: skip
    conditions = {k: summary.get(k) for k in keys}
    if summary.get("particle") == "proton":
        conditions.update({k: res.info.get(k) for k in ("rbe", "dose_type", "dose_quantity")})
        conditions["tps_dose_type"] = str((tps.params or {}).get("dose_type") or "") or None
    conditions["histories"] = res.info.get("histories")
    conditions["engine_version"] = res.info.get("engine_version")
    unc = dosecalc_jobs.uncertainty_summary(res.dose_gy, res.uncertainty)

    def work() -> dict[str, Any]:
        t = np.asarray(tps.image(tps.grid, 0), dtype=np.float32)
        c = np.asarray(res.dose_gy, dtype=np.float32)
        g = gm.gamma_3d(t, tps.grid, c, grid, np.linalg.inv(tps_to_p) @ calc_to_p, gcrit)
        return rep.build(tps=t, tps_grid=tps.grid, calc=c, calc_grid=grid, tps_to_primary=tps_to_p,
                         calc_to_primary=calc_to_p, structures=structures, isocenters=isocenters,
                         gamma_stats=g.stats, uncertainty=unc, conditions=conditions, criteria=criteria)  # fmt: skip

    report = await run_cpu(work)
    report["job_id"] = job_id
    report["generated_by"] = actor(request)

    def store(fresh: Any) -> bool:
        fresh.request["report"] = report
        return True

    await app.mutate_job(job_id, store)
    request.state.audit_detail = {"dosecalc_report": {"job_id": job_id, "overall": report["overall"]}}
    return _localize(report)


def _localize(report: dict[str, Any]) -> dict[str, Any]:
    """存的是原文；回給介面時依語言翻結論原因、說明、各項的附註。"""
    return {
        **report,
        "overall_reasons": [translate(str(x)) for x in report.get("overall_reasons") or []],
        "explanations": [translate(str(x)) for x in report.get("explanations") or []],
        "items": [
            {**i, **({"note": translate(str(i["note"]))} if i.get("note") else {})} for i in report.get("items") or []
        ],
    }


@router.post(API + "/studies/{study_id}/dosecalc/{job_id}/report/review")
async def review_dosecalc_report(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                                 app: AppState = Depends(state)) -> Any:  # fmt: skip
    """簽核驗算報告（approver 以上）：同意或退回 ＋ 意見；記在工作的報告裡與稽核。報告重新產生後簽核要重做。"""
    session = _session(app, request, study_id)
    job = await _case_job(app, session, job_id)
    report = job.request.get("report")
    if not report:
        raise HTTPException(status_code=409, detail={"code": "NO_REPORT", "message": translate("還沒有驗算報告")})
    decision = body.get("decision")
    if decision not in ("approved", "rejected"):
        raise _reject("BAD_DECISION", ["decision 要是 approved 或 rejected"])
    comment = str(body.get("comment") or "").strip()
    if len(comment) > 1000:
        raise _reject("BAD_COMMENT", ["意見最多 1000 字"])
    review = {"decision": decision, "comment": comment, "by": actor(request),
              "at": datetime.now(UTC).isoformat(timespec="seconds"),
              "report_generated_at": report.get("generated_at")}  # fmt: skip

    def store(fresh: Any) -> bool:
        if (fresh.request.get("report") or {}).get("generated_at") != report.get("generated_at"):
            changed = translate("報告剛被重新產生：重新看過再簽")
            raise HTTPException(status_code=409, detail={"code": "REPORT_CHANGED", "message": changed})
        fresh.request["report"] = {**fresh.request["report"], "review": review}
        return True

    await app.mutate_job(job_id, store)
    request.state.audit_detail = {"dosecalc_report_review": {"job_id": job_id, "decision": decision}}
    return review


COMPONENT_ORDER = ("primary", "head_scatter", "electron_contamination", "collimator_transmission", "electrons",
                   "photon_contamination")  # fmt: skip
COMPONENT_LABELS = {"primary": "primary", "head_scatter": "head scatter", "electron_contamination": "e- contamination",
                    "collimator_transmission": "collimator transmission", "electrons": "electrons",
                    "photon_contamination": "photon contamination"}  # fmt: skip
"""依來源分的劑量在劑量面板的名稱（序列描述跟 beam N 一樣用英文）。"""


PROTON_INFO_KEYS = ("particle", "rbe", "dose_type", "letd")
"""質子結果帶進劑量圖層 `computed` 的欄位（存 RTDOSE 時寫 RBE 與 DoseType）。"""


def result_dose_type(summary: dict[str, Any], info: dict[str, Any]) -> str:
    """結果的 DoseType：質子乘了 RBE 的是 EFFECTIVE（Gy(RBE)），其餘（光子、電子、RBE 1 的質子）是 PHYSICAL。
    標稱的載入與穩健性情境的載入共用，兩邊一定一樣。"""
    if summary.get("particle") != "proton":
        return "PHYSICAL"
    if info.get("dose_type") in ("EFFECTIVE", "PHYSICAL"):
        return str(info["dose_type"])
    rbe = info.get("rbe", summary.get("rbe"))
    return "EFFECTIVE" if float(rbe if rbe is not None else dosecalc_jobs.DEFAULT_PROTON_RBE) > 1.0 else "PHYSICAL"


def dose_type_label(summary: dict[str, Any], info: dict[str, Any]) -> str:
    """名稱後綴：質子寫「(RBE 1.1)」或「(physical)」，其他沒有。"""
    if summary.get("particle") != "proton":
        return ""
    if result_dose_type(summary, info) == "EFFECTIVE":
        rbe = info.get("rbe", summary.get("rbe"))
        return f" (RBE {float(rbe if rbe is not None else dosecalc_jobs.DEFAULT_PROTON_RBE):g})"
    return " (physical)"


def _grid_host(ct: Any, grid: Any) -> Any:
    from ..dataset import DatasetSeries

    return DatasetSeries(
        series_id="_",
        grid=grid,
        role=ct.role,
        modality="RTDOSE",
        image=lambda _g, _f=0: None,
        kind="dose",
        dtype="float32",
        meta=dict(ct.meta or {}),
    )
