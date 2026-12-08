"""電子的正向計畫：target → 射束方向、能量、cutout、施源器、SSD → GPU Monte Carlo → 照處方等劑量線換算 MU。

每個射束：

* **方向**：照情境的機架、准直器、床角；`auto_gantry` 時機架每 5° 試一次，挑 target 最深處（95 百分位的水等效深度）
  最淺的方向（射束盡量垂直皮膚、射程最短）。
* **等中心與 SSD**：中心軸穿過 target 的重心；沿中心軸找皮膚（密度 > 0.4），等中心放在皮膚往射源方向
  SSD − SAD 的地方（SSD 100 ＝ 等中心在皮膚上）。
* **能量**：沒指定就挑 R90（示範模型在水中 10 × 10 的值）涵蓋 target 最深處（95 百分位的水等效深度，從射源沿射線
  積密度）的最低能量；都不夠 → 最高能量並備註。
* **cutout**：target 投影到等中心平面（1 mm 格）＋ 邊距，取以重心為中心的星形輪廓（72 個方向）—— 凹的地方會被填平。
* **施源器**：裝得下 cutout（每邊留 5 mm）的最小方形施源器。
* **MU**：每個射束先算 100 MU，各自的最大劑量正規化成一樣後相加；整體乘一個比例讓最大劑量 ＝ 每次處方 ÷ 處方等劑量線
  （預設 90 %：處方到 90 % 等劑量線）。最大劑量取 3 × 3 × 3 平均後身體裡的最大值（避開單一體素的雜訊）。

bolus：病例裡畫好、有密度覆寫的 BOLUS 結構會跟著 CT 一起算（密度覆寫在準備時套用）；這裡不自動加，只在 target
離皮膚太近時備註。
"""

from __future__ import annotations

import json
import math
import time
from pathlib import Path
from typing import Any

import numpy as np
from scipy.ndimage import binary_closing, binary_fill_holes, distance_transform_edt, map_coordinates, uniform_filter

from .. import electron_plan as ep
from ..ct_calibration import convert
from ..delivery import Beam, ControlPoint, Delivery, bld_to_lps
from . import EXPERIMENTAL_LABEL, fmo
from . import goals as gl
from . import problem as pr
from .package import PlanInput, unreported, write_result

APPLICATORS_MM = (60.0, 100.0, 140.0, 200.0, 250.0)
"""方形施源器（等中心平面的邊長；Elekta Versa HD 的 6、10、14、20、25 cm —— 示範模型的機型）。"""
APPLICATOR_CLEARANCE_MM = 5.0
DEFAULT_MARGIN_MM = 10.0
DEFAULT_ISODOSE = 0.9
DEFAULT_SSD_MM = 1000.0
DEFAULT_HISTORIES = 40_000_000
AUTO_GANTRY_STEP_DEG = 5.0
STAR_DIRECTIONS = 72
DEPTH_PERCENTILE = 95.0
DEPTH_SAMPLES = 5000
SHALLOW_TARGET_MM = 5.0
"""target 最淺的地方離皮膚（水等效）比這個近 → 備註表面劑量與 bolus。"""


def model_energies(model: dict[str, Any]) -> list[tuple[float, float, float]]:
    """示範模型每個能量在水中（10 × 10、SSD 100）的 (MeV, R90 mm, Rp mm)，由低到高。"""
    out = []
    for key in model["params"]:
        m = ep.electron_model(model, float(key))
        fit = (m.fit or {}).get("fit") or {}
        r90 = float(fit.get("d90_mm", {}).get("model", m.nominal_mev * 3.0))
        rp = float(fit.get("rp_mm", {}).get("model", m.nominal_mev * 5.0))
        out.append((m.nominal_mev, r90, rp))
    return sorted(out)


def choose_energy(depth_mm: float, energies: list[tuple[float, float, float]]) -> tuple[float, bool]:
    """R90 ≥ 深度的最低能量；都不夠 → (最高能量, False)。"""
    for e, r90, _rp in energies:
        if r90 >= depth_mm:
            return e, True
    return energies[-1][0], False


