"""電子射束的示範模型：射源參數、水假體模擬、射束品質量、公開參考資料。

**示範用**：參數擬合自一篇公開的 commissioning 文章（Narayanasamy 2016，Elekta Versa HD，CC BY 3.0；
`public_beam_data/electron/`），不代表任何一台機器，也不是臨床的射束模型（沒有量測資料可以驗收）。

射源模型（每個標稱能量一組參數）：

* 電子：高斯峰（`e_peak_mev`、標準差 `e_sigma_mev`）＋ 低能均勻尾巴（比例 `tail_fraction`，見 `spectrum_pdf`），
  從標稱射源點往 cutout 平面上「開口 ＋ 邊距」的矩形均勻瞄準；進到模擬網格（cutout 上方幾 mm）的那一刻再加高斯
  角分佈 `angular_sigma_rad`（每個方向軸）。等於一個平坦的平面射源帶著角分佈 —— 機頭散射箔、監測游離腔、射源到
  cutout 之間空氣的散射都折進 σθ。
* 光子污染：厚靶制動輻射形狀（Kramers，端點 `photon_emax_mev`），同一個點射源、同一個瞄準矩形，每個電子
  `photon_weight` 個光子。
* 沒有施源器的邊緣散射源（要「有施源器」與「只有 cutout」的量測差異才擬得出來，公開資料沒有）。cutout 用幾何輸運
  （GPU 對 OpenTOPAS 的 15 種 Cerrobend cutout 都在 1 %／1 mm 內）。

幾何（距射源，mm）：cutout 下表面在 `cutout_plane_mm`（Elekta 的施源器 95 cm；cutout 的尺寸以這個平面定義），
板厚 `plate_mm` Cerrobend，下面是空氣到 SSD 的水面。施源器大小 `field_mm` 是投影到 SSD 的邊長。
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

AIR = ("air", 0.001205, {"C": 0.000124, "N": 0.755268, "O": 0.231781, "Ar": 0.012827})
CERROBEND = ("cerrobend", 9.38, {"Bi": 0.50, "Pb": 0.267, "Sn": 0.133, "Cd": 0.10})
LEAD = ("lead", 11.35, {"Pb": 1.0})
EXTRA = (AIR, CERROBEND, LEAD)
"""模擬要的額外材料（`gpumc.tables.build(..., extra=EXTRA)`）。"""

REFERENCE_ID = "pub-narayanasamy2016-versahd-electron"
CHAMBER_DIAMETER_MM = 5.5
"""參考資料的剖面用 PTW Semiflex 31010（腔體直徑 5.5 mm）量：比較半影前，模擬的剖面先跟它的弦長響應卷積。"""


@dataclass
class Geometry:
    ssd_mm: float = 1000.0
    cutout_plane_mm: float = 950.0
    plate_mm: float = 13.0
    aim_margin_mm: float = 10.0
    """瞄準矩形比開口每邊多幾 mm（cutout 平面上；打在板上的電子 13 mm 的 Cerrobend 擋得住 25 MeV）。"""
    air_above_mm: float = 4.0
    """模擬網格從板上表面再往上幾 mm 開始；射源到這裡之間不模擬（角分佈與能譜已經包含）。"""
    voxel_xy_mm: float = 2.0
    voxel_z_mm: float = 1.0
    lateral_margin_mm: float = 40.0
    """水假體比照野每邊寬幾 mm。"""


@dataclass
class ElectronModel:
    nominal_mev: float
    e_peak_mev: float
    e_sigma_mev: float
    tail_fraction: float
    angular_sigma_rad: float
    photon_weight: float
    """每個電子幾個污染光子（同一個射源與瞄準矩形；劑量 ＝ 電子的 ＋ photon_weight × 光子的，都是每個入射粒子）。"""
    photon_emax_mev: float
    geometry: Geometry = field(default_factory=Geometry)
    lines_mev: list[float] = field(default_factory=list)
    line_weights: list[float] = field(default_factory=list)
    """擬合與驗證實際用的電子能譜（參數的能譜投影到基底的 0.25 MeV 格點；格點外的併到端點）。有就用它，
    參數只是描述；沒有才從參數算（`spectrum_lines`）。"""
    fit: dict[str, Any] = field(default_factory=dict)
    """擬合的紀錄（目標、殘差、驗證）；`scripts/fit-electron-demo-model.py` 寫。"""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, d: dict[str, Any]) -> ElectronModel:
        d = dict(d)
        d["geometry"] = Geometry(**d.get("geometry", {}))
        return cls(**d)


# ── 能譜 ────────────────────────────────────────────────────────────────────────

GRID_STEP_MEV = 0.25


def energy_grid(e_lo: float, e_hi: float, step: float = GRID_STEP_MEV) -> np.ndarray:
    lo = max(step, math.floor(e_lo / step) * step)
    return np.round(np.arange(lo, e_hi + step / 2, step), 6)


TAIL_LOW = 0.25
"""低能尾巴從 TAIL_LOW × 峰值能量到峰值（均勻）。"""


def spectrum_pdf(peak: float, sigma: float, tail: float) -> tuple[np.ndarray, np.ndarray]:
    """電子能譜：(1 − tail) × 高斯(peak, sigma) ＋ tail × 均勻(TAIL_LOW·peak, peak)。回 (E, pdf)，積分 1。
    低能尾巴代表散射箔、空氣與施源器散射掉能量的電子：深度劑量的肩部變寬、表面劑量變高，Rp 不變。"""
    sigma = max(sigma, 1e-3)
    e = np.linspace(TAIL_LOW * peak * 0.98, peak + 5 * sigma, 2001)
    g = np.exp(-0.5 * ((e - peak) / sigma) ** 2)
    g /= np.trapezoid(g, e)
    u = ((e >= TAIL_LOW * peak) & (e <= peak)).astype(float)
    u /= np.trapezoid(u, e)
    return e, (1 - tail) * g + tail * u


def node_weights(grid: np.ndarray, e: np.ndarray, pdf: np.ndarray) -> np.ndarray:
    """能譜投影到能量格點的「帽子函數」權重（∫ pdf(E) hat_j(E) dE）：對格點上的單能基底線性內插，參數變一點、
    權重就變一點（擬合需要的平滑）。格點外的機率併到端點；總和 1。"""
    h = float(grid[1] - grid[0])
    x = np.clip((e - grid[0]) / h, 0.0, len(grid) - 1.0)
    j = np.minimum(np.floor(x).astype(int), len(grid) - 2)
    f = x - j
    w = np.zeros(len(grid))
    de = np.gradient(e)
    np.add.at(w, j, pdf * (1 - f) * de)
    np.add.at(w, j + 1, pdf * f * de)
    return w / w.sum()


def kramers_lines(e_max: float, n: int = 40, e_min: float = 0.1) -> tuple[list[float], list[float]]:
    """厚靶制動輻射的形狀（Kramers：φ(k) ∝ (E − k)／k）：光子污染的能譜。"""
    k = np.linspace(e_min, e_max, n + 1)
    mid = 0.5 * (k[:-1] + k[1:])
    w = (e_max - mid) / mid * np.diff(k)
    return mid.tolist(), (w / w.sum()).tolist()


# ── 水假體模擬 ──────────────────────────────────────────────────────────────────


@dataclass
class Phantom:
    mat: np.ndarray
    rho: np.ndarray
    spacing: tuple[float, float, float]
    corner: tuple[float, float, float]
    water: np.ndarray
    """(nz,) bool：水的層。"""
    source_z: float
    """射源在網格座標的 z（網格上緣 z ＝ 0）。"""
    aim_half_mm: float
    """瞄準矩形的半寬，投影到距射源 `sad_mm` 的平面（`transport.Source` 的 hx、hy）。"""
    sad_mm: float


def phantom(names: list[str], field_mm: float, depth_mm: float, geo: Geometry) -> Phantom:
    from .gpumc import tables

    vxy, vz = geo.voxel_xy_mm, geo.voxel_z_mm
    open_mm = field_mm * geo.cutout_plane_mm / geo.ssd_mm
    half = math.ceil((field_mm / 2 + geo.lateral_margin_mm) / vxy) * vxy
    n = int(round(2 * half / vxy))
    top = geo.cutout_plane_mm - geo.plate_mm - geo.air_above_mm
    nz = int(round((geo.ssd_mm - top + depth_mm) / vz))
    z = top + (np.arange(nz) + 0.5) * vz
    mat = np.full((nz, n, n), names.index("air"), np.uint8)
    rho = np.full(mat.shape, AIR[1], np.float32)
    c = (np.arange(n) + 0.5) * vxy - half
    xx, yy = np.meshgrid(c, c, indexing="xy")
    hole = (np.abs(xx) < open_mm / 2) & (np.abs(yy) < open_mm / 2)
    for k in np.flatnonzero((z > geo.cutout_plane_mm - geo.plate_mm) & (z < geo.cutout_plane_mm)):
        mat[k][~hole] = names.index("cerrobend")
        rho[k][~hole] = CERROBEND[1]
    water = z > geo.ssd_mm
    mat[water] = tables.WATER
    rho[water] = 1.0
    aim = (open_mm / 2 + geo.aim_margin_mm) * geo.ssd_mm / geo.cutout_plane_mm
    return Phantom(mat, rho, (vxy, vxy, vz), (-half, -half, 0.0), water, -top, aim, geo.ssd_mm)


def simulate(tb: Any, ph: Phantom, energies: list[float], weights: list[float], particle: str,
             angular_sigma_rad: float, histories: int, seed: int = 1) -> tuple[np.ndarray, np.ndarray]:  # fmt: skip
    """水中劑量與 1σ（Gy／入射粒子；(nz_水, ny, nx)，z 從水面算）。"""
    from .gpumc import transport

    src = transport.Source("point", origin=(0.0, 0.0, ph.source_z), direction=(0.0, 0.0, 1.0), ex=(1.0, 0.0, 0.0),
                           ey=(0.0, 1.0, 0.0), hx=ph.aim_half_mm, hy=ph.aim_half_mm, energies_mev=energies,
                           weights=weights, sad=ph.sad_mm,
                           particle=particle, angular_sigma_rad=angular_sigma_rad)  # fmt: skip
    r = transport.simulate(tb, ph.mat, ph.rho, ph.spacing, ph.corner, src, histories, seed=seed)
    d = transport.dose_gy_per_history(r.edep_mev, ph.rho, ph.spacing)
    s = transport.dose_gy_per_history(r.sigma_mev, ph.rho, ph.spacing)
    return d[ph.water], s[ph.water]


def central_axis(cube: np.ndarray, voxel_xy_mm: float, half_width_mm: float) -> np.ndarray:
    """中心軸：中央 (2·half_width)² 平均。"""
    _, ny, nx = cube.shape
    h = max(1, int(round(half_width_mm / voxel_xy_mm)))
    return cube[:, ny // 2 - h : ny // 2 + h, nx // 2 - h : nx // 2 + h].mean(axis=(1, 2))


def profile(cube: np.ndarray, depth_mm: float, voxel_z_mm: float, axis: str, band_mm: float,
            voxel_xy_mm: float) -> np.ndarray:  # fmt: skip
    """深度 `depth_mm` 的剖面（深度內插）；另一個軸取中央 ±band 平均。"""
    zc = (np.arange(cube.shape[0]) + 0.5) * voxel_z_mm
    k = int(np.clip(np.searchsorted(zc, depth_mm) - 1, 0, len(zc) - 2))
    f = (depth_mm - zc[k]) / voxel_z_mm
    plane = (1 - f) * cube[k] + f * cube[k + 1]
    h = max(1, int(round(band_mm / voxel_xy_mm)))
    if axis == "x":
        c = plane.shape[0] // 2
        return plane[c - h : c + h].mean(axis=0)
    c = plane.shape[1] // 2
    return plane[:, c - h : c + h].mean(axis=1)


# ── 射束品質量 ──────────────────────────────────────────────────────────────────


def _crossing(z: np.ndarray, p: np.ndarray, start: int, level: float) -> float:
    """從 `start` 往後第一次低於 `level` 的位置（線性內插）。"""
    below = np.flatnonzero(p[start:] < level)
    if not len(below):
        return float("nan")
    k = start + int(below[0])
    return float(z[k - 1] + (p[k - 1] - level) / (p[k - 1] - p[k]) * (z[k] - z[k - 1]))


def depth_quality(pdd: np.ndarray, dz: float) -> dict[str, float]:
    """深度劑量的品質量（照 Narayanasamy 2016 的定義；PDD 以最大值 ＝ 100 %）：

    dmax（峰附近 ≥ 97 % 的點二次擬合）、D90／D80／D50（劑量）、Rp（D50 處的切線與制動輻射尾巴的交點；切線斜率
    取 D80–D20）、Ds（0.5 mm）、Dx（尾巴的直線外推回 Rp；尾巴取 Rp ＋ 1 cm 之後）。"""
    z = (np.arange(len(pdd)) + 0.5) * dz
    sm = np.convolve(pdd, np.ones(5) / 5, mode="same")
    j = int(np.argmax(sm[2:-2])) + 2
    near = np.flatnonzero(sm >= 0.97 * sm[j])
    near = near[(near >= j - 15) & (near <= j + 15)]
    if len(near) >= 3:
        a2, a1, a0 = np.polyfit(z[near], pdd[near], 2)
        zm = -a1 / (2 * a2) if a2 < 0 else z[j]
        zm = float(np.clip(zm, z[near[0]], z[near[-1]]))
        peak = float(a0 + a1 * zm + a2 * zm * zm)
    else:
        zm, peak = float(z[j]), float(pdd[j])
    p = pdd / peak * 100.0
    start = int(np.searchsorted(z, zm))
    d90, d80, d50, d20 = (_crossing(z, p, start, v) for v in (90.0, 80.0, 50.0, 20.0))
    slope = 60.0 / (d20 - d80)
    rp_guess = d50 + 50.0 / slope
    tail = z > rp_guess + 10.0
    if tail.sum() >= 5:
        a, b = np.polyfit(z[tail], p[tail], 1)
    else:
        a, b = 0.0, float(p[-5:].mean())
    # 切線 p ＝ 50 − slope·(z − D50) 與尾巴 p ＝ a·z ＋ b 的交點
    rp = float((50.0 + slope * d50 - b) / (slope + a))
    return {
        "dmax_mm": zm,
        "d90_mm": d90,
        "d80_mm": d80,
        "d50_mm": d50,
        "rp_mm": rp,
        "ds_percent": float(np.interp(0.5, z, p)),
        "dx_percent": float(a * rp + b),
        "r90_mm": d90,
    }


def chamber_kernel(diameter_mm: float, step_mm: float) -> np.ndarray:
    """圓柱腔體垂直掃描的一維響應（弦長權重 ∝ √(1 − (2x／d)²)），步長 `step_mm`。"""
    n = int(math.ceil(diameter_mm / 2 / step_mm))
    x = np.arange(-n, n + 1) * step_mm
    w = np.sqrt(np.clip(1 - (2 * x / diameter_mm) ** 2, 0, None))
    return w / w.sum()


def profile_quality(prof: np.ndarray, step_mm: float, chamber_mm: float = 0.0) -> dict[str, float]:
    """剖面的半影（80 %–20 % 的中心軸值，左右平均）、平坦度（80 % FWHM 內 100·max／min）、對稱性
    （同區內 100·max D(x)／D(−x)）—— 照 Narayanasamy 2016（MEPHYSTO）的定義。先內插到 0.2 mm；`chamber_mm` > 0
    就先跟腔體響應卷積。平坦度與對稱性用平滑過的剖面（Savitzky–Golay，7 點二次；量測端也平滑過），半影不平滑。"""
    from scipy.signal import savgol_filter

    n = len(prof)
    x = (np.arange(n) + 0.5 - n / 2) * step_mm
    xf = np.arange(x[0], x[-1] + 1e-9, 0.2)
    pf = np.interp(xf, x, prof)
    if chamber_mm > 0:
        pf = np.convolve(pf, chamber_kernel(chamber_mm, 0.2), mode="same")
    c = len(xf) // 2
    cax = float(pf[c - 2 : c + 3].mean())
    q = pf / cax * 100.0

    def edge(level: float, side: int) -> float:
        idx = range(c, len(xf) - 1) if side > 0 else range(c, 0, -1)
        for i in idx:
            k = i + side
            if q[k] < level <= q[i]:
                return float(xf[i] + (q[i] - level) / (q[i] - q[k]) * (xf[k] - xf[i]))
        return float("nan")

    pen = 0.5 * ((edge(20, 1) - edge(80, 1)) + (edge(80, -1) - edge(20, -1)))
    left, right = edge(50, -1), edge(50, 1)
    lim = 0.8 * (right - left) / 2
    inside = np.abs(xf) <= lim
    qs = np.interp(xf, x, savgol_filter(prof, 7, 2)) if n >= 7 else np.interp(xf, x, prof)
    if chamber_mm > 0:
        qs = np.convolve(qs, chamber_kernel(chamber_mm, 0.2), mode="same")
    qs = qs / cax * 100.0
    qi = qs[inside]
    flat = float(100.0 * qi.max() / qi.min())
    sym = float(100.0 * np.max(qi / qi[::-1]))
    return {"penumbra_80_20_mm": pen, "flatness_percent": flat, "symmetry_percent": sym, "width50_mm": right - left}


# ── 公開參考資料 ────────────────────────────────────────────────────────────────


def reference(dataset_id: str = REFERENCE_ID) -> dict[str, Any]:
    from importlib import resources

    from .beam_data import PUBLIC_DIR

    f = resources.files("rtgaia_dosecalc") / PUBLIC_DIR / "electron" / f"{dataset_id}.json"
    return json.loads(f.read_text(encoding="utf-8"))


def reference_values(ref: dict[str, Any], energy_mev: float) -> dict[str, dict[str, Any]]:
    """一個能量的參考值：{quantity 或 quantity:axis → {value, conditions, reference}}。"""
    out: dict[str, dict[str, Any]] = {}
    for m in ref["measurements"]:
        c = m["conditions"]
        if abs(c["energy_mev"] - energy_mev) > 1e-6:
            continue
        key = m["quantity"] + (f":{c['axis']}" if "axis" in c else "")
        out[key] = {"value": m["points"][0][0], "conditions": c, "reference": m["reference"]}
    return out


# ── 內建示範模型 ────────────────────────────────────────────────────────────────

MODELS_DIR = "electron_models"
"""套件附的示範模型（`scripts/fit-electron-demo-model.py --write-models` 寫；每個檔案的 `fit` 有擬合與驗證的紀錄）。"""


def builtin_models() -> dict[float, ElectronModel]:
    """{標稱能量 MeV → 示範模型}。"""
    from importlib import resources

    root = resources.files("rtgaia_dosecalc") / MODELS_DIR
    out: dict[float, ElectronModel] = {}
    if not root.is_dir():
        return out
    for entry in sorted(root.iterdir(), key=lambda e: e.name):
        if entry.name.endswith(".json"):
            m = ElectronModel.from_json(json.loads(entry.read_text(encoding="utf-8")))
            out[m.nominal_mev] = m
    return out


def spectrum_lines(model: ElectronModel) -> tuple[list[float], list[float]]:
    """模型的電子能譜：存著的擬合能譜；沒有就把參數的能譜投影到 0.25 MeV 格點（基底的格點）。"""
    if model.lines_mev:
        return list(model.lines_mev), list(model.line_weights)
    grid = energy_grid(TAIL_LOW * model.e_peak_mev * 0.98, model.e_peak_mev + 5 * model.e_sigma_mev)
    w = node_weights(grid, *spectrum_pdf(model.e_peak_mev, model.e_sigma_mev, model.tail_fraction))
    keep = w > 1e-6
    return grid[keep].tolist(), (w[keep] / w[keep].sum()).tolist()


def model_dose(tb: Any, names: list[str], model: ElectronModel, field_mm: float, histories: int,
               depth_mm: float | None = None, seed: int = 1) -> np.ndarray:  # fmt: skip
    """模型在 SSD 下的水中劑量（Gy／入射電子；電子 ＋ `photon_weight` × 光子污染；(nz, ny, nx)，z 從水面算）。"""
    depth = depth_mm if depth_mm is not None else float(np.ceil((model.nominal_mev * 7.0 + 30.0) / 10.0) * 10.0)
    ph = phantom(names, field_mm, depth, model.geometry)
    lines, w = spectrum_lines(model)
    de, _ = simulate(tb, ph, lines, w, "electron", model.angular_sigma_rad, histories, seed=seed)
    pl, pw = kramers_lines(model.photon_emax_mev)
    dg, _ = simulate(tb, ph, pl, pw, "photon", 0.0, histories, seed=seed + 1)
    return de + model.photon_weight * dg
