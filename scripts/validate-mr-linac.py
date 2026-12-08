"""MR-Linac（靜磁場）的 GPU Monte Carlo 驗證：迴旋半徑、Fano 測試、電子回流效應與側向偏移（對 OpenTOPAS）。
需要 NVIDIA GPU 與 docker（OpenTOPAS 映像）；OpenTOPAS 的結果快取在輸出目錄。

    uv run python scripts/validate-mr-linac.py --out .rtgaia/validation-runs/mr-linac [--topas-histories 4e7]

三組（判定照 `test_gpumc_magnetic.py`）：
  gyro   近真空的電子／正子：擬合半徑 vs p／(0.2998·B)，0.35／1.5 T、0.5／2 MeV —— 差 < 1 %、圓心在對的那側
  fano   平板 Fano（1 MeV 等向電子、水牆 8 mm ＋ 低密度 2 mm）：密度比 100 與 1000，0／0.35／1.5／3 T，平行與垂直，
         每步轉角上限 0.05／0.1／0.2 rad；沒有場的 kernel 也列（它沒有邊界的修正）
  ere    6 MV 能譜、水 40 ／空氣 20 ／水 mm、0.35 與 1.5 T：各深度區間 B／B0、側向偏移，GPU 對 TOPAS
寫 `summary.json` 與 `report.md`。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--only", default="gyro,fano,ere")
    ap.add_argument("--topas-histories", type=float, default=4e7)
    ap.add_argument("--fano-histories", type=float, default=2e7)
    args = ap.parse_args()
    for src in (ROOT / "packages").glob("*/src"):
        sys.path.insert(0, str(src))
    from rtgaia_dosecalc.benchmarks import mr_linac
    from rtgaia_dosecalc.engines import topas
    from rtgaia_dosecalc.gpumc import tables

    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    tb = tables.build(out / "gpumc", image=topas.IMAGE, g4data=topas.g4data())
    only = set(args.only.split(","))
    summary: dict = {"date": time.strftime("%Y-%m-%d"), "engine": "rtgaia-gpumc (magnetic field path)"}
    lines = ["# MR-Linac validation (GPU Monte Carlo in a static magnetic field)", ""]
    if "gyro" in only:
        rows = []
        lines += ["## Gyroradius in near vacuum", "",
                  "| B (T) | E (MeV) | particle | r theory (mm) | r fit (mm) | diff |", "|---|---|---|---|---|---|"]
        for b in (0.35, 1.5):
            for e in (0.5, 2.0):
                for part in ("electron", "positron"):
                    c = mr_linac.gyroradius(tb, b, e, part)
                    rows.append({"b_t": b, "e_mev": e, "particle": part, **c})
                    lines.append(f"| {b} | {e} | {part} | {c['radius']:.3f} | {c['fit']:.3f} | "
                                 f"{100 * (c['fit'] / c['radius'] - 1):+.2f}% |")  # fmt: skip
        summary["gyroradius"] = rows
        lines.append("")
    if "fano" in only:
        rows = []
        lines += ["## Fano cavity test (1 MeV isotropic electrons, uniform per mass)", "",
                  "| density ratio | B (T) | orientation | max angle (rad) | gas / theory | 1σ |",
                  "|---|---|---|---|---|---|"]  # fmt: skip
        cases = [(None, "none (field-free kernel)", None)]
        cases += [((0.0, 0.0, 0.0), "0 (field path)", 0.1)]
        for ang in (0.05, 0.1, 0.2):
            for b, orient in ((0.35, "parallel"), (1.5, "parallel"), (1.5, "perpendicular"), (3.0, "parallel")):
                vec = (b, 0.0, 0.0) if orient == "parallel" else (0.0, 0.0, b)
                cases.append((vec, f"{b} {orient}", ang))
        for rho_gas in (0.01, 0.001):
            for vec, label, ang in cases:
                f = mr_linac.fano(tb, vec, rho_gas, histories=int(args.fano_histories), max_angle=ang)
                rows.append({"rho_gas": rho_gas, "field": label, "max_angle": ang, **f})
                lines.append(f"| {1 / rho_gas:.0f} | {label} | | {ang if ang else '–'} | {f['ratio']:.4f} | "
                             f"{f['sigma']:.4f} |")  # fmt: skip
        summary["fano"] = rows
        lines.append("")
    if "ere" in only:
        case = mr_linac.ere_case()
        n = int(args.topas_histories)
        doses = {"gpu": {}, "topas": {}}
        for b in (0.0, 0.35, 1.5):
            doses["gpu"][b] = mr_linac.ere_gpu(tb, case, b)
            cached = out / f"topas-b{b:g}-{n}" / "dose.npy"
            if not cached.exists():
                d = mr_linac.ere_topas(cached.parent, case, b, histories=n)
                np.save(cached, d)
            doses["topas"][b] = np.load(cached)
        rows = []
        lines += ["## Electron return effect and lateral shift (6 MV, water 40 / air 20 / water mm)", "",
                  f"OpenTOPAS {n:.2g} photons, GPU 1e8 photons; ratios are dose with field / without field.", "",
                  "| B (T) | quantity | GPU | OpenTOPAS | GPU − TOPAS |", "|---|---|---|---|---|"]  # fmt: skip
        for b in (0.35, 1.5):
            mg = mr_linac.ere_metrics(doses["gpu"][0.0], doses["gpu"][b], case)
            mt = mr_linac.ere_metrics(doses["topas"][0.0], doses["topas"][b], case)
            rows.append({"b_t": b, "gpu": mg, "topas": mt})
            for k in mg:
                unit = " mm" if k.startswith("shift") else ""
                lines.append(f"| {b} | {k} | {mg[k]:.3f}{unit} | {mt[k]:.3f}{unit} | {mg[k] - mt[k]:+.3f} |")
        sp = case.spacing
        abs_rows = {}
        for b in (0.0, 0.35, 1.5):
            abs_rows[str(b)] = {k: mr_linac.cax(doses["gpu"][b], sp, *r) / mr_linac.cax(doses["topas"][b], sp, *r)
                                for k, r in mr_linac.ERE_REGIONS.items()}  # fmt: skip
        summary["ere"] = {"relative": rows, "gpu_over_topas_absolute": abs_rows}
        head = "| B (T) | " + " | ".join(mr_linac.ERE_REGIONS) + " |"
        lines += ["", "Absolute GPU / OpenTOPAS per region:", "", head, "|---" * (len(mr_linac.ERE_REGIONS) + 1) + "|"]
        for b, r in abs_rows.items():
            lines.append(f"| {b} | " + " | ".join(f"{v:.3f}" for v in r.values()) + " |")
        lines.append("")
    (out / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
