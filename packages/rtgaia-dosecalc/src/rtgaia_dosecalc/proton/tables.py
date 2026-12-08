"""GPU 質子引擎的物理資料表：由 `g4ptables/g4ptables.cc`（OpenTOPAS 映像裡的同一版 Geant4、同一個物理列表）產生，
這裡解析並推導成 kernel 直接查的表，快取在資料目錄。

每個材質（參考密度；體素的值 ＝ 表值 × 體素密度 ÷ 參考密度）、每個粒子（p、d、t、³He、α），在「質子等效動能」的
對數格子上（粒子動能 ＝ 質子等效動能 × 質量比，同速度同一格）：

* 受限阻擋本領（游離，δ 門檻以下）＋ 核阻擋本領 → 連續損失；射程表 R(E) ＝ ∫ dE ／ S（逐步能量損失用射程差，
  不是 S × 步長：低能時 S 變很快）。
* Bohr 漲落：門檻以下的能量損失變異數每單位長度 2π r_e² m_e c² n_e z² T_up(1 − β² T_up ／ 2T_max) ／ β²。
* δ 電子：門檻以上的截面（Geant4 BetheBloch／Bragg 模型）。
* 多重散射：Geant4 WentzelVI 的單次散射分佈（屏蔽 Rutherford × 自旋、反衝、核形狀因子的修正；每個元素的參數
  從 Geant4 拿出來）→ 混合式：z ＝ 1 − cos θ 大於 z_c 的「硬碰撞」逐次模擬（平均自由程 `HARD_MFP_MM`），
  小於 z_c 的累積成每一步的偏轉，只需要它的前兩個輸運動量 1／λ1 ＝ ∫ z dΣ、1／λ2 ＝ ∫ 1.5 z (2 − z) dΣ。
* 核反應：非彈性與彈性截面（每個材質與每個元素），與核事件庫（質子打每個元素的薄靶反應產物）。
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ..engines import topas
from ..gpumc.tables import G4_DATA_ENV
from ..physval.model import Medium

SOURCE_DIR = Path(__file__).parent / "g4ptables"
TABLES_VERSION = 3
PARTICLES = ("proton", "deuteron", "triton", "He3", "alpha")
MASS_MEV = {"proton": 938.272088, "deuteron": 1875.612945, "triton": 2808.921132, "He3": 2808.391607,
            "alpha": 3727.379411}  # fmt: skip
CHARGE = {"proton": 1, "deuteron": 1, "triton": 1, "He3": 2, "alpha": 2}
ME_MEV = 0.51099895
RE_MM = 2.8179403262e-12
GRID = (0.01, 350.0, 500)
"""質子等效動能格子（MeV）：最低、最高、點數（對數）。"""
RANGE_CUT_MM = 0.05
"""產生門檻（同參考引擎 `g4ref.DEFAULT_CUT_MM`）。δ 電子門檻 ＝ 它在每個材質換算的電子能量（水約 60 keV）：
以上明確產生並交給電子輸運，以下算進受限阻擋本領與 Bohr 漲落 —— 跟參考引擎同一個切法，依粒子分的劑量才比得起來。"""
HARD_MFP_MM = 2.0
"""多重散射硬碰撞的平均自由程（參考密度）：越小越接近逐次的單次散射（準、慢）。"""
EVENT_GRID = (1.0, 350.0, 48)
"""核事件庫的能量格（MeV，對數）。"""
EVENTS_INELASTIC, EVENTS_ELASTIC = 4000, 2000
"""每個元素 × 每個能量格的事件數。"""
FACT_B1 = 0.5 * math.pi / 137.035999084


@dataclass
class EventBank:
    """核事件庫（攤平的陣列，直接上 GPU）。產物 [代碼, 動能 MeV, 1 − cosθ, φ, A, Z]，代碼見 `g4ptables.cc`。"""

    energies: np.ndarray
    """(n_e,) 能量格（MeV）。"""
    elements: list[int]
    block: np.ndarray
    """(n_el, 2, n_e, 2) int64：(元素, 種類 0 非彈性／1 彈性, 能量格) → [第一個事件, 事件數]。"""
    ev_local: np.ndarray
    """(N,) float32 就地沉積（MeV）。"""
    ev_nsec: np.ndarray
    """(N,) int32 產物數。"""
    ev_start: np.ndarray
    """(N,) int64 第一個產物在 `sec` 的位置。"""
    sec: np.ndarray
    """(M, 6) float32：[代碼, 動能 MeV, 1 − cosθ, φ, A, Z]。"""

    def event(self, i: int) -> tuple[float, np.ndarray]:
        s = int(self.ev_start[i])
        return float(self.ev_local[i]), self.sec[s : s + int(self.ev_nsec[i])]


@dataclass
class ProtonTables:
    media: list[str]
    energies: np.ndarray
    """(ne,) 質子等效動能（MeV）。"""
    rho_ref: np.ndarray
    i_value_ev: np.ndarray
    electron_density: np.ndarray
    """(nmat,) 1/mm³。"""
    delta_cut: np.ndarray
    """(nmat,) δ 電子門檻（MeV）。"""
    composition: list[list[tuple[int, float, float, float]]]
    """每個材質 [(Z, A, 原子密度 1/mm³, 質量分率)]。"""
    em: dict[str, dict[str, np.ndarray]]
    """粒子 → {"s_res", "s_el", "s_nuc", "x_delta", "t_max", "range", "bohr"}，各 (nmat, ne)。"""
    had: dict[str, np.ndarray]
    """"inel"、"el"：(nmat, ne) 1/mm；"inel_atom"、"el_atom"：每個材質的 (nel, ne) mm²。"""
    msc: dict[str, np.ndarray]
    """"z_c"、"inv_l1"、"inv_l2"、"sigma_hard"：(nmat, ne)；"hard"：(nmat, ne, 2·元素數, 8) 硬碰撞的抽樣參數。"""
    events: EventBank | None = None
    info: dict[str, Any] = field(default_factory=dict)


def source_digest() -> str:
    h = hashlib.sha256()
    for name in ("g4ptables.cc", "CMakeLists.txt"):
        h.update((SOURCE_DIR / name).read_bytes())
    return h.hexdigest()[:16]


def _docker(mounts: list[tuple[Path, str, str]], script: str, stdin: str | None, timeout: float) -> str:
    cmd = ["docker", "run", "--rm", "-i", "--user", f"{os.getuid()}:{os.getgid()}", "--entrypoint", "sh"]
    cmd += ["-v", f"{topas.g4data()}:/Applications/G4Data:ro"]
    for host, ctr, mode in mounts:
        cmd += ["-v", f"{host}:{ctr}:{mode}"]
    for k, v in G4_DATA_ENV.items():
        cmd += ["-e", f"{k}=/Applications/G4Data/{v}"]
    cmd += [topas.IMAGE, "-c", script]
    proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"g4ptables failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-2000:]}")
    return proc.stderr


def _build_binary(cache_dir: Path) -> Path:
    bdir = cache_dir / f"g4ptables-build-{source_digest()}"
    if (bdir / "g4ptables").exists():
        return bdir
    tmp = Path(tempfile.mkdtemp(prefix="g4ptables-build-", dir=cache_dir))
    script = (
        "set -e; cd /work && cmake -DGeant4_DIR=/Applications/GEANT4/geant4-install/lib/cmake/Geant4 /src "
        "> cmake.log 2>&1 && make -j8 > make.log 2>&1"
    )
    _docker([(SOURCE_DIR, "/src", "ro"), (tmp, "/work", "rw")], script, None, timeout=1800)
    if bdir.exists():
        shutil.rmtree(bdir)
    tmp.rename(bdir)
    return bdir


def tables_key(media: list[Medium], model: str, events: tuple[int, int] | None) -> str:
    doc = {
        "version": TABLES_VERSION, "src": source_digest(), "image": topas.IMAGE, "media": [m.line() for m in media],
        "model": model, "grid": GRID, "range_cut": RANGE_CUT_MM, "hard_mfp": HARD_MFP_MM,
        "events": [EVENT_GRID, *events] if events else None,
    }  # fmt: skip
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:16]


def build(cache_dir: Path, media: list[Medium], *, model: str = "BIC",
          events: tuple[int, int] | None = (EVENTS_INELASTIC, EVENTS_ELASTIC)) -> ProtonTables:  # fmt: skip
    """有快取就讀；沒有就在容器裡跑 g4ptables（表約一分鐘；事件庫依元素數與 `events` ＝ (每點非彈性, 每點彈性)
    幾分鐘到一小時）。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    key = tables_key(media, model, events)
    path = cache_dir / f"ptables-{key}"
    if not (path / "tables.txt").exists():
        bdir = _build_binary(cache_dir)
        tmp = Path(tempfile.mkdtemp(prefix="ptables-", dir=cache_dir))
        lo, hi, n = GRID
        lines = [f"grid {lo} {hi} {n}", f"rangecut {RANGE_CUT_MM}", "particles " + " ".join(PARTICLES),
                 f"physics {model}",
                 *[m.line() for m in media], "output /t"]  # fmt: skip
        if events:
            elo, ehi, en = EVENT_GRID
            lines.append(f"events {events[0]} {events[1]} {elo} {ehi} {en} 20261018")
        _docker([(bdir, "/work", "ro"), (tmp, "/t", "rw")], "/work/g4ptables", "\n".join(lines) + "\n", 6 * 3600)
        if path.exists():
            shutil.rmtree(path)
        tmp.rename(path)
    return load(path, [m.name for m in media])


