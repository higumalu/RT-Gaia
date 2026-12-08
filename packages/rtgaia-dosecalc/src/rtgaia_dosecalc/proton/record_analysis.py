"""照射記錄對計畫：每個 spot 的位置差與 meterset 差、統計、每層與每個射束的總量、標出超標的 spot。

門檻預設照 Ates 2023（992 位病人、三千多萬個 spot 的 log 都在 ±1 mm、±10 % 內）：位置 1 mm、meterset 10 %，可以改。

* **以計畫的 spot 為單位**：同一個計畫 spot 在記錄裡出現好幾次（paintings、中斷後接著照）→ meterset 加總、
  位置以 meterset 加權平均。計畫有、記錄沒照的 spot ＝ 漏照（meterset −100 %）；記錄有、對不回計畫的 ＝ 多出來的。
* **只統計記錄裡有的射束**：一份記錄常只有一個射束；沒出現的射束列在 `beams_not_recorded`，不算漏照。
* 位置差 ＝ 記錄 − 計畫（等中心平面，IEC BLD x、y，mm）；距離 dr ＝ √(dx² ＋ dy²)。記錄沒寫位置就不比位置。
* meterset 差 ＝ (記錄 − 計畫) ÷ 計畫（％）；計畫的 meterset 是每次的量（全部 paintings）。
* 統計：平均、標準差、第 95 百分位（絕對值）、最大（絕對值）、在門檻內的比例。直方圖給前端畫。
"""

from __future__ import annotations

from typing import Any

import numpy as np

from .ion_plan import IonDelivery
from .treatment_record import TreatmentRecord

DEFAULT_POSITION_MM = 1.0
DEFAULT_METERSET_PCT = 10.0
MAX_FLAGGED = 500
"""回傳的超標 spot 上限（總數另外報）；BEV 標記與表格用。"""
DR_EDGES_MM = np.round(np.arange(0.0, 3.01, 0.1), 2)
DXY_EDGES_MM = np.round(np.arange(-3.0, 3.01, 0.2), 2)
METERSET_EDGES_PCT = np.arange(-30.0, 30.01, 2.0)


def _stats(v: np.ndarray, tol: float | None = None) -> dict[str, Any]:
    v = np.asarray(v, dtype=np.float64)
    v = v[np.isfinite(v)]
    if not v.size:
        return {"n": 0, "mean": None, "sd": None, "p95_abs": None, "max_abs": None, "within_pct": None}
    a = np.abs(v)
    return {"n": int(v.size), "mean": float(v.mean()), "sd": float(v.std(ddof=1)) if v.size > 1 else 0.0,
            "p95_abs": float(np.percentile(a, 95)), "max_abs": float(a.max()),
            "within_pct": None if tol is None else float(100.0 * np.mean(a <= tol))}  # fmt: skip


def _hist(v: np.ndarray, edges: np.ndarray) -> dict[str, Any]:
    """直方圖；超出範圍的放進兩端的格子（`clipped` 報幾個）。"""
    v = np.asarray(v, dtype=np.float64)
    v = v[np.isfinite(v)]
    lo, hi = float(edges[0]), float(edges[-1])
    clipped = int(np.count_nonzero((v < lo) | (v > hi)))
    counts, _ = np.histogram(np.clip(v, lo, hi), bins=edges)
    return {"edges": [round(float(e), 3) for e in edges], "counts": [int(c) for c in counts], "clipped": clipped}


def _pct(a: float, b: float) -> float | None:
    return None if b <= 0 else 100.0 * (a - b) / b


