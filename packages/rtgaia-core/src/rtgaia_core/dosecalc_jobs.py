"""劑量計算工作：從病例準備計算封包 → `dosecalc` job → 引擎子行程 → 結果載回成暫存劑量。

* **準備**（API 行程，`prepare`）：讀 RTPLAN（`rtgaia_dosecalc.from_rtplan`，不支援的拒算並列原因）；
  CT 要是計畫那個空間的 CT；CT 校正曲線依機型與 kVp 對（對不到用內建的通用曲線並標出）；射束模型依能量與模式挑；
  劑量網格預設用 TPS 劑量的網格（病例裡有引用這份計畫、同一個空間的劑量時），沒有就照 CT 的範圍 2.5 mm。
  封包寫到 `RTGAIA_DATA_DIR/dosecalc/<job>/in`。
* **執行**（worker，`run_dosecalc`）：`python -m rtgaia_dosecalc run` 子行程；每秒讀 `progress.json` 寫回工作進度並推
  `job.progress`；工作在別處結束（取消）就把子行程殺掉。結果留在 `…/<job>/out`（worker 與 API 要共用資料目錄）。
* **載回**（API，`routes_dosecalc`）：結果 → 暫存劑量（只有發起的人看得到，跟劑量運算的暫存結果同一套），
  逐射束的另外各一個、預設隱藏；衍生資訊寫引擎、CT 曲線、射束模型、不確定度摘要 —— 存成 RTDOSE 時進
  `DerivationDescription`。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_dosecalc import beam_models, edw, electron_plan, engines
from rtgaia_dosecalc import ct_calibration as cc
from rtgaia_dosecalc.brachy import brachy_plan
from rtgaia_dosecalc.from_rtplan import read_delivery
from rtgaia_dosecalc.package import CalcInput, CalcResult, read_progress
from rtgaia_dosecalc.proton import ion_plan
from rtgaia_geom import Grid

from . import density_overrides
from .blobs import blob_root

DEFAULT_SPACING_MM = 2.5
MAX_DOSE_VOXELS = 24_000_000
"""輸出劑量網格的上限（一份劑量 float32 約 96 MB）：SRS 的 TPS 劑量常是 1 mm 的細網格（PROTEAS P21 是 1629 萬）。"""
DEFAULT_CALC_SPACING_MM: float | None = 4.0
"""Monte Carlo 計分網格的預設間距（mm）：結果再內插回輸出網格（TPS 劑量的網格）。統計雜訊 ∝ 體素體積的 −1/2 次方，
2.5 mm → 4 mm 雜訊約少一半、病人體素少四倍也跑得快；代價是半影被 4 mm 體素平均掉一點。None ＝ 直接算在輸出網格上。"""
PROGRESS_EVERY_SECONDS = 1.0


class PrepareError(ValueError):
    def __init__(self, code: str, problems: list[str]) -> None:
        super().__init__("；".join(problems))
        self.code = code
        self.problems = problems


def work_root() -> Path:
    return blob_root().parent / "dosecalc"


def engine_choice(requested: str | None) -> str:
    rows = engines.available()
    avail = {e["name"]: e for e in rows}
    name = requested or next((e["name"] for e in rows if e.get("ready") and not e.get("test_only")
                              and not e.get("brachy_only")), engines.TOPAS)  # fmt: skip
    e = avail.get(name)
    if e is None:
        raise PrepareError("NO_ENGINE", [f"沒有引擎 {name}"])
    if not e.get("ready"):
        raise PrepareError("ENGINE_NOT_READY", [str(e.get("reason") or f"引擎 {name} 不能用")])
    return name


def plan_entry(session: Any, plan_sop_uid: str) -> dict[str, Any]:
    p = next((x for x in session.dataset.plans if str(x.get("sop_instance_uid") or "") == plan_sop_uid), None)
    if p is None:
        raise PrepareError("NO_PLAN", ["病例裡沒有這份計畫"])
    return p


def prepare(
    session: Any,
    *,
    plan_sop_uid: str,
    engine: str,
    calibrations: list[dict[str, Any]],
    options: dict[str, Any],
    user_models: list[dict[str, Any]] | None = None,
    extras: dict[str, Any] | None = None,
) -> tuple[CalcInput, dict[str, Any]]:
    """回 `(封包, 摘要)`；不能算 → `PrepareError`（列出全部原因）。形變配準（`options.deformable`）的位移場放進
    `extras`（`dvf`、`dvf_grid`）：封包旁邊另外存，載入結果時把劑量映回計畫的解剖。"""
    if engine == engines.PIPELINE_TEST:
        options = {**options, "calc_spacing_mm": None}  # 不是 Monte Carlo：沒有計分網格
    plan = plan_entry(session, plan_sop_uid)
    ion, ion_problems = ion_plan.read_ion_plan(plan["path"])
    proton = ion is not None or ion_problems != [ion_plan.NOT_ION_PLAN]
    record = None
    if options.get("treatment_records"):
        ion, record = _record_delivery(plan, ion, options["treatment_records"], options.get("beam_model_id"))
    brachy, brachy_problems = ((None, [brachy_plan.NOT_BRACHY_PLAN]) if proton
                               else brachy_plan.read_brachy_plan(plan["path"]))  # fmt: skip
    is_brachy = brachy_problems != [brachy_plan.NOT_BRACHY_PLAN]
    brachy_info: dict[str, Any] | None = None
    if proton:
        delivery, model, wedges, engine, options = _proton_model(ion, ion_problems, engine, options)
    elif is_brachy:
        delivery, model, engine, options, brachy_info = _brachy_model(brachy, brachy_problems, engine, options)
        wedges = []
    else:
        if engine == engines.BRACHY:
            raise PrepareError("BRACHY_ENGINE_ONLY", ["近接治療引擎只算近接治療計畫"])
        delivery, problems = read_delivery(plan["path"])
        if delivery is None:
            raise PrepareError("PLAN_NOT_SUPPORTED", problems)
    for_uid = str(plan.get("frame_of_reference_uid") or "")
    cts = [s for s in session.dataset.image_series
           if s.frame_of_reference_uid == for_uid and str(s.modality).upper() == "CT"]  # fmt: skip
    # 同一個空間有好幾組 CT（驗證 CT 跟計畫 CT 同一個空間）：主影像優先
    primary = getattr(session.dataset, "primary", None)
    ct = next((s for s in cts if primary is not None and s.series_id == primary.series_id), cts[0] if cts else None)
    if ct is None:
        raise PrepareError("NO_CT", ["病例裡沒有這份計畫所在空間的 CT（劑量要在計畫 CT 上算）"])
    scanner = cc.scanner_of(ct.source_path or None)
    resolved = cc.resolve(calibrations, scanner)
    if not proton and not is_brachy:
        assert delivery is not None
        if options.get("dose_quantity") is not None or options.get("rbe") is not None:
            raise PrepareError("PROTON_ONLY_OPTIONS", ["劑量的量（水／介質）與 RBE 只用在質子計畫"])
        delivery, model, wedges, options = _photon_model(delivery, problems, engine, options, user_models)
    tps = next(
        (
            s
            for s in session.dataset.series
            if s.kind == "dose"
            and not isinstance((s.params or {}).get("derived"), dict)
            and plan_sop_uid in [str(u) for u in (s.params or {}).get("referenced_plan_sop_uids") or []]
            and s.frame_of_reference_uid == for_uid
            and str((s.params or {}).get("summation_type") or "").upper() in ("PLAN", "")
        ),
        None,
    )
    dose_grid, spacing = choose_grids(tps.grid if tps is not None and options.get("grid", "tps") == "tps" else None,
                                      ct.grid, options.get("calc_spacing_mm"))  # fmt: skip
    options = {**options, "calc_spacing_mm": spacing}
    if dose_grid.voxel_count > MAX_DOSE_VOXELS:
        n, limit = f"{dose_grid.voxel_count:,}", f"{MAX_DOSE_VOXELS:,}"
        raise PrepareError("GRID_TOO_LARGE", [f"劑量網格太大（{n} 個體素，上限 {limit}）：改選「CT 範圍」的劑量網格"])
    hu = np.asarray(ct.image(ct.grid, 0), dtype=np.float32)
    calc_grid_ct = ct.grid
    daily: dict[str, Any] | None = None
    image_id = options.get("image_series_id")
    if options.get("deformable") and not image_id:
        raise PrepareError("DEFORMABLE_NEEDS_IMAGE", ["形變配準要選一組當日影像"])
    if image_id and image_id != ct.series_id:
        # 當日影像（CBCT、重新模擬的 CT）：照對位重取樣到計畫 CT 的網格 → 虛擬 CT
        from . import daily_image

        try:
            image = session.dataset.series_by_id(str(image_id))
        except KeyError as exc:
            raise PrepareError("NO_IMAGE", ["病例裡沒有這組影像"]) from exc
        if image.kind != "image":
            raise PrepareError("NO_IMAGE", ["要算劑量的影像要是 CT 或 CBCT"])
        method = str(options.get("hu_method") or ("histogram" if str(image.modality).upper() == "CBCT"
                                                     or options.get("deformable") else "calibration"))  # fmt: skip
        if options.get("deformable") and method != "histogram" and not options.get("registration_id"):
            raise PrepareError("DEFORMABLE_HU", ["形變配準要用直方圖對齊的 HU（demons 假設兩組影像同一個強度）"])
        image_cal = None
        if method == "calibration":
            image_cal = cc.resolve(calibrations, cc.scanner_of(image.source_path or None))["calibration"]
        try:
            hu, daily = daily_image.virtual_ct(session, ct, image, ct_hu=hu, hu_method=method,
                                               image_calibration=image_cal, ct_calibration=resolved["calibration"])
        except daily_image.DailyImageError as exc:
            raise PrepareError(exc.code, [str(exc)]) from exc
    boli = bolus_structures(session, delivery, bool(options.get("density_overrides", True)))
    overrides: list[dict[str, Any]] = []
    material: tuple[np.ndarray, np.ndarray] | None = None
    plan_hu = np.asarray(ct.image(ct.grid, 0), dtype=np.float32) if options.get("deformable") else None
    if options.get("density_overrides", True):
        hu, overrides, material = density_overrides.apply(session, ct, hu, resolved["calibration"])
        if plan_hu is not None:
            plan_hu, _, _ = density_overrides.apply(session, ct, plan_hu, resolved["calibration"])
    if material is not None:
        if engine == engines.TOPAS:
            raise PrepareError("MATERIAL_OVERRIDE_NOT_SUPPORTED",
                               ["材料覆寫（植入物）OpenTOPAS 引擎還不支援：用 GPU Monte Carlo 或 CCCS"])  # fmt: skip
        if options.get("deformable"):
            raise PrepareError("MATERIAL_OVERRIDE_NOT_SUPPORTED", ["材料覆寫（植入物）還不能跟形變配準一起用"])
    if options.get("deformable"):
        # 形變：計畫 CT（含覆寫）變形成當天的解剖 —— HU 是計畫 CT 的真值，形狀是當天的；在 2.5 mm 的工作網格上做
        from . import deformable
        from .dose_ops import resample_onto

        assert plan_hu is not None and daily is not None
        work = ct_extent_grid(ct.grid, DEFORMABLE_SPACING_MM)
        eye = np.eye(4)
        fixed = resample_onto(hu, ct.grid, eye, work, eye)
        moving = resample_onto(plan_hu, ct.grid, eye, work, eye)
        fixed, moving = np.nan_to_num(fixed, nan=-1000.0), np.nan_to_num(moving, nan=-1000.0)
        if options.get("registration_id"):
            # 病例裡存的形變配準（不重算）：換成這個工作網格上「當天 → 計畫」的位移場
            dvf, reg_info = stored_registration_field(session, str(options["registration_id"]), ct, image, work)
            daily["deformable"] = {"grid_mm": work.spacing[0], **reg_info}
        else:
            res = deformable.demons(fixed, moving, work, region=moving > daily_image_body_hu())
            dvf = res.dvf
            daily["deformable"] = {
                "grid_mm": work.spacing[0], "seconds": res.seconds, "rms_before": res.rms_before,
                "rms_after": res.rms_after, "max_mm": res.max_mm, "jacobian_min": res.jacobian_min,
            }  # fmt: skip
        hu = deformable.warp(moving, work, dvf, outside=-1000.0)
        calc_grid_ct = work
        if extras is not None:
            extras.update(dvf=dvf, dvf_grid=work)
    inp = CalcInput(
        engine=engine,
        delivery=delivery,
        ct_hu=hu,
        ct_grid=calc_grid_ct,
        dose_grid=dose_grid,
        calibration=resolved["calibration"],
        beam_model=model,
        material_override=material[0] if material is not None else None,
        override_density=material[1] if material is not None else None,
        options={
            k: v
            for k, v in options.items()
            if k in ("histories", "seed", "workers", "target_uncertainty", "calc_spacing_mm", "model_sensitivity",
                     "decompose", "ion_delivery", "dose_quantity", "rbe", "brachy_delivery", "brachy_sources",
                     "brachy_model", "tg43_mode", "treatment_datetime", "magnetic_field")
        },
        meta={"plan_sop_uid": plan_sop_uid, "ct_series_id": ct.series_id,
              **({"image_series_id": daily["image_series_id"]} if daily else {})},
    )
    summary = {
        "plan_sop_uid": plan_sop_uid,
        "plan_label": delivery.plan_label,
        "beams": [
            {"number": b.number, "name": b.name, "mu": b.mu, "control_points": len(b.control_points)}
            for b in delivery.beams
        ] if not proton and not is_brachy else [
            {"number": c["number"], "name": f"Ch {c['number']}", "mu": c["time_s"], "control_points": c["dwells"]}
            for c in (brachy_info or {}).get("channels", [])
        ] if is_brachy else [
            {"number": b.number, "name": b.name, "mu": b.beam_meterset, "unit": b.unit, "layers": len(b.layers),
             "spots": b.spot_count, "control_points": 2 * len(b.layers)}
            for b in ion.beams  # type: ignore[union-attr]
        ],
        "fractions": delivery.fractions,
        "total_mu": (brachy_info or {}).get("total_time_s") if is_brachy  # 近接治療：總停留時間（秒）
        else delivery.total_mu if not proton else sum(b.beam_meterset for b in ion.beams),  # type: ignore[union-attr]
        "particle": "proton" if proton else None,
        **({"brachy": brachy_info} if brachy_info is not None else {}),
        "treatment_record": record,
        **({"dose_quantity": options.get("dose_quantity"), "rbe": options.get("rbe")} if proton else {}),
        "ct_series_id": ct.series_id,
        "daily_image": daily,
        "scanner": scanner,
        "calibration": cc.summary(resolved["calibration"]),
        "calibration_fallback": resolved["fallback"],
        "calibration_reason": resolved["reason"],
        "wedges": wedges,
        "bolus": boli,
        "density_overrides": overrides,
        "density_overrides_enabled": bool(options.get("density_overrides", True)),
        "beam_model": {
            **{k: model[k] for k in ("model_id", "name", "demo", "energy_mv", "fluence_mode")},
            "model_hash": beam_models.model_hash(model),
            "fitted_to": list((model.get("fit") or {}).get("datasets") or []),
        },
        "model_sensitivity": bool(options.get("model_sensitivity")),
        "decompose": bool(options.get("decompose")),
        "model_alternatives": len((model.get("fit") or {}).get("alternatives") or [])
        if options.get("model_sensitivity")
        else 0,
        "dose_grid": "tps" if tps is not None and options.get("grid", "tps") == "tps" else "ct",
        "dose_grid_voxels": dose_grid.voxel_count,
        "calc_spacing_mm": options.get("calc_spacing_mm"),
        "tps_dose_series_id": tps.series_id if tps is not None else None,
        "engine": engine,
        "magnetic_field": options.get("magnetic_field"),
    }
    return inp, summary


def _photon_model(
    delivery: Any, problems: list[str], engine: str, options: dict[str, Any], user_models: list[dict[str, Any]] | None
) -> tuple[Any, dict[str, Any], list[Any], dict[str, Any]]:
    """光子／電子計畫：每個射束的射束模型、楔形板展開、各引擎能不能算 → (送算的計畫, 模型, 楔形板, 選項)。"""
    models = []
    electron = any(b.radiation_type == "ELECTRON" for b in delivery.beams)
    if electron:
        if engine != engines.GPU:
            raise PrepareError("ELECTRON_GPU_ONLY", ["電子射束只有 GPU Monte Carlo 引擎能算"])
        if options.get("model_sensitivity"):
            raise PrepareError("ELECTRON_OPTIONS", ["電子射束沒有模型敏感度（示範模型沒有弱約束的參數）"])
        # 電子算在沿射束軸的網格上（`electron_plan`），不用計分網格
        options = {**options, "calc_spacing_mm": None}
    for b in delivery.beams:
        if b.radiation_type == "ELECTRON":
            m, why = electron_plan.model_for(b.energy_mv, options.get("beam_model_id"))
        else:
            m, why = beam_models.model_for(
                b.energy_mv, b.fluence_mode, options.get("beam_model_id"), b.mlc_devices,
                user_models=user_models, machine=b.machine, leaf_boundaries_mm=b.leaf_boundaries_mm,
            )  # fmt: skip
        if m is None:
            problems.append(f"{b.name}：{why}")
        else:
            models.append(m)
    if problems:
        raise PrepareError("NO_BEAM_MODEL", problems)
    if len({m["model_id"] for m in models}) > 1:
        raise PrepareError("MIXED_BEAMS", ["計畫裡的射束要用不同的射束模型：v1 一次只算一個模型"])
    model = models[0]
    delivery, wedges, wedge_problems = edw.expand_delivery(delivery, model)
    if wedge_problems:
        raise PrepareError("WEDGE_NOT_SUPPORTED", wedge_problems)
    if engine == engines.TOPAS and any((w.get("type") == "PHYSICAL") for w in wedges):
        raise PrepareError("WEDGE_NOT_SUPPORTED", ["物理楔形板 OpenTOPAS 引擎還不支援：用 GPU 或 CCCS 引擎"])
    if options.get("decompose") and engine != engines.GPU:
        raise PrepareError("DECOMPOSE_GPU_ONLY", ["依來源分解只有 GPU 引擎能算"])
    _check_magnetic_field(options, engine, electron)
    if options.get("model_sensitivity"):
        if engine != engines.GPU:
            raise PrepareError("SENSITIVITY_GPU_ONLY", ["模型敏感度只有 GPU 引擎能算"])
        model = with_alternatives(model, user_models)
    return delivery, model, wedges, options


def _check_magnetic_field(options: dict[str, Any], engine: str, electron: bool) -> None:
    """MR-Linac 的磁場：只有 GPU Monte Carlo（帶電粒子受 Lorentz 力）。CCCS 的核是沒有磁場的水裡算的、OpenTOPAS 的
    病人計算還沒接磁場 → 拒絕，不默默算成沒有磁場的劑量。電子射束（MR-Linac 沒有）也拒絕。"""
    if not options.get("magnetic_field"):
        return
    if electron:
        raise PrepareError("MAGNETIC_FIELD_NOT_SUPPORTED", ["電子射束不能加磁場（MR-Linac 只有光子）"])
    if engine not in (engines.GPU, engines.PIPELINE_TEST):
        raise PrepareError(
            "MAGNETIC_FIELD_GPU_ONLY",
            ["磁場（MR-Linac）只有 GPU Monte Carlo 能算：CCCS 的核不含磁場，OpenTOPAS 的病人計算還沒接磁場"],
        )


def _proton_model(ion: Any, problems: list[str], engine: str,
                  options: dict[str, Any]) -> tuple[Any, dict[str, Any], list[Any], str, dict[str, Any]]:  # fmt: skip
    """質子 PBS（RT Ion Plan）：讀得進來、引擎是質子 GPU Monte Carlo、能量在射束模型的範圍裡。計畫本身放在
    `options.ion_delivery`（引擎讀它）；`delivery` 只帶分次與名稱。"""
    from rtgaia_dosecalc.delivery import Delivery
    from rtgaia_dosecalc.proton import beam_model as proton_models

    if ion is None:
        raise PrepareError("PLAN_NOT_SUPPORTED", problems)
    if engine not in (engines.GPU, engines.PROTON, engines.PIPELINE_TEST):
        raise PrepareError("PROTON_ENGINE_ONLY", ["質子計畫只有質子 GPU Monte Carlo 能算"])
    if options.get("model_sensitivity") or options.get("decompose"):
        raise PrepareError("PROTON_OPTIONS", ["質子計畫沒有模型敏感度與依來源分解"])
    if options.get("magnetic_field"):
        raise PrepareError("MAGNETIC_FIELD_NOT_SUPPORTED", ["質子計畫不能加磁場（MR-Linac 只算光子）"])
    model, why = proton_models.model_for(options.get("beam_model_id"))
    if model is None:
        raise PrepareError("NO_BEAM_MODEL", [why or ""])
    lo, hi = model["energy_range_mev"]
    outside = sorted({lay.nominal_mev for b in ion.beams for lay in b.layers
                      if not lo - proton_models.INTERPOLATION_MARGIN_MEV <= lay.nominal_mev
                      <= hi + proton_models.INTERPOLATION_MARGIN_MEV})  # fmt: skip
    if outside:
        energies = "、".join(f"{e:g}" for e in outside)
        raise PrepareError("NO_BEAM_MODEL", [f"能量 {energies} MeV 不在質子射束模型的範圍（{lo:g}–{hi:g} MeV）"])
    delivery = Delivery([], fractions=ion.fractions, plan_label=ion.plan_label, plan_sop_uid=ion.plan_sop_uid)
    engine = engine if engine == engines.PIPELINE_TEST else engines.PROTON
    options = {"dose_quantity": DEFAULT_PROTON_DOSE_QUANTITY, "rbe": DEFAULT_PROTON_RBE, **options}
    return delivery, model, [], engine, {**options, "ion_delivery": ion.to_wire()}


def _brachy_model(plan: Any, problems: list[str], engine: str, options: dict[str, Any]
                  ) -> tuple[Any, dict[str, Any], str, dict[str, Any], dict[str, Any]]:  # fmt: skip
    """近接治療計畫：讀得進來、每個射源有 TG-43 資料、選項合理 → (送算的計畫, 模型摘要, 引擎, 選項, 近接治療摘要)。
    引擎一律是 `brachy`（流程測試引擎除外）。計畫與射源資料放在 `options.brachy_delivery`／`brachy_sources`
    （引擎讀它們、跟著封包走，事後可重現）；`delivery` 只帶分次與名稱。"""
    from rtgaia_dosecalc.brachy import sources as brachy_sources
    from rtgaia_dosecalc.delivery import Delivery

    if plan is None:
        raise PrepareError("PLAN_NOT_SUPPORTED", problems)
    if options.get("model_sensitivity") or options.get("decompose") or options.get("rbe") is not None:
        raise PrepareError("BRACHY_OPTIONS", ["近接治療計畫沒有模型敏感度、依來源分解與 RBE"])
    if options.get("image_series_id") or options.get("deformable"):
        raise PrepareError("BRACHY_OPTIONS", ["近接治療計畫還不能算在當日影像上"])
    if options.get("magnetic_field"):
        raise PrepareError("MAGNETIC_FIELD_NOT_SUPPORTED", ["近接治療計畫不能加磁場（MR-Linac 只算光子）"])
    model = str(options.get("brachy_model") or "tg43")
    if model == "tg43" and options.get("dose_quantity") not in (None, "to water"):
        raise PrepareError("BRACHY_OPTIONS", ["TG-43 是水中的劑量：介質中的劑量要選 Monte Carlo"])
    if model == "mc":
        from rtgaia_dosecalc.brachy import mc
        from rtgaia_dosecalc.brachy import status as brachy_status

        if engine != engines.PIPELINE_TEST and not brachy_status()["mc_ready"]:
            raise PrepareError("ENGINE_NOT_READY", [str(brachy_status()["mc_reason"])])
        why = mc.unsupported(plan)
        if why:
            raise PrepareError("BRACHY_MC_NOT_SUPPORTED", why)
    datasets: dict[str, Any] = {}
    chosen: list[dict[str, Any]] = []
    notes: list[str] = []
    for s in plan.sources:
        src, why, fallback = brachy_sources.match_source(s.isotope, s.model_id, s.manufacturer, s.description,
                                                         options.get("brachy_source_id"))  # fmt: skip
        if src is None:
            problems.append(f"射源 {s.number}（{s.isotope} {s.model_id}）：{why}")
            continue
        if fallback and why:
            notes.append(why)
        if model == "mc" and not src.mc_model:
            problems.append(f"射源資料 {src.name} 沒有 Monte Carlo 的射源幾何")
        datasets[str(s.number)] = src.to_dict()
        chosen.append({**src.summary(), "source_number": s.number, "dicom_model": s.model_id,
                       "dicom_manufacturer": s.manufacturer, "air_kerma_rate_u": s.air_kerma_rate,
                       "reference_datetime": s.reference_datetime, "fallback": fallback})  # fmt: skip
    if problems:
        raise PrepareError("NO_SOURCE_DATA", problems)
    delivery = Delivery([], fractions=plan.fractions, plan_label=plan.plan_label, plan_sop_uid=plan.plan_sop_uid)
    engine = engine if engine == engines.PIPELINE_TEST else engines.BRACHY
    options = {**options, "brachy_delivery": plan.to_wire(), "brachy_sources": datasets, "brachy_model": model}
    # TG-43 是解析式；Monte Carlo 也直接算在輸出網格上（近接治療的劑量梯度陡，4 mm 的計分網格太粗）
    options["calc_spacing_mm"] = None
    if model == "tg43":
        options.pop("dose_quantity", None)
    else:
        options.setdefault("dose_quantity", "to medium")
    first = chosen[0]
    summary_model = {"model_id": f"brachy-{first['id']}", "name": first["name"], "demo": any(c["demo"] for c in chosen),
                     "energy_mv": None, "fluence_mode": None}  # fmt: skip
    info = {
        "treatment_type": plan.treatment_type, "technique": plan.technique, "model": model,
        "tg43_mode": options.get("tg43_mode") or "2d", "treatment_datetime": options.get("treatment_datetime"),
        "plan_datetime": plan.plan_datetime, "channels": brachy_plan.channel_summary(plan), "sources": chosen,
        "dwell_positions": plan.dwell_count, "total_time_s": round(plan.total_time_s, 3),
        "conventions": plan.conventions, "warnings": [*plan.warnings, *notes],
        "dose_quantity": options.get("dose_quantity") or "to water",
    }  # fmt: skip
    return delivery, summary_model, engine, options, info


DEFAULT_PROTON_RBE = 1.1
"""質子的 RBE：臨床處方與報告用固定 1.1（ICRU 78），劑量單位 Gy(RBE)；1.0 ＝ 物理劑量。"""
DEFAULT_PROTON_DOSE_QUANTITY = "to water"
"""質子劑量預設 dose-to-water（臨床 TPS 的報告方式）；`to medium` 是介質中的劑量。"""
PROTON_DOSE_QUANTITIES = ("to water", "to medium")
PROTON_RBE_RANGE = (1.0, 1.5)


def _record_delivery(plan: dict[str, Any], ion: Any, records: list[dict[str, Any]],
                     beam_model_id: str | None = None) -> tuple[Any, dict[str, Any]]:  # fmt: skip
    """照射記錄重建：計畫換成記錄實際照的 spot（`treatment_record.read_treatment_records`）→ (實際照的計畫, 摘要)。
    分次數照計畫：劑量是「每一次都照這樣照」的整個療程，跟計畫重算比得起來。記錄的單位（MU／NP）跟計畫不同時
    照算劑量用的同一個射束模型換算（摘要的 `unit_conversion`）。"""
    from dataclasses import replace

    from rtgaia_dosecalc.proton.treatment_record import read_treatment_records

    if ion is None:
        raise PrepareError("RECORD_NEEDS_ION_PLAN", ["照射記錄重建只支援讀得進來的質子 PBS 計畫（RT Ion Plan）"])
    rec, problems = read_treatment_records([str(r["path"]) for r in records], plan["path"], beam_model_id=beam_model_id)
    if rec is None:
        raise PrepareError("RECORD_NOT_SUPPORTED", problems)
    label = f"{ion.plan_label} delivered" + (f" fx{rec.fraction}" if rec.fraction is not None else "")
    recorded = {b.number for b in rec.beams}
    summary = {
        "sop_instance_uids": rec.record_sop_uids,
        "treatment_date": rec.treatment_date,
        "treatment_time": rec.treatment_time,
        "fraction": rec.fraction,
        "beams": sorted(recorded),
        "beams_not_recorded": [b.number for b in ion.beams if b.number not in recorded],
        "termination": sorted({b.termination_status for b in rec.beams}),
        "notes": rec.notes,
    }
    conversions = [{"beam": b.number, **{k: v for k, v in b.conversion.items() if k != "layers"}}
                   for b in rec.beams if b.conversion]  # fmt: skip
    if conversions:
        summary["unit_conversion"] = conversions
    return replace(rec.delivered, plan_label=label), summary


DEFORMABLE_SPACING_MM = 2.5
"""形變配準與變形後的 CT 用的網格（計畫 CT 的範圍）：全解析度的位移場太大（512² × 355 光是 float64 就 2 GB）。"""


def stored_registration_field(session: Any, registration_id: str, ct: Any, image: Any,
                              work: Grid) -> tuple[np.ndarray, dict[str, Any]]:  # fmt: skip
    """病例裡的形變配準 → 工作網格上「當天的解剖 → 計畫 CT」的位移場（`registration_map.daily_dvf`）。"""
    from . import registration_store
    from .registration_map import daily_dvf

    fg = {g.frame_of_reference_uid: g.matrix for g in session.frame_groups}
    try:
        reg = registration_store.resolve(session, registration_id)
        if not reg.deformable:
            raise ValueError("not deformable")
        plan_to_daily = np.linalg.inv(fg[image.frame_of_reference_uid]) @ fg[ct.frame_of_reference_uid]
        dvf, undefined = daily_dvf(reg, work, ct.frame_of_reference_uid, image.frame_of_reference_uid, plan_to_daily)
    except (KeyError, ValueError, FileNotFoundError, LookupError) as exc:
        why = "這個配準不能用在這組當日影像：要連接計畫 CT 與這組影像的形變配準"
        raise PrepareError("BAD_REGISTRATION", [why]) from exc
    mag = np.linalg.norm(dvf, axis=-1)
    return dvf, {"registration_id": registration_id, "max_mm": round(float(mag.max()), 2) if mag.size else 0.0,
                 "undefined_fraction": round(undefined, 4)}  # fmt: skip


def daily_image_body_hu() -> float:
    from .daily_image import BODY_HU

    return BODY_HU


def bolus_structures(session: Any, delivery: Any, use_overrides: bool) -> list[str]:
    """計畫用了 bolus → 病例裡的 BOLUS 結構（名稱）；它們是病人模型的一部分，要有密度覆寫（TPS 的 RTSTRUCT 通常帶
    相對電子密度）。沒有 bolus 結構、沒有密度、或關掉了密度覆寫 → `PrepareError`。"""
    if not any(b.bolus_roi_numbers for b in delivery.beams):
        return []
    entries = [e for e in session.structure_list() if str(e.get("interpreted_type") or "").upper() == "BOLUS"]
    if not entries:
        msg = "計畫用了 bolus，但病例裡沒有 BOLUS 類型的結構（要一起載入計畫的 RTSTRUCT）"
        raise PrepareError("BOLUS_MISSING", [msg])
    bare = [str(e.get("name") or e["structure_id"]) for e in entries if not e.get("density_override")]
    if bare:
        raise PrepareError("BOLUS_DENSITY", [f"bolus 結構 {n} 沒有密度：在 ROI 編輯設定密度覆寫後再算" for n in bare])
    if not use_overrides:
        raise PrepareError("BOLUS_DENSITY", ["計畫用了 bolus：要套用密度覆寫才算得到 bolus"])
    return [str(e.get("name") or e["structure_id"]) for e in entries]


def with_alternatives(model: dict[str, Any], user_models: list[dict[str, Any]] | None) -> dict[str, Any]:
    """模型敏感度要的「一樣好的其他參數」：模型自己帶了就用；擬合工作存的模型從它的擬合報告取（不影響模型的雜湊）。"""
    from rtgaia_dosecalc import fitting

    if (model.get("fit") or {}).get("alternatives") is not None:
        return model
    rec = next((u for u in user_models or [] if u["model"]["model_id"] == model["model_id"]), None)
    if rec is None or not rec.get("fit"):
        return model
    return {**model, "fit": {**(model.get("fit") or {}), "alternatives": fitting.alternatives_of(rec["fit"])}}


def choose_grids(tps_grid: Grid | None, ct_grid: Grid, calc_spacing: float | None) -> tuple[Grid, float | None]:
    """劑量網格與實際的計分間距。TPS 網格（有的話、使用者選它）或 CT 範圍；CT 範圍的網格在要更細的計分（小野、SRS 的
    2 mm）時輸出也一樣細，不然細的計分會被內插回 2.5 mm。比劑量網格還細的計分不支援（引擎直接算在劑量網格上）
    → 回 None，結果與介面照實寫，不寫成算在更細的網格上。"""
    if tps_grid is not None:
        grid = tps_grid
    else:
        step = min(DEFAULT_SPACING_MM, float(calc_spacing)) if calc_spacing else DEFAULT_SPACING_MM
        grid = ct_extent_grid(ct_grid, step)
    if calc_spacing and float(calc_spacing) < max(grid.spacing) - 1e-6:
        return grid, None
    return grid, calc_spacing


def ct_extent_grid(ct: Grid, spacing: float = DEFAULT_SPACING_MM) -> Grid:
    """跟 CT 同方向、包住整個 CT 的網格；間距 `spacing`（太大就放寬到 5 mm）。"""
    extent = (np.asarray(ct.size, dtype=np.float64) - 1) * np.asarray(ct.spacing, dtype=np.float64)
    for s in (spacing, 3.0, 4.0, 5.0):
        size = tuple(int(np.floor(e / s + 1e-6)) + 1 for e in extent)
        if int(np.prod(size)) <= MAX_DOSE_VOXELS:
            break
    return Grid(
        size=size,
        spacing=(s,) * 3,
        origin=ct.origin,
        direction=ct.direction,
        frame_of_reference_uid=ct.frame_of_reference_uid,
    )  # type: ignore[arg-type]


# ── 執行（worker）──────────────────────────────────────────────────────────────


async def run_dosecalc(app: Any, job: Any) -> None:
    from .jobs import TERMINAL

    work = Path(job.request["work_dir"])
    out = work / "out"
    if out.exists():
        shutil.rmtree(out)  # 重試：上一次的半成品不留
    env = dict(os.environ)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "rtgaia_dosecalc", "run", "--input", str(work / "in"), "--output", str(out),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=env,
    )  # fmt: skip
    last: tuple[str, float] | None = None
    queue = await app.job_queue_async()
    try:
        while True:
            try:
                await asyncio.wait_for(proc.wait(), timeout=PROGRESS_EVERY_SECONDS)
                break
            except TimeoutError:
                pass
            fresh = await queue.get(job.job_id)
            if fresh is not None and fresh.status in TERMINAL:
                proc.kill()  # 取消了（或在別處結束）
                await proc.wait()
                await asyncio.to_thread(engines.cancel, work.name)  # 引擎那邊的容器
                return
            p = read_progress(out)
            if p is not None and (p.get("phase"), p.get("percent")) != last:
                last = (str(p.get("phase")), float(p.get("percent") or 0))
                job.phase, job.percent = f"calculating:{last[0]}", int(min(99, last[1]))

                def progress(f: Any, phase: str = job.phase, percent: int = job.percent) -> bool:
                    if f.status in TERMINAL:
                        return False
                    f.phase, f.percent = phase, percent
                    return True

                await app.mutate_job(job.job_id, progress)
                await app.notify_case(
                    job.case_id, "job.progress", {"jobId": job.job_id, "phase": job.phase, "percent": job.percent}
                )
    except asyncio.CancelledError:
        proc.kill()
        await asyncio.to_thread(engines.cancel, work.name)
        raise
    stderr = (await proc.stderr.read()).decode("utf-8", "replace")[-2000:] if proc.stderr else ""
    if proc.returncode != 0:
        err = out / "error.json"
        message = (
            json.loads(err.read_text(encoding="utf-8")).get("message")
            if err.exists()
            else stderr or f"exit {proc.returncode}"
        )
        raise RuntimeError(f"劑量計算失敗：{message}")
    result = json.loads((out / "result.json").read_text(encoding="utf-8"))
    unc = await asyncio.to_thread(
        lambda: uncertainty_summary(np.load(out / "dose.npy"), np.load(out / "uncertainty.npy"))
    )
    job.result = {
        **job.result,
        "dosecalc": {
            **{
                k: result.get(k)
                for k in ("engine", "engine_version", "seconds", "histories", "beams", "notes", "model_sensitivity",
                          "robustness")
            },
            "uncertainty": unc,
            "calc_grid": result.get("calc_grid"),
        },
    }


# ── 載回 ──────────────────────────────────────────────────────────────────────


def write_dvf(work: Path, dvf: np.ndarray, grid: Grid) -> None:
    """形變配準的位移場（當天 → 計畫，mm）跟它的網格：載入結果時映回計畫的解剖、顯示位移大小。"""
    work.mkdir(parents=True, exist_ok=True)
    np.save(work / "dvf.npy", np.ascontiguousarray(dvf, dtype=np.float32))
    (work / "dvf_grid.json").write_text(json.dumps(grid.to_wire()), encoding="utf-8")


def read_dvf(job: Any) -> tuple[np.ndarray, Grid] | None:
    work = Path(job.request["work_dir"])
    if not (work / "dvf.npy").is_file():
        return None
    return np.load(work / "dvf.npy"), Grid.from_wire(json.loads((work / "dvf_grid.json").read_text(encoding="utf-8")))


DISPLACEMENT_DISPLAY_MAX_MM = 10.0
DISPLACEMENT_LINE_MM = 3.0
"""位移圖：色階上限 10 mm、3 mm 的等位移線（摘要裡的最大值另外報）。"""


def displacement_magnitude(dose_grid: Grid, dvf: np.ndarray, dvf_grid: Grid) -> np.ndarray:
    """位移大小 |u|（mm）重取樣到劑量網格（顯示用；網格外 NaN）。"""
    from .dose_ops import resample_onto

    eye = np.eye(4)
    mag = np.linalg.norm(dvf, axis=-1).astype(np.float32)
    return resample_onto(mag, dvf_grid, eye, dose_grid, eye).astype(np.float32)


def map_to_plan_anatomy(dose: np.ndarray, dose_grid: Grid, dvf: np.ndarray, dvf_grid: Grid) -> np.ndarray:
    """當天的劑量（在 `dose_grid`）→ 計畫的解剖：D_plan(y) ＝ D_day(y ＋ v(y))，v 是位移場的反變換（`deformable`）。"""
    from . import deformable
    from .dose_ops import resample_onto

    v = deformable.invert(dvf, dvf_grid)
    eye = np.eye(4)
    v_on = np.stack([np.nan_to_num(resample_onto(v[..., c], dvf_grid, eye, dose_grid, eye), nan=0.0)
                     for c in range(3)], axis=-1)  # fmt: skip
    return deformable.warp(np.asarray(dose, dtype=np.float32), dose_grid, v_on, outside=np.nan)


def read_result(job: Any) -> CalcResult:
    return CalcResult.read(Path(job.request["work_dir"]) / "out")


def reported(session: Any, summary: dict[str, Any], grid: Grid, res: CalcResult) -> CalcResult:
    """只在身體與體外的實體物件報劑量（跟逆向計畫同一個規則，`planning_jobs.report_mask`）：其他體素的值併進
    `air_dose_gy`（只拿來顯示），劑量、逐射束、分解、LETd 在那裡是 NaN。"""
    import dataclasses

    from rtgaia_dosecalc.planning import templates as tp

    from . import planning_jobs

    ct = session.dataset.series_by_id(summary["ct_series_id"])
    body_id = next((s["structure_id"] for s in session.structure_list()
                    if tp.standard_name(str(s.get("name") or "")) == "External"), None)  # fmt: skip
    hu = np.asarray(ct.image(ct.grid, 0), dtype=np.float32)
    keep = planning_jobs.report_mask(session, ct, grid, ct.frame_of_reference_uid, hu, body_id)

    def cut(v: np.ndarray) -> np.ndarray:
        return np.where(keep, v, np.nan).astype(np.float32)

    full = res.dose_gy if res.air_dose_gy is None else np.where(np.isnan(res.dose_gy), res.air_dose_gy, res.dose_gy)
    return dataclasses.replace(
        res, dose_gy=cut(res.dose_gy), per_beam_gy={n: cut(v) for n, v in res.per_beam_gy.items()},
        components_gy={k: cut(v) for k, v in res.components_gy.items()},
        letd_kev_um=cut(res.letd_kev_um) if res.letd_kev_um is not None else None,
        air_dose_gy=np.where(keep, np.nan, full).astype(np.float32),
    )  # fmt: skip


UNCERTAINTY_DISPLAY_MAX_PERCENT = 10.0
"""不確定度圖色階的上限（%）：≥ 這個值的點塗最深的顏色。"""
UNCERTAINTY_NOISY_PERCENT = 3.0
"""不確定度圖上畫一條線的值（%）：γ 3% 的判準下，比這個大的地方雜訊本身就會造成失敗。"""
UNCERTAINTY_MIN_DOSE_FRACTION = 0.1
"""低於參考最大值這個比例的點不畫不確定度（相對值在低劑量區很大、也不拿來判讀；跟 γ 的 10% 門檻一致）。"""


def uncertainty_map(dose: np.ndarray, unc: np.ndarray) -> np.ndarray | None:
    """每個體素的相對統計不確定度（1σ，%）；劑量 < 參考最大值 10% 或沒有劑量的點是 NaN。
    參考最大值同 `uncertainty_summary`（第 99.5 百分位）。整個都沒有值（測試引擎）→ None。"""
    finite = np.isfinite(dose) & np.isfinite(unc) & (dose > 0)
    if not finite.any() or not np.any(unc[finite] > 0):
        return None
    ref = float(np.percentile(dose[finite], 99.5))
    keep = finite & (dose >= UNCERTAINTY_MIN_DOSE_FRACTION * ref)
    return np.ascontiguousarray(np.where(keep, unc * 100.0, np.nan), dtype=np.float32)


LETD_DISPLAY_MAX_KEV_UM = 10.0
LETD_LINE_KEV_UM = 4.0
"""LETd 圖：色階上限 10 keV/µm、4 keV/µm 的線（射程末端、遠端邊緣的高 LET 區）。"""
LETD_MIN_DOSE_FRACTION = 0.1
"""低於參考最大劑量這個比例的點不畫 LETd：低劑量區的 LETd 由少數慢質子決定、雜訊大，臨床也不拿來判讀。"""


def letd_map(dose: np.ndarray, letd: np.ndarray) -> np.ndarray | None:
    """顯示用的 LETd（keV/µm）：劑量 < 參考最大值（第 99.5 百分位）10% 的點是 NaN。沒有值 → None。"""
    finite = np.isfinite(dose) & np.isfinite(letd) & (dose > 0)
    if not finite.any():
        return None
    ref = float(np.percentile(dose[finite], 99.5))
    keep = finite & (dose >= LETD_MIN_DOSE_FRACTION * ref)
    return np.ascontiguousarray(np.where(keep, letd, np.nan), dtype=np.float32)


def proton_warnings(info: dict[str, Any]) -> list[str]:
    """質子結果要讓人看到的條件：物理劑量（沒乘 RBE）、介質中的劑量。"""
    out = []
    if str(info.get("dose_type") or "") == "PHYSICAL":
        out.append("質子物理劑量（沒有乘 RBE）：臨床 TPS 的劑量通常是 Gy(RBE)（× 1.1），比對前要注意")
    if str(info.get("dose_quantity") or "") == "to medium":
        out.append("質子劑量是介質中的劑量（dose-to-medium）：臨床 TPS 多半報 dose-to-water，骨裡差幾 %")
    return out


def uncertainty_summary(dose: np.ndarray, unc: np.ndarray) -> dict[str, Any]:
    """不確定度摘要：劑量 ≥ 50% 參考最大值的體素裡的平均、中位數與最大（臨床上看的是高劑量區）。
    參考最大值取第 99.5 百分位 —— Monte Carlo 的最大值本身就是雜訊撐出來的，拿它當 100% 會只剩幾個熱點。"""
    finite = np.isfinite(dose) & np.isfinite(unc)
    if not finite.any() or float(np.nanmax(dose)) <= 0:
        return {"mean_rel_50": None, "median_rel_50": None, "max_rel_50": None}
    hi = finite & (dose >= 0.5 * float(np.percentile(dose[finite], 99.5)))
    u = unc[hi]
    if not u.size:
        return {"mean_rel_50": None, "median_rel_50": None, "max_rel_50": None}
    return {"mean_rel_50": float(u.mean()), "median_rel_50": float(np.median(u)), "max_rel_50": float(u.max())}
