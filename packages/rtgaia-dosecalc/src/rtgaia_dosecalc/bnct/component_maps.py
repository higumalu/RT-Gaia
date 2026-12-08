"""BNCT 的分量圖：輸運的輸出格式（讀、寫、檢查）與合成的示範分量圖。

**格式**（一個計算目錄）：

* `components.npz`：劑量網格上 `(k, j, i)` 的 float32，全部是「每單位監測量」：
  `boron_gy_per_ppm`（每 ppm ¹⁰B 的硼劑量，Gy）、`nitrogen_gy`、`fast_neutron_gy`、`photon_gy`（Gy）、
  `thermal_flux`、`epithermal_flux`、`fast_flux`（n/cm²）；`<名稱>_sd` 是相對統計不確定度（1σ，比例）。
* `meta.json`：射源 id、網格（`Grid.to_wire`）、引擎與版本、歷史數、監測量的定義、輸運時放入的硼濃度、示範與否。

⚠️ 引擎那邊會有自己的 `components.py`（同一個格式）；兩邊之後要合併成一份，這裡的讀寫器以那份為準。

**合成的示範分量圖**（`synthetic`）不是輸運：沿射束的密度加權深度 ＋ 解析的深度曲線 ＋ 側向的開口邊緣，
只用來在引擎完成之前把後處理、照射量、介面的流程接起來。數字的來由（全部是示範值）：

* 監測量：1 MU ＝ 開口中心 1×10⁹ n/cm² 的超熱中子注量；示範射源的強度 1×10⁹ n/cm²/s（＝ 60 MU/min，
  IAEA 2023 的參考值是 ≥ 5×10⁸）。
* 熱中子：φ_th(d) ＝ 0.534 ·（1 ＋ 2.8 d^1.5）· e^(−d/1.45)（d 以 cm 計）：峰在約 2 cm、峰值 1.2 倍入射超熱注量、
  表面約峰值的 45%、8 cm 約 12%（超熱射束在水中的典型形狀）。
* 硼：每 ppm ¹⁰B 的 kerma 8.65×10⁻¹⁴ Gy·cm²（0.0253 eV，σ ＝ 3837 b、平均沉積 2.34 MeV）× 0.886（Maxwell 分布平均，
  1/v 截面）。
* 氮：¹⁴N(n,p) σ ＝ 1.83 b、Q ＝ 0.626 MeV，× 0.886；氮的質量分率照 HU 粗分（軟組織 2.2%、骨 4.0%，ICRU 46）。
* 快中子：表面 3.4×10⁻¹³ Gy·cm²（THOR 公開的快中子污染 2.8×10⁻¹³ ＋ 超熱中子的反衝），e 折長度 2.2 cm。
* 光子：射束的 γ 1.3×10⁻¹³ Gy·cm²（e 折 12 cm）＋ 氫捕獲的 2.2 MeV γ（較寬，峰約 3 cm）。
* 側向：開口邊緣的 erfc，半影隨深度變寬；開口 → 皮膚的距離與深度照虛擬射源 500 mm 的平方反比。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_geom import Grid
from scipy.ndimage import map_coordinates
from scipy.special import erfc

DOSE_KEYS = ("boron_gy_per_ppm", "nitrogen_gy", "fast_neutron_gy", "photon_gy")
FLUX_KEYS = ("thermal_flux", "epithermal_flux", "fast_flux")
ALL_KEYS = DOSE_KEYS + FLUX_KEYS

SYNTHETIC_ENGINE = "synthetic"
SYNTHETIC_VERSION = "1"
DEMO_SOURCE_ID = "demo-epithermal-synthetic"

FLUENCE_PER_MU = 1.0e9
"""示範的監測量：1 MU ＝ 開口中心 1×10⁹ n/cm² 的超熱中子注量。"""
DEMO_EPI_FLUX = 1.0e9
"""示範射源的超熱中子通量（n/cm²/s）。"""

KERMA_B10_PER_PPM = 8.65e-14 * 0.886
"""每 ppm ¹⁰B、每單位熱中子注量的硼 kerma（Gy·cm²），Maxwell 平均。"""
KERMA_N_PER_FRACTION = 6.022e23 / 14.007 * 1.83e-24 * 0.886 * 0.626 * 1.602e-13 * 1000.0
"""每單位氮質量分率、每單位熱中子注量的氮 kerma（Gy·cm²）≈ 6.99×10⁻¹²。"""
FAST_SURFACE_GY_CM2 = 3.4e-13
BEAM_GAMMA_GY_CM2 = 1.3e-13
CAPTURE_GAMMA_GY_CM2 = 2.0e-13
VIRTUAL_SOURCE_MM = 500.0


@dataclass
class ComponentMaps:
    """每單位監測量的分量圖（`(k, j, i)`）與相對不確定度。"""

    grid: Grid
    maps: dict[str, np.ndarray]
    sd: dict[str, np.ndarray] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def __getitem__(self, key: str) -> np.ndarray:
        return self.maps[key]

    @property
    def demo(self) -> bool:
        return bool(self.meta.get("demo"))

    def write(self, out: Path) -> None:
        out = Path(out)
        out.mkdir(parents=True, exist_ok=True)
        arrays = {k: np.ascontiguousarray(v, dtype=np.float32) for k, v in self.maps.items()}
        arrays.update({f"{k}_sd": np.ascontiguousarray(v, dtype=np.float32) for k, v in self.sd.items()})
        np.savez_compressed(out / "components.npz", **arrays)
        meta = {**self.meta, "grid": self.grid.to_wire()}
        (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")


def check(c: ComponentMaps) -> list[str]:
    """格式檢查：四個劑量分量都要有、形狀跟網格一致、沒有負值。回問題清單（空 ＝ 通過）。"""
    problems = []
    shape = tuple(int(v) for v in reversed(c.grid.size))
    for k in DOSE_KEYS:
        if k not in c.maps:
            problems.append(f"分量圖缺 {k}")
            continue
        if c.maps[k].shape != shape:
            problems.append(f"分量圖 {k} 的形狀跟網格不一致")
        elif np.nanmin(c.maps[k]) < 0:
            problems.append(f"分量圖 {k} 有負值")
    return problems


def read(path: Path) -> ComponentMaps:
    """讀一個計算目錄（`components.npz` ＋ `meta.json`）。"""
    path = Path(path)
    meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
    grid = Grid.from_wire(meta["grid"])
    maps: dict[str, np.ndarray] = {}
    sd: dict[str, np.ndarray] = {}
    with np.load(path / "components.npz") as z:
        for k in z.files:
            if k.endswith("_sd"):
                sd[k[:-3]] = np.asarray(z[k], dtype=np.float32)
            else:
                maps[k] = np.asarray(z[k], dtype=np.float32)
    return ComponentMaps(grid=grid, maps=maps, sd=sd, meta=meta)


# ── 合成的示範分量圖 ──────────────────────────────────────────────────────────


def thermal_depth(d_cm: np.ndarray) -> np.ndarray:
    """熱中子注量 ÷ 入射超熱注量（中心軸、平行射束）。"""
    d = np.maximum(d_cm, 0.0)
    return 0.534 * (1.0 + 2.8 * d**1.5) * np.exp(-d / 1.45)


def epithermal_depth(d_cm: np.ndarray) -> np.ndarray:
    return np.exp(-np.maximum(d_cm, 0.0) / 1.8)


def fast_depth(d_cm: np.ndarray) -> np.ndarray:
    return 0.03 * np.exp(-np.maximum(d_cm, 0.0) / 3.0)


def capture_gamma_depth(d_cm: np.ndarray) -> np.ndarray:
    d = np.maximum(d_cm, 0.0)
    return (1.0 + 0.5 * d) * np.exp(-d / 5.0)


def density_from_hu(hu: np.ndarray) -> np.ndarray:
    """HU → 質量密度（g/cm³）的粗略換算（合成圖的深度用；不是 CT 校正曲線）。"""
    return np.clip(1.0 + np.asarray(hu, dtype=np.float32) / 1000.0, 0.0, 3.0)


def nitrogen_fraction_from_hu(hu: np.ndarray) -> np.ndarray:
    """氮的質量分率：空氣 0、軟組織 2.2%（ICRU 46 成人腦）、骨（HU > 300）4.0%（ICRU 46 顱骨）。"""
    hu = np.asarray(hu, dtype=np.float32)
    return np.where(hu < -400, 0.0, np.where(hu > 300, 0.040, 0.022)).astype(np.float32)


def _centers(grid: Grid) -> np.ndarray:
    ni, nj, nk = grid.size
    kk, jj, ii = np.meshgrid(np.arange(nk), np.arange(nj), np.arange(ni), indexing="ij")
    return grid.index_to_world(np.stack([ii, jj, kk], axis=-1).reshape(-1, 3).astype(np.float64))


def density_depth(
    rho: np.ndarray, grid: Grid, points: np.ndarray, direction: np.ndarray, step_mm: float | None = None
) -> np.ndarray:
    """每個點沿射束反方向（往射源）到網格邊的 ∫ρ ds（g/cm² × 10 ＝ 水等效 mm）。射束在網格外走的是空氣。"""
    u = np.asarray(direction, dtype=np.float64)
    u = u / np.linalg.norm(u)
    step = float(step_mm or min(grid.spacing))
    diag = float(np.linalg.norm(np.asarray(grid.size) * np.asarray(grid.spacing)))
    n = int(np.ceil(diag / step)) + 1
    w2i = grid.world_to_index_matrix
    out = np.zeros(len(points), dtype=np.float64)
    chunk = max(1, 4_000_000 // n)
    for a in range(0, len(points), chunk):
        p = points[a : a + chunk]
        t = (np.arange(n) + 0.5) * step
        q = p[:, None, :] - u[None, None, :] * t[None, :, None]
        idx = q.reshape(-1, 3) @ w2i[:3, :3].T + w2i[:3, 3]
        v = map_coordinates(rho, [idx[:, 2], idx[:, 1], idx[:, 0]], order=1, mode="constant", cval=0.0,
                            prefilter=False)  # fmt: skip
        out[a : a + chunk] = v.reshape(len(p), n).sum(axis=1) * step
    return out


def synthetic(
    hu: np.ndarray,
    grid: Grid,
    *,
    entry_lps: Any,
    direction_lps: Any,
    aperture_mm: float,
    gap_mm: float = 0.0,
    source_id: str = DEMO_SOURCE_ID,
    transport_boron_ppm: float = 0.0,
) -> ComponentMaps:
    """合成的示範分量圖（見模組說明）。`hu` 是 `grid` 上的 CT（`(k, j, i)`）；`entry_lps` 是射束中心軸進皮膚的點、
    `direction_lps` 是射束方向（射源 → 病人），`gap_mm` 是準直器出口到皮膚的距離。"""
    u = np.asarray(direction_lps, dtype=np.float64)
    u = u / np.linalg.norm(u)
    entry = np.asarray(entry_lps, dtype=np.float64)
    rho = density_from_hu(hu)
    pts = _centers(grid)
    depth_mm = density_depth(rho, grid, pts, u)
    rel = pts - entry
    t = rel @ u  # 沿中心軸，皮膚上 0
    r = np.linalg.norm(rel - t[:, None] * u[None, :], axis=1)
    # 開口在皮膚前 gap 處；虛擬射源再往前 VIRTUAL_SOURCE_MM
    z = np.maximum(gap_mm + t, 0.0)
    scale = VIRTUAL_SOURCE_MM / (VIRTUAL_SOURCE_MM + z)
    radius = 0.5 * aperture_mm / np.maximum(scale, 1e-3)
    d_cm = depth_mm / 10.0
    sigma = 3.0 + 2.5 * d_cm  # mm：熱中子擴散讓邊緣隨深度變寬
    lateral = 0.5 * erfc((r - radius) / (np.sqrt(2.0) * sigma))
    wide = 0.5 * erfc((r - radius) / (np.sqrt(2.0) * (sigma + 20.0)))
    inv_sq = scale**2
    upstream = t < -gap_mm  # 準直器後面（射源那一側）不算
    phi_th = np.where(upstream, 0.0, FLUENCE_PER_MU * thermal_depth(d_cm) * lateral * inv_sq)
    phi_epi = np.where(upstream, 0.0, FLUENCE_PER_MU * epithermal_depth(d_cm) * lateral * inv_sq)
    phi_fast = np.where(upstream, 0.0, FLUENCE_PER_MU * fast_depth(d_cm) * lateral * inv_sq)
    shape = tuple(int(v) for v in reversed(grid.size))
    w_n = nitrogen_fraction_from_hu(hu).reshape(-1)
    boron = KERMA_B10_PER_PPM * phi_th
    nitrogen = KERMA_N_PER_FRACTION * w_n * phi_th
    fast = np.where(upstream, 0.0, FAST_SURFACE_GY_CM2 * FLUENCE_PER_MU * np.exp(-d_cm / 2.2) * lateral * inv_sq)
    photon = np.where(
        upstream, 0.0,
        FLUENCE_PER_MU * inv_sq * (BEAM_GAMMA_GY_CM2 * np.exp(-d_cm / 12.0) * lateral
                                   + CAPTURE_GAMMA_GY_CM2 * capture_gamma_depth(d_cm) * wide),
    )  # fmt: skip
    maps = {
        "boron_gy_per_ppm": boron, "nitrogen_gy": nitrogen, "fast_neutron_gy": fast, "photon_gy": photon,
        "thermal_flux": phi_th, "epithermal_flux": phi_epi, "fast_flux": phi_fast,
    }  # fmt: skip
    maps = {k: np.ascontiguousarray(v.reshape(shape), dtype=np.float32) for k, v in maps.items()}
    base = {"boron_gy_per_ppm": 0.01, "nitrogen_gy": 0.01, "thermal_flux": 0.01, "epithermal_flux": 0.01,
            "fast_neutron_gy": 0.02, "fast_flux": 0.02, "photon_gy": 0.015}  # fmt: skip
    sd = {k: _synthetic_sd(v, base[k]) for k, v in maps.items()}
    meta = {
        "source_id": source_id,
        "engine": SYNTHETIC_ENGINE,
        "engine_version": SYNTHETIC_VERSION,
        "histories": 0,
        "demo": True,
        "synthetic": True,
        "transport_boron_ppm": float(transport_boron_ppm),
        "monitor": {
            "unit": "MU",
            "definition": "1 MU = 1e9 epithermal n/cm2 at the beam aperture centre (synthetic demo)",
            "rate_mu_per_min": DEMO_EPI_FLUX / FLUENCE_PER_MU * 60.0,
        },
        "beam": {"entry_lps": entry.tolist(), "direction_lps": u.tolist(), "aperture_mm": float(aperture_mm),
                 "gap_mm": float(gap_mm)},  # fmt: skip
        "kerma": {"boron_gy_cm2_per_ppm": KERMA_B10_PER_PPM, "nitrogen_gy_cm2_per_fraction": KERMA_N_PER_FRACTION,
                  "spectrum": "Maxwellian average of 1/v at 0.0253 eV"},  # fmt: skip
    }
    return ComponentMaps(grid=grid, maps=maps, sd=sd, meta=meta)


def _synthetic_sd(v: np.ndarray, u0: float) -> np.ndarray:
    """仿 Monte Carlo 的統計不確定度：相對值 ∝ 1/√(值／最大值)，上限 100%（不是真的估計）。"""
    peak = float(np.max(v)) if v.size else 0.0
    if peak <= 0:
        return np.ones_like(v, dtype=np.float32)
    rel = np.maximum(v / peak, 1e-6)
    return np.minimum(u0 / np.sqrt(rel), 1.0).astype(np.float32)