def load(path: Path, names: list[str]) -> ProtonTables:
    raw = _parse(path / "tables.txt")
    missing = [n for n in names if n not in raw]
    if missing:
        raise RuntimeError(f"g4ptables is missing media {missing}")
    mats = [raw[n] for n in names]
    e = mats[0]["em"]["proton"][:, 0]
    nmat, ne = len(mats), len(e)
    em: dict[str, dict[str, np.ndarray]] = {}
    for p in PARTICLES:
        arr = np.stack([m["em"][p] for m in mats])  # (nmat, ne, 6)
        s_res, s_el, s_nuc, x_delta, t_max = (arr[:, :, k] for k in range(1, 6))
        e_part = arr[0, :, 0]
        s_cont = s_res + s_nuc
        em[p] = {"s_res": s_res, "s_el": s_el, "s_nuc": s_nuc, "x_delta": x_delta, "t_max": t_max,
                 "range": _range(e_part, s_cont), "bohr": _bohr(p, e_part, t_max, mats)}  # fmt: skip
    had = {
        "inel": np.stack([m["had"][:, 1] for m in mats]),
        "el": np.stack([m["had"][:, 2] for m in mats]),
    }
    msc = _msc_cached(path, names, e, mats)
    bank = _events(path) if (path / "events.json").exists() else None
    return ProtonTables(
        media=names, energies=e, rho_ref=np.array([m["rho"] for m in mats]),
        i_value_ev=np.array([m["i"] for m in mats]), electron_density=np.array([m["ne"] for m in mats]),
        delta_cut=np.array([m["cut"] for m in mats]),
        composition=[m["elements"] for m in mats], em=em, had=had | {"atom": [m["had"][:, 3:] for m in mats]},
        msc=msc, events=bank, info={"path": str(path), "nmat": nmat, "ne": ne, "range_cut_mm": RANGE_CUT_MM,
                                    "hard_mfp_mm": HARD_MFP_MM},
    )  # fmt: skip


