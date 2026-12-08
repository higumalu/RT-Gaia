"""中子 kerma 係數：直接讀 Geant4 輸運用的同一套資料（G4NDL）算，不引用 ICRU 63 的表。

kerma 係數 k(E)（Gy·cm²）＝ 通量轉劑量：體素劑量 ＝ ∫ φ(E) k(E) dE。每 g 組織、每種元素：

  k ＝ (w／M) · N_A · Σ_同位素 豐度 · σ_r(E) · ε_r(E)

* **硼**（每 ppm ¹⁰B，也就是每 g 組織 1 µg ¹⁰B）：¹⁰B(n,α)⁷Li（G4NDL Inelastic/F27），局部能量
  ε ＝ E ＋ Q₀ − f*·Eγ：Q₀ ＝ 2.7895 MeV（檔案裡的值）、到 ⁷Li 第一激發態的比例 f* ＝ 0.937、Eγ ＝ 0.4776 MeV
  （這條 γ 會跑掉，歸光子分量）。0.0253 eV 時 ε ＝ 2.33 MeV。f* 在 BNCT 的能區（< 100 keV）幾乎不變，取常數。
* **氮**（每單位 N 質量分率）：¹⁴N(n,p)¹⁴C（F23），ε ＝ E ＋ Q（0.6259 MeV），質子與 ¹⁴C 反衝都局部吸收。
* **快中子**（其他中子 kerma）：
  * 彈性散射的反衝：ε ＝ E · 2A／(A＋1)² · (1 − μ̄_cm)；μ̄_cm 是質心系的平均散射角餘弦，從 G4NDL 的彈性最終態
    （Legendre 係數 a₁ 或角分佈表）算 —— 跟 Geant4 取樣角度用的是同一份資料。
  * 放出帶電粒子的通道（(n,p)、(n,d)、(n,t)、(n,³He)、(n,α)、(n,2α)…；¹⁴N(n,p) 與 ¹⁰B(n,α) 除外）：
    ε ＝ max(E ＋ Q, 0)，不扣伴隨的 γ（高估一點，只在 MeV 級才有）。
  * 捕獲 (n,γ) 的反衝：ε ＝ Q²／(2·(A＋1)·m_n c²)，當作只放一個 γ（上限；Q 是檔案裡的捕獲 Q 值）。¹H(n,γ) 的
    氘反衝 1.3 keV 很小，但熱中子多：水裡它約佔「其他中子」劑量的 4–5%。
  * 放出中子的非彈性通道（F01…F21 與 F22 的 (n,npα)）：(n,n′) 這類只出中子的 ε ＝ 反衝 ≈ 2AE／(A＋1)² − |Q|／(A＋1)
    （質心系等向）；同時放出帶電粒子的 ε ≈ (E ＋ Q) × 帶電粒子數／出射粒子數（能量依粒子數平分，粗略）。
    水與軟組織主要核種的門檻在 2.3 MeV 以上（¹⁴N；骨的 ³¹P、Ca 較低但含量少），BNCT 射束在那裡幾乎沒有中子。
  * 直接沉積法（g4bnct 的 dir_f）把這些都照實算，兩者的差就是這些近似的大小。

能量格點：對數等距、每十倍 `PER_DECADE` 點，從 1e-5 eV 到 20 MeV。截面在 G4NDL 的點之間 **lin–lin** 內插 ——
跟 Geant4 輸運本身一樣（G4ParticleHPVector 的預設內插）。G4NDL 的點是線性化過的：例如 ¹H 彈性在 0.0253 eV 到
8 keV 之間只有兩個點，log–log 內插會讓 10 eV–10 keV 的快中子 kerma 少到 3.7%。熱中子區 H 的彈性 kerma
用自由原子式（熱散射時實際的能量轉移幾乎是 0，對劑量沒有影響）。G4NDL 的資料：Geant4 的 G4NDL 4.7.1，
截面與最終態來自 JEFF-3.3。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import zlib
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import numpy as np

AVOGADRO = 6.02214076e23
MEV_TO_J = 1.602176634e-13
BARN_CM2 = 1e-24
GY_CM2 = AVOGADRO * BARN_CM2 * MEV_TO_J * 1000.0
"""(1／M[g/mol]) · σ[b] · ε[MeV] → Gy·cm²（每 g → 每 kg）。"""

E_MIN_MEV = 1e-11
E_MAX_MEV = 20.0
PER_DECADE = 400
B10_MASS = 10.0129370
B10_EXCITED_FRACTION = 0.937
LI7_GAMMA_MEV = 0.4776
NEUTRON_MASS_MEV = 939.565
G4NDL = "G4NDL4.7.1"
VERSION = 3
"""kerma 表的算法改了就加一（快取鍵的一部分）。"""

ELEMENT_NAMES = {
    "H": (1, "Hydrogen"), "B": (5, "Boron"), "C": (6, "Carbon"), "N": (7, "Nitrogen"), "O": (8, "Oxygen"),
    "Na": (11, "Sodium"), "Mg": (12, "Magnesium"), "P": (15, "Phosphorous"), "S": (16, "Sulfur"),
    "Cl": (17, "Chlorine"), "Ar": (18, "Argon"), "K": (19, "Potassium"), "Ca": (20, "Calcium"), "Ti": (22, "Titanium"),
    "Fe": (26, "Iron"),
}  # fmt: skip
ATOMIC_MASS = {
    "H": 1.00794, "B": 10.811, "C": 12.0107, "N": 14.0067, "O": 15.9994, "Na": 22.98977, "Mg": 24.305,
    "P": 30.973762, "S": 32.065, "Cl": 35.453, "Ar": 39.948, "K": 39.0983, "Ca": 40.078, "Ti": 47.867,
    "Fe": 55.845,
}  # fmt: skip
ABUNDANCE = {
    "H": {1: 0.999885, 2: 0.000115}, "C": {12: 0.9893, 13: 0.0107}, "N": {14: 0.99636, 15: 0.00364},
    "O": {16: 0.99757, 17: 0.00038, 18: 0.00205}, "Na": {23: 1.0}, "Mg": {24: 0.7899, 25: 0.1000, 26: 0.1101},
    "P": {31: 1.0}, "S": {32: 0.9499, 33: 0.0075, 34: 0.0425, 36: 0.0001}, "Cl": {35: 0.7576, 37: 0.2424},
    "Ar": {36: 0.003336, 38: 0.000629, 40: 0.996035}, "K": {39: 0.932581, 40: 0.000117, 41: 0.067302},
    "Ca": {40: 0.96941, 42: 0.00647, 43: 0.00135, 44: 0.02086, 46: 0.00004, 48: 0.00187},
    "Ti": {46: 0.0825, 47: 0.0744, 48: 0.7372, 49: 0.0541, 50: 0.0518}, "B": {10: 0.199, 11: 0.801},
    "Fe": {54: 0.05845, 56: 0.91754, 57: 0.02119, 58: 0.00282},
}  # fmt: skip
"""IUPAC 天然同位素豐度（質量分率換原子數用元素的平均原子量）。"""

CHARGED_CHANNELS = ("F23", "F24", "F25", "F26", "F27", "F28", "F29", "F30", "F31", "F32", "F33", "F34", "F35",
                    "F36")  # fmt: skip
"""HP 的非彈性通道裡只放出帶電粒子（沒有中子）的：(n,p)、(n,d)、(n,t)、(n,³He)、(n,α)、(n,2α)、(n,pα)…
（G4ParticleHPInelastic 的通道表）"""
NEUTRON_CHANNELS = {
    "F01": (1, 0), "F03": (2, 1), "F04": (2, 0), "F05": (3, 0), "F06": (1, 1), "F07": (1, 3), "F08": (2, 1),
    "F09": (3, 1), "F10": (1, 1), "F11": (1, 2), "F12": (2, 2), "F13": (1, 1), "F14": (1, 1), "F15": (1, 1),
    "F16": (1, 3), "F17": (1, 3), "F18": (4, 0), "F19": (2, 1), "F20": (3, 1), "F21": (1, 2), "F22": (1, 2),
}  # fmt: skip
"""放出中子的非彈性通道 → (出射中子數, 出射帶電粒子數)：(n,n′)、(n,2nd)、(n,2n)、(n,3n)、(n,nα)、(n,n3α)、
(n,2nα)、(n,3nα)、(n,np)、(n,n2α)、(n,2n2α)、(n,nd)、(n,nt)、(n,n³He)、(n,nd2α)、(n,nt2α)、(n,4n)、(n,2np)、
(n,3np)、(n,n2p)、(n,npα)。F02（MT5 的其他）門檻在表的範圍外（≥ 20 MeV），不算。"""


def g4ndl_dir() -> Path:
    from ..engines import topas

    return topas.g4data() / G4NDL


def available() -> bool:
    return (g4ndl_dir() / "Inelastic" / "F27" / "5_10_Boron.z").exists()


def energies() -> np.ndarray:
    n = int(round(math.log10(E_MAX_MEV / E_MIN_MEV) * PER_DECADE)) + 1
    return np.geomspace(E_MIN_MEV, E_MAX_MEV, n)


def _read(path: Path) -> list[str]:
    raw = path.read_bytes()
    try:
        text = zlib.decompress(raw).decode()
    except zlib.error:
        text = raw.decode()
    return text.split()


@dataclass(frozen=True)
class Table:
    e_mev: np.ndarray
    sigma_b: np.ndarray
    q_mev: float = 0.0


def _points(tok: list[str], start: int, n: int) -> tuple[np.ndarray, np.ndarray]:
    v = np.array(tok[start : start + 2 * n], dtype=np.float64).reshape(n, 2)
    return v[:, 0] * 1e-6, v[:, 1]


def _isotope_file(sub: str, z: int, a: int) -> Path | None:
    d = g4ndl_dir() / sub
    for p in d.glob(f"{z}_{a}_*.z"):
        return p
    return None


def _natural_file(sub: str, z: int) -> Path | None:
    for p in (g4ndl_dir() / sub).glob(f"{z}_nat_*.z"):
        return p
    return None


@cache
def _xs_file(path: Path) -> Table:
    """CrossSection 目錄的檔：`Q 0 N` 接 N 對 (E eV, σ b)；彈性的 Q 是 0，捕獲的是捕獲 Q 值（eV）。"""
    tok = _read(path)
    n = int(tok[2])
    e, s = _points(tok, 3, n)
    return Table(e, s, float(tok[0]) * 1e-6)


@cache
def _channel_file(path: Path) -> Table | None:
    """非彈性通道（F01…F36）：`有無 型態 MT 0 Q[eV] 0 N` 或 `有無 型態 Q[eV] 0 N`（沒有 MT 的短格式）接截面點，
    後面是最終態（不讀）。"""
    tok = _read(path)
    if not tok or tok[0] == "0":
        return None
    short = any(c in tok[5] for c in ".eE")
    q, n, start = (float(tok[2]), int(tok[4]), 5) if short else (float(tok[4]), int(tok[6]), 7)
    e, s = _points(tok, start, n)
    return Table(e, s, q * 1e-6)


def _ints(tok: list[str], i: int) -> int:
    """跳過內插的描述：`區段數` 接每段 `(點數, 型態)`。"""
    n = int(tok[i])
    return i + 1 + 2 * n


@cache
def _elastic_mu(path: Path) -> tuple[float, int, np.ndarray, np.ndarray]:
    """彈性最終態 → (靶質量／中子質量, 座標系 1 實驗室／2 質心, E MeV, μ̄)。格式見 G4ParticleHPElasticFS::Init。"""
    tok = _read(path)
    rep, mass, frame = int(tok[0]), float(tok[1]), int(tok[2])
    i = 3
    es: list[float] = []
    mus: list[float] = []
    if rep in (1, 3):
        n = int(tok[i])
        i = _ints(tok, i + 1)
        for _ in range(n):
            e, nl = float(tok[i + 1]), int(tok[i + 3])
            i += 4
            es.append(e * 1e-6)
            mus.append(float(tok[i]) if nl > 0 else 0.0)
            i += nl
    if rep in (2, 3):
        n = int(tok[i])
        i = _ints(tok, i + 1)
        for _ in range(n):
            e, npts = float(tok[i + 1]), int(tok[i + 3])
            i = _ints(tok, i + 4)
            v = np.array(tok[i : i + 2 * npts], dtype=np.float64).reshape(npts, 2)
            i += 2 * npts
            mu, p = v[:, 0], v[:, 1]
            norm = np.trapezoid(p, mu)
            es.append(e * 1e-6)
            mus.append(float(np.trapezoid(p * mu, mu) / norm) if norm > 0 else 0.0)
    if rep == 0:
        frame = int(tok[3])
    if not es:
        return mass, frame, np.array([E_MIN_MEV, E_MAX_MEV]), np.zeros(2)
    return mass, frame, np.asarray(es), np.asarray(mus)


def _interp(x: np.ndarray, xp: np.ndarray, fp: np.ndarray) -> np.ndarray:
    """在 G4NDL 的點之間 lin–lin 內插（跟 Geant4 的 G4ParticleHPVector 一樣）；範圍外：低於最低點照 1/v 延伸、
    高於最高點是 0。"""
    out = np.interp(x, xp, fp, left=0.0, right=0.0)
    out[x > xp[-1]] = 0.0
    low = x < xp[0]
    out[low] = fp[0] * np.sqrt(xp[0] / x[low])
    return out


def _isotopes(symbol: str) -> list[tuple[int, int, float, str | None]]:
    """元素 → [(Z, A, 豐度, 用天然檔時的說明)]：G4NDL 沒有那個同位素但有天然元素檔（碳）時改用天然檔。"""
    z, _ = ELEMENT_NAMES[symbol]
    out = []
    for a, f in ABUNDANCE[symbol].items():
        out.append((z, a, f, None))
    return out


def _elastic_file(z: int, a: int) -> tuple[Path | None, Path | None]:
    xs = _isotope_file("Elastic/CrossSection", z, a) or _natural_file("Elastic/CrossSection", z)
    fs = _isotope_file("Elastic/FS", z, a) or _natural_file("Elastic/FS", z)
    return xs, fs


def _channel_path(ch: str, z: int, a: int) -> Path | None:
    return _isotope_file(f"Inelastic/{ch}", z, a) or _natural_file(f"Inelastic/{ch}", z)


def boron_per_ppm(e: np.ndarray) -> np.ndarray:
    """每 ppm ¹⁰B（每 g 組織 1e-6 g ¹⁰B）的 kerma 係數（Gy·cm²）。"""
    t = _channel_file(_channel_path("F27", 5, 10))  # type: ignore[arg-type]
    if t is None:
        raise RuntimeError("G4NDL has no 10B(n,alpha) data")
    eps = e + t.q_mev - B10_EXCITED_FRACTION * LI7_GAMMA_MEV
    return 1e-6 / B10_MASS * _interp(e, t.e_mev, t.sigma_b) * eps * GY_CM2


def b10_q_mev() -> float:
    t = _channel_file(_channel_path("F27", 5, 10))  # type: ignore[arg-type]
    return float(t.q_mev) if t else float("nan")


def b10_sigma_b(e: np.ndarray) -> np.ndarray:
    t = _channel_file(_channel_path("F27", 5, 10))  # type: ignore[arg-type]
    return _interp(e, t.e_mev, t.sigma_b)  # type: ignore[union-attr]


def nitrogen_per_fraction(e: np.ndarray) -> np.ndarray:
    """每單位 N 質量分率的 ¹⁴N(n,p) kerma 係數（Gy·cm²）：乘上材質的 w_N 就是那個材質的氮 kerma。"""
    t = _channel_file(_channel_path("F23", 7, 14))  # type: ignore[arg-type]
    if t is None:
        raise RuntimeError("G4NDL has no 14N(n,p) data")
    ab = ABUNDANCE["N"][14]
    return ab / ATOMIC_MASS["N"] * _interp(e, t.e_mev, t.sigma_b) * (e + t.q_mev) * GY_CM2


@cache
def _element_fast(symbol: str, n: int) -> np.ndarray:
    e = energies()
    assert len(e) == n
    total = np.zeros_like(e)
    for z, a, ab, _ in _isotopes(symbol):
        xs, fs = _elastic_file(z, a)
        if xs is not None:
            sx = _xs_file(xs)
            sig = _interp(e, sx.e_mev, sx.sigma_b)
            mass, frame, emu, mu = (float(a), 2, np.array([E_MIN_MEV, E_MAX_MEV]), np.zeros(2))
            if fs is not None:
                mass, frame, emu, mu = _elastic_mu(fs)
            mubar = np.interp(e, emu, mu, left=mu[0], right=mu[-1])
            if frame == 1:
                # 實驗室系的資料：質心系 μ̄ 的近似 μ̄_cm ≈ (μ̄_lab − 2／(3A))（小角度展開；只影響很輕的核）
                mubar = mubar - 2.0 / (3.0 * mass)
            frac = 2.0 * mass / (mass + 1.0) ** 2 * (1.0 - mubar)
            total += ab * sig * e * frac
        cap = _isotope_file("Capture/CrossSection", z, a) or _natural_file("Capture/CrossSection", z)
        if cap is not None:
            t = _xs_file(cap)
            recoil = t.q_mev**2 / (2.0 * (a + 1) * NEUTRON_MASS_MEV)
            total += ab * _interp(e, t.e_mev, t.sigma_b) * recoil
        for ch in CHARGED_CHANNELS:
            if (z, a, ch) in ((7, 14, "F23"), (5, 10, "F27")):
                continue
            p = _channel_path(ch, z, a)
            if p is None:
                continue
            t = _channel_file(p)
            if t is None:
                continue
            total += ab * _interp(e, t.e_mev, t.sigma_b) * np.maximum(e + t.q_mev, 0.0)
        for ch, (n_out, n_charged) in NEUTRON_CHANNELS.items():
            p = _channel_path(ch, z, a)
            t = _channel_file(p) if p is not None else None
            if t is None:
                continue
            total += ab * _interp(e, t.e_mev, t.sigma_b) * _neutron_channel_deposit(e, t.q_mev, a, n_out, n_charged)
    return total / ATOMIC_MASS[symbol] * GY_CM2


def _neutron_channel_deposit(e: np.ndarray, q: float, a: int, n_out: int, n_charged: int) -> np.ndarray:
    """放出中子的通道每次反應局部留下的能量（MeV，近似）：只出中子的是反衝核（質心系等向的平均），
    有帶電粒子的是 (E ＋ Q) 依出射粒子數平分給帶電粒子。"""
    if n_charged == 0:
        return np.maximum(2.0 * a * e / (a + 1.0) ** 2 - abs(q) / (a + 1.0), 0.0)
    return np.maximum(e + q, 0.0) * n_charged / (n_out + n_charged)


def fast_per_fraction(symbol: str, e: np.ndarray | None = None) -> np.ndarray:
    """每單位質量分率的元素「快中子」kerma 係數（Gy·cm²；彈性反衝 ＋ 帶電粒子通道 ＋ 捕獲反衝 ＋ 放出中子的通道，
    不含 ¹⁴N(n,p)、¹⁰B(n,α)）。"""
    grid = energies()
    k = _element_fast(symbol, len(grid))
    if e is None:
        return k
    return np.interp(np.log(e), np.log(grid), k)


def material_kerma(composition: dict[str, float]) -> np.ndarray:
    """元素質量分率 → (3, 能量點數)：硼（每 ppm，跟組成無關）、氮、快中子 kerma 係數（Gy·cm²）。"""
    e = energies()
    unknown = [s for s in composition if s not in ELEMENT_NAMES and s != "B10"]
    if unknown:
        raise ValueError(f"No kerma data for elements {unknown}")
    out = np.zeros((3, len(e)))
    out[0] = boron_per_ppm(e)
    out[1] = composition.get("N", 0.0) * nitrogen_per_fraction(e)
    for s, w in composition.items():
        if s == "B10" or w <= 0:
            continue
        out[2] += w * fast_per_fraction(s)
    return out


def table_digest() -> str:
    """kerma 表的版本：算法版本 ＋ 資料庫名稱 ＋ 這幾個檔的大小與修改時間（換資料就換鍵）。"""
    h = hashlib.sha256(json.dumps({"v": VERSION, "lib": G4NDL, "pd": PER_DECADE}).encode())
    for sub in ("Inelastic/F27/5_10_Boron.z", "Inelastic/F23/7_14_Nitrogen.z", "Elastic/CrossSection/1_1_Hydrogen.z"):
        p = g4ndl_dir() / sub
        if p.exists():
            st = os.stat(p)
            h.update(f"{sub}:{st.st_size}".encode())
    return h.hexdigest()[:16]


def thermal_reference() -> dict[str, float]:
    """0.0253 eV 的參考值（報告與測試用）：每 ppm 硼、ICRU 46 腦（N 2.2%）的氮、σ(¹⁰B)。"""
    e = np.array([2.53e-8])
    return {
        "sigma_b10_barn": float(b10_sigma_b(e)[0]),
        "boron_gy_cm2_per_ppm": float(boron_per_ppm(e)[0]),
        "nitrogen_gy_cm2_per_fraction": float(nitrogen_per_fraction(e)[0]),
        "b10_q_mev": b10_q_mev(),
    }
