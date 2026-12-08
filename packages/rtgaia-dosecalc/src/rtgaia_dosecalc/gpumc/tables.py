"""GPU Monte Carlo 的物理資料表：Schneider 25 段材質（＋水、鎢）× 對數能量格子的截面與阻擋本領。

由 `g4tables/g4tables.cc` 在 OpenTOPAS 的官方映像裡產生（同一版 Geant4、同一套 G4EMLOW、同一個物理列表
G4EmStandardPhysics_option4 —— 跟參考引擎 OpenTOPAS 一樣），快取在資料目錄。表是「參考密度」下的每單位長度值；
體素的值 ＝ 表值 × 體素密度 ／ 參考密度（光子截面完全成立；阻擋本領的密度效應用參考密度的，
跟 TOPAS 的可變密度材質同一種近似）。
參考密度取每一段 HU 中點在 Schneider 曲線上的密度。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from ..ct_calibration import (
    _SCHNEIDER_MATERIAL_BOUNDS,
    _SCHNEIDER_WEIGHTS,
    ELEMENTS,
    IMPLANT_MATERIALS,
    PHOTON_IMPLANT_BASE,
    builtin_calibration,
    convert,
)

SOURCE_DIR = Path(__file__).parent / "g4tables"
TABLES_VERSION = 7
"""表的內容或格式改了就加一（快取鍵的一部分）。"""
TUNGSTEN_DENSITY = 19.3
"""g/cm³：jaw 與 MLC 的鎢（Geant4 G4_W 的密度）。"""
DELTA_CUT_MEV = 0.1
"""δ 射線（Møller／Bhabha）的門檻：以上當離散事件、以下算進受限阻擋本領。"""
BREM_CUT_MEV = 0.05
"""制動輻射光子的門檻。"""
GRID = (0.001, 25.0, 400)
"""能量格子（MeV）：最低、最高、點數（對數等距）。"""
QUANTITIES = (
    "phot", "compt", "conv", "se", "moller", "brem_e", "tr_e", "sp", "bhabha", "brem_p", "tr_p",
    "eh_e", "xc_e", "a_e", "trs_e", "eh_p", "xc_p", "a_p", "trs_p", "zeff", "bohr", "t2s_e", "t2s_p",
    *(f"bc_e{j}" for j in range(12)), *(f"bc_p{j}" for j in range(12)),
)  # fmt: skip
"""kernel 的表順序（`transport.cu` 的 Q_*）。後面是混合式彈性散射的衍生量（`elastic`）與
能量損失漲落的係數 `bohr` ＝ 2π r_e² mc² n_e（MeV²／mm 每 MeV 的門檻，參考密度）。"""
C1 = 0.05
"""大角度彈性碰撞的平均自由程至少是 λ1 的這個比例（PENELOPE 的 C1）：越小越準、越慢。"""
ATOMIC = {  # Z、原子量（g/mol）
    "H": (1, 1.008), "C": (6, 12.011), "N": (7, 14.007), "O": (8, 15.999), "Mg": (12, 24.305), "P": (15, 30.974),
    "S": (16, 32.06), "Cl": (17, 35.45), "Ar": (18, 39.948), "Ca": (20, 40.078), "Na": (11, 22.990), "K": (19, 39.098),
    "Ti": (22, 47.867), "Al": (13, 26.982), "W": (74, 183.84), "Pb": (82, 207.2),
    "Bi": (83, 208.98), "Sn": (50, 118.71), "Cd": (48, 112.41),
    "Si": (14, 28.085), "V": (23, 50.942), "Cr": (24, 51.996), "Mn": (25, 54.938), "Fe": (26, 55.845),
    "Co": (27, 58.933), "Ni": (28, 58.693), "Mo": (42, 95.95), "Au": (79, 196.967),
}  # fmt: skip
ME_MEV = 0.51099895
RE_MM = 2.8179403262e-12
ALPHA = 1 / 137.035999
NA = 6.02214076e23
BREM_CUTS = 12
"""制動輻射光子能量的累積分佈取幾個門檻：k_j ＝ k_cut·(E／k_cut)^(j／11)（`g4tables.cc`）。"""
_COLUMNS = (
    "e", "phot", "compt", "conv", "rayl", "se", "se_total", "moller", "brem_e", "tr_e",
    "sp", "bhabha", "brem_p", "tr_p", "annihil", "se_ioni_full", "se_brem_full",
    *(f"bc_e{j}" for j in range(BREM_CUTS)), *(f"bc_p{j}" for j in range(BREM_CUTS)),
    "mott_q1_e", "mott_g2_e", "mott_q1_p", "mott_g2_p",
)  # fmt: skip
"""`mott_*`：Geant4 GS 模型多重散射的 Mott 修正因子（第一動量 Q1、第二對第一動量的比 G2/G1）。"""
G4_DATA_ENV = {
    "G4LEDATA": "G4EMLOW8.8", "G4ENSDFSTATEDATA": "G4ENSDFSTATE3.0", "G4PARTICLEXSDATA": "G4PARTICLEXS4.2",
    "G4LEVELGAMMADATA": "PhotonEvaporation6.1.2", "G4RADIOACTIVEDATA": "RadioactiveDecay6.1.2",
    "G4NEUTRONHPDATA": "G4NDL4.7.1", "G4SAIDXSDATA": "G4SAIDDATA2.0", "G4INCLDATA": "G4INCL1.3",
    "G4ABLADATA": "G4ABLA3.3", "G4PIIDATA": "G4PII1.3", "G4REALSURFACEDATA": "RealSurface2.2",
    "G4CHANNELINGDATA": "G4CHANNELING2.0",
}  # fmt: skip


@dataclass
class Tables:
    energies: np.ndarray
    """(ne,) MeV。"""
    values: np.ndarray
    """(len(QUANTITIES), nmat, ne) float32：截面 1/mm、阻擋本領 MeV/mm，在參考密度下。"""
    rho_ref: np.ndarray
    """(nmat,) g/cm³。"""
    se_total: np.ndarray
    """(nmat, ne) 電子的總阻擋本領（MeV/mm，驗證與射程用）。"""
    mu_tungsten: np.ndarray
    """(ne,) 鎢（19.3 g/cm³）的光子總衰減係數 1/mm（光電＋康普頓＋成對＋雷利）：準直器的穿透。"""
    info: dict[str, Any]

    @property
    def lne0(self) -> float:
        return float(np.log(self.energies[0]))

    @property
    def dlne(self) -> float:
        return float(np.log(self.energies[1] / self.energies[0]))


def reference_densities() -> list[float]:
    """每一段 HU 中點在內建 Schneider 曲線上的密度（g/cm³）；最後一段（鈦）用曲線在那一點的值。"""
    b = np.asarray(_SCHNEIDER_MATERIAL_BOUNDS, dtype=np.float64)
    centers = (b[:-1] + b[1:]) / 2
    return [float(v) for v in convert(builtin_calibration(), centers.astype(np.float32)).density]


WATER = 25
"""材質編號：Schneider 25 段（0–24）之後是水（G4_WATER 的組成，MU 校正的水箱跟 TOPAS 一樣用它）。"""


Material = tuple[str, float, dict[str, float]]

IMPLANT_BASE = WATER + 1
assert IMPLANT_BASE == PHOTON_IMPLANT_BASE
"""病人的材質表：水之後接植入物材料（`ct_calibration.IMPLANT_MATERIALS` 的順序），材料代號 k 是第
`IMPLANT_BASE + k` 號。"""
ORGANIC = frozenset({"H", "C"})


def implant_materials() -> tuple[Material, ...]:
    return tuple((f"implant_{k}", float(v["density"]), dict(v["composition"])) for k, v in IMPLANT_MATERIALS.items())


PATIENT_EXTRA = implant_materials()
"""病人計算的材質表的 `extra`（GPU Monte Carlo、CCCS、電子）：結構的材料覆寫用得到。"""


def implant_mean_ev(key: str) -> float | None:
    """植入物材料的平均激發能：表裡有寫的照它；金屬（沒有 H、C）照 Geant4 的元素值（固態）→ None；其他有機物照組織的
    凝態規則。"""
    v = IMPLANT_MATERIALS[key]
    if v.get("mean_ev"):
        return float(v["mean_ev"])
    if not ORGANIC & set(v["composition"]):
        return None
    return mean_excitation_ev(dict(v["composition"]), float(v["density"]))


def materials(extra: tuple[Material, ...] = ()) -> list[Material]:
    """(名稱, 參考密度 g/cm³, 元素質量分率)：Schneider 25 段 ＋ 水，再接 `extra`（基準題用的鋁等，編號從 26 起）。"""
    out = []
    for i, (w, rho) in enumerate(zip(_SCHNEIDER_WEIGHTS, reference_densities(), strict=True)):
        out.append((f"s{i}", rho, {e: f for e, f in zip(ELEMENTS, w, strict=True) if f > 0}))
    out.append(("water", 1.0, {"H": 0.111894, "O": 0.888106}))
    return out + list(extra)


ICRU37_CONDENSED_EV = {"H": 19.2, "C": 81.0, "N": 82.0, "O": 106.0, "F": 112.0, "Cl": 180.0}
"""ICRU Report 37（1984）的凝態化合物裡元素的平均激發能（eV）；其他元素用元素值 × 1.13（`ELEMENT_EV`）。"""
ELEMENT_EV = {"Na": 149.0, "Mg": 156.0, "Al": 166.0, "Si": 173.0, "P": 173.0, "S": 180.0, "Ar": 188.0, "K": 190.0,
              "Ca": 191.0, "Ti": 233.0, "W": 727.0, "Pb": 823.0, "Bi": 823.0, "Sn": 488.0, "Cd": 469.0, "V": 245.0,
              "Cr": 257.0, "Mn": 272.0, "Fe": 286.0, "Co": 297.0, "Ni": 311.0, "Mo": 424.0, "Au": 790.0}  # fmt: skip
WATER_EV = 78.0
"""ICRU 90 的水（G4_WATER）。ICRU 37 的凝態規則算出來的水是 75.3 eV：組織照同一個規則算再 × 78／75.3，跟水一致。"""
GAS_DENSITY = 0.1
"""比這低的（Schneider 的空氣段）是氣體：照 Geant4 用元素的值（不套凝態規則）。"""


def _bragg_condensed_ev(comp: dict[str, float]) -> float:
    num = den = 0.0
    for sym, frac in comp.items():
        z, amass = ATOMIC[sym]
        i_ev = ICRU37_CONDENSED_EV.get(sym, 1.13 * ELEMENT_EV.get(sym, 0.0))
        if i_ev <= 0:
            raise ValueError(f"沒有 {sym} 的平均激發能")
        w = frac * z / amass
        num += w * np.log(i_ev)
        den += w
    return float(np.exp(num / den))


def mean_excitation_ev(comp: dict[str, float], rho: float) -> float | None:
    """組織的平均激發能（eV）：ICRU 37 凝態 Bragg 加成 × (78／75.3)（讓水 ＝ ICRU 90 的 78 eV）。氣體與純元素回 None
    （照 Geant4）。照元素建的組織 Geant4 會用氣態元素值（O 95、H 19.2）推，軟組織只有約 69 eV、阻擋本領高約 1 %。"""
    if rho < GAS_DENSITY or len(comp) < 2:
        return None
    return _bragg_condensed_ev(comp) * WATER_EV / _bragg_condensed_ev({"H": 0.111894, "O": 0.888106})


NIST_MATERIALS = {"water": "G4_WATER"}
"""建表時直接用 Geant4 NIST 材質的（平均激發能與密度效應照它的）：水的 I ＝ 78 eV（ICRU 90，參考引擎的 G4_WATER）。
照元素組成建的話 Geant4 用元素的 I 照 Bragg 法則推，水只有約 69 eV → 阻擋本領高約 1 %、電子射程短約 1 %。"""


def material_lines(extra: tuple[Material, ...] = ()) -> list[str]:
    out = []
    for name, rho, comp in materials(extra):
        if name in NIST_MATERIALS:
            tail = f" nist {NIST_MATERIALS[name]}"
        else:
            base = name.removeprefix("p_")  # 質子引擎的電子／光子表：材質名稱前面加 p_
            i_ev = (implant_mean_ev(base.removeprefix("implant_")) if base.startswith("implant_")
                    else mean_excitation_ev(comp, rho))  # fmt: skip
            tail = f" I {i_ev:.2f}" if i_ev is not None else ""
        out.append(f"material {name} {rho:.6g} {len(comp)} " + " ".join(f"{e} {f:g}" for e, f in comp.items()) + tail)
    out.append(f"material w {TUNGSTEN_DENSITY} 1 W 1")  # 準直器
    return out


def tables_key(image: str, extra: tuple[Material, ...] = ()) -> str:
    src = (SOURCE_DIR / "g4tables.cc").read_bytes()
    doc = {
        "version": TABLES_VERSION, "image": image, "cuts": [DELTA_CUT_MEV, BREM_CUT_MEV], "grid": GRID,
        "materials": material_lines(extra), "source": hashlib.sha256(src).hexdigest(),
    }  # fmt: skip
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:16]


def _docker(image: str, g4data: Path, mounts: list[tuple[Path, str, str]], script: str, stdin: str | None) -> str:
    cmd = ["docker", "run", "--rm", "-i", "--user", f"{os.getuid()}:{os.getgid()}", "--entrypoint", "sh"]
    cmd += ["-v", f"{g4data}:/Applications/G4Data:ro"]
    for host, ctr, mode in mounts:
        cmd += ["-v", f"{host}:{ctr}:{mode}"]
    for k, v in G4_DATA_ENV.items():
        cmd += ["-e", f"{k}=/Applications/G4Data/{v}"]
    cmd += [image, "-c", script]
    proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=3600)
    if proc.returncode != 0:
        raise RuntimeError(f"g4tables 失敗（exit {proc.returncode}）：{(proc.stderr or proc.stdout)[-1500:]}")
    return proc.stdout


def parse(text: str) -> dict[str, np.ndarray]:
    """g4tables 的輸出 → {材質名稱: (ne, 欄數) 陣列}，另附 `__rho__`。"""
    out: dict[str, Any] = {}
    rho: dict[str, float] = {}
    cur: str | None = None
    rows: list[list[float]] = []
    for line in text.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "material" and len(parts) == 3:
            cur, rows = parts[1], []
            rho[cur] = float(parts[2])
        elif parts[0] == "end" and cur is not None:
            out[cur] = np.asarray(rows, dtype=np.float64)
            cur = None
        elif cur is not None:
            try:
                vals = [float(v) for v in parts]
            except ValueError:
                continue
            if len(vals) == len(_COLUMNS):
                rows.append(vals)
    out["__rho__"] = rho
    return out


def build(cache_dir: Path, *, image: str, g4data: Path, extra: tuple[Material, ...] = ()) -> Tables:
    """有快取就讀；沒有就在容器裡編譯 g4tables、跑一次、存起來（約一分鐘）。`extra` 是接在水後面的額外材質。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = tables_key(image, extra)
    path = cache_dir / f"tables-{key}.npz"
    if not path.exists():
        bdir = cache_dir / f"g4tables-build-{key}"
        if bdir.exists():
            shutil.rmtree(bdir)
        bdir.mkdir(parents=True)
        lo, hi, n = GRID
        stdin = (
            "\n".join([f"cuts {DELTA_CUT_MEV} {BREM_CUT_MEV}", f"grid {lo} {hi} {n}", *material_lines(extra)]) + "\n"
        )
        script = (
            "set -e; cd /work && cmake -DGeant4_DIR=/Applications/GEANT4/geant4-install/lib/cmake/Geant4 /src "
            "> cmake.log 2>&1 && make -j8 > make.log 2>&1 && ./g4tables"
        )
        text = _docker(image, g4data, [(SOURCE_DIR, "/src", "ro"), (bdir, "/work", "rw")], script, stdin)
        parsed = parse(text)
        names = [m[0] for m in materials(extra)]
        missing = [m for m in [*names, "w"] if m not in parsed]
        if missing:
            raise RuntimeError(f"g4tables 少了材質 {missing}")
        arr = np.stack([parsed[m] for m in names])  # (nmat, ne, ncol)
        meta = {"image": image, "key": key, "cuts_mev": [DELTA_CUT_MEV, BREM_CUT_MEV], "grid": GRID}
        if extra:
            meta["extra"] = [[n, r, c] for n, r, c in extra]
        np.savez(
            path, table=arr, tungsten=parsed["w"],
            rho=np.asarray([parsed["__rho__"][m] for m in names]), columns=np.asarray(_COLUMNS),
            info=json.dumps(meta),
        )  # fmt: skip
        shutil.rmtree(bdir, ignore_errors=True)
    return load(path)