def _parse(path: Path) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    cur: dict[str, Any] | None = None
    block: list[list[float]] | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if not parts:
            continue
        head = parts[0]
        if head == "material":
            cur = {"rho": float(parts[2]), "i": float(parts[3]), "ne": float(parts[4]), "cut": float(parts[6]),
                   "elements": [], "em": {}, "wentzel": {}}  # fmt: skip
            out[parts[1]] = cur
            block = None
        elif head == "element" and cur is not None:
            cur["elements"].append((int(float(parts[1])), float(parts[2]), float(parts[3]), float(parts[4])))
        elif head == "em" and cur is not None:
            block = []
            cur["em"][parts[1]] = block
        elif head == "had" and cur is not None:
            block = []
            cur["had"] = block
        elif head == "wentzel" and cur is not None:
            block = []
            cur["wentzel"][int(parts[1])] = block
        elif head == "end":
            block = None
        elif block is not None:
            block.append([float(v) for v in parts])
    for m in out.values():
        m["em"] = {k: np.asarray(v) for k, v in m["em"].items()}
        m["had"] = np.asarray(m["had"])
        m["wentzel"] = {k: np.asarray(v) for k, v in m["wentzel"].items()}
    return out


def _range(e: np.ndarray, s: np.ndarray) -> np.ndarray:
    """R(E) ＝ ∫ dE ／ S（mm，參考密度）：在對數格子上用 E·d(lnE)／S 的梯形積分；最低點 R ≈ E ／ S（S ∝ √E 時是 2E/S，
    0.01 MeV 質子的射程 < 1 µm，誤差可忽略）。"""
    lne = np.log(e)
    f = e[None, :] / np.maximum(s, 1e-30)
    r = np.zeros_like(s)
    r[:, 0] = f[:, 0]
    r[:, 1:] = f[:, :1] + np.cumsum(0.5 * (f[:, 1:] + f[:, :-1]) * np.diff(lne)[None, :], axis=1)
    return r


