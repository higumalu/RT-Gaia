"""BNCT（研究用）在 API 這一層的工作：計畫的檢查、從病例準備計算封包、`bnct` job、重算後處理。

* **計畫**（`check_plan`）：target 與其他結構（組織類別、組織／血比）、射束（等中心 ＋ 進皮膚的點或機架／床角、開口、
  準直器到皮膚的距離）、射源、輸運引擎、血硼（時間序列與處理方式）、腫瘤比（參數組的預設、PET 的 T/N 或固定值）、
  參數組、處方與限制、照射量。存在病例的 `planning_item`（種類 `bnct`），格式就是這裡的輸出。
* **準備**（API 行程，`prepare`）：計算網格（CT 方向、身體範圍 ＋ 10 mm）、網格上的 CT 與結構遮罩、射束方向與
  進皮膚的點 → `RTGAIA_DATA_DIR/bnct/<job>/in`。
* **執行**（worker，`run_bnct`）：子行程 `python -m rtgaia_dosecalc.bnct.run`（輸運 → 後處理）。
* **重算**（API，`reevaluate`）：照射當天的血硼、換參數組、改照射量 → 只重跑後處理（讀輸運的分量圖），秒級。

座標：介面給的點（十字線）是 primary 的世界座標；這裡換到 CT 的空間（通常就是 primary）。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_dosecalc.bnct import boron as bo
from rtgaia_dosecalc.bnct import component_maps as cm
from rtgaia_dosecalc.bnct import exposure as ex
from rtgaia_dosecalc.bnct import weighting as wt
from rtgaia_geom import Grid

from .blobs import blob_root
from .dosecalc_jobs import PrepareError

KIND = "bnct"
DEFAULT_APERTURE_MM = 120.0
DEFAULT_GAP_MM = 50.0
DEFAULT_CALC_SPACING_MM = 4.0
CALC_SPACINGS = (2.0, 2.5, 3.0, 4.0, 5.0)
MAX_STRUCTURES = 40
MAX_CONSTRAINTS = 40
PROGRESS_EVERY_SECONDS = 1.0
TUMOUR_RATIO_SOURCES = ("parameter_set", "pet", "fixed")


def work_root() -> Path:
    return blob_root().parent / "bnct"


def new_work_dir(job_id: str) -> Path:
    return work_root() / job_id


def _num(v: Any, what: str, lo: float, hi: float, problems: list[str]) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        problems.append(f"{what} 要是數字")
        return None
    if not lo <= f <= hi:
        problems.append(f"{what} 要在 {lo:g}–{hi:g}")
        return None
    return f


def _point(v: Any, what: str, problems: list[str]) -> list[float] | None:
    if v is None:
        return None
    if not isinstance(v, (list, tuple)) or len(v) != 3:
        problems.append(f"{what} 要是三個數字（LPS mm）")
        return None
    try:
        p = [float(x) for x in v]
    except (TypeError, ValueError):
        problems.append(f"{what} 要是三個數字（LPS mm）")
        return None
    if not all(np.isfinite(p)) or max(abs(x) for x in p) > 1e5:
        problems.append(f"{what} 超出範圍")
        return None
    return p


def check_plan(body: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """BNCT 計畫（API 的 JSON）→ 正規化的形狀；不合格的全部列出。"""
    if not isinstance(body, dict):
        return None, ["BNCT 計畫的格式不對"]
    problems: list[str] = []
    target = str(body.get("target_structure_id") or "")
    if not target:
        problems.append("要選 target")
    structures = []
    raw = body.get("structures") or []
    if not isinstance(raw, list) or len(raw) > MAX_STRUCTURES:
        return None, [f"結構最多 {MAX_STRUCTURES} 個"]
    for s in raw:
        if not isinstance(s, dict) or not s.get("structure_id"):
            problems.append("結構缺 structure_id")
            continue
        tissue = str(s.get("tissue") or "normal")
        if tissue not in bo.TISSUES:
            problems.append(f"組織類別要是 {', '.join(bo.TISSUES)}")
            continue
        ratio = s.get("ratio")
        if ratio not in (None, ""):
            ratio = _num(ratio, "組織／血比", 0.01, 50, problems)
        else:
            ratio = None
        structures.append({"structure_id": str(s["structure_id"]), "tissue": tissue, "ratio": ratio})
    b = body.get("beam") or {}
    if not isinstance(b, dict):
        return None, ["射束的格式不對"]
    mode = str(b.get("mode") or "entry")
    if mode not in ("entry", "angles"):
        problems.append("射束方向要用 entry（進皮膚的點）或 angles（機架與床角）")
    beam: dict[str, Any] = {
        "mode": mode,
        "isocentre_lps": _point(b.get("isocentre_lps"), "等中心", problems),
        "entry_lps": _point(b.get("entry_lps"), "進皮膚的點", problems),
        "gantry_deg": _num(b.get("gantry_deg", 0.0), "機架角", -360, 360, problems),
        "couch_deg": _num(b.get("couch_deg", 0.0), "床角", -360, 360, problems),
        "aperture_mm": _num(b.get("aperture_mm", DEFAULT_APERTURE_MM), "開口直徑（mm）", 20, 300, problems),
        "gap_mm": _num(b.get("gap_mm", DEFAULT_GAP_MM), "準直器到皮膚的距離（mm）", 0, 500, problems),
    }
    if mode == "entry" and beam["entry_lps"] is None:
        problems.append("用進皮膚的點定方向時要給那個點")
    engine = str(body.get("engine") or "synthetic")
    if engine not in ("synthetic", "g4bnct"):
        problems.append("輸運引擎要是 synthetic 或 g4bnct")
    source_id = str(body.get("source_id") or cm.DEMO_SOURCE_ID)[:80]
    boron, why = bo.check_settings(body.get("boron"))
    problems += why
    tumour_in = body.get("tumour") or {}
    tsrc = str(tumour_in.get("ratio_source") or "parameter_set")
    tumour: dict[str, Any] = {"ratio_source": tsrc, "pet_tn": None, "pet_reference": "", "reference_ratio": 1.0,
                              "fixed_ratio": None, "ratio": None}  # fmt: skip
    if tsrc not in TUMOUR_RATIO_SOURCES:
        problems.append("腫瘤比的來源要是 parameter_set、pet 或 fixed")
    elif tsrc == "pet":
        tn = _num(tumour_in.get("pet_tn"), "PET 的 T/N", 0.1, 50, problems)
        ref = _num(tumour_in.get("reference_ratio", 1.0), "參考區的組織／血比", 0.01, 50, problems)
        where = str(tumour_in.get("pet_reference") or "")[:120]
        tumour.update({"pet_tn": tn, "reference_ratio": ref, "pet_reference": where})
        if tn is not None and ref is not None:
            tumour["ratio"] = bo.tumour_ratio_from_pet(tn, ref)
    elif tsrc == "fixed":
        fx = _num(tumour_in.get("fixed_ratio"), "腫瘤／血比", 0.01, 50, problems)
        tumour.update({"fixed_ratio": fx, "ratio": fx})
    pset_id = str(body.get("parameter_set_id") or wt.DEFAULT_SET_ID)
    if wt.find_set(pset_id) is None:
        problems.append(f"沒有參數組 {pset_id}")
    rx = body.get("prescription")
    prescription = None
    if rx:
        if not isinstance(rx, dict) or not rx.get("structure_id"):
            problems.append("處方要有結構")
        elif not ex.check_metric(str(rx.get("metric") or "")):
            problems.append("處方的指標要是 max、mean、min 或 dXX（例：d80）")
        else:
            dose = _num(rx.get("dose_gy_eq"), "處方劑量（Gy-Eq）", 0.1, 200, problems)
            prescription = {"structure_id": str(rx["structure_id"]), "metric": str(rx["metric"]), "dose_gy_eq": dose}
    constraints = []
    raw_c = body.get("constraints") or []
    if not isinstance(raw_c, list) or len(raw_c) > MAX_CONSTRAINTS:
        return None, [f"限制最多 {MAX_CONSTRAINTS} 條"]
    for c in raw_c:
        if not isinstance(c, dict) or not c.get("structure_id"):
            problems.append("限制要有結構")
            continue
        if not ex.check_metric(str(c.get("metric") or "")):
            problems.append("限制的指標要是 max、mean、min 或 dXX")
            continue
        lim = _num(c.get("limit_gy_eq"), "限制劑量（Gy-Eq）", 0.01, 200, problems)
        constraints.append({"structure_id": str(c["structure_id"]), "metric": str(c["metric"]), "limit_gy_eq": lim})
    if not prescription and not constraints and body.get("exposure_mu") in (None, ""):
        problems.append("要有處方、限制或照射量其中之一")
    exposure_mu = body.get("exposure_mu")
    exposure_mu = None if exposure_mu in (None, "") else _num(exposure_mu, "照射量（MU）", 0.001, 1e7, problems)
    spacing = _num(body.get("calc_spacing_mm", DEFAULT_CALC_SPACING_MM), "計算網格（mm）", 2, 5, problems)
    if spacing is not None and spacing not in CALC_SPACINGS:
        problems.append(f"計算網格要是 {', '.join(f'{v:g}' for v in CALC_SPACINGS)} mm")
    unc, why = wt.check_uncertainty(body.get("uncertainty"))
    problems += why
    if problems:
        return None, problems
    assert boron is not None
    return {
        "target_structure_id": target,
        "structures": structures,
        "beam": beam,
        "engine": engine,
        "source_id": source_id,
        "boron": boron.to_wire(),
        "tumour": tumour,
        "parameter_set_id": pset_id,
        "prescription": prescription,
        "constraints": constraints,
        "respect_limits": bool(body.get("respect_limits", True)),
        "exposure_mu": exposure_mu,
        "calc_spacing_mm": spacing,
        "uncertainty": {k: v for k, v in unc.items() if v != wt.UNCERTAINTY_DEFAULTS[k]},
    }, []


# ── 準備 ──────────────────────────────────────────────────────────────────────


def structure_context(session: Any) -> list[dict[str, Any]]:
    """結構 ＋ 猜的組織類別（介面可改）。"""
    from . import planning

    return [{**r, "tissue": bo.tissue_of(r["name"], r["roi_type"])} for r in planning.structure_rows(session)]


def _geometry(session: Any, plan: dict[str, Any], spacing: float) -> dict[str, Any]:
    """計算網格、網格上的 CT、身體與結構的遮罩（共用：準備與方向建議）。"""
    from rtgaia_dosecalc.planning import templates as tp

    from .dose_ops import resample_onto
    from .planning_jobs import _ct_for, _to_primary, calc_grid, rasterize

    ct = _ct_for(session, None)
    if ct is None:
        raise PrepareError("NO_CT", ["病例裡沒有 CT（劑量要在 CT 上算）"])
    for_uid = ct.frame_of_reference_uid
    rows = {s["structure_id"]: s for s in session.structure_list()}
    target = plan["target_structure_id"]
    ids = [target, *(s["structure_id"] for s in plan["structures"])]
    if plan.get("prescription"):
        ids.append(plan["prescription"]["structure_id"])
    ids = list(dict.fromkeys([*ids, *(c["structure_id"] for c in plan.get("constraints") or [])]))
    missing = [sid for sid in ids if sid not in rows]
    if missing:
        raise PrepareError("NO_STRUCTURE", [f"看不到結構 {', '.join(missing)}"])
    body_id = next((sid for sid, s in rows.items() if tp.standard_name(str(s.get("name") or "")) == "External"), None)
    hu_ct = np.asarray(ct.image(ct.grid, 0), dtype=np.float32)
    bmask_ct = rasterize(session, body_id, ct.grid, for_uid) if body_id else hu_ct > -400.0
    if not bmask_ct.any():
        raise PrepareError("NO_BODY", ["找不到身體的範圍"])
    kk, jj, ii = np.nonzero(bmask_ct)
    corners = ct.grid.index_to_world(np.array([[ii.min(), jj.min(), kk.min()], [ii.max(), jj.max(), kk.max()]], float))
    grid = calc_grid(ct, (corners.min(axis=0), corners.max(axis=0)), spacing)
    eye = np.eye(4)
    hu = np.nan_to_num(resample_onto(hu_ct, ct.grid, eye, grid, eye), nan=-1000.0).astype(np.float32)
    masks = {sid: rasterize(session, sid, grid, for_uid) for sid in ids}
    body = rasterize(session, body_id, grid, for_uid) if body_id else hu > -400.0
    empty = [rows[sid]["name"] for sid in ids if not masks[sid].any()]
    if empty:
        raise PrepareError("EMPTY_STRUCTURE", [f"{n}：在計算網格裡是空的" for n in empty])
    return {"ct": ct, "grid": grid, "hu": hu, "masks": masks, "body": body, "rows": rows, "body_id": body_id,
            "to_ct": np.linalg.inv(_to_primary(session, for_uid))}  # fmt: skip


def _to_ct(m: np.ndarray, p: list[float] | None) -> np.ndarray | None:
    if p is None:
        return None
    return (m @ np.array([*p, 1.0]))[:3]


def resolve_beam(plan: dict[str, Any], geo: dict[str, Any]) -> dict[str, Any]:
    """射束 → 等中心、方向（射源 → 病人）、進皮膚的點（從等中心往射源找身體最外面的點），都在 CT 的空間。"""
    from rtgaia_dosecalc.bnct.forward import entry_point
    from rtgaia_dosecalc.planning.electron import beam_direction

    b = plan["beam"]
    grid, target = geo["grid"], geo["masks"][plan["target_structure_id"]]
    iso = _to_ct(geo["to_ct"], b.get("isocentre_lps"))
    if iso is None:
        kk, jj, ii = np.nonzero(target)
        iso = grid.index_to_world(np.array([[ii.mean(), jj.mean(), kk.mean()]]))[0]
    if b["mode"] == "entry":
        picked = _to_ct(geo["to_ct"], b["entry_lps"])
        assert picked is not None
        v = iso - picked
        if float(np.linalg.norm(v)) < 1.0:
            raise PrepareError("BAD_BEAM", ["進皮膚的點跟等中心太近，定不出方向"])
        u = v / np.linalg.norm(v)
    else:
        u = beam_direction(float(b["gantry_deg"]), 0.0, float(b["couch_deg"]), "HFS")
        picked = None
    entry, depth = entry_point(geo["body"], grid, iso, u)
    if depth <= 0:
        raise PrepareError("BAD_BEAM", ["等中心不在身體裡：找不到進皮膚的點"])
    return {**b, "isocentre_lps": [float(x) for x in iso], "direction_lps": [float(x) for x in u],
            "entry_lps": [float(x) for x in entry], "picked_entry_lps": None if picked is None else
            [float(x) for x in picked], "depth_mm": depth}  # fmt: skip


def prepare(session: Any, plan: dict[str, Any], work: Path) -> dict[str, Any]:
    """計算封包寫到 `work/in`；回摘要。"""
    geo = _geometry(session, plan, float(plan.get("calc_spacing_mm") or DEFAULT_CALC_SPACING_MM))
    beam = resolve_beam(plan, geo)
    rows = geo["rows"]
    tissues = {s["structure_id"]: s for s in plan["structures"]}
    ctx = {r["structure_id"]: r for r in structure_context(session)}
    target = plan["target_structure_id"]
    structures = []
    for sid in geo["masks"]:
        given = tissues.get(sid) or {}
        tissue = given.get("tissue") or ("tumour" if sid == target else ctx.get(sid, {}).get("tissue", "normal"))
        structures.append({"structure_id": sid, "name": str(rows[sid].get("name") or sid), "tissue": tissue,
                           "ratio": given.get("ratio"), "role": "target" if sid == target else "oar"})  # fmt: skip
    resolved = {**plan, "beam": beam}
    doc = {"plan": resolved, "structures": structures, "grid": geo["grid"].to_wire()}
    inp = work / "in"
    inp.mkdir(parents=True, exist_ok=True)
    np.save(inp / "ct_hu.npy", geo["hu"])
    np.savez_compressed(inp / "masks.npz", __body__=geo["body"], **geo["masks"])
    (inp / "input.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return {
        "ct_series_id": geo["ct"].series_id,
        "frame_of_reference_uid": geo["ct"].frame_of_reference_uid,
        "target": str(rows[target].get("name") or target),
        "structures": [{k: s[k] for k in ("structure_id", "name", "tissue", "role")} for s in structures],
        "beam": beam,
        "engine": plan["engine"],
        "source_id": plan["source_id"],
        "demo": plan["engine"] == "synthetic" or plan["source_id"].startswith("demo"),
        "parameter_set_id": plan["parameter_set_id"],
        "calc_grid": geo["grid"].to_wire(),
        "body_structure": geo["body_id"],
    }


def directions(session: Any, plan: dict[str, Any], keep: int = 8) -> dict[str, Any]:
    """候選射束方向的排序（快速估計，5 mm 網格）。"""
    from rtgaia_dosecalc.bnct.forward import rank_directions

    geo = _geometry(session, plan, 5.0)
    target = plan["target_structure_id"]
    oars = {str(geo["rows"][sid].get("name") or sid): m for sid, m in geo["masks"].items() if sid != target}
    extra = []
    if plan["beam"]["mode"] == "entry" and plan["beam"].get("entry_lps"):
        try:
            extra.append(np.asarray(resolve_beam(plan, geo)["direction_lps"]))
        except PrepareError:
            pass
    ranked = rank_directions(geo["hu"], geo["grid"], geo["masks"][target], oars,
                             aperture_mm=float(plan["beam"]["aperture_mm"]), gap_mm=float(plan["beam"]["gap_mm"]),
                             body=geo["body"], extra_directions=extra, keep=keep)  # fmt: skip
    # 回到 primary 的座標（介面用）
    back = np.linalg.inv(geo["to_ct"])
    for r in ranked:
        for k in ("entry_lps", "isocentre_lps"):
            r[k] = [float(x) for x in (back @ np.array([*r[k], 1.0]))[:3]]
        r["direction_lps"] = [float(x) for x in back[:3, :3] @ np.asarray(r["direction_lps"])]
    return {"candidates": ranked}


# ── 執行（worker）─────────────────────────────────────────────────────────────


async def run_bnct(app: Any, job: Any) -> None:
    from .jobs import TERMINAL

    work = Path(job.request["work_dir"])
    out = work / "out"
    if out.exists():
        shutil.rmtree(out)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "rtgaia_dosecalc.bnct.run", "--input", str(work / "in"), "--output", str(out),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=dict(os.environ),
    )  # fmt: skip
    last: tuple[str, float] | None = None
    queue = await app.job_queue_async()
    try:
        while True:
            try:
                await asyncio.wait_for(proc.wait(), timeout=PROGRESS_EVERY_SECONDS)
                break
            except TimeoutError:
                pass
            fresh = await queue.get(job.job_id)
            if fresh is not None and fresh.status in TERMINAL:
                proc.kill()
                await proc.wait()
                return
            try:
                p = json.loads((out / "progress.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            key = (str(p.get("phase")), float(p.get("percent") or 0))
            if key == last:
                continue
            last = key

            def progress(f: Any, k: tuple[str, float] = key) -> bool:
                if f.status in TERMINAL:
                    return False
                f.phase, f.percent = k[0][:32], int(min(99, k[1]))
                return True

            await app.mutate_job(job.job_id, progress)
            push = {"jobId": job.job_id, "phase": key[0][:32], "percent": int(min(99, key[1]))}
            await app.notify_case(job.case_id, "job.progress", push)
    except asyncio.CancelledError:
        proc.kill()
        raise
    stderr = (await proc.stderr.read()).decode("utf-8", "replace")[-2000:] if proc.stderr else ""
    if proc.returncode != 0:
        err = out / "error.json"
        message = json.loads(err.read_text(encoding="utf-8")).get("message") if err.exists() else stderr
        raise RuntimeError(f"BNCT 計算失敗：{message or f'exit {proc.returncode}'}")
    result = json.loads((out / "result.json").read_text(encoding="utf-8"))
    job.result = {**job.result, "bnct": compact(result)}


def compact(result: dict[str, Any]) -> dict[str, Any]:
    """存在工作列裡的摘要（不含 DVH、修正表、敏感度；完整的在結果目錄）。"""
    return {
        "exposure": result.get("exposure"),
        "blood_ppm": result.get("blood_ppm"),
        "boron": {k: (result.get("boron") or {}).get(k) for k in ("ppm", "method", "notes", "scale")},
        "parameter_label": result.get("parameter_label"),
        "structures": [{k: v for k, v in s.items() if k != "dvh"} for s in result.get("structures") or []],
        "notes": result.get("notes") or [],
        "transport": result.get("transport"),
        "max_gy_eq": result.get("max_gy_eq"),
        "seconds": result.get("seconds"),
    }


# ── 讀結果、重算 ───────────────────────────────────────────────────────────────


def read_input(job: Any) -> dict[str, Any]:
    return json.loads((Path(job.request["work_dir"]) / "in" / "input.json").read_text(encoding="utf-8"))


def read_result(job: Any) -> dict[str, Any]:
    return json.loads((Path(job.request["work_dir"]) / "out" / "result.json").read_text(encoding="utf-8"))


def read_maps(job: Any) -> dict[str, np.ndarray]:
    with np.load(Path(job.request["work_dir"]) / "out" / "maps.npz") as z:
        return {k: np.asarray(z[k]) for k in z.files}


def calc_grid_of(job: Any) -> Grid:
    return Grid.from_wire(read_input(job)["grid"])


OVERRIDE_KEYS = ("boron", "blood_ppm_override", "parameter_set_id", "exposure_mu", "tumour", "respect_limits",
                 "prescription", "constraints", "uncertainty")  # fmt: skip


def check_overrides(body: Any, base_plan: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
    """重算的覆寫（當天的血硼、換參數組、改照射量…）→ 照計畫的規則檢查過的欄位。"""
    if not isinstance(body, dict):
        return None, ["重算的格式不對"]
    problems: list[str] = []
    merged = {**base_plan, **{k: body[k] for k in OVERRIDE_KEYS if k in body and k != "blood_ppm_override"}}
    if "exposure_mu" in body and body["exposure_mu"] in (None, ""):
        merged["exposure_mu"] = None
    checked, why = check_plan(merged)
    if checked is None:
        return None, why
    out = {k: checked[k] for k in OVERRIDE_KEYS if k in checked}
    if body.get("blood_ppm_override") not in (None, ""):
        v = _num(body["blood_ppm_override"], "當天的血硼（ppm）", 0.1, 500, problems)
        out["blood_ppm_override"] = v
    if problems:
        return None, problems
    return out, []


def reevaluate(job: Any, overrides: dict[str, Any], *, with_maps: bool) -> tuple[dict[str, Any], dict[str, Any]]:
    """只重跑後處理（讀輸運的分量圖）。"""
    from rtgaia_dosecalc.bnct.run import postprocess, read_masks

    work = Path(job.request["work_dir"])
    doc = read_input(job)
    maps = cm.read(work / "out" / "transport")
    masks = read_masks(work / "in" / "masks.npz")
    return postprocess(doc, maps, masks, overrides, with_maps=with_maps)
