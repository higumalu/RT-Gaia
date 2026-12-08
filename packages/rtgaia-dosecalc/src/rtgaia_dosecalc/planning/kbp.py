"""知識導向計畫（knowledge-based planning）：從科部過去的計畫預測這個病人每個器官**做得到**的劑量，當成目標。

## 方法（重疊體積直方圖 OVH；Wu et al., Med Phys 2009;36:5497 與 Kazhdan et al. 2009）

器官每個體素到 target 表面的有號距離（target 外為正、裡面為負）。OVH：器官體積的比例 v 在距離 r_v 以內。
離 target 越近的那一部分通常拿到越高的劑量 —— 過去病人 j 的器官，比例 v 那一部分**比這個病人的更靠近 target**
（r_j(v) ≤ r(v)），卻只拿到 D_j(v)，那這個病人至少也做得到 D_j(v)：

    預測 D(v) ＝ min { D_j(v) ： r_j(v) ≤ r(v) }

沒有任何過去病人的幾何比較不利 → 不預測（不外插）。劑量都換成處方的比例（不同處方的計畫可以一起用）；平均劑量
用平均距離做一樣的事。每個預測附「依據幾個病例」與那個病例的編號，可以回頭查。

再加兩個條件（先篩病例，篩完沒有就放寬並註明）：

* **分次**：只比同一類分次的計畫（常規 ≤ 3 Gy／次、大分次、單次到幾次的放射手術 ≥ 8 Gy／次）—— 劑量分佈相對處方
  做得到多好跟物理有關，但不同分次的計畫在器官與 target 之間的取捨不一樣。
* **target 體積**：只用 target 不比這個病例小太多（≥ 80%）的病例 —— target 越大，同樣距離的器官散射越多，拿小
  target 的病例當「做得到」太樂觀。

這是**可達到的下限**的估計（過去最好的那一個），不是平均；一個病例的計畫特別好或特別差都會直接影響 —— 模型
要用同一個部位、同一個科部的計畫，病例越多越可靠。

## 資料

`sample(...)`：一個器官的 `{ovh, dvh, mean_dist_mm, mean_rel, volume_cc}`（`V_POINTS` 上的距離 mm 與處方比例）。
模型 ＝ `{v_points, structures: {TG-263 名稱: [樣本 ＋ case]}}` —— 只有統計數字，沒有影像、輪廓或病人識別。
"""

from __future__ import annotations

from typing import Any

import numpy as np
from scipy.ndimage import distance_transform_edt

V_POINTS = (0.02, 0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 0.95)
"""器官體積的比例：D2% 近似最大值 … D95% 近似最小值。"""
GOAL_POINTS = (0.2, 0.5)
"""做成目標的點（D20%、D50%）＋ 平均劑量。"""
MIN_VOXELS = 10
KBP_NOTE = "kbp"
"""知識導向產生的目標（`note`）：再預測一次時換掉這些、不動使用者自己加的。"""


def signed_distance(target: np.ndarray, spacing: tuple[float, float, float]) -> np.ndarray:
    """(z, y, x) 遮罩 → 每個體素到 target 表面的有號距離 mm（外正內負）。`spacing` 是 (x, y, z)。"""
    samp = (spacing[2], spacing[1], spacing[0])
    outside = distance_transform_edt(~target, sampling=samp)
    inside = distance_transform_edt(target, sampling=samp)
    return np.where(target, -inside, outside).astype(np.float32)


def sample(dist: np.ndarray, dose_rel: np.ndarray | None, voxel_cc: float) -> dict[str, Any] | None:
    """一個器官（體素的距離與處方比例的劑量）→ 樣本；`dose_rel` None ＝ 只算幾何（預測用）。"""
    if dist.size < MIN_VOXELS:
        return None
    v = np.asarray(V_POINTS)
    out: dict[str, Any] = {
        "ovh": [round(float(x), 2) for x in np.quantile(dist, v)],
        "mean_dist_mm": round(float(dist.mean()), 2),
        "volume_cc": round(float(dist.size * voxel_cc), 2),
    }
    if dose_rel is not None:
        # D_v：至少 v 的體積拿到的劑量 ＝ 劑量由高到低第 v 個分位
        out["dvh"] = [round(float(x), 4) for x in np.quantile(dose_rel, 1.0 - v)]
        out["mean_rel"] = round(float(dose_rel.mean()), 4)
    return out


VOLUME_TOLERANCE = 0.8


