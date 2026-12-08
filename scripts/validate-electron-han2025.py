"""示範電子模型（6 MeV）對 Han 2025 的小圓形 Cerrobend cutout（公開資料 `pub-han2025-elekta-6mev-cutouts`，
CC BY 4.0）：cutout 2–5 cm（6 cm 施源器）、SSD 100／105 的輸出因子（對 10 × 10、SSD 100）、R100、R90、R50、Rp，
SSD 100 時 R100 深度的 50 % 寬度與 80–20 % 半影。需要 NVIDIA GPU 與 docker（物理表）。

    uv run python scripts/validate-electron-han2025.py --out .rtgaia/validation-runs/electron-han2025 \\
        [--histories 20000000]

量測的是另一台 Elekta（型號沒寫）；示範模型擬合自 Versa HD 的 10 × 10、20 × 20 施源器、沒有施源器散射源 —— 這裡看
cutout 變小時的趨勢（相對 5 cm）與絕對值各差多少，不設合格門檻。SSD 95 cm（貼著施源器）不算。寫 `summary.json` 與
`report.md`。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DATASET = "pub-han2025-elekta-6mev-cutouts"
SIZES_CM = (2, 3, 4, 5)
SSDS_MM = (1000.0, 1050.0)


def circle(diameter_mm: float, n: int = 72) -> list[list[float]]:
    return [[diameter_mm / 2 * math.cos(2 * math.pi * k / n), diameter_mm / 2 * math.sin(2 * math.pi * k / n)]
            for k in range(n)]  # fmt: skip


def depth_metrics(z: np.ndarray, axis: np.ndarray) -> dict[str, float]:
    from rtgaia_dosecalc import electron_beam as eb

    q = eb.depth_quality(axis, float(z[1] - z[0]))
    sm = np.convolve(axis, np.ones(3) / 3, mode="same")
    return {"dmax_mm": q["dmax_mm"], "r90_mm": q["d90_mm"], "r50_mm": q["d50_mm"], "rp_mm": q["rp_mm"],
            "dose_max_gy_per_mu": float(sm[1:-1].max())}  # fmt: skip


def _edge(xf: np.ndarray, pf: np.ndarray, level: float, side: int) -> float:
    """中心往一側第一個低於 `level` × 中心值的位置（離中心的距離）。"""
    c = len(xf) // 2
    cax = float(pf[c - 5 : c + 6].mean())
    seg = pf[c:] if side > 0 else pf[: c + 1][::-1]
    i = int(np.flatnonzero(seg < level * cax)[0])
    return float(abs(xf[c + i] if side > 0 else xf[c - i]))


def profile_metrics(cube: np.ndarray, z: np.ndarray, depth: float, step: float) -> dict[str, float]:
    """深度 `depth` 的 x、y 剖面：50 % 寬度與 80–20 % 半影（中心值的百分比，左右平均）。"""
    k = int(np.argmin(np.abs(z - depth)))
    plane = cube[max(0, k - 1) : k + 2].mean(axis=0)
    ny, nx = plane.shape
    out = {}
    profiles = (("x", plane[ny // 2 - 1 : ny // 2 + 1].mean(axis=0)),
                ("y", plane[:, nx // 2 - 1 : nx // 2 + 1].mean(axis=1)))  # fmt: skip
    for axis, prof in profiles:
        x = (np.arange(len(prof)) + 0.5 - len(prof) / 2) * step
        xf = np.arange(x[0], x[-1], 0.1)
        pf = np.interp(xf, x, prof)
        out[f"width50_mm:{axis}"] = _edge(xf, pf, 0.5, 1) + _edge(xf, pf, 0.5, -1)
        out[f"penumbra_mm:{axis}"] = 0.5 * sum(_edge(xf, pf, 0.2, s) - _edge(xf, pf, 0.8, s) for s in (1, -1))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--histories", type=int, default=20_000_000)
    ap.add_argument("--sigma-scale", type=float, default=1.0, help="模型的角分佈 σθ 乘這個倍數（探索用）")
    ap.add_argument("--cache", type=Path, default=ROOT / ".rtgaia" / "tmp" / "electron-validation")
    args = ap.parse_args()

    from rtgaia_dosecalc import electron_beam as eb
    from rtgaia_dosecalc import electron_plan as ep
    from rtgaia_dosecalc.engines import topas
    from rtgaia_dosecalc.gpumc import tables

    t0 = time.time()
    ref = {m["measurement_id"]: m["points"][0][0] for m in eb.reference(DATASET)["measurements"]}
    tb = tables.build(args.cache / "gpumc", image=topas.IMAGE, g4data=topas.g4data(), extra=eb.EXTRA)
    names = [m[0] for m in tables.materials(eb.EXTRA)]
    model = eb.builtin_models()[6.0]
    if args.sigma_scale != 1.0:
        import dataclasses

        model = dataclasses.replace(model, angular_sigma_rad=model.angular_sigma_rad * args.sigma_scale)
    cache = args.cache / "calibration"
    rows: list[dict] = []
    square = [[-50.0, -50.0], [50.0, -50.0], [50.0, 50.0], [-50.0, 50.0]]
    z, axis, _cube, _bg = ep.water_axis(model, square, 1000.0, args.histories, tb, names, cache)
    m = depth_metrics(z, axis)
    rows.append({"case": "10x10 SSD 100", "model": m, "measured": {
        "dmax_mm": ref["han2025-t1-dmax_mm-ref-100"], "r50_mm": ref["han2025-t1-r50_mm-ref-100"],
        "rp_mm": ref["han2025-t1-rp_mm-ref-100"], "output_factor": 1.0}})  # fmt: skip
    rows[-1]["model"]["output_factor"] = m["dose_max_gy_per_mu"] / ep.GY_PER_MU
    print("10x10", {k: round(v, 3) for k, v in rows[-1]["model"].items()}, flush=True)
    for ssd in SSDS_MM:
        for size in SIZES_CM:
            # 直徑是在 cutout 平面（95 cm）定義的（見資料集的說明）→ 等中心平面 × 1000／950
            iso_mm = size * 10.0 * 1000.0 / model.geometry.cutout_plane_mm
            z, axis, cube, bg = ep.water_axis(model, circle(iso_mm), ssd, args.histories, tb, names, cache)
            m = depth_metrics(z, axis)
            m["output_factor"] = m["dose_max_gy_per_mu"] / ep.GY_PER_MU
            tag = f"{size}-{ssd / 10:g}"
            meas = {"output_factor": ref[f"han2025-t3-output_factor-{tag}"],
                    "dmax_mm": ref[f"han2025-t1-dmax_mm-{tag}"], "r50_mm": ref[f"han2025-t1-r50_mm-{tag}"],
                    "rp_mm": ref[f"han2025-t1-rp_mm-{tag}"]}  # fmt: skip
            if ssd == 1000.0:
                meas["r90_mm"] = ref[f"han2025-t2-r90_mm-{size}"]
                m.update(profile_metrics(cube, z, m["dmax_mm"], bg.spacing[0]))
                for ax in ("x", "y"):
                    meas[f"width50_mm:{ax}"] = ref[f"han2025-t2-width50_mm-{size}-{ax}"]
                    meas[f"penumbra_mm:{ax}"] = 0.5 * (ref[f"han2025-t2-penumbra_left_mm-{size}-{ax}"]
                                                       + ref[f"han2025-t2-penumbra_right_mm-{size}-{ax}"])  # fmt: skip
            rows.append({"case": f"{size} cm SSD {ssd / 10:g}", "model": m, "measured": meas})
            print(rows[-1]["case"], {k: (round(v, 3), round(m[k], 3)) for k, v in meas.items()}, flush=True)
    doc = {"model": "demo-versahd-6mev", "sigma_scale": args.sigma_scale, "dataset": DATASET,
           "histories": args.histories, "rows": rows,
           "seconds": round(time.time() - t0, 1)}  # fmt: skip
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "summary.json").write_text(json.dumps(doc, indent=1))
    keys = ["output_factor", "dmax_mm", "r90_mm", "r50_mm", "rp_mm", "width50_mm:x", "penumbra_mm:x"]
    md = [f"# 示範電子模型 6 MeV 對 Han 2025（小圓形 cutout）\n\nσθ × {args.sigma_scale:g}；{doc['seconds']} 秒；"
          "每格「模型／量測」\n",
          "| 情況 | " + " | ".join(keys) + " |", "|---" * (len(keys) + 1) + "|"]  # fmt: skip
    for r in rows:
        cells = [f"{r['model'][k]:.3g} / {r['measured'][k]:.3g}" if k in r["measured"] and k in r["model"] else "–"
                 for k in keys]  # fmt: skip
        md.append(f"| {r['case']} | " + " | ".join(cells) + " |")
    (args.out / "report.md").write_text("\n".join(md) + "\n")
    print(f"寫到 {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
