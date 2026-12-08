"""理想通量 → 可以照射的 step-and-shoot 計畫：葉片序列 → DAO（CCCS 修正）→ Monte Carlo 修正 → Monte Carlo 最終劑量。

* `beam_apertures`：每個射束 sweep 分解、jaw ＝ 開口的聯集、關著的葉片停到 jaw 後面。
* `to_delivery`：開口 → `Delivery`（每個開口兩個控制點：同一個形狀、MU 從累積到累積 ＋ w；跟 DICOM 的 step-and-shoot
  一樣，`from_rtplan` 讀得回來）。
* `aperture_dose`：真正的開口（jaw、MLC 穿透、DLG、焦點與機頭散射）用 CCCS 算的劑量。
* `mc_dose`：GPU Monte Carlo（跟劑量計算同一個引擎、同一個射束模型與 MU 校正）。
* `checks`：可照射性 —— 每個開口的最小 MU、開著的葉片最小間隙、葉片在行程內、每個射束的開口數。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy.ndimage import gaussian_filter

from ..delivery import Beam, ControlPoint, Delivery
from . import dao
from . import sequencing as sq
from .beamlets import BeamletSet

MAX_SEGMENTS_PER_BEAM = 30
MC_CORRECTION_BLUR_VOXELS = 1.0
"""Monte Carlo 修正項（MC − CCCS）先模糊一個體素：不讓最佳化追著統計雜訊跑。"""


@dataclass
class Limits:
    min_mu: float = dao.DEFAULT_MIN_MU
    min_gap_mm: float = dao.MIN_GAP_MM
    leaf_limit_mm: float = sq.LEAF_LIMIT_MM
    max_segments: int = MAX_SEGMENTS_PER_BEAM
    levels: int = sq.DEFAULT_LEVELS


def beam_apertures(sets: list[BeamletSet], intensities: list[np.ndarray], limits: Limits) -> list[dao.BeamApertures]:
    out = []
    col = 0
    for bi, (s, inten) in enumerate(zip(sets, intensities, strict=True)):
        bounds = s.beam.rows()
        segs = sq.sweep(inten, s.x_edges, levels=limits.levels)
        jx, jy = sq.jaws(segs, bounds)
        sq.park(segs, jx)
        x0 = np.clip(s.rects[:, 0], jx[0], jx[1])
        x1 = np.clip(s.rects[:, 1], jx[0], jx[1])
        rows_open = np.unique(s.row) if s.n else np.zeros(0, dtype=int)
        lo_y = (bounds[rows_open + 1] > jy[0]) & (bounds[rows_open] < jy[1]) if len(rows_open) else np.zeros(0, bool)
        out.append(
            dao.BeamApertures(
                beam_index=bi, cols=slice(col, col + s.n), rows=s.row.astype(np.int64), x0=x0, x1=x1, segments=segs,
                jaw_x=jx, jaw_y=jy, open_rows=rows_open[lo_y].astype(np.int64),
            )
        )  # fmt: skip
        col += s.n
    return out


def to_delivery(
    aps: list[dao.BeamApertures], sets: list[BeamletSet], model: dict[str, Any], *, fractions: int,
    machine: str = "", plan_label: str = "RTG-SUGGEST",
) -> Delivery:  # fmt: skip
    beams = []
    for n, (ap, s) in enumerate(zip(aps, sets, strict=True), start=1):
        g = s.beam
        segs = [x for x in ap.segments if x.mu > 0]
        if not segs:
            continue
        cps = []
        cum = 0.0
        for seg in segs:
            shape = {"jaw_x": ap.jaw_x, "jaw_y": ap.jaw_y, "mlc_a": [float(v) for v in seg.a],
                     "mlc_b": [float(v) for v in seg.b]}  # fmt: skip
            cps.append(ControlPoint(cum, g.gantry_deg, g.collimator_deg, g.couch_deg, **shape))
            cum += seg.mu
            cps.append(ControlPoint(cum, g.gantry_deg, g.collimator_deg, g.couch_deg, **shape))
        beams.append(
            Beam(
                number=n, name=g.name[:16] or f"B{n}", energy_mv=float(model["energy_mv"]),
                fluence_mode=str(model["fluence_mode"]), sad_mm=g.sad_mm, isocenter_lps=tuple(g.isocenter_lps),
                patient_position=g.patient_position, mu=float(cum), control_points=cps,
                leaf_boundaries_mm=list(g.rows()), machine=machine,
                mlc_devices=list(model.get("mlc_devices") or ["MLCX"]),
            )
        )  # fmt: skip
    return Delivery(beams=beams, fractions=fractions, plan_label=plan_label)


def expand_wedges(delivery: Delivery, model: dict[str, Any]) -> Delivery:
    """動態楔形展開成 jaw 移動的控制點（算劑量前；計畫本身留著楔形，RTPLAN 照寫 `WedgeSequence`）。"""
    if not any(b.wedge for b in delivery.beams):
        return delivery
    from .. import edw

    out, _notes, problems = edw.expand_delivery(delivery, model)
    if problems:
        raise ValueError("；".join(problems))
    return out


def aperture_dose(prep: Any, g: Any, delivery: Delivery) -> Any:
    """真正的開口用 CCCS 算的劑量（GPU 陣列，整個療程 Gy）：照劑量計算引擎的做法（控制點之間每 2° 一小段、弧依扇區
    卷積）—— step-and-shoot 與 VMAT 一樣。"""
    import cupy as cp

    from ..cccs import engine as cccs

    out = g.zeros()
    for beam in expand_wedges(delivery, prep.model).beams:
        raw = cccs.beam_dose(prep, beam, None, None, g.spacing, g.corner, grid=g)  # type: ignore[arg-type]
        out += cp.asarray(raw)
    return out * np.float32(cccs.gy_per_raw(prep, delivery.fractions))


def mc_dose(
    inp: Any, delivery: Delivery, workdir: Any, *, histories: int, with_uncertainty: bool = False,
    batches: int | None = None,
) -> Any:  # fmt: skip
    """GPU Monte Carlo 的劑量（計算網格，整個療程 Gy；空氣是 NaN）；`with_uncertainty` → (劑量, 相對 1σ)。
    `batches`：批數（不要不確定度時少分幾批快很多：每一批的時間由最慢的幾個歷史決定）。"""
    import dataclasses

    from ..gpumc import engine as mc
    from ..package import CalcInput

    # MR-Linac 的磁場：只在 Monte Carlo（修正與最後的劑量）裡，CCCS 的最佳化不含
    field = ((getattr(inp, "scenario", None) or {}).get("options") or {}).get("magnetic_field")
    calc = CalcInput(
        engine="gpu", delivery=expand_wedges(delivery, inp.beam_model), ct_hu=inp.ct_hu, ct_grid=inp.ct_grid,
        dose_grid=inp.calc_grid, calibration=inp.calibration, beam_model=inp.beam_model,
        options={"histories": int(histories), "calc_spacing_mm": None, **({"batches": batches} if batches else {}),
                 **({"magnetic_field": field} if field else {})},
        material_override=getattr(inp, "material_override", None),
        override_density=getattr(inp, "override_density", None),
    )  # fmt: skip
    res = mc.run(dataclasses.replace(calc), workdir, lambda *a: None)
    dose = np.asarray(res.dose_gy, dtype=np.float32)
    return (dose, np.asarray(res.uncertainty, dtype=np.float32)) if with_uncertainty else dose


def mc_correction(d_mc: np.ndarray, d_cccs: np.ndarray) -> np.ndarray:
    """Monte Carlo − CCCS（同一組開口），模糊一個體素；空氣（NaN）當 0。"""
    diff = np.where(np.isfinite(d_mc) & np.isfinite(d_cccs), d_mc - d_cccs, 0.0)
    return gaussian_filter(diff, MC_CORRECTION_BLUR_VOXELS).astype(np.float32)


def checks(aps: list[dao.BeamApertures], limits: Limits) -> list[dict[str, Any]]:
    """可照射性：每一條一個 `{check, ok, detail}`。"""
    out = []
    mus = [s.mu for ap in aps for s in ap.segments]
    out.append({"check": "min_mu", "ok": bool(not mus or min(mus) >= limits.min_mu - 1e-6),
                "detail": round(min(mus), 2) if mus else None})  # fmt: skip
    gaps = []
    for ap in aps:
        for s in ap.segments:
            # 雙層 MLC：看兩層各自開著的葉片（有效開口是交集，可以比最小間隙窄）
            ws = [s.lb - s.la, s.ub - s.ua] if hasattr(s, "la") else [(s.b - s.a)[ap.open_rows]]
            for w in ws:
                if np.any(w > 0.1):
                    gaps.append(float(w[w > 0.1].min()))
    out.append({"check": "min_gap", "ok": bool(not gaps or min(gaps) >= limits.min_gap_mm - 1e-6),
                "detail": round(min(gaps), 2) if gaps else None})  # fmt: skip
    pos = [float(np.abs(np.concatenate([s.la, s.lb, s.ua, s.ub] if hasattr(s, "la") else [s.a, s.b])).max())
           for ap in aps for s in ap.segments]  # fmt: skip
    out.append({"check": "leaf_travel", "ok": bool(not pos or max(pos) <= limits.leaf_limit_mm + 1e-6),
                "detail": round(max(pos), 1) if pos else None})  # fmt: skip
    nseg = [len(ap.segments) for ap in aps]
    out.append({"check": "segments", "ok": bool(not nseg or max(nseg) <= limits.max_segments),
                "detail": max(nseg) if nseg else 0})  # fmt: skip
    return out


SHIFTS = ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))
"""擺位誤差的方向（LPS）：左右、前後、頭腳各兩個方向。"""


def robustness(
    prep: Any, g: Any, delivery: Delivery, d_mc: np.ndarray, d_cccs: np.ndarray, voi: np.ndarray, evaluate: Any,
    shift_mm: float,
) -> dict[str, Any]:  # fmt: skip
    """擺位誤差的模擬：病人移動 v（＝ 等中心反向移動）時的劑量 ≈ MC 劑量 ＋（移動後的 CCCS − 原本的 CCCS）——
    用 Monte Carlo 的劑量當基準、CCCS 只算「差多少」。每個方向評估一次，回每條條件的最差值。
    `evaluate(d_voi)` → 每條條件的結果（同 `fmo.evaluate`）。"""
    import copy

    import cupy as cp

    base = d_mc.ravel()[voi]  # 空氣留 NaN：評估時不算（`take_known`、`metric_value`）
    ref = np.nan_to_num(d_cccs.ravel()[voi])
    nominal = {r["goal_id"]: r for r in evaluate(base)}
    scenarios = []
    worst: dict[str, dict[str, Any]] = {}
    for v in SHIFTS:
        dl = copy.deepcopy(delivery)
        for b in dl.beams:
            b.isocenter_lps = tuple(float(c - shift_mm * s) for c, s in zip(b.isocenter_lps, v, strict=True))
        shifted = cp.asnumpy(aperture_dose(prep, g, dl)).ravel()[voi]
        res = evaluate(base + (np.nan_to_num(shifted) - ref))
        scenarios.append({"shift_mm": [shift_mm * s for s in v],
                          "fail": [r["goal_id"] for r in res if r["status"] == "fail"]})  # fmt: skip
        for r in res:
            w = worst.get(r["goal_id"])
            if r["margin"] is not None and (w is None or w["margin"] is None or r["margin"] < w["margin"]):
                worst[r["goal_id"]] = {**r, "shift_mm": [shift_mm * s for s in v]}
    out = []
    for gid, n in nominal.items():
        w = worst.get(gid)
        out.append({"goal_id": gid, "nominal": n["value"], "worst": w["value"] if w else None,
                    "worst_status": w["status"] if w else "unknown", "worst_margin": w["margin"] if w else None,
                    "shift_mm": w["shift_mm"] if w else None})  # fmt: skip
    return {"shift_mm": shift_mm, "scenarios": scenarios, "goals": out}