def _solve_a(ratio: np.ndarray) -> np.ndarray:
    """Wentzel 分佈的屏蔽參數 A：2A[(1+A) ln(1+1/A) − 1] ＝ ratio（每次碰撞的〈1 − cos θ〉），對數空間二分法。"""
    lo, hi = np.full(ratio.shape, -40.0), np.full(ratio.shape, 6.0)
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        a = np.exp(mid)
        f = 2 * a * ((1 + a) * np.log1p(1 / a) - 1)
        hi = np.where(f > ratio, mid, hi)
        lo = np.where(f > ratio, lo, mid)
    return np.exp(0.5 * (lo + hi))


def mott_factor(x: np.ndarray, beta: np.ndarray, z: float, positron: bool) -> np.ndarray:
    """McKinley–Feshbach：Mott 對 Rutherford 的比值（低 Z）。x ＝ 1 − cos θ；sin(θ/2) ＝ √(x/2)。
    正子的 παZβ 項反號。"""
    sn = np.sqrt(np.clip(x / 2, 0.0, 1.0))
    sign = -1.0 if positron else 1.0
    return 1 - beta**2 * sn**2 + sign * np.pi * ALPHA * z * beta * sn * (1 - sn)


def mott_rmax(beta: np.ndarray, z: float) -> np.ndarray:
    return 1 + np.pi * ALPHA * z * beta / 4