def _bohr(particle: str, e: np.ndarray, t_max: np.ndarray, mats: list[dict[str, Any]]) -> np.ndarray:
    """門檻以下的能量損失變異數每 mm（MeV²/mm，參考密度）。"""
    m = MASS_MEV[particle]
    gamma = 1.0 + e / m
    beta2 = 1.0 - 1.0 / gamma**2
    z2 = CHARGE[particle] ** 2
    t_up = np.minimum(np.array([mm["cut"] for mm in mats])[:, None], t_max)
    ne = np.array([mm["ne"] for mm in mats])[:, None]
    return 2 * math.pi * RE_MM**2 * ME_MEV * ne * z2 * t_up / beta2[None, :] * (1 - beta2[None, :] * t_up / (2 * t_max))


def _grej(z: np.ndarray, Z: int, ff: float, fb: float, fd: float) -> np.ndarray:
    """Geant4 `SampleSingleScattering` 的接受率（自旋、核反衝、核形狀因子；ff < 0 ＝ 打原子電子、沒有形狀因子），
    截在 [0, 1]（Geant4 的 fMottFactor 對質子是 1：大於 1 也只接受一次）。"""
    g = 1.0 - z * fb + FACT_B1 * Z * np.sqrt(np.maximum(z * fb, 0.0)) * (2.0 - z)
    fm = 1.0 / (1.0 + ff * z) ** 2 if ff >= 0 else 1.0
    return np.clip(g * fm / (1.0 + z * fd), 0.0, 1.0)


def wentzel_parts(
    row: np.ndarray, Z: int, n_atoms: float
) -> list[tuple[float, float, float, float, float, float, float]]:
    """一個元素的單次散射（Geant4 G4WentzelOKandVIxSection）拆成兩部分：打原子核、打原子電子。
    每部分 (係數 n·kin·Z_eff（1/mm）, 屏蔽 A, 形狀因子 ff（電子 −1）, factB, factD, Z, z_max)：
    dΣ／dz ＝ 係數 × min(接受率, 1) ／ (z ＋ A)²，0 ≤ z ≤ z_max。
    row ＝ [E, A, kin(mm²), ff, cosTetMaxElec, factB, factD]。"""
    _, a, kin, ff, cos_el, fb, fd = row
    nuc_max = 1.0 if Z == 1 else 2.0  # 質子打氫：Geant4 只到 90°（全同粒子）
    return [(n_atoms * kin * Z, a, ff, fb, fd, Z, nuc_max), (n_atoms * kin, a, -1.0, fb, fd, Z, 1.0 - cos_el)]


