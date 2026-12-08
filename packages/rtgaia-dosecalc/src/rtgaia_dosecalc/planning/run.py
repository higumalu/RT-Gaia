"""逆向計畫的工作行程：讀封包 → CCCS 準備 → 病人與結構 → 最佳化 → 寫候選計畫。

`progress(phase, percent, message)` 跟劑量計算的引擎同一個形狀（`package.write_progress`）。
"""

from __future__ import annotations

import dataclasses
import json
import time
import types
from pathlib import Path
from typing import Any

import numpy as np

from ..package import split_air
from . import EXPERIMENTAL_LABEL, bao, conformal, dao, deliver, dual, fmo, imrt, pareto, vmat
from . import beamlets as bl
from . import goals as gl
from . import problem as pr
from . import sequencing as sq
from . import step_and_shoot as sas
from .package import PlanInput, not_reported, write_result

ENGINE = "cccs"
MAGNETIC_NOTE = ("MR-Linac magnetic field: the fluence optimisation (CCCS) is field-free; the field enters through the "
                 "Monte Carlo corrections of the aperture optimisation and the final Monte Carlo dose")
VMAT_MU_WEIGHT = 0.002
"""VMAT 開口最佳化的 MU 代價（MU 效率「標準」）：PROTEAS 12 弧 12032 → 10546 MU、其他指標都略好；C 形 1561 → 959 MU、
D95 不變、D10 高 1.5 Gy。"""
DEFAULT_CANDIDATES = 3
"""預設做成可照射計畫的候選數：平衡 ＋ 優先序最高的兩條軸（其他軸只有理想通量，可以導航）。"""
DEFAULT_OPTIONS: dict[str, Any] = {
    "beamlet_mm": bl.DEFAULT_BEAMLET_MM,
    "margin_mm": bl.DEFAULT_MARGIN_MM,
    "radius_mm": bl.DEFAULT_RADIUS_MM,
    "smoothing": 0.0,
    "correction_rounds": imrt.CORRECTION_ROUNDS,
    "nto": {"enabled": True},
}


def _world(grid: Any, mask: np.ndarray) -> np.ndarray:
    kk, jj, ii = np.nonzero(mask)
    return grid.index_to_world(np.stack([ii, jj, kk], axis=1).astype(np.float64))


DOSE_SCALE_TOLERANCE = 0.15
"""候選的 target D50 跟處方差超過這個比例 → `dose_scale`：劑量的規模不對（條件的單位或數值打錯，例如把處方的百分比
當成 Gy），不是最佳化做得不好。"""


def dose_scale(dose: np.ndarray, masks: dict[str, np.ndarray], rx: list[dict[str, Any]],
               names: dict[str, str]) -> dict[str, Any]:  # fmt: skip
    """每個有處方的 target：體素中心的 D50 跟處方差超過 `DOSE_SCALE_TOLERANCE` → `{dose_scale: {...}}`（第一個）；
    都在範圍內 → 空的。"""
    for p in rx:
        m = masks.get(p["structure_id"])
        if m is None:
            continue
        v = dose[m]
        v = v[np.isfinite(v)]
        if not v.size:
            continue
        d50, want = float(np.median(v)), float(p["dose_gy"])
        if abs(d50 / want - 1.0) > DOSE_SCALE_TOLERANCE:
            return {"dose_scale": {"structure_id": p["structure_id"], "name": names.get(p["structure_id"], ""),
                                   "d50_gy": round(d50, 2), "rx_gy": want}}  # fmt: skip
    return {}


def goals_of(goalset: dict[str, Any]) -> list[gl.Goal]:
    """條件組 → 要最佳化的條件；`%Rx` 換成 Gy（API 收的時候已經換過，這裡保險：舊的工作重送）。"""
    out = []
    for g in goalset.get("goals") or []:
        goal, _why = gl.check_goal(g)
        if goal is not None and goal.structure_id:  # 沒對到結構的（模板裡病例沒有的器官）不最佳化、也不評估
            out.append(goal)
    goals, problems = gl.resolve_rx(out, list(goalset.get("prescription") or []))
    if problems:
        raise ValueError("；".join(problems))
    return goals


