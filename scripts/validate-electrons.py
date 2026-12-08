"""GPU Monte Carlo 的電子輸運對 Geant4 參考程式（`gpumc/g4ref.py`，opt4）：寬射束深度劑量、關掉多重散射的能量損失、
薄層後的角度與能量。需要 NVIDIA GPU 與 docker（OpenTOPAS 映像）；參考程式的結果會快取。

    uv run python scripts/validate-electrons.py --out .rtgaia/validation-runs/electrons [--energies 6,12,20]

三組比較（門檻是 E0 的起點，見電子劑量研究報告）：
  depth    寬射束（筆形束 ＋ 側向全部加總）單能電子在水中：R50、Rp、表面（0–1 mm）—— R50 差 ≤ 1 %
  nomsc    同上、兩邊都關掉多重散射：只剩能量損失、Møller 與制動輻射 —— R50 差 ≤ 0.5 %
  thin     薄水層後、動能 > 入射一半的電子：〈1 − cos θ〉（全部角度）≤ 3 %、平均動能 ≤ 0.2 %
寫 `summary.json` 與 `report.md`；`--strict` 時有不過的退出碼 1。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DZ = 0.25
CUT_MM = 0.14
"""參考程式的產生門檻：水裡約 0.1 MeV，跟 GPU 的 δ 射線門檻一樣（關掉多重散射時，偏轉全靠門檻以上的 Møller）。"""
THIN = {1.0: 0.1, 3.0: 0.4, 6.0: 0.8, 12.0: 1.5, 20.0: 2.5}
"""薄層厚度（mm）：能量損失與散射都小，〈1 − cos θ〉幾乎只看第一輸運截面。"""
LIMITS = {"r50": 0.01, "r50_nomsc": 0.005, "one_minus_cos": 0.03, "mean_energy": 0.002}


def depth_for(e: float) -> float:
    return float(np.ceil((e * 6.0 + 10.0) / 10.0) * 10.0)


def metrics(a: np.ndarray, dz: float) -> dict[str, float]:
    z = (np.arange(len(a)) + 0.5) * dz
    j = int(np.argmax(a))
    m = float(a[j])

    def depth_at(level: float) -> float:
        k = j + int(np.argmax(a[j:] < level * m))
        return float(z[k - 1] + (a[k - 1] - level * m) / (a[k - 1] - a[k]) * dz)

    r50, r80, r20 = depth_at(0.5), depth_at(0.8), depth_at(0.2)
    tail = float(np.mean(a[-int(5 / dz):]))
    rp = r50 + (0.5 * m - tail) / (0.6 * m / (r20 - r80))
    return {"dmax_mm": float(z[j]), "r50_mm": r50, "rp_mm": rp, "surface": float(a[: int(1 / dz)].mean() / m)}


def _pencil(e: float):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.gpumc import transport

    return transport.Source("parallel", origin=(0.0, 0.0, -0.01), direction=(0.0, 0.0, 1.0), ex=(1.0, 0.0, 0.0),
                            ey=(0.0, 1.0, 0.0), hx=1e-3, hy=1e-3, energies_mev=[e], weights=[1.0],
                            particle="electron")  # fmt: skip


def gpu_depth(tb, e: float, depth: float, histories: int) -> np.ndarray:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.gpumc import tables, transport

    nb, nx = int(round(depth / DZ)), 41
    mat = np.full((nb, nx, nx), tables.WATER, np.uint8)
    rho = np.ones(mat.shape, np.float32)
    src = _pencil(e)
    r = transport.simulate(tb, mat, rho, (400.0 / nx, 400.0 / nx, DZ), (-200.0, -200.0, 0.0), src, histories)
    return r.edep_mev.sum(axis=(1, 2))


def gpu_exit(tb, e: float, t: float, bins: tuple[int, float, int, float], histories: int):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.gpumc import tables, transport

    nx = 41
    mat = np.full((1, nx, nx), tables.WATER, np.uint8)
    rho = np.ones(mat.shape, np.float32)
    src = _pencil(e)
    r = transport.simulate(tb, mat, rho, (400.0 / nx, 400.0 / nx, t), (-200.0, -200.0, 0.0), src, histories,
                           exit_bins=bins)  # fmt: skip
    return r.exit_hist  # type: ignore[return-value]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--energies", default="6,12,20", help="寬射束的能量（MeV）")
    ap.add_argument("--thin", default="1,3,6,12,20", help="薄層的能量（MeV，要在 THIN 裡）")
    ap.add_argument("--histories-ref", type=int, default=300_000)
    ap.add_argument("--histories-gpu", type=int, default=10_000_000)
    ap.add_argument("--cache", type=Path, default=ROOT / ".rtgaia" / "tmp" / "electron-validation")
    ap.add_argument("--strict", action="store_true")
    args = ap.parse_args()

    from rtgaia_dosecalc.engines import topas
    from rtgaia_dosecalc.gpumc import engine, g4ref, tables

    args.out.mkdir(parents=True, exist_ok=True)
    tb = tables.build(args.cache / "gpumc", image=topas.IMAGE, g4data=topas.g4data())
    w = [m[0] for m in tables.materials()].index("water")
    res: dict = {"engine": engine.ENGINE_VERSION, "reference": f"g4electron {g4ref.VERSION} ({topas.IMAGE})",
                 "limits": LIMITS, "depth": {}, "nomsc": {}, "thin": {}}  # fmt: skip
    t0 = time.time()
    energies = [float(x) for x in args.energies.split(",") if x]
    for e in energies:
        depth = depth_for(e)
        layers = int(round(depth / DZ))
        ref = g4ref.simulate(g4ref.Slab(e, depth, layers, cut_mm=CUT_MM), args.histories_ref, cache_dir=args.cache)
        a, b = metrics(ref.depth_mev, DZ), metrics(gpu_depth(tb, e, depth, args.histories_gpu), DZ)
        d = b["r50_mm"] / a["r50_mm"] - 1
        res["depth"][str(e)] = {"reference": a, "gpu": b, "r50_diff": d, "pass": abs(d) <= LIMITS["r50"]}
        print(f"depth {e:4.0f} MeV  R50 ref {a['r50_mm']:.2f} GPU {b['r50_mm']:.2f} ({100 * d:+.2f}%)  "
              f"surface {a['surface']:.3f}/{b['surface']:.3f}", flush=True)  # fmt: skip
        depth2 = depth + 40.0
        ref = g4ref.simulate(g4ref.Slab(e, depth2, int(round(depth2 / DZ)), cut_mm=CUT_MM, msc=False),
                             args.histories_ref, cache_dir=args.cache)  # fmt: skip
        q = list(tables.QUANTITIES)
        saved = tb.values.copy()
        for name in ("trs_e", "eh_e", "t2s_e"):
            tb.values[q.index(name), w, :] = 0.0
        g = gpu_depth(tb, e, depth2, args.histories_gpu // 2)
        tb.values[:] = saved
        a, b = metrics(ref.depth_mev, DZ), metrics(g, DZ)
        d = b["r50_mm"] / a["r50_mm"] - 1
        res["nomsc"][str(e)] = {"reference": a, "gpu": b, "r50_diff": d, "pass": abs(d) <= LIMITS["r50_nomsc"]}
        print(f"nomsc {e:4.0f} MeV  R50 ref {a['r50_mm']:.2f} GPU {b['r50_mm']:.2f} ({100 * d:+.2f}%)", flush=True)
    nt, ne = 3142, 60
    th = (np.arange(nt) + 0.5) * np.pi / nt
    for e in [float(x) for x in args.thin.split(",") if x]:
        t = THIN[e]
        bins = (ne, e * 1.02, nt, float(np.pi))
        ref = g4ref.simulate(g4ref.Slab(e, t, 1, cut_mm=CUT_MM, exit_bins=bins), 10 * args.histories_ref,
                             cache_dir=args.cache)  # fmt: skip
        hist = gpu_exit(tb, e, t, bins, args.histories_gpu)
        ee = (np.arange(ne) + 0.5) * e * 1.02 / ne
        prim = hist[ee > 0.5 * e]
        ht = prim.sum(0)
        mc_ref = float((ref.exit_t * (1 - np.cos(th))).sum() / ref.exit_t.sum())
        mc_gpu = float((ht * (1 - np.cos(th))).sum() / ht.sum())
        me_ref = float(ref.summary["mean_exit_energy_mev"])
        me_gpu = float((prim.sum(1) * ee[ee > 0.5 * e]).sum() / prim.sum())
        dc, de = mc_gpu / mc_ref - 1, me_gpu / me_ref - 1
        res["thin"][str(e)] = {
            "thickness_mm": t,
            "one_minus_cos": {"reference": mc_ref, "gpu": mc_gpu, "diff": dc},
            "mean_energy": {"reference": me_ref, "gpu": me_gpu, "diff": de},
            "pass": abs(dc) <= LIMITS["one_minus_cos"] and abs(de) <= LIMITS["mean_energy"],
        }
        print(f"thin  {e:4.0f} MeV {t} mm  <1-cos> {100 * dc:+.1f}%  mean E {100 * de:+.2f}%", flush=True)
    res["seconds"] = round(time.time() - t0, 1)
    failed = [f"{k} {e}" for k in ("depth", "nomsc", "thin") for e, v in res[k].items() if not v["pass"]]
    res["failed"] = failed
    (args.out / "summary.json").write_text(json.dumps(res, indent=1))
    md = [f"# 電子輸運：GPU 對 Geant4 參考程式\n\n引擎 {res['engine']}；參考 {res['reference']}；{res['seconds']} 秒\n",
          "| 組 | 能量 MeV | 參考 | GPU | 差 | 門檻 | 結果 |", "|---|---|---|---|---|---|---|"]  # fmt: skip

    def row(name: str, e: str, ref: float, gpu: float, diff: float, limit: float, fmt: str) -> str:
        ok = "✓" if abs(diff) <= limit else "✗"
        return f"| {name} | {e} | {ref:{fmt}} | {gpu:{fmt}} | {100 * diff:+.2f}% | ±{100 * limit:.1f}% | {ok} |"

    for e, v in res["depth"].items():
        md.append(row("depth R50 mm", e, v["reference"]["r50_mm"], v["gpu"]["r50_mm"], v["r50_diff"], LIMITS["r50"],
                      ".2f"))  # fmt: skip
    for e, v in res["nomsc"].items():
        md.append(row("nomsc R50 mm", e, v["reference"]["r50_mm"], v["gpu"]["r50_mm"], v["r50_diff"],
                      LIMITS["r50_nomsc"], ".2f"))  # fmt: skip
    for e, v in res["thin"].items():
        c, m = v["one_minus_cos"], v["mean_energy"]
        md.append(row("thin 〈1−cos θ〉", e, c["reference"], c["gpu"], c["diff"], LIMITS["one_minus_cos"], ".5f"))
        md.append(row("thin 平均動能 MeV", e, m["reference"], m["gpu"], m["diff"], LIMITS["mean_energy"], ".4f"))
    (args.out / "report.md").write_text("\n".join(md) + "\n")
    print(f"沒過：{', '.join(failed) or '無'}；寫到 {args.out}")
    return 1 if (failed and args.strict) else 0


if __name__ == "__main__":
    sys.exit(main())