def regime(rx_gy: float | None, fractions: int | None) -> str | None:
    """分次的類別：`conventional`（≤ 3 Gy／次）、`radiosurgery`（≥ 8 Gy／次）、其他 `hypofractionated`；
    不知道 → None。"""
    if not rx_gy or not fractions:
        return None
    dpf = float(rx_gy) / int(fractions)
    if dpf <= 3.0:
        return "conventional"
    return "radiosurgery" if dpf >= 8.0 else "hypofractionated"


def comparable(
    samples: list[dict[str, Any]], *, target_cc: float | None = None, kind: str | None = None
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """先篩同一類分次、target 不小太多的樣本；篩完沒有就放寬（`basis` 記用了哪些條件）。"""
    basis: dict[str, str] = {}
    out = samples
    if kind is not None:
        same = [s for s in out if s.get("regime") == kind]
        basis["regime"] = "matched" if same else "all"
        out = same or out
    if target_cc:
        big = [s for s in out if (s.get("target_cc") or 0.0) >= VOLUME_TOLERANCE * float(target_cc)]
        basis["volume"] = "matched" if big else "relaxed"
        out = big or out
    return out, basis


def predict(
    samples: list[dict[str, Any]], geom: dict[str, Any], *, target_cc: float | None = None, kind: str | None = None
) -> dict[str, Any]:
    """過去的樣本（有劑量）＋ 這個病人的幾何 → 每個 v 的預測（處方比例）、依據的病例數與病例。"""
    samples, basis = comparable(samples, target_cc=target_cc, kind=kind)
    pts: list[dict[str, Any]] = []
    for i, _v in enumerate(V_POINTS):
        r = geom["ovh"][i]
        ok = [s for s in samples if s["ovh"][i] <= r + 1e-6]
        if not ok:
            pts.append({"v": V_POINTS[i], "rel": None, "n": 0})
            continue
        best = min(ok, key=lambda s: s["dvh"][i])
        pts.append({"v": V_POINTS[i], "rel": best["dvh"][i], "n": len(ok), "case": best.get("case")})
    ok_mean = [s for s in samples if s["mean_dist_mm"] <= geom["mean_dist_mm"] + 1e-6]
    mean = min(ok_mean, key=lambda s: s["mean_rel"]) if ok_mean else None
    return {
        "points": pts,
        "mean": {
            "rel": mean["mean_rel"] if mean else None,
            "n": len(ok_mean),
            "case": mean.get("case") if mean else None,
        },
        "samples": len(samples),
        "basis": basis,
    }


def goals_for(name: str, structure_id: str, pred: dict[str, Any], rx_gy: float) -> list[dict[str, Any]]:
    """預測 → 目標（平均、D20%、D50% ≤ 預測值；優先序 3）。"""
    out = []
    src = "知識導向（{n} 個病例）"
    m = pred["mean"]
    if m["rel"] is not None:
        out.append({"structure": name, "structure_id": structure_id, "metric": "mean", "op": "<=",
                    "value": round(m["rel"] * rx_gy, 2), "unit": "Gy", "role": "objective", "priority": 3,
                    "weight": 1.0, "params": {}, "source": src.format(n=m["n"]), "note": KBP_NOTE})  # fmt: skip
    for p in pred["points"]:
        if p["v"] in GOAL_POINTS and p["rel"] is not None:
            out.append({"structure": name, "structure_id": structure_id, "metric": "dose_at_volume", "op": "<=",
                        "value": round(p["rel"] * rx_gy, 2), "unit": "Gy", "role": "objective", "priority": 3,
                        "weight": 1.0, "params": {"volume": round(p["v"] * 100), "volume_unit": "%"},
                        "source": src.format(n=p["n"]), "note": KBP_NOTE})  # fmt: skip
    return out


def isotropic_grid(lo: np.ndarray, hi: np.ndarray, spacing: float) -> tuple[np.ndarray, tuple[int, int, int]]:
    """世界座標的方塊 → (原點（第一個體素中心）, (nx, ny, nz))。"""
    n = np.maximum(1, np.ceil((hi - lo) / spacing)).astype(int)
    return lo + spacing / 2, (int(n[0]), int(n[1]), int(n[2]))


def centers(origin: np.ndarray, shape: tuple[int, int, int], spacing: float) -> np.ndarray:
    """(nz·ny·nx, 3) 世界座標（z、y、x 的順序攤平，跟 (z, y, x) 陣列一致）。"""
    nx, ny, nz = shape
    kk, jj, ii = np.meshgrid(np.arange(nz), np.arange(ny), np.arange(nx), indexing="ij")
    return origin + np.stack([ii, jj, kk], axis=-1).reshape(-1, 3) * spacing