def run(inp: PlanInput, out_dir: str | Path, progress: Any) -> dict[str, Any]:
    from .. import edw
    from ..cccs import engine as cccs
    from ..cccs import gpu
    from ..engines import topas
    from ..package import CalcInput

    if inp.scenario.get("technique") == "electron":
        from .electron import run as run_electron

        return run_electron(inp, out_dir, progress)
    if inp.scenario.get("technique") == "impt":
        from .impt import run as run_impt

        return run_impt(inp, out_dir, progress)
    t0 = time.time()
    out = Path(out_dir)
    data_dir = out.parent.parent
    opts = {**DEFAULT_OPTIONS, **(inp.scenario.get("options") or {})}
    progress("preparing", 0.0, "dose engine")
    prep = cccs.prepare(inp.beam_model, data_dir)
    calc = CalcInput(
        engine=ENGINE, delivery=inp.clinical or _empty(), ct_hu=inp.ct_hu, ct_grid=inp.ct_grid, dose_grid=inp.calc_grid,
        calibration=inp.calibration, beam_model=inp.beam_model, material_override=inp.material_override,
        override_density=inp.override_density,
    )  # fmt: skip
    _codes, rho, mat, _info = topas.patient_on_grid(calc)
    grid = inp.calc_grid
    corner = tuple(float(o - s / 2) for o, s in zip(grid.origin, grid.spacing, strict=True))
    g = gpu.Grid3.upload(rho, mat, tuple(grid.spacing), corner)
    goals = goals_of(inp.goalset)
    rx = [p for p in inp.goalset.get("prescription") or [] if p.get("dose_gy")]
    names = {s["structure_id"]: s["name"] for s in inp.structures}
    fractions = int(inp.goalset.get("fractions") or 1)
    body = next((s["structure_id"] for s in inp.structures if s.get("role") == "body"), None)
    pp = pr.build(goals, inp.masks, rx, spacing=tuple(grid.spacing), rho=rho, body_id=body, nto=opts.get("nto"),
                  subs=inp.subs)  # fmt: skip
    targets = np.zeros(rho.shape, dtype=bool)
    for p in rx:
        if p["structure_id"] in inp.masks:
            targets |= inp.masks[p["structure_id"]]
    pts = _world(grid, targets)
    technique = str(inp.scenario.get("technique") or "imrt")
    mu_level = float(opts.get("mu_efficiency", 1.0))
    lays: list[Any] = []
    geom: dict[str, Any] = {}
    arcs: list[Any] = []
    if technique in ("vmat", "dca"):
        d0 = inp.scenario["beam_defaults"]
        geom = {"iso": tuple(d0["isocenter_lps"]), "sad": float(d0["sad_mm"]), "position": d0["patient_position"],
                "bounds": list(d0["leaf_boundaries_mm"])}  # fmt: skip
        arcs = [vmat.Arc(**a) for a in inp.scenario.get("arcs") or []]
        if not arcs:
            raise ValueError("情境裡沒有弧")
        beams = []
        if technique == "vmat":
            lays, beams = vmat.layout(
                arcs, iso=geom["iso"], sad=geom["sad"], position=geom["position"], bounds=geom["bounds"],
                cp_step=float(opts.get("cp_step_deg", vmat.DEFAULT_CP_STEP_DEG)),
                sector_deg=float(opts.get("sector_deg", vmat.DEFAULT_SECTOR_DEG)),
            )  # fmt: skip
    else:
        beams = [bl.BeamGeometry(**{k: v for k, v in b.items() if k != "wedge"})
                 for b in inp.scenario.get("beams") or []]  # fmt: skip
    if not beams and not arcs:
        raise ValueError("情境裡沒有射束")
    if not len(pts):
        raise ValueError("沒有 target（處方的結構不在計算網格裡）")
    auto_doc: dict[str, Any] | None = None
    if technique == "imrt" and int(opts.get("auto_angles") or 0) > 0 and not inp.scenario.get("navigate"):
        # 自動選角：候選方向一起最佳化（群組稀疏）→ 挑前 N 個；之後照一般流程（問題重建，權重從頭開始）
        progress("optimizing", 2.0, "beam angles")
        cands = bao.candidates(beams[0])
        cand_sets = [bl.make_beamlets(b, pts, beamlet_mm=float(opts["beamlet_mm"]), margin_mm=float(opts["margin_mm"]))
                     for b in cands]  # fmt: skip
        Pc = imrt.build_problem(prep, g, pp, goals, cand_sets, fractions=fractions, radius_mm=float(opts["radius_mm"]))
        chosen, scores = bao.select(Pc, cand_sets, pp.target_rows, pp.rx_gy, int(opts["auto_angles"]))
        beams = [cands[i] for i in chosen]
        auto_doc = {"candidates": [c.gantry_deg for c in cands], "scores": [round(x, 3) for x in scores],
                    "chosen": [c.gantry_deg for c in beams]}  # fmt: skip
        pp = pr.build(goals, inp.masks, rx, spacing=tuple(grid.spacing), rho=rho, body_id=body, nto=opts.get("nto"),
                  subs=inp.subs)  # fmt: skip
        del Pc
    sets = [bl.make_beamlets(b, pts, beamlet_mm=float(opts["beamlet_mm"]), margin_mm=float(opts["margin_mm"]))
            for b in beams]  # fmt: skip
    air = not_reported(inp, rho, mat)
    target_ids = {p["structure_id"] for p in rx}
    ax = pareto.axes(goals, target_ids)
    nav = inp.scenario.get("navigate")
    notes: list[str] = [*pp.notes, *(inp.meta.get("notes") or [])]
    timings: dict[str, Any] = {}
    candidates: list[dict[str, Any]] = []
    anchors_doc: list[dict[str, Any]] = []
    machine = inp.clinical.beams[0].machine if inp.clinical and inp.clinical.beams else ""
    layer_doc = (inp.scenario.get("beam_defaults") or {}).get("layers")
    layers = dual.Layers(layer_doc["lower"], layer_doc["upper"]) if layer_doc else None
    conformal_doc: dict[str, Any] | None = None
    if technique in conformal.TECHNIQUES and layers is not None:
        raise ValueError("3D 順形與順形弧還不支援雙層 MLC 的機型")
    if technique in conformal.TECHNIQUES:
        # 開口照 target 的投影順形、只最佳化 MU：不做通量最佳化與取捨的錨點，一個建議計畫
        P0 = fmo.Problem(A=None, terms=pp.terms, goals=goals, rows=pp.rows,
                         voxel_cc=float(np.prod(grid.spacing)) / 1000.0, samplers=pp.samplers)  # fmt: skip
        specs = [("c1", "conformal", "順形", types.SimpleNamespace(problem=P0, sets=[], intensities=[]))]
        overlaps = []
    elif nav:
        # 導航點：錨點的通量依 λ 混合 → 直接做葉片序列與 Monte Carlo（不再做通量最佳化）
        progress("optimizing", 5.0, "dose_matrix")
        P = imrt.build_problem(prep, g, pp, goals, sets, fractions=fractions, smoothing=float(opts["smoothing"]),
                               radius_mm=float(opts["radius_mm"]))  # fmt: skip
        weights = {k: float(v) for k, v in (nav.get("weights") or {}).items() if float(v) > 0}
        parent = Path(nav["parent_out"])
        total = sum(weights.values())
        inten = [np.zeros((len(s.beam.rows()) - 1, len(s.x_edges) - 1)) for s in sets]
        for k, wk in weights.items():
            for i in range(len(sets)):
                inten[i] = inten[i] + (wk / total) * np.load(parent / nav["dirs"][k] / f"intensity_{i}.npy")
        P.terms = pareto.mixed_terms(P.terms, ax, weights)
        base = types.SimpleNamespace(problem=P, sets=sets, intensities=inten)
        specs = [("c1", "navigated", "導航點", base)]
        overlaps: list[dict[str, Any]] = []
    else:
        stage = {"dose_matrix": (3.0, 25.0), "optimizing": (25.0, 40.0)}

        def prog(name: str, f: float) -> None:
            lo, hi = stage.get(name, (40.0, 45.0))
            progress("optimizing", lo + (hi - lo) * f, name)

        res = imrt.optimize_fluence(
            prep, g, pp, goals, sets, fractions=fractions, smoothing=float(opts["smoothing"]),
            radius_mm=float(opts["radius_mm"]), correction_rounds=int(opts["correction_rounds"]), progress=prog,
            # MU 效率（0 關、1 標準、2 強）：IMRT 在通量最佳化最後挑最平滑的通量；VMAT 不這樣做（平滑的通量排成弧的
            # 開口幾乎都是大片的，開口最佳化從那裡調不出避開 core 的調變，C 形 D95 48.4 → 46.4），改在開口最佳化加
            # MU 的代價（`dao_mu_weight`）
            efficiency=fmo.EFFICIENCY_DEFAULT * mu_level if technique == "imrt" else 0.0,
        )  # fmt: skip
        f = res.fmo
        overlaps = f.overlaps
        beams_doc = [
            {"name": s.beam.name, "gantry_deg": s.beam.gantry_deg, "collimator_deg": s.beam.collimator_deg,
             "couch_deg": s.beam.couch_deg, "beamlets": s.n, "max_mu": float(inten.max()) if inten.size else 0.0}
            for s, inten in zip(res.sets, res.intensities, strict=True)
        ]  # fmt: skip
        c0 = _save(out / "c0", res.dose_gy, res.intensities, air=air)
        # 達成與否用完整 CCCS 劑量判定（跟表格上的值一致），不是最佳化模型的
        violated0, conflicts0 = _judged(res, goals, pp.voi)
        candidates.append({
            "candidate_id": "c0", "kind": "fluence", "deliverable": False, "engine": ENGINE, "anchor_id": "f0",
            "label": "平衡", "feasible": not violated0, "evaluation": res.evaluation,
            "summary": gl.summary(res.evaluation, goals), "violated": violated0, "conflicts": conflicts0,
            "overlaps": f.overlaps, "history": f.history, "beams": beams_doc, **c0,
            **dose_scale(np.where(air, np.nan, res.dose_gy), inp.masks, rx, names),
        })  # fmt: skip
        anchors_doc.append({"anchor_id": "f0", "label": "平衡", "axis": None, "dir": "c0", "feasible": not violated0,
                            "evaluation": res.evaluation, "summary": gl.summary(res.evaluation, goals)})  # fmt: skip
        anchors = []
        if int(opts.get("anchors", 1)) and ax:
            t1 = time.time()
            anchors = pareto.anchor_points(
                res, prep, g, pp.voi, goals, ax, fractions=fractions, full_dose=imrt.full_dose,
                intensity_grids=imrt.intensity_grids,
                progress=lambda fr: progress("optimizing", 40.0 + 10.0 * fr, "trade-offs"),
            )  # fmt: skip
            timings["anchors"] = round(time.time() - t1, 2)
        for a in anchors:
            _save(out / a.anchor_id, a.dose_gy, a.intensities, air=air)
            anchors_doc.append({"anchor_id": a.anchor_id, "label": a.label, "axis": a.axis, "dir": a.anchor_id,
                                "feasible": a.feasible, "violated": a.violated, "evaluation": a.evaluation,
                                "summary": gl.summary(a.evaluation, goals)})  # fmt: skip
        timings.update(res.timings)
        specs = [("c1", "f0", "平衡", res)]
        for i, (axis, a) in enumerate(zip(ax[: len(anchors)], anchors, strict=True)):
            P_u = fmo.unlocked(res.problem)
            P_a = dataclasses.replace(P_u, terms=pareto.emphasized(P_u.terms, axis))
            specs.append((f"c{i + 2}", a.anchor_id, a.label,
                          types.SimpleNamespace(problem=P_a, sets=sets, intensities=a.intensities)))  # fmt: skip
        specs = specs[: max(0, int(opts.get("candidates", DEFAULT_CANDIDATES)))]
    fine_vmat: tuple[list[Any], list[Any], Any] | None = None
    dao_sector = float(opts.get("dao_sector_deg", vmat.DEFAULT_DAO_SECTOR_DEG))
    if technique == "vmat" and specs and opts.get("deliverable", True) and dao_sector < float(
        opts.get("sector_deg", vmat.DEFAULT_SECTOR_DEG)
    ):
        # VMAT 的 DAO 用細扇區的劑量矩陣（每段開口用自己附近角度的子射束）；通量最佳化與葉片序列照粗扇區
        progress("deliverable", 48.0, "fine dose matrix")
        fine_lays, fine_geoms = vmat.layout(
            arcs, iso=geom["iso"], sad=geom["sad"], position=geom["position"], bounds=geom["bounds"],
            cp_step=float(opts.get("cp_step_deg", vmat.DEFAULT_CP_STEP_DEG)), sector_deg=dao_sector,
        )  # fmt: skip
        fine_sets = [bl.make_beamlets(b, pts, beamlet_mm=float(opts["beamlet_mm"]), margin_mm=float(opts["margin_mm"]))
                     for b in fine_geoms]  # fmt: skip
        import cupy as cp

        cp.get_default_memory_pool().free_all_blocks()
        try:
            dao_radius = float(opts.get("dao_radius_mm", vmat.DEFAULT_DAO_RADIUS_MM))
            fine_A = bl.dose_matrix(prep, g, fine_sets, pp.voi, fractions=fractions, radius_mm=dao_radius).A
            fine_vmat = (fine_lays, fine_sets, fine_A)
        except cp.cuda.memory.OutOfMemoryError:
            cp.get_default_memory_pool().free_all_blocks()
            fine_deg, coarse_deg = f"{dao_sector:g}", f"{float(opts.get('sector_deg', vmat.DEFAULT_SECTOR_DEG)):g}"
            notes.append(f"開口最佳化的細扇區（{fine_deg}°）劑量矩陣放不進 GPU 記憶體：改用通量最佳化的扇區"
                         f"（{coarse_deg}°），開口的劑量近似比較粗")  # fmt: skip
    if opts.get("deliverable", True) and specs:
        from ..gpumc import status as mc_status

        mc_ok = bool(mc_status().get("ready")) and opts.get("final_engine", "gpu") == "gpu"
        if opts.get("magnetic_field"):
            if not mc_ok:
                raise ValueError("有磁場（MR-Linac）時要 GPU Monte Carlo：CCCS 的最佳化不含磁場")
            notes.append(MAGNETIC_NOTE)
        if not mc_ok:
            notes.append("沒有 GPU Monte Carlo：建議計畫的劑量用 CCCS 算（沒有 Monte Carlo 修正）")
        limits = deliver.Limits(
            min_mu=float(opts.get("min_mu", dao.DEFAULT_MIN_MU)), levels=int(opts.get("levels", sq.DEFAULT_LEVELS)),
            max_segments=int(opts.get("max_segments", deliver.MAX_SEGMENTS_PER_BEAM)),
        )  # fmt: skip
        lo = 50.0 if not nav else 10.0
        span = (98.0 - lo) / len(specs)
        for k, (cid, anchor_id, label, fl) in enumerate(specs):
            base_pct = lo + span * k
            if anchor_id != "navigated":
                fl = types.SimpleNamespace(
                    problem=dataclasses.replace(fl.problem, terms=[dataclasses.replace(t, extra=dict(t.extra))
                                                                   for t in fl.problem.terms]),
                    sets=fl.sets, intensities=fl.intensities,
                )  # fmt: skip
            fl.problem.mu_weight = float(opts.get("dao_mu_weight", VMAT_MU_WEIGHT * mu_level if technique == "vmat"
                                                  else 0.0))  # fmt: skip
            sliding_window = technique == "imrt" and opts.get("imrt_delivery") == "sliding_window"
            builder = (
                conformal.ConformalBuilder(
                    fl, prep, g, pp.voi, limits, fractions=fractions, targets_lps=pts, rx_gy=pp.rx_gy,
                    target_rows=pp.target_rows, beams=beams if technique == "3dcrt" else None,
                    arcs=arcs if technique == "dca" else None, geom=geom,
                    cp_step=float(opts.get("cp_step_deg", vmat.DEFAULT_CP_STEP_DEG)),
                    margin_mm=float(opts.get("conformal_margin_mm", conformal.DEFAULT_MARGIN_MM)),
                    fif_levels=tuple(opts.get("fif_levels", conformal.DEFAULT_FIF_LEVELS)), machine=machine,
                    max_leaf_mm_per_deg=float(opts.get("max_leaf_mm_per_deg", vmat.DEFAULT_MAX_LEAF_MM_PER_DEG)),
                    sector_deg=float(opts.get("arc_sector_deg", 0.0)),
                    wedges=[edw.make_wedge(w["angle_deg"], w["orientation"]) if (w := b.get("wedge")) else None
                            for b in inp.scenario.get("beams") or []],
                )
                if technique in conformal.TECHNIQUES else
                sas.SlidingBuilder(fl, prep, limits, fractions=fractions, machine=machine, layers=layers,
                                   leaf_speed_mm_s=float(opts.get("leaf_speed_mm_s")
                                                         or sas.machine_limits(prep.model)["leaf_mm_s"]))
                if sliding_window else
                sas.VmatBuilder(fl, prep, limits, fractions=fractions, lays=lays, geom=geom, machine=machine,
                                layers=layers,
                                fine=(fine_vmat[0], fine_vmat[1],
                                      dataclasses.replace(fl.problem, A=fine_vmat[2], correction=None, pairs=None,
                                                          l1=None, smoothing=0.0)) if fine_vmat else None,
                                jaw_tracking=bool(opts.get("jaw_tracking", True)),
                                sequencing=str(opts.get("vmat_sequencing", vmat.DEFAULT_SEQUENCING)),
                                trust_mm=float(opts.get("dao_trust_mm", vmat.DEFAULT_DAO_TRUST_MM)),
                                cap_mu_per_deg=bool(opts.get("cap_mu_per_deg", True)),
                                max_leaf_mm_per_deg=float(opts.get("max_leaf_mm_per_deg",
                                                                   vmat.DEFAULT_MAX_LEAF_MM_PER_DEG)))
                if technique == "vmat" else
                sas.ImrtBuilder(fl, prep, limits, fractions=fractions, machine=machine, layers=layers)
            )  # fmt: skip
            d = sas.make_deliverable(
                fl, prep, g, inp, pp.voi, rx=rx, fractions=fractions, limits=limits,
                histories=int(opts.get("mc_histories", sas.DEFAULT_MC_HISTORIES)) if mc_ok else 0, workdir=out,
                machine=machine, builder=builder,
                cccs_rounds=int(opts["dao_rounds"]) if opts.get("dao_rounds") else None, air=air,
                progress=lambda fr, what, b=base_pct, lab=label: progress(
                    "deliverable", b + span * fr, f"{lab}: {what}"
                ),
            )  # fmt: skip
            if isinstance(builder, conformal.ConformalBuilder):
                conformal_doc = builder.summary()
                if builder.gap_mm >= conformal.GAP_NOTE_MM:
                    notes.append(f"順形開口在分開的靶區之間也打開（最多 {builder.gap_mm:.0f} mm）：多個分開的靶區（例如"
                                 "多顆轉移）用 VMAT／IMRT，或每個靶區自己一組射束")  # fmt: skip
            robust = None
            if float(opts.get("robustness_mm") or 0) > 0:
                progress("deliverable", base_pct + span * 0.97, f"{label}: robustness")
                d_cccs_now = deliver.aperture_dose(prep, g, d.delivery)
                robust = deliver.robustness(
                    prep, g, d.delivery, np.where(air, np.nan, d.dose_gy), cp_asnumpy(d_cccs_now), pp.voi,
                    lambda dv, P=fl.problem: [r for r in fmo.evaluate(P, dv) if not fmo.is_lock(r["goal_id"])],
                    float(opts["robustness_mm"]),
                )  # fmt: skip
            # 空氣裡不報劑量（跟理想通量、劑量計算一樣）：MC 在空氣體素的值是空氣自己的劑量，不是病人的
            cd = _save(out / cid, d.dose_gy, air=air)
            (out / cid / "delivery.json").write_text(json.dumps(d.delivery.to_wire()), encoding="utf-8")
            candidates.append({
                "candidate_id": cid,
                "kind": (technique if technique in ("vmat", *conformal.TECHNIQUES)
                         else ("sliding_window" if sliding_window else "step_and_shoot")),
                "deliverable": True,
                "anchor_id": anchor_id,
                "label": label, "engine": "gpu" if mc_ok else ENGINE, "feasible": d.feasible,
                "evaluation": d.evaluation, "summary": gl.summary(d.evaluation, goals), "violated": d.violated,
                "conflicts": d.conflicts, "overlaps": overlaps, "checks": d.checks, "mc_vs_cccs": d.mc_vs_cccs,
                "normalization": d.normalization, "total_mu": round(sum(b.mu for b in d.delivery.beams), 1),
                "timings": d.timings,
                **({"robustness": robust} if robust else {}),
                **({"conformal": conformal_doc} if conformal_doc else {}),
                "noise_limited_only": bool(d.violated) and all(v.get("noise_limited") for v in d.violated),
                "beams": [{"name": b.name, "gantry_deg": b.control_points[0].gantry_deg, "mu": round(b.mu, 1),
                           "segments": len(b.control_points) - 1 if technique in ("vmat", "dca") or sliding_window
                           else len(b.control_points) // 2,
                           **({"stop_deg": b.control_points[-1].gantry_deg} if technique in ("vmat", "dca")
                              else {})}
                          for b in d.delivery.beams],
                **({"weights": {k2: v / sum(weights.values()) for k2, v in weights.items()}} if nav else {}),
                **cd,
                **dose_scale(np.where(air, np.nan, d.dose_gy), inp.masks, rx, names),
            })  # fmt: skip
            timings[f"{cid}_total"] = d.timings.get("total")
    off = next((c["dose_scale"] for c in candidates if c.get("dose_scale")), None)
    if off is not None:
        who, d50, want = off["name"] or off["structure_id"], off["d50_gy"], off["rx_gy"]
        notes.append(f"{who} 的 D50 {d50:g} Gy，處方 {want:g} Gy：劑量的規模不對，先檢查條件的單位與數值"
                     "（例如處方的百分比被當成 Gy）")  # fmt: skip
    doc = {
        "engine": ENGINE,
        "engine_version": cccs.ENGINE_VERSION,
        "experimental": EXPERIMENTAL_LABEL,
        "stage": "navigate" if nav else ("deliverable" if any(c["deliverable"] for c in candidates) else "fluence"),
        "calc_grid": grid.to_wire(),
        "fractions": fractions,
        "axes": [{"key": a.key, "label": a.label, "kind": a.kind, "goal_ids": a.goal_ids} for a in ax],
        "anchors": anchors_doc,
        **({"auto_angles": auto_doc} if auto_doc else {}),
        "candidates": candidates,
        "notes": notes,
        "timings": {**timings, "total": round(time.time() - t0, 2)},
    }
    write_result(out, doc)
    progress("done", 100.0, "")
    return doc