def choose_applicator(polygon: np.ndarray) -> float | None:
    need = float(np.abs(polygon).max()) + APPLICATOR_CLEARANCE_MM
    return next((s for s in APPLICATORS_MM if s / 2 >= need), None)


def _sample(values: np.ndarray, grid: Any, p: np.ndarray, cval: float = 0.0) -> np.ndarray:
    w2i = grid.world_to_index_matrix
    idx = p.reshape(-1, 3) @ w2i[:3, :3].T + w2i[:3, 3]
    v = map_coordinates(values, [idx[:, 2], idx[:, 1], idx[:, 0]], order=1, mode="constant", cval=cval,
                        prefilter=False)  # fmt: skip
    return v.reshape(p.shape[:-1])


def beam_direction(gantry: float, collimator: float, couch: float, position: str) -> np.ndarray:
    """射源 → 等中心的單位向量（LPS）。"""
    return -bld_to_lps(gantry, collimator, couch, position)[:, 2]


def radiological_depth(points: np.ndarray, source: np.ndarray, rho: np.ndarray, grid: Any,
                       start_mm: float, steps: int = 200) -> np.ndarray:  # fmt: skip
    """從距射源 `start_mm`（cutout 下面）沿射線到每個點的水等效深度（∫ρ ds，mm）。"""
    d = points - source
    length = np.linalg.norm(d, axis=1)
    u = d / length[:, None]
    t = start_mm + (length - start_mm)[:, None] * (np.arange(steps) + 0.5)[None, :] / steps
    p = source[None, None, :] + u[:, None, :] * t[:, :, None]
    dens = _sample(rho, grid, p)
    return dens.sum(axis=1) * (length - start_mm) / steps


def skin_entry(center: np.ndarray, direction: np.ndarray, rho: np.ndarray, grid: Any,
               reach_mm: float = 600.0) -> np.ndarray | None:  # fmt: skip
    """從射源那一側沿中心軸往 `center` 走，第一個病人（密度 > 0.4）的點。"""
    t = np.arange(0.0, reach_mm, 0.5)
    p = center[None, :] - direction[None, :] * (reach_mm - t)[:, None]
    hit = np.flatnonzero(_sample(rho, grid, p) > ep.PATIENT_DENSITY)
    return p[hit[0]] if len(hit) else None


def project(points: np.ndarray, iso: np.ndarray, rot: np.ndarray, sad: float) -> np.ndarray:
    """LPS 的點 → 等中心平面的 BLD (x, y)（從射源發散投影）。"""
    q = (points - iso) @ rot
    scale = sad / (sad - q[:, 2])
    return q[:, :2] * scale[:, None]


def cutout_polygon(xy: np.ndarray, margin_mm: float, voxel_mm: float) -> np.ndarray:
    """等中心平面上 target 的投影 ＋ 邊距 → 星形輪廓（`STAR_DIRECTIONS` 個點，逆時針）。"""
    pad = margin_mm + voxel_mm + 5.0
    lo = xy.min(axis=0) - pad
    hi = xy.max(axis=0) + pad
    n = np.ceil(hi - lo).astype(int) + 1
    mask = np.zeros((n[1], n[0]), dtype=bool)
    ij = np.rint(xy - lo).astype(int)
    mask[ij[:, 1], ij[:, 0]] = True
    r = max(1, int(math.ceil(voxel_mm)))
    yy, xx = np.mgrid[-r : r + 1, -r : r + 1]
    mask = binary_fill_holes(binary_closing(mask, structure=(xx**2 + yy**2) <= r * r, iterations=1))
    if margin_mm > 0:
        mask = distance_transform_edt(~mask) <= margin_mm
    jj, ii = np.nonzero(mask)
    cx, cy = ii.mean(), jj.mean()
    rmax = float(np.hypot(*n))
    pts = []
    for k in range(STAR_DIRECTIONS):
        a = 2 * math.pi * k / STAR_DIRECTIONS
        rs = np.arange(0.0, rmax, 0.5)
        x = np.rint(cx + rs * math.cos(a)).astype(int)
        y = np.rint(cy + rs * math.sin(a)).astype(int)
        ok = (x >= 0) & (x < n[0]) & (y >= 0) & (y < n[1])
        inside = np.zeros(len(rs), dtype=bool)
        inside[ok] = mask[y[ok], x[ok]]
        last = float(rs[np.flatnonzero(inside)[-1]]) if inside.any() else 0.0
        pts.append((cx + (last + 0.5) * math.cos(a), cy + (last + 0.5) * math.sin(a)))
    return np.asarray(pts) + lo


