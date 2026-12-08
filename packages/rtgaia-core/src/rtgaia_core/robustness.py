"""穩健性評估（API 這一層）：引擎寫的情境劑量（`rtgaia_dosecalc.robustness`）→ 每個情境的臨床條件、情境通過率、
DVH 帶、逐體素最小／最大劑量的指標、最差情境、EPTN 格式的報告表。

報告的方式（ESTRO-EPTN Delphi 共識 Fracchiolla 2026；荷蘭全國協定 Korevaar 2019）：

* 靶區的劑量指標用**標稱劑量**報告；穩健性用**情境通過率**（條件在幾成情境達成）。
* 一般器官用標稱劑量；**串聯型器官**（脊髓、腦幹、視神經、視交叉…）用**最差情境**報告。
* 逐體素：`≥` 的條件（靶區覆蓋）用逐體素**最小**劑量判、`≤` 的條件（熱點、串聯器官）用逐體素**最大**劑量判 ——
  比最差情境更保守（每個體素各取最壞的那個情境）。

情境通過率：一個情境「通過」＝ 它的硬限制全部達成（沒有硬限制就看全部條件）；不知道的（結構沒蓋到）不計。

**Monte Carlo 的雜訊**（引擎存了 σ_標稱 與情境差的 σ_Δ 時）：每個情境的條件照修正後情境劑量的不確定度
√(σ_標稱² ＋ σ_Δ²) 標 `sigma_gy`／`noise_limited`（沒達成、差距 ≤ 2σ；跟逐步最佳化同一條規則）；逐體素最小／最大的
條件另外估雜訊造成的偏差上限 `bias_gy`（σ_Δ × `extreme_factor`）—— 沒達成、但差距在這個偏差以內的標
`noise_limited`：多算一些歷史數再看，不是已經確定做不到。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import numpy as np
from rtgaia_dosecalc import robustness as engine_rb
from rtgaia_dosecalc.planning import goals as gl

from .dvh import cumulative_dvh

DEFAULT_BINS = 100
MAX_STRUCTURES = 40
SERIAL_NAMES = frozenset(
    name.lower()
    for name in ("SpinalCord", "SpinalCanal", "Brainstem", "Brainstem_Core", "Brainstem_Surf", "OpticChiasm",
                 "OpticNrv", "OpticNrv_L", "OpticNrv_R", "CaudaEquina", "SacralPlex", "BrachialPlex_L",
                 "BrachialPlex_R", "BrachialPlexs", "Retina_L", "Retina_R", "Cochlea_L", "Cochlea_R")
)  # fmt: skip
"""串聯型器官（TG-263 標準名稱）：報告用最差情境。請求可以用 `serial_structure_ids` 自己指定。"""
TARGET_METRICS = ("d98", "d95", "d50", "d2", "dmean")
OAR_METRICS = ("dnear_max", "dmean")
DEFAULT_COVERAGE_PCT = 95.0
DEFAULT_HOT_PCT = 107.0


def _num(v: Any, lo: float, hi: float, name: str, problems: list[str]) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v) or not lo <= float(v) <= hi:
        problems.append(f"{name} 要是 {lo:g}–{hi:g} 的數字")
        return None
    return float(v)


def check_spec(body: Any, *, proton: bool) -> tuple[dict[str, Any] | None, list[str]]:
    """送算時的 `robustness`（`true` ＝ 全用預設）→ 正規化的規格；不合理的列出原因。"""
    if body is True:
        body = {}
    if not isinstance(body, dict):
        return None, ["robustness 的格式不對"]
    p: list[str] = []
    spec: dict[str, Any] = {
        "setup_mm": engine_rb.DEFAULT_SETUP_MM,
        "range_pct": engine_rb.DEFAULT_RANGE_PCT if proton else 0.0,
        "scenarios": "eptn21",
        "diagonals": False,
        "histories_per_scenario": None,
    }
    if "setup_mm" in body:
        spec["setup_mm"] = _num(body["setup_mm"], 0, 20, "robustness.setup_mm", p)
    if "range_pct" in body:
        spec["range_pct"] = _num(body["range_pct"], 0, 10, "robustness.range_pct", p) if proton else 0.0
    if "diagonals" in body:
        if not isinstance(body["diagonals"], bool):
            p.append("robustness.diagonals 要是 true 或 false")
        else:
            spec["diagonals"] = body["diagonals"]
    h = body.get("histories_per_scenario")
    if h is not None:
        if isinstance(h, bool) or not isinstance(h, int) or not 1_000 <= h <= 5_000_000_000:
            p.append("robustness.histories_per_scenario 要是 1,000–5,000,000,000 的整數")
        else:
            spec["histories_per_scenario"] = h
    kind = body.get("scenarios", "eptn21")
    if isinstance(kind, list):
        rows = []
        if not 1 <= len(kind) < engine_rb.MAX_SCENARIOS:
            p.append(f"自訂情境要有 1–{engine_rb.MAX_SCENARIOS - 1} 個")
        for i, s in enumerate(kind[: engine_rb.MAX_SCENARIOS]):
            v = s.get("setup_mm", [0, 0, 0]) if isinstance(s, dict) else None
            ok = isinstance(v, list) and len(v) == 3 and all(
                not isinstance(x, bool) and isinstance(x, int | float) and math.isfinite(x) and abs(x) <= 20 for x in v
            )  # fmt: skip
            r = s.get("range_pct", 0) if isinstance(s, dict) else None
            ok_r = not isinstance(r, bool) and isinstance(r, int | float) and math.isfinite(r) and abs(r) <= 10
            if not ok or not ok_r:
                p.append(f"第 {i + 1} 個自訂情境要有 setup_mm（三個 ±20 mm 的數）與 range_pct（±10）")
                continue
            rows.append({"setup_mm": [float(x) for x in v], "range_pct": float(r) if proton else 0.0})
        spec["scenarios"] = rows
    elif kind in engine_rb.SCENARIO_SETS:
        spec["scenarios"] = kind
    else:
        p.append(f"robustness.scenarios 要是 {' / '.join(engine_rb.SCENARIO_SETS)} 或自訂清單")
    if p:
        return None, p
    n = len(engine_rb.scenarios(spec, ranges=proton))
    if n > engine_rb.MAX_SCENARIOS:
        return None, [f"情境太多（{n} 個，最多 {engine_rb.MAX_SCENARIOS}）"]
    if n < 2:
        return None, ["沒有任何誤差情境（擺位與射程都是 0）"]
    spec["count"] = n
    return spec, []


def is_serial(row: dict[str, Any], explicit: set[str] | None = None) -> bool:
    """`planning.structure_rows` 的一列是不是串聯型器官（請求指定的優先）。"""
    if explicit is not None:
        return row["structure_id"] in explicit
    names = {str(row.get("standard_name") or "").lower(), str(row.get("name") or "").replace(" ", "").lower()}
    return bool(names & SERIAL_NAMES)


def default_goals(targets: list[tuple[str, str, float]]) -> list[gl.Goal]:
    """沒有條件組時的預設：每個有處方的靶區 D98 ≥ 95% 處方（硬限制）、D2 ≤ 107%（目標）。"""
    out = []
    for sid, name, rx in targets:
        cov = round(rx * DEFAULT_COVERAGE_PCT / 100, 4)
        out.append(gl.Goal(structure=name, metric="dose_at_volume", op=">=", value=cov,
                           unit="Gy", role="constraint", params={"volume": 98.0, "volume_unit": "%"},
                           structure_id=sid, goal_id=f"default-d98-{sid}",
                           source="robust default: D98 >= 95% Rx"))  # fmt: skip
        out.append(gl.Goal(structure=name, metric="dose_at_volume", op="<=", value=round(rx * DEFAULT_HOT_PCT / 100, 4),
                           unit="Gy", role="objective", params={"volume": 2.0, "volume_unit": "%"}, structure_id=sid,
                           goal_id=f"default-d2-{sid}", source="robust default: D2 <= 107% Rx"))  # fmt: skip
    return out


def resolve_goals(goalset: dict[str, Any]) -> list[gl.Goal]:
    """條件組 → 對到結構的條件（`%Rx` 換成 Gy：用條件組最高的處方，跟模板套用一樣）；換不了的略過。"""
    rx = [float(p["dose_gy"]) for p in goalset.get("prescription") or [] if p.get("dose_gy")]
    top = max(rx) if rx else None
    out = []
    for g in goalset.get("goals") or []:
        goal, _why = gl.check_goal(g)
        if goal is None or not goal.structure_id:
            continue
        try:
            out.append(gl.resolve(goal, top) if goal.unit == "%Rx" else goal)
        except ValueError:
            continue
    return out


def structure_metrics(sd: gl.StructureDoses | None) -> dict[str, float | None]:
    """一個結構在一份劑量上的指標（Gy）：D98、D95、D50、D2、平均、近似最大（0.03 cc）、最大。部分覆蓋的只給最大。"""
    keys = ("d98", "d95", "d50", "d2", "dmean", "dnear_max", "dmax")
    if sd is None or sd.doses.size == 0:
        return dict.fromkeys(keys)
    d = np.asarray(sd.doses, dtype=np.float64)
    out: dict[str, float | None] = {
        "d98": float(np.percentile(d, 2)), "d95": float(np.percentile(d, 5)), "d50": float(np.percentile(d, 50)),
        "d2": float(np.percentile(d, 98)), "dmean": float(d.mean()),
        "dnear_max": gl.dose_at_volume_cc(d, sd.voxel_cc, gl.NEAR_CC), "dmax": float(d.max()),
    }  # fmt: skip
    if sd.partial:
        out = {k: (v if k == "dmax" else None) for k, v in out.items()}
    return out


def _r(v: float | None, n: int = 3) -> float | None:
    return None if v is None or not math.isfinite(v) else round(float(v), n)


def scenario_passes(results: list[dict[str, Any]], goals: list[gl.Goal]) -> bool | None:
    """這個情境通過了沒：硬限制全部達成（沒有硬限制就看全部條件）；全部不知道 → None。"""
    by_id = {g.goal_id: g for g in goals}
    hard = [r for r in results if by_id.get(r["goal_id"]) is not None and by_id[r["goal_id"]].role == "constraint"]
    pick = [r for r in (hard or results) if r["status"] != "unknown"]
    if not pick:
        return None
    return all(r["status"] == "pass" for r in pick)


def pass_rate(flags: list[bool | None]) -> dict[str, Any]:
    known = [f for f in flags if f is not None]
    passed = sum(1 for f in known if f)
    return {"passed": passed, "evaluated": len(known), "rate": (passed / len(known)) if known else None}


def band(curves: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    """每個劑量格的累積體積：各情境的最小與最大（DVH 帶）。"""
    a = np.asarray(curves, dtype=np.float64)
    return a.min(axis=0), a.max(axis=0)


def evaluate(
    *,
    scenarios: list[dict[str, Any]],
    load: Callable[[dict[str, Any]], np.ndarray],
    voxel_min: np.ndarray,
    voxel_max: np.ndarray,
    sample: Callable[[np.ndarray], dict[str, gl.StructureDoses]],
    structures: list[dict[str, Any]],
    goals: list[gl.Goal],
    dose_volume: Callable[[np.ndarray], Callable[[float], float]] | None = None,
    bins: int = DEFAULT_BINS,
    goals_source: str = "",
    noise: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """評估所有情境。`scenarios`：`scenarios.json` 的列（第 0 個是標稱）；`load(列)` → 那個情境的劑量（劑量網格）；
    `sample(劑量)` → 每個結構（structure_id）的體素劑量；`structures`：`{structure_id, name, role, serial,
    color_rgb}`（role ＝ target／oar）。`noise`：`{sigma_nominal, sigma_difference}`（Gy，劑量網格）與
    `extreme_factor` —— 有的話條件標雜訊（見模組說明）。"""
    sig_nom = sig_diff = None
    e_k = 0.0
    if noise and noise.get("sigma_difference") is not None:
        sig_diff = np.nan_to_num(np.asarray(noise["sigma_difference"], dtype=np.float64))
        sig_nom = np.nan_to_num(np.asarray(noise.get("sigma_nominal", np.zeros_like(sig_diff)), dtype=np.float64))
        e_k = float(noise.get("extreme_factor") or engine_rb.extreme_factor(len(scenarios) - 1))
    finite_max = voxel_max[np.isfinite(voxel_max)]
    dmax = float(finite_max.max()) if finite_max.size else 1.0
    edges = np.linspace(0.0, dmax if dmax > 0 else 1.0, int(bins) + 1)
    sids = [s["structure_id"] for s in structures]
    curves: dict[str, list[np.ndarray]] = {sid: [] for sid in sids}
    metrics: dict[str, list[dict[str, float | None]]] = {sid: [] for sid in sids}
    per_goal: dict[str, list[dict[str, Any]]] = {g.goal_id: [] for g in goals}
    rows = []
    for row in scenarios:
        dose = load(row)
        sd = sample(dose)
        for sid in sids:
            s = sd.get(sid)
            curves[sid].append(cumulative_dvh(s.doses if s is not None else np.zeros(0), edges))
            metrics[sid].append(structure_metrics(s))
        res = gl.evaluate(goals, sd, dose_volume(dose) if dose_volume else None) if goals else []
        if res and sig_nom is not None and sig_diff is not None:
            sigma = sig_nom if row is scenarios[0] else np.sqrt(sig_nom**2 + sig_diff**2)
            _annotate(res, goals, sd, sample(_relative(sigma, dose)), gl.noise_sigma, 1.0)
        for r in res:
            per_goal[r["goal_id"]].append(r)
        rows.append({**{k: row.get(k) for k in ("index", "label", "setup_mm", "range_pct", "histories",
                                                "uncertainty_rel_50")},
                     "pass": scenario_passes(res, goals),
                     "failed": [r["goal_id"] for r in res if r["status"] == "fail"]})  # fmt: skip
    sd_min, sd_max = sample(voxel_min), sample(voxel_max)
    vw_min = {sid: structure_metrics(sd_min.get(sid)) for sid in sids}
    vw_max = {sid: structure_metrics(sd_max.get(sid)) for sid in sids}
    # 條件
    goal_rows = []
    kind_of = {s["structure_id"]: ("serial" if s.get("serial") else s["role"]) for s in structures}
    for g in goals:
        res = per_goal[g.goal_id]
        flags = [None if r["status"] == "unknown" else r["status"] == "pass" for r in res]
        known = [(i, r) for i, r in enumerate(res) if r["margin"] is not None]
        wi, wr = min(known, key=lambda x: x[1]["margin"]) if known else (None, None)
        lo = g.op == ">="
        vsd = sd_min if lo else sd_max
        vres = gl.evaluate([g], vsd, dose_volume(voxel_min if lo else voxel_max) if dose_volume else None)[0]
        if sig_diff is not None:
            # 逐體素最小／最大被雜訊拉開的期望偏差上限：σ_Δ × E[max(0, Z₁…Z_K)]；差距在它以內 → noise_limited
            bias_rel = _relative(e_k * sig_diff, voxel_min if lo else voxel_max)
            _annotate([vres], [g], vsd, sample(bias_rel), gl.noise_sigma, 1.0 / gl.NOISE_SIGMAS, key="bias_gy")
        kind = kind_of.get(g.structure_id, "oar")
        goal_rows.append({
            "goal_id": g.goal_id, "label": g.label(), "structure_id": g.structure_id, "structure": g.structure,
            "metric": g.metric, "op": g.op, "value": g.value, "unit": g.unit, "params": g.params, "role": g.role,
            "kind": kind, "report_on": "worst" if kind == "serial" else "nominal",
            "nominal": _goal_result(res[0]) if res else None,
            "noise_limited_scenarios": sum(1 for r in res if r.get("noise_limited")),
            "worst": {**_goal_result(wr), "scenario": scenarios[wi]["index"]} if wr is not None and wi is not None
            else None,
            "voxel_wise": {**_goal_result(vres), "dose": "min" if lo else "max"},
            **pass_rate(flags),
        })  # fmt: skip
    overall = pass_rate([r["pass"] for r in rows])
    worst = _worst_scenario(structures, metrics, rows, goal_rows, scenarios)
    table = []
    for s in structures:
        mine = [g for g in goals if g.structure_id == s["structure_id"]]
        flags = [scenario_passes([per_goal[g.goal_id][i] for g in mine], mine) if mine else None
                 for i in range(len(scenarios))]  # fmt: skip
        table.append(_table_row(s, metrics[s["structure_id"]], vw_min[s["structure_id"]], vw_max[s["structure_id"]],
                                scenarios, [g.goal_id for g in mine], pass_rate(flags) if mine else None))  # fmt: skip
    dvh = []
    for s in structures:
        c = curves[s["structure_id"]]
        lo_c, hi_c = band(c)
        dvh.append({"structure_id": s["structure_id"], "name": s["name"], "color_rgb": s.get("color_rgb"),
                    "nominal": np.round(c[0], 3).tolist(), "min": np.round(lo_c, 3).tolist(),
                    "max": np.round(hi_c, 3).tolist(),
                    "worst": np.round(c[worst["position"]], 3).tolist() if worst else None})  # fmt: skip
    return {
        "format_version": 1,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "goals_source": goals_source,
        "scenarios": rows,
        "goals": goal_rows,
        "pass_rate": overall,
        "worst_scenario": {k: v for k, v in worst.items() if k != "position"} if worst else None,
        "table": table,
        "dvh": {"edges_gy": np.round(edges, 4).tolist(), "structures": dvh},
    }


def _goal_result(r: dict[str, Any]) -> dict[str, Any]:
    out = {"value": _r(r.get("value"), 4), "status": r.get("status"), "margin": _r(r.get("margin"), 4)}
    for k in ("sigma_gy", "bias_gy"):
        if k in r:
            out[k] = _r(r.get(k), 4)
    if "noise_limited" in r:
        out["noise_limited"] = bool(r["noise_limited"])
    return out


def _relative(sigma: np.ndarray, dose: np.ndarray) -> np.ndarray:
    d = np.nan_to_num(np.asarray(dose, dtype=np.float64))
    return np.where(d > 0, np.asarray(sigma, dtype=np.float64) / np.where(d > 0, d, 1.0), np.nan)


def _annotate(results: list[dict[str, Any]], goals: list[gl.Goal], doses: dict[str, gl.StructureDoses],
              rel: dict[str, gl.StructureDoses], estimate: Callable[..., float | None], scale: float,
              key: str = "sigma_gy") -> None:  # fmt: skip
    """每條條件的雜訊估計（`gl.noise_sigma`：值 × 劑量接近這個值的體素的相對值中位數）寫進 `key`、
    `noise_limited`（沒達成、差距 ≤ `gl.NOISE_SIGMAS` × `scale` × 估計值）。"""
    by_id = {g.goal_id: g for g in goals}
    for r in results:
        g = by_id.get(r["goal_id"])
        d, u = (doses.get(g.structure_id), rel.get(g.structure_id)) if g is not None else (None, None)
        est = estimate(g, r.get("value"), d.doses, u.doses) if g is not None and d is not None and u is not None \
            else None  # fmt: skip
        r[key] = est
        r["noise_limited"] = bool(r.get("status") == "fail" and est is not None and r.get("margin") is not None
                                  and -r["margin"] <= gl.NOISE_SIGMAS * scale * est)  # fmt: skip


def _worst_scenario(structures: list[dict[str, Any]], metrics: dict[str, list[dict[str, float | None]]],
                    rows: list[dict[str, Any]], goal_rows: list[dict[str, Any]],
                    scenarios: list[dict[str, Any]]) -> dict[str, Any] | None:  # fmt: skip
    """最差情境：主要靶區（有 CTV 用 CTV，否則第一個靶區）的 D98 最低的那個；沒有靶區 → 沒達成的條件最多的。"""
    targets = [s for s in structures if s["role"] == "target"]
    primary = next((s for s in targets if "ctv" in str(s.get("name") or "").lower()
                    or str(s.get("roi_type") or "").upper() == "CTV"), targets[0] if targets else None)  # fmt: skip
    if primary is not None:
        vals = [m.get("d98") for m in metrics[primary["structure_id"]]]
        known = [(i, v) for i, v in enumerate(vals) if v is not None]
        if known:
            i, v = min(known, key=lambda x: x[1])
            return {"position": i, "index": scenarios[i]["index"], "label": scenarios[i].get("label"),
                    "reason": "target_d98", "structure_id": primary["structure_id"], "structure": primary["name"],
                    "value_gy": _r(v)}  # fmt: skip
    if not rows or not goal_rows:
        return None
    _n, i = min((-len(row["failed"]), i) for i, row in enumerate(rows))
    return {"position": i, "index": scenarios[i]["index"], "label": scenarios[i].get("label"),
            "reason": "most_failures", "structure_id": None, "structure": None, "value_gy": None}  # fmt: skip


def _table_row(s: dict[str, Any], per_scen: list[dict[str, float | None]], vmin: dict[str, float | None],
               vmax: dict[str, float | None], scenarios: list[dict[str, Any]], goal_ids: list[str],
               rate: dict[str, Any] | None) -> dict[str, Any]:  # fmt: skip
    """EPTN 的報告表一列：靶區 → 標稱 ＋ 最差 ＋ 逐體素最小（D2 用最大）；串聯器官 → 最差情境（＋逐體素最大）；
    其他器官 → 標稱。`pass_rate`：這個結構的條件全部達成的情境比例。"""
    kind = "serial" if s.get("serial") else s["role"]
    keys = TARGET_METRICS if kind == "target" else OAR_METRICS
    out = []
    for k in keys:
        vals = [m.get(k) for m in per_scen]
        known = [(i, v) for i, v in enumerate(vals) if v is not None]
        low_worse = kind == "target" and k != "d2"
        wi, wv = (min if low_worse else max)(known, key=lambda x: x[1]) if known else (None, None)
        vw = (vmin if low_worse else vmax).get(k)
        out.append({"metric": k, "nominal": _r(vals[0]) if vals else None, "worst": _r(wv),
                    "worst_scenario": scenarios[wi]["index"] if wi is not None else None,
                    "spread": _r(max(v for _i, v in known) - min(v for _i, v in known)) if known else None,
                    "voxel_wise": _r(vw), "voxel_dose": "min" if low_worse else "max"})  # fmt: skip
    return {"structure_id": s["structure_id"], "name": s["name"], "kind": kind,
            "report_on": "worst" if kind == "serial" else "nominal", "metrics": out, "goals": goal_ids,
            "pass_rate": rate}  # fmt: skip