def elastic(
    energies: np.ndarray,
    tr: np.ndarray,
    rho_ref: np.ndarray,
    positron: bool = False,
    extra: tuple[Material, ...] = (),
) -> dict[str, np.ndarray]:
    """混合式彈性散射（PENELOPE 的做法）：大角度碰撞逐次模擬（屏蔽 Rutherford／Wentzel，Molière 屏蔽）、
    小角度的累積成每一步一個偏轉。

    每個元素的截面：σ_el ＝ πk／(A(1+A))、σ1 ＝ 2πk [ln(1+1/A) − 1/(1+A)]，k ＝ Z(Z+1) r_e² (mc²／pcβ)²；
    材質的總和再乘一個係數，讓 λ1 等於 Geant4 表的值（含 Mott 修正）。有效屏蔽參數 A 由 λ_el／λ1 反推。
    大角度碰撞的平均自由程 λ_h ＝ max(λ_el, C1·λ1)；分界 x_c ＝ 1 − cos θ_c 讓 P(x > x_c) ＝ λ_el／λ_h；
    軟散射的 1／λ1 ＝ 總的 − 大角度那部分；軟散射的 1／λ2（P₂ 的輸運截面）從 Wentzel 在 [0, x_c] 的積分，照 λ1 的
    比例縮放（含 Mott）—— kernel 每一步的偏轉用前兩個動量都對的人工分佈（PENELOPE），不是不截斷的 Wentzel
    （尾巴太胖、核心太窄）。回傳的截面是參考密度下的 1/mm。`extra`：接在後面的額外材質（跟 `materials` 同一份）。"""
    nmat, ne = tr.shape
    t = energies
    pc = np.sqrt(t * (t + 2 * ME_MEV))
    beta = pc / (t + ME_MEV)
    sig_el = np.zeros((nmat, ne))
    sig_1 = np.zeros((nmat, ne))
    zeff = np.zeros(nmat)
    for m, (_name, _rho, comp) in enumerate(materials(extra)):
        num = den = 0.0
        for sym, frac in comp.items():
            z, amass = ATOMIC[sym]
            n = float(rho_ref[m]) * 1e-3 * frac / amass * NA  # 原子／mm³
            a = (
                (ALPHA**2 * z ** (2 / 3) / (4 * 0.885**2))
                * (ME_MEV / pc) ** 2
                * (1.13 + 3.76 * (ALPHA * z / beta) ** 2)
            )
            k = z * (z + 1) * RE_MM**2 * (ME_MEV / (pc * beta)) ** 2
            sig_el[m] += n * np.pi * k / (a * (1 + a))
            sig_1[m] += n * 2 * np.pi * k * (np.log1p(1 / a) - 1 / (1 + a))
            num += n * z * (z + 1) * z
            den += n * z * (z + 1)
        zeff[m] = num / den if den > 0 else 1.0
    f = np.where(sig_1 > 0, tr / np.maximum(sig_1, 1e-300), 1.0)
    sig_el *= f
    ratio = np.clip(tr / np.maximum(sig_el, 1e-300), 1e-12, 0.999)
    a_eff = _solve_a(ratio)
    inv_h = np.minimum(sig_el, tr / C1)
    q = inv_h / np.maximum(sig_el, 1e-300)
    xc = np.clip(2 * a_eff * (1 + a_eff) / (q + a_eff) - 2 * a_eff, 0.0, 2.0)
    # 大角度碰撞用 Mott 修正做拒絕抽樣（接受率 R(x)／R_max）：被接受的那部分的〈x〉要從總的 1／λ1 扣掉，
    # 剩下的給軟散射 —— 總 λ1 維持 Geant4 的值，大角度（反散射）變少、小角度擴散相對變多
    hard = np.zeros((nmat, ne))
    u = (np.arange(400) + 0.5) / 400  # 在 [F(x_c), 1] 均勻取點（反函數抽樣的變數）
    for m in range(nmat):
        a, x0 = a_eff[m][:, None], xc[m][:, None]
        fc = (1 + a) * (1 - 2 * a / (x0 + 2 * a))
        uu = fc + (1 - fc) * u[None, :]
        x = 2 * a * uu / (1 + a - uu)
        r = mott_factor(x, beta[:, None], zeff[m], positron) / mott_rmax(beta[:, None], zeff[m])
        hard[m] = inv_h[m] * (x * r).mean(axis=1)
    trs = np.maximum(tr - hard, 0.0)
    # 軟散射的第一、第二輸運截面（Wentzel p(x) ＝ 2A(1+A)／(x+2A)² 在 [0, x_c]；1 − P₂ ＝ 1.5·x(2 − x)）
    a, x0 = a_eff, xc
    lg = np.log1p(x0 / (2 * a))
    i1 = 2 * a * (1 + a) * (lg + 2 * a / (x0 + 2 * a) - 1)
    i2 = 2 * a * (1 + a) * (x0 - 4 * a * lg - 4 * a * a / (x0 + 2 * a) + 2 * a)
    t1w = sig_el * i1
    t2w = sig_el * 1.5 * (2 * i1 - i2)
    t2s = np.where(t1w > 0, t2w * trs / np.maximum(t1w, 1e-300), 3.0 * trs)
    return {
        "eh": inv_h, "xc": xc, "a": a_eff, "trs": trs, "t2s": t2s, "zeff": np.repeat(zeff[:, None], ne, axis=1),
    }  # fmt: skip


