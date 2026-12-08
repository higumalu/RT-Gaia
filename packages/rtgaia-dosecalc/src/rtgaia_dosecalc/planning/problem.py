"""從結構與條件組出最佳化問題：最佳化的體素（VOI）、每個結構在 VOI 裡的列、懲罰項、正常組織項。

* VOI ＝ 條件用到的結構 ∪ target ∪ 身體（正常組織項）。身體：病例的 External／BODY；沒有就用密度 > 0.2 g/cm³ 的體素。
* 多個劑量階（SIB）：低劑量 target 的「上限」類條件（最大、D_v ≤）只套在離更高劑量 target `SIB_MARGIN_MM` 以外的部分
  —— 不然 PTV54 的 Dmax ≤ 57.8 Gy 跟裡面的 PTV70 本身就衝突。
* 正常組織項：身體裡 target 外面的體素，上限隨離最近 target 的距離下降（`objectives.nto_limits`），處方用最高的。
* 結構有子取樣點（`subs`，見 `sampling`）就在點上評估條件（跟檢視器的 DVH 一致）；內插用到的鄰居體素也放進 VOI。
  抽樣過的大結構（身體）的最大劑量項例外：用每個體素中心（見 `sampling`）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
from scipy.ndimage import distance_transform_edt

from . import goals as gl
from . import objectives as ob
from . import sampling

SIB_MARGIN_MM = 5.0
BODY_DENSITY = 0.2


@dataclass
class Prepared:
    voi: np.ndarray
    rows: dict[str, Any]
    terms: list[ob.Term]
    target_rows: Any
    rx_gy: float
    notes: list[str] = field(default_factory=list)
    samplers: dict[str, sampling.Sampler] = field(default_factory=dict)


def goal_terms(g: gl.Goal, rows: Any, sampler: sampling.Sampler | None, voxel_cc: float) -> list[ob.Term]:
    """一條條件的懲罰項：有子取樣點就在點上（點數、每點的體積），沒有就在體素中心。"""
    if sampler is None:
        return ob.terms_for(g, rows, int(rows.size), voxel_cc)
    terms = ob.terms_for(g, rows, sampler.n, sampler.point_cc)
    for t in terms:
        t.sampler = sampler
    return terms


def build(
    goals: list[gl.Goal], masks: dict[str, np.ndarray], prescription: list[dict[str, Any]], *,
    spacing: tuple[float, ...], rho: np.ndarray, body_id: str | None = None, nto: dict[str, Any] | None = None,
    subs: dict[str, np.ndarray] | None = None,
) -> Prepared:  # fmt: skip
    """`masks`：structure_id → (nz, ny, nx) bool（計算網格）；`spacing` 是 (x, y, z) mm；
    `subs`：子取樣點（`sampling`）。"""
    import cupy as cp

    notes: list[str] = []
    voxel_cc = float(np.prod(spacing)) / 1000.0
    rx = {p["structure_id"]: float(p["dose_gy"]) for p in prescription if p.get("dose_gy")}
    rx_max = max(rx.values(), default=0.0)
    if body_id and body_id in masks:
        body = masks[body_id]
    else:
        body = rho > BODY_DENSITY
        notes.append("沒有身體的結構：正常組織用密度 > 0.2 g/cm³ 的體素")
    targets = np.zeros_like(body)
    for sid in rx:
        if sid in masks:
            targets |= masks[sid]
    used = (
        {g.structure_id for g in goals if g.structure_id in masks}
        | set(rx)
        | ({body_id} if body_id in masks else set())
    )
    union = body.copy()
    for sid in used:
        union |= masks[sid]
    subs = subs or {}
    sampled = [sid for sid in used if sampling.usable(subs.get(sid))]
    for sid in sampled:
        union |= sampling.neighbours(subs[sid], union.shape)
    voi = np.flatnonzero(union.ravel()).astype(np.int64)
    pos = -np.ones(union.size, dtype=np.int64)
    pos[voi] = np.arange(len(voi))
    sp_zyx = (spacing[2], spacing[1], spacing[0])
    # SIB：每個 target 離更高劑量 target 的距離
    higher_far: dict[str, np.ndarray] = {}
    for sid, dose in rx.items():
        hi = np.zeros_like(body)
        for o, od in rx.items():
            if od > dose + 1e-6 and o in masks:
                hi |= masks[o]
        if hi.any() and sid in masks:
            dist = distance_transform_edt(~hi, sampling=sp_zyx)
            higher_far[sid] = masks[sid] & (dist > SIB_MARGIN_MM)
    rows: dict[str, Any] = {}
    for sid in used:
        rows[sid] = cp.asarray(pos[np.flatnonzero(masks[sid].ravel())].astype(np.int32))
    samplers = {sid: sampling.build(subs[sid], pos, len(voi), voxel_cc, union.shape) for sid in sampled}
    for sid in sampled:
        if sampling.coarse(subs[sid]):
            samplers[sid].peak = sampling.Peak(mask=masks[sid], voi=voi, voxel_cc=voxel_cc,
                                               inner=sampling.inside(sid, {o: masks[o] for o in used}))  # fmt: skip
    terms: list[ob.Term] = []
    for g in goals:
        if g.structure_id not in masks:
            if g.structure_id:
                notes.append(f"{g.structure}：結構不在計算網格裡，這條沒有最佳化")
            continue
        r = rows[g.structure_id]
        smp = samplers.get(g.structure_id)
        if smp is not None and smp.peak is not None and g.metric == "max":
            smp = None  # 抽樣過的大結構：熱點會落在點之間，最大劑量項用每個體素中心
        if g.structure_id in higher_far and (g.op == "<=" and g.metric in ("max", "dose_at_volume", "volume_at_dose")):
            far = higher_far[g.structure_id]
            r = cp.asarray(pos[np.flatnonzero(far.ravel())].astype(np.int32))
            if smp is not None:
                smp = smp.subset(far.ravel()[smp.home_flat])
        terms += goal_terms(g, r, smp, voxel_cc)
        if g.metric in ob.NOT_OPTIMIZED:
            notes.append(f"{g.label()}：只評估，不直接最佳化")
    opts = {**ob.NTO_DEFAULT, **(nto or {})}
    if opts.get("enabled", True) and rx_max > 0 and targets.any():
        dist = distance_transform_edt(~targets, sampling=sp_zyx)
        tissue = body & ~targets
        idx = np.flatnonzero(tissue.ravel())
        lim = ob.nto_limits(dist.ravel()[idx], rx_max, opts)
        terms.append(ob.Term(kind="nto", rows=cp.asarray(pos[idx].astype(np.int32)), dose=rx_max, weight=ob.NTO_WEIGHT,
                             role="objective", limit=cp.asarray(lim), label="normal tissue"))  # fmt: skip
    target_rows = cp.asarray(pos[np.flatnonzero(targets.ravel())].astype(np.int32)) if targets.any() else None
    return Prepared(voi=voi, rows=rows, terms=terms, target_rows=target_rows, rx_gy=rx_max, notes=notes,
                    samplers=samplers)