def run(inp: PlanInput, out_dir: str | Path, progress: Any) -> dict[str, Any]:
    from ..engines import topas
    from ..package import CalcInput
    from .run import _save, goals_of

    t0 = time.time()
    out = Path(out_dir)
    opts = dict(inp.scenario.get("options") or {})
    model = inp.beam_model
    grid = inp.calc_grid
    progress("preparing", 0.0, "patient")
    conv = convert(inp.calibration, inp.ct_hu)
    rho_ct = conv.density.astype(np.float32)
    calc = CalcInput(engine="gpu", delivery=Delivery([], 1), ct_hu=inp.ct_hu, ct_grid=inp.ct_grid, dose_grid=grid,
                     calibration=inp.calibration, beam_model=model, material_override=inp.material_override,
                     override_density=inp.override_density)  # fmt: skip
    _codes, rho, mat, _info = topas.patient_on_grid(calc)
    goals = goals_of(inp.goalset)
    rx = [p for p in inp.goalset.get("prescription") or [] if p.get("dose_gy")]
    fractions = int(inp.goalset.get("fractions") or 1)
    body_id = next((s["structure_id"] for s in inp.structures if s.get("role") == "body"), None)
    targets = np.zeros(rho.shape, dtype=bool)
    for p in rx:
        if p["structure_id"] in inp.masks:
            targets |= inp.masks[p["structure_id"]]
    if not targets.any():
        raise ValueError("沒有 target（處方的結構不在計算網格裡）")
    kk, jj, ii = np.nonzero(targets)
    pts = grid.index_to_world(np.stack([ii, jj, kk], axis=1).astype(np.float64))
    rng = np.random.default_rng(1)
    sub = pts[rng.choice(len(pts), min(len(pts), DEPTH_SAMPLES), replace=False)]
    center = pts.mean(axis=0)
    energies = model_energies(model)
    geo = ep.electron_model(model, energies[0][0]).geometry
    margin = float(opts.get("cutout_margin_mm", DEFAULT_MARGIN_MM))
    level = float(opts.get("rx_isodose", DEFAULT_ISODOSE))
    start = geo.cutout_plane_mm
    notes: list[str] = []
    beams: list[Beam] = []
    details: list[dict[str, Any]] = []
    for i, spec in enumerate(inp.scenario.get("beams") or []):
        position = str(spec.get("patient_position") or "HFS")
        sad = float(spec.get("sad_mm") or 1000.0)
        coll, couch = float(spec.get("collimator_deg") or 0.0), float(spec.get("couch_deg") or 0.0)
        gantry = float(spec.get("gantry_deg") or 0.0)
        if opts.get("auto_gantry"):
            progress("preparing", 2.0, "beam direction")
            best = None
            for g in np.arange(0.0, 360.0, AUTO_GANTRY_STEP_DEG):
                d = beam_direction(float(g), coll, couch, position)
                depth = radiological_depth(sub[:1000], center - d * sad, rho_ct, inp.ct_grid, start, steps=100)
                score = float(np.percentile(depth, DEPTH_PERCENTILE))
                if best is None or score < best[0] - 1e-6:
                    best = (score, float(g))
            assert best is not None
            gantry = best[1]
        d = beam_direction(gantry, coll, couch, position)
        entry = skin_entry(center, d, rho_ct, inp.ct_grid)
        if entry is None:
            raise ValueError(f"{spec.get('name')}：中心軸上找不到皮膚")
        ssd = float(spec.get("ssd_mm") or DEFAULT_SSD_MM)
        iso = entry - d * (ssd - sad)
        rot = bld_to_lps(gantry, coll, couch, position)
        source = iso - d * sad
        depth = radiological_depth(sub, source, rho_ct, inp.ct_grid, start)
        deep = float(np.percentile(depth, DEPTH_PERCENTILE))
        shallow = float(np.percentile(depth, 100.0 - DEPTH_PERCENTILE))
        energy = float(spec.get("energy_mev") or 0.0)
        covered = True
        if energy <= 0:
            energy, covered = choose_energy(deep, energies)
        r90 = next(r for e, r, _ in energies if abs(e - energy) < 1e-6)
        if not covered or r90 < deep:
            notes.append(f"{spec.get('name')}：target 最深處（水等效 {deep:.0f} mm）超過 {energy:g} MeV 的 R90"
                         f"（{r90:.0f} mm）：深處的覆蓋不夠")  # fmt: skip
        poly = cutout_polygon(project(pts, iso, rot, sad), margin, float(min(grid.spacing)))
        app = choose_applicator(poly)
        if app is None:
            raise ValueError(f"{spec.get('name')}：cutout 比最大的施源器（{APPLICATORS_MM[-1] / 10:g} cm）還大")
        if shallow < SHALLOW_TARGET_MM:
            ds = float(((ep.electron_model(model, energy).fit or {}).get("fit") or {}).get("ds_percent", {})
                       .get("model", 0.0))  # fmt: skip
            notes.append(f"{spec.get('name')}：target 離皮膚不到 {SHALLOW_TARGET_MM:g} mm，{energy:g} MeV 的表面劑量約 "
                         f"{ds:.0f}%：要提高的話畫 BOLUS 結構（密度覆寫 1.0）再算")  # fmt: skip
        xs, ys = poly[:, 0], poly[:, 1]
        cps = [ControlPoint(m, gantry, coll, couch, (float(xs.min()), float(xs.max())),
                            (float(ys.min()), float(ys.max()))) for m in (0.0, 100.0)]  # fmt: skip
        size = int(round(app / 10))
        beams.append(Beam(
            number=i + 1, name=str(spec.get("name") or f"E{i + 1}")[:16], energy_mv=energy, fluence_mode="STANDARD",
            sad_mm=sad, isocenter_lps=tuple(float(v) for v in iso), patient_position=position,  # type: ignore[arg-type]
            mu=100.0, control_points=cps, radiation_type="ELECTRON",
            applicator={"id": f"{size}x{size}", "type": "ELECTRON_SQUARE", "shape": "rectangle",
                        "opening_mm": [app, app], "opening_from": "plan", "defines_aperture": False},
            aperture_mm=[[round(float(x), 2), round(float(y), 2)] for x, y in poly], ssd_mm=ssd,
            cutout={"material_id": "CERROBEND", "thickness_mm": geo.plate_mm,
                    "tray_mm": geo.cutout_plane_mm - geo.plate_mm, "mounting": "PATIENT_SIDE", "divergent": True},
        ))  # fmt: skip
        details.append({"name": beams[-1].name, "gantry_deg": gantry, "auto_gantry": bool(opts.get("auto_gantry")),
                        "energy_mev": energy, "energy_auto": not spec.get("energy_mev"),
                        "target_depth_mm": round(deep, 1), "target_shallow_mm": round(shallow, 1),
                        "r90_mm": {f"{e:g}": round(r, 1) for e, r, _ in energies}, "applicator": f"{size}x{size}",
                        "cutout_area_cm2": round(_area(poly) / 100.0, 1), "margin_mm": margin, "ssd_mm": ssd,
                        "isocenter_lps": [round(float(v), 1) for v in iso]})  # fmt: skip
    if not beams:
        raise ValueError("情境裡沒有射束")
    progress("calculating", 5.0, "Monte Carlo")
    calc = CalcInput(engine="gpu", delivery=Delivery(beams, 1), ct_hu=inp.ct_hu, ct_grid=inp.ct_grid, dose_grid=grid,
                     calibration=inp.calibration, beam_model=model, material_override=inp.material_override,
                     override_density=inp.override_density,
                     options={"histories": int(opts.get("mc_histories") or DEFAULT_HISTORIES)})  # fmt: skip
    res = ep.run(calc, out, lambda ph, pct, msg: progress("calculating", 5.0 + 0.85 * pct, msg))
    body = inp.masks[body_id] if body_id and body_id in inp.masks else rho > 0.2
    per = {n: np.nan_to_num(v) for n, v in res.per_beam_gy.items()}

    def peak(dose: np.ndarray) -> float:
        return float((uniform_filter(dose, 3) * body).max())

    w = {n: 1.0 / max(peak(v), 1e-12) for n, v in per.items()}
    unit = sum(w[n] * per[n] for n in per)
    rx_gy = max(float(p["dose_gy"]) for p in rx)
    k = (rx_gy / fractions / level) / max(peak(unit), 1e-12)
    for b in beams:
        b.mu = round(100.0 * w[b.number] * k, 1)
        b.control_points = [ControlPoint(m, *[getattr(b.control_points[0], f) for f in
                                              ("gantry_deg", "collimator_deg", "couch_deg", "jaw_x", "jaw_y")])
                            for m in (0.0, b.mu)]  # fmt: skip
    air = unreported(inp, np.isnan(res.dose_gy), rho)
    dose = np.where(air, np.nan, unit * k * fractions)
    for dt in details:
        dt["mu"] = next(b.mu for b in beams if b.name == dt["name"])
    delivery = Delivery(beams, fractions, plan_label="RTG-ELECTRON")
    pp = pr.build(goals, inp.masks, rx, spacing=tuple(grid.spacing), rho=rho, body_id=body_id, nto={"enabled": False},
                  subs=inp.subs)  # fmt: skip
    P0 = fmo.Problem(A=None, terms=pp.terms, goals=goals, rows=pp.rows, voxel_cc=float(np.prod(grid.spacing)) / 1000.0,
                     samplers=pp.samplers)  # fmt: skip
    evaluation = [r for r in fmo.evaluate(P0, dose.ravel()[pp.voi]) if not fmo.is_lock(r["goal_id"])]  # 空氣 NaN 不算
    st = {r["goal_id"]: r for r in evaluation}
    violated = [{"goal_id": g.goal_id, "label": g.label(), "value": st[g.goal_id]["value"],
                 "margin": st[g.goal_id]["margin"]}
                for g in goals if g.role == "constraint" and st.get(g.goal_id, {}).get("status") == "fail"]  # fmt: skip
    cd = _save(out / "c1", unit * k * fractions, air=air)
    (out / "c1" / "delivery.json").write_text(json.dumps(delivery.to_wire()), encoding="utf-8")
    candidate = {
        "candidate_id": "c1", "kind": "electron", "deliverable": True, "anchor_id": None, "label": "電子",
        "engine": "gpu", "feasible": not violated, "evaluation": evaluation, "summary": gl.summary(evaluation, goals),
        "violated": violated, "conflicts": [], "overlaps": [], "checks": [], "normalization": None,
        "total_mu": round(sum(b.mu for b in beams), 1), "timings": {},
        "electron": {"isodose": level, "beams": details, "notes": res.info.get("notes", [])},
        "beams": [{"name": b.name, "gantry_deg": b.control_points[0].gantry_deg, "mu": b.mu, "segments": 1}
                  for b in beams],
        **cd,
    }  # fmt: skip
    doc = {
        "engine": "gpu",
        "engine_version": ep.ENGINE_VERSION,
        "experimental": EXPERIMENTAL_LABEL,
        "stage": "deliverable",
        "calc_grid": grid.to_wire(),
        "fractions": fractions,
        "axes": [],
        "anchors": [],
        "candidates": [candidate],
        "notes": [*pp.notes, *notes, *(inp.meta.get("notes") or [])],
        "timings": {"total": round(time.time() - t0, 2)},
    }
    write_result(out, doc)
    progress("done", 100.0, "")
    return doc


def _area(poly: np.ndarray) -> float:
    x, y = poly[:, 0], poly[:, 1]
    return float(abs(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))) / 2)
