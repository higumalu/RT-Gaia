"""影像配準引擎的計時：一組完整大小的 CT（預設 `data/demo/4dlung` 的 4D-Lung #113，CC BY：50% 相位 ＝ fixed、
0% ＝ moving，512 × 512 × 92、3 mm），照配準工作的流程跑：身體遮罩 → 剛性 → 重取樣到工作網格（身體外框、
`--grid-mm`）→ 形變（demons、B-spline mi／lncc）→ 反變換、Jacobian、變形後的影像。每一步分 GPU、CPU 計時。

    uv run python scripts/bench-registration.py
    uv run python scripts/bench-registration.py --slices 150 --grid-mm 2.0 --devices gpu
    uv run python scripts/bench-registration.py --fixed <CT 資料夾> --moving <CT 資料夾> --json out.json

`--slices N`：兩組影像先沿 z 重取樣成 N 層（模擬層比較薄、張數比較多的 CT；只為了計時）。moving 另外平移
`--shift` mm（剛性有東西可找）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
LUNG = ROOT / "data" / "demo" / "4dlung" / "4d_lung" / "113_HM10395"
DEFAULT_METHODS = "demons,bspline:mi,bspline:lncc"


def _grid(size: Any, spacing: Any, origin: Any, direction: Any) -> Any:
    from rtgaia_geom import Grid

    return Grid(size=tuple(int(v) for v in size), spacing=tuple(float(v) for v in spacing),
                origin=tuple(float(v) for v in origin), direction=tuple(float(v) for v in direction),
                frame_of_reference_uid="BENCH")  # fmt: skip


def read_series(folder: Path) -> tuple[np.ndarray, Any]:
    import SimpleITK as sitk

    reader = sitk.ImageSeriesReader()
    ids = reader.GetGDCMSeriesIDs(str(folder)) or []
    if not ids:
        raise SystemExit(f"no DICOM series in {folder}")
    reader.SetFileNames(reader.GetGDCMSeriesFileNames(str(folder), ids[0]))
    img = reader.Execute()
    g = _grid(img.GetSize(), img.GetSpacing(), img.GetOrigin(), img.GetDirection())
    return sitk.GetArrayFromImage(img).astype(np.float32), g


def lung_phase(phase: str) -> Path:
    import pydicom

    for study in sorted(p for p in LUNG.iterdir() if p.is_dir()):
        for d in sorted(p for p in study.iterdir() if p.is_dir() and p.name.startswith("CT")):
            f = next(iter(sorted(d.glob("*.dcm"))), None)
            if f is not None and f", {phase}%" in str(pydicom.dcmread(f, stop_before_pixels=True).SeriesDescription):
                return d
    raise SystemExit(f"4D-Lung phase {phase}% not found under {LUNG}")


def restack(arr: np.ndarray, g: Any, slices: int) -> tuple[np.ndarray, Any]:
    """沿 z 線性重取樣成 `slices` 層（範圍不變）。"""
    from scipy.ndimage import zoom

    nz = arr.shape[0]
    out = zoom(arr, (slices / nz, 1.0, 1.0), order=1, mode="nearest").astype(np.float32)
    sz = g.spacing[2] * (nz - 1) / max(1, slices - 1)
    return out, _grid((g.size[0], g.size[1], slices), (g.spacing[0], g.spacing[1], sz), g.origin, g.direction)


def main() -> int:
    ap = argparse.ArgumentParser(description="Time the registration engine on a full-size CT pair")
    ap.add_argument("--fixed", type=Path, help="fixed CT series folder (default: 4D-Lung 50%%)")
    ap.add_argument("--moving", type=Path, help="moving CT series folder (default: 4D-Lung 0%%)")
    ap.add_argument("--slices", type=int, default=0, help="resample both along z to this many slices")
    ap.add_argument("--shift", default="6,-4,5", help="extra rigid shift of the moving image (mm, x,y,z)")
    ap.add_argument("--grid-mm", type=float, default=2.5, help="deformable working grid (mm)")
    ap.add_argument("--methods", default=DEFAULT_METHODS, help="comma-separated: demons, bspline:<mi|lncc|mse>")
    ap.add_argument("--devices", default="gpu,cpu", help="comma-separated: gpu, cpu")
    ap.add_argument("--json", type=Path, help="write the timings to this JSON file")
    args = ap.parse_args()

    sys.path[:0] = [str(p) for p in sorted((ROOT / "packages").glob("*/src"))]
    from rtgaia_core import auto_registration as ar
    from rtgaia_core.dose_ops import resample_onto
    from rtgaia_core.registration import engine
    from rtgaia_core.registration_jobs import work_grid

    fixed, fg = read_series(args.fixed or lung_phase("50.0"))
    moving, mg = read_series(args.moving or lung_phase("0.0"))
    if args.slices:
        fixed, fg = restack(fixed, fg, args.slices)
        moving, mg = restack(moving, mg, args.slices)
    shift = np.asarray([float(v) for v in args.shift.split(",")])
    mg = _grid(mg.size, mg.spacing, np.asarray(mg.origin) + shift, mg.direction)
    devices = [d.strip() for d in args.devices.split(",") if d.strip()]
    if "gpu" in devices and not engine.devices()["gpu"]:
        print(f"no GPU: {engine.devices()['reason']}")
        devices = [d for d in devices if d != "gpu"]
    print(f"device: {engine.devices()}")
    print(f"fixed {tuple(fg.size)} {tuple(round(s, 3) for s in fg.spacing)} mm, "
          f"moving {tuple(mg.size)}, shift {shift.tolist()} mm")  # fmt: skip
    rows: list[dict[str, Any]] = []

    def timed(step: str, device: str, fn: Any) -> Any:
        t0 = time.time()
        out = fn()
        secs = time.time() - t0
        rows.append({"step": step, "device": device, "seconds": round(secs, 2)})
        print(f"  {step:28s} {device:4s} {secs:7.2f} s", flush=True)
        return out

    fm = timed("body masks", "cpu", lambda: (ar.body_mask(fixed, fg), ar.body_mask(moving, mg)))
    eye = np.eye(4)
    true = np.eye(4)
    true[:3, 3] = -shift  # moving 世界 → fixed 世界：moving 的原點多平移了 shift（同一點在 moving 的座標大 shift）
    matrix = true
    for dev in devices:
        r = timed("rigid (6 dof, mi)", dev, lambda dev=dev: engine.register_rigid(
            fixed, fg, moving, mg, fixed_mask=fm[0], moving_mask=fm[1], device=dev))  # fmt: skip
        err = np.linalg.norm(r.matrix[:3, 3] - true[:3, 3])
        print(f"    translation error {err:.2f} mm (the phases also differ by breathing), "
              f"rotation {r.rotation_deg:.2f} deg, {r.iterations} iterations")  # fmt: skip
        matrix = np.asarray(r.matrix)
    work = work_grid(fg, args.grid_mm, None)
    f_w, m_w = timed("resample to work grid", "cpu", lambda: (
        np.nan_to_num(resample_onto(fixed, fg, eye, work, eye), nan=-1000.0).astype(np.float32),
        np.nan_to_num(resample_onto(moving, mg, matrix, work, eye), nan=-1000.0).astype(np.float32)))  # fmt: skip
    region = ar.body_mask(f_w, work)
    print(f"  work grid {tuple(work.size)} ({int(np.prod(work.size)) / 1e6:.1f} M voxels, {args.grid_mm} mm)")
    dvf = None
    for spec in [s.strip() for s in args.methods.split(",") if s.strip()]:
        method, _, metric = spec.partition(":")
        params = {"metric": metric} if metric else None
        for dev in devices:
            res = timed(f"deformable {spec}", dev, lambda dev=dev, method=method, params=params:
                        engine.register_deformable(f_w, m_w, work, method=method, region=region, params=params,
                                                   device=dev))  # fmt: skip
            print(f"    HU rms {res.rms_before} -> {res.rms_after}, max {res.max_mm} mm, "
                  f"Jacobian min {res.jacobian_min}, {res.iterations} iterations")  # fmt: skip
            dvf = res.dvf
    if dvf is not None:
        for dev in devices:
            timed("invert", dev, lambda dev=dev: engine.invert(dvf, work, device=dev))
            timed("jacobian", dev, lambda dev=dev: engine.jacobian(dvf, work, device=dev))
            timed("warp (linear)", dev, lambda dev=dev: engine.warp(m_w, work, dvf, device=dev))
    if args.json:
        args.json.write_text(json.dumps({"fixed": list(fg.size), "work": list(work.size), "grid_mm": args.grid_mm,
                                         "rows": rows}, indent=1))  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
