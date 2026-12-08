"""照射記錄（RT Ion Beams Treatment Record，質子 PBS 的機器 log）：清單、逐 spot 分析、重建劑量對計畫重算的比較。

* `GET  /studies/{study_id}/plans/{plan_id}/records`                      ：參照這份計畫的照射記錄
* `GET  /studies/{study_id}/plans/{plan_id}/records/{record_id}/analysis` ：`?position_mm=&meterset_pct=&with=`
  逐 spot 的位置差與 meterset 差、統計、每層與每個射束的總量、超標的 spot（`with` ＝ 同一個分次要一起算的其他記錄）
* `POST /studies/{study_id}/dosecalc/{job_id}/delivery-comparison`        ：`{reference_job_id?, criteria?}`
  重建劑量（帶 `treatment_record_sop` 算的工作）對計畫重算（同一份計畫、沒帶記錄的工作）：γ、DVH 指標差、
  高劑量區比值、等中心點劑量；沒指定參考就用最近一個算完的計畫重算。記錄只有部分射束時，計畫重算只取那些射束
  （每個射束各自的劑量加起來）。

重建劑量本身走一般的劑量計算：`POST /studies/{id}/dosecalc` 帶 `treatment_record_sop`（字串或字串清單）。
記錄跟著計畫：開病例時參照計畫的記錄一起帶進來；之後才匯入的也查得到（每次都對一下目錄）。
"""

from __future__ import annotations

from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ..i18n import localized_route_class, translate
from ..limits import run_cpu
from .deps import API, AppState, actor, session_for_study, state

router = APIRouter(route_class=localized_route_class())

COMPARISON_GAMMA = {"dose_pct": 2.0, "dta_mm": 2.0, "threshold_pct": 10.0, "normalization": "global"}
"""重建對計畫重算的 γ 預設（log 重建的文獻多用 2%／2 mm；兩邊同一個引擎與射束模型，差的只有照射）。"""
_CACHE: dict[tuple[Any, ...], dict[str, Any]] = {}
_CACHE_MAX = 32


