"""影像配準：工作（剛性、形變）、病例裡的配準（存的 ＋ 匯入的 DIR）與它們的用途。

* `GET    /studies/{id}/registrations`                       ：配準清單、我的配準工作、引擎（GPU 可不可以用）
* `POST   /studies/{id}/registrations`                       ：`{fixed_series_id?, moving_series_id,
  type: rigid|deformable, method?, region?: body|none|<structure_id>, start?: current|moments,
  rigid?: run|current, params?}` → job
* `GET    /studies/{id}/registrations/jobs/{job}`            ：工作狀態與結果（指標、地標 TRE）
* `DELETE /studies/{id}/registrations/jobs/{job}`            ：取消
* `POST   /studies/{id}/registrations/jobs/{job}/accept`     ：`{apply_to_frame_group?, label?}` → 存成病例的配準
  （剛性預設也換掉病例的對位，`source: auto`）
* `DELETE /studies/{id}/registrations/{reg}`                 ：刪掉存的配準（匯入的 DIR 不能刪）
* `POST   /studies/{id}/registrations/{reg}/align`           ：用它的剛性部分當病例的對位
* `GET    /studies/{id}/registrations/{reg}/field`           ：顯示用的粗位移場（變形網格線）
* `GET    /studies/{id}/registrations/{reg}/landmarks`       ：地標對的 TRE（目前的對位、剛性、形變）
* `POST   /studies/{id}/registrations/{reg}/display`         ：`{what: magnitude|jacobian|warped_image}` → 暫存圖層
* `POST   /studies/{id}/registrations/{reg}/propagate`       ：`{structure_ids, direction?}` → 結構傳到另一個空間
* `POST   /studies/{id}/registrations/{reg}/export`          ：`{purpose: download|library, anonymize?}` → REG／DIR 檔

劑量搬到另一個解剖（形變）在劑量運算的「套用 REG」（`routes_dose_ops`）；當日影像的劑量計算用
`options.registration_id`（`dosecalc_jobs`）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import uuid
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Request, Response

from .. import registration_jobs as rj
from .. import registration_map as rmap
from .. import registration_store as store
from ..i18n import localized_route_class, translate
from ..jobs import TERMINAL, new_job
from ..limits import run_cpu
from .deps import (
    API,
    AppState,
    actor,
    job_finished,
    push_case,
    push_scene_to_case,
    readable_structure,
    session_for_study,
    state,
)

router = APIRouter(route_class=localized_route_class())
KIND = rj.KIND
PROPAGATE_MAX = 40
WARPED_IMAGE_MAX_VOXELS = 40_000_000
"""變形後的影像（顯示用）最多幾個體素：超過就在切面內每 2 格取 1 格（還在 fixed 的空間）。"""
JACOBIAN_DISPLAY_MAX = 2.0
DISPLACEMENT_DISPLAY_MAX_MM = 10.0
DISPLACEMENT_LINE_MM = 3.0


def _session(app: AppState, request: Request, study_id: str) -> Any:
    try:
        return session_for_study(app, request, study_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STUDY", "study_id": study_id}) from exc


def _reject(code: str, problems: list[str], status: int = 422) -> HTTPException:
    msgs = [translate(p) for p in problems]
    return HTTPException(status_code=status, detail={"code": code, "message": "；".join(msgs), "problems": msgs})


def _row(job: Any) -> dict[str, Any]:
    return {**job.to_wire(), "summary": job.request.get("summary") or {}, "accepted": job.request.get("accepted")}


async def _job(app: AppState, session: Any, job_id: str, request: Request) -> Any:
    job = await (await app.job_queue_async()).get(job_id)
    if job is None or job.kind != KIND or job.case_id != session.case.case_id or job.requested_by != actor(request):
        raise HTTPException(status_code=404, detail={"code": "NO_JOB", "job_id": job_id})
    return job


def _resolve(session: Any, reg_id: str, *, with_field: bool = True) -> rmap.Registration:
    try:
        return store.resolve(session, reg_id, with_field=with_field)
    except store.RegistrationNotFound as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_REGISTRATION", "registration_id": reg_id}) from exc
    except (FileNotFoundError, ValueError, LookupError) as exc:
        raise _reject("FIELD_GONE", ["這個配準的位移場讀不到（資料目錄被清掉或檔案壞了）"], status=410) from exc


def _to_primary(session: Any) -> dict[str, np.ndarray]:
    return {g.frame_of_reference_uid: g.matrix for g in session.frame_groups}


# ── 清單、送出、工作 ───────────────────────────────────────────────────────────


@router.get(API + "/studies/{study_id}/registrations")
async def list_registrations(study_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    from ..registration import engine

    session = _session(app, request, study_id)
    jobs = await (await app.job_queue_async()).list(session.case.case_id, limit=200)
    user = actor(request)
    return {
        "devices": engine.devices(),
        "registrations": store.entries(session),
        "jobs": [_row(j) for j in jobs if j.kind == KIND and j.requested_by == user],
    }


@router.post(API + "/studies/{study_id}/registrations", status_code=202)
async def submit_registration(study_id: str, body: dict[str, Any], request: Request,
                              app: AppState = Depends(state)) -> Any:  # fmt: skip
    session = _session(app, request, study_id)
    user = actor(request)
    region = body.get("region", "body")
    structure = None
    if region not in (None, "body", "none"):
        if not isinstance(region, str):
            raise _reject("BAD_REGION", ["region 要是 body、none 或一個結構的 id"])
        structure = readable_structure(session, region, None, request)
    try:
        package, summary = await run_cpu(lambda: rj.prepare(session, body, structure=structure))
    except rj.PrepareError as exc:
        raise _reject(exc.code, exc.problems) from exc
    job = new_job(session.case.case_id, KIND, {"study_id": study_id, "summary": summary}, requested_by=user)
    work = rj.work_root() / job.job_id
    job.request["work_dir"] = str(work)
    await run_cpu(rj.write_package, work, package)
    await (await app.job_queue_async()).enqueue(job)
    session.case.jobs[job.job_id] = job.to_wire()
    request.state.audit_detail = {"registration": {"job_id": job.job_id, **{k: summary[k] for k in (
        "type", "method", "fixed_series_id", "moving_series_id", "region")}}}  # fmt: skip
    return _row(job)


@router.get(API + "/studies/{study_id}/registrations/jobs/{job_id}")
async def get_registration_job(study_id: str, job_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    session = _session(app, request, study_id)
    return _row(await _job(app, session, job_id, request))


@router.delete(API + "/studies/{study_id}/registrations/jobs/{job_id}", status_code=204)
async def cancel_registration(study_id: str, job_id: str, request: Request, app: AppState = Depends(state)) -> Response:
    """取消還在跑的配準。已經結束的回 409 JOB_FINISHED（工作留在清單，不會刪）。"""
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
    request.state.audit_detail = {"registration_cancel": {"job_id": job_id}}
    return Response(status_code=204)


async def _apply_rigid(app: AppState, session: Any, matrix: np.ndarray, fixed_for: str, moving_for: str,
                       description: str) -> dict[str, Any]:  # fmt: skip
    """配準的剛性部分（moving → fixed）換成病例的對位：次要的那一邊的 FrameGroup 換掉（同一個 FoR 的一起換）。"""
    from rtgaia_geom import FrameGroup, RegistrationInfo

    from ..registration_dicom import matrix_type

    if matrix_type(matrix) != "RIGID":
        raise _reject("NOT_RIGID", ["這個配準的矩陣不是剛性的，不能當成對位"])
    to_p = _to_primary(session)
    groups = {g.frame_of_reference_uid: g for g in session.frame_groups}
    if fixed_for not in groups or moving_for not in groups:
        raise _reject("NO_FRAME_GROUP", ["這組影像沒有對位資訊"])
    if fixed_for == moving_for:
        raise _reject("SAME_FRAME", ["兩組影像在同一個空間：沒有對位可以換"])
    if groups[moving_for].role == "secondary":
        target, m = moving_for, to_p[fixed_for] @ matrix
    elif groups[fixed_for].role == "secondary":
        target, m = fixed_for, to_p[moving_for] @ np.linalg.inv(matrix)
    else:
        raise _reject("F5", ["primary 的對位不能換"])
    old = groups[target]
    new = FrameGroup.secondary_rigid(
        old.frame_of_reference_uid, old.series_id, m, mask_grid_id=old.mask_grid_id,
        registration=RegistrationInfo(source="auto", sop_instance_uid=None, matrix_type="RIGID",
                                      description=description[:120]),
    )  # fmt: skip
    session.frame_groups = tuple(
        replace(new, series_id=fg.series_id)
        if fg.role == "secondary" and fg.frame_of_reference_uid == target
        else fg
        for fg in session.frame_groups
    )
    await push_scene_to_case(app, session)
    return new.to_wire()


@router.post(API + "/studies/{study_id}/registrations/jobs/{job_id}/accept", status_code=201)
async def accept_registration(study_id: str, job_id: str, body: dict[str, Any], request: Request,
                              app: AppState = Depends(state)) -> Any:  # fmt: skip
    """完成的工作 → 病例的配準（transform，`registration: true`；形變的位移場複製到 `registrations/`）。"""
    session = _session(app, request, study_id)
    user = actor(request)
    job = await _job(app, session, job_id, request)
    if job.status != "done":
        raise HTTPException(status_code=409, detail={"code": "NOT_DONE", "status": job.status,
                                                     "message": translate("配準還沒完成")})  # fmt: skip
    res = (job.result or {}).get("registration") or await run_cpu(rj.read_result, job)
    if res is None:
        raise _reject("RESULT_GONE", ["配準的結果已經不在了（資料目錄被清掉）"], status=410)
    summary = job.request.get("summary") or {}
    reg_id = job.request.get("accepted")
    if reg_id is None or reg_id not in session.transforms:
        created = datetime.now(UTC).isoformat(timespec="seconds")
        deformable = res.get("type") == "deformable"
        d = res.get("deformable") or {}
        spec: dict[str, Any] = {
            "kind": "deformable" if deformable else "rigid", "registration": True,
            "fixed_series_id": summary.get("fixed_series_id"), "moving_series_id": summary.get("moving_series_id"),
            "fixed_frame_of_reference_uid": summary.get("fixed_frame_of_reference_uid"),
            "moving_frame_of_reference_uid": summary.get("moving_frame_of_reference_uid"),
            "matrix": res["matrix"], "method": d.get("method") if deformable else "rigid", "source": "auto",
            "job_id": job_id, "created_by": user, "created_at": created,
            "label": str(body.get("label") or "")[:64],
            "metrics": {"rigid": res.get("rigid"), "deformable": d or None,
                        "landmarks": (res.get("landmarks") or {}).get("summary")},
        }  # fmt: skip
        if deformable:
            ref = f"reg_{job_id}"
            try:
                await run_cpu(store.copy_artifact, rj.out_dir(job), ref)
            except FileNotFoundError as exc:
                raise _reject("RESULT_GONE", ["配準的結果已經不在了（資料目錄被清掉）"], status=410) from exc
            spec["dvf_ref"] = ref
            spec["grid"] = (await run_cpu(store.load_artifact, ref))[1].to_wire()
        reg_id = app.store.register_transform(session, spec)

        def mark(fresh: Any, rid: str = reg_id) -> bool:
            fresh.request["accepted"] = rid
            return True

        await app.mutate_job(job_id, mark)
        job.request["accepted"] = reg_id
    spec = session.transforms[reg_id]
    out: dict[str, Any] = {"registration": next(e for e in store.entries(session) if e["registration_id"] == reg_id)}
    apply = body.get("apply_to_frame_group", spec["kind"] == "rigid")
    if not isinstance(apply, bool):
        raise _reject("BAD_APPLY", ["apply_to_frame_group 要是 true 或 false"])
    if apply:
        out["frame_group"] = await _apply_rigid(
            app, session, np.asarray(spec["matrix"], dtype=np.float64).reshape(4, 4),
            str(spec["fixed_frame_of_reference_uid"]), str(spec["moving_frame_of_reference_uid"]),
            translate("自動配準") + f" {job_id}",
        )  # fmt: skip
    else:
        await app.persist_case(session.case)
    request.state.audit_detail = {"registration_accept": {"job_id": job_id, "registration_id": reg_id,
                                                          "applied": apply}}  # fmt: skip
    return out


# ── 病例的配準 ────────────────────────────────────────────────────────────────


@router.delete(API + "/studies/{study_id}/registrations/{reg_id}", status_code=204)
async def delete_registration(study_id: str, reg_id: str, request: Request, app: AppState = Depends(state)) -> Response:
    session = _session(app, request, study_id)
    spec = session.transforms.get(reg_id)
    if spec is None or not store.is_registration(spec):
        if any(e["reg_id"] == reg_id for e in session.dataset.deformable_registrations):
            raise _reject("READ_ONLY", ["匯入的 DICOM 配準不能刪（它是資料庫裡的檔案）"])
        raise HTTPException(status_code=404, detail={"code": "NO_REGISTRATION", "registration_id": reg_id})
    session.transforms.pop(reg_id)
    session.case.touch()
    if spec.get("dvf_ref") and not any(s.get("dvf_ref") == spec["dvf_ref"] for s in session.transforms.values()):
        await run_cpu(store.delete_artifact, str(spec["dvf_ref"]))
    await app.persist_case(session.case)
    request.state.audit_detail = {"registration_delete": {"registration_id": reg_id}}
    return Response(status_code=204)


@router.post(API + "/studies/{study_id}/registrations/{reg_id}/align")
async def align_with_registration(study_id: str, reg_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    session = _session(app, request, study_id)
    reg = _resolve(session, reg_id, with_field=False)
    fg = await _apply_rigid(app, session, reg.matrix, reg.fixed_frame_of_reference_uid,
                            reg.moving_frame_of_reference_uid,
                            translate("配準的剛性部分") + f" {reg_id}"[:60])  # fmt: skip
    request.state.audit_detail = {"registration_align": {"registration_id": reg_id}}
    return {"frame_group": fg}


@router.get(API + "/studies/{study_id}/registrations/{reg_id}/field")
async def registration_field(study_id: str, reg_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    """顯示用的粗位移場：`data` 是 base64 的 float32（little endian）(z, y, x, 3) mm，在 `grid`（fixed 的空間）上。"""
    session = _session(app, request, study_id)
    reg = await run_cpu(_resolve, session, reg_id)
    if not reg.deformable:
        raise _reject("NOT_DEFORMABLE", ["這個配準沒有形變"])
    sub, g = await run_cpu(rmap.coarse_field, reg)
    return {
        "registration_id": reg_id, "grid": g.to_wire(), "frame_of_reference_uid": reg.fixed_frame_of_reference_uid,
        "max_mm": round(rmap.max_displacement(reg), 3),
        "data": base64.b64encode(np.ascontiguousarray(sub, dtype="<f4").tobytes()).decode("ascii"),
    }  # fmt: skip


@router.get(API + "/studies/{study_id}/registrations/{reg_id}/landmarks")
async def registration_landmarks(study_id: str, reg_id: str, request: Request, app: AppState = Depends(state)) -> Any:
    session = _session(app, request, study_id)
    reg = await run_cpu(_resolve, session, reg_id)
    to_p = _to_primary(session)
    pairs = rmap.landmark_pairs(session.case.measurements, reg, to_p)
    current = None
    if reg.fixed_frame_of_reference_uid in to_p and reg.moving_frame_of_reference_uid in to_p:
        current = np.linalg.inv(to_p[reg.fixed_frame_of_reference_uid]) @ to_p[reg.moving_frame_of_reference_uid]
    return {"registration_id": reg_id, **(await run_cpu(rmap.landmark_tre, pairs, reg, current))}


def _leaf(text: str) -> dict[str, Any]:
    return {"label": text, "sop_instance_uid": "", "dose_type": "", "summation_type": "", "plan_sop_uids": [],
            "result_dose_type": ""}  # fmt: skip


def _host(series: Any, grid: Any) -> Any:
    from ..dataset import DatasetSeries

    return DatasetSeries(series_id="_", grid=grid, role=series.role, modality="RTDOSE", image=lambda _g, _f=0: None,
                         kind="dose", dtype="float32", meta=dict(series.meta or {}))  # fmt: skip


@router.post(API + "/studies/{study_id}/registrations/{reg_id}/display", status_code=201)
async def display_registration(study_id: str, reg_id: str, body: dict[str, Any], request: Request,
                               app: AppState = Depends(state)) -> Any:  # fmt: skip
    """顯示用的暫存圖層（只有自己看得到、關掉病例就沒了）：`magnitude` 位移大小 |u|（mm）、`jacobian`
    det(I ＋ ∇u)（都在形變網格上，fixed 的空間）、`warped_image` moving 影像變形到 fixed 的解剖（融合比較用）。"""
    from .. import dataset_io
    from ..dataset import DatasetSeries
    from ..dose_ops import MAX_DERIVED_PER_USER
    from .routes_dose_ops import _register_derived, _result_row

    session = _session(app, request, study_id)
    user = actor(request)
    what = body.get("what")
    if what not in ("magnitude", "jacobian", "warped_image"):
        raise _reject("BAD_WHAT", ["what 要是 magnitude、jacobian 或 warped_image"])
    if len(session.case.derived_series(user)) >= MAX_DERIVED_PER_USER:
        raise _reject("TOO_MANY_RESULTS", [f"暫存結果最多 {MAX_DERIVED_PER_USER} 個；請先丟棄不要的"])
    reg = await run_cpu(_resolve, session, reg_id)
    fixed = next((s for s in session.dataset.image_series
                  if s.frame_of_reference_uid == reg.fixed_frame_of_reference_uid
                  and not isinstance((s.params or {}).get("derived"), dict)), None)  # fmt: skip
    moving = next((s for s in session.dataset.image_series
                   if s.frame_of_reference_uid == reg.moving_frame_of_reference_uid
                   and not isinstance((s.params or {}).get("derived"), dict)), None)  # fmt: skip
    if fixed is None or moving is None:
        raise _reject("SPACE_NOT_IN_CASE", ["配準的兩個空間要都有影像在病例裡"])
    prefer_f, prefer_m = reg.meta.get("fixed_series_id"), reg.meta.get("moving_series_id")
    fixed = next((s for s in session.dataset.image_series if s.series_id == prefer_f), fixed)
    moving = next((s for s in session.dataset.image_series if s.series_id == prefer_m), moving)
    name = reg.meta.get("label") or f"{moving.modality} → {fixed.modality}"
    if what == "warped_image":
        g = fixed.grid
        if g.voxel_count > WARPED_IMAGE_MAX_VOXELS:
            from rtgaia_geom import Grid

            d = g.direction_matrix
            # 2 × 2 的盒中心（跟 DisplayGrid 的降採樣同一個約定）
            origin = np.asarray(g.origin) + d[:, 0] * g.spacing[0] / 2 + d[:, 1] * g.spacing[1] / 2
            g = Grid(size=(max(1, g.size[0] // 2), max(1, g.size[1] // 2), g.size[2]),
                     spacing=(g.spacing[0] * 2, g.spacing[1] * 2, g.spacing[2]),
                     origin=tuple(float(v) for v in origin),  # type: ignore[arg-type]
                     direction=g.direction, frame_of_reference_uid=g.frame_of_reference_uid)  # fmt: skip

        def warp() -> np.ndarray:
            vol = np.asarray(dataset_io.volume(session.dataset, moving, 0), dtype=np.float32)
            fill = float(min(-1024.0, float(vol.min()))) if vol.size else -1024.0
            out = rmap.resample_mapped(vol, moving.grid, g, reg.fixed_to_moving, outside=fill)
            return np.clip(np.rint(out), -32768, 32767).astype(np.int16)

        values = await run_cpu(warp)
        created = datetime.now(UTC).isoformat(timespec="seconds")
        sid = f"regimg_{uuid.uuid4().hex[:12]}"
        text = f"{name} (DIR → {fixed.modality})" if reg.deformable else f"{name} (→ {fixed.modality})"
        series = DatasetSeries(
            series_id=sid, grid=g, role="secondary", modality=moving.modality, image=lambda _g, _f=0, _v=values: _v,
            default_window=moving.default_window, kind="image", dtype="int16",
            meta={**dict(moving.meta or {}), "series_description": text, "series_date": created[:10].replace("-", "")},
            params={"derived": {"owner": user, "created_at": created, "op": "registration", "kind": "warped_image",
                                "registration_id": reg_id, "text": text}},
        )  # fmt: skip
        session.case.add_derived_dose(series)
        for s in app.store.sessions_of(session.case.case_id):
            if s.user == user:
                layer = next((x for x in s.layers() if x["layerId"] == f"image:{sid}"), None)
                if layer is not None:
                    await app.publish(s.session_id, "layer.add", layer)
        request.state.audit_detail = {"registration_display": {"registration_id": reg_id, "what": what}}
        return {"series_id": sid, "layer_id": f"image:{sid}", "text": text, "kind": "warped_image"}
    if not reg.deformable:
        raise _reject("NOT_DEFORMABLE", ["這個配準沒有形變"])
    assert reg.grid is not None
    if what == "magnitude":
        values = await run_cpu(rmap.magnitude, reg)
        text = f"{name} DIR |u| mm"
        params = {"max_gy": DISPLACEMENT_DISPLAY_MAX_MM, "min_gy": 0.0, "max_mm": DISPLACEMENT_DISPLAY_MAX_MM,
                  "threshold_mm": DISPLACEMENT_LINE_MM}  # fmt: skip
    else:
        values = await run_cpu(rmap.jacobian_map, reg)
        text = f"{name} DIR Jacobian"
        params = {"max_gy": JACOBIAN_DISPLAY_MAX, "min_gy": 0.0, "max_mm": JACOBIAN_DISPLAY_MAX,
                  "threshold_mm": 1.0, "field": "jacobian", "isolines": False}  # fmt: skip
    series = await _register_derived(
        app, session, user, values=np.ascontiguousarray(values, dtype=np.float32), node=_leaf(text), text=text,
        grid_series=_host(fixed, reg.grid), warnings=[], registration_sops=[],
        extra={"op": "registration", "a": None, "b": None, "k": None, "registration_id": reg_id, "field": what},
        params_override={"quantity": "displacement", "units": "MM" if what == "magnitude" else "", "dose_scale":
                         "displacement", "dose_type": "", "summation_type": "", "referenced_plan_sop_uids": [],
                         **params},
    )  # fmt: skip
    request.state.audit_detail = {"registration_display": {"registration_id": reg_id, "what": what}}
    return {**_result_row(series), "layer_id": f"dose:{series.series_id}", "kind": what}


async def add_propagated_structure(
    app: AppState, session: Any, request: Request, src: Any, block: np.ndarray, offset: tuple[int, int, int],
    for_uid: str, note: str,
) -> dict[str, Any]:  # fmt: skip
    """傳過去的結構：新的「名稱 (DIR)」（待審、來源 post-process、版本說明記來源），進我在那個空間的工作集。
    回 `{structure_id, source_structure_id, name}`；layer.add 由呼叫端在全部建好後推。"""
    from rtgaia_geom import Provenance
    from rtgaia_geom.hashing import payload_content_hash

    from ..state import MODULE_VERSION, StructureState, StructureVersion
    from .routes_structures import _target_work_set

    user = actor(request)
    size = (int(block.shape[2]), int(block.shape[1]), int(block.shape[0]))
    new_id = session.case.unique_structure_id(f"{src.structure_id}_dir1", sep="_")
    st = StructureState(
        structure_id=new_id, name=f"{src.name} (DIR)"[:64], color_rgb=src.color_rgb,
        frame_of_reference_uid=for_uid, offset_ijk=offset, size_ijk=size, block=block,
        content_hash=payload_content_hash(offset_ijk=offset, size_ijk=size, data=block.tobytes(), prefix="mh_"),
        provenance=Provenance(source="post-process", module_version=f"{MODULE_VERSION}+dir",
                              parent_hash=src.content_hash),
        status="under_review", tg263_code=src.tg263_code, interpreted_type=src.interpreted_type,
        default_visible=True, structure_set_id=_target_work_set(session, request, for_uid, None),
        created_by=user, updated_by=user,
    )  # fmt: skip
    st.versions[0] = StructureVersion(**{**st.versions[0].__dict__, "kind": "copy",
                                         "note": f"{note} ← {src.structure_id}@{src.head.version_id}"})  # fmt: skip
    session.structures[st.key] = st
    return {"structure_id": new_id, "source_structure_id": src.structure_id, "name": st.name}


async def announce_structures(app: AppState, session: Any, created: list[dict[str, Any]], sets_before: int) -> None:
    from .routes_structures import announce_new_work_set

    session.case.touch()
    await announce_new_work_set(app, session, sets_before)
    for c in created:
        layer = next(x for x in session.layers() if x["contentRef"] == c["structure_id"])
        await push_case(app, session, "layer.add", layer)


@router.post(API + "/studies/{study_id}/registrations/{reg_id}/propagate", status_code=201)
async def propagate_with_registration(study_id: str, reg_id: str, body: dict[str, Any], request: Request,
                                      app: AppState = Depends(state)) -> Any:  # fmt: skip
    """結構傳到另一個空間：moving 的結構 → fixed 的解剖（mask(x) ＝ mask_moving(A⁻¹(x ＋ u(x)))）、fixed 的結構 →
    moving（經反變換）。兩個空間是同一個 FoR（例：4DCT 的相位）時用 `direction`（`to_fixed` 預設｜`to_moving`）。"""
    session = _session(app, request, study_id)
    ids = body.get("structure_ids")
    if not isinstance(ids, list) or not ids or len(ids) > PROPAGATE_MAX or not all(isinstance(x, str) for x in ids):
        raise _reject("BAD_STRUCTURES", [f"structure_ids 要是 1–{PROPAGATE_MAX} 個結構 id"])
    direction = body.get("direction")
    if direction not in (None, "to_fixed", "to_moving"):
        raise _reject("BAD_DIRECTION", ["direction 要是 to_fixed 或 to_moving"])
    reg = await run_cpu(_resolve, session, reg_id)
    reach = rmap.max_displacement(reg)
    created, empty, skipped = [], [], []
    sets_before = len(session.case.structure_sets)
    for sid in dict.fromkeys(ids):
        src = readable_structure(session, sid, None, request)
        f_for, m_for = reg.fixed_frame_of_reference_uid, reg.moving_frame_of_reference_uid
        way = direction or ("to_fixed" if src.frame_of_reference_uid == m_for else "to_moving")
        if (way == "to_fixed" and src.frame_of_reference_uid != m_for) or (
            way == "to_moving" and src.frame_of_reference_uid != f_for
        ):
            skipped.append(src.name)
            continue
        dst_for = f_for if way == "to_fixed" else m_for
        try:
            src_grid = session.mask_grid_for(src.frame_of_reference_uid).grid
            dst_grid = session.mask_grid_for(dst_for).grid
        except KeyError:
            skipped.append(src.name)
            continue
        rigid = reg.matrix if way == "to_fixed" else reg.matrix_inv
        out = await run_cpu(rmap.propagate_block, src.block, tuple(int(v) for v in src.offset_ijk), src_grid, dst_grid,
                            reg.mapper(way), rigid, reach)  # fmt: skip
        if out is None:
            empty.append(src.name)
            continue
        created.append(await add_propagated_structure(app, session, request, src, out[0], out[1], dst_for,
                                                      f"DIR {reg_id}"))  # fmt: skip
    await announce_structures(app, session, created, sets_before)
    new_ids = [c["structure_id"] for c in created]
    request.state.audit_detail = {"registration_propagate": {"registration_id": reg_id, "structures": new_ids}}
    return {"created": created, "empty": empty, "skipped": skipped}


SAVE_PURPOSES = ("download", "library")


@router.post(API + "/studies/{study_id}/registrations/{reg_id}/export", status_code=202)
async def export_registration(study_id: str, reg_id: str, body: dict[str, Any], request: Request,
                              app: AppState = Depends(state)) -> Any:  # fmt: skip
    """存的配準 → DICOM（剛性 REG、形變 DIR）：檔案在 API 行程組好，交給匯出 job（下載、匯出紀錄、送到節點、存入
    資料庫都走 RS 匯出那一套）。存入資料庫的那一份記在配準上（之後存劑量時參照它，不再另外匯出）。"""
    session = _session(app, request, study_id)
    spec = session.transforms.get(reg_id)
    if spec is None or not store.is_registration(spec):
        if any(e["reg_id"] == reg_id for e in session.dataset.deformable_registrations):
            raise _reject("ALREADY_DICOM", ["這個配準本來就是 DICOM 檔（在資料庫裡）"])
        raise HTTPException(status_code=404, detail={"code": "NO_REGISTRATION", "registration_id": reg_id})
    purpose = body.get("purpose", "download")
    if purpose not in SAVE_PURPOSES:
        raise _reject("BAD_PURPOSE", ["purpose 必須是 download 或 library"])
    if "anonymize" in body and not isinstance(body["anonymize"], bool):
        raise _reject("BAD_ANONYMIZE", ["anonymize 必須是布林"])
    anonymize = bool(body.get("anonymize", True))
    out = await enqueue_registration_export(app, session, reg_id, purpose=purpose, anonymize=anonymize,
                                            user=actor(request))  # fmt: skip
    request.state.audit_detail = {"registration_export": {"registration_id": reg_id, "purpose": purpose}}
    return {"job_id": out["job_id"], "case_id": session.case.case_id, "status": out["status"]}


async def enqueue_registration_export(app: AppState, session: Any, reg_id: str, *, purpose: str, anonymize: bool,
                                      user: str) -> dict[str, Any]:  # fmt: skip
    """存的配準 → REG／DIR 檔 → 匯出 job。回 `{job_id, status, sop_instance_uid, sop_class_uid}`。
    `purpose=library`：存入資料庫的 SOP 記在配準上（`spec["dicom"]`，跟病例一起存），劑量存檔時參照它。"""
    return await commit_registration_export(
        app, session, await build_registration_export(app, session, reg_id, purpose=purpose, anonymize=anonymize,
                                                      user=user))  # fmt: skip


@dataclass
class RegistrationExport:
    """建好、還沒排入的配準匯出（`commit_registration_export` 才排入）：跟劑量一起存時，RTDOSE 建失敗就不留下
    沒人參照的配準檔。"""

    reg_id: str
    job: Any
    data: bytes
    sop_instance_uid: str
    sop_class_uid: str
    series_instance_uid: str
    save_to_library: bool


async def build_registration_export(app: AppState, session: Any, reg_id: str, *, purpose: str, anonymize: bool,
                                    user: str) -> RegistrationExport:  # fmt: skip
    """REG／DIR 檔與匯出 job（不排入、不改配準）。"""
    from .. import registration_dicom as rd
    from ..rtstruct import read_identity

    spec = session.transforms[reg_id]
    save_to_library = purpose == "library"
    if save_to_library and not app.library_root:
        raise _reject("NO_LIBRARY", ["沒有設定資料庫目錄，不能存入資料庫"])
    reg = await run_cpu(_resolve, session, reg_id)
    fixed = next((s for s in session.dataset.image_series if s.series_id == spec.get("fixed_series_id")), None)
    moving = next((s for s in session.dataset.image_series if s.series_id == spec.get("moving_series_id")), None)
    if fixed is None or moving is None:
        raise _reject("SPACE_NOT_IN_CASE", ["配準的兩個空間要都有影像在病例裡"])
    want_identity = save_to_library or not anonymize
    identity = None
    forced_reason = None
    if want_identity:
        if fixed.source_path:
            identity = await asyncio.to_thread(read_identity, fixed.source_path)
        else:
            if save_to_library:
                raise _reject("NO_IDENTITY", ["假體沒有真實病人識別，不能存入資料庫"])
            forced_reason = "假體沒有真實病人識別，只能匿名"
    study_uid = str((fixed.meta or {}).get("study_instance_uid") or session.dataset.study_id)
    method = spec.get("method") or "rigid"
    description = (f"RT-Gaia DIR ({method})" if reg.deformable else "RT-Gaia registration")[:64]

    def work() -> bytes:
        if reg.deformable:
            assert reg.dvf is not None and reg.grid is not None
            ds = rd.build_deformable_registration(fixed=fixed, moving=moving, matrix=reg.matrix, dvf=reg.dvf,
                                                  grid=reg.grid, study_uid=study_uid, identity=identity,
                                                  description=description, operator=user)  # fmt: skip
        else:
            ds = rd.build_spatial_registration(fixed=fixed, moving=moving, matrix=reg.matrix, study_uid=study_uid,
                                               identity=identity, description=description, operator=user)  # fmt: skip
        buf = io.BytesIO()
        ds.save_as(buf, enforce_file_format=True)
        return buf.getvalue()

    data = await run_cpu(work)
    import pydicom

    back = pydicom.dcmread(io.BytesIO(data), stop_before_pixels=True)
    text = f"{'DIR' if reg.deformable else 'REG'} {moving.modality} → {fixed.modality}"
    job = new_job(session.case.case_id, "export", {"format": "reg", "registration_id": reg_id,
                                                   "save_to_library": save_to_library, "anonymize": identity is None,
                                                   "derived_text": text}, requested_by=user)  # fmt: skip
    job.request["prebuilt_result"] = {
        "result_uid": str(back.SOPInstanceUID), "series_instance_uid": str(back.SeriesInstanceUID),
        "sop_class_uid": str(back.SOPClassUID), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
        "anonymized": identity is None, "derived_text": text, "source_patient_id": (fixed.meta or {}).get("patient_id"),
        **({"anonymize_forced_reason": forced_reason} if forced_reason else {}),
        **({"patient_id": identity["PatientID"]} if identity is not None else {}),
    }  # fmt: skip
    return RegistrationExport(reg_id, job, data, str(back.SOPInstanceUID), str(back.SOPClassUID),
                              str(back.SeriesInstanceUID), save_to_library)  # fmt: skip


async def commit_registration_export(app: AppState, session: Any, ex: RegistrationExport) -> dict[str, Any]:
    """排入 `build_registration_export` 建好的匯出；存入資料庫的記在配準上。"""
    job = ex.job
    job.request["prebuilt_blob_key"] = app.export_blobs_put(job.job_id, ex.data)
    await (await app.job_queue_async()).enqueue(job)
    session.case.jobs[job.job_id] = job.to_wire()
    if ex.save_to_library:
        spec = session.transforms[ex.reg_id]
        spec["dicom"] = {"sop_instance_uid": ex.sop_instance_uid, "sop_class_uid": ex.sop_class_uid,
                         "series_instance_uid": ex.series_instance_uid, "export_job_id": job.job_id}  # fmt: skip
        session.case.touch()
        await app.persist_case(session.case)
    return {"job_id": job.job_id, "status": job.status, "sop_instance_uid": ex.sop_instance_uid,
            "sop_class_uid": ex.sop_class_uid}  # fmt: skip


async def library_copy(app: AppState, spec: dict[str, Any]) -> dict[str, Any] | None:
    """配準存入資料庫的那一份（`spec["dicom"]`）還能不能參照：在資料庫裡，或存入的工作還在排隊／跑 → 可以；
    存入失敗、或存好之後被刪掉 → 不行（None）。"""
    saved = spec.get("dicom") or {}
    uid = str(saved.get("sop_instance_uid") or "")
    if not uid:
        return None
    if (await app.library_index_async()).series_of_sop(uid) is not None:
        return saved
    job_id = saved.get("export_job_id")
    job = await (await app.job_queue_async()).get(str(job_id)) if job_id else None
    if job is not None and job.status in ("queued", "running"):
        return saved
    if job is not None and job.status == "done":  # 剛存好、索引還沒重掃
        if (await app.library_index_async(rescan=True)).series_of_sop(uid) is not None:
            return saved
    return None
