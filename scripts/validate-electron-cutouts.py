"""電子 cutout 的輸運：GPU Monte Carlo 對 OpenTOPAS（同一個寬平行射束、同一個幾何）。只檢查輸運（cutout 邊緣的散射、
穿透、空氣間隙），不需要射束模型：

    空氣 ── cutout 板（Cerrobend 或鉛，厚 `--plate-mm`，中間方孔或圓孔）── 空氣間隙 `--gap-mm` ── 水

GPU 端整個幾何體素化（孔的邊緣對齊體素邊界）；OpenTOPAS 用板 ＋ 空氣子體積的真實幾何。比中心軸 PDD（R50、dmax）、
dmax 的 x 剖面（50 % 寬度、80–20 % 半影）與輸出（dmax 的絕對劑量）。需要 NVIDIA GPU 與 docker。

    uv run python scripts/validate-electron-cutouts.py --out .rtgaia/validation-runs/electron-cutouts \\
        [--energies 6,12,20] [--cutouts sq20,sq40,sq60,sq100,ci30] [--plate cerrobend]

門檻（E1 的起點，見電子劑量研究報告）：PDD 與剖面 1 %／1 mm、輸出 ≤ 1 %。寫 `summary.json` 與 `report.md`。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
VOX = 1.0
"""體素（mm）：x、y、z 都一樣；cutout 的尺寸用整數 mm。"""
HALF = 100.0
"""側向半寬（mm）：假體 ±100 mm。"""
BEAM_MARGIN = 15.0
"""射束照到 cutout 外緣再 15 mm（板 13 mm 的 Cerrobend 擋得住 20 MeV 電子；照更大只是浪費歷史數、讓參考的雜訊變大）。"""


def beam_half(cutout: str) -> float:
    return min(HALF - 5.0, float(cutout[2:]) / 2 + BEAM_MARGIN)
AIR = ("air", 0.001205, {"C": 0.000124, "N": 0.755268, "O": 0.231781, "Ar": 0.012827})
CERROBEND = ("cerrobend", 9.38, {"Bi": 0.50, "Pb": 0.267, "Sn": 0.133, "Cd": 0.10})
LEAD = ("lead", 11.35, {"Pb": 1.0})
PLATES = {"cerrobend": CERROBEND, "lead": LEAD}
LIMITS = {"dose": 0.01, "mm": 1.0, "output": 0.01}


def cutout_mask(name: str, n: int) -> np.ndarray:
    """(n, n) bool：孔（True）。`sq40` ＝ 40 mm 方孔、`ci30` ＝ 直徑 30 mm 圓孔；中心在網格中央。"""
    c = (np.arange(n) + 0.5) * VOX - n * VOX / 2
    xx, yy = np.meshgrid(c, c, indexing="xy")
    size = float(name[2:])
    if name.startswith("sq"):
        return (np.abs(xx) < size / 2) & (np.abs(yy) < size / 2)
    if name.startswith("ci"):
        return np.hypot(xx, yy) < size / 2
    raise ValueError(f"cutout 名稱要 sqNN 或 ciNN：{name}")


def geometry(e: float, plate: tuple, plate_mm: float, gap_mm: float) -> tuple[float, float, float]:
    """(板上表面 z、水面 z、網格總深) mm；z ＝ 0 是網格上緣（射束從這裡進來）。"""
    top = 5.0
    water = top + plate_mm + gap_mm
    depth = water + np.ceil((e * 6.0 + 10.0) / 10.0) * 10.0
    return top, water, depth


def gpu_run(tb, names: list[str], e: float, cutout: str, plate: tuple, plate_mm: float, gap_mm: float,  # type: ignore[no-untyped-def]
            histories: int) -> np.ndarray:  # fmt: skip
    from rtgaia_dosecalc.gpumc import tables, transport

    top, water, depth = geometry(e, plate, plate_mm, gap_mm)
    n = int(2 * HALF / VOX)
    nz = int(round(depth / VOX))
    z = (np.arange(nz) + 0.5) * VOX
    mat = np.full((nz, n, n), names.index("air"), np.uint8)
    rho = np.full(mat.shape, AIR[1], np.float32)
    hole = cutout_mask(cutout, n)
    in_plate = (z > top) & (z < top + plate_mm)
    for k in np.flatnonzero(in_plate):
        mat[k][~hole] = names.index(plate[0])
        rho[k][~hole] = plate[1]
    mat[z > water] = tables.WATER
    rho[z > water] = 1.0
    bh = beam_half(cutout)
    src = transport.Source("parallel", origin=(0.0, 0.0, -0.01), direction=(0.0, 0.0, 1.0), ex=(1.0, 0.0, 0.0),
                           ey=(0.0, 1.0, 0.0), hx=bh, hy=bh, energies_mev=[e], weights=[1.0],
                           particle="electron")  # fmt: skip
    r = transport.simulate(tb, mat, rho, (VOX, VOX, VOX), (-HALF, -HALF, 0.0), src, histories)
    dose = transport.dose_gy_per_history(r.edep_mev, rho, (VOX, VOX, VOX))
    return dose[z > water]  # (nz_water, n, n) Gy／入射電子


def topas_run(workdir: Path, e: float, cutout: str, plate: tuple, plate_mm: float, gap_mm: float,
              histories: int) -> np.ndarray:  # fmt: skip
    from rtgaia_dosecalc.engines import topas

    top, water, depth = geometry(e, plate, plate_mm, gap_mm)
    n = int(2 * HALF / VOX)
    nzw = int(round((depth - water) / VOX))
    size = float(cutout[2:])
    pname, prho, pcomp = plate
    elems = {"Bi": "Bismuth", "Pb": "Lead", "Sn": "Tin", "Cd": "Cadmium"}
    lines = [
        topas._common(topas.threads(), 11),
        "d:Ge/World/HLX = 300 mm", "d:Ge/World/HLY = 300 mm", "d:Ge/World/HLZ = 500 mm",
        's:Ge/World/Material = "G4_AIR"',
        f'sv:Ma/{pname}/Components = {len(pcomp)} ' + " ".join(f'"{elems[k]}"' for k in pcomp),
        f"uv:Ma/{pname}/Fractions = {len(pcomp)} " + " ".join(f"{v:g}" for v in pcomp.values()),
        f"d:Ma/{pname}/Density = {prho} g/cm3",
        's:Ge/Plate/Type = "TsBox"', 's:Ge/Plate/Parent = "World"', f's:Ge/Plate/Material = "{pname}"',
        f"d:Ge/Plate/HLX = {HALF} mm", f"d:Ge/Plate/HLY = {HALF} mm", f"d:Ge/Plate/HLZ = {plate_mm / 2} mm",
        f"d:Ge/Plate/TransZ = {top + plate_mm / 2} mm",
    ]  # fmt: skip
    if cutout.startswith("sq"):
        lines += ['s:Ge/Hole/Type = "TsBox"', f"d:Ge/Hole/HLX = {size / 2} mm", f"d:Ge/Hole/HLY = {size / 2} mm",
                  f"d:Ge/Hole/HLZ = {plate_mm / 2} mm"]  # fmt: skip
    else:
        lines += ['s:Ge/Hole/Type = "TsCylinder"', "d:Ge/Hole/RMin = 0 mm", f"d:Ge/Hole/RMax = {size / 2} mm",
                  f"d:Ge/Hole/HL = {plate_mm / 2} mm"]  # fmt: skip
    lines += [
        's:Ge/Hole/Parent = "Plate"', 's:Ge/Hole/Material = "G4_AIR"',
        's:Ge/Water/Type = "TsBox"', 's:Ge/Water/Parent = "World"', 's:Ge/Water/Material = "G4_WATER"',
        f"d:Ge/Water/HLX = {HALF} mm", f"d:Ge/Water/HLY = {HALF} mm", f"d:Ge/Water/HLZ = {(depth - water) / 2} mm",
        f"d:Ge/Water/TransZ = {water + (depth - water) / 2} mm",
        f"i:Ge/Water/XBins = {n}", f"i:Ge/Water/YBins = {n}", f"i:Ge/Water/ZBins = {nzw}",
        's:Ge/BeamPos/Type = "Group"', 's:Ge/BeamPos/Parent = "World"', "d:Ge/BeamPos/TransZ = -0.01 mm",
        's:So/B/Type = "Beam"', 's:So/B/Component = "BeamPos"', 's:So/B/BeamParticle = "e-"',
        f"d:So/B/BeamEnergy = {e} MeV", "u:So/B/BeamEnergySpread = 0",
        's:So/B/BeamPositionDistribution = "Flat"', 's:So/B/BeamPositionCutoffShape = "Rectangle"',
        f"d:So/B/BeamPositionCutoffX = {beam_half(cutout)} mm", f"d:So/B/BeamPositionCutoffY = {beam_half(cutout)} mm",
        's:So/B/BeamAngularDistribution = "None"', f"i:So/B/NumberOfHistoriesInRun = {histories}",
        's:Sc/D/Quantity = "DoseToMedium"', 's:Sc/D/Component = "Water"', 's:Sc/D/OutputType = "binary"',
        's:Sc/D/OutputFile = "dose"', 's:Sc/D/IfOutputFileAlreadyExists = "Overwrite"',
    ]  # fmt: skip
    (workdir / "run.txt").write_text("\n".join(lines) + "\n")
    topas.run_topas(workdir, "run.txt", label="validate-electron-cutouts")
    d = np.fromfile(workdir / "dose.bin", dtype=np.float64).reshape(nzw, n, n) / histories
    return d


def analyse(d: np.ndarray, cutout: str, profile_depth_mm: float | None = None) -> dict:
    """中心軸 PDD 與 x 剖面。參考的每個 1 mm³ 體素雜訊大：中心軸取中央 a × a mm 平均（a ＝ min(5, 孔寬／4)），
    dmax 與峰值用平滑後（5 mm）的二次擬合；剖面在 y、z 各平均 3 格，深度 `profile_depth_mm`（沒給 ＝ 自己的 dmax；
    大射野的 PDD 在 dmax 附近很平，兩邊各取自己的 dmax 會差 1–2 mm，半影跟著差 —— 比較時用參考的 dmax）。"""
    nz, ny, nx = d.shape
    cy, cx = ny // 2, nx // 2
    a = max(2, min(5, int(float(cutout[2:]) / 4 / VOX)))
    h = a // 2
    cax = d[:, cy - h : cy - h + a, cx - h : cx - h + a].mean(axis=(1, 2))
    z = (np.arange(nz) + 0.5) * VOX
    sm = np.convolve(cax, np.ones(5) / 5, mode="same")
    j = int(np.argmax(sm[2:-2])) + 2
    c = np.polyfit(z[j - 4 : j + 5], cax[j - 4 : j + 5], 2)
    zmax = float(-c[1] / (2 * c[0])) if c[0] < 0 else float(z[j])
    m = float(np.polyval(c, zmax)) if c[0] < 0 else float(sm[j])
    k = j + int(np.argmax(sm[j:] < 0.5 * m))
    r50 = float(z[k - 1] + (sm[k - 1] - 0.5 * m) / (sm[k - 1] - sm[k]) * VOX)
    jj = int(round((profile_depth_mm if profile_depth_mm is not None else zmax) / VOX - 0.5))
    prof = d[max(0, jj - 1) : jj + 2, cy - 1 : cy + 2, :].mean(axis=(0, 1))
    x = (np.arange(nx) + 0.5) * VOX - nx * VOX / 2
    pm = float(prof[cx - h : cx - h + a].mean())

    def edge(level: float) -> float:
        right = prof[cx:]
        i = int(np.argmax(right < level * pm))
        return float(x[cx + i - 1] + (right[i - 1] - level * pm) / (right[i - 1] - right[i]) * VOX)

    return {"dmax_mm": zmax, "dose_max": m, "r50_mm": r50, "width50_mm": 2 * edge(0.5),
            "penumbra_mm": edge(0.2) - edge(0.8), "cax": cax.tolist(), "profile": prof.tolist()}  # fmt: skip


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--energies", default="6,12,20")
    ap.add_argument("--cutouts", default="sq20,sq40,sq60,sq100,ci30")
    ap.add_argument("--plate", default="cerrobend", choices=sorted(PLATES))
    ap.add_argument("--plate-mm", type=float, default=13.0)
    ap.add_argument("--gap-mm", type=float, default=50.0)
    ap.add_argument("--histories-topas", type=int, default=20_000_000)
    ap.add_argument("--histories-gpu", type=int, default=200_000_000)
    ap.add_argument("--cache", type=Path, default=ROOT / ".rtgaia" / "tmp" / "electron-validation")
    args = ap.parse_args()

    from rtgaia_dosecalc.engines import topas
    from rtgaia_dosecalc.gpumc import engine, tables

    plate = PLATES[args.plate]
    extra = (AIR, CERROBEND, LEAD)
    tb = tables.build(args.cache / "gpumc", image=topas.IMAGE, g4data=topas.g4data(), extra=extra)
    names = [m[0] for m in tables.materials(extra)]
    args.out.mkdir(parents=True, exist_ok=True)
    res: dict = {"engine": engine.ENGINE_VERSION, "plate": args.plate, "plate_mm": args.plate_mm, "gap_mm": args.gap_mm,
                 "limits": LIMITS, "cases": {}}  # fmt: skip
    t0 = time.time()
    for e in [float(v) for v in args.energies.split(",") if v]:
        for cut in [c for c in args.cutouts.split(",") if c]:
            with tempfile.TemporaryDirectory(dir=args.cache) as td:
                t = analyse(topas_run(Path(td), e, cut, plate, args.plate_mm, args.gap_mm, args.histories_topas), cut)
            gd = gpu_run(tb, names, e, cut, plate, args.plate_mm, args.gap_mm, args.histories_gpu)
            g = analyse(gd, cut, t["dmax_mm"])
            out = g["dose_max"] / t["dose_max"] - 1
            dr50 = g["r50_mm"] - t["r50_mm"]
            dw = g["width50_mm"] - t["width50_mm"]
            dp = g["penumbra_mm"] - t["penumbra_mm"]
            ok = abs(out) <= LIMITS["output"] and max(abs(dr50), abs(dw), abs(dp)) <= LIMITS["mm"]
            res["cases"][f"{e:g}MeV-{cut}"] = {"gpu": g, "topas": t, "output_diff": out, "r50_diff_mm": dr50,
                                               "width_diff_mm": dw, "penumbra_diff_mm": dp, "pass": ok}  # fmt: skip
            print(f"{e:4.0f} MeV {cut:6s} output {100 * out:+.2f}%  R50 {dr50:+.2f} mm  width50 {dw:+.2f} mm  "
                  f"penumbra {dp:+.2f} mm  {'✓' if ok else '✗'}", flush=True)  # fmt: skip
    res["seconds"] = round(time.time() - t0, 1)
    (args.out / "summary.json").write_text(json.dumps(res, indent=1))
    md = [f"# 電子 cutout：GPU 對 OpenTOPAS\n\n引擎 {res['engine']}；{args.plate} {args.plate_mm} mm、空氣間隙 "
          f"{args.gap_mm} mm；{res['seconds']} 秒\n", "| 情況 | 輸出 | R50 | 50 % 寬度 | 半影 80–20 % | 結果 |",
          "|---|---|---|---|---|---|"]  # fmt: skip
    for k, v in res["cases"].items():
        mark = "✓" if v["pass"] else "✗"
        md.append(f"| {k} | {100 * v['output_diff']:+.2f}% | {v['r50_diff_mm']:+.2f} mm | "
                  f"{v['width_diff_mm']:+.2f} mm | {v['penumbra_diff_mm']:+.2f} mm | {mark} |")  # fmt: skip
    (args.out / "report.md").write_text("\n".join(md) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
