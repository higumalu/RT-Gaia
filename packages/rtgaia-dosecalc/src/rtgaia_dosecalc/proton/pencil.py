"""質子 PBS 的解析鉛筆束（逆向計畫的劑量影響矩陣）：每個 spot 對每個體素的劑量，給最佳化用；最後的劑量一律用
Monte Carlo（`plan_dose`）算、差值當修正項加回最佳化（跟光子 CCCS → MC 同一套做法）。

* **核**（`Kernels`）：每個節點能量（每 `NODE_STEP_MEV`）用 GPU Monte Carlo 在水裡跑一支沒有發散的鉛筆束（能量、能量分散
  照射束模型）→ 側向積分的深度劑量 IDD(w)（MeV/mm／質子）與多重散射的側向 σ_MCS(w)（核心的高斯：±2.5σ 裡的二階動差、
  修正截斷與格寬）。存在快取目錄（照射束模型的雜湊），之後直接讀。中間的能量照 R80 縮放深度、兩個節點線性內插。
* **WEPL**：CT → 每個體素的 SPR（跟 MC 同一套材質與阻擋本領表：`patient.spr_per_density` × 密度），沿每條發散的射線
  （虛擬射源距離 x、y 各自）積分；深度的原點是「等中心平面的能量」那一點（模型的能量定義在那裡，前面的空氣扣掉）。
* **劑量**：D ＝ IDD(w) × 側向高斯（σ² ＝ 空氣中的光學 σ(z)² ＋ σ_MCS(w)² ＋ range shifter 的散射²）
  × 1.602e-7 Gy／(MeV/mm³) × 每 MU 質子數 × 分次 × RBE —— 劑量是水的劑量（WEPL 上的 IDD），
  跟引擎預設的 dose-to-water 一致。
  range shifter：WEPL 加上它的 WET（MC 的板子照同一個表換成實體厚度，射程一致），散射角用 Highland 公式（PMMA），
  在它下游的距離上展開。
* 側向在 `CUTOFF_SIGMA` 個 σ 外截掉；IDD 用側向積分的值配單一高斯 —— 核反應的寬暈（halo）被收進核心：大照野裡面
  沒差，邊緣與小照野偏高幾 %，這些交給 Monte Carlo 的修正項。
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from scipy.ndimage import map_coordinates

from ..delivery import bld_to_lps
from .beam_model import ProtonBeamModel

KERNEL_VERSION = 1
NODE_STEP_MEV = 5.0
KERNEL_HISTORIES = 200_000
KERNEL_DZ_MM = 0.5
KERNEL_DX_MM = 0.5
KERNEL_HALF_MM = 60.0
CUTOFF_SIGMA = 3.0
GY_PER_MEV_MM3 = 1.602176634e-7
"""1 MeV 沉積在 1 mm³ 的水（1e-6 kg）＝ 1.602e-7 Gy。"""
PMMA_X0_MM = 408.0
"""PMMA 的輻射長度（Highland 公式）。"""
SPR_PMMA = 1.166
"""PMMA 的 WET ÷ 實體厚度：跟 MC 同一個 Geant4 表的 CSDA 射程差（`patient.slab_thickness_mm`；30–57 mm、100–220 MeV
在 1.164–1.168 之間）。只用在 range shifter 的散射（厚度、板子中心的位置）；射程直接加 WET —— MC 的板子厚度就是照
同一個表換的，兩邊的 R80 一致。"""
RS_LOSS_PER_MM = 0.0015
"""range shifter 每 mm WET 多掉的劑量比例（相對於同樣 WET 的水；對 MC 引擎校的：120 MeV ＋ 57 mm 的 PMMA 少 8 %
—— 板子裡的核反應產物大角度散開、走過空氣間隙後多半落在照野外）。"""
PROTON_MASS_MEV = 938.272088
SPR_AIR = 0.00107
"""空氣的 SPR（深度原點的修正用；跟材質表的差 < 0.0001 → 300 mm 空氣差 0.03 mm）。"""
FAN_DZ_MM = 1.0
BODY_DENSITY = 0.02
PAIR_CHUNK = 12_000_000


def model_hash(model: ProtonBeamModel) -> str:
    return hashlib.sha1(model.to_json().encode("utf-8")).hexdigest()[:12]


def r80_mm(model: ProtonBeamModel, nominal_mev: float) -> float:
    """標稱能量在水中的 R80（射束模型每一層擬合時記下的值，log–log 內插；沒有就用 Bortfeld 的冪次律）。"""
    pts = sorted((lay.nominal_mev, float(((lay.fit_info or {}).get("energy") or {}).get("r80_model_mm") or 0.0))
                 for lay in model.layers)  # fmt: skip
    pts = [(e, r) for e, r in pts if r > 0]
    if len(pts) < 2:
        return 0.022 * nominal_mev**1.77
    le = np.log([e for e, _ in pts])
    lr = np.log([r for _, r in pts])
    x = math.log(nominal_mev)
    if x <= le[0] or x >= le[-1]:  # 兩端外照端點那一段的斜率外推
        i = 0 if x <= le[0] else len(le) - 2
        return float(math.exp(lr[i] + (lr[i + 1] - lr[i]) / (le[i + 1] - le[i]) * (x - le[i])))
    return float(math.exp(np.interp(x, le, lr)))


def energy_for_r80(model: ProtonBeamModel, depth_mm: float, lo: float, hi: float) -> float:
    """R80 ＝ 這個水等效深度的標稱能量（二分法；夾在 [lo, hi]）。"""
    if depth_mm <= r80_mm(model, lo):
        return lo
    if depth_mm >= r80_mm(model, hi):
        return hi
    a, b = lo, hi
    for _ in range(50):
        m = 0.5 * (a + b)
        if r80_mm(model, m) < depth_mm:
            a = m
        else:
            b = m
    return 0.5 * (a + b)


# ── 核 ─────────────────────────────────────────────────────────────────────────


@dataclass
class Kernel:
    nominal_mev: float
    dw: float
    idd: np.ndarray
    """MeV/mm／質子（每個 w 格的中心：(i ＋ 0.5)·dw）。"""
    sigma: np.ndarray
    """多重散射的側向 σ（mm）。"""
    r80: float
    w_end: float
    """這個深度以後 IDD 視為 0。"""

    def lookup(self, w: Any) -> tuple[Any, Any]:
        """(IDD, σ_MCS) 在 WEPL `w`（CuPy 或 NumPy 陣列）的線性內插；範圍外 IDD ＝ 0。"""
        xp = _xp(w)
        f = w / self.dw - 0.5
        i0 = xp.clip(xp.floor(f).astype(xp.int32), 0, self.idd.size - 2)
        t = xp.clip(f - i0, 0.0, 1.0)
        idd = xp.asarray(self.idd, dtype=xp.float32)
        sig = xp.asarray(self.sigma, dtype=xp.float32)
        d = idd[i0] * (1 - t) + idd[i0 + 1] * t
        s = sig[i0] * (1 - t) + sig[i0 + 1] * t
        d = xp.where((w < 0) | (w >= self.w_end), 0.0, d)
        return d.astype(xp.float32), s.astype(xp.float32)


def _xp(a: Any) -> Any:
    if isinstance(a, np.ndarray):
        return np
    import cupy as cp

    return cp


def _core_sigma(x: np.ndarray, prof: np.ndarray) -> float:
    """側向分佈的核心高斯 σ：±2.5σ 裡的二階動差（迭代），除以截斷高斯的比例，扣掉格寬。"""
    tot = float(prof.sum())
    if tot <= 0:
        return 0.0
    s2 = float((prof * x * x).sum() / tot)
    trunc = 1.0 - 5.0 * math.exp(-3.125) / math.sqrt(2 * math.pi) / math.erf(2.5 / math.sqrt(2))
    for _ in range(6):
        sel = np.abs(x) <= 2.5 * math.sqrt(max(s2, 1e-6))
        if sel.sum() < 3:
            break
        s2 = float((prof[sel] * x[sel] ** 2).sum() / max(prof[sel].sum(), 1e-30)) / trunc
    return math.sqrt(max(s2 - KERNEL_DX_MM**2 / 12.0, 0.0))


def simulate_node(prep: Any, model: ProtonBeamModel, nominal: float, histories: int = KERNEL_HISTORIES,
                  seed: int = 17) -> Kernel:  # fmt: skip
    """一個節點能量的核：水裡沒有發散的鉛筆束（能量、能量分散照模型在等中心平面的值）。"""
    from ..physval.cases import WATER, slab_phantom
    from ..physval.model import PencilBeam, Physics
    from . import gpu

    src = model.source_at(nominal, 0.0)
    depth = math.ceil((r80_mm(model, nominal) * 1.15 + 15.0) / KERNEL_DZ_MM) * KERNEL_DZ_MM
    nx = int(round(2 * KERNEL_HALF_MM / KERNEL_DX_MM)) + 1
    ph = slab_phantom([(WATER, depth)], dz=KERNEL_DZ_MM, lateral=(nx, KERNEL_DX_MM), lateral_y=(1, 4000.0))
    beam = PencilBeam(particle="proton", energy_mev=src.energy_mev, sigma_e_mev=src.sigma_e_mev)
    r = gpu.simulate(prep, ph, beam, Physics("full", neutrons="kill"), histories, seed, batches=4)
    edep = r.edep[:, 0, :]  # (nz, nx) MeV／質子
    idd = edep.sum(axis=1) / KERNEL_DZ_MM
    x = ph.x_centers()
    sig = np.array([_core_sigma(x, edep[k]) for k in range(edep.shape[0])])
    z = ph.z_centers()
    peak = int(np.argmax(idd))
    tail = np.flatnonzero((np.arange(idd.size) > peak) & (idd < 0.8 * idd[peak]))
    r80 = float(z[tail[0]]) if len(tail) else float(z[-1])
    if len(tail):  # R80 的線性內插
        k = tail[0]
        a, b = idd[k - 1], idd[k]
        r80 = float(z[k - 1] + (a - 0.8 * idd[peak]) / max(a - b, 1e-30) * (z[k] - z[k - 1]))
    # 射程末端之後只剩雜訊：σ 照末端的值、IDD 在 R80 ＋ 落差幾倍之外歸零
    end = r80 + 8.0 + 0.02 * r80
    good = (z <= r80) & (idd > 0.05 * idd[peak])
    last = float(sig[good][-1]) if good.any() else 0.0
    sig = np.where(z > r80, last, sig)
    sig = np.maximum.accumulate(np.nan_to_num(sig))  # 多重散射只會越走越寬（去掉淺處的統計起伏）
    idd = np.where(z >= end, 0.0, idd)
    return Kernel(nominal, KERNEL_DZ_MM, idd.astype(np.float32), sig.astype(np.float32), r80, end)


@dataclass
class Kernels:
    """一個射束模型的核（節點能量隨用隨算、存檔快取）。`prep` 是 `gpu.prepare` 的結果（要的時候才用）。"""

    model: ProtonBeamModel
    cache_dir: Path
    prep: Any = None
    histories: int = KERNEL_HISTORIES
    _nodes: dict[float, Kernel] = field(default_factory=dict)

    def node(self, nominal: float) -> Kernel:
        nominal = round(float(nominal), 3)
        if nominal in self._nodes:
            return self._nodes[nominal]
        d = Path(self.cache_dir) / f"pb-{model_hash(self.model)}-v{KERNEL_VERSION}-{self.histories}"
        path = d / f"{nominal:.3f}.npz"
        if path.exists():
            z = np.load(path)
            k = Kernel(nominal, float(z["dw"]), z["idd"], z["sigma"], float(z["r80"]), float(z["w_end"]))
        else:
            if self.prep is None:
                raise RuntimeError("proton kernel tables need the GPU tables (prep)")
            k = simulate_node(self.prep, self.model, nominal, self.histories)
            d.mkdir(parents=True, exist_ok=True)
            tmp = d / f".{nominal:.3f}.tmp.npz"
            np.savez(tmp, dw=k.dw, idd=k.idd, sigma=k.sigma, r80=k.r80, w_end=k.w_end)
            tmp.replace(path)
        self._nodes[nominal] = k
        return k

    def at(self, nominal: float) -> Kernel:
        """任意標稱能量：兩個節點照 R80 縮放深度後線性內插（積分照能量比例）。"""
        lo = min(lay.nominal_mev for lay in self.model.layers)
        hi = max(lay.nominal_mev for lay in self.model.layers)
        e1 = max(lo, min(hi - NODE_STEP_MEV, lo + math.floor((nominal - lo) / NODE_STEP_MEV) * NODE_STEP_MEV))
        e2 = min(hi, e1 + NODE_STEP_MEV)
        if abs(nominal - e1) < 1e-6:
            return self.node(e1)
        if abs(nominal - e2) < 1e-6:
            return self.node(e2)
        k1, k2 = self.node(e1), self.node(e2)
        t = (nominal - e1) / (e2 - e1)
        r = math.exp(math.log(k1.r80) + t * (math.log(k2.r80) - math.log(k1.r80)))
        dw = k1.dw
        n = int(math.ceil(max(k1.w_end * r / k1.r80, k2.w_end * r / k2.r80) / dw)) + 2
        w = (np.arange(n) + 0.5) * dw
        idd = np.zeros(n)
        sig = np.zeros(n)
        for k, wt, e in ((k1, 1 - t, e1), (k2, t, e2)):
            s = k.r80 / r
            d_i, s_i = k.lookup(w * s)
            idd += wt * np.asarray(d_i) * (nominal / e) * s
            sig += wt * np.asarray(s_i)
        w_end = (1 - t) * k1.w_end * r / k1.r80 + t * k2.w_end * r / k2.r80
        return Kernel(nominal, dw, idd.astype(np.float32), sig.astype(np.float32), r, w_end)


# ── 幾何與 WEPL ───────────────────────────────────────────────────────────────


@dataclass
class BeamGeometry:
    gantry_deg: float
    couch_deg: float
    collimator_deg: float
    patient_position: str
    isocenter_lps: tuple[float, float, float]
    virtual_sad_mm: tuple[float, float]

    @property
    def rotation(self) -> np.ndarray:
        return bld_to_lps(self.gantry_deg, self.collimator_deg, self.couch_deg, self.patient_position)

    def to_beam(self, p: np.ndarray, shift: np.ndarray | None = None) -> np.ndarray:
        """LPS 的點（(n, 3)）→ (x, y, z)：BLD 的 x、y，z 沿射束往下游（等中心 ＝ 0）。`shift`：病人在 LPS 移了這麼多
        （擺位誤差：等於射束往反方向移）。"""
        iso = np.asarray(self.isocenter_lps, dtype=np.float64)
        if shift is not None:
            iso = iso - np.asarray(shift, dtype=np.float64)
        q = (np.asarray(p, dtype=np.float64) - iso) @ self.rotation
        return np.stack([q[:, 0], q[:, 1], -q[:, 2]], axis=1)

    def to_lps(self, x: np.ndarray, y: np.ndarray, z: np.ndarray) -> np.ndarray:
        q = np.stack(np.broadcast_arrays(x, y, -z), axis=-1)
        return q @ self.rotation.T + np.asarray(self.isocenter_lps, dtype=np.float64)

    def fan(self, xyz: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """射束座標 → 投影到等中心平面（沿發散的射線）的 (X, Y)。"""
        vx, vy = self.virtual_sad_mm
        z = xyz[:, 2]
        return xyz[:, 0] / (1 + z / vx), xyz[:, 1] / (1 + z / vy)


@dataclass
class FanGrid:
    """沿發散射線的 WEPL：(nz, ny, nx)，格點 (X, Y) 在等中心平面、z 沿射束。"""

    x0: float
    y0: float
    dxy: float
    z0: float
    dz: float
    wepl: np.ndarray

    def sample(self, X: np.ndarray, Y: np.ndarray, z: np.ndarray) -> np.ndarray:
        """WEPL；網格外 → NaN（側向）或 0（上游）／最後一格（下游）。"""
        fz = (z - self.z0) / self.dz - 0.5
        fy = (Y - self.y0) / self.dxy - 0.5
        fx = (X - self.x0) / self.dxy - 0.5
        nz, ny, nx = self.wepl.shape
        out = map_coordinates(self.wepl, [np.clip(fz, 0, nz - 1), fy, fx], order=1, mode="nearest", prefilter=False)
        out = np.where((fx < -0.5) | (fx > nx - 0.5) | (fy < -0.5) | (fy > ny - 0.5), np.nan, out)
        return np.where(fz < -0.5, 0.0, out)


def _sample_ct(values: np.ndarray, ct_grid: Any, p: np.ndarray, cval: float) -> np.ndarray:
    w2i = ct_grid.world_to_index_matrix
    idx = p.reshape(-1, 3) @ w2i[:3, :3].T + w2i[:3, 3]
    out = map_coordinates(values, [idx[:, 2], idx[:, 1], idx[:, 0]], order=1, mode="constant", cval=cval,
                          prefilter=False)  # fmt: skip
    return out.reshape(p.shape[:-1])


def fan_grid(geom: BeamGeometry, spr_ct: np.ndarray, rho_ct: np.ndarray, ct_grid: Any, half_xy: tuple[float, float],
             *, dxy: float = 2.0, shift: np.ndarray | None = None, center_xy: tuple[float, float] = (0.0, 0.0),
             dz: float = FAN_DZ_MM) -> FanGrid:  # fmt: skip
    """等中心平面上 [center ± half] 的發散射線 WEPL（`shift`：擺位誤差，病人在 LPS 的位移）。"""
    if shift is not None:
        geom = BeamGeometry(geom.gantry_deg, geom.couch_deg, geom.collimator_deg, geom.patient_position,
                            tuple(np.asarray(geom.isocenter_lps) - np.asarray(shift)), geom.virtual_sad_mm)  # type: ignore[arg-type]
    vx, vy = geom.virtual_sad_mm
    nx = max(2, int(math.ceil(2 * half_xy[0] / dxy)))
    ny = max(2, int(math.ceil(2 * half_xy[1] / dxy)))
    xs = center_xy[0] - nx * dxy / 2 + (np.arange(nx) + 0.5) * dxy
    ys = center_xy[1] - ny * dxy / 2 + (np.arange(ny) + 0.5) * dxy
    # 先粗找身體的範圍（沿 z 每 2.5 mm、側向 15 × 15 條射線）
    zs = np.arange(-900.0, 900.0, 2.5)
    px, py = np.meshgrid(np.linspace(xs[0], xs[-1], 15), np.linspace(ys[0], ys[-1], 15), indexing="xy")
    pts = geom.to_lps(px.ravel()[None, :] * (1 + zs[:, None] / vx), py.ravel()[None, :] * (1 + zs[:, None] / vy),
                      zs[:, None] + 0 * px.ravel()[None, :])  # fmt: skip
    body = _sample_ct(rho_ct, ct_grid, pts, 0.0) > BODY_DENSITY
    hit = np.flatnonzero(body.any(axis=1))
    if not len(hit):
        z_in, z_out = -10.0, 10.0
    else:
        z_in, z_out = float(zs[hit[0]]) - 5.0, float(zs[hit[-1]]) + 5.0
    nz = int(math.ceil((z_out - z_in) / dz))
    zc = z_in + (np.arange(nz) + 0.5) * dz
    XX, YY = np.meshgrid(xs, ys, indexing="xy")
    spr = np.zeros((nz, ny, nx), dtype=np.float32)
    for k in range(nz):
        p = geom.to_lps(XX * (1 + zc[k] / vx), YY * (1 + zc[k] / vy), np.full(XX.shape, zc[k]))
        spr[k] = _sample_ct(spr_ct, ct_grid, p, SPR_AIR)
    # 沿 z 的路徑長（發散射線比 z 長一點：1／cos）
    sec = np.sqrt(1 + (XX / vx) ** 2 + (YY / vy) ** 2)[None, :, :]
    w = (np.cumsum(spr, axis=0) - 0.5 * spr) * dz * sec
    # 深度原點：模型的能量在等中心平面（空氣中）—— 網格上緣之前（z_in 以上）的空氣也算進去，扣掉等中心以上的那段空氣
    w = w + SPR_AIR * (z_in - 0.0)
    return FanGrid(float(xs[0] - dxy / 2), float(ys[0] - dxy / 2), dxy, z_in, dz, w.astype(np.float32))


# ── spot 與劑量影響矩陣 ─────────────────────────────────────────────────────────


@dataclass
class SpotLayer:
    nominal_mev: float
    xy: np.ndarray
    """(n, 2) 等中心平面上的 spot 位置（BLD mm）。"""
    rs_wet_mm: float = 0.0
    rs_iso_distance_mm: float = 0.0
    """range shifter 下游面到等中心的距離（上游為正）。"""
    rs_id: str = ""


def highland_theta(energy_mev: float, wet_mm: float, spr_pmma: float = SPR_PMMA) -> float:
    """穿過 WET 這麼厚的 PMMA 後的多重散射角（Highland／PDG，rad）；能量用板子裡的平均。"""
    if wet_mm <= 0:
        return 0.0
    thick = wet_mm / spr_pmma
    e_mid = max(energy_mev - 0.5 * wet_mm * _stopping_water(energy_mev), 5.0)
    pv = (e_mid**2 + 2 * e_mid * PROTON_MASS_MEV) / (e_mid + PROTON_MASS_MEV)
    t = thick / PMMA_X0_MM
    return 13.6 / pv * math.sqrt(t) * (1 + 0.038 * math.log(t))


def _stopping_water(e_mev: float) -> float:
    """水的阻擋本領（MeV/mm）近似：Bragg–Kleeman R ＝ αE^p 的導數倒數（α ＝ 0.0022 cm、p ＝ 1.77）。"""
    return 1.0 / (0.022 * 1.77 * e_mev**0.77)


def beam_dij(model: ProtonBeamModel, kernels: Kernels, geom: BeamGeometry, layers: list[SpotLayer], fan: FanGrid,
             points: np.ndarray, *, gy_scale: float, shift: np.ndarray | None = None, range_scale: float = 1.0,
             ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:  # fmt: skip
    """一個射束的劑量影響（Aᵀ 的 CSR：每個 spot 一列，依層與層裡 spot 的順序）：(indptr, 體素列, 值)。
    `gy_scale` ＝ 1.602e-7 × 分次 × RBE（每 MU 質子數照每一層的能量另乘）。`fan` 要用同一個 `shift` 建。
    `range_scale`：射程誤差（SPR × (1 ＋ r)）。"""
    import cupy as cp

    xyz = geom.to_beam(points, shift)
    X, Y = geom.fan(xyz)
    w0 = fan.sample(X, Y, xyz[:, 2]) * range_scale
    inside = np.isfinite(w0)
    vid = np.flatnonzero(inside).astype(np.int32)
    vx, vy = geom.virtual_sad_mm
    d_x = cp.asarray(xyz[vid, 0], dtype=cp.float32)
    d_y = cp.asarray(xyz[vid, 1], dtype=cp.float32)
    d_z = cp.asarray(xyz[vid, 2], dtype=cp.float32)
    d_X = cp.asarray(X[vid], dtype=cp.float32)
    d_Y = cp.asarray(Y[vid], dtype=cp.float32)
    d_w = cp.asarray(w0[vid], dtype=cp.float32)
    d_vid = cp.asarray(vid)
    counts_all: list[np.ndarray] = []
    rows_h: list[np.ndarray] = []
    vals_h: list[np.ndarray] = []
    for lay in layers:
        n_spots = int(lay.xy.shape[0])
        if n_spots == 0:
            continue
        k = kernels.at(lay.nominal_mev)
        ml = model.interpolate(lay.nominal_mev)
        scale = float(gy_scale * ml.protons_per_mu) * math.exp(-RS_LOSS_PER_MM * lay.rs_wet_mm)
        w = d_w + np.float32(lay.rs_wet_mm)
        near = cp.flatnonzero((w >= 0) & (w < k.w_end))
        if int(near.size) == 0:
            counts_all.append(np.zeros(n_spots, dtype=np.int64))
            continue
        x, y, z, Xf, Yf, ww = d_x[near], d_y[near], d_z[near], d_X[near], d_Y[near], w[near]
        idd, s_mcs = k.lookup(ww)
        s2x = ml.x.sigma_mm**2 + 2 * ml.x.cov_mm_rad * z + ml.x.sigma_theta_rad**2 * z * z
        s2y = ml.y.sigma_mm**2 + 2 * ml.y.cov_mm_rad * z + ml.y.sigma_theta_rad**2 * z * z
        if lay.rs_wet_mm > 0:
            th = highland_theta(ml.energy_mev, lay.rs_wet_mm)
            drift = cp.maximum(z + np.float32(lay.rs_iso_distance_mm + 0.5 * lay.rs_wet_mm / SPR_PMMA), 0.0)
            s2x = s2x + (th * drift) ** 2
            s2y = s2y + (th * drift) ** 2
        sx = cp.sqrt(cp.maximum(s2x + s_mcs * s_mcs, 0.01)).astype(cp.float32)
        sy = cp.sqrt(cp.maximum(s2y + s_mcs * s_mcs, 0.01)).astype(cp.float32)
        amp = (idd * np.float32(scale) / (2 * np.pi * sx * sy)).astype(cp.float32)
        # 格子：等中心平面上的投影座標（一格 ＝ 截斷半徑），spot 只看自己那格與周圍 8 格的體素
        mag = float(cp.min(1 + z / min(vx, vy)))
        cell = float(CUTOFF_SIGMA * float(cp.max(cp.maximum(sx, sy))) / max(mag, 0.5)) + 1e-3
        sxy = lay.xy.astype(np.float64)
        ox, oy = float(sxy[:, 0].min()) - 2 * cell, float(sxy[:, 1].min()) - 2 * cell
        ncx = int(math.ceil((float(sxy[:, 0].max()) + 2 * cell - ox) / cell)) + 1
        ncy = int(math.ceil((float(sxy[:, 1].max()) + 2 * cell - oy) / cell)) + 1
        cx = cp.floor((Xf - ox) / cell).astype(cp.int64)
        cy = cp.floor((Yf - oy) / cell).astype(cp.int64)
        ok = (cx >= 0) & (cx < ncx) & (cy >= 0) & (cy < ncy)
        key = cp.where(ok, cy * ncx + cx, -1)
        order = cp.argsort(key)
        keys = key[order]
        scx = np.floor((sxy[:, 0] - ox) / cell).astype(np.int64)
        scy = np.floor((sxy[:, 1] - oy) / cell).astype(np.int64)
        nb = np.array([(dy * ncx + dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1)], dtype=np.int64)
        skey = cp.asarray((scy * ncx + scx)[:, None] + nb[None, :])  # (n, 9)
        start = cp.searchsorted(keys, skey.ravel(), side="left")
        end = cp.searchsorted(keys, skey.ravel(), side="right")
        cnt = (end - start).astype(cp.int64)
        per_spot = cp.asnumpy(cnt.reshape(n_spots, 9).sum(axis=1))
        spot_x = cp.asarray(sxy[:, 0], dtype=cp.float32)
        spot_y = cp.asarray(sxy[:, 1], dtype=cp.float32)
        counts = np.zeros(n_spots, dtype=np.int64)
        a = 0
        while a < n_spots:  # 一次處理一批 spot（配對數不超過 PAIR_CHUNK）
            csum = np.cumsum(per_spot[a:])
            b = a + max(1, int(np.searchsorted(csum, PAIR_CHUNK, side="right")))
            b = min(b, n_spots)
            c_seg = cnt[a * 9 : b * 9]
            st_seg = start[a * 9 : b * 9]
            total = int(c_seg.sum())
            if total:
                ends = cp.cumsum(c_seg)
                pid = cp.arange(total, dtype=cp.int64)
                seg = cp.searchsorted(ends, pid, side="right")
                pos = st_seg[seg] + pid - (ends[seg] - c_seg[seg])
                vloc = order[pos]
                sp = (seg // 9).astype(cp.int32) + a
                zz = z[vloc]
                dx = x[vloc] - spot_x[sp] * (1 + zz / vx)
                dy = y[vloc] - spot_y[sp] * (1 + zz / vy)
                sxv, syv = sx[vloc], sy[vloc]
                q = (dx / sxv) ** 2 + (dy / syv) ** 2
                val = amp[vloc] * cp.exp(-0.5 * q)
                keep = (q < CUTOFF_SIGMA**2) & (val > 0)
                sp_k = sp[keep]
                counts[a:b] = cp.asnumpy(cp.bincount(sp_k - a, minlength=b - a))
                rows_h.append(cp.asnumpy(d_vid[near[vloc[keep]]]))
                vals_h.append(cp.asnumpy(val[keep].astype(cp.float32)))
                del pid, seg, pos, vloc, sp, zz, dx, dy, q, val, keep, sp_k
            a = b
        counts_all.append(counts)
        del x, y, z, Xf, Yf, ww, idd, s_mcs, sx, sy, amp, key, order, keys, start, end, cnt
    counts = np.concatenate(counts_all) if counts_all else np.zeros(0, np.int64)
    indptr = np.concatenate([[0], np.cumsum(counts)]).astype(np.int64)
    rows = np.concatenate(rows_h).astype(np.int32) if rows_h else np.zeros(0, np.int32)
    vals = np.concatenate(vals_h).astype(np.float32) if vals_h else np.zeros(0, np.float32)
    return indptr, rows, vals


def spr_volume(prep: Any, density: np.ndarray, material: np.ndarray) -> np.ndarray:
    """CT（已經是材質編號 ＋ 密度）→ SPR（跟 MC 同一個表，100 MeV）。"""
    from .patient import patient_media, spr_per_density

    per = spr_per_density(prep.tb, patient_media())
    return (per[np.clip(material.astype(np.int64), 0, len(per) - 1)] * density).astype(np.float32)


def gy_per_proton_scale(fractions: int, rbe: float) -> float:
    return GY_PER_MEV_MM3 * float(fractions) * (rbe if rbe > 0 else 1.0)
