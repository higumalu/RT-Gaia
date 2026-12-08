"""近接治療 Monte Carlo（`rtgaia_dosecalc.brachy.mc`）在水裡算 TG-43 參數：Λ、g_L(r)、F(r, θ)；跟本機的共識資料比，
並（`--write`）產生內建示範射源的 TG-43 表（`brachy/sources/rtgaia-demo-hdr-ir192.json`）。需要 NVIDIA GPU 與 docker
（OpenTOPAS 映像：截面用 Geant4 算，快取在 `--cache`）。

    uv run python scripts/brachy-mc-tg43.py --cache .rtgaia/brachy-mc-cache [--compare mhdr-v2] [--write] [--out x.json]

水立方體（邊長 2 × `--half` mm、`--spacing` mm 的體素）中心一個停留點；體素平均的幾何效應在萃取時扣掉（`validate`）。
射源模型（示範）：銥核心直徑 0.65 mm、長 3.6 mm，不鏽鋼外殼直徑 0.9 mm、z 從 −2.1 到 +2.4 mm（尖端在 +z），後面接
30 mm、直徑 0.7 mm 的不鏽鋼導線 —— 尺寸接近常見的 HDR 射源，但不代表任何商用射源。F(r, θ) 從 r ＝ 0.5 cm 起
（0.25 cm 在軸附近的體素跟射源外殼重疊，萃取不可靠；TG-43 在 r < r_min 取 r_min 的值）。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DEMO_PATH = ROOT / "packages/rtgaia-dosecalc/src/rtgaia_dosecalc/brachy/sources/rtgaia-demo-hdr-ir192.json"
LOCAL = ROOT / ".rtgaia/validation-data/brachy"
DEMO_MODEL = {"core": {"radius_mm": 0.325, "z_mm": [-1.8, 1.8], "material": "iridium"},
              "capsule": {"radius_mm": 0.45, "z_mm": [-2.1, 2.4], "material": "steel"},
              "cable": {"radius_mm": 0.35, "length_mm": 30.0}}  # fmt: skip
R_CM = [0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 10.0]
THETA = [0, 1, 2, 3, 5, 7, 10, 12, 15, 20, 25, 30, 35, 40, 45, 50, 60, 70, 75, 80, 85, 90, 95, 100, 105, 110, 120,
         130, 135, 140, 145, 150, 155, 160, 165, 168, 170, 173, 175, 177, 178, 179, 180]  # fmt: skip


def compact_json(doc: dict) -> str:
    """縮排的 JSON，但數字的陣列放一行（表比較好讀、diff 比較小）。"""
    text = json.dumps(doc, indent=1, ensure_ascii=False)
    def inline(m: re.Match) -> str:
        return "[" + ", ".join(x.strip() for x in m.group(1).split(",")) + "]"

    return re.sub(r"\[\s+([-0-9.eE+,\s]+?)\s+\]", inline, text)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", type=Path, default=ROOT / ".rtgaia/brachy-mc-cache")
    ap.add_argument("--half", type=float, default=200.0, help="水立方體的半邊（mm）")
    ap.add_argument("--spacing", type=float, default=1.0)
    ap.add_argument("--histories", type=float, default=4e9)
    ap.add_argument("--compare", default="mhdr-v2", help="本機共識資料的 id（沒有就不比）")
    ap.add_argument("--write", action="store_true", help="寫內建示範射源的 TG-43 表")
    ap.add_argument("--out", type=Path, default=None, help="萃取的參數另存 JSON")
    args = ap.parse_args()

    from rtgaia_dosecalc.brachy import mc, validate
    from rtgaia_dosecalc.brachy.sources import TG43Source
    from rtgaia_dosecalc.engines import topas

    t0 = time.time()
    xs = mc.build_xs(args.cache, image=topas.IMAGE, g4data=topas.g4data())
    model = mc.SourceModel.from_dict(DEMO_MODEL, "Ir-192")
    kd2 = mc.air_kerma_strength_per_history(xs, model, args.cache, histories=100_000_000)
    d, s, corner = validate.water_run(xs, model, half_mm=args.half, spacing_mm=args.spacing,
                                      histories=int(args.histories), kd2=kd2)  # fmt: skip
    t_mc = time.time() - t0
    length = (DEMO_MODEL["core"]["z_mm"][1] - DEMO_MODEL["core"]["z_mm"][0]) / 10  # type: ignore[index]
    params = validate.tg43_from_dose(d, corner, args.spacing, length, r_cm=R_CM, theta_deg=THETA)
    n = d.shape[0] // 2
    i1 = n + int(round(10 / args.spacing))
    print(f"MC {t_mc:.0f} s, {args.histories:.3g} histories; Λ = {params['lam']:.4f} cGy h-1 U-1; "
          f"1σ at (1 cm, 90°) {s[n, n, i1] / d[n, n, i1] * 100:.2f}% per voxel")  # fmt: skip
    print("r_cm  g_L  " + " ".join(f"{r:g}" for r in R_CM))
    print("g_L      " + " ".join(f"{v:.4f}" for v in params["g_L"]))
    summary: dict = {"lambda": params["lam"], "params": params, "kd2_ugy_m2_per_history": kd2}
    ref_path = LOCAL / f"{args.compare}.json"
    if args.compare and ref_path.exists():
        ref = TG43Source.from_dict(json.loads(ref_path.read_text()), "local")
        cmp = validate.compare(params, ref)
        g = np.asarray(cmp["g_ratio"])
        f = np.asarray(cmp["f_ratio"])
        dr = np.asarray(cmp["dose_ratio"])
        th = np.asarray(THETA)
        mid = (th >= 10) & (th <= 170)
        rr = np.asarray(R_CM)
        ok_r = (rr >= 0.5) & (rr <= 8)
        print(f"vs {ref.name}: Λ ratio {cmp['lambda_ratio']:.4f}")
        print("g_L ratio " + " ".join(f"{v:.3f}" for v in g))
        print(f"F ratio 10–170°, r 0.5–8 cm: mean {np.nanmean(f[np.ix_(mid, ok_r)]):.4f}, "
              f"max |dev| {np.nanmax(np.abs(f[np.ix_(mid, ok_r)] - 1)):.4f}")
        print(f"dose-rate ratio 10–170°, r 0.5–8 cm: mean {np.nanmean(dr[np.ix_(mid, ok_r)]):.4f}, "
              f"max |dev| {np.nanmax(np.abs(dr[np.ix_(mid, ok_r)] - 1)):.4f}")
        for lab, sel in (("0–5°", th <= 5), ("175–180°", th >= 175)):
            print(f"F ratio {lab}: " + " ".join(f"{np.nanmean(f[np.ix_(sel, [j])]):.3f}" for j in range(len(R_CM))))
        summary["compare"] = {"reference": ref.id, "lambda_ratio": cmp["lambda_ratio"], "g_ratio": g.tolist(),
                              "f_ratio": f.tolist(), "dose_ratio": dr.tolist()}  # fmt: skip
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(summary, indent=1))
    if args.write:
        f = np.asarray(params["F"], dtype=np.float64)
        f = np.where(np.isfinite(f), f, np.nan)
        # 少數沒有體素的格（極小角度 × 小 r）：沿 r 取最近的值
        for i in range(f.shape[0]):
            row = f[i]
            good = np.isfinite(row)
            if not good.all() and good.any():
                f[i] = np.interp(np.arange(len(row)), np.flatnonzero(good), row[good])
        f[THETA.index(90)] = 1.0
        f_r = [r for r in R_CM if r >= 0.5]
        f = f[:, [R_CM.index(r) for r in f_r]]
        doc = {
            "id": "rtgaia-demo-hdr-ir192", "name": "RT-Gaia generic HDR Ir-192 (demo)",
            "manufacturer": "RT-Gaia (demo)",
            "model": "RTG-DEMO-HDR", "isotope": "Ir-192", "kind": "HDR", "active_length_cm": round(length, 4),
            "dose_rate_constant": round(params["lam"], 4),
            "radial_dose": {"r_cm": R_CM, "g_L": [round(v, 4) for v in params["g_L"]]},
            "anisotropy": {"r_cm": f_r, "theta_deg": THETA, "F": [[round(v, 4) for v in row] for row in f]},
            "anisotropy_factor_1d": None, "match": ["RTG-DEMO-HDR"], "demo": True,
            "reference": ("Generated by RT-Gaia's brachytherapy Monte Carlo (scripts/brachy-mc-tg43.py): generic "
                          "Ir-192 source (iridium core 0.65 mm x 3.6 mm, AISI 316L capsule 0.9 mm diameter, "
                          "30 mm steel cable 0.7 mm diameter) in a "
                          f"{2 * args.half / 10:g} cm water cube, {args.spacing:g} mm voxels, {args.histories:.3g} "
                          "photons. Demo data: not a commercial source model."),
            "licence_note": "Part of RT-Gaia (same licence as the code); no third-party data.",
            "mc_model": DEMO_MODEL,
        }  # fmt: skip
        DEMO_PATH.write_text(compact_json(doc) + "\n")
        print(f"wrote {DEMO_PATH}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
