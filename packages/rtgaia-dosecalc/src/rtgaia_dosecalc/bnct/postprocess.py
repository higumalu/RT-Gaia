"""BNCT 的後處理：分量圖 ＋ 結構 ＋ 血硼 ＋ 參數組 ＋ 照射量 → 加權劑量、各分量、DVH、每個結構的指標、限制器官檢查、
照射當天的修正表、敏感度與不確定度。

D_w(r) ＝ M · [ CBE_t · r_t · C_blood · b(r) ＋ RBE_N · n(r) ＋ RBE_H · h(r) ＋ w_γ · g(r) ]

* 每個結構的指標用**它自己**的組織類別與組織／血比（同一個體素在腫瘤與黏膜裡各自算一次，跟臨床 TPS 的做法一樣）。
* 加權劑量圖（只有一張）上，重疊的體素照組織的優先序（腫瘤 ＞ 黏膜 ＞ 皮膚 ＞ 血 ＞ 腦 ＞ 其他）；不在任何結構裡的
  身體算一般正常組織；身體外是 0。
* 成立條件（線性分解）：輸運時放入的硼濃度跟實際差 < 20–30%（通量壓低約 0.5%/ppm 是二階效應，超出時提醒）；
  射源強度變化只改監測量、不改能譜；組織比在照射期間不變（已知限制）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from . import exposure as ex
from .boron import TISSUE_PRIORITY
from .component_maps import ComponentMaps
from .weighting import ParameterSet, TissueWeights, find_set, relative_uncertainty, weighted_components, weights_for

DVH_BINS = 200
TRANSPORT_BORON_TOLERANCE = 0.25
"""實際血硼跟輸運時放入的硼濃度差超過這個比例 → 提醒重算輸運（文獻建議 20–30%）。"""
COMPONENTS = ("boron", "nitrogen", "fast", "photon")
SENSITIVITY_BLOOD = 0.10
SENSITIVITY_TUMOUR_RATIO = 0.5


@dataclass
class StructureSpec:
    structure_id: str
    name: str
    tissue: str
    mask: np.ndarray
    """分量圖網格上的布林遮罩（`(k, j, i)`）。"""
    ratio: float | None = None
    """組織／血比；None ＝ 參數組的預設。"""
    role: str = "oar"
    """"target"、"oar" 或 "body"。"""


def _weights(spec: StructureSpec, pset: ParameterSet, blood_ppm: float, tumour_ratio: float | None) -> TissueWeights:
    ratio = spec.ratio
    if ratio is None and spec.tissue == "tumour" and tumour_ratio is not None:
        ratio = tumour_ratio
    return weights_for(pset, spec.tissue, ratio, blood_ppm)


def structure_voxels(
    maps: ComponentMaps, specs: list[StructureSpec], pset: ParameterSet, tumour_ratio: float | None = None,
) -> dict[str, ex.StructureVoxels]:  # fmt: skip
    """每個結構的 β（每 ppm 血硼）與 o（非硼）—— 照射量與當天修正都只用這兩個陣列。"""
    out = {}
    for s in specs:
        if s.role == "body":
            continue
        w = _weights(s, pset, 1.0, tumour_ratio)
        m = s.mask
        beta = w.cbe * w.ratio * maps["boron_gy_per_ppm"][m]
        other = (w.rbe_nitrogen * maps["nitrogen_gy"][m] + w.rbe_fast * maps["fast_neutron_gy"][m]
                 + w.w_gamma * maps["photon_gy"][m])  # fmt: skip
        out[s.structure_id] = ex.StructureVoxels(s.structure_id, s.name, beta.astype(np.float64),
                                                 other.astype(np.float64))  # fmt: skip
    return out


_SD_KEYS = {"boron": "boron_gy_per_ppm", "nitrogen": "nitrogen_gy", "fast": "fast_neutron_gy", "photon": "photon_gy"}


def tissue_map(maps: ComponentMaps, specs: list[StructureSpec]) -> tuple[np.ndarray, list[StructureSpec]]:
    """每個體素用哪一個結構的參數（索引進回傳的清單；−1 ＝ 不在任何結構裡）。"""
    shape = maps["boron_gy_per_ppm"].shape
    owner = np.full(shape, -1, dtype=np.int32)
    rank = np.full(shape, 99, dtype=np.int32)
    order = [s for s in specs if s.role != "body"]
    for i, s in enumerate(order):
        p = TISSUE_PRIORITY.get(s.tissue, 99)
        take = s.mask & (p < rank)
        owner[take] = i
        rank[take] = p
    return owner, order


def weighted_maps(
    maps: ComponentMaps, specs: list[StructureSpec], pset: ParameterSet, blood_ppm: float, monitor: float,
    *, body: np.ndarray | None, tumour_ratio: float | None = None, uncertainty: dict[str, float] | None = None,
) -> dict[str, np.ndarray]:  # fmt: skip
    """整張加權劑量圖（Gy-Eq）與四個加權分量、物理劑量（Gy）、相對不確定度（比例；`uncertainty` 有給時）。"""
    owner, order = tissue_map(maps, specs)
    normal = weights_for(pset, "normal", None, blood_ppm)
    b, n, h, g = (maps[k] for k in ("boron_gy_per_ppm", "nitrogen_gy", "fast_neutron_gy", "photon_gy"))
    factor = np.full(b.shape, normal.boron_factor, dtype=np.float64)
    is_tumour = np.zeros(b.shape, dtype=bool)
    for i, s in enumerate(order):
        w = _weights(s, pset, blood_ppm, tumour_ratio)
        factor[owner == i] = w.boron_factor
        if s.tissue == "tumour":
            is_tumour[owner == i] = True
    inside = np.ones(b.shape, dtype=bool) if body is None else (body | (owner >= 0))
    parts = {
        "boron": monitor * factor * b,
        "nitrogen": monitor * normal.rbe_nitrogen * n,
        "fast": monitor * normal.rbe_fast * h,
        "photon": monitor * normal.w_gamma * g,
    }
    parts = {k: np.where(inside, v, 0.0) for k, v in parts.items()}
    out = {k: v.astype(np.float32) for k, v in parts.items()}
    out["total"] = (parts["boron"] + parts["nitrogen"] + parts["fast"] + parts["photon"]).astype(np.float32)
    tissue_ppm = factor / np.maximum(1e-12, _cbe_map(owner, order, pset, normal))
    physical = monitor * (tissue_ppm * b + n + h + g)
    out["physical"] = np.where(inside, physical, 0.0).astype(np.float32)
    if uncertainty is not None:
        sd = {c: maps.sd.get(k, 0.0) for c, k in _SD_KEYS.items()}
        rel_t = relative_uncertainty(parts, sd, uncertainty, tumour=True)
        rel_n = relative_uncertainty(parts, sd, uncertainty, tumour=False)
        out["uncertainty"] = np.where(inside, np.where(is_tumour, rel_t, rel_n), np.nan).astype(np.float32)
    return out


def _cbe_map(owner: np.ndarray, order: list[StructureSpec], pset: ParameterSet, normal: TissueWeights) -> np.ndarray:
    cbe = np.full(owner.shape, normal.cbe, dtype=np.float64)
    for i, s in enumerate(order):
        cbe[owner == i] = pset.cbe_for(s.tissue)[0]
    return cbe


def _dvh(values: np.ndarray, top: float, voxel_cc: float) -> dict[str, Any]:
    edges = np.linspace(0.0, max(top, 1e-6), DVH_BINS + 1)
    if values.size == 0:
        return {"edges_gy_eq": edges.tolist(), "volume_pct": [0.0] * (DVH_BINS + 1)}
    counts = np.searchsorted(np.sort(values), edges, side="left")
    pct = 100.0 * (values.size - counts) / values.size
    return {"edges_gy_eq": [float(x) for x in edges], "volume_pct": [float(x) for x in pct],
            "volume_cc": float(values.size * voxel_cc)}  # fmt: skip


def structure_table(
    maps: ComponentMaps, specs: list[StructureSpec], pset: ParameterSet, blood_ppm: float, monitor: float,
    *, tumour_ratio: float | None, uncertainty: dict[str, float], with_dvh: bool = True,
) -> list[dict[str, Any]]:  # fmt: skip
    """每個結構（用它自己的組織參數）：最大（含位置）、平均、最小、D98／D80／D50／D2、各加權分量的平均、
    物理劑量、硼濃度、不確定度（物理＋硼；另報含生物因子的）、DVH。"""
    grid = maps.grid
    voxel_cc = grid.voxel_volume_mm3 / 1000.0
    rows = []
    totals = {}
    for s in specs:
        if s.role == "body" or not s.mask.any():
            continue
        w = _weights(s, pset, blood_ppm, tumour_ratio)
        m = s.mask
        parts = weighted_components(maps["boron_gy_per_ppm"][m], maps["nitrogen_gy"][m], maps["fast_neutron_gy"][m],
                                    maps["photon_gy"][m], w, monitor)  # fmt: skip
        totals[s.structure_id] = parts["total"]
        sd = {c: maps.sd[k][m] if k in maps.sd else 0.0 for c, k in _SD_KEYS.items()}
        tumour = s.tissue == "tumour"
        rel = relative_uncertainty(parts, sd, uncertainty, tumour=tumour)
        rel_bio = relative_uncertainty(parts, sd, uncertainty, tumour=tumour, biological=True)
        total = parts["total"]
        i_max = int(np.argmax(total))
        kji = np.argwhere(m)[i_max]
        where = grid.index_to_world(np.array([[kji[2], kji[1], kji[0]]], dtype=np.float64))[0]
        physical = monitor * (w.tissue_ppm * maps["boron_gy_per_ppm"][m] + maps["nitrogen_gy"][m]
                              + maps["fast_neutron_gy"][m] + maps["photon_gy"][m])  # fmt: skip
        mean_total = float(total.mean())
        row = {
            "structure_id": s.structure_id, "name": s.name, "role": s.role, "tissue": s.tissue,
            "cbe": w.cbe, "cbe_fallback": pset.cbe_for(s.tissue)[1], "ratio": w.ratio, "tissue_ppm": w.tissue_ppm,
            "volume_cc": float(m.sum() * voxel_cc),
            "max_gy_eq": float(total[i_max]), "max_lps": [float(x) for x in where],
            "mean_gy_eq": mean_total, "min_gy_eq": float(total.min()),
            **{f"d{p}_gy_eq": ex.metric_value(total, f"d{p}") for p in (98, 80, 50, 2)},
            "components_mean_gy_eq": {k: float(parts[k].mean()) for k in COMPONENTS},
            "boron_share": float(parts["boron"].mean() / mean_total) if mean_total > 0 else None,
            "physical_mean_gy": float(physical.mean()), "physical_max_gy": float(physical.max()),
            "uncertainty_max": float(rel[i_max]), "uncertainty_mean": float(np.sqrt(np.mean(rel**2))),
            "uncertainty_max_with_biology": float(rel_bio[i_max]),
        }  # fmt: skip
        rows.append(row)
    if with_dvh and totals:
        top = 1.02 * max(float(v.max()) for v in totals.values())
        for r in rows:
            r["dvh"] = _dvh(totals[r["structure_id"]], top, voxel_cc)
    return rows


def sensitivity(
    maps: ComponentMaps, specs: list[StructureSpec], pset: ParameterSet, blood_ppm: float, monitor: float,
    *, tumour_ratio: float | None, prescription: dict[str, Any] | None, constraints: list[dict[str, Any]],
) -> list[dict[str, Any]]:  # fmt: skip
    """固定照射量下，血硼 ±10%、腫瘤／血比 ±0.5、換成其他內建參數組時，處方與限制的值怎麼變。"""
    from .weighting import builtin_sets

    def rows_for(ps: ParameterSet, ppm: float, tr: float | None) -> list[dict[str, Any]]:
        vox = structure_voxels(maps, specs, ps, tr)
        e = ex.solve(vox, ppm, prescription=prescription, constraints=constraints, fixed_monitor=monitor)
        return [{k: r[k] for k in ("kind", "structure_id", "name", "metric", "goal_gy_eq", "value_gy_eq", "met")}
                for r in e.rows]  # fmt: skip

    tumour_default = tumour_ratio if tumour_ratio is not None else pset.ratios.get("tumour", 1.0)
    lo, hi = blood_ppm * (1 - SENSITIVITY_BLOOD), blood_ppm * (1 + SENSITIVITY_BLOOD)
    cases = [
        ("blood_minus", f"blood boron -{SENSITIVITY_BLOOD:.0%}", pset, lo, tumour_ratio),
        ("blood_plus", f"blood boron +{SENSITIVITY_BLOOD:.0%}", pset, hi, tumour_ratio),
        ("tumour_ratio_minus", f"tumour/blood -{SENSITIVITY_TUMOUR_RATIO:g}", pset, blood_ppm,
         max(0.1, tumour_default - SENSITIVITY_TUMOUR_RATIO)),
        ("tumour_ratio_plus", f"tumour/blood +{SENSITIVITY_TUMOUR_RATIO:g}", pset, blood_ppm,
         tumour_default + SENSITIVITY_TUMOUR_RATIO),
    ]  # fmt: skip
    others = [p for p in builtin_sets() if p.set_id != pset.set_id]
    cases += [(f"set:{p.set_id}", p.name, p, blood_ppm, tumour_ratio) for p in others]
    return [{"case": key, "label": label, "rows": rows_for(ps, ppm, tr)} for key, label, ps, ppm, tr in cases]


def evaluate(
    maps: ComponentMaps,
    specs: list[StructureSpec],
    *,
    blood_ppm: float,
    parameter_set_id: str | None,
    prescription: dict[str, Any] | None,
    constraints: list[dict[str, Any]],
    tumour_ratio: float | None = None,
    exposure_mu: float | None = None,
    respect_limits: bool = True,
    uncertainty: dict[str, float] | None = None,
    planned_ppm: float | None = None,
    body: np.ndarray | None = None,
    with_maps: bool = True,
) -> tuple[dict[str, Any], dict[str, np.ndarray]]:
    """整套後處理 → (結果的 JSON, 圖)。圖：`total`、四個加權分量、`physical`、`uncertainty`（照算出來的照射量）。"""
    from .weighting import UNCERTAINTY_DEFAULTS

    pset = find_set(parameter_set_id)
    if pset is None:
        raise ValueError(f"沒有參數組 {parameter_set_id}")
    u = {**UNCERTAINTY_DEFAULTS, **(uncertainty or {})}
    rate = (maps.meta.get("monitor") or {}).get("rate_mu_per_min")
    vox = structure_voxels(maps, specs, pset, tumour_ratio)
    e = ex.solve(vox, blood_ppm, prescription=prescription, constraints=constraints, rate_mu_per_min=rate,
                 respect_limits=respect_limits, fixed_monitor=exposure_mu)  # fmt: skip
    notes: list[str] = []
    transport_ppm = float(maps.meta.get("transport_boron_ppm") or 0.0)
    if transport_ppm > 0 and abs(blood_ppm - transport_ppm) > TRANSPORT_BORON_TOLERANCE * transport_ppm:
        notes.append("血硼跟輸運時放入的硼濃度差超過 25%：熱中子通量的壓低（約 0.5%/ppm）不再可忽略，建議重算輸運")
    fallbacks = sorted({s.tissue for s in specs if s.role != "body" and pset.cbe_for(s.tissue)[1]})
    if fallbacks:
        notes.append(f"參數組 {pset.name} 沒有這些組織的 CBE，用一般正常組織的值：{', '.join(fallbacks)}")
    monitor = e.monitor
    result: dict[str, Any] = {
        "parameter_set": pset.to_wire(),
        "parameter_label": pset.label(),
        "blood_ppm": float(blood_ppm),
        "tumour_ratio": tumour_ratio,
        "exposure": {"monitor": monitor, "minutes": e.minutes, "rate_mu_per_min": rate,
                     "unit": (maps.meta.get("monitor") or {}).get("unit", "MU"),
                     "definition": (maps.meta.get("monitor") or {}).get("definition"),
                     "fixed": exposure_mu is not None,
                     "limiting": e.limiting["name"] if e.limiting else None, "rows": e.rows},  # fmt: skip
        "uncertainty_inputs": u,
        "notes": notes,
    }
    arrays: dict[str, np.ndarray] = {}
    if monitor is None:
        result["structures"] = []
        result["notes"].append("算不出照射量：處方或限制的結構沒有劑量")
        return result, arrays
    result["structures"] = structure_table(maps, specs, pset, blood_ppm, monitor, tumour_ratio=tumour_ratio,
                                           uncertainty=u)  # fmt: skip
    result["correction_table"] = ex.correction_table(
        vox, prescription=prescription, constraints=constraints, planned_ppm=planned_ppm or blood_ppm,
        rate_mu_per_min=rate, respect_limits=respect_limits,
    )  # fmt: skip
    result["sensitivity"] = sensitivity(maps, specs, pset, blood_ppm, monitor, tumour_ratio=tumour_ratio,
                                        prescription=prescription, constraints=constraints)  # fmt: skip
    if with_maps:
        arrays = weighted_maps(maps, specs, pset, blood_ppm, monitor, body=body, tumour_ratio=tumour_ratio,
                               uncertainty=u)  # fmt: skip
        result["max_gy_eq"] = float(np.nanmax(arrays["total"])) if arrays["total"].size else 0.0
    return result, arrays