def analyze(plan: IonDelivery, record: TreatmentRecord, *, position_mm: float = DEFAULT_POSITION_MM,
            meterset_pct: float = DEFAULT_METERSET_PCT, max_flagged: int = MAX_FLAGGED) -> dict[str, Any]:  # fmt: skip
    """記錄對計畫的逐 spot 分析（見模組說明）。"""
    recorded = sorted({b.number for b in record.beams})
    all_dx: list[np.ndarray] = []
    all_dy: list[np.ndarray] = []
    all_rel: list[np.ndarray] = []
    flagged: list[dict[str, Any]] = []
    flagged_total = 0
    beams_out = []
    totals = {"planned": 0, "delivered_spots": 0, "missing": 0, "extra": 0, "matched": 0}
    for pb in plan.beams:
        if pb.number not in recorded:
            continue
        parts = [b for b in record.beams if b.number == pb.number]
        n_layers = len(pb.layers)
        # 每個計畫 spot：記錄的 meterset 加總、位置的加權和
        mu = [np.zeros(len(lay.meterset)) for lay in pb.layers]
        wx = [np.zeros(len(lay.meterset)) for lay in pb.layers]
        wy = [np.zeros(len(lay.meterset)) for lay in pb.layers]
        energy: list[list[float]] = [[] for _ in range(n_layers)]
        extra = [0] * n_layers
        extra_mu = [0.0] * n_layers
        extra_rows: list[dict[str, Any]] = []
        positions = all(b.positions_recorded for b in parts)
        for br in parts:
            for lay, link in zip(br.layers, br.links, strict=True):
                k = link.plan_layer
                energy[k].append(lay.nominal_mev)
                for (x, y), m, s in zip(lay.positions_mm, lay.meterset, link.plan_spots, strict=True):
                    if s < 0:
                        if m > 0:
                            extra[k] += 1
                            extra_mu[k] += m
                            extra_rows.append({"layer": k, "cp": link.plan_cp, "spot": None, "x": None, "y": None,
                                               "xd": x, "yd": y, "dr": None, "planned": 0.0, "delivered": m,
                                               "diff_pct": None, "reasons": ["extra"]})  # fmt: skip
                        continue
                    mu[k][s] += m
                    wx[k][s] += m * x
                    wy[k][s] += m * y
        layer_rows = []
        b_dx, b_dy, b_rel = [], [], []
        b_flag = 0
        cps = _layer_cps(record, pb.number, n_layers)
        for k, lay in enumerate(pb.layers):
            planned = np.asarray(lay.meterset, dtype=np.float64)
            pxy = np.asarray(lay.positions_mm, dtype=np.float64).reshape(-1, 2)
            got = mu[k]
            hit = got > 0
            with np.errstate(invalid="ignore", divide="ignore"):
                xd = np.where(hit, wx[k] / np.where(hit, got, 1.0), np.nan)
                yd = np.where(hit, wy[k] / np.where(hit, got, 1.0), np.nan)
                rel = np.where(planned > 0, 100.0 * (got - planned) / np.where(planned > 0, planned, 1.0), np.nan)
            dx, dy = xd - pxy[:, 0], yd - pxy[:, 1]
            if not positions:
                dx = dy = np.full(len(planned), np.nan)
            dr = np.hypot(dx, dy)
            bad_pos = hit & (dr > position_mm)
            bad_mu = np.abs(np.nan_to_num(rel, nan=0.0)) > meterset_pct
            missing = ~hit & (planned > 0)
            bad = bad_pos | bad_mu | missing
            for s in np.nonzero(bad)[0]:
                reasons = [r for r, f in (("missing", missing[s]), ("position", bad_pos[s]),
                                          ("meterset", bad_mu[s] and not missing[s])) if f]  # fmt: skip
                flagged_total += 1
                b_flag += 1
                if len(flagged) < max_flagged:
                    flagged.append({"beam": pb.number, "layer": k, "cp": cps[k], "spot": int(s),
                                    "x": float(pxy[s, 0]), "y": float(pxy[s, 1]),
                                    "xd": None if not hit[s] or not positions else float(xd[s]),
                                    "yd": None if not hit[s] or not positions else float(yd[s]),
                                    "dr": None if not np.isfinite(dr[s]) else float(dr[s]),
                                    "planned": float(planned[s]), "delivered": float(got[s]),
                                    "diff_pct": None if not np.isfinite(rel[s]) else float(rel[s]),
                                    "reasons": reasons})  # fmt: skip
            b_dx.append(dx[hit])
            b_dy.append(dy[hit])
            b_rel.append(rel[planned > 0])
            n_planned = int(np.count_nonzero(planned > 0))
            n_missing = int(np.count_nonzero(missing))
            status = "missing" if n_missing == n_planned else "partial" if n_missing else "complete"
            e = energy[k]
            layer_rows.append({
                "layer": k, "cp": cps[k], "energy_mev": lay.nominal_mev,
                "energy_delivered_mev": float(np.mean(e)) if e else None,
                "spots_planned": n_planned, "spots_delivered": int(np.count_nonzero(hit)), "spots_missing": n_missing,
                "spots_extra": extra[k], "planned": float(planned.sum()), "delivered": float(got.sum() + extra_mu[k]),
                "diff_pct": _pct(float(got.sum() + extra_mu[k]), float(planned.sum())),
                "dr_mean_mm": float(np.nanmean(dr[hit])) if positions and hit.any() else None,
                "dr_max_mm": float(np.nanmax(dr[hit])) if positions and hit.any() else None,
                "flagged": int(np.count_nonzero(bad)) + extra[k], "status": status,
            })  # fmt: skip
            totals["planned"] += n_planned
            totals["missing"] += n_missing
            totals["matched"] += int(np.count_nonzero(hit))
        b_flag += len(extra_rows)
        flagged_total += len(extra_rows)
        for r in extra_rows:
            if len(flagged) < max_flagged:
                flagged.append({"beam": pb.number, **r})
        totals["extra"] += len(extra_rows)
        totals["delivered_spots"] += sum(b.spot_count for b in parts)
        dx_all, dy_all, rel_all = (np.concatenate(v) if v else np.zeros(0) for v in (b_dx, b_dy, b_rel))
        all_dx.append(dx_all)
        all_dy.append(dy_all)
        all_rel.append(rel_all)
        spec = [b.specified_meterset for b in parts if b.specified_meterset is not None]
        dlv = [b.delivered_meterset for b in parts if b.delivered_meterset is not None]
        spot_sum = float(sum(b.spot_sum for b in parts))
        planned_total = pb.total_meterset
        beams_out.append({
            "number": pb.number, "name": pb.name, "unit": pb.unit,
            "recorded_units": sorted({b.recorded_unit or b.unit for b in parts}),
            "unit_conversion": next(({k: v for k, v in b.conversion.items() if k != "layers"} for b in parts
                                     if b.conversion), None),
            "records": [b.record_sop_uid for b in parts],
            "delivery_types": sorted({b.delivery_type for b in parts}),
            "termination": [{"status": b.termination_status, "code": b.termination_code} for b in parts],
            "fraction": next((b.fraction for b in parts if b.fraction is not None), None),
            "planned_meterset": planned_total,
            "specified_meterset": float(sum(spec)) if spec else None,
            "delivered_meterset": float(sum(dlv)) if dlv else None,
            "spot_sum": spot_sum,
            "delivered_vs_planned_pct": _pct(float(sum(dlv)) if dlv else spot_sum, planned_total),
            "delivered_vs_specified_pct": _pct(float(sum(dlv)), float(sum(spec))) if spec and dlv else None,
            "spot_sum_vs_delivered_pct": _pct(spot_sum, float(sum(dlv))) if dlv else None,
            "gantry": {"planned": pb.gantry_deg, "recorded": next((b.gantry_deg for b in parts), None)},
            "couch": {"planned": pb.couch_deg, "recorded": next((b.couch_deg for b in parts), None)},
            "positions_recorded": positions,
            "spot_fwhm_mm": next((b.spot_fwhm_mm for b in parts if b.spot_fwhm_mm), None),
            "spot_fwhm_planned_mm": next((lay.spot_fwhm_mm for lay in pb.layers if lay.spot_fwhm_mm), None),
            "layers_planned": n_layers,
            "layers_delivered": sum(1 for r in layer_rows if r["status"] != "missing"),
            "position": {"dx": _stats(dx_all), "dy": _stats(dy_all), "dr": _stats(np.hypot(dx_all, dy_all),
                                                                                   position_mm)},
            "meterset": _stats(rel_all, meterset_pct),
            "flagged": b_flag,
            "layers": layer_rows,
        })  # fmt: skip
    dx, dy, rel = (np.concatenate(v) if v else np.zeros(0) for v in (all_dx, all_dy, all_rel))
    dr = np.hypot(dx, dy)
    st_dr, st_rel = _stats(dr, position_mm), _stats(rel, meterset_pct)
    bad_planned = flagged_total - totals["extra"]
    planned_all = sum(b["planned_meterset"] for b in beams_out)
    delivered_all = sum((b["delivered_meterset"] if b["delivered_meterset"] is not None else b["spot_sum"])
                        for b in beams_out)  # fmt: skip
    normal = all(t["status"] == "NORMAL" for b in beams_out for t in b["termination"])
    return {
        "record": {"sop_instance_uids": record.record_sop_uids, "plan_sop_uid": record.plan_sop_uid,
                   "treatment_date": record.treatment_date, "treatment_time": record.treatment_time,
                   "fraction": record.fraction},  # fmt: skip
        "criteria": {"position_mm": position_mm, "meterset_pct": meterset_pct},
        "overall": {
            "spots_planned": totals["planned"], "spots_delivered": totals["delivered_spots"],
            "spots_matched": totals["matched"], "spots_missing": totals["missing"], "spots_extra": totals["extra"],
            "position": {"dx": _stats(dx), "dy": _stats(dy), "dr": st_dr},
            "meterset": st_rel,
            "within_position_pct": st_dr["within_pct"],
            "within_meterset_pct": st_rel["within_pct"],
            "within_both_pct": 100.0 * (totals["planned"] - bad_planned) / totals["planned"] if totals["planned"]
            else None,
            "planned_meterset": planned_all, "delivered_meterset": delivered_all,
            "delivered_vs_planned_pct": _pct(delivered_all, planned_all),
            "flagged": flagged_total, "terminated_normally": normal,
            "verdict": "pass" if flagged_total == 0 and normal else "review",
        },  # fmt: skip
        "beams": beams_out,
        "beams_not_recorded": [{"number": b.number, "name": b.name} for b in plan.beams if b.number not in recorded],
        "histograms": {"dr_mm": _hist(dr, DR_EDGES_MM), "dx_mm": _hist(dx, DXY_EDGES_MM),
                       "dy_mm": _hist(dy, DXY_EDGES_MM), "meterset_pct": _hist(rel, METERSET_EDGES_PCT)},  # fmt: skip
        "flagged": flagged,
        "flagged_truncated": flagged_total > len(flagged),
        "notes": list(record.notes),
    }


def _layer_cps(record: TreatmentRecord, number: int, n_layers: int) -> list[int]:
    """計畫每一層第一個控制點的索引（讀記錄時從計畫取的；沒有就用一對控制點的寫法推定：層 × 2）。"""
    cps = list(record.plan_cps.get(number) or [])
    return cps if len(cps) == n_layers else [2 * k for k in range(n_layers)]
