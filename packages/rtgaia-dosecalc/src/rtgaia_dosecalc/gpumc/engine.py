"""GPU Monte Carlo 引擎：`run(input, workdir, progress) -> CalcResult`，跟 OpenTOPAS 引擎同一個介面、同一個射源模型。

* 病人：`topas.patient_on_grid`（同一份密度與材質、同一個計算網格與內插、同一套空氣規則）。
* 射源：`topas.source_plan`（每一小段的錐角、歷史數、換算 M 都一樣）；準直器在 GPU 上算鎢的衰減、不模擬散射。
* MU 校正：跟 TOPAS 同一個參考條件（10 × 10、SSD 100、水中 dmax、水箱 40 × 30 × 40 cm、1 cm × 2 mm × 1 cm 計分），
  快取在資料目錄（模型或引擎一改就重算；GPU 上約十秒）。
* 磁場（MR-Linac，研究用；`options.magnetic_field`，見 `magnetic`）：每個射束把機房裡的磁場轉到病人 LPS 交給
  kernel；MU 校正在同一個磁場裡做（參考條件不變），快取依磁場分開。
* 不確定度：批次法（`BATCHES` 批；選項 `batches` 可改 —— 每一批的時間由最慢的幾個歷史決定，批數少的固定開銷小，
  不需要不確定度的計算（例如逆向計畫中途的修正）用 1–2 批）。
"""

from __future__ import annotations

import dataclasses
import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np

from .. import beam_models, magnetic, wedge_filter
from ..delivery import Beam, bld_to_lps, wedge_in
from ..engines import topas
from ..package import CalcInput, CalcResult, split_air
from . import tables, transport

ENGINE_VERSION = "rtgaia-gpumc 10"
BATCHES = 10
DEFAULT_HISTORIES = 200_000_000
CALIBRATION_HISTORIES = 100_000_000
JAW_HALF_WIDTH_MM = topas.JAW_WIDTH_MM / 2


EC_LINES = 40
"""電子污染能譜的離散線數（指數分佈切在標稱能量）。"""


def electron_spectrum(mean_mev: float, max_mev: float, lines: int = EC_LINES) -> tuple[np.ndarray, np.ndarray]:
    """電子污染的能譜：exp(−E／平均)，0.1 MeV 到標稱能量，`lines` 段的中點與機率。"""
    edges = np.linspace(0.1, max(0.2, max_mev), lines + 1)
    mids = (edges[:-1] + edges[1:]) / 2
    w = np.exp(-mids / max(mean_mev, 1e-3)) * np.diff(edges)
    return mids, w / w.sum()


ROUNDED_HEIGHTS = 32
"""圓弧葉端在葉片厚度內取樣的高度數（平的葉端 3 個就夠：被擋的比例只在斜穿邊緣時才不是 0 或 1）。"""


def _device(
    axis: int, spec: dict[str, Any], bounds: list[float], neg: list[list[float]], pos: list[list[float]]
) -> dict:
    return {
        "axis": axis,
        "top": float(spec["source_to_upstream_mm"]),
        "thick": float(spec["thickness_mm"]),
        "dens": float(spec.get("density_factor") or 1.0),
        # 圓弧葉端（GPU）：`leaf_end: rounded` 的 MLC 用規格的葉端半徑、32 個高度取樣；其他 3 個高度、平的
        "tip_r": float(spec.get("leaf_end_radius_mm") or 0.0) if spec.get("leaf_end") == "rounded" else 0.0,
        "nh": ROUNDED_HEIGHTS if spec.get("leaf_end") == "rounded" else 3,
        "tip_off": float(spec.get("leaf_end_offset_physical_mm") or 0.0) if spec.get("leaf_end") == "rounded" else 0.0,
        "bounds": bounds,
        "neg": neg,
        "pos": pos,
    }


