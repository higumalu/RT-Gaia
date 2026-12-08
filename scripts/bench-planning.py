"""逆向計畫的品質基準：C 形假體（照 AAPM TG-119 的文字描述自己產生）跑完整流程（CCCS 最佳化 → 可照射計畫 → MC），
印每種技術的條件值、MU、時間。改最佳化之前、之後各跑一次比較。

用法（要 NVIDIA GPU 與 OpenTOPAS 的物理表）：

    uv run python scripts/bench-planning.py                       # 預設：IMRT step-and-shoot、sliding window、VMAT
    uv run python scripts/bench-planning.py --techniques vmat --hard --json out.json

假體：水 300 × 300 × 200 mm（4 mm）；PTV ＝ 半徑 15–37 mm、|z| ≤ 40、開口朝後（+y）的 C；core ＝ 半徑 10 mm、
|z| ≤ 50 的圓柱。條件（TG-119 C 形的「easy」）：PTV D95 ≥ 50 Gy、D10 ≤ 55 Gy（目標），core D10 ≤ 25 Gy（硬限制）；
`--hard` 改成 core ≤ 10 Gy。25 次。IMRT 9 個等角度射束、VMAT 兩條全弧。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
TECHNIQUES = {
    "imrt": {"technique": "imrt"},
    "sliding": {"technique": "imrt", "options": {"imrt_delivery": "sliding_window"}},
    "vmat": {"technique": "vmat"},
}


def phantom(sp: float):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc import phantoms

    hu, g = phantoms.water_box((300, 300, 200), sp, air_margin_mm=20)
    nk, nj, ni = hu.shape
    xs = g.origin[0] + np.arange(ni) * sp
    ys = g.origin[1] + np.arange(nj) * sp
    zs = g.origin[2] + np.arange(nk) * sp
    Z, Y, X = np.meshgrid(zs, ys, xs, indexing="ij")
    r = np.hypot(X, Y)
    th = np.degrees(np.arctan2(Y, X))
    ptv = (np.abs(Z) <= 40) & (r >= 15) & (r <= 37) & ~(np.abs(th - 90) < 45)
    core = (np.abs(Z) <= 50) & (r <= 10)
    body = hu > -500
    return hu, g, {"ptv": ptv, "core": core, "body": body}


def goalset(hard: bool, core_limit: float | None = None) -> dict:
    return {
        "fractions": 25,
        "prescription": [{"structure_id": "ptv", "name": "PTV", "dose_gy": 50.0}],
        "goals": [
            {"structure": "PTV", "structure_id": "ptv", "metric": "dose_at_volume", "op": ">=", "value": 50,
             "params": {"volume": 95}, "role": "objective", "priority": 1},
            {"structure": "PTV", "structure_id": "ptv", "metric": "dose_at_volume", "op": "<=", "value": 55,
             "params": {"volume": 10}, "role": "objective", "priority": 2},
            {"structure": "Core", "structure_id": "core", "metric": "dose_at_volume", "op": "<=",
             "value": core_limit if core_limit is not None else (10 if hard else 25), "params": {"volume": 10},
             "role": "constraint"},
        ],
    }  # fmt: skip


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--techniques", default="imrt,sliding,vmat")
    ap.add_argument("--hard", action="store_true")
    ap.add_argument("--core-limit", type=float, default=None, help="core D10 的上限（Gy；預設 easy 25、hard 10）")
    ap.add_argument("--histories", type=int, default=500_000_000)
    ap.add_argument("--spacing", type=float, default=4.0)
    ap.add_argument("--model", default="demo-6x")
    ap.add_argument("--beamlet", type=float, default=5.0)
    ap.add_argument("--fluence-only", action="store_true", help="只做通量最佳化（理想通量 c0，不做可照射計畫與 MC）")
    ap.add_argument("--set", action="append", default=[], help="其他情境選項 key=value（JSON 值），可重複")
    ap.add_argument("--work", default=str(ROOT / ".rtgaia" / "tmp" / "bench-planning"))
    ap.add_argument("--json", default="")
    args = ap.parse_args()

    from rtgaia_dosecalc import beam_models
    from rtgaia_dosecalc.ct_calibration import builtin_calibration
    from rtgaia_dosecalc.planning import dual, run, vmat
    from rtgaia_dosecalc.planning.package import PlanInput
    from rtgaia_dosecalc.water import MILLENNIUM_120

    model = next(m for m in beam_models.builtin_models() if m["model_id"] == args.model)
    if dual.is_dual(model):
        lay = dual.layers_for(model)
        bounds, layers = [float(v) for v in lay.effective], {"lower": list(lay.lower), "upper": list(lay.upper)}
    else:
        hd = model.get("mlc_family") == beam_models.HD120
        bounds = list(beam_models.HD120_BOUNDARIES_MM if hd else MILLENNIUM_120)
        layers = None
    hu, g, masks = phantom(args.spacing)
    defaults = {"isocenter_lps": [0.0, 0.0, 0.0], "sad_mm": 1000.0, "patient_position": "HFS",
                "leaf_boundaries_mm": bounds, "layers": layers}  # fmt: skip
    beams = [{"name": f"G{a:03d}", "gantry_deg": float(a), "collimator_deg": 0.0, "couch_deg": 0.0,
              **{k: v for k, v in defaults.items() if k != "layers"}} for a in range(0, 360, 40)]  # fmt: skip
    from dataclasses import asdict

    arcs = [asdict(a) for a in vmat.default_arcs()]
    rows = []
    work = Path(args.work)
    for name in [t.strip() for t in args.techniques.split(",") if t.strip()]:
        spec = TECHNIQUES[name]
        opts = {"calc_spacing_mm": args.spacing, "candidates": 1, "anchors": False, "mc_histories": args.histories,
                "beamlet_mm": args.beamlet, "deliverable": not args.fluence_only, **spec.get("options", {}),
                **{k: json.loads(v) for k, v in (x.split("=", 1) for x in args.set)}}  # fmt: skip
        scenario = {"technique": spec["technique"], "beams": beams if spec["technique"] == "imrt" else [],
                    "arcs": arcs if spec["technique"] == "vmat" else [], "isocenter": [0.0, 0.0, 0.0],
                    "options": opts, "beam_defaults": defaults}  # fmt: skip
        inp = PlanInput(
            ct_hu=hu, ct_grid=g, calc_grid=g, calibration=builtin_calibration(), beam_model=model,
            structures=[{"structure_id": "ptv", "name": "PTV", "role": "target"},
                        {"structure_id": "core", "name": "Core", "role": "oar"},
                        {"structure_id": "body", "name": "BODY", "role": "body"}],
            masks=masks, goalset=goalset(args.hard, args.core_limit), scenario=scenario,
        )  # fmt: skip
        out = work / name / "out"
        out.mkdir(parents=True, exist_ok=True)
        t0 = time.time()
        doc = run.run(inp, out, lambda *a: None)
        for c in doc["candidates"]:
            ev = [e["value"] for e in c["evaluation"]]
            rows.append({"technique": name, "candidate": c["kind"], "model": args.model, "hard": args.hard,
                         "ptv_d95": ev[0], "ptv_d10": ev[1], "core_d10": ev[2], "feasible": c["feasible"],
                         "total_mu": c.get("total_mu"), "mc_vs_cccs": (c.get("mc_vs_cccs") or {}).get("median"),
                         "seconds": round(time.time() - t0, 1),
                         "normalization": (c.get("normalization") or {}).get("factor")
                         if (c.get("normalization") or {}).get("applied") else None,
                         "checks": {k["check"]: k["detail"] for k in c.get("checks") or []},
                         "timings": c.get("timings")})  # fmt: skip
            r = rows[-1]
            mu = f"{r['total_mu']:8.1f}" if r["total_mu"] is not None else "       –"
            ratio = f"{r['mc_vs_cccs']:.3f}" if r["mc_vs_cccs"] is not None else "    –"
            print(f"{name:8s} {c['kind']:15s} PTV D95 {r['ptv_d95']:6.2f}  D10 {r['ptv_d10']:6.2f}  "
                  f"core D10 {r['core_d10']:6.2f}  MU {mu}  MC/CCCS {ratio}  {r['seconds']:6.1f} s  "
                  f"{'×' + format(r['normalization'], '.3f') + '  ' if r['normalization'] else ''}"
                  f"{'ok' if r['feasible'] else 'constraint missed'}"
                  f"{'  ' + json.dumps(r['timings']) if r['timings'] else ''}", flush=True)  # fmt: skip
    if args.json:
        Path(args.json).write_text(json.dumps(rows, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
