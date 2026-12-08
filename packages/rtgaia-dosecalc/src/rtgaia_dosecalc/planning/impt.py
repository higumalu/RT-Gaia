"""IMPT（質子強度調控）的逆向計畫：spot 擺放 → 解析鉛筆束的劑量影響矩陣（標稱 ＋ 誤差情境）→ 穩健最佳化（同一套
條件、優先序、正常組織項）→ 每 spot 最小 MU → 質子 Monte Carlo 的劑量 → 修正項 → 再最佳化 → 最後的 Monte Carlo。

* 權重 x ＝ 每個 spot 每次的 MU；矩陣 ＝ 整個療程的 Gy(RBE)（RBE 1.1、dose-to-water，跟質子引擎一樣）。
* 穩健最佳化（預設開）：擺位 ±`setup_mm`（六個方向）與射程 ±`range_pct` %（`robust.scenario_set`）；
  逐體素最差（`vwwc`）或整體最差（`minimax`）。spot 的側向範圍多放擺位誤差、深度多放射程誤差。
* **最小 MU**：最佳化後低於機器最小 MU 一半的 spot 拿掉、其他低於最小值的下限設成最小值，再最佳化（重複兩次）；
  最後的計畫每個 spot 都在 [最小, 最大] MU 裡。
* 候選：穩健的計畫（c1）；開了穩健又選 `compare_nominal` 時多一個只看標稱的計畫（c2，同一組 spot）—— 兩個都做誤差情境的
  評估（鉛筆束的情境差 ＋ Monte Carlo 的標稱劑量），看得出穩健最佳化換到了什麼。
* 每個候選寫 `ion_delivery.json`（`IonDelivery`）：存成 RT Ion Plan（`rtgaia_core`）與計畫檢查用。
* **最後一次 Monte Carlo 的統計量**：修正用的 MC 用 `mc_histories`；最後一次（判定用）的歷史數照前一次 MC 在 target
  裡量到的不確定度換算（σ ∝ 1／√N）到 target 裡每個體素相對不確定度（1σ）的中位數 ≤ `mc_uncertainty_pct`（預設 1 %），
  上限 `mc_max_histories`；量出來還差太多（只有一次 MC、或換算低估）就照量到的再跑一次。需要的歷史數跟 target 的
  體積 ÷ 體素體積成正比（同一個不確定度，每個體素要分到一樣多的質子）—— 用量的而不是用公式估，射束數、射程、
  網格都自動算進去。達到的不確定度寫在結果裡；沒達成、但差距在 2σ 內的條件標 `noise_limited`（跟光子一樣）。
"""

from __future__ import annotations

import dataclasses
import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np

from . import EXPERIMENTAL_LABEL, fmo
from . import goals as gl
from . import problem as pr
from . import robust as rb
from .package import PlanInput, unreported, write_result

ENGINE = "proton"
DEFAULT_OPTIONS: dict[str, Any] = {
    "spot_spacing_mm": 5.0,
    "layer_factor": 1.0,
    "spot_margin_mm": 5.0,
    "distal_margin_mm": 3.0,
    "proximal_margin_mm": 3.0,
    "robust": True,
    "robust_mode": "vwwc",
    "setup_mm": 3.0,
    "range_pct": 3.5,
    "scenario_set": "axes",
    "mc_histories": 4_000_000,
    "mc_uncertainty_pct": 1.0,
    "mc_max_histories": 40_000_000,
    "correction_rounds": 1,
    "compare_nominal": True,
    "layer_reduction": False,
    "auto_angles": 0,
    "nto": {"enabled": True},
}
MIN_MU_ROUNDS = 2
LAYER_MIN_SHARE = 0.25
"""減少能量層：一層的 MU 低於這個射束每層平均 MU 的這個比例就拿掉（整層的 spot 上限設 0），再最佳化。"""
LAYER_ROUNDS = 3
AUTO_STEP_DEG = 10.0
AUTO_MIN_SEPARATION_DEG = 40.0
OAR_DISTAL_MM = 10.0
"""自動選角：OAR 在 target 遠端這麼近（WEPL）的射線算「射程停在 OAR 前面」。"""
FAN_PAD_MM = 45.0
"""WEPL 網格比 target 的投影多出來的範圍（邊距 ＋ 鉛筆束的截斷半徑）。"""
MC_HISTORY_SAFETY = 1.15
"""換算最後一次的歷史數時多乘的比例（不確定度本身的估計也有起伏）。"""
MC_RERUN_TOLERANCE = 1.15
"""最後一次的不確定度比目標高出這個倍數以上（而且還沒到上限）就照量到的再跑一次。"""
CORRECTION_SMOOTH_MM = 3.0
"""Monte Carlo − 鉛筆束的修正項先用這個 σ 的高斯平滑：鉛筆束的系統差是平滑的，MC 的統計起伏不要被最佳化當真
（不然最佳化會去「修」這一次的雜訊，下一次 MC 的雜訊又不一樣）。"""