def _session(app: AppState, request: Request, study_id: str) -> Any:
    try:
        return session_for_study(app, request, study_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STUDY", "study_id": study_id}) from exc


def _reject(code: str, problems: list[str], status: int = 422) -> HTTPException:
    msgs = [translate(p) for p in problems]
    return HTTPException(status_code=status, detail={"code": code, "message": "；".join(msgs), "problems": msgs})


def _plan(session: Any, plan_id: str) -> dict[str, Any]:
    """病例裡的計畫：`plan_id` 是序列 UID 或 SOP UID。"""
    plan = next((p for p in session.dataset.plans
                 if plan_id in (p["series_instance_uid"], str(p.get("sop_instance_uid") or ""))), None)  # fmt: skip
    if plan is None:
        raise HTTPException(status_code=404, detail={"code": "NO_PLAN", "plan_id": plan_id})
    return plan


async def plan_records(app: AppState, plan: dict[str, Any]) -> list[dict[str, Any]]:
    """這份計畫的照射記錄：開病例時帶進來的 ＋ 目錄裡現在有的（之後才匯入的）。"""
    from ..loaders.case import plan_records as from_index

    out = {r["record_id"]: r for r in plan.get("records") or []}
    try:
        index = await app.library_index_async()
    except (KeyError, RuntimeError):
        index = None  # 沒有資料庫根目錄（測試用的資料集）
    if index is not None:
        for r in await run_cpu(lambda: from_index(index, plan["series_instance_uid"])):
            out.setdefault(r["record_id"], r)
    return sorted(out.values(), key=lambda x: (x["treatment_date"], x["treatment_time"], x["record_id"]))


async def resolve_records(app: AppState, plan: dict[str, Any], sops: Any) -> list[dict[str, Any]]:
    """請求裡的記錄（SOP UID 或清單）→ 記錄（含檔案路徑）；不是這份計畫的 → 422。"""
    if isinstance(sops, str):
        sops = [sops]
    if not isinstance(sops, list) or not sops or not all(isinstance(s, str) and s for s in sops) or len(sops) > 20:
        raise _reject("BAD_RECORD", ["treatment_record_sop 要是照射記錄的 SOP UID（或最多 20 個的清單）"])
    known = {r["record_id"]: r for r in await plan_records(app, plan)}
    missing = [s for s in sops if s not in known]
    if missing:
        raise _reject("NO_RECORD", [f"沒有參照這份計畫的照射記錄 {s}" for s in missing])
    return [known[s] for s in dict.fromkeys(sops)]


def _public(r: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in r.items() if k != "path"}


@router.get(API + "/studies/{study_id}/plans/{plan_id}/records")
async def list_records(study_id: str, plan_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    session = _session(app, request, study_id)
    plan = _plan(session, plan_id)
    rows = await plan_records(app, plan)
    return {"study_id": study_id, "plan_id": plan["series_instance_uid"], "plan_sop_uid": plan.get("sop_instance_uid"),
            "records": [_public(r) for r in rows]}  # fmt: skip


def _analysis(plan_path: str, paths: tuple[str, ...], position_mm: float, meterset_pct: float) -> dict[str, Any]:
    from rtgaia_dosecalc.proton.ion_plan import read_ion_plan
    from rtgaia_dosecalc.proton.record_analysis import analyze
    from rtgaia_dosecalc.proton.treatment_record import read_treatment_records

    key = (plan_path, paths, position_mm, meterset_pct)
    hit = _CACHE.get(key)
    if hit is not None:
        return hit
    rec, problems = read_treatment_records(list(paths), plan_path)
    if rec is None:
        return {"problems": problems}
    plan, _ = read_ion_plan(plan_path)
    assert plan is not None  # 讀記錄時已經讀過
    out = analyze(plan, rec, position_mm=position_mm, meterset_pct=meterset_pct)
    if len(_CACHE) >= _CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[key] = out
    return out


@router.get(API + "/studies/{study_id}/plans/{plan_id}/records/{record_id}/analysis")
async def record_analysis(
    study_id: str, plan_id: str, record_id: str, request: Request,
    position_mm: float = Query(default=1.0, ge=0.1, le=10.0),
    meterset_pct: float = Query(default=10.0, ge=0.5, le=100.0),
    with_: str | None = Query(default=None, alias="with"), app: AppState = Depends(state),
) -> Any:  # fmt: skip
    """記錄對計畫的逐 spot 分析。讀不進來的記錄回 422，原因列在 `problems`。"""
    session = _session(app, request, study_id)
    plan = _plan(session, plan_id)
    sops = [record_id, *[s for s in (with_ or "").split(",") if s.strip()]]
    records = await resolve_records(app, plan, [s.strip() for s in sops])
    out = await run_cpu(lambda: _analysis(str(plan["path"]), tuple(str(r["path"]) for r in records), position_mm,
                                          meterset_pct))  # fmt: skip
    if "problems" in out:
        raise _reject("RECORD_NOT_SUPPORTED", out["problems"])
    return {"study_id": study_id, "plan_id": plan["series_instance_uid"], **out,
            "notes": [translate(n) for n in out.get("notes") or []]}  # fmt: skip


@router.post(API + "/studies/{study_id}/dosecalc/{job_id}/delivery-comparison")
async def delivery_comparison(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                              app: AppState = Depends(state)) -> Any:  # fmt: skip
    """重建劑量對計畫重算（同一個引擎、射束模型、CT —— 差別只剩照射）：γ（預設 2%／2 mm）、DVH 指標差、高劑量區比值、
    等中心點劑量。結果存在重建的工作裡（`delivery_comparison`）。"""
    from .. import dosecalc_jobs
    from .. import dosecalc_report as rep
    from .. import gamma as gm
    from .routes_dosecalc import KIND, _localize

    session = _session(app, request, study_id)
    queue = await app.job_queue_async()
    job = await queue.get(job_id)
    if job is None or job.kind != KIND or job.case_id != session.case.case_id or job.requested_by != actor(request):
        raise HTTPException(status_code=404, detail={"code": "NO_JOB", "job_id": job_id})
    summary = job.request.get("summary") or {}
    if not summary.get("treatment_record"):
        raise _reject("NOT_RECONSTRUCTION", ["這個工作不是照射記錄的重建"])
    ref_id = body.get("reference_job_id")
    if ref_id is not None and not isinstance(ref_id, str):
        raise _reject("BAD_REFERENCE", ["reference_job_id 要是劑量計算工作的 id"])
    jobs = await queue.list(session.case.case_id, limit=200)
    cands = [j for j in jobs if j.kind == KIND and j.status == "done" and j.job_id != job_id
             and (j.request.get("summary") or {}).get("plan_sop_uid") == summary.get("plan_sop_uid")
             and not (j.request.get("summary") or {}).get("treatment_record")]  # fmt: skip
    cands.sort(key=lambda j: j.requested_at, reverse=True)
    ref = next((j for j in cands if j.job_id == ref_id), None) if ref_id else (cands[0] if cands else None)
    if ref is None:
        raise _reject("NO_PLANNED_RECALC", ["沒有這份計畫算完的計畫重算（同一份計畫、不帶照射記錄）可以比"])
    if job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "message": translate("計算還沒完成")})
    criteria, problems = rep.check_criteria({**(body.get("criteria") or {}),
                                             "gamma": {**COMPARISON_GAMMA, **((body.get("criteria") or {}).get("gamma")
                                                                              or {})}})  # fmt: skip
    if criteria is None:
        raise _reject("BAD_CRITERIA", problems)
    gcrit, why = gm.check_criteria({k: criteria["gamma"][k] for k in ("dose_pct", "dta_mm", "threshold_pct",
                                                                       "normalization")})  # fmt: skip
    if gcrit is None:
        raise _reject("BAD_CRITERIA", [why or ""])
    try:
        res = await run_cpu(dosecalc_jobs.read_result, job)
        res_ref = await run_cpu(dosecalc_jobs.read_result, ref)
    except FileNotFoundError as exc:
        gone = translate("計算結果已經不在了（資料目錄被清掉）")
        raise HTTPException(status_code=410, detail={"code": "RESULT_GONE", "message": gone}) from exc
    record = summary.get("treatment_record") or {}
    ref_beams, why_not = reference_beams(record, res_ref.per_beam_gy)
    if why_not:
        raise _reject("NO_BEAM_DOSE", why_not)
    grid = dosecalc_jobs.CalcInput.read(job.request["work_dir"] + "/in").dose_grid
    ref_grid = dosecalc_jobs.CalcInput.read(ref.request["work_dir"] + "/in").dose_grid
    # 只在身體與體外的實體物件報劑量（同載入）
    res = await run_cpu(lambda: dosecalc_jobs.reported(session, summary, grid, res))
    res_ref = await run_cpu(
        lambda: dosecalc_jobs.reported(session, ref.request.get("summary") or {}, ref_grid, res_ref)
    )
    structures = _structures(session, request)
    to_p = _to_primary(session, grid.frame_of_reference_uid)
    ref_to_p = _to_primary(session, ref_grid.frame_of_reference_uid)
    isocenters = []
    from rtgaia_dosecalc.proton.ion_plan import IonDelivery

    inp = dosecalc_jobs.CalcInput.read(job.request["work_dir"] + "/in")
    seen = set()
    for b in IonDelivery.from_wire(inp.options["ion_delivery"]).beams:
        if tuple(b.isocenter_lps) in seen:
            continue
        seen.add(tuple(b.isocenter_lps))
        w = to_p @ np.array([*b.isocenter_lps, 1.0])
        isocenters.append((b.name, (float(w[0]), float(w[1]), float(w[2]))))
    unc = dosecalc_jobs.uncertainty_summary(res.dose_gy, res.uncertainty)
    conditions = {k: summary.get(k) for k in ("plan_label", "engine", "beam_model", "fractions", "total_mu",
                                               "dose_grid", "calc_spacing_mm", "treatment_record")}  # fmt: skip
    conditions["reference_job_id"] = ref.job_id
    conditions["reference_beams"] = ref_beams  # None ＝ 整個計畫
    conditions["histories"] = res.info.get("histories")

    def work() -> dict[str, Any]:
        if ref_beams is None:
            t = np.asarray(res_ref.dose_gy, dtype=np.float32)
        else:  # 記錄只有部分射束：計畫重算也只取那些射束（每個射束的劑量加起來）
            t = np.sum([np.asarray(res_ref.per_beam_gy[n], dtype=np.float32) for n in ref_beams], axis=0)
        c = np.asarray(res.dose_gy, dtype=np.float32)
        g = gm.gamma_3d(t, ref_grid, c, grid, np.linalg.inv(ref_to_p) @ to_p, gcrit)
        return rep.build(tps=t, tps_grid=ref_grid, calc=c, calc_grid=grid, tps_to_primary=ref_to_p,
                         calc_to_primary=to_p, structures=structures, isocenters=isocenters, gamma_stats=g.stats,
                         uncertainty=unc, conditions=conditions, criteria=criteria)  # fmt: skip

    report = await run_cpu(work)
    report["explanations"] = []  # 驗算報告的說明是對 TPS 的；這裡兩邊是同一個引擎
    report.update(job_id=job_id, reference_job_id=ref.job_id, kind="delivered_vs_planned",
                  generated_by=actor(request))  # fmt: skip

    def store(fresh: Any) -> bool:
        fresh.request["delivery_comparison"] = report
        return True

    await app.mutate_job(job_id, store)
    request.state.audit_detail = {"delivery_comparison": {"job_id": job_id, "reference_job_id": ref.job_id,
                                                          "overall": report["overall"]}}  # fmt: skip
    return _localize(report)