def scattering_power_correction(
    energies: np.ndarray, extra: tuple[Material, ...] = (), positron: bool = False, geant4_units: bool = False
) -> np.ndarray:
    """多重散射的「散射強度修正」（Kawrakow, NIMB 114 (1996) 307，式 32–37；Geant4 的 Goudsmit–Saunderson 也用）：
    λ1 的表把跟原子電子的散射全部算進去（Z(Z+1)），但高於 δ 門檻的 Møller／Bhabha 已經逐次模擬、偏轉了原粒子 ——
    那部分要從多重散射扣掉，否則算兩次：1／λ1 × (1 − g·ΣnZ／ΣnZ(Z+1))，g ＝ 門檻以上的電子散射佔的比例
    （g_M／g_R，≤ 1）。水約 0.93–0.96（能量越高越小）：少了它電子散得太開、射程短 2–3 %。
    `geant4_units`：照 Geant4 程式碼的屏蔽參數（A 用 τ(τ+2) 而不是 (pc)²，差一個 (mc²)²）—— 只給比較用。"""
    t = np.asarray(energies, dtype=np.float64)
    tau = t / ME_MEV
    tcut = DELTA_CUT_MEV / ME_MEV
    limit = DELTA_CUT_MEV if positron else 2 * DELTA_CUT_MEV
    out = np.ones((len(materials(extra)), len(t)))
    for m, (_name, _rho, comp) in enumerate(materials(extra)):
        n = {sym: frac / ATOMIC[sym][1] for sym, frac in comp.items()}  # 原子數 ∝ 質量分率／原子量
        tot = sum(n.values())
        zs = sm = ze = zx = 0.0
        for sym, ni in n.items():
            z = ATOMIC[sym][0]
            ipz = ni / tot
            dum = ipz * z * (z + 1)
            zs += dum
            sm += ipz * z
            ze += dum * (-2 / 3) * np.log(z)
            zx += dum * np.log(1 + 3.34 * ALPHA**2 * z * z)
        # Molière：A ＝ χc²／(4 (pc)² b_c)；密度與 Σ n A 消掉
        # → χc²／b_c ＝ (0.1569／7821.6)·exp(−ze／zs)·exp(zx／zs) MeV²
        xc2_over_bc = 0.1569 / 7821.6 * np.exp(-ze / zs) * np.exp(zx / zs)
        pc2 = tau * (tau + 2) * (1.0 if geant4_units else ME_MEV**2)
        a = xc2_over_bc / (4 * pc2)
        gr = (1 + 2 * a) * np.log1p(1 / a) - 2
        d0 = (tau + 2) / (tau + 1)
        d1 = tau + 1
        with np.errstate(divide="ignore", invalid="ignore"):
            gm = (np.log(0.5 * tau / tcut) + (1 + d0 * d0) * np.log(2 * (tau - tcut + 2) / (tau + 4))
                  - 0.25 * (tau + 2) * (tau + 2 + 2 * (2 * tau + 1) / (d1 * d1))
                  * np.log((tau + 4) * (tau - tcut) / tau / (tau - tcut + 2))
                  + 0.5 * (tau - 2 * tcut) * (tau + 2) * (1 / (tau - tcut) - 1 / (d1 * d1)))  # fmt: skip
            # 門檻附近（τ < 2τ_c，正子）Møller 的式子是負的：夾在 [0, 1]（Geant4 沒夾，會變成 > 1 的「修正」）
            g = np.clip(np.where(gm < gr, gm / gr, 1.0), 0.0, 1.0)
        out[m] = np.where(t > limit, 1.0 - g * sm / zs, 1.0)
    return out


