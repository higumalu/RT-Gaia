"""BNCT 參考引擎的驗證報告：kerma 資料、空氣中的射源檢查、水箱（熱中子峰、能量收支、kerma 法對直接沉積法、
S(α,β) 變異測試）、Geant4 對 OpenMC（水箱與修改的 Snyder 頭）。題目與門檻見 `rtgaia_dosecalc.bnct.validate`。

    uv run python scripts/validate-bnct.py --out <目錄> [--histories 1000000] [--threads 8] [--no-openmc] [--strict]

需要 docker 與 OpenTOPAS 映像（Geant4）；OpenMC 那一段另外要 OpenMC 映像與 ENDF/B-VIII.0 資料
（`RTGAIA_OPENMC_DATA`，見管理手冊），沒有就略過。有 ENDF/B-VIII.0 的 Geant4 熱散射資料（`--matched-tsl`、
`RTGAIA_BNCT_MATCHED_TSL` 或 `.rtgaia/tools/geant4-tsl/`）時，另外用跟 OpenMC 同一個熱散射評價跑 Geant4 再比一次。
結果依輸入快取在 `<out>/cache`（重跑只算改過的）。
寫 `summary.json` 與 `report.md`；`--strict` 時有不過的退出碼 1。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any


def _fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:+.2%}" if abs(v) < 1 else f"{v:.4g}"
    return str(v)


def report(res: dict[str, Any]) -> str:
    k, a, w = res["kerma"], res["in_air"], res["water"]
    lines = [
        "# BNCT reference engine validation", "",
        f"Engine: {res['engine_version']}; source: {res['source']} (demo); histories per run: {res['histories']}", "",
        "## Kerma (from G4NDL)", "",
        f"* 10B kerma at 0.0253 eV: {k['b10_kerma_gy_cm2']:.4e} Gy cm2/ppm (sigma {k['b10_sigma_barn']:.1f} b), "
        f"vs literature 8.66e-14: {_fmt(k['b10_vs_literature'])}",
        f"* 1/v check (1 eV vs 0.0253 eV): {k['one_over_v_ratio']:.4f}; nitrogen 1.84% -> 2.2%: "
        f"{k['nitrogen_change_184_to_22']:.4f} of the 2.2% dose",
        f"* ICRU 63 (local only): {k['icru63'] or 'no local table'}",
        f"* pass: {k['pass']}", "",
        "## In-air source check (vacuum slab at the exit)", "",
    ]  # fmt: skip
    for g in ("thermal", "epithermal", "fast"):
        lines.append(f"* {g}: MC {a[g]['mc']:.4e} vs description {a[g]['analytic']:.4e} cm-2 s-1 "
                     f"({_fmt(a[g]['diff'])}, 1 sigma {a[g]['stat']:.2%})")  # fmt: skip
    bq = a["beam_quality"]
    lines += [
        f"* beam quality: phi_epi {bq['phi_epi_cm2_s']:.3e}, phi_th/phi_epi {bq['phi_th_over_phi_epi']:.3f}, "
        f"D_f/phi_epi {bq['fast_dose_per_epi_gy_cm2']:.3e} Gy cm2, "
        f"D_g/phi_epi {bq['gamma_dose_per_epi_gy_cm2']:.3e} Gy cm2, "
        f"J/phi {bq['current_to_flux']:.3f}", f"* pass: {a['pass']}", "",
        "## Water phantom (20 x 20 x 20 cm, demo beam)", "",
        f"* thermal flux peak depth: {w['thermal_peak_mm']:.1f} mm (expected 10-30 mm)",
        f"* energy budget residuals: {', '.join(f'{v:.1e}' for v in w['budget_residual'])}",
        f"* kerma vs direct deposition (30 ppm, depth > 6 mm): boron {_fmt(w['kerma_vs_direct_boron'])}, "
        f"fast {_fmt(w['kerma_vs_direct_fast'])}",
        f"* 10B reactions, collision vs track-length: {_fmt(w['b10_reactions_collision_vs_tracklength'])}; "
        f"energy per reaction {w['b10_energy_per_reaction_mev']:.4f} MeV",
        f"* S(a,b) off: thermal peak value changes {w['sab_off']['peak_value_change']:.1%}, peak at "
        f"{w['sab_off']['thermal_peak_mm']:.1f} mm (must change > 20%)",
        f"* pass: {w['pass']}", "",
    ]  # fmt: skip
    cross = res.get("cross")
    if cross:
        lines += ["## Geant4 vs OpenMC (ENDF/B-VIII.0)", ""]
        if "skipped" in cross:
            lines.append(f"* skipped: {cross['skipped']}")
        else:
            lines += [f"* Geant4 thermal scattering data: {cross['geant4_thermal_data']}; OpenMC: "
                      f"{cross['openmc_library']}",
                      f"* matched run (Geant4 with the ENDF/B-VIII.0 thermal scattering data): "
                      f"{cross['matched_thermal_data'] or 'not available (see the administration guide)'}",
                      "* pass = |sum ratio| <= limit + 3 sigma (sigma from the per-voxel batch uncertainties)",
                      ""]  # fmt: skip
            for case in ("water", "snyder_head"):
                c = cross[case]
                for part, title in (("compare", "each code with its own library"),
                                    ("matched", "same thermal scattering evaluation")):  # fmt: skip
                    if part not in c:
                        continue
                    lines += [f"### {case}: {title}", "",
                              "| quantity | region | sum G4/OpenMC - 1 | 1 sigma | max profile diff | limit | pass |",
                              "|---|---|---|---|---|---|---|"]  # fmt: skip
                    for key, v in c[part].items():
                        lines.append(f"| {key} | {v['region']} | {v['sum_ratio_minus_1']:+.2%} | "
                                     f"{v['stat_1sigma']:.2%} | {v['max_profile_diff']:.1%} | {v['limit']:.0%} | "
                                     f"{v['pass']} |")  # fmt: skip
                    lines.append("")
                if "tsl_effect" in c:
                    eff = ", ".join(f"{k} {v:+.2%}" for k, v in c["tsl_effect"].items())
                    lines += [f"* thermal scattering evaluation effect (Geant4 built-in / ENDF/B-VIII.0 - 1): {eff}",
                              ""]  # fmt: skip
                extra = {k: v for k, v in c.items() if k not in ("compare", "matched", "tsl_effect")}
                lines += [f"{json.dumps(extra)}", ""]
            lines.append(f"* pass: {cross['pass']}")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--histories", type=int, default=1_000_000)
    ap.add_argument("--threads", type=int, default=None)
    ap.add_argument("--no-openmc", action="store_true")
    ap.add_argument("--strict", action="store_true")
    ap.add_argument("--matched-tsl", type=Path, default=None,
                    help="Geant4 ThermalScattering directory with the ENDF/B-VIII.0 data (default: "
                         "RTGAIA_BNCT_MATCHED_TSL or .rtgaia/tools/geant4-tsl/...)")  # fmt: skip
    args = ap.parse_args()
    from rtgaia_dosecalc.bnct import g4run, validate

    if not g4run.status()["ready"]:
        print(f"Geant4 not available: {g4run.status()['reason']}", file=sys.stderr)
        return 2
    args.out.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    res = validate.run_all(args.histories, cache_dir=args.out / "cache", threads=args.threads,
                           openmc=not args.no_openmc, matched_tsl=args.matched_tsl)  # fmt: skip
    res["wall_seconds"] = time.time() - t0
    (args.out / "summary.json").write_text(json.dumps(res, indent=1, default=float), encoding="utf-8")
    text = report(res)
    (args.out / "report.md").write_text(text, encoding="utf-8")
    print(text)
    ok = all(res[k].get("pass", True) for k in ("kerma", "in_air", "water")) and res.get("cross", {}).get("pass", True)
    return 0 if ok or not args.strict else 1


if __name__ == "__main__":
    sys.exit(main())