def _world(grid: Any, flat: np.ndarray) -> np.ndarray:
    ni, nj, _nk = grid.size
    ii = flat % ni
    jj = (flat // ni) % nj
    kk = flat // (ni * nj)
    return grid.index_to_world(np.stack([ii, jj, kk], axis=1).astype(np.float64))


def _geometry(spec: dict[str, Any], d0: dict[str, Any], vsad: tuple[float, float]) -> Any:
    from ..proton.pencil import BeamGeometry

    return BeamGeometry(float(spec.get("gantry_deg") or 0.0), float(spec.get("couch_deg") or 0.0),
                        float(spec.get("collimator_deg") or 0.0), str(d0.get("patient_position") or "HFS"),
                        tuple(float(v) for v in d0["isocenter_lps"]), vsad)  # type: ignore[arg-type]


def _fan_for(geom: Any, target_lps: np.ndarray, spr_ct: np.ndarray, rho_ct: np.ndarray, ct_grid: Any, *,
             pad: float, shift: Any = None, dxy: float = 2.0, dz: float = 1.0) -> Any:  # fmt: skip
    from ..proton import pencil

    X, Y = geom.fan(geom.to_beam(target_lps, shift))
    cx, cy = 0.5 * (float(X.min()) + float(X.max())), 0.5 * (float(Y.min()) + float(Y.max()))
    half = (0.5 * float(np.ptp(X)) + pad, 0.5 * float(np.ptp(Y)) + pad)
    return pencil.fan_grid(geom, spr_ct, rho_ct, ct_grid, half, dxy=dxy, shift=shift, center_xy=(cx, cy), dz=dz)


def auto_angles(n: int, d0: dict[str, Any], vsad: tuple[float, float], target_lps: np.ndarray,
                oar_lps: np.ndarray, spr_ct: np.ndarray, rho_ct: np.ndarray, ct_grid: Any,
                couch_deg: float = 0.0) -> tuple[list[float], dict[str, Any]]:  # fmt: skip
    """簡單的自動選角：每 10° 一個候選，分數 ＝ target 的 WEPL 中位數 ＋ 2 × 標準差（路徑越短、越均勻越好）＋
    「射程停在 OAR 前面」的射線比例 × 200 mm；挑分數最低、彼此至少差 `AUTO_MIN_SEPARATION_DEG` 的 n 個。"""
    from scipy.spatial import cKDTree

    rng = np.random.default_rng(1)
    tp = target_lps[rng.choice(len(target_lps), min(len(target_lps), 4000), replace=False)]
    op = oar_lps[rng.choice(len(oar_lps), min(len(oar_lps), 4000), replace=False)] if len(oar_lps) else oar_lps
    scores = []
    for g in np.arange(0.0, 360.0, AUTO_STEP_DEG):
        geom = _geometry({"gantry_deg": float(g), "couch_deg": couch_deg}, d0, vsad)
        fan = _fan_for(geom, tp, spr_ct, rho_ct, ct_grid, pad=15.0, dxy=4.0, dz=2.0)
        xyz = geom.to_beam(tp)
        X, Y = geom.fan(xyz)
        w = fan.sample(X, Y, xyz[:, 2])
        ok = np.isfinite(w)
        if not ok.any():
            scores.append(math.inf)
            continue
        score = float(np.median(w[ok]) + 2.0 * np.std(w[ok]))
        if len(op):
            oz = geom.to_beam(op)
            oX, oY = geom.fan(oz)
            ow = fan.sample(oX, oY, oz[:, 2])
            tree = cKDTree(np.stack([X[ok], Y[ok]], axis=1))
            hit = 0
            dist, idx = tree.query(np.stack([oX, oY], axis=1), distance_upper_bound=4.0)
            near = np.isfinite(dist) & np.isfinite(ow)
            if near.any():
                # target 在這條射線上的最深處（近似：最近的那個 target 點的 WEPL）
                wt = w[ok][idx[near]]
                hit = int(((ow[near] > wt) & (ow[near] < wt + OAR_DISTAL_MM)).sum())
            score += 200.0 * hit / max(len(op), 1)
        scores.append(score)
    order = np.argsort(scores)
    chosen: list[float] = []
    cands = np.arange(0.0, 360.0, AUTO_STEP_DEG)
    for i in order:
        g = float(cands[i])
        if all(min(abs(g - c) % 360, 360 - abs(g - c) % 360) >= AUTO_MIN_SEPARATION_DEG for c in chosen):
            chosen.append(g)
        if len(chosen) >= n:
            break
    return sorted(chosen), {"candidates": [float(c) for c in cands], "scores": [round(float(s), 2) for s in scores],
                            "chosen": sorted(chosen)}  # fmt: skip


def _matrix(parts: list[tuple[np.ndarray, np.ndarray, np.ndarray]], n_rows: int) -> Any:
    """每個射束的 Aᵀ CSR 片段 → 一個 `spmv.DetCSR`（列 ＝ 體素、行 ＝ 全部的 spot）。"""
    from . import spmv

    indptrs, rows, vals, off = [np.zeros(1, np.int64)], [], [], 0
    for ip, r, v in parts:
        indptrs.append(ip[1:] + off)
        rows.append(r)
        vals.append(v)
        off += int(ip[-1])
    indptr = np.concatenate(indptrs)
    n_cols = len(indptr) - 1
    return spmv.DetCSR.from_arrays(indptr, np.concatenate(rows) if rows else np.zeros(0, np.int32),
                                   np.concatenate(vals) if vals else np.zeros(0, np.float32), (n_cols, n_rows)).T


def target_uncertainty(dose: np.ndarray, uncertainty: np.ndarray | None, voi: np.ndarray,
                       target_rows: np.ndarray) -> float | None:  # fmt: skip
    """target 裡（劑量高於 target 最高劑量一半的體素）每個體素相對不確定度（1σ）的中位數。"""
    if uncertainty is None or not len(target_rows):
        return None
    d = np.nan_to_num(np.asarray(dose, dtype=np.float64)).ravel()[voi][target_rows]
    u = np.asarray(uncertainty, dtype=np.float64).ravel()[voi][target_rows]
    hi = (d > 0.5 * float(d.max())) & np.isfinite(u) if d.size and d.max() > 0 else np.zeros(0, bool)
    return float(np.median(u[hi])) if hi.any() else None


def final_histories(n_prev: int, u_prev: float | None, goal: float, lo: int, hi: int) -> int:
    """要讓不確定度降到 `goal` 的歷史數：n × (u／goal)² × 安全係數，夾在 [lo, hi]、進位到 10 萬。"""
    if u_prev is None or goal <= 0 or u_prev <= goal:
        return max(lo, min(hi, n_prev))
    n = n_prev * (u_prev / goal) ** 2 * MC_HISTORY_SAFETY
    return int(max(lo, min(hi, math.ceil(n / 100_000) * 100_000)))


def smooth_voi(values: Any, voi: np.ndarray, shape: tuple[int, int, int], sigma_vox: tuple[float, ...]) -> Any:
    """VOI 上的量（CuPy）在網格上做只看 VOI 的高斯平滑（normalized convolution），回 VOI 上的值。"""
    import cupy as cp
    from cupyx.scipy import ndimage

    idx = cp.asarray(voi)
    full = cp.zeros(int(np.prod(shape)), dtype=cp.float32)
    w = cp.zeros_like(full)
    full[idx] = values
    w[idx] = 1.0
    num = ndimage.gaussian_filter(full.reshape(shape), sigma_vox, mode="constant", truncate=3.0).ravel()
    den = ndimage.gaussian_filter(w.reshape(shape), sigma_vox, mode="constant", truncate=3.0).ravel()
    return (num[idx] / cp.maximum(den[idx], 1e-6)).astype(cp.float32)


def enforce_min_mu(P: fmo.Problem, x: np.ndarray, min_mu: float, max_mu: float) -> tuple[np.ndarray, dict[str, Any]]:
    """每個 spot 不是 0 就要在 [min_mu, max_mu]：低於一半的拿掉（上限 0）、其他的下限 ＝ min_mu，再最佳化。"""
    n = len(x)
    lower = np.zeros(n) if P.lower is None else np.asarray(P.lower, dtype=np.float64).copy()
    upper = np.full(n, max_mu) if P.upper is None else np.asarray(P.upper, dtype=np.float64).copy()
    dropped = raised = 0
    for _ in range(MIN_MU_ROUNDS):
        small = (x > 0) & (x < min_mu * (1 - 1e-6)) & (upper > 0)
        if not small.any():
            break
        drop = small & (x < 0.5 * min_mu)
        up = small & ~drop
        upper[drop] = 0.0
        lower[up] = min_mu
        dropped += int(drop.sum())
        raised += int(up.sum())
        P.lower, P.upper = lower, upper
        x = np.clip(x, lower, upper)
        x = fmo.solve(P, x, max_outer=3).x
    P.lower, P.upper = lower, upper
    # 最後一道：數值上還有一點點在最小值以下的照同一條規則處理（不再最佳化）
    x = np.where((x > 0) & (x < 0.5 * min_mu), 0.0, x)
    x = np.where((x > 0) & (x < min_mu), min_mu, x)
    x = np.minimum(x, max_mu)
    return x, {"min_mu": min_mu, "dropped": dropped, "raised": raised}


def reduce_layers(P: fmo.Problem, x: np.ndarray, beams: list[list[slice]], *, share: float = LAYER_MIN_SHARE,
                  rounds: int = LAYER_ROUNDS) -> tuple[np.ndarray, dict[str, Any]]:  # fmt: skip
    """減少能量層（照射時間大多花在換層）：每一輪，每個射束 MU 低於「每層平均 × `share`」的層整層拿掉
    （spot 上限 0）再最佳化；沒有層可以拿就停。`beams[b]` ＝ 射束 b 每一層在 x 裡的範圍。"""
    n = len(x)
    upper = np.full(n, np.inf) if P.upper is None else np.asarray(P.upper, dtype=np.float64).copy()
    removed = [0] * len(beams)
    before = [sum(1 for sl in layers if x[sl].sum() > 0) for layers in beams]
    for _ in range(rounds):
        drop = False
        for b, layers in enumerate(beams):
            live = [sl for sl in layers if upper[sl].max(initial=0.0) > 0 and x[sl].sum() > 0]
            if len(live) < 2:
                continue
            mean = float(np.mean([x[sl].sum() for sl in live]))
            for sl in live:
                if x[sl].sum() < share * mean:
                    upper[sl] = 0.0
                    removed[b] += 1
                    drop = True
        if not drop:
            break
        P.upper = upper
        x = fmo.solve(P, np.minimum(x, upper), max_outer=3).x
    P.upper = upper
    after = [sum(1 for sl in layers if x[sl].sum() > 0) for layers in beams]
    return x, {"layers_before": before, "layers_after": after, "removed": removed, "share": share}


def make_delivery(placed: list[Any], x: np.ndarray, *, fractions: int, machine: Any, model: Any,
                  names: list[str], label: str, rx: list[float]) -> Any:  # fmt: skip
    """最佳化的 spot 權重 → `IonDelivery`（只留 MU > 0 的 spot、沒有 spot 的層拿掉）。"""
    from ..proton.ion_plan import EnergyLayer, IonBeam, IonDelivery

    beams = []
    c = 0
    for bi, pb in enumerate(placed):
        layers = []
        for lay in pb.layers:
            n = lay.xy.shape[0]
            xs = x[c : c + n]
            c += n
            sel = xs > 0
            if not sel.any():
                continue
            ml = model.interpolate(lay.nominal_mev)
            fx, fy = 2.3548 * ml.x.sigma_mm, 2.3548 * ml.y.sigma_mm
            rs = pb.range_shifter
            layers.append(EnergyLayer(
                nominal_mev=float(lay.nominal_mev), positions_mm=[[round(float(a), 2), round(float(b), 2)]
                                                                   for a, b in lay.xy[sel]],
                meterset=[float(f"{v:.6g}") for v in xs[sel]], paintings=1, tune_id=f"{0.5 * (fx + fy):.1f}",
                spot_fwhm_mm=[round(fx, 2), round(fy, 2)],
                range_shifter=({"number": 1, "id": rs["id"], "setting": "IN",
                                "isocenter_distance_mm": float(rs["isocenter_distance_mm"]),
                                "wet_mm": float(rs["wet_mm"])} if rs else None),
                snout_position_mm=float(pb.snout_mm),
            ))  # fmt: skip
        total = float(sum(sum(lay.meterset) for lay in layers))
        g = pb.geom
        beams.append(IonBeam(
            number=bi + 1, name=names[bi][:16], radiation_type="PROTON", machine=machine.name, unit="MU",
            beam_meterset=total, final_weight=total, virtual_sad_mm=tuple(g.virtual_sad_mm),  # type: ignore[arg-type]
            isocenter_lps=tuple(g.isocenter_lps), patient_position=g.patient_position,  # type: ignore[arg-type]
            gantry_deg=float(g.gantry_deg), collimator_deg=float(g.collimator_deg), couch_deg=float(g.couch_deg),
            layers=layers, scan_mode="MODULATED", snout_id="SNOUT",
            range_shifters=[{"number": 1, "id": pb.range_shifter["id"], "type": "BINARY"}] if pb.range_shifter else [],
        ))  # fmt: skip
    beams = [b for b in beams if b.layers]
    return IonDelivery(beams=beams, fractions=fractions, plan_label=label, machine_names=[machine.name],
                       conventions={"weights": "absolute", "max_paintings": 1, "snout_moves": False, "units": ["MU"],
                                    "tune_ids": []}, prescription_gy=list(rx))  # fmt: skip


def run(inp: PlanInput, out_dir: str | Path, progress: Any) -> dict[str, Any]:
    import cupy as cp

    from ..ct_calibration import convert, with_material_override
    from ..delivery import Delivery
    from ..engines import topas
    from ..package import CalcInput
    from ..proton import gpu, pencil, plan_check, plan_dose, spots
    from ..proton.beam_model import ProtonBeamModel
    from ..proton.machine import machine_for
    from ..proton.patient import IMPLANT_BASE, patient_media

    t0 = time.time()
    out = Path(out_dir)
    data_dir = out.parent.parent
    opts = {**DEFAULT_OPTIONS, **(inp.scenario.get("options") or {})}
    timings: dict[str, Any] = {}
    notes: list[str] = list(inp.meta.get("notes") or [])
    progress("preparing", 0.0, "proton physics tables")
    model = ProtonBeamModel.from_json(json.dumps(inp.beam_model["params"]))
    machine, _named = machine_for([], (inp.scenario.get("machine") or {}).get("machine_id"))
    prep = gpu.prepare(patient_media(), data_dir / "proton")
    kernels = pencil.Kernels(model, data_dir / "proton", prep)
    conv = with_material_override(convert(inp.calibration, inp.ct_hu), inp.material_override, inp.override_density,
                                  IMPLANT_BASE)  # fmt: skip
    rho_ct = conv.density.astype(np.float32)
    spr_ct = pencil.spr_volume(prep, conv.density, conv.material)
    grid = inp.calc_grid
    calc = CalcInput(engine=ENGINE, delivery=Delivery([], 1), ct_hu=inp.ct_hu, ct_grid=inp.ct_grid, dose_grid=grid,
                     calibration=inp.calibration, beam_model=inp.beam_model, material_override=inp.material_override,
                     override_density=inp.override_density)  # fmt: skip
    _codes, rho, _mat, _info = topas.patient_on_grid(calc)
    from .run import goals_of

    goals = goals_of(inp.goalset)
    rx = [p for p in inp.goalset.get("prescription") or [] if p.get("dose_gy")]
    fractions = int(inp.goalset.get("fractions") or 1)
    body = next((s["structure_id"] for s in inp.structures if s.get("role") == "body"), None)

    def build_problem() -> pr.Prepared:
        return pr.build(goals, inp.masks, rx, spacing=tuple(grid.spacing), rho=rho, body_id=body, nto=opts.get("nto"),
                        subs=inp.subs)  # fmt: skip

    pp = build_problem()
    targets = np.zeros(rho.shape, dtype=bool)
    for p in rx:
        if p["structure_id"] in inp.masks:
            targets |= inp.masks[p["structure_id"]]
    if not targets.any():
        raise ValueError("沒有 target（處方的結構不在計算網格裡）")
    target_lps = _world(grid, np.flatnonzero(targets.ravel()))
    voi_lps = _world(grid, pp.voi)
    d0 = inp.scenario["beam_defaults"]
    vsad = tuple(machine.virtual_sad_mm)
    specs = list(inp.scenario.get("beams") or [])
    robust_on = bool(opts.get("robust"))
    setup = float(opts.get("setup_mm") or 0.0) if robust_on else 0.0
    rng_pct = float(opts.get("range_pct") or 0.0) if robust_on else 0.0
    auto_doc: dict[str, Any] | None = None
    if int(opts.get("auto_angles") or 0) > 0:
        progress("preparing", 3.0, "beam angles")
        oar = np.zeros(rho.shape, dtype=bool)
        for s in inp.structures:
            if s.get("role") == "oar" and s["structure_id"] in inp.masks:
                oar |= inp.masks[s["structure_id"]]
        oar_lps = _world(grid, np.flatnonzero(oar.ravel()))
        chosen, auto_doc = auto_angles(int(opts["auto_angles"]), d0, vsad, target_lps, oar_lps,  # type: ignore[arg-type]
                                       spr_ct, rho_ct, inp.ct_grid)  # fmt: skip
        specs = [{"name": f"G{round(g) % 360:03d}", "gantry_deg": g, "collimator_deg": 0.0, "couch_deg": 0.0}
                 for g in chosen]  # fmt: skip
    if not specs:
        raise ValueError("情境裡沒有射束")
    names = [str(s.get("name") or f"B{i + 1}") for i, s in enumerate(specs)]
    # ── spot 擺放 ────────────────────────────────────────────────────────────
    t1 = time.time()
    progress("preparing", 5.0, "spot placement")
    geoms = [_geometry(s, d0, vsad) for s in specs]  # type: ignore[arg-type]
    fans = [_fan_for(g, target_lps, spr_ct, rho_ct, inp.ct_grid, pad=FAN_PAD_MM + setup) for g in geoms]
    placed = [spots.place(model, machine, kernels, g, f, target_lps,
                          spacing_mm=float(opts["spot_spacing_mm"]), layer_factor=float(opts["layer_factor"]),
                          lateral_margin_mm=float(opts["spot_margin_mm"]) + setup,
                          distal_margin_mm=float(opts["distal_margin_mm"]),
                          proximal_margin_mm=float(opts["proximal_margin_mm"]), range_pct=rng_pct)
              for g, f in zip(geoms, fans, strict=True)]  # fmt: skip
    for nm, pb in zip(names, placed, strict=True):
        notes += [f"{nm}: {n}" for n in pb.notes]
    n_spots = sum(pb.n_spots for pb in placed)
    if n_spots == 0:
        raise ValueError("沒有放到任何 spot")
    timings["spot_placement"] = round(time.time() - t1, 2)
    # ── 劑量影響矩陣 ──────────────────────────────────────────────────────────
    t1 = time.time()
    scale = pencil.gy_per_proton_scale(fractions, plan_dose.RBE)
    progress("optimizing", 8.0, "dose matrix")
    A = _matrix([pencil.beam_dij(model, kernels, pb.geom, pb.layers, f, voi_lps, gy_scale=scale)
                 for pb, f in zip(placed, fans, strict=True)], len(pp.voi))  # fmt: skip
    cols: list[slice] = []
    layer_cols: list[list[slice]] = []
    a = 0
    for pb in placed:
        cols.append(slice(a, a + pb.n_spots))
        layer_cols.append([])
        for lay in pb.layers:
            layer_cols[-1].append(slice(a, a + lay.xy.shape[0]))
            a += lay.xy.shape[0]
    timings["dose_matrix"] = round(time.time() - t1, 2)
    rob: rb.Robust | None = None
    scen_list = rb.scenario_set(float(opts.get("setup_mm") or 0.0), float(opts.get("range_pct") or 0.0),
                                combined=opts.get("scenario_set") == "combined")  # fmt: skip
    t1 = time.time()
    robust_rows: np.ndarray | None = None
    scen_mats: list[rb.Scenario] = []
    roles = {s["structure_id"]: s.get("role") for s in inp.structures}
    if scen_list and any(roles.get(sid) != "body" for sid in pp.rows):
        roles = {s["structure_id"]: s.get("role") for s in inp.structures}
        sids = [sid for sid in pp.rows if roles.get(sid) != "body"]
        robust_rows = np.unique(np.concatenate([cp.asnumpy(pp.rows[sid]) for sid in sids])) if sids else np.zeros(0)
        robust_rows = robust_rows.astype(np.int32)
        pts = voi_lps[robust_rows]
        for k, (key, shift, r) in enumerate(scen_list):
            progress("optimizing", 8.0 + 12.0 * k / len(scen_list), f"scenario {key}")
            sh = np.asarray(shift, dtype=np.float64) if shift is not None else None
            parts = []
            for pb, f in zip(placed, fans, strict=True):
                fs = _fan_for(pb.geom, target_lps, spr_ct, rho_ct, inp.ct_grid, pad=FAN_PAD_MM + setup,
                              shift=sh) if sh is not None else f  # fmt: skip
                parts.append(pencil.beam_dij(model, kernels, pb.geom, pb.layers, fs, pts, gy_scale=scale, shift=sh,
                                             range_scale=1.0 + r / 100.0))  # fmt: skip
            scen_mats.append(rb.Scenario(key, shift, r, _matrix(parts, len(robust_rows))))
        timings["scenario_matrices"] = round(time.time() - t1, 2)
    if robust_on and scen_mats:
        mode = str(opts.get("robust_mode") or "vwwc")
        rob = rb.Robust(rows=cp.asarray(robust_rows), scenarios=scen_mats, mode=mode if mode in rb.MODES else "vwwc")
    mc_hist = int(opts.get("mc_histories") or DEFAULT_OPTIONS["mc_histories"])
    mc_goal = float(opts.get("mc_uncertainty_pct") if opts.get("mc_uncertainty_pct") is not None
                    else DEFAULT_OPTIONS["mc_uncertainty_pct"]) / 100.0  # fmt: skip
    mc_max = max(mc_hist, int(opts.get("mc_max_histories") or DEFAULT_OPTIONS["mc_max_histories"]))
    rounds = int(opts.get("correction_rounds") if opts.get("correction_rounds") is not None else 1)
    rx_doses = [float(p["dose_gy"]) for p in rx]
    voxel_cc = float(np.prod(grid.spacing)) / 1000.0
    ni, nj, nk = grid.size
    sigma_vox = tuple(CORRECTION_SMOOTH_MM / float(grid.spacing[a]) for a in (2, 1, 0))

    def candidate(cid: str, label: str, robust: rb.Robust | None, base_pct: float, span: float) -> dict[str, Any]:
        tc = time.time()
        pp_c = pp if cid == "c1" else build_problem()
        P = fmo.Problem(A=A, terms=pp_c.terms, goals=goals, rows=pp_c.rows, voxel_cc=voxel_cc, samplers=pp_c.samplers,
                        robust=robust, upper=np.full(n_spots, machine.max_spot_mu))  # fmt: skip
        x = fmo.initial_x(P, pp_c.rx_gy or 1.0, pp_c.target_rows)
        res = fmo.solve_prioritized(P, x, progress=lambda f: progress("optimizing", base_pct + 0.3 * span * f, label))
        x = res.x
        layer_doc = None
        if opts.get("layer_reduction"):
            x, layer_doc = reduce_layers(P, x, layer_cols)
        x, mu_doc = enforce_min_mu(P, x, machine.min_spot_mu, machine.max_spot_mu)
        history = list(res.history)
        mc_vs_pb: dict[str, Any] = {}
        d_mc: np.ndarray | None = None
        res_mc: Any = None
        tgt_rows = cp.asnumpy(pp_c.target_rows) if pp_c.target_rows is not None else np.zeros(0, int)
        mc_runs: list[dict[str, Any]] = []
        for k in range(rounds + 1):
            dl = make_delivery(placed, x, fractions=fractions, machine=machine, model=model, names=names,
                               label="RTG-IMPT", rx=rx_doses)  # fmt: skip
            progress("deliverable", base_pct + span * (0.35 + 0.6 * k / (rounds + 1)), f"{label}: Monte Carlo")
            n_k = mc_hist
            if k == rounds and mc_goal > 0 and mc_runs:  # 最後一次：照前一次量到的不確定度換算
                n_k = final_histories(mc_runs[-1]["histories"], mc_runs[-1]["uncertainty"], mc_goal, mc_hist, mc_max)
            for attempt in range(2):
                mc_in = dataclasses.replace(calc, options={"ion_delivery": dl.to_wire(), "histories": n_k,
                                                           "seed": 11 + k + 50 * attempt})  # fmt: skip
                res_mc = plan_dose.run(mc_in, out, lambda *_a: None)
                u_k = target_uncertainty(res_mc.dose_gy, res_mc.uncertainty, pp_c.voi, tgt_rows)
                mc_runs.append({"histories": n_k, "uncertainty": u_k, "final": k == rounds,
                                "seconds": res_mc.info.get("seconds")})  # fmt: skip
                n_more = final_histories(n_k, u_k, mc_goal, mc_hist, mc_max) if mc_goal > 0 else n_k
                if (k < rounds or u_k is None or u_k <= mc_goal * MC_RERUN_TOLERANCE or n_more <= n_k
                        or attempt == 1):  # fmt: skip
                    break
                progress("deliverable", base_pct + span * 0.95, f"{label}: Monte Carlo ({n_more / 1e6:.0f}M)")
                n_k = n_more
            d_mc = np.nan_to_num(res_mc.dose_gy)
            d_voi = d_mc.ravel()[pp_c.voi]
            groups = []
            xg = cp.asarray(x, dtype=cp.float32)
            for bi, sl in enumerate(cols):
                per = res_mc.per_beam_gy.get(bi + 1)
                part = np.nan_to_num(per).ravel()[pp_c.voi] if per is not None else np.zeros(len(pp_c.voi))
                xm = cp.zeros_like(xg)
                xm[sl] = xg[sl]
                pb_b = A @ xm
                # 修正項（MC − 鉛筆束）平滑掉統計起伏
                diff = smooth_voi(cp.asarray(part, dtype=cp.float32) - pb_b, pp_c.voi, (nk, nj, ni), sigma_vox)
                groups.append((sl, pb_b + diff))
            pb_voi = cp.asnumpy(fmo.dose_of(dataclasses.replace(P, correction=None), cp.asarray(x, dtype=cp.float32)))
            tgt = cp.asnumpy(pp_c.target_rows) if pp_c.target_rows is not None else np.zeros(0, int)
            hi_t = tgt[d_voi[tgt] > 0.5 * max(float(d_voi[tgt].max()) if len(tgt) else 0.0, 1e-9)] if len(tgt) else tgt
            if len(hi_t):
                ratio = d_voi[hi_t] / np.maximum(pb_voi[hi_t], 1e-9)
                mc_vs_pb = {"median": round(float(np.median(ratio)), 4), "p5": round(float(np.percentile(ratio, 5)), 4),
                            "p95": round(float(np.percentile(ratio, 95)), 4)}  # fmt: skip
            fmo.correct(P, x, cp.asarray(d_voi, dtype=cp.float32), groups)
            if k == rounds:
                break
            res = fmo.solve(P, x, max_outer=4, progress=lambda f, k=k: progress(
                "deliverable", base_pct + span * (0.35 + 0.6 * (k + f) / (rounds + 1)), label))
            history += res.history
            x, mu2 = enforce_min_mu(P, res.x, machine.min_spot_mu, machine.max_spot_mu)
            mu_doc = {**mu2, "dropped": mu_doc["dropped"] + mu2["dropped"], "raised": mu_doc["raised"] + mu2["raised"]}
        assert d_mc is not None and res_mc is not None
        # 標稱：Monte Carlo；誤差情境：鉛筆束的情境劑量 ＋（MC − 鉛筆束）的修正（在最後的權重上剛好是 MC）
        P_nom = dataclasses.replace(P, robust=None)
        d_voi = np.asarray(res_mc.dose_gy, dtype=np.float64).ravel()[pp_c.voi]  # 評估：空氣留 NaN（不算，不是 0）
        evaluation = [r for r in fmo.evaluate(P_nom, d_voi) if not fmo.is_lock(r["goal_id"])]
        if res_mc.uncertainty is not None:  # 沒達成、但差距在統計不確定度內的條件
            u_voi = np.asarray(res_mc.uncertainty, dtype=np.float64).ravel()[pp_c.voi]
            sig: dict[str, float | None] = {}
            for g in goals:
                r = next((e for e in evaluation if e["goal_id"] == g.goal_id), None)
                if g.structure_id in P_nom.rows and r is not None:
                    sig[g.goal_id] = gl.noise_sigma(g, r["value"], fmo.sample(P_nom, g.structure_id, d_voi),
                                                    fmo.sample(P_nom, g.structure_id, u_voi))  # fmt: skip
            gl.annotate_noise(evaluation, goals, sig)
        st = {r["goal_id"]: r for r in evaluation}
        violated = [{"goal_id": g.goal_id, "label": g.label(), "value": st[g.goal_id]["value"],
                     "margin": st[g.goal_id]["margin"], "sigma_gy": st[g.goal_id].get("sigma_gy"),
                     "noise_limited": bool(st[g.goal_id].get("noise_limited"))}
                    for g in goals
                    if g.role == "constraint" and st.get(g.goal_id, {}).get("status") == "fail"]  # fmt: skip
        robustness = None
        if scen_mats:
            ev_rob = rb.Robust(rows=cp.asarray(robust_rows), scenarios=scen_mats, mode="minimax")
            reports = ev_rob.scenario_reports(P_nom, cp.asarray(x, dtype=cp.float32))
            robustness = robustness_doc(goals, evaluation, reports[1:], scen_list,
                                        float(opts.get("setup_mm") or 0.0), float(opts.get("range_pct") or 0.0),
                                        robust.mode if robust else None)  # fmt: skip
        dl = make_delivery(placed, x, fractions=fractions, machine=machine, model=model, names=names,
                           label="RTG-IMPT", rx=rx_doses)  # fmt: skip
        checks = plan_check.run_checks(dl, machine, False)
        air = unreported(inp, np.isnan(res_mc.dose_gy), rho)
        cdir = out / cid
        cdir.mkdir(parents=True, exist_ok=True)
        np.save(cdir / "dose.npy", np.where(air, np.nan, d_mc).astype(np.float32))
        np.save(cdir / "dose_air.npy", np.where(air, d_mc, np.nan).astype(np.float32))
        if res_mc.letd_kev_um is not None:
            np.save(cdir / "letd.npy", np.asarray(res_mc.letd_kev_um, dtype=np.float32))
        (cdir / "ion_delivery.json").write_text(json.dumps(dl.to_wire()), encoding="utf-8")
        mus = [m for b in dl.beams for lay in b.layers for m in lay.meterset]
        return {
            "candidate_id": cid, "kind": "impt", "deliverable": True, "anchor_id": None, "label": label,
            "engine": ENGINE, "feasible": not violated, "evaluation": evaluation,
            "noise_limited_only": bool(violated) and all(v["noise_limited"] for v in violated),
            "summary": gl.summary(evaluation, goals), "violated": violated, "conflicts": [], "overlaps": [],
            "checks": [], "normalization": None, "history": history,
            "total_mu": round(sum(b.beam_meterset for b in dl.beams), 2),
            "timings": {"total": round(time.time() - tc, 2)},
            "beams": [{"name": b.name, "gantry_deg": b.gantry_deg, "mu": round(b.beam_meterset, 2),
                       "segments": len(b.layers)} for b in dl.beams],
            **({"robustness": robustness} if robustness else {}),
            "impt": {
                "robust": robust is not None, "mode": robust.mode if robust else None,
                "mc_vs_pencil": mc_vs_pb, "mc_histories": mc_runs[-1]["histories"],
                "mc_final": {
                    "histories": mc_runs[-1]["histories"],
                    "uncertainty_pct": round(100 * mc_runs[-1]["uncertainty"], 3)
                    if mc_runs[-1]["uncertainty"] is not None else None,
                    "goal_pct": round(100 * mc_goal, 3), "max_histories": mc_max, "correction_histories": mc_hist,
                    "capped": mc_runs[-1]["histories"] >= mc_max and mc_runs[-1]["uncertainty"] is not None
                    and mc_runs[-1]["uncertainty"] > mc_goal * MC_RERUN_TOLERANCE,
                    "runs": [{"histories": r["histories"], "final": r["final"], "seconds": r["seconds"],
                              "uncertainty_pct": round(100 * r["uncertainty"], 3) if r["uncertainty"] is not None
                              else None} for r in mc_runs],
                },
                "min_mu": mu_doc, "layer_reduction": layer_doc,
                "spot_mu": [round(min(mus), 4), round(max(mus), 4)] if mus else [0.0, 0.0],
                "beams": [{"name": b.name, "gantry_deg": b.gantry_deg, "couch_deg": b.couch_deg,
                           "layers": len(b.layers), "spots": b.spot_count, "mu": round(b.beam_meterset, 2),
                           "energy_mev": [min(lay.nominal_mev for lay in b.layers),
                                          max(lay.nominal_mev for lay in b.layers)],
                           "range_shifter": (b.layers[0].range_shifter or {}).get("id") or "",
                           "time_s": round(plan_check.delivery_time_s(b, machine), 1)} for b in dl.beams],
                "plan_check": {"summary": plan_check._summary(checks),
                               "fails": [c["detail"] for c in checks if c["status"] == "fail"]},
                "letd": res_mc.letd_kev_um is not None,
            },
            "dose_max_gy": float(np.nanmax(np.where(air, np.nan, d_mc))) if (~air).any() else 0.0,
        }  # fmt: skip

    candidates = []
    plans = [("c1", "穩健" if rob else "標稱", rob)]
    if rob is not None and opts.get("compare_nominal", True):
        plans.append(("c2", "標稱", None))
    span = 90.0 / len(plans)
    for i, (cid, label, robust) in enumerate(plans):
        candidates.append(candidate(cid, label, robust, 10.0 + span * i, span))
        timings[f"{cid}_total"] = candidates[-1]["timings"]["total"]
    doc = {
        "engine": ENGINE,
        "engine_version": plan_dose.ENGINE_VERSION,
        "experimental": EXPERIMENTAL_LABEL,
        "stage": "deliverable",
        "calc_grid": grid.to_wire(),
        "fractions": fractions,
        "axes": [],
        "anchors": [],
        **({"auto_angles": auto_doc} if auto_doc else {}),
        "spots": {"beams": [{"name": nm, **pb.info} for nm, pb in zip(names, placed, strict=True)], "total": n_spots,
                  "scenarios": [k for k, _s, _r in scen_list], "robust_rows": int(len(robust_rows))
                  if robust_rows is not None else 0, "nnz": int(A.nnz)},  # fmt: skip
        "candidates": candidates,
        "notes": [*pp.notes, *notes],
        "timings": {**timings, "total": round(time.time() - t0, 2)},
    }
    write_result(out, doc)
    progress("done", 100.0, "")
    return doc


def robustness_doc(goals: list[gl.Goal], nominal: list[dict[str, Any]], reports: list[list[dict[str, Any]]],
                   scen: list[tuple[str, Any, float]], setup_mm: float, range_pct: float,
                   mode: str | None) -> dict[str, Any]:  # fmt: skip
    """誤差情境的評估：每條條件的標稱（MC）、最差的值與情境、情境通過率；每個情境沒達成的條件。"""
    nom = {r["goal_id"]: r for r in nominal}
    by_goal = {g.goal_id: g for g in goals}
    worst: dict[str, dict[str, Any]] = {}
    passed: dict[str, int] = {}
    scenarios = []
    all_ok = 0
    for (key, shift, r), rep in zip(scen, reports, strict=True):
        fails = []
        for e in rep:
            gid = e["goal_id"]
            if gid not in by_goal:
                continue
            if e["status"] != "fail":
                passed[gid] = passed.get(gid, 0) + 1
            else:
                fails.append(gid)
            w = worst.get(gid)
            if e["margin"] is not None and (w is None or w["margin"] is None or e["margin"] < w["margin"]):
                worst[gid] = {**e, "key": key, "shift_mm": list(shift) if shift else None, "range_pct": r}
        if not any(by_goal[g].role == "constraint" for g in fails):
            all_ok += 1
        scenarios.append({"key": key, "shift_mm": list(shift) if shift else None, "range_pct": r, "fail": fails})
    out = []
    for gid in by_goal:
        n, w = nom.get(gid), worst.get(gid)
        if n is None:
            continue
        out.append({"goal_id": gid, "nominal": n["value"], "worst": w["value"] if w else None,
                    "worst_status": w["status"] if w else "unknown", "worst_margin": w["margin"] if w else None,
                    "shift_mm": w["shift_mm"] if w else None, "range_pct": w["range_pct"] if w else 0.0,
                    "scenario": w["key"] if w else None,
                    "pass_rate": round(passed.get(gid, 0) / max(len(reports), 1), 3)})  # fmt: skip
    return {"shift_mm": setup_mm, "range_pct": range_pct, "mode": mode, "n_scenarios": len(reports),
            "pass_rate": round(all_ok / max(len(reports), 1), 3), "scenarios": scenarios, "goals": out}
