"""知識導向計畫（實驗用）的模型：從資料庫裡過去的計畫建模型、對這個病例預測每個器官做得到的劑量。

* **候選病例**（`candidates`）：資料庫裡連得起來的 RTDOSE → RTPLAN → RTSTRUCT → 影像（不含劑量運算的衍生劑量）。
* **建模型**（`kbp` 工作，管理者；`run_kbp`）：每個病例開成資料集（同資料頁開病例的那一套）、結構與劑量取樣到
  3 mm 的等向網格、target（PTV，沒有就 CTV／GTV）的有號距離 → 每個器官（TG-263 名稱）一個樣本
  （`rtgaia_dosecalc.planning.kbp`）。存 `app_setting` 的 `planning_kbp_models`：只有統計數字與病例的序列 UID
  （回頭查用），沒有影像、輪廓或病人識別。
* **預測**（`predict`）：這個病例的結構一樣取樣、算 OVH → 每個器官的預測與建議的目標。
"""

from __future__ import annotations

import asyncio
import datetime as dt
import secrets
from typing import Any

import numpy as np
from rtgaia_dosecalc.planning import goals as gl
from rtgaia_dosecalc.planning import kbp
from rtgaia_dosecalc.planning import templates as tp
from scipy.ndimage import map_coordinates

KIND = "kbp"
SETTINGS_KEY = "planning_kbp_models"
GRID_MM = 3.0
MARGIN_MM = 30.0
MAX_CASES = 200
MAX_OUTSIDE = 0.02
"""器官超過 2% 在劑量網格外 → 這個病例不收這個器官。"""
TARGET_ORDER = ("PTV", "CTV", "GTV")


