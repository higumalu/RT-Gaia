"""劑量驗算報告：一份重算劑量（Monte Carlo）對 TPS 劑量 —— γ、每個結構的 DVH 指標差、高劑量區的比值、等中心的點劑量、
統計不確定度、計算條件 —— 每一項照門檻判定，最後給整體結論；簽核記在工作裡（`report.review`）。

判定的門檻可以改（`check_criteria`），預設跟驗證測試的計畫書一致：γ 3%/2 mm（全域、10% 門檻）≥ 95% 通過、≥ 90% 警告；
靶區的 DVH 指標差 ≤ 3%；器官 ≤ 3% 或 ≤ 0.5 Gy；高劑量區的 MC／TPS 中位數比在 0.97–1.03；統計不確定度 ≤ 2%；
點劑量 ≤ 3%（點在梯度裡時只警告）。

**示範模型**（射束模型或 CT 曲線是示範用）的報告照樣算、照樣判定，但整體結論最多是「警告」並寫明原因 —— 判定只供
流程示範，不代表這台機器。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import numpy as np

from .dvh import DvhTarget, compute_dvh, trilinear_sample

DEFAULT_CRITERIA: dict[str, Any] = {
    "gamma": {"dose_pct": 3.0, "dta_mm": 2.0, "threshold_pct": 10.0, "normalization": "global",
              "pass_min_pct": 95.0, "action_pct": 90.0},
    "dvh": {"target_pct": 3.0, "oar_pct": 3.0, "oar_gy": 0.5},
    "mean_ratio": {"low": 0.97, "high": 1.03},
    "uncertainty_max_pct": 2.0,
    "point_pct": 3.0,
}  # fmt: skip
TARGET_TYPES = frozenset({"PTV", "CTV", "GTV", "ITV"})
SKIP_TYPES = frozenset(
    {"SUPPORT", "FIXATION", "BOLUS", "CONTROL", "MARKER", "REGISTRATION", "ISOCENTER", "CONTRAST_AGENT",
     "BRACHY_CHANNEL", "BRACHY_ACCESSORY", "BRACHY_SRC_APP", "BRACHY_CHNL_SHLD", "DOSE_REGION"}
)  # fmt: skip
"""不是解剖結構（床板、固定器、bolus、標記…）：不列 DVH。"""
MAX_STRUCTURES = 60
HIGH_DOSE_FRACTION = 0.5
VERDICTS = ("pass", "warn", "fail")


def _num(v: Any, lo: float, hi: float, name: str, problems: list[str]) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float) or not np.isfinite(v) or not lo <= float(v) <= hi:
        problems.append(f"{name} 要是 {lo:g}–{hi:g} 的數字")
        return None
    return float(v)


def check_criteria(body: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """門檻（只給要改的；其他用預設）→ 正規化；不合理的列出原因。"""
    body = body or {}
    if not isinstance(body, dict):
        return None, ["門檻的格式不對"]
    p: list[str] = []
    c = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_CRITERIA.items()}
    g = body.get("gamma") or {}
    for key, lo, hi in (("dose_pct", 0.1, 20), ("dta_mm", 0.1, 10), ("threshold_pct", 0, 99),
                        ("pass_min_pct", 0, 100), ("action_pct", 0, 100)):  # fmt: skip
        if key in g:
            c["gamma"][key] = _num(g[key], lo, hi, f"gamma.{key}", p)
    if "normalization" in g:
        if g["normalization"] not in ("global", "local"):
            p.append("gamma.normalization 要是 global 或 local")
        else:
            c["gamma"]["normalization"] = g["normalization"]
    d = body.get("dvh") or {}
    for key, lo, hi in (("target_pct", 0.1, 50), ("oar_pct", 0.1, 50), ("oar_gy", 0, 20)):
        if key in d:
            c["dvh"][key] = _num(d[key], lo, hi, f"dvh.{key}", p)
    m = body.get("mean_ratio") or {}
    for key in ("low", "high"):
        if key in m:
            c["mean_ratio"][key] = _num(m[key], 0.5, 1.5, f"mean_ratio.{key}", p)
    if "uncertainty_max_pct" in body:
        c["uncertainty_max_pct"] = _num(body["uncertainty_max_pct"], 0.1, 20, "uncertainty_max_pct", p)
    if "point_pct" in body:
        c["point_pct"] = _num(body["point_pct"], 0.1, 50, "point_pct", p)
    if not p and c["gamma"]["action_pct"] > c["gamma"]["pass_min_pct"]:
        p.append("gamma.action_pct 不能高於 pass_min_pct")
    if not p and c["mean_ratio"]["low"] >= c["mean_ratio"]["high"]:
        p.append("mean_ratio.low 要小於 high")
    return (None, p) if p else (c, [])


def role_of(row: dict[str, Any]) -> str | None:
    """`planning.structure_rows` 的一列 → target／body／oar；不是解剖結構 → None。"""
    t = str(row.get("roi_type") or "").upper()
    if t in SKIP_TYPES:
        return None
    if t in TARGET_TYPES or row.get("target_kind"):
        return "target"
    if t == "EXTERNAL":
        return "body"
    return "oar"


def _worst(*verdicts: str) -> str:
    return max(verdicts, key=VERDICTS.index) if verdicts else "pass"


def _pct(a: float, b: float) -> float | None:
    return (a / b - 1.0) * 100.0 if b > 0 else None


def build(
    *,
    tps: np.ndarray,
    tps_grid: Any,
    calc: np.ndarray,
    calc_grid: Any,
    tps_to_primary: np.ndarray,
    calc_to_primary: np.ndarray,
    structures: list[tuple[DvhTarget, str]],
    isocenters: list[tuple[str, tuple[float, float, float]]],
    gamma_stats: dict[str, Any] | None,
    uncertainty: dict[str, Any] | None,
    conditions: dict[str, Any],
    criteria: dict[str, Any],
) -> dict[str, Any]:
    """組報告。`structures`：(DVH 目標, 角色)；`isocenters`：(射束名稱, 計畫 FoR 的 LPS)；`gamma_stats`：
    `gamma.gamma_3d` 的統計（呼叫端算，它最花時間）；`conditions`：工作的摘要裡要列在報告上的條件。"""
    items: list[dict[str, Any]] = []
    gc = criteria["gamma"]
    # γ
    if gamma_stats and gamma_stats.get("pass_rate") is not None:
        rate = float(gamma_stats["pass_rate"]) * 100.0
        v = "pass" if rate >= gc["pass_min_pct"] else ("warn" if rate >= gc["action_pct"] else "fail")
        items.append({"item": "gamma", "label": gamma_stats.get("criteria_label"), "value": round(rate, 2),
                      "limit": gc["pass_min_pct"], "verdict": v, "evaluated": gamma_stats.get("evaluated"),
                      "failures": gamma_stats.get("failures")})  # fmt: skip
    else:
        items.append({"item": "gamma", "label": None, "value": None, "limit": gc["pass_min_pct"], "verdict": "fail",
                      "note": "沒有可以評估的點"})  # fmt: skip
    # 高劑量區的 MC／TPS 比：TPS 網格上 ≥ 50% 最大劑量的點，MC 在同一點三線性內插
    ratio = mean_ratio(tps, tps_grid, calc, calc_grid, tps_to_primary, calc_to_primary)
    mr = criteria["mean_ratio"]
    items.append({"item": "mean_ratio", "value": ratio, "limit": [mr["low"], mr["high"]],
                  "verdict": "pass" if ratio is not None and mr["low"] <= ratio <= mr["high"] else "fail"})  # fmt: skip
    # 統計不確定度
    u = (uncertainty or {}).get("median_rel_50")
    if u is not None:
        lim = criteria["uncertainty_max_pct"]
        items.append({"item": "uncertainty", "value": round(float(u) * 100, 2), "limit": lim,
                      "verdict": "pass" if float(u) * 100 <= lim else "warn"})  # fmt: skip
    # DVH
    dvh_rows = dvh_compare(tps, tps_grid, calc, calc_grid, tps_to_primary, calc_to_primary, structures, criteria)
    if dvh_rows:
        items.append({"item": "dvh", "verdict": _worst(*(r["verdict"] for r in dvh_rows)),
                      "failed": [r["name"] for r in dvh_rows if r["verdict"] == "fail"]})  # fmt: skip
    # 點劑量
    points = point_doses(tps, tps_grid, calc, calc_grid, tps_to_primary, calc_to_primary, isocenters, criteria)
    if points:
        items.append({"item": "points", "verdict": _worst(*(p["verdict"] for p in points))})
    overall = _worst(*(i["verdict"] for i in items))
    reasons = []
    if (conditions.get("beam_model") or {}).get("demo"):
        reasons.append("射束模型是示範用：判定只供流程示範，不代表這台機器")
    if conditions.get("calibration_fallback") or (conditions.get("calibration") or {}).get("demo"):
        reasons.append("CT 校正曲線是示範用（內建的通用曲線）")
    if reasons and overall == "pass":
        overall = "warn"
    return {
        "format_version": 1,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "criteria": criteria,
        "overall": overall,
        "overall_reasons": reasons,
        "items": items,
        "dvh": dvh_rows,
        "points": points,
        "gamma": gamma_stats,
        "conditions": conditions,
        "explanations": explanations(items, conditions, ratio),
    }


def _sample(dose: np.ndarray, grid: Any, world: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    return trilinear_sample(dose, grid.world_to_index(world))


def mean_ratio(tps: np.ndarray, tps_grid: Any, calc: np.ndarray, calc_grid: Any, tps_to_primary: np.ndarray,
               calc_to_primary: np.ndarray) -> float | None:  # fmt: skip
    t = np.nan_to_num(tps)
    if not t.size or float(t.max()) <= 0:
        return None
    kk, jj, ii = np.nonzero(t >= HIGH_DOSE_FRACTION * float(t.max()))
    world = tps_grid.index_to_world(np.stack([ii, jj, kk], axis=1).astype(np.float64))
    m = np.linalg.inv(calc_to_primary) @ tps_to_primary
    w = world @ m[:3, :3].T + m[:3, 3]
    vals, inside = _sample(calc, calc_grid, w)
    ok = inside & np.isfinite(vals)
    if not ok.any():
        return None
    return round(float(np.median(vals[ok] / t[kk, jj, ii][ok])), 4)


def dvh_compare(tps: np.ndarray, tps_grid: Any, calc: np.ndarray, calc_grid: Any, tps_to_primary: np.ndarray,
                calc_to_primary: np.ndarray, structures: list[tuple[DvhTarget, str]],
                criteria: dict[str, Any]) -> list[dict[str, Any]]:  # fmt: skip
    """每個結構：靶區 D98／D95／D50／D2／平均（差 ％ 對 TPS）、器官與身體 平均／最大（差 ％ 或 Gy，取寬的那個）。"""
    if not structures:
        return []
    targets = [t for t, _r in structures]
    a = compute_dvh(dose_kji=np.nan_to_num(tps), dose_grid=tps_grid, dose_to_primary=tps_to_primary, targets=targets,
                    bins=50)  # fmt: skip
    b = compute_dvh(dose_kji=np.nan_to_num(calc), dose_grid=calc_grid, dose_to_primary=calc_to_primary,
                    targets=targets, bins=50)  # fmt: skip
    dc = criteria["dvh"]
    rows = []
    for (t, role), sa, sb in zip(structures, a["structures"], b["structures"], strict=True):
        st_a, st_b = sa, sb
        keys = ("d98_gy", "d95_gy", "d50_gy", "d2_gy", "dmean_gy") if role == "target" else ("dmean_gy", "dmax_gy")
        metrics = []
        for k in keys:
            va, vb = st_a.get(k), st_b.get(k)
            if va is None or vb is None:
                continue
            diff_pct, diff_gy = _pct(vb, va), vb - va
            if role == "target":
                ok = diff_pct is not None and abs(diff_pct) <= dc["target_pct"]
            else:
                ok = abs(diff_gy) <= dc["oar_gy"] or (diff_pct is not None and abs(diff_pct) <= dc["oar_pct"])
            metrics.append({"metric": k, "tps_gy": round(va, 3), "calc_gy": round(vb, 3),
                            "diff_gy": round(diff_gy, 3), "diff_pct": None if diff_pct is None else round(diff_pct, 2),
                            "ok": bool(ok)})  # fmt: skip
        partial = bool(sa.get("partial") or sb.get("partial"))
        verdict = "pass" if all(m["ok"] for m in metrics) else "fail"
        if partial and verdict == "fail":
            verdict = "warn"  # 結構有一部分在劑量網格外：整體統計不可靠
        rows.append({"structure_id": t.structure_id, "name": t.name, "role": role, "metrics": metrics,
                     "partial": partial, "verdict": verdict})  # fmt: skip
    return rows


def point_doses(tps: np.ndarray, tps_grid: Any, calc: np.ndarray, calc_grid: Any, tps_to_primary: np.ndarray,
                calc_to_primary: np.ndarray, isocenters: list[tuple[str, tuple[float, float, float]]],
                criteria: dict[str, Any]) -> list[dict[str, Any]]:  # fmt: skip
    """等中心（計畫 FoR ＝ primary 的 CT）的點劑量；點附近 5 mm 內劑量變化 > 10% 的算在梯度裡，差了只警告。"""
    out = []
    seen: set[tuple[float, ...]] = set()
    to_tps, to_calc = np.linalg.inv(tps_to_primary), np.linalg.inv(calc_to_primary)
    for name, p in isocenters:
        key = tuple(round(v, 1) for v in p)
        if key in seen:
            continue
        seen.add(key)
        w = np.asarray([p], dtype=np.float64)
        vt, it = _sample(tps, tps_grid, w @ to_tps[:3, :3].T + to_tps[:3, 3])
        vc, ic = _sample(calc, calc_grid, w @ to_calc[:3, :3].T + to_calc[:3, 3])
        if not (it[0] and ic[0]) or not np.isfinite(vt[0]) or not np.isfinite(vc[0]):
            continue
        ring = w + np.array([[dx, dy, dz] for dx in (-5, 0, 5) for dy in (-5, 0, 5) for dz in (-5, 0, 5)], float)
        vr, ir = _sample(tps, tps_grid, ring @ to_tps[:3, :3].T + to_tps[:3, 3])
        vr = vr[ir & np.isfinite(vr)]
        gradient = bool(vr.size and float(vt[0]) > 0 and (vr.max() - vr.min()) / float(vt[0]) > 0.10)
        d = _pct(float(vc[0]), float(vt[0]))
        ok = d is not None and abs(d) <= criteria["point_pct"]
        out.append({"name": name, "position_mm": [round(v, 1) for v in p], "tps_gy": round(float(vt[0]), 3),
                    "calc_gy": round(float(vc[0]), 3), "diff_pct": None if d is None else round(d, 2),
                    "gradient": gradient, "verdict": "pass" if ok else ("warn" if gradient else "fail")})  # fmt: skip
    return out


def explanations(items: list[dict[str, Any]], conditions: dict[str, Any], ratio: float | None) -> list[str]:
    """判定之外的說明：哪些差異可能從哪來（不下結論，只列可能的原因與要看哪裡）。"""
    out = []
    by = {i["item"]: i for i in items}
    if ratio is not None and not (0.97 <= ratio <= 1.03):
        why = ["射束模型（輸出、能譜）" + ("是示範用" if (conditions.get("beam_model") or {}).get("demo") else "")]
        if conditions.get("calibration_fallback"):
            why.append("CT 用內建的通用曲線")
        src = "、".join(why)
        out.append(f"高劑量區 MC／TPS ＝ {ratio:.3f}：整體偏移通常來自 {src}；先對水箱量測核對射束模型")
    g = by.get("gamma")
    fails = (g or {}).get("failures") or {}
    if fails.get("count"):
        hg, flat = int(fails.get("high_gradient") or 0), int(fails.get("flat") or 0)
        hot, cold = fails.get("flat_hot", 0), fails.get("flat_cold", 0)
        out.append(f"γ 失敗的點：梯度區 {hg}、平坦區 {flat}（平坦區偏熱 {hot}、偏冷 {cold}）—— 梯度區多半是射野邊緣"
                   "與葉片模型，平坦區多半是輸出或統計雜訊")  # fmt: skip
    u = by.get("uncertainty")
    if u and u["verdict"] != "pass":
        out.append(f"統計不確定度 {u['value']}% 偏大：加大歷史數再算，平坦區的 γ 失敗會變少")
    if conditions.get("particle") == "proton":
        tps_type, calc_type = conditions.get("tps_dose_type"), conditions.get("dose_type")
        if tps_type and calc_type and tps_type != calc_type:
            out.append(f"TPS 劑量是 {tps_type}、重算的是 {calc_type}：Gy(RBE) 跟物理劑量差 RBE 倍（1.1），兩邊要同一種")
        if conditions.get("dose_quantity") == "to medium":
            out.append("重算的是介質中的劑量（dose-to-medium）：TPS 多半是 dose-to-water，骨與金屬附近差幾 %")
    if conditions.get("density_overrides"):
        out.append("有套用結構的密度覆寫（TPS 指定的床板、bolus…）：TPS 也用了，才比得公平")
    elif conditions.get("density_overrides_enabled") is False:
        out.append("沒有套用結構的密度覆寫：TPS 若有指定床板、bolus 的密度，兩邊的病人模型不一樣")
    return out
