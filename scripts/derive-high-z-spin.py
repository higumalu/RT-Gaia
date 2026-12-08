"""高 Z 元素的多重散射自旋（Mott）因子：從 Geant4 參考程式（opt4，`gpumc/g4ref.py`）的薄箔萃取，寫成
`packages/rtgaia-dosecalc/src/rtgaia_dosecalc/gpumc/high_z_spin.json`。

McKinley–Feshbach 是 αZ 的一階近似，只用在 Z ≤ 40（`tables.SPIN_MAX_Z`）；更高 Z 的自旋效應很大而且是讓大角度散射
**增加**（鉛：沒修正時 GPU 的薄箔〈1 − cos θ〉比 Geant4 少 9 %）。EGSnrc（本機外部比對）跟 Geant4 在鉛箔上差 ≤ 0.6 %，
兩個獨立程式（都用 ELSEPA 部分波的 Mott 截面）有共識 → 從 Geant4 萃取：

    因子(Z, E) ＝ ln〈cos θ〉Geant4 ÷ ln〈cos θ〉GPU（沒有高 Z 自旋修正時）

薄箔的厚度讓 s／λ1 ≈ 0.05（小角度、能量損失小）；只看動能 > 入射一半的電子。GPU 的高 Z 散射模型改了就要重跑。

    uv run python scripts/derive-high-z-spin.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "packages" / "rtgaia-dosecalc" / "src" / "rtgaia_dosecalc" / "gpumc" / "high_z_spin.json"
ELEMENTS = {"Cd": ("G4_Cd", 8.65), "Sn": ("G4_Sn", 7.31), "W": ("G4_W", 19.3), "Pb": ("G4_Pb", 11.35),
            "Bi": ("G4_Bi", 9.747)}  # fmt: skip
ENERGIES = [0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 25.0]
TARGET_Q1 = 0.05


def main() -> int:
    from rtgaia_dosecalc.engines import topas
    from rtgaia_dosecalc.gpumc import g4ref, tables, transport

    cache = ROOT / ".rtgaia" / "tmp" / "electron-validation"
    extra = tuple((f"el_{s}", rho, {s: 1.0}) for s, (_nist, rho) in ELEMENTS.items())
    # 萃取時高 Z 不加自旋修正（基準）：暫時把資料檔當作空的
    tables.HIGH_Z_SPIN_OVERRIDE = {}
    tb = tables.build(cache / "gpumc", image=topas.IMAGE, g4data=topas.g4data(), extra=extra)
    names = [m[0] for m in tables.materials(extra)]
    q = list(tables.QUANTITIES)
    nt, ne = 3142, 40
    th = (np.arange(nt) + 0.5) * np.pi / nt
    out: dict = {"source": f"Geant4 opt4 via gpumc/g4ref.py ({topas.IMAGE}); factor = ln<cos>_G4 / ln<cos>_GPU",
                 "energies_mev": ENERGIES, "factors": {}}  # fmt: skip
    for sym, (nist, rho) in ELEMENTS.items():
        m = names.index(f"el_{sym}")
        row = []
        for e in ENERGIES:
            i = int(np.argmin(np.abs(tb.energies - e)))
            inv_l1 = float(tb.values[q.index("trs_e"), m, i]) * rho / float(tb.rho_ref[m])
            t = TARGET_Q1 / max(inv_l1, 1e-9)
            bins = (ne, e * 1.02, nt, float(np.pi))
            ref = g4ref.simulate(g4ref.Slab(e, t, 1, material=nist, cut_mm=0.01, exit_bins=bins), 2_000_000,
                                 cache_dir=cache)  # fmt: skip
            nx = 41
            mat = np.full((1, nx, nx), m, np.uint8)
            rr = np.full(mat.shape, rho, np.float32)
            src = transport.Source("parallel", origin=(0.0, 0.0, -0.01), direction=(0.0, 0.0, 1.0),
                                   ex=(1.0, 0.0, 0.0), ey=(0.0, 1.0, 0.0), hx=1e-3, hy=1e-3, energies_mev=[e],
                                   weights=[1.0], particle="electron")  # fmt: skip
            r = transport.simulate(tb, mat, rr, (40.0, 40.0, t), (-820.0, -820.0, 0.0), src, 4_000_000,
                                   exit_bins=bins)  # fmt: skip
            ee = (np.arange(ne) + 0.5) * e * 1.02 / ne
            hg = r.exit_hist[ee > 0.5 * e].sum(0)  # type: ignore[index]
            cos_g = float((hg * np.cos(th)).sum() / hg.sum())
            cos_r = float((ref.exit_t * np.cos(th)).sum() / ref.exit_t.sum())
            f = float(np.log(cos_r) / np.log(cos_g))
            row.append(round(f, 4))
            print(f"{sym:2s} {e:6.2f} MeV  t {t * 1000:7.2f} µm  <cos> G4 {cos_r:.5f} GPU {cos_g:.5f}  factor {f:.4f}",
                  flush=True)  # fmt: skip
        out["factors"][sym] = {"z": tables.ATOMIC[sym][0], "values": row}
    OUT.write_text(json.dumps(out, indent=1) + "\n")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