def beam_source(beam: Beam, model: dict[str, Any], histories: int) -> tuple[transport.BeamSource, float]:
    """`topas.source_plan` → kernel 的陣列；回 (射源, 換算 M)。"""
    p = model["params"]
    plan = topas.source_plan(beam, model, histories)
    states = plan.states
    col = p["collimators"]
    devs: list[dict] = []
    jaw_rows = [-JAW_HALF_WIDTH_MM, JAW_HALF_WIDTH_MM]
    for key, axis in (("fixed_y", 1), ("fixed_x", 0)):
        if key in col:
            h = float(col[key]["half_field_mm"])
            devs.append(_device(axis, col[key], jaw_rows, [[-h]] * len(states), [[h]] * len(states)))
    if "jaw_y" in col:
        devs.append(
            _device(1, col["jaw_y"], jaw_rows, [[cp.jaw_y[0]] for cp, _ in states], [[cp.jaw_y[1]] for cp, _ in states])
        )
    if "jaw_x" in col:
        devs.append(
            _device(0, col["jaw_x"], jaw_rows, [[cp.jaw_x[0]] for cp, _ in states], [[cp.jaw_x[1]] for cp, _ in states])
        )
    names = beam.mlc_devices or (["MLCX"] if beam.leaf_boundaries_mm else [])
    for bounds, a_attr, b_attr, name in (
        (beam.leaf_boundaries_mm, "mlc_a", "mlc_b", names[0] if names else None),
        (beam.leaf2_boundaries_mm, "mlc2_a", "mlc2_b", "MLCX2"),
    ):
        if not bounds or name is None or getattr(states[0][0], a_attr) is None:
            continue
        rows_a = [getattr(cp, a_attr) for cp, _ in states]
        rows_b = [getattr(cp, b_attr) for cp, _ in states]
        # DLG（dosimetric leaf gap，等中心平面 mm）：圓弧葉端的透光 → 每對葉片的開口兩側各放大 DLG／2；
        # 圓弧葉端直接模擬的（`leaf_end: rounded`）不放大 —— DLG 是結果、不是參數
        half_dlg = 0.0 if col[name].get("leaf_end") == "rounded" else float(col[name].get("dlg_mm") or 0.0) / 2
        neg = [
            [min(a, b) - half_dlg for a, b in zip(ra, rb, strict=True)] for ra, rb in zip(rows_a, rows_b, strict=True)
        ]
        pos = [
            [max(a, b) + half_dlg for a, b in zip(ra, rb, strict=True)] for ra, rb in zip(rows_a, rows_b, strict=True)
        ]
        devs.append(_device(0, col[name], list(bounds), neg, pos))
    dev_i, dev_f, bnd, posv = [], [], [], []
    for d in devs:
        nleaf = len(d["bounds"]) - 1
        dev_i.append([d["axis"], nleaf, len(bnd), len(posv)])
        dev_f.append([d["top"], d["thick"], d["dens"], d["tip_r"], float(d["nh"]), d["tip_off"]])
        bnd.extend(d["bounds"])
        for neg_row, pos_row in zip(d["neg"], d["pos"], strict=True):
            for lo, hi in zip(neg_row, pos_row, strict=True):
                posv.extend([lo, hi])
    hist_ec = plan.hist_ec or [0] * len(states)
    counts = np.asarray(
        [a + b + c for a, b, c in zip(plan.hist_pr, plan.hist_ef, hist_ec, strict=True)], dtype=np.uint64
    )
    cum = np.concatenate([[0], np.cumsum(counts)]).astype(np.uint64)
    rot = np.asarray(
        [bld_to_lps(cp.gantry_deg, cp.collimator_deg, cp.couch_deg, beam.patient_position).ravel() for cp, _ in states]
    )
    cones_c = plan.cones_c or [(0.0, 0.0)] * len(states)
    cone = np.asarray([[*cpm, *cem, *ccm] for cpm, cem, ccm in zip(plan.cones_p, plan.cones_e, cones_c, strict=True)])
    ef = p.get("extra_focal") or {}
    ec = p.get("electron_contamination") or {}
    ec_e, ec_w = electron_spectrum(float(ec.get("mean_energy_mev") or 1.0), float(model["energy_mv"]))
    sig = p.get("angular_sigma_deg")
    src = transport.BeamSource(
        cum=cum,
        nef=np.asarray(plan.hist_ef, dtype=np.int32),
        rot=rot,
        cone=cone,
        iso=tuple(float(v) for v in beam.isocenter_lps),
        sad=float(beam.sad_mm),
        z_ef=float(plan.z_ef),
        sigma_focal=float(p["focal_spot_sigma_mm"]),
        sigma_ef=float(ef.get("sigma_mm") or 0.0),
        m_spread=math.sin(math.radians(float(sig)) / 2) if sig else 0.0,
        dev_i=np.asarray(dev_i, dtype=np.int32).reshape(-1, 4),
        dev_f=np.asarray(dev_f, dtype=np.float32).reshape(-1, 6),
        bounds=np.asarray(bnd if bnd else [0.0], dtype=np.float32),
        positions=np.asarray(posv if posv else [0.0, 0.0], dtype=np.float32),
        energies_mev=np.asarray(p["spectrum_mev"], dtype=np.float64),
        weights=np.asarray(p["spectrum_weights"], dtype=np.float64),
        nec=np.asarray(hist_ec, dtype=np.int32),
        z_ec=float(plan.z_ec),
        sigma_ec=float(ec.get("sigma_mm") or 0.0),
        ec_energies_mev=ec_e,
        ec_weights=ec_w,
    )
    radial = topas.radial_profile(model)
    if radial is not None:
        src.radial_r_mm, src.radial_w = radial
    states_in = [wedge_in(beam, cp) for cp, _ in states]
    if any(states_in):
        spec, why = wedge_filter.match(model, beam.wedge or {})
        if spec is None:
            raise ValueError(why)
        src.wedge_s, src.wedge_t, src.wedge_z = spec.s_mm, spec.t_mm, spec.z_mm
        src.wedge_axis = wedge_filter.axis(float((beam.wedge or {}).get("orientation_deg") or 0.0))
        src.wedge_material = spec.material
        src.wedge_states = np.asarray(states_in, dtype=np.uint8)
    soft = p.get("offaxis_softening") or {}
    if soft.get("k"):
        src.soft_mode = SOFTENING_METHODS[str(soft.get("method") or "cu_equivalent")]
        src.soft_k = float(soft["k"])
        src.soft_mu = np.asarray(
            [beam_models.cu_mu_rho(float(e)) * beam_models.CU_DENSITY / 10.0 for e in p["spectrum_mev"]]
        )
        # 等效銅用拒絕抽樣（最多 256 次）：最外圍（300 mm）的接受率太低時抽到的能譜有偏差 → 拒絕這種參數
        span = (float(src.soft_mu.max()) - float(src.soft_mu.min())) * src.soft_k * SOFTENING_MAX_R_MM / 100.0
        if src.soft_mode == 1 and span > SOFTENING_MAX_SPAN:
            raise ValueError(f"離軸軟化的 k 太大（{src.soft_k:g}）：外圍的能譜抽樣會有偏差")
    return src, plan.m_equiv