SPIN_MAX_Z = 40
"""McKinley–Feshbach 是 αZ 的一階近似：Z 到 40 左右可信（人體組織、水、鋁）；
更高 Z（鎢、鉛、Cerrobend）照 Geant4 表。"""


HIGH_Z_SPIN_FILE = Path(__file__).parent / "high_z_spin.json"
HIGH_Z_SPIN_OVERRIDE: dict | None = None
"""`scripts/derive-high-z-spin.py` 萃取時設成 {}（高 Z 不加自旋修正，當基準）；平常 None ＝ 讀 `high_z_spin.json`。"""


def high_z_spin(z: int, energies: np.ndarray) -> np.ndarray:
    """Z > `SPIN_MAX_Z` 元素的自旋因子（乘在屏蔽 Rutherford × Geant4 表的比例上）：`high_z_spin.json` 是從 Geant4 參考
    程式的薄箔萃取的（EGSnrc 在鉛箔上跟它差 ≤ 0.6 %）；能量 log 內插、兩端取端點；表裡沒有的 Z 在相鄰元素之間內插。
    沒有資料檔 → 1。"""
    data = HIGH_Z_SPIN_OVERRIDE
    if data is None:
        data = json.loads(HIGH_Z_SPIN_FILE.read_text()) if HIGH_Z_SPIN_FILE.exists() else {}
    if not data or not data.get("factors"):
        return np.ones(len(energies))
    le = np.log(np.asarray(data["energies_mev"], dtype=np.float64))
    rows = sorted((v["z"], np.asarray(v["values"], dtype=np.float64)) for v in data["factors"].values())
    x = np.log(np.clip(np.asarray(energies, dtype=np.float64), np.exp(le[0]), np.exp(le[-1])))
    per_z = np.array([np.interp(x, le, vals) for _z, vals in rows])
    zs = np.array([zz for zz, _ in rows], dtype=np.float64)
    return np.array([np.interp(float(z), zs, per_z[:, j]) for j in range(len(x))])


