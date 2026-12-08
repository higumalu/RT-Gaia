"""導航：錨點（理想通量）劑量的凸組合 → 每條條件的值（API 行程裡即時算，不經過工作）。

錨點的劑量存在工作輸出的 `<anchor>/dose.npy`（計算網格、完整的 CCCS 劑量）；結構遮罩在輸入封包的 `masks.npz`。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np

from . import goals as gl
from . import pareto, sampling
from .package import read_masks, read_result, read_subs


def evaluate(
    work: str | Path, goal_dicts: list[dict[str, Any]], weights: dict[str, float],
    prescription: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:  # fmt: skip
    """`prescription`：條件組的處方（`%Rx` 換成 Gy；舊的工作存的條件可能還是 `%Rx`）。"""
    w = Path(work)
    res = read_result(w / "out")
    anchors = {a["anchor_id"]: a for a in res.get("anchors") or []}
    ids = [k for k, v in weights.items() if v and float(v) > 0]
    unknown = [k for k in ids if k not in anchors or not k.isalnum()]
    if unknown or not ids:
        raise KeyError(f"沒有這些錨點：{', '.join(unknown) or '(空)'}")
    doses = [np.load(w / "out" / anchors[k]["dir"] / "dose.npy") for k in ids]
    d = pareto.combine(doses, [float(weights[k]) for k in ids])
    masks, _structures, grid = read_masks(w / "in")
    voxel_cc = float(np.prod(grid.spacing)) / 1000.0
    goals, _problems = gl.resolve_rx([g for g in (gl.check_goal(x)[0] for x in goal_dicts) if g is not None],
                                     prescription or [])  # fmt: skip
    subs = read_subs(w / "in")

    def peak(m: np.ndarray) -> Any:
        return lambda cc, floor: sampling.peak_near_max(d, m, voxel_cc, cc, floor)

    sd = {
        sid: gl.StructureDoses(doses=sampling.sample_numpy(d, subs[sid]),
                               voxel_cc=sampling.point_cc(subs[sid], voxel_cc),
                               near_max=peak(m) if sampling.coarse(subs[sid]) else None,
                               inner=sampling.inside(sid, masks) if sampling.coarse(subs[sid]) else ())
        if sampling.usable(subs.get(sid))
        else gl.StructureDoses(doses=d[m], voxel_cc=voxel_cc)
        for sid, m in masks.items()
    }
    finite = np.where(np.isfinite(d), d, 0.0)

    def dvc(ref: float) -> float:
        return float((finite >= ref).sum()) * voxel_cc

    results = gl.evaluate(goals, sd, dvc)
    total = sum(float(weights[k]) for k in ids)
    return {
        "weights": {k: float(weights[k]) / total for k in ids},
        "evaluation": results,
        "summary": gl.summary(results, goals),
        "dose_max_gy": float(np.nanmax(d)) if np.isfinite(d).any() else 0.0,
    }