SOFTENING_METHODS = {"cu_equivalent": 1, "energy_scale": 2}
SOFTENING_MAX_R_MM = 300.0
SOFTENING_MAX_SPAN = 3.0
"""等效銅的拒絕抽樣：外圍的 (μ_max − μ_min)·Δt ≤ 3 → 最低的接受率 e⁻³ ≈ 5%，256 次幾乎一定抽得到。"""
"""離軸能譜軟化（只有 GPU 引擎）：`params.offaxis_softening = {"method": …, "k": …}`，r 是等中心平面的半徑。
* `cu_equivalent`：原射源的能譜在半徑 r 乘上 exp(μ_Cu(E)·Δt)、Δt ＝ k·r／100（mm 銅）—— 離軸少濾掉多少銅（整平濾片
  外圍比較薄；FFF 沒有濾片，但靶的制動輻射高能的比較集中在前方，效果像一樣）。只改能譜形狀，不改通量（通量是徑向通量）。
* `energy_scale`：每個光子的能量乘 1 − k·r／100（最小 0.1）—— 最簡單的參數化，拿來比較。"""


def calibration_key(model: dict[str, Any], field: magnetic.MagneticField | None = None) -> str:
    key = f"gpu-{model['model_id']}-{beam_models.model_hash(model)}-{ENGINE_VERSION.replace(' ', '_')}"
    if field is not None:
        d = "_".join(f"{v:.4f}" for v in field.direction_iec)
        key += f"-B{field.strength_t:.4f}T_{d}_{transport.FIELD_MAX_ANGLE_RAD:g}"
    return key