def _sigma_above(parts: list[tuple[float, ...]], zc: float) -> float:
    """純屏蔽 Rutherford（不含接受率）在 z > zc 的截面：抽樣用的碰撞率。"""
    out = 0.0
    for c, a, _, _, _, _, zmax in parts:
        if zmax > zc:
            out += c * (1.0 / (zc + a) - 1.0 / (zmax + a))
    return out


def _msc(e: np.ndarray, mats: list[dict[str, Any]]) -> dict[str, np.ndarray]:
    """混合式多重散射的表：z_c 使純屏蔽 Rutherford 在 z > z_c 的碰撞率 ＝ 1／`HARD_MFP_MM`；z < z_c 的部分（含
    接受率）積成 1／λ1、1／λ2；z > z_c 的逐次抽樣參數（`hard`：每個 (材質, 能量) 一組「元素 × 核／電子」，
    每組 8 個數 [累積權重, A, ff, factB, factD, Z, z_c, z_max]）。"""
    nmat, ne = len(mats), len(e)
    kmax = max(len(m["elements"]) for m in mats)
    zc = np.zeros((nmat, ne))
    inv_l1 = np.zeros((nmat, ne))
    inv_l2 = np.zeros((nmat, ne))
    tot_l1 = np.zeros((nmat, ne))
    tot_l2 = np.zeros((nmat, ne))
    sig_h = np.zeros((nmat, ne))
    hard = np.zeros((nmat, ne, 2 * kmax, 8))
    hard[..., 0] = 1.0
    target = 1.0 / HARD_MFP_MM
    for im, m in enumerate(mats):
        for ie in range(ne):
            parts = [p for zz, _, na, _ in m["elements"] for p in wentzel_parts(m["wentzel"][zz][ie], zz, na)]
            if _sigma_above(parts, 0.0) <= target:
                c = 0.0
            else:  # 對數二分：碰撞率隨 z_c 單調遞減
                lo, hi = -18.0, math.log10(2.0)
                for _ in range(80):
                    mid = 0.5 * (lo + hi)
                    if _sigma_above(parts, 10**mid) > target:
                        lo = mid
                    else:
                        hi = mid
                c = 10**hi
            zc[im, ie] = c
            rate = [max(0.0, p[0] * (1.0 / (c + p[1]) - 1.0 / (p[6] + p[1]))) if p[6] > c else 0.0 for p in parts]
            sig_h[im, ie] = sum(rate)
            if sig_h[im, ie] > 0:
                cum = np.cumsum(rate) / sig_h[im, ie]
                for k, (p, w) in enumerate(zip(parts, cum, strict=True)):
                    hard[im, ie, k] = (w, p[1], p[2], p[3], p[4], p[5], c, p[6])
            # 軟碰撞的輸運動量（含接受率）：z 在 [A·1e−3, z_c] 的對數格子上積分（更小的 z 對動量的貢獻可忽略）
            for p in parts:
                coef, a, ff, fb, fd, Z, zmax = p
                if zmax <= 0:
                    continue
                for top, l1, l2 in ((min(c, zmax), inv_l1, inv_l2), (zmax, tot_l1, tot_l2)):
                    if top <= 0:
                        continue
                    zz = np.logspace(math.log10(max(a * 1e-3, 1e-30)), math.log10(top), 4000)
                    ds = coef * _grej(zz, Z, ff, fb, fd) / (zz + a) ** 2
                    l1[im, ie] += np.trapezoid(zz * ds, zz)
                    l2[im, ie] += np.trapezoid(1.5 * zz * (2.0 - zz) * ds, zz)
    return {"z_c": zc, "inv_l1": inv_l1, "inv_l2": inv_l2, "sigma_hard": sig_h, "hard": hard,
            "inv_l1_total": tot_l1, "inv_l2_total": tot_l2}  # fmt: skip


