"""電子射束示範模型的擬合與驗證（`rtgaia_dosecalc.electron_beam`）：擬合公開的 Versa HD commissioning 資料
（Narayanasamy 2016，`public_beam_data/electron/`），寫出 `rtgaia_dosecalc/electron_models/*.json`。

擬合與驗證分開：

* 擬合（Table 4，10 × 10 cm² 施源器、沒有 cutout）：能譜的峰值、寬度、低能尾巴比例與光子污染的權重 ←
  dmax、D90、D80、D50、Rp、Ds、Dx。用單能電子的深度劑量當基底（0.25 MeV 一格）線性組合，光子是另一個基底。
  原文的 Rp 是 20 × 20 cm² 施源器量的：擬合用 10 × 10 的基底（6–15 MeV 兩者差 < 0.5 mm），驗證再用 20 × 20 報告。
* 擬合（Table 5 的半影，20 × 20 cm²、0.5 R90）：角分佈 σθ ＝ k／E（四個能量**共用一個 k**）。模擬的剖面先跟
  量測用的腔體（直徑 5.5 mm）的響應卷積。
* 驗證（沒有拿來擬合）：各能量的半影（只擬合了一個 k）、20 × 20 的 Rp、平坦度與對稱性（示範模型沒有施源器
  散射源，平坦度的形狀不一定對；模型本身對稱，對稱性只反映模擬雜訊）。

需要 NVIDIA GPU 與 docker（建 Geant4 表）；一張高階 GPU 約 50 分鐘。模型存擬合實際用的離散能譜（`lines_mev`）。

    uv run python scripts/fit-electron-demo-model.py --out .rtgaia/validation-runs/electron-demo-model \\
        [--energies 6,9,12,15] [--histories 20000000]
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
MODELS = ROOT / "packages" / "rtgaia-dosecalc" / "src" / "rtgaia_dosecalc" / "electron_models"
FIT_PDD = ("dmax_mm", "d90_mm", "d80_mm", "d50_mm", "rp_mm", "ds_percent", "dx_percent")
SCALE = {"dmax_mm": 2.0, "d90_mm": 0.5, "d80_mm": 0.5, "d50_mm": 0.5, "rp_mm": 0.5, "ds_percent": 2.0,
         "dx_percent": 0.3}  # fmt: skip
"""擬合殘差的尺度：表 4 印到 1 mm（± 0.5 mm）；dmax 在平坦的峰上，定位本來就鬆；Ds 是 0.125 cc 腔體在 0.5 mm 量的。"""
LIMITS = {"mm": 1.0, "percent": 2.0, "penumbra_mm": 1.5}
"""驗證門檻（示範模型；臨床要靠量測驗收）。"""
SIGMA_GRID = (0.4, 0.7, 1.0, 1.4, 1.9)
"""σθ 掃描：初值 × 這些倍數。"""
K0 = 0.53
"""σθ ＝ k／E 的初值（MeV·rad）。"""


def fit_spectrum(bases: np.ndarray, photon: np.ndarray, grid: np.ndarray, dz: float, target: dict[str, float],
                 x0: tuple[float, ...]) -> tuple[tuple[float, ...], dict[str, float]]:  # fmt: skip
    from rtgaia_dosecalc import electron_beam as eb
    from scipy.optimize import least_squares

    def pdd(x: np.ndarray) -> np.ndarray:
        w = eb.node_weights(grid, *eb.spectrum_pdf(x[0], x[1], x[2]))
        return w @ bases + x[3] * photon

    def res(x: np.ndarray) -> np.ndarray:
        q = eb.depth_quality(pdd(x), dz)
        return np.array([(q[k] - target[k]) / SCALE[k] for k in FIT_PDD])

    lo = (float(grid[-1]) * 0.6, 0.05, 0.0, 0.0)
    hi = (float(grid[-1]) - 0.5, 1.5, 0.6, 50.0)
    r = least_squares(res, x0, bounds=(lo, hi), diff_step=(0.01, 0.05, 0.05, 0.05), x_scale=(0.2, 0.1, 0.05, 0.5))
    return tuple(float(v) for v in r.x), eb.depth_quality(pdd(r.x), dz)  # type: ignore[return-value]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--energies", default="6,9,12,15")
    ap.add_argument("--histories", type=int, default=10_000_000, help="每個基底（10 × 10）的電子數")
    ap.add_argument("--histories-profile", type=int, default=40_000_000, help="每個 20 × 20 剖面的電子數")
    ap.add_argument("--cache", type=Path, default=ROOT / ".rtgaia" / "tmp" / "electron-validation")
    ap.add_argument("--write-models", action="store_true", help="寫進套件的 electron_models/")
    args = ap.parse_args()

    from rtgaia_dosecalc import electron_beam as eb
    from rtgaia_dosecalc.engines import topas
    from rtgaia_dosecalc.gpumc import tables
    from rtgaia_dosecalc.gpumc.engine import ENGINE_VERSION

    args.out.mkdir(parents=True, exist_ok=True)
    tb = tables.build(args.cache / "gpumc", image=topas.IMAGE, g4data=topas.g4data(), extra=eb.EXTRA)
    names = [m[0] for m in tables.materials(eb.EXTRA)]
    ref = eb.reference()
    geo = eb.Geometry()
    dz, vxy = geo.voxel_z_mm, geo.voxel_xy_mm
    t0 = time.time()
    summary: dict[str, Any] = {"engine": ENGINE_VERSION, "reference": eb.REFERENCE_ID, "limits": LIMITS,
                               "scale": SCALE, "energies": {}}  # fmt: skip
    energies = [float(e) for e in args.energies.split(",")]
    stage: dict[float, dict[str, Any]] = {}

    def pdd_basis(e_nom: float, grid: np.ndarray, sigma: float, emax: float) -> tuple[np.ndarray, np.ndarray]:
        depth = float(np.ceil((e_nom * 7.0 + 30.0) / 10.0) * 10.0)
        ph = eb.phantom(names, 100.0, depth, geo)
        rows = []
        for i, e in enumerate(grid):
            d, _ = eb.simulate(tb, ph, [float(e)], [1.0], "electron", sigma, args.histories, seed=1000 + i)
            rows.append(eb.central_axis(d, vxy, 10.0))
        lines, w = eb.kramers_lines(emax)
        d, _ = eb.simulate(tb, ph, lines, w, "photon", 0.0, args.histories * 4, seed=99)
        return np.array(rows), eb.central_axis(d, vxy, 10.0)

    # ── 1. 能譜與光子權重（σθ 先用初值）──────────────────────────────────────
    k = K0
    for it in range(2):
        for e_nom in energies:
            rv = eb.reference_values(ref, e_nom)
            target = {q: float(rv[q]["value"]) for q in FIT_PDD}
            e_guess = 2.33 * target["d50_mm"] / 10.0 + 0.3
            grid = eb.energy_grid(eb.TAIL_LOW * e_guess, e_guess + 3.0)
            prev = stage.get(e_nom)
            x0 = prev["x"] if prev else (e_guess, 0.3, 0.1, 1.0)
            sigma = k / x0[0]
            bases, photon = pdd_basis(e_nom, grid, sigma, x0[0])
            x, q = fit_spectrum(bases, photon, grid, dz, target, x0)
            stage[e_nom] = {"x": x, "q": q, "target": target, "grid": grid.tolist(), "sigma": sigma}
            print(f"[{time.time() - t0:7.0f} s] round {it} {e_nom:g} MeV: E {x[0]:.3f} σE {x[1]:.3f} tail {x[2]:.3f} "
                  f"wγ {x[3]:.4f}  "
                  + " ".join(f"{kk} {q[kk]:.2f}/{target[kk]:.2f}" for kk in FIT_PDD), flush=True)  # fmt: skip

        # ── 2. σθ ＝ k／E：20 × 20 的半影（腔體卷積後），四個能量共用一個 k ─────────────
        curves = {}
        for e_nom in energies:
            s = stage[e_nom]
            rv = eb.reference_values(ref, e_nom)
            depth_p = float(rv["penumbra_80_20_mm:x"]["conditions"]["depth_mm"])
            meas = 0.5 * (rv["penumbra_80_20_mm:x"]["value"] + rv["penumbra_80_20_mm:y"]["value"])
            ph = eb.phantom(names, 200.0, depth_p + 10.0, geo)
            lines, w = spectrum_lines(eb, s["grid"], s["x"])
            pens = []
            for i, f in enumerate(SIGMA_GRID):
                sig = f * k / s["x"][0]
                d, _ = eb.simulate(tb, ph, lines, w, "electron", sig, args.histories_profile, seed=2000 + i)
                prof = eb.profile(d, depth_p, dz, "x", 10.0, vxy)
                pens.append(eb.profile_quality(prof, vxy, eb.CHAMBER_DIAMETER_MM)["penumbra_80_20_mm"])
            curves[e_nom] = {"k": [f * k for f in SIGMA_GRID], "penumbra": pens, "measured": meas}
            scan = " ".join(f"{kk:.3f}:{p:.2f}" for kk, p in zip(curves[e_nom]["k"], pens, strict=True))
            print(f"[{time.time() - t0:7.0f} s] {e_nom:g} MeV penumbra vs k: {scan}  meas {meas:.2f}", flush=True)
        ks = np.linspace(SIGMA_GRID[0] * k, SIGMA_GRID[-1] * k, 401)
        cost = sum((np.interp(ks, c["k"], c["penumbra"]) - c["measured"]) ** 2 for c in curves.values())
        k_new = float(ks[int(np.argmin(cost))])
        summary["k_scan"] = {str(e): c for e, c in curves.items()}
        print(f"k {k:.3f} → {k_new:.3f}", flush=True)
        changed = abs(k_new - k) / k > 0.15
        if k_new in (float(ks[0]), float(ks[-1])):
            print(f"warning: k {k_new:.3f} is at the edge of the scan", flush=True)
        k = k_new
        if not changed:
            break
    summary["k_mev_rad"] = k

    # ── 3. 驗證：最後的模型重新模擬（新的亂數）─────────────────────────────────
    models = []
    for e_nom in energies:
        s = stage[e_nom]
        rv = eb.reference_values(ref, e_nom)
        e_peak, e_sig, tail, wg = s["x"]
        model = eb.ElectronModel(nominal_mev=e_nom, e_peak_mev=round(e_peak, 4), e_sigma_mev=round(e_sig, 4),
                                 tail_fraction=round(tail, 4), angular_sigma_rad=round(k / e_peak, 5),
                                 photon_weight=round(wg, 5), photon_emax_mev=round(e_peak, 4),
                                 geometry=geo)  # fmt: skip
        lines, w = spectrum_lines(eb, s["grid"], s["x"])
        model.lines_mev, model.line_weights = [round(v, 4) for v in lines], [round(v, 8) for v in w]
        depth = float(np.ceil((e_nom * 7.0 + 30.0) / 10.0) * 10.0)
        out: dict[str, Any] = {"fit": {}, "validation": {}}
        for fld in (100.0, 200.0):
            ph = eb.phantom(names, fld, depth, geo)
            de, _ = eb.simulate(tb, ph, lines, w, "electron", model.angular_sigma_rad, args.histories_profile, 7)
            pl, pw = eb.kramers_lines(model.photon_emax_mev)
            dg, _ = eb.simulate(tb, ph, pl, pw, "photon", 0.0, args.histories_profile, 8)
            cube = de + model.photon_weight * dg
            q = eb.depth_quality(eb.central_axis(cube, vxy, 10.0), dz)
            if fld == 100.0:
                for kk in FIT_PDD:
                    out["fit"][kk] = {"model": q[kk], "reference": rv[kk]["value"], "diff": q[kk] - rv[kk]["value"]}
                np.save(args.out / f"pdd-{e_nom:g}-10x10.npy", eb.central_axis(cube, vxy, 10.0))
            else:
                out["validation"]["rp_mm"] = {"model": q["rp_mm"], "reference": rv["rp_mm"]["value"],
                                              "diff": q["rp_mm"] - rv["rp_mm"]["value"]}  # fmt: skip
                depth_p = float(rv["penumbra_80_20_mm:x"]["conditions"]["depth_mm"])
                for axis in ("x", "y"):
                    prof = eb.profile(cube, depth_p, dz, axis, 10.0, vxy)
                    pq = eb.profile_quality(prof, vxy, eb.CHAMBER_DIAMETER_MM)
                    pq0 = eb.profile_quality(prof, vxy)
                    for kk in ("penumbra_80_20_mm", "flatness_percent", "symmetry_percent"):
                        out["validation"][f"{kk}:{axis}"] = {"model": pq[kk], "reference": rv[f"{kk}:{axis}"]["value"],
                                                             "diff": pq[kk] - rv[f"{kk}:{axis}"]["value"],
                                                             "model_no_chamber": pq0[kk]}  # fmt: skip
                    np.save(args.out / f"profile-{e_nom:g}-20x20-{axis}.npy", prof)
        model.fit = {"reference": eb.REFERENCE_ID, "engine": ENGINE_VERSION, "k_mev_rad": round(k, 5),
                     "fit": out["fit"], "validation": out["validation"]}  # fmt: skip
        models.append(model)
        summary["energies"][f"{e_nom:g}"] = model.to_json()
        print(f"[{time.time() - t0:7.0f} s] {e_nom:g} MeV  "
              + " ".join(f"{kk} {v['diff']:+.2f}" for kk, v in {**out['fit'], **out['validation']}.items()),
              flush=True)  # fmt: skip

    summary["seconds"] = round(time.time() - t0, 1)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=1, default=float) + "\n")
    (args.out / "report.md").write_text(report(summary))
    if args.write_models:
        MODELS.mkdir(parents=True, exist_ok=True)
        for m in models:
            (MODELS / f"demo-versahd-{m.nominal_mev:g}mev.json").write_text(json.dumps(m.to_json(), indent=1) + "\n")
    print(f"done in {summary['seconds']} s → {args.out}")
    return 0


def spectrum_lines(eb: Any, grid: list[float], x: tuple[float, ...]) -> tuple[list[float], list[float]]:
    g = np.array(grid)
    w = eb.node_weights(g, *eb.spectrum_pdf(x[0], x[1], x[2]))
    keep = w > 1e-6
    return g[keep].tolist(), (w[keep] / w[keep].sum()).tolist()


def report(s: dict[str, Any]) -> str:
    lines = [
        "# Electron demo beam model (Versa HD, Narayanasamy 2016)", "",
        f"Engine {s['engine']}; angular spread σθ = k / E with k = {s['k_mev_rad']:.4f} MeV·rad; {s['seconds']} s.", "",
        "| MeV | E peak | σE | tail | σθ (rad) | photons/e | fitted: model − ref. | validation: model − ref. |",
        "|---|---|---|---|---|---|---|---|",
    ]  # fmt: skip
    for e, m in s["energies"].items():
        f = m["fit"]
        fit = ", ".join(f"{k} {v['diff']:+.2f}" for k, v in f["fit"].items())
        val = ", ".join(f"{k} {v['diff']:+.2f}" for k, v in f["validation"].items())
        lines.append(f"| {e} | {m['e_peak_mev']:.3f} | {m['e_sigma_mev']:.3f} | {m['tail_fraction']:.3f} | "
                     f"{m['angular_sigma_rad']:.4f} | "
                     f"{m['photon_weight']:.4f} | {fit} | {val} |")  # fmt: skip
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    sys.exit(main())