def calibration(
    model: dict[str, Any], cache_dir: Path, tb: tables.Tables, *, progress: Any = None,
    field: magnetic.MagneticField | None = None,
) -> float:  # fmt: skip
    """每 MU 幾個歷史（同 `topas.calibration` 的定義與參考條件）。快取。`field`：MR-Linac 的磁場 —— MU 的定義是在
    磁場裡的參考條件（機器就是在磁場裡校正的）。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"{calibration_key(model, field)}.json"
    if cached.exists():
        return float(json.loads(cached.read_text(encoding="utf-8"))["histories_per_mu"])
    c = model["calibration"]
    ref = topas.reference_beam(model)
    nb = max(1, CALIBRATION_HISTORIES // BATCHES)
    src, m_equiv = beam_source(ref, model, nb)
    # 水箱：x −200…200（40 格）、y 0…300（150 格，2 mm）、z −200…200（40 格）；表面在等中心（y ＝ 0）
    mat = np.full((40, 150, 40), tables.WATER, dtype=np.uint8)
    rho = np.ones(mat.shape, dtype=np.float32)
    spacing, corner = (10.0, 2.0, 10.0), (-200.0, 0.0, -200.0)

    def prog(f: float) -> None:
        if progress is not None:
            progress("calibrating", 5.0 * f, "MU calibration")

    b_ref = None if field is None else tuple(field.lps_vector(0.0, ref.patient_position))
    mean, _sd, info = transport.simulate_beam(
        tb, mat, rho, spacing, corner, src, batches=BATCHES, seed=12345, progress=prog, field_t=b_ref
    )
    dose = transport.dose_gy_per_history(mean, rho, spacing)  # nb 個歷史的總和
    axis = dose[19:21, :, 19:21].mean(axis=(0, 2))
    smooth = np.convolve(axis, np.ones(3) / 3, mode="same")
    j = int(np.argmax(smooth[1:-1])) + 1
    d_per_hist = float(smooth[j]) / m_equiv
    hpm = float(c["gy_per_mu"]) / d_per_hist
    doc = {
        "model_id": model["model_id"],
        "model_hash": beam_models.model_hash(model),
        "engine_version": ENGINE_VERSION,
        "histories": nb * BATCHES,
        "dmax_mm": (j + 0.5) * 2.0,
        "dose_per_history_gy": d_per_hist,
        "histories_per_mu": hpm,
        **({"magnetic_field": field.to_wire()} if field is not None else {}),
        "depth_dose_gy": [float(x) for x in axis],
        "depth_step_mm": 2.0,
        "seconds": info["seconds"],
    }
    cached.write_text(json.dumps(doc), encoding="utf-8")
    return hpm


def run(inp: CalcInput, workdir: Any, progress: Any) -> CalcResult:
    if any(b.radiation_type == "ELECTRON" for b in inp.delivery.beams):
        if inp.options.get("magnetic_field"):
            raise ValueError("電子射束不能加磁場（MR-Linac 只有光子）")
        from ..electron_plan import run as run_electron

        return run_electron(inp, workdir, progress)
    t0 = time.time()
    out = Path(workdir)
    data_dir = out.parent.parent
    model = inp.beam_model
    histories = int(inp.options.get("histories") or DEFAULT_HISTORIES)
    seed = int(inp.options.get("seed") or 1)
    field = magnetic.from_options(inp.options)
    progress("preparing", 0.0, "physics tables")
    tb = tables.build(data_dir / "gpumc", image=topas.IMAGE, g4data=topas.g4data(), extra=tables.PATIENT_EXTRA)
    progress("preparing", 1.0, "patient")
    out_grid = inp.dose_grid
    grid = topas.calc_grid(out_grid, inp.options.get("calc_spacing_mm"), ct_hu=inp.ct_hu,
                           ct_grid=inp.ct_grid)
    inp = dataclasses.replace(inp, dose_grid=grid)
    _codes, rho, mat, pinfo = topas.patient_on_grid(inp)
    corner = tuple(float(o - s / 2) for o, s in zip(grid.origin, grid.spacing, strict=True))
    hpm = calibration(model, data_dir / "calibration", tb, progress=progress, field=field)
    alternatives = (
        list((model.get("fit") or {}).get("alternatives") or []) if inp.options.get("model_sensitivity") else []
    )
    # 敏感度要多算幾次：進度條把主計算放在前面、每個變體各一段
    span = 95.0 / (1 + len(alternatives))

    def run_plan(
        m: dict[str, Any], h: float, base: float, label: str
    ) -> tuple[dict[int, np.ndarray], np.ndarray, dict[str, Any]]:
        return _simulate_plan(inp, m, h, tb, mat, rho, grid, corner, histories, seed, base, span, label, progress,
                              field=field)

    per_beam, var_total, stats = run_plan(model, hpm, 5.0, "")
    components = stats.pop("components", None)
    air = (rho < topas.AIR_DENSITY_LIMIT) | (mat == 0)
    numbers = list(per_beam)
    total = np.sum(list(per_beam.values()), axis=0)
    dose, air_dose = split_air(total, air)
    sensitivity = []
    for i, alt in enumerate(alternatives):
        variant = beam_models.with_overrides(model, alt["overrides"], f"~alt{i + 1}")
        h = calibration(variant, data_dir / "calibration", tb, field=field)
        alt_beams, _v, _s = run_plan(variant, h, 5.0 + span * (i + 1), f"{alt['stage']} {i + 1}")
        alt_dose = np.where(air, np.nan, np.sum(list(alt_beams.values()), axis=0))
        sensitivity.append({**alt, **dose_ratio(dose, alt_dose)})
    sigma = np.where(air, np.nan, np.sqrt(var_total))
    per_list = [np.where(air, np.nan, per_beam[n]) for n in numbers]
    comp_names = list(components) if components else []
    comp_list = [np.where(air, np.nan, components[k]) for k in comp_names]
    if grid is not out_grid:
        dose, sigma, *rest = topas.to_output([dose, sigma, *per_list, *comp_list], grid, out_grid)
        # 空氣的值自己內插（跟上面一起的話，權重只算有劑量的體素，空氣就全沒了）
        (total,) = topas.to_output([total], grid, out_grid)
        per_list, comp_list = rest[: len(per_list)], rest[len(per_list) :]
        _c, rho_o, mat_o, _i = topas.patient_on_grid(dataclasses.replace(inp, dose_grid=out_grid))
        air = (rho_o < topas.AIR_DENSITY_LIMIT) | (mat_o == 0)
        dose = np.where(air, np.nan, dose)
        air_dose = np.where(air, total, np.nan)
        per_list = [np.where(air, np.nan, v) for v in per_list]
        comp_list = [np.where(air, np.nan, v) for v in comp_list]
    with np.errstate(invalid="ignore", divide="ignore"):
        unc = np.where(dose > 0, sigma / dose, np.nan).astype(np.float32)
    unc = np.where(np.isnan(dose), np.nan, unc).astype(np.float32)
    field_info = magnetic_info(field, inp.delivery.beams)
    return CalcResult(
        dose_gy=np.asarray(dose, dtype=np.float32),
        uncertainty=unc,
        per_beam_gy={n: v.astype(np.float32) for n, v in zip(numbers, per_list, strict=True)},
        components_gy={k: v.astype(np.float32) for k, v in zip(comp_names, comp_list, strict=True)},
        air_dose_gy=np.asarray(air_dose, dtype=np.float32),
        info={
            "engine": "gpu",
            "engine_version": ENGINE_VERSION,
            "seconds": round(time.time() - t0, 1),
            "seconds_transport": round(stats["seconds"], 1),
            "histories": stats["histories"],
            "histories_per_mu": hpm,
            "dose_quantity": "to medium",
            "calibration": pinfo,
            "physics": "rtgaia-gpumc: Geant4 opt4 tables, class II condensed history, mixed elastic scattering"
            + (f"; uniform magnetic field {field.strength_t:g} T (helical charged-particle steps)" if field else ""),
            "collimator_absorbed_fraction": float(np.mean(stats["absorbed"])) if stats["absorbed"] else 0.0,
            "air_voxels": int(air.sum()),
            "calc_grid": {"size": list(grid.size), "spacing_mm": list(grid.spacing)},
            "notes": [topas.AIR_NOTE, GPU_NOTE if "electron_contamination" not in model["params"] else GPU_NOTE_EC,
                      *topas.extended_notes(grid, out_grid)]
            + sensitivity_notes(inp.options.get("model_sensitivity"), sensitivity)
            + (field_info["notes"] if field_info else []),
            **({"magnetic_field": field_info["field"]} if field_info else {}),
            **({"model_sensitivity": sensitivity} if inp.options.get("model_sensitivity") else {}),
        },
    )


def _simulate_plan(
    inp: CalcInput,
    model: dict[str, Any],
    hpm: float,
    tb: tables.Tables,
    mat: np.ndarray,
    rho: np.ndarray,
    grid: Any,
    corner: tuple[float, ...],
    histories: int,
    seed: int,
    base: float,
    span: float,
    label: str,
    progress: Any,
    *,
    field: magnetic.MagneticField | None = None,
) -> tuple[dict[int, np.ndarray], np.ndarray, dict[str, Any]]:
    """一個模型算整份計畫（計算網格上，每個射束的 Gy 與合成的變異數）。種子只跟射束編號有關 → 同一份計畫換模型
    （敏感度的變體）時雜訊高度相關，比值的雜訊小。"""
    beams = inp.delivery.beams
    total_mu = sum(b.mu for b in beams)
    per_beam: dict[int, np.ndarray] = {}
    var_total = np.zeros(mat.shape)
    stats: dict[str, Any] = {"seconds": 0.0, "histories": 0, "absorbed": []}
    split = bool(inp.options.get("decompose")) and not label  # 敏感度的變體不分
    comps = {k: np.zeros(mat.shape) for k in transport.COMPONENTS} if split else None
    done = 0.0
    for beam in beams:
        if beam.mu <= 0 or not topas._states(beam):
            # 沒有出束的射束（例如逆向計畫把一整條弧的 MU 降到 0）：劑量是 0，不模擬
            per_beam[beam.number] = np.zeros(mat.shape, dtype=np.float32)
            continue
        n_beam = max(topas.MIN_HISTORIES_PER_BEAM, int(round(histories * beam.mu / total_mu)))
        batches = max(1, int(inp.options.get("batches") or BATCHES))
        nb = max(1, n_beam // batches)
        src, m_equiv = beam_source(beam, model, nb)
        share = beam.mu / total_mu
        name = f"{label} · {beam.name}" if label else beam.name

        def prog(f: float, done: float = done, w: float = share, name: str = name) -> None:
            progress("calculating", base + span * (done + w * f), name)

        b_lps = None if field is None else tuple(beam_field(field, beam))
        mean, sd, info = transport.simulate_beam(
            tb, mat, rho, tuple(grid.spacing), corner, src, batches=batches, seed=seed * 1000 + beam.number,
            progress=prog, split=split, field_t=b_lps,
        )  # fmt: skip
        stats["seconds"] += info["seconds"]
        stats["histories"] += info["histories"]
        stats["absorbed"].append(info["absorbed_fraction"])
        scale = beam.mu * hpm / m_equiv * inp.delivery.fractions
        dose = transport.dose_gy_per_history(mean, rho, tuple(grid.spacing))
        sigma = transport.dose_gy_per_history(sd, rho, tuple(grid.spacing))
        per_beam[beam.number] = (dose * scale).astype(np.float32)
        var_total += (sigma * scale) ** 2
        if comps is not None:
            for k, part in zip(transport.COMPONENTS, info["components"], strict=True):
                comps[k] += transport.dose_gy_per_history(part, rho, tuple(grid.spacing)) * scale
        done += share
    if comps is not None:
        stats["components"] = comps
    return per_beam, var_total, stats


def beam_field(field: magnetic.MagneticField, beam: Beam) -> np.ndarray:
    """這個射束的磁場（病人 LPS，T）：床角取第一個控制點（一個射束裡床角不變，`from_rtplan` 檢查過）。"""
    couch = float(beam.control_points[0].couch_deg) if beam.control_points else 0.0
    return field.lps_vector(couch, beam.patient_position)


def magnetic_info(field: magnetic.MagneticField | None, beams: list[Beam]) -> dict[str, Any] | None:
    """結果裡記的磁場：設定（IEC fixed）、每個射束在病人裡的向量（LPS）、說明。"""
    if field is None:
        return None
    wire = field.to_wire()
    doc = {**wire, "description": magnetic.describe(wire), "max_step_angle_rad": transport.FIELD_MAX_ANGLE_RAD,
           "beams_lps_t": {str(b.number): [round(float(v), 6) for v in beam_field(field, b)] for b in beams},
           "mu_calibration": "in the same field"}  # fmt: skip
    notes = [magnetic.NOTE] + ([magnetic.NOTE_SIGN] if wire.get("assumed_sign") else [])
    return {"field": doc, "notes": notes}


SENSITIVITY_HIGH_DOSE = 0.5
"""敏感度比的是劑量 ≥ 參考最大值（第 99.5 百分位）50% 的體素 —— 跟不確定度摘要、γ 的高劑量區一致。"""


def dose_ratio(dose: np.ndarray, other: np.ndarray) -> dict[str, float | None]:
    """變體 ÷ 主計算在高劑量區的比值：中位數與 5／95 百分位（同一組種子，雜訊大部分相消）。"""
    ok = np.isfinite(dose) & np.isfinite(other) & (dose > 0)
    if not ok.any():
        return {"median_ratio": None, "p5_ratio": None, "p95_ratio": None}
    hi = ok & (dose >= SENSITIVITY_HIGH_DOSE * float(np.percentile(dose[ok], 99.5)))
    r = other[hi] / dose[hi]
    return {
        "median_ratio": float(np.median(r)),
        "p5_ratio": float(np.percentile(r, 5)),
        "p95_ratio": float(np.percentile(r, 95)),
    }


def sensitivity_notes(requested: Any, sensitivity: list[dict[str, Any]]) -> list[str]:
    if not requested:
        return []
    if not sensitivity:
        return [SENSITIVITY_NONE]
    worst = max(abs(float(x["median_ratio"]) - 1.0) for x in sensitivity if x.get("median_ratio") is not None)
    pct = f"{100 * worst:.1f}"
    return [f"射束模型擬合裡一樣好的其他參數，讓高劑量區的劑量最多差 {pct}%（中位數；見模型敏感度）"]


SENSITIVITY_NONE = "射束模型沒有弱約束的參數（或不是擬合出來的模型）：沒有算模型敏感度"


GPU_NOTE = "GPU Monte Carlo：機頭只算鎢的衰減，沒有準直器散射與電子污染（跟 OpenTOPAS 的機頭模擬比，絕對劑量約高 1.5%）"
GPU_NOTE_EC = "GPU Monte Carlo：機頭只算鎢的衰減（不模擬準直器散射）；電子污染用射束模型的虛擬射源"