def reference_beams(record: dict[str, Any], per_beam: dict[int, Any]) -> tuple[list[int] | None, list[str]]:
    """計畫重算要拿哪些射束比：記錄涵蓋全部射束 → None（整個計畫）；只有部分 → 那些射束的編號。
    計畫重算裡沒有那些射束各自的劑量 → 原因（跟整個計畫比，沒照的射束一定讓 γ 不過）。"""
    if not record.get("beams_not_recorded"):
        return None, []
    beams = sorted(int(n) for n in record.get("beams") or [])
    missing = [n for n in beams if n not in per_beam]
    if not beams or missing:
        return None, ["計畫重算沒有記錄裡射束各自的劑量：不能只取記錄照的射束比較（重新算一次計畫）"]
    return beams, []


def _to_primary(session: Any, for_uid: str) -> np.ndarray:
    fg = next((f for f in session.frame_groups if f.frame_of_reference_uid == for_uid), None)
    return fg.matrix if fg is not None else np.eye(4)


def _structures(session: Any, request: Request) -> list[Any]:
    """DVH 比較的結構（同驗算報告：靶區先、身體最後；看不到的不列）。"""
    from .. import dosecalc_report as rep
    from .. import planning as pl
    from ..dvh import DvhTarget
    from .deps import readable_structure

    rows = [(r, rep.role_of(r)) for r in pl.structure_rows(session)]
    rows = [(r, role) for r, role in rows if role is not None]
    rows.sort(key=lambda x: {"target": 0, "body": 2}.get(x[1], 1))
    out = []
    for r, role in rows[: rep.MAX_STRUCTURES]:
        try:
            st = readable_structure(session, r["structure_id"], None, request)
        except Exception:  # noqa: BLE001 - 帶時間軸的、看不到的：不列
            continue
        out.append((DvhTarget(structure_id=st.structure_id, name=st.name, color_rgb=st.color_rgb, block=st.block,
                              offset_ijk=tuple(int(v) for v in st.offset_ijk),  # type: ignore[arg-type]
                              grid=session.mask_grid_for(st.frame_of_reference_uid).grid,
                              to_primary=_to_primary(session, st.frame_of_reference_uid)), role))  # fmt: skip
    return out