class KbpError(Exception):
    def __init__(self, code: str, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.code = code
        self.problems = problems


def candidates(index: Any) -> list[dict[str, Any]]:
    """資料庫裡可以拿來建模型的病例（每個 RTDOSE 一列）。"""
    out = []
    for d in index.by_modality("RTDOSE"):
        links = d.links or {}
        plan_uid = links.get("plan_uid")
        if links.get("derived") or not plan_uid or plan_uid not in index.series:
            continue
        plan = index.series[plan_uid]
        rs_uid = (plan.links or {}).get("structure_set_uid")
        img = links.get("image_series_uid")
        if not img or img not in index.series:
            continue
        if not rs_uid:
            # 計畫沒寫參照哪一套結構：影像底下只有一套就用它
            sets = ((index.series[img].links or {}).get("bundle") or {}).get("structure_sets") or []
            rs_uid = sets[0] if len(sets) == 1 else None
        if not rs_uid:
            continue
        out.append({
            "dose_uid": d.series_instance_uid, "plan_uid": plan_uid, "structure_set_uid": rs_uid,
            "image_series_uid": img, "plan_label": links.get("plan_label") or "",
            "prescription_gy": list(links.get("prescription_gy") or []), "patient_id": d.patient_id,
            "fractions": next(iter(plan.refs.get("fractions_planned") or []), None),
            "study_date": d.study_date, "summation_type": links.get("summation_type") or "",
        })  # fmt: skip
    return out


def _structures(items: list[dict[str, Any]], rx_hint: list[float]) -> tuple[list[dict[str, Any]], float | None]:
    """`items`：`{name, grid, offset, block}` → 加上 TG-263 名稱與 target 種類；處方 ＝ 計畫寫的最大值，
    沒有就用 target 名稱裡的劑量。"""
    rows = []
    for it in items:
        name = str(it["name"])
        rows.append({**it, "standard": tp.standard_name(name), "target_kind": tp.target_kind(name),
                     "dose_in_name_gy": gl.dose_from_name(name)})  # fmt: skip
    rx = max([float(x) for x in rx_hint if x], default=0.0)
    if rx <= 0:
        rx = max([float(r["dose_in_name_gy"]) for r in rows if r["target_kind"] and r["dose_in_name_gy"]], default=0.0)
    return rows, (rx or None)


def _targets(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for kind in TARGET_ORDER:
        hit = [r for r in rows if r["target_kind"] == kind]
        if hit:
            return hit
    return []


def _sample_mask(it: dict[str, Any], pts: np.ndarray) -> np.ndarray:
    idx = it["grid"].world_to_index(pts) - np.asarray(it["offset"], dtype=np.float64)
    block = (np.asarray(it["block"]) > 0).astype(np.float32)
    v = map_coordinates(block, [idx[:, 2], idx[:, 1], idx[:, 0]], order=0, mode="constant", cval=0.0, prefilter=False)
    return v > 0.5


def _box(items: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray]:
    lo, hi = np.full(3, np.inf), np.full(3, -np.inf)
    for it in items:
        off = np.asarray(it["offset"], dtype=np.float64)
        size = np.asarray(np.asarray(it["block"]).shape[::-1], dtype=np.float64)
        corners = np.array([[a, b, c] for a in (0, size[0] - 1) for b in (0, size[1] - 1) for c in (0, size[2] - 1)])
        w = it["grid"].index_to_world(corners + off)
        lo, hi = np.minimum(lo, w.min(axis=0)), np.maximum(hi, w.max(axis=0))
    return lo, hi


def features(items: list[dict[str, Any]], rx_hint: list[float], dose: Any = None) -> dict[str, Any]:
    """結構（＋ 劑量取樣函式 `dose(points) → Gy`）→ `{rx_gy, target, structures: {TG-263: 樣本}}`。"""
    rows, rx = _structures(items, rx_hint)
    tg = _targets(rows)
    if not tg:
        raise KbpError("NO_TARGET", ["沒有 target（PTV、CTV 或 GTV）"])
    if dose is not None and not rx:
        raise KbpError("NO_PRESCRIPTION", ["沒有處方劑量（計畫沒寫、target 名稱也沒有）"])
    organs = [r for r in rows if r["standard"] and not r["target_kind"] and r["standard"] != "External"]
    lo, hi = _box(tg + organs)
    origin, shape = kbp.isotropic_grid(lo - MARGIN_MM, hi + MARGIN_MM, GRID_MM)
    pts = kbp.centers(origin, shape, GRID_MM)
    zyx = (shape[2], shape[1], shape[0])
    target = np.zeros(zyx, dtype=bool)
    for t in tg:
        target |= _sample_mask(t, pts).reshape(zyx)
    if not target.any():
        raise KbpError("NO_TARGET", ["target 是空的"])
    dist = kbp.signed_distance(target, (GRID_MM, GRID_MM, GRID_MM))
    dose_rel = None
    if dose is not None:
        dose_rel = (np.asarray(dose(pts), dtype=np.float64) / float(rx)).reshape(zyx)
    voxel_cc = GRID_MM**3 / 1000.0
    out: dict[str, Any] = {}
    partial: list[str] = []
    for r in organs:
        m = _sample_mask(r, pts).reshape(zyx) & ~target
        if dose_rel is not None:
            covered = m & np.isfinite(dose_rel)
            if m.sum() and covered.sum() < (1.0 - MAX_OUTSIDE) * m.sum():
                # 器官有一截在劑量網格外：DVH 不完整，OVH 也會跟預測時的不一樣 → 不收
                partial.append(r["name"])
                continue
            m = covered
        s = kbp.sample(dist[m], dose_rel[m] if dose_rel is not None else None, voxel_cc)
        if s is not None and r["standard"] not in out:
            out[r["standard"]] = {**s, "name": r["name"], "structure_id": r.get("structure_id")}
    target_cc = float(target.sum()) * voxel_cc
    return {"rx_gy": rx, "target": [t["name"] for t in tg], "target_cc": round(target_cc, 2), "structures": out,
            "partial": partial}  # fmt: skip


# ── 訓練用：資料庫的一個病例 ─────────────────────────────────────────────────────


def case_features(index: Any, row: dict[str, Any]) -> dict[str, Any]:
    from .loaders.case import CaseSelection, build_case_dataset

    sel = CaseSelection(image_series_uids=[row["image_series_uid"]], structure_set_uids=[row["structure_set_uid"]],
                        dose_uids=[row["dose_uid"]], plan_uids=[row["plan_uid"]])  # fmt: skip
    ds = build_case_dataset(index, sel)
    dose_series = next((s for s in ds.series if s.kind == "dose"), None)
    if dose_series is None:
        raise KbpError("NO_DOSE", ["劑量讀不到"])
    grids = {s.frame_of_reference_uid: s.grid for s in ds.series if s.kind == "image"}
    items = []
    for st in ds.structures:
        if st.preloaded is None or st.frame_of_reference_uid not in grids:
            continue
        off, _size, block = st.preloaded
        items.append({"name": st.name, "grid": grids[st.frame_of_reference_uid], "offset": off, "block": block})
    if dose_series.frame_of_reference_uid not in grids or not items:
        raise KbpError("NO_STRUCTURES", ["劑量與結構不在同一個空間，或沒有結構"])
    dgrid = dose_series.grid
    vol = np.asarray(dose_series.image(dgrid, 0), dtype=np.float32)

    def dose(pts: np.ndarray) -> np.ndarray:
        idx = dgrid.world_to_index(pts)
        return map_coordinates(vol, [idx[:, 2], idx[:, 1], idx[:, 0]], order=1, mode="constant", cval=np.nan,
                               prefilter=False)  # fmt: skip

    return features(items, list(row.get("prescription_gy") or []), dose)


# ── 存放 ───────────────────────────────────────────────────────────────────────


async def models(app: Any) -> list[dict[str, Any]]:
    doc = await (await app.settings_store_async()).get(SETTINGS_KEY)
    return list((doc or {}).get("items") or [])


async def save_models(app: Any, items: list[dict[str, Any]], user: str) -> None:
    await (await app.settings_store_async()).put(SETTINGS_KEY, {"items": items}, updated_by=user)


def summary(m: dict[str, Any]) -> dict[str, Any]:
    return {
        "model_id": m["model_id"], "name": m["name"], "created_at": m.get("created_at"),
        "created_by": m.get("created_by"), "cases": len(m.get("cases") or []), "skipped": m.get("skipped") or [],
        "structures": {k: len(v) for k, v in (m.get("structures") or {}).items()},
    }  # fmt: skip


def build(rows: list[dict[str, Any]], feats: list[dict[str, Any] | Exception]) -> dict[str, Any]:
    """每個病例的特徵 → 模型（`structures`：TG-263 名稱 → 樣本，每個樣本帶病例的劑量序列 UID）。"""
    structures: dict[str, list[dict[str, Any]]] = {}
    cases, skipped = [], []
    for row, f in zip(rows, feats, strict=True):
        if isinstance(f, Exception):
            skipped.append({"dose_uid": row["dose_uid"], "reason": str(f)})
            continue
        kind = kbp.regime(f["rx_gy"], row.get("fractions"))
        cases.append({"dose_uid": row["dose_uid"], "plan_label": row.get("plan_label") or "", "rx_gy": f["rx_gy"],
                      "fractions": row.get("fractions"), "regime": kind, "target_cc": f["target_cc"]})  # fmt: skip
        keys = ("ovh", "dvh", "mean_dist_mm", "mean_rel", "volume_cc")
        for name, s in f["structures"].items():
            structures.setdefault(name, []).append(
                {k: s[k] for k in keys} | {"case": row["dose_uid"], "target_cc": f["target_cc"], "regime": kind}
            )
    return {"v_points": list(kbp.V_POINTS), "structures": structures, "cases": cases, "skipped": skipped}


async def run_kbp(app: Any, job: Any) -> None:
    from .jobs import TERMINAL

    req = job.request
    index = await app.library_index_async()
    by_uid = {c["dose_uid"]: c for c in candidates(index)}
    rows = [by_uid[u] for u in req["dose_uids"] if u in by_uid]
    if not rows:
        raise RuntimeError("沒有可用的病例")
    feats: list[dict[str, Any] | Exception] = []
    queue = await app.job_queue_async()
    for i, row in enumerate(rows):
        fresh = await queue.get(job.job_id)
        if fresh is not None and fresh.status in TERMINAL:
            return
        try:
            feats.append(await asyncio.to_thread(case_features, index, row))
        except Exception as exc:  # noqa: BLE001 - 一個病例壞掉不擋整個模型，列在 skipped
            feats.append(exc)

        def progress(f: Any, pct: int = int(100 * (i + 1) / len(rows))) -> bool:
            if f.status in TERMINAL:
                return False
            f.phase, f.percent = "cases", min(99, pct)
            return True

        await app.mutate_job(job.job_id, progress)
    model = build(rows, feats)
    if not model["cases"]:
        raise RuntimeError("每個病例都不能用：" + "；".join(s["reason"] for s in model["skipped"][:5]))
    model.update(model_id=req["model_id"], name=req["name"], created_by=job.requested_by,
                 created_at=dt.datetime.now(dt.UTC).isoformat(timespec="seconds"))  # fmt: skip
    items = [m for m in await models(app) if m["model_id"] != model["model_id"]]
    await save_models(app, [*items, model], job.requested_by or "")
    job.result = {**job.result, "kbp": summary(model)}


def new_model_id() -> str:
    return f"kbp_{secrets.token_hex(6)}"


# ── 預測：這個病例 ─────────────────────────────────────────────────────────────


def session_items(session: Any) -> list[dict[str, Any]]:
    out = []
    for row in session.structure_list():
        st = session.structure(row["structure_id"], None)
        out.append({"name": st.name, "structure_id": st.structure_id,
                    "grid": session.mask_grid_for(st.frame_of_reference_uid).grid,
                    "offset": tuple(int(v) for v in st.offset_ijk), "block": st.block})  # fmt: skip
    return out


def predict(
    model: dict[str, Any], items: list[dict[str, Any]], rx_gy: float, fractions: int | None = None
) -> dict[str, Any]:  # fmt: skip
    f = features(items, [rx_gy])
    kind = kbp.regime(rx_gy, fractions)
    out = []
    goals: list[dict[str, Any]] = []
    for name, geom in f["structures"].items():
        samples = (model.get("structures") or {}).get(name) or []
        if not samples:
            out.append({"standard": name, "name": geom["name"], "structure_id": geom["structure_id"],
                        "samples": 0, "points": [], "mean": None})  # fmt: skip
            continue
        p = kbp.predict(samples, geom, target_cc=f["target_cc"], kind=kind)
        out.append({"standard": name, "name": geom["name"], "structure_id": geom["structure_id"],
                    "samples": len(samples), "used": p["samples"], "basis": p["basis"], "ovh": geom["ovh"],
                    "mean_dist_mm": geom["mean_dist_mm"],
                    "points": [{**x, "gy": round(x["rel"] * rx_gy, 2) if x["rel"] is not None else None}
                               for x in p["points"]],
                    "mean": {**p["mean"], "gy": round(p["mean"]["rel"] * rx_gy, 2) if p["mean"]["rel"] is not None
                             else None}})  # fmt: skip
        goals += kbp.goals_for(geom["name"], geom["structure_id"], p, rx_gy)
    checked = []
    for g in goals:
        goal, _why = gl.check_goal(g)
        if goal is not None:
            checked.append(goal.to_wire())
    return {"rx_gy": rx_gy, "target": f["target"], "target_cc": f["target_cc"], "regime": kind, "structures": out,
            "goals": checked}  # fmt: skip