def _judged(res: Any, goals: list[gl.Goal], voi: np.ndarray) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """理想通量的結果：完整 CCCS 劑量上沒達成的硬限制與跟它拉扯的條件。"""
    import cupy as cp

    st = {r["goal_id"]: r for r in res.evaluation}
    violated = [{"goal_id": g.goal_id, "label": g.label(), "value": st[g.goal_id]["value"],
                 "margin": st[g.goal_id]["margin"]}
                for g in goals if g.role == "constraint" and st.get(g.goal_id, {}).get("status") == "fail"]  # fmt: skip
    if not violated:
        return [], []
    d = cp.asarray(np.nan_to_num(np.asarray(res.dose_gy).ravel()[voi]), dtype=cp.float32)
    P = res.problem
    saved = P.correction
    P.correction = None
    try:
        conflicts = fmo._conflicts(P, d, [v["goal_id"] for v in violated])
    finally:
        P.correction = saved
    return violated, conflicts


def cp_asnumpy(a: Any) -> np.ndarray:
    import cupy as cp

    return cp.asnumpy(a)


def _save(
    d: Path, dose: np.ndarray, intensities: list[np.ndarray] | None = None, *, air: np.ndarray | None = None
) -> dict[str, Any]:
    """候選的劑量（`air`：空氣體素 → `dose.npy` 不報、另存 `dose_air.npy` 只拿來顯示）與理想通量。"""
    d.mkdir(parents=True, exist_ok=True)
    if air is not None:
        dose, air_dose = split_air(np.asarray(dose), air)
        np.save(d / "dose_air.npy", np.asarray(air_dose, dtype=np.float32))
    np.save(d / "dose.npy", np.asarray(dose, dtype=np.float32))
    for i, inten in enumerate(intensities or []):
        np.save(d / f"intensity_{i}.npy", np.asarray(inten, dtype=np.float32))
    finite = np.isfinite(dose)
    return {"dose_max_gy": float(np.nanmax(dose)) if finite.any() else 0.0}


def _empty() -> Any:
    from ..delivery import Delivery

    return Delivery(beams=[], fractions=1)