def screened_rutherford_sigma1(
    energies: np.ndarray, comp: dict[str, float], rho: float, max_z: int | None = None
) -> tuple[np.ndarray, np.ndarray]:
    """屏蔽 Rutherford（Molière 屏蔽）的第一輸運截面（1/mm，密度 `rho` g/cm³）：(Z ≤ `max_z` 的部分, 其他的部分)；
    `max_z` 沒給 ＝ 全部算在第一個。跟 `elastic` 同一個式子。"""
    t = np.asarray(energies, dtype=np.float64)
    pc = np.sqrt(t * (t + 2 * ME_MEV))
    beta = pc / (t + ME_MEV)
    low = np.zeros(len(t))
    high = np.zeros(len(t))
    for sym, frac in comp.items():
        z, amass = ATOMIC[sym]
        n = rho * 1e-3 * frac / amass * NA  # 原子／mm³
        a = (ALPHA**2 * z ** (2 / 3) / (4 * 0.885**2)) * (ME_MEV / pc) ** 2 * (1.13 + 3.76 * (ALPHA * z / beta) ** 2)
        k = z * (z + 1) * RE_MM**2 * (ME_MEV / (pc * beta)) ** 2
        s1 = n * 2 * np.pi * k * (np.log1p(1 / a) - 1 / (1 + a))
        if max_z is None or z <= max_z:
            low += s1
        else:
            high += s1
    return low, high


