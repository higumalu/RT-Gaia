"""形變配準的公開基準：肺部 4DCT 吸氣 ↔ 呼氣，專家地標的目標配準誤差（TRE，mm）配準前／後。

資料（不在 repo 裡、不可再散布；`--data`，預設 `.rtgaia/validation-data/registration/`）：
* `popi-dir-validation/<pid>/`：CREATIS／Léon Bérard 的 6 例 4DCT（bl、ng、dx、gt、mm2、bh），每例約 100 個地標
  （Vandemeulebroucke et al., Med Phys 2011；2012）；MetaImage ＋ 世界座標 mm 的 `.pts`。
  吸氣 ＝ 00，呼氣 ＝ bl 的 60、其他 50。https://github.com/open-vv/popi-model/blob/master/dir_validation_data.md
* `popi-model/`：POPI-model（10 → 60 相位，40 個地標；網站：demons 1.2 mm、B-spline FFD 1.0 mm）。
* DIR-Lab 4DCT（Castillo et al.，300 個地標）要向 Emory 申請密碼才能下載 —— 放在 `dir-lab-4dct/case<N>/`
  （`case<N>_T00.img`／`_T50.img`、`*_300_T00_xyz.txt`、`*_300_T50_xyz.txt`）時一起跑；尺寸、間距見
  `DIRLAB_CASES`（Emory 網頁的表），影像是 int16 little-endian（`--dirlab-endian` 可改）。

做法：fixed ＝ 吸氣、moving ＝ 呼氣（同一個參考座標，不做剛性）；兩組都重取樣到 `--grid-mm` 的工作網格
（只取身體的外框），`--mask` 選比對區域（`lungs`：肺 ＋ 外擴；`body`；`none`），跑 `--methods` 裡的每一種，
TRE ＝ |p ＋ u(p) − q|（p 吸氣地標、q 呼氣地標）。

    uv run python scripts/validate-registration.py
    uv run python scripts/validate-registration.py --cases bl,ng --methods demons,bspline:lncc --device cpu
    uv run python scripts/validate-registration.py --json out.json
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
DEFAULT_DATA = ROOT / ".rtgaia" / "validation-data" / "registration"
POPI_DIR = {"bl": "60", "ng": "50", "dx": "50", "gt": "50", "mm2": "50", "bh": "50"}
DIRLAB_CASES = {
    # case: (dims x, y, z), (spacing x, y, z) mm —— Emory DIR-Lab 4DCT 網頁的表
    1: ((256, 256, 94), (0.97, 0.97, 2.5)),
    2: ((256, 256, 112), (1.16, 1.16, 2.5)),
    3: ((256, 256, 104), (1.15, 1.15, 2.5)),
    4: ((256, 256, 99), (1.13, 1.13, 2.5)),
    5: ((256, 256, 106), (1.10, 1.10, 2.5)),
    6: ((512, 512, 128), (0.97, 0.97, 2.5)),
    7: ((512, 512, 136), (0.97, 0.97, 2.5)),
    8: ((512, 512, 128), (0.97, 0.97, 2.5)),
    9: ((512, 512, 128), (0.97, 0.97, 2.5)),
    10: ((512, 512, 120), (0.97, 0.97, 2.5)),
}
DEFAULT_METHODS = "demons,bspline:lncc,bspline:mi"


def _grid(size: Any, spacing: Any, origin: Any, direction: Any = (1, 0, 0, 0, 1, 0, 0, 0, 1)) -> Any:
    from rtgaia_geom import Grid

    return Grid(size=tuple(int(v) for v in size), spacing=tuple(float(v) for v in spacing),
                origin=tuple(float(v) for v in origin), direction=tuple(float(v) for v in direction),
                frame_of_reference_uid="4DCT")  # fmt: skip


def _read_mhd(path: Path) -> tuple[np.ndarray, Any]:
    import SimpleITK as sitk

    img = sitk.ReadImage(str(path))
    return sitk.GetArrayFromImage(img).astype(np.float32), _grid(img.GetSize(), img.GetSpacing(), img.GetOrigin(),
                                                                 img.GetDirection())  # fmt: skip


def _read_pts(path: Path) -> np.ndarray:
    rows = [ln.split() for ln in path.read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    return np.asarray([[float(v) for v in r[:3]] for r in rows], dtype=np.float64)


def cases(data: Path, wanted: set[str] | None, endian: str) -> list[dict[str, Any]]:
    """可以跑的病例：{name, fixed, fixed_grid, moving, moving_grid, p, q}（延遲讀檔：`load()`）。"""
    out: list[dict[str, Any]] = []
    root = data / "popi-dir-validation"
    for pid, exh in POPI_DIR.items():
        d = root / pid
        if (d / "mhd" / "00.mhd").is_file() and (d / "mhd" / f"{exh}.mhd").is_file():
            out.append({"name": f"popi-{pid}", "fixed": d / "mhd" / "00.mhd", "moving": d / "mhd" / f"{exh}.mhd",
                        "p": d / "pts" / "00.pts", "q": d / "pts" / f"{exh}.pts", "kind": "mhd"})  # fmt: skip
    pm = data / "popi-model"
    if (pm / "MetaImage" / "10-P.mhd").is_file():
        out.append({"name": "popi-model", "fixed": pm / "MetaImage" / "10-P.mhd",
                    "moving": pm / "MetaImage" / "60-P.mhd", "p": pm / "Landmarks" / "10-Landmarks.pts",
                    "q": pm / "Landmarks" / "60-Landmarks.pts",
                    "kind": "mhd", "drop_last": True})  # fmt: skip
    for n, (dims, sp) in DIRLAB_CASES.items():
        d = data / "dir-lab-4dct" / f"case{n}"
        imgs = {t: next(iter(sorted(d.glob(f"*T{t}.img"))), None) for t in ("00", "50")} if d.is_dir() else {}
        pts = {t: next(iter(sorted(d.glob(f"*300_T{t}_xyz.txt"))), None) for t in ("00", "50")} if d.is_dir() else {}
        if imgs and all(imgs.values()) and all(pts.values()):
            out.append({"name": f"dirlab-{n}", "fixed": imgs["00"], "moving": imgs["50"], "p": pts["00"],
                        "q": pts["50"], "kind": "dirlab", "dims": dims, "spacing": sp, "endian": endian})  # fmt: skip
    return [c for c in out if wanted is None or c["name"] in wanted or c["name"].split("-", 1)[-1] in wanted]


def load(c: dict[str, Any]) -> dict[str, Any]:
    if c["kind"] == "mhd":
        f, fg = _read_mhd(c["fixed"])
        m, mg = _read_mhd(c["moving"])
        p, q = _read_pts(c["p"]), _read_pts(c["q"])
        if c.get("drop_last"):
            p, q = p[:-1], q[:-1]
        return {"fixed": f, "fixed_grid": fg, "moving": m, "moving_grid": mg, "p": p, "q": q}
    dims, sp = c["dims"], c["spacing"]
    dt = np.dtype("<i2" if c["endian"] == "little" else ">i2")
    g = _grid(dims, sp, (0.0, 0.0, 0.0))

    def img(path: Path) -> np.ndarray:
        a = np.fromfile(path, dtype=dt).astype(np.float32).reshape(dims[2], dims[1], dims[0])
        return a - 1024.0 if a.min() >= 0 else a  # 存成 HU ＋ 1024 的版本

    def pts(path: Path) -> np.ndarray:
        v = _read_pts(path) - 1.0  # 1 起算的體素索引 (x, y, z)
        return v * np.asarray(sp)

    return {"fixed": img(c["fixed"]), "fixed_grid": g, "moving": img(c["moving"]), "moving_grid": g,
            "p": pts(c["p"]), "q": pts(c["q"])}  # fmt: skip


def work_grid(arr: np.ndarray, grid: Any, mm: float) -> Any:
    """身體（HU > −500）的外框 ＋ 10 mm，間距 `mm` 的等向網格。"""
    k, j, i = np.nonzero(arr > -500)
    lo = grid.index_to_world([i.min(), j.min(), k.min()]) - 10.0
    hi = grid.index_to_world([i.max(), j.max(), k.max()]) + 10.0
    lo, hi = np.minimum(lo, hi), np.maximum(lo, hi)
    size = np.ceil((hi - lo) / mm).astype(int) + 1
    return _grid(size, (mm, mm, mm), lo)


def masks(fixed: np.ndarray, grid: Any, kind: str) -> np.ndarray | None:
    from scipy import ndimage

    if kind == "none":
        return None
    body = ndimage.binary_fill_holes(ndimage.binary_opening(fixed > -500, iterations=2), structure=np.ones((1, 3, 3)))
    lab, n = ndimage.label(body)
    if n > 1:
        sizes = ndimage.sum(body, lab, range(1, n + 1))
        body = lab == (int(np.argmax(sizes)) + 1)
    body = ndimage.binary_fill_holes(body, structure=np.ones((1, 3, 3)))
    if kind == "body":
        return body
    lungs = (fixed < -250) & body
    lab, n = ndimage.label(lungs)
    if n > 1:
        sizes = ndimage.sum(lungs, lab, range(1, n + 1))
        keep = np.argsort(sizes)[::-1][:2] + 1
        lungs = np.isin(lab, keep[sizes[keep - 1] > 0.05 * sizes.max()])
    lungs = ndimage.binary_closing(lungs, iterations=3)
    r = max(1, int(round(5.0 / float(min(grid.spacing)))))
    return ndimage.binary_dilation(lungs, iterations=r)


def main() -> int:
    ap = argparse.ArgumentParser(description="Lung 4DCT landmark TRE before/after deformable registration")
    ap.add_argument("--data", type=Path, default=DEFAULT_DATA, help="benchmark data folder")
    ap.add_argument("--cases", default="", help="comma-separated case names (default: all found)")
    ap.add_argument("--methods", default=DEFAULT_METHODS,
                    help="comma-separated: demons, bspline:<mi|lncc|mse>, sitk-demons")  # fmt: skip
    ap.add_argument("--device", default="auto", choices=("auto", "gpu", "cpu"))
    ap.add_argument("--grid-mm", type=float, default=2.0, help="working grid spacing (mm)")
    ap.add_argument("--mask", default="lungs", choices=("lungs", "body", "none"))
    ap.add_argument("--params", default="{}", help='JSON params merged into every method, e.g. {"bending": 10}')
    ap.add_argument("--dirlab-endian", default="little", choices=("little", "big"))
    ap.add_argument("--json", type=Path, help="write all results to this JSON file")
    args = ap.parse_args()

    sys.path[:0] = [str(p) for p in sorted((ROOT / "packages").glob("*/src"))]
    from rtgaia_core import deformable
    from rtgaia_core.dose_ops import resample_onto
    from rtgaia_core.registration import engine

    found = cases(args.data, {s.strip() for s in args.cases.split(",") if s.strip()} or None, args.dirlab_endian)
    if not found:
        print(f"no benchmark data under {args.data} (see the docstring of this script)")
        return 1
    extra = json.loads(args.params)
    print(f"device: {engine.devices()}  grid {args.grid_mm} mm  mask {args.mask}")
    results: list[dict[str, Any]] = []
    summary: dict[str, list[float]] = {}
    eye = np.eye(4)
    for c in found:
        d = load(c)
        work = work_grid(d["fixed"], d["fixed_grid"], args.grid_mm)
        fixed = np.nan_to_num(resample_onto(d["fixed"], d["fixed_grid"], eye, work, eye), nan=-1000.0)
        moving = np.nan_to_num(resample_onto(d["moving"], d["moving_grid"], eye, work, eye), nan=-1000.0)
        region = masks(fixed, work, args.mask)
        before = engine.landmark_tre(d["p"], d["q"])
        print(f"\n{c['name']}: {len(d['p'])} landmarks, grid {tuple(work.size)}, before {before['mean']:.2f} "
              f"± {before['sd']:.2f} mm (max {before['max']:.1f})")  # fmt: skip
        for spec in [s.strip() for s in args.methods.split(",") if s.strip()]:
            method, _, metric = spec.partition(":")
            t0 = time.time()
            if method == "sitk-demons":
                r = deformable.demons(fixed, moving, work, region=region, method="sitk-demons")
                info = {"device": "cpu", "jacobian_negative_fraction": None}
            else:
                params = dict(extra)
                if metric:
                    params["metric"] = metric
                r = engine.register_deformable(fixed, moving, work, method=method, region=region, params=params,
                                               device=args.device)  # fmt: skip
                info = {"device": r.device, "jacobian_negative_fraction": r.jacobian_negative_fraction}
            secs = time.time() - t0
            tre = engine.landmark_tre(d["p"], d["q"], dvf=r.dvf, grid=work)
            row = {"case": c["name"], "method": spec, "tre": tre, "seconds": round(secs, 2),
                   "jacobian_min": r.jacobian_min, **info}  # fmt: skip
            results.append(row)
            summary.setdefault(spec, []).append(tre["mean"])
            print(f"  {spec:14s} TRE {tre['mean']:.2f} ± {tre['sd']:.2f} mm  p95 {tre['p95']:.2f}  max {tre['max']:.2f}"
                  f"  | J min {r.jacobian_min:.2f}  {info['device']}  {secs:.1f} s")  # fmt: skip
    print("\nmean TRE over cases (mm):")
    for spec, v in summary.items():
        print(f"  {spec:14s} {np.mean(v):.2f}  ({len(v)} cases)")
    if args.json:
        args.json.write_text(json.dumps({"grid_mm": args.grid_mm, "mask": args.mask, "params": extra,
                                         "results": results}, indent=1))  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