def msc_total_inv_l1(m: dict[str, Any], ie: int) -> float:
    """全部角度（軟 ＋ 硬，含接受率）的 1／λ1：驗證用。"""
    out = 0.0
    for zz, _, na, _ in m["elements"]:
        for coef, a, ff, fb, fd, Z, zmax in wentzel_parts(m["wentzel"][zz][ie], zz, na):
            if zmax <= 0:
                continue
            z = np.logspace(math.log10(max(a * 1e-3, 1e-30)), math.log10(zmax), 6000)
            out += np.trapezoid(z * coef * _grej(z, Z, ff, fb, fd) / (z + a) ** 2, z)
    return out


def _msc_cached(path: Path, names: list[str], e: np.ndarray, mats: list[dict[str, Any]]) -> dict[str, np.ndarray]:
    """多重散射表在 Python 算要一兩分鐘：依「材質、自由程、算法原始碼」的雜湊存在表的目錄。"""
    import inspect

    src = "".join(inspect.getsource(f) for f in (_grej, wentzel_parts, _sigma_above, _msc))
    key = hashlib.sha256(json.dumps([names, HARD_MFP_MM, src]).encode()).hexdigest()[:16]
    cache = path / f"msc-{key}.npz"
    if cache.exists():
        with np.load(cache) as z:
            return {k: z[k] for k in z.files}
    msc = _msc(e, mats)
    tmp = path / f"msc-{key}.tmp.npz"
    np.savez(tmp, **msc)
    tmp.rename(cache)
    return msc


def _events(path: Path) -> EventBank:
    idx = json.loads((path / "events.json").read_text(encoding="utf-8"))
    energies = np.asarray(idx["energies"], dtype=np.float64)
    elements = sorted(int(z) for z in idx["elements"])
    block = np.zeros((len(elements), 2, len(energies), 2), dtype=np.int64)
    locs, nsecs, starts, secs = [], [], [], []
    n_ev = n_sec = 0
    for iz, zz in enumerate(elements):
        r = np.fromfile(path / f"events_{zz}.bin", dtype=np.float32).reshape(-1, 6)
        hdr = np.flatnonzero(r[:, 0] == -1.0)  # 事件開頭；產物代碼都 ≥ 0
        sec = r[r[:, 0] != -1.0]
        h = r[hdr]
        if int(h[:, 4].sum()) != len(sec):
            raise RuntimeError(f"Event bank product counts do not match for Z = {zz}")
        start = hdr - np.arange(len(hdr))  # 這個元素的產物陣列裡的位置
        kind, ie = h[:, 1].astype(int), h[:, 2].astype(int)
        for k in (0, 1):
            for j in range(len(energies)):
                sel = np.flatnonzero((kind == k) & (ie == j))
                if sel.size:
                    if np.any(np.diff(sel) != 1):
                        raise RuntimeError("Event bank events are not stored contiguously by (kind, energy bin)")
                    block[iz, k, j] = (n_ev + sel[0], sel.size)
        locs.append(h[:, 3])
        nsecs.append(h[:, 4].astype(np.int32))
        starts.append(start.astype(np.int64) + n_sec)
        secs.append(sec)
        n_ev += len(hdr)
        n_sec += len(sec)
    return EventBank(energies=energies, elements=elements, block=block, ev_local=np.concatenate(locs),
                     ev_nsec=np.concatenate(nsecs), ev_start=np.concatenate(starts),
                     sec=np.concatenate(secs))  # fmt: skip


def media_compositions(tb: ProtonTables) -> list[tuple[str, float, dict[str, float]]]:
    """給光子／電子表（`gpumc.tables`）用的材質定義：(名稱, 參考密度, 元素質量分率)。"""
    from ..gpumc.tables import ATOMIC

    sym = {z: s for s, (z, _) in ATOMIC.items()}
    out = []
    for name, rho, comp in zip(tb.media, tb.rho_ref, tb.composition, strict=True):
        missing = [z for z, *_ in comp if z not in sym]
        if missing:
            raise ValueError(f"Medium {name} has elements the photon tables do not know: Z = {missing}")
        out.append((f"p_{name}", float(rho), {sym[z]: frac for z, _, _, frac in comp}))
    return out
