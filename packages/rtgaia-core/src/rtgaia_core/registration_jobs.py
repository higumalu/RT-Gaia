"""配準工作：從病例準備封包 → `registration` job → 工作子行程（`python -m rtgaia_core.registration_jobs run`）→
結果（剛性矩陣的提議、形變的位移場與品質指標）等使用者接受。

* **準備**（API 行程，`prepare`）：fixed、moving 的體素與網格，起點（目前的對位或質心對齊），區域（身體或一個結構，
  在 fixed 的網格上），兩邊都有的地標對。封包寫到 `RTGAIA_DATA_DIR/registration/<job>/in`。
* **執行**（worker，`run_registration`）：子行程呼叫配準引擎（`registration.engine`，GPU 優先）；每秒讀
  `progress.json` 寫回進度；工作在別處結束（取消）就把子行程殺掉。
  - 剛性：互資訊、6 個自由度 → A（moving → fixed）。
  - 形變：先剛性（或沿用目前的對位），再在 fixed 範圍的工作網格（預設 2.5 mm，有區域時裁到區域外擴
    `REGION_MARGIN_MM`）上做形變；moving 先照 A 重取樣到工作網格。結果 `dvf.npy`（u，見 `registration_map`）。
  - 品質：互資訊值、HU 均方根差（前／後）、最大位移、Jacobian（最小、≤ 0 的比例）、地標的 TRE（前／剛性／形變）。
* **接受**（API，`routes_registration`）：剛性換成病例的對位（`source: auto`）；形變存成病例的配準（位移場複製到
  `registrations/`），之後傳結構、搬劑量、劑量計算都用它。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_geom import Grid

KIND = "registration"
TYPES = ("rigid", "deformable")
STARTS = ("current", "moments")
RIGID_MODES = ("run", "current")
"""形變前的剛性：`run` 先跑一次剛性配準（從 `start` 開始）；`current` 直接用目前的對位。"""
DEFAULT_GRID_MM = 2.5
GRID_MM_RANGE = (1.0, 8.0)
MAX_WORK_VOXELS = 12_000_000
REGION_MARGIN_MM = 20.0
COVERAGE_MARGIN_MM = 5.0
"""形變只比對 moving 有拍到的地方、再往內縮這麼多（約 MIND 描述子在 1.5 mm 網格上看得到的距離）：拍到的範圍外
填的是常數，在 moving 裡是一條很強的邊、fixed 沒有，相似度會把解剖拉向那條邊。RIRE MR 只留頭頂 5 成時，腦的誤差
2.10 → 1.77 mm（不縮 → 縮 5 mm；縮 10 mm 1.86）。"""
PROGRESS_EVERY_SECONDS = 1.0
PARAM_RANGES: dict[str, tuple[float, float]] = {
    "grid_mm": GRID_MM_RANGE,
    "iterations": (1, 2000),
    "smoothing_sigma": (0.1, 10.0),
    "max_step_voxels": (0.1, 10.0),
    "control_point_spacing_mm": (5.0, 100.0),
    "regularization": (0.0, 100.0),
}
"""使用者可以給的參數（其他的拒絕）；`grid_mm` 這裡用，其餘交給引擎（引擎自己決定用不用）。"""


class PrepareError(ValueError):
    def __init__(self, code: str, problems: list[str]) -> None:
        super().__init__("；".join(problems))
        self.code = code
        self.problems = problems


def work_root() -> Path:
    from .blobs import blob_root

    return blob_root().parent / "registration"


def check_params(raw: Any) -> dict[str, float]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise PrepareError("BAD_PARAMS", ["params 要是物件"])
    out: dict[str, float] = {}
    for k, v in raw.items():
        if k not in PARAM_RANGES:
            raise PrepareError("BAD_PARAMS", [f"不認得的參數 {k}"])
        lo, hi = PARAM_RANGES[k]
        if isinstance(v, bool) or not isinstance(v, int | float) or not lo <= float(v) <= hi:
            raise PrepareError("BAD_PARAMS", [f"{k} 要在 {lo:g}–{hi:g}"])
        out[k] = float(v)
    return out


def _to_primary(session: Any) -> dict[str, np.ndarray]:
    return {g.frame_of_reference_uid: g.matrix for g in session.frame_groups}


def region_mask(session: Any, structure: Any, fixed: Any) -> np.ndarray:
    """結構（任何空間）在 fixed 網格上的遮罩（uint8）：經 FrameGroup 換過去、三線性 ≥ 0.5。"""
    from .registration_map import resample_mapped

    to_p = _to_primary(session)
    mg = session.mask_grid_for(structure.frame_of_reference_uid).grid
    full = np.zeros((mg.size[2], mg.size[1], mg.size[0]), dtype=np.float32)
    (i0, j0, k0), b = (int(v) for v in structure.offset_ijk), structure.block
    full[k0 : k0 + b.shape[0], j0 : j0 + b.shape[1], i0 : i0 + b.shape[2]] = b
    m = np.linalg.inv(to_p.get(structure.frame_of_reference_uid, np.eye(4))) @ to_p.get(
        fixed.frame_of_reference_uid, np.eye(4)
    )

    def to_src(p: np.ndarray) -> np.ndarray:
        return p @ m[:3, :3].T + m[:3, 3]

    return (resample_mapped(full, mg, fixed.grid, to_src, outside=0.0) >= 0.5).astype(np.uint8)


def prepare(session: Any, body: dict[str, Any], *, structure: Any = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """檢查請求 → `(封包, 摘要)`；封包是要寫進 `in/` 的陣列與設定（`write_package`）。`structure`：區域是結構時，
    呼叫端（API）先用 `readable_structure` 取好（權限在那裡檢查）。"""
    from . import dataset_io
    from .registration_map import landmark_pairs

    ds = session.dataset
    try:
        moving = ds.series_by_id(str(body.get("moving_series_id") or ""))
        fixed = ds.series_by_id(str(body.get("fixed_series_id") or ds.primary.series_id))
    except KeyError as exc:
        raise PrepareError("NO_SERIES", ["沒有這組影像"]) from exc
    if moving.kind != "image" or fixed.kind != "image" or moving.series_id == fixed.series_id:
        raise PrepareError("BAD_SERIES", ["要兩組不同的影像"])
    kind = str(body.get("type") or "rigid")
    if kind not in TYPES:
        raise PrepareError("BAD_TYPE", ["type 要是 rigid 或 deformable"])
    method = str(body.get("method") or "demons")
    from .registration.engine import METHODS

    if kind == "deformable" and method not in METHODS:
        raise PrepareError("BAD_METHOD", [f"method 要是 {'、'.join(METHODS)}"])
    start = str(body.get("start") or "current")
    if start not in STARTS:
        raise PrepareError("BAD_START", ["start 要是 current 或 moments"])
    rigid_mode = str(body.get("rigid") or "run")
    if rigid_mode not in RIGID_MODES:
        raise PrepareError("BAD_RIGID", ["rigid 要是 run 或 current"])
    if kind == "rigid":
        rigid_mode = "run"
    params = check_params(body.get("params"))
    region = body.get("region", "body")
    if region not in (None, "body", "none") and structure is None:
        raise PrepareError("BAD_REGION", ["region 要是 body、none 或一個結構的 id"])
    to_p = _to_primary(session)
    if fixed.frame_of_reference_uid not in to_p or moving.frame_of_reference_uid not in to_p:
        raise PrepareError("NO_FRAME_GROUP", ["這組影像沒有對位資訊"])
    current = np.linalg.inv(to_p[fixed.frame_of_reference_uid]) @ to_p[moving.frame_of_reference_uid]
    if fixed.frame_of_reference_uid == moving.frame_of_reference_uid and kind == "rigid":
        raise PrepareError("SAME_FRAME", ["兩組影像在同一個空間：剛性對位沒有意義（要的話做形變配準）"])
    f_arr = np.asarray(dataset_io.volume(ds, fixed, 0))
    m_arr = np.asarray(dataset_io.volume(ds, moving, 0))
    mask = region_mask(session, structure, fixed) if structure is not None else None
    if mask is not None and not mask.any():
        raise PrepareError("EMPTY_REGION", ["區域的結構在 fixed 影像裡是空的"])
    pairs = landmark_pairs(session.case.measurements, _probe(fixed, moving), to_p)
    package = {
        "fixed": f_arr, "moving": m_arr, "region": mask,
        "config": {
            "type": kind, "method": method, "start": start, "rigid": rigid_mode, "params": params,
            "region": "structure" if structure is not None else (region or "none"),
            "initial": current.tolist() if start == "current" else None, "current": current.tolist(),
            "fixed_grid": fixed.grid.to_wire(), "moving_grid": moving.grid.to_wire(), "landmarks": pairs,
            "device": str(body.get("device") or "auto"),
        },
    }  # fmt: skip
    summary = {
        "type": kind, "method": method if kind == "deformable" else None, "start": start, "rigid": rigid_mode,
        "region": package["config"]["region"],
        "region_structure_id": getattr(structure, "structure_id", None), "params": params,
        "fixed_series_id": fixed.series_id, "moving_series_id": moving.series_id,
        "fixed_frame_of_reference_uid": fixed.frame_of_reference_uid,
        "moving_frame_of_reference_uid": moving.frame_of_reference_uid, "landmark_pairs": len(pairs),
    }  # fmt: skip
    return package, summary


def _probe(fixed: Any, moving: Any) -> Any:
    from .registration_map import Registration

    return Registration("", fixed.frame_of_reference_uid, moving.frame_of_reference_uid, np.eye(4))


def write_package(work: Path, package: dict[str, Any]) -> None:
    inp = work / "in"
    inp.mkdir(parents=True, exist_ok=True)
    np.save(inp / "fixed.npy", package["fixed"])
    np.save(inp / "moving.npy", package["moving"])
    if package.get("region") is not None:
        np.save(inp / "region.npy", package["region"])
    (inp / "config.json").write_text(json.dumps(package["config"]), encoding="utf-8")


# ── 子行程 ─────────────────────────────────────────────────────────────────────


def work_grid(fixed: Grid, spacing: float, region: np.ndarray | None) -> Grid:
    """fixed 範圍（有區域時：區域的外框外擴 `REGION_MARGIN_MM`）、同方向、間距 `spacing`（體素太多就放大）。"""
    lo = np.zeros(3)
    hi = (np.asarray(fixed.size, dtype=np.float64) - 1) * np.asarray(fixed.spacing, dtype=np.float64)
    if region is not None and region.any():
        kk, jj, ii = np.nonzero(region)
        sp = np.asarray(fixed.spacing, dtype=np.float64)
        a = np.array([ii.min(), jj.min(), kk.min()]) * sp - REGION_MARGIN_MM
        b = np.array([ii.max(), jj.max(), kk.max()]) * sp + REGION_MARGIN_MM
        lo, hi = np.maximum(lo, a), np.minimum(hi, b)
    extent = hi - lo
    s = float(spacing)
    while True:
        size = tuple(int(np.floor(e / s + 1e-6)) + 1 for e in extent)
        if int(np.prod(size)) <= MAX_WORK_VOXELS:
            break
        s *= 1.25
    origin = np.asarray(fixed.origin, dtype=np.float64) + fixed.direction_matrix @ lo
    return Grid(size=size, spacing=(s, s, s), origin=tuple(float(v) for v in origin),  # type: ignore[arg-type]
                direction=fixed.direction, frame_of_reference_uid=fixed.frame_of_reference_uid)  # fmt: skip


class _Progress:
    def __init__(self, out: Path) -> None:
        self.out = out
        self.last = 0.0

    def __call__(self, phase: str, fraction: float, message: str = "", *, force: bool = False) -> None:
        now = time.time()
        if not force and now - self.last < 0.5:
            return
        self.last = now
        doc = {"phase": phase, "percent": round(100.0 * max(0.0, min(1.0, fraction)), 1), "message": message[:200]}
        tmp = self.out / "progress.json.tmp"
        tmp.write_text(json.dumps(doc), encoding="utf-8")
        os.replace(tmp, self.out / "progress.json")


def moving_coverage(m_w: np.ndarray, work: Grid, margin_mm: float = COVERAGE_MARGIN_MM) -> np.ndarray | None:
    """`m_w`（重取樣到工作網格、拍到範圍外是 NaN）有拍到的地方往內縮 `margin_mm`；全部都有拍到 → None。縮完剩不到
    原本的四分之一（moving 很薄）就只縮一半，再不夠就不縮。"""
    from scipy import ndimage

    seen = np.isfinite(m_w)
    if seen.all():
        return None
    for mm in (margin_mm, 0.5 * margin_mm):
        size = [2 * int(round(mm / float(s))) + 1 for s in work.spacing[::-1]]
        kept = ndimage.minimum_filter(seen.view(np.uint8), size=size, mode="nearest").astype(bool)
        if kept.sum() >= 0.25 * seen.sum():
            return kept
    return seen


def _fill(a: np.ndarray) -> float:
    finite = a[np.isfinite(a)]
    return float(min(-1000.0, finite.min())) if finite.size else -1000.0


def execute(inp: Path, out: Path) -> dict[str, Any]:
    """封包 → 結果（子行程裡跑；也給測試直接呼叫）。"""
    from . import auto_registration as ar
    from .dose_ops import resample_onto
    from .registration import engine
    from .registration_map import Registration, jacobian_stats, landmark_tre

    out.mkdir(parents=True, exist_ok=True)
    cfg = json.loads((inp / "config.json").read_text(encoding="utf-8"))
    progress = _Progress(out)
    fixed = np.load(inp / "fixed.npy").astype(np.float32)
    moving = np.load(inp / "moving.npy").astype(np.float32)
    region = np.load(inp / "region.npy") if (inp / "region.npy").is_file() else None
    fg, mg = Grid.from_wire(cfg["fixed_grid"]), Grid.from_wire(cfg["moving_grid"])
    current = np.asarray(cfg["current"], dtype=np.float64)
    deformable = cfg["type"] == "deformable"
    device = cfg.get("device") or "auto"
    rigid_share = 0.35 if deformable else 1.0
    result: dict[str, Any] = {"type": cfg["type"], "device_info": engine.devices()}
    progress("rigid", 0.0, force=True)
    if cfg["rigid"] == "run":
        initial = np.asarray(cfg["initial"], dtype=np.float64) if cfg.get("initial") is not None else None
        r = engine.register_rigid(
            fixed, fg, moving, mg, initial=initial, fixed_mask=ar.body_mask(fixed, fg),
            moving_mask=ar.body_mask(moving, mg), device=device,
            progress=lambda f, msg="": progress("rigid", rigid_share * float(f), msg),
        )  # fmt: skip
        matrix = np.asarray(r.matrix, dtype=np.float64)
        result["rigid"] = {"metric": round(float(r.metric), 5), "iterations": int(r.iterations), "stop": str(r.stop),
                           "initial": r.initial, "seconds": r.seconds, "device": r.device}  # fmt: skip
    else:
        matrix = current
        result["rigid"] = {"initial": "current", "seconds": 0.0}
    result["matrix"] = matrix.tolist()
    c = (float(np.trace(matrix[:3, :3])) - 1.0) / 2.0
    result["translation_mm"] = [round(float(v), 2) for v in matrix[:3, 3]]
    result["rotation_deg"] = round(float(np.degrees(np.arccos(np.clip(c, -1.0, 1.0)))), 2)
    reg = Registration("job", fg.frame_of_reference_uid, mg.frame_of_reference_uid, matrix)
    if deformable:
        params = dict(cfg.get("params") or {})
        work = work_grid(fg, max(params.pop("grid_mm", DEFAULT_GRID_MM), min(fg.spacing)), region)
        eye = np.eye(4)
        progress("resample", rigid_share, force=True)
        f_w = resample_onto(fixed, fg, eye, work, eye)
        m_w = resample_onto(moving, mg, matrix, work, eye)
        seen = moving_coverage(m_w, work)
        f_w = np.nan_to_num(f_w, nan=_fill(fixed)).astype(np.float32)
        m_w = np.nan_to_num(m_w, nan=_fill(moving)).astype(np.float32)
        if region is not None:
            reg_w = resample_onto(region.astype(np.float32), fg, eye, work, eye)
            region_w = np.nan_to_num(reg_w, nan=0.0) >= 0.5
        else:
            region_w = ar.body_mask(f_w, work) if cfg.get("region") == "body" else None
        if seen is not None:
            region_w = seen if region_w is None else region_w & seen
        res = engine.register_deformable(
            f_w, m_w, work, method=cfg["method"], region=region_w, params=params, device=device,
            progress=lambda f, msg="": progress("deformable", rigid_share + (1 - rigid_share) * float(f), msg),
        )  # fmt: skip
        dvf = np.ascontiguousarray(res.dvf, dtype=np.float32)
        np.save(out / "dvf.npy", dvf)
        (out / "dvf_grid.json").write_text(json.dumps(work.to_wire()), encoding="utf-8")
        reg = Registration("job", fg.frame_of_reference_uid, mg.frame_of_reference_uid, matrix, dvf=dvf, grid=work)
        result["deformable"] = {
            "method": res.method, "device": res.device, "seconds": res.seconds, "iterations": res.iterations,
            "rms_before": res.rms_before, "rms_after": res.rms_after, "max_mm": res.max_mm,
            "jacobian_min": res.jacobian_min, "jacobian_negative_fraction": res.jacobian_negative_fraction,
            "grid_mm": round(float(work.spacing[0]), 3), "grid_size": list(work.size), "params": res.params,
            "region": cfg.get("region"),
        }  # fmt: skip
        if res.jacobian_min is None:
            result["deformable"].update(jacobian_stats(engine.jacobian(dvf, work)))
    if cfg.get("landmarks"):
        result["landmarks"] = landmark_tre(cfg["landmarks"], reg, current)
    progress("done", 1.0, force=True)
    (out / "result.json").write_text(json.dumps(result), encoding="utf-8")
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m rtgaia_core.registration_jobs")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run")
    run.add_argument("--input", required=True)
    run.add_argument("--output", required=True)
    a = ap.parse_args(argv)
    out = Path(a.output)
    try:
        execute(Path(a.input), out)
    except Exception as exc:  # noqa: BLE001 - 失敗原因寫給 worker
        out.mkdir(parents=True, exist_ok=True)
        doc = {"message": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-4000:]}
        (out / "error.json").write_text(json.dumps(doc), encoding="utf-8")
        return 1
    return 0


# ── worker ────────────────────────────────────────────────────────────────────


async def run_registration(app: Any, job: Any) -> None:
    from .jobs import TERMINAL

    work = Path(job.request["work_dir"])
    out = work / "out"
    if out.exists():
        shutil.rmtree(out)  # 重試：上一次的半成品不留
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "rtgaia_core.registration_jobs", "run", "--input", str(work / "in"),
        "--output", str(out), stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=dict(os.environ),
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
                proc.kill()  # 取消了（或在別處結束）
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
                f.phase, f.percent = f"registering:{k[0]}"[:32], int(min(99, k[1]))
                return True

            await app.mutate_job(job.job_id, progress)
            push = {"jobId": job.job_id, "phase": f"registering:{key[0]}"[:32], "percent": int(min(99, key[1]))}
            await app.notify_case(job.case_id, "job.progress", push)
    except asyncio.CancelledError:
        proc.kill()
        raise
    stderr = (await proc.stderr.read()).decode("utf-8", "replace")[-2000:] if proc.stderr else ""
    if proc.returncode != 0:
        err = out / "error.json"
        message = json.loads(err.read_text(encoding="utf-8")).get("message") if err.exists() else stderr
        raise RuntimeError(f"配準失敗：{message or f'exit {proc.returncode}'}")
    result = json.loads((out / "result.json").read_text(encoding="utf-8"))
    job.result = {**job.result, "registration": result}


def read_result(job: Any) -> dict[str, Any] | None:
    p = Path(job.request["work_dir"]) / "out" / "result.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def out_dir(job: Any) -> Path:
    return Path(job.request["work_dir"]) / "out"


if __name__ == "__main__":
    sys.exit(main())