def spin_correction(
    energies: np.ndarray,
    tr: np.ndarray,
    rho_ref: np.ndarray,
    extra: tuple[Material, ...] = (),
    positron: bool = False,
) -> np.ndarray:
    """多重散射的自旋（Mott）修正：乘在第一輸運截面（Geant4 表的值 `tr`，1/mm，參考密度 `rho_ref`）上的係數
    (nmat, ne)。

    Geant4 的 msc「截面」只有屏蔽參數的修正，自旋造成的大角度散射減少不在裡面（GS 在抽樣時另外做）；GPU 原本只對
    大角度硬碰撞做 Mott 拒絕、被拒的又算回軟散射，總量沒變 —— 電子在水裡散得多 4–6 %
    （比 Geant4 GS 與 EGSnrc 都多）。
    Z ≤ `SPIN_MAX_Z` 的元素：輸運截面 ＝ 屏蔽 Rutherford（Molière 屏蔽）×〈x·R(x)〉／〈x〉（R：McKinley–Feshbach，
    正子的 παZβ 項反號）；更高 Z 的照 Geant4 表對屏蔽 Rutherford 的比例 × `high_z_spin`
    （只有電子；正子的高 Z 自旋效應方向相反、還沒萃取，照 Geant4 表）。"""
    t = np.asarray(energies, dtype=np.float64)
    pc = np.sqrt(t * (t + 2 * ME_MEV))
    beta = pc / (t + ME_MEV)
    x = np.logspace(-14, np.log10(2.0), 4000)
    out = np.ones((len(materials(extra)), len(t)))
    for m, (_name, _rho, comp) in enumerate(materials(extra)):
        spin_low = np.zeros(len(t))
        for sym, frac in comp.items():
            z, _amass = ATOMIC[sym]
            if z > SPIN_MAX_Z:
                continue
            s1, _ = screened_rutherford_sigma1(t, {sym: frac}, float(rho_ref[m]))
            a = (ALPHA**2 * z ** (2 / 3) / (4 * 0.885**2)) * (ME_MEV / pc) ** 2
            a = a * (1.13 + 3.76 * (ALPHA * z / beta) ** 2)
            w = x[None, :] / (x[None, :] + 2 * a[:, None]) ** 2
            r = mott_factor(x[None, :], beta[:, None], z, positron)
            spin_low += s1 * np.trapezoid(w * r, x, axis=1) / np.trapezoid(w, x, axis=1)
        sr_low, sr_high = screened_rutherford_sigma1(t, comp, float(rho_ref[m]), SPIN_MAX_Z)
        sr = sr_low + sr_high
        g4_ratio = np.where(sr > 0, tr[m] / np.maximum(sr, 1e-300), 1.0)  # Geant4 表 ÷ 屏蔽 Rutherford
        spin_high = np.zeros(len(t))
        for sym, frac in comp.items():
            z, _amass = ATOMIC[sym]
            if z > SPIN_MAX_Z:
                s1, _ = screened_rutherford_sigma1(t, {sym: frac}, float(rho_ref[m]))
                spin_high += s1 * (1.0 if positron else high_z_spin(z, t))
        target = spin_low + spin_high * g4_ratio
        out[m] = np.where(tr[m] > 0, target / np.maximum(tr[m], 1e-300), 1.0)
    return out


def load(path: Path) -> Tables:
    z = np.load(path, allow_pickle=False)
    arr = z["table"]
    cols = [str(c) for c in z["columns"]]
    energies = arr[0, :, cols.index("e")].astype(np.float64)
    rho = z["rho"].astype(np.float64)
    info = json.loads(str(z["info"]))
    extra = tuple((str(n), float(r), dict(c)) for n, r, c in info.get("extra", []))
    derived: dict[str, np.ndarray] = {}
    for tag in ("e", "p"):
        # Mott 的 Q1／G2 因子（`mott_*`）先只匯出、不套用：ELSEPA 的 Q1（水 12 MeV 0.904）跟 Geant4 GS 抽樣實際做到的
        # （約 0.95）不一致，要第三方（EGSnrc、量測）定了再決定
        tr = arr[:, :, cols.index(f"tr_{tag}")]
        tr = tr * spin_correction(energies, tr, rho, extra, positron=tag == "p")
        tr = tr * scattering_power_correction(energies, extra, positron=tag == "p")
        for k, v in elastic(energies, tr, rho, positron=tag == "p", extra=extra).items():
            derived[k if k == "zeff" else f"{k}_{tag}"] = v
    # Bohr：受限（< δ 門檻）碰撞的能量損失變異數 dΩ²/ds ＝ 2π r_e² mc² n_e · T_cut (1 − β²/2)／β²；這裡存前面的常數
    ne_mm3 = np.array(
        [
            float(rho[m]) * 1e-3 * NA * sum(f * ATOMIC[e][0] / ATOMIC[e][1] for e, f in comp.items())
            for m, (_name, _rho, comp) in enumerate(materials(extra))
        ]
    )
    derived["bohr"] = np.repeat((2 * np.pi * RE_MM**2 * ME_MEV * ne_mm3)[:, None], len(energies), axis=1)
    values = np.stack([arr[:, :, cols.index(q)] if q in cols else derived[q] for q in QUANTITIES]).astype(np.float32)
    return Tables(
        energies=energies,
        values=np.ascontiguousarray(values),
        rho_ref=z["rho"].astype(np.float32),
        se_total=arr[:, :, cols.index("se_total")].astype(np.float32),
        mu_tungsten=z["tungsten"][:, [cols.index(c) for c in ("phot", "compt", "conv", "rayl")]]
        .sum(axis=1)
        .astype(np.float32),
        info=info,
    )
