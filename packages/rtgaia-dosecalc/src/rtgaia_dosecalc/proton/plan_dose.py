"""質子 PBS 計畫在病人 CT 上的劑量（獨立驗算）：RT Ion Plan 的每個 spot × 質子射束模型 → GPU Monte Carlo。

* **射束網格**：每個射束一個沿射束軸的網格（z 往下游、x／y 是 BLD 座標；跟電子的做法同一套取樣與換回劑量網格）。
  CT 照校正曲線換成 Schneider 段 ＋ 每個體素的密度（`patient.patient_phantom` 同一條轉換，含材料覆寫），網格外是空氣。
  網格從身體（或 range shifter）上游 10 mm 開始，到身體出口後 10 mm；側向涵蓋所有 spot ＋ 3σ ＋ 25 mm。
* **spot**：等中心平面上的 (X, Y)、虛擬射源距離 → 前表面上的中心與方向；光學與能量用射束模型移到
  前表面（`ProtonBeamModel.source_at`：空氣的能量損失也補回）。
  每個 spot 的質子數 ＝ meterset × 每 MU 質子數（NP 單位直接用）；
  GPU 一次跑一個射束，每個歷史照質子數抽 spot。
* **range shifter**：當成網格裡真的一片 PMMA（下游面離等中心 `IsocenterToRangeShifterDistance`，厚度 ＝ 跟輸運同一個
  Geant4 表的 CSDA 射程差換出來、WET 剛好是計畫寫的值；面不在體素邊界上的體素照蓋到的比例縮密度）—— 多重散射、
  能量歧離、核反應都照算；同一個射束裡有的層有、有的層沒有就分開跑。
* **劑量**：預設 dose-to-water × RBE 1.1（Gy(RBE)，臨床 TPS 的報告方式）；可以選 dose-to-medium、物理劑量。
  **LETd**：EPTN 2024 的定義（水中、單位密度、一次 ＋ 二次質子、不限制），每個射束的 LETd 以劑量加權合成。
* 已知限制：只有 PBS（沒有擋塊、補償器、射程調制器）；射束模型是單一高斯光學（低能 spot 在水中寬約 2 %）；
  床板與固定裝置要先放進 CT（結構的材料覆寫）。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np

from ..ct_calibration import IMPLANT_KEYS, IMPLANT_MATERIALS, convert, with_material_override
from ..delivery import bld_to_lps
from ..electron_plan import BeamGrid, _sample, to_dose_grid
from ..package import CalcInput, CalcResult
from ..physval.model import PencilBeam, Phantom, Physics
from .beam_model import ProtonBeamModel
from .ion_plan import IonBeam, IonDelivery
from .machine import machine_for
from .patient import IMPLANT_BASE, bethe_spr_per_density, patient_media, slab_thickness_mm

ENGINE = "proton"
ENGINE_VERSION = 1
RBE = 1.1
DEFAULT_HISTORIES = 4_000_000
"""整個計畫的歷史數（依各射束的質子數分）。"""
MIN_HISTORIES_PER_BEAM = 200_000
BATCHES = 10
VOXEL_MM = 2.0
BODY_DENSITY = 0.02
"""比這個密度高的算「東西」（身體、床板）：決定網格的深度。CT 的空氣約 0.0012。"""
AIR_DENSITY = 0.0012
AIR_DENSITY_LIMIT = 0.01
"""劑量網格上密度比這低的體素不報劑量（空氣）。"""
DEFAULT_RS_DISTANCE_MM = 300.0
"""計畫沒寫 range shifter 的位置時：下游面在等中心上游這麼遠。"""
LATERAL_MARGIN_MM = 25.0
MAX_VOXELS = 40_000_000
MeV_J = 1.602176634e-13


class ProtonPlanError(ValueError):
    pass


def ion_delivery(inp: CalcInput) -> IonDelivery:
    raw = inp.options.get("ion_delivery")
    if not raw:
        raise ProtonPlanError("計算封包沒有質子計畫")
    return IonDelivery.from_wire(raw)


@dataclass
class SpotGroup:
    """同一個 range shifter 設定的 spot：(n, 12) 的參數、質子數。"""

    rs: dict[str, Any] | None
    params: np.ndarray
    protons: np.ndarray
    slab: tuple[float, float] | None = None
    """range shifter 的 (上游面 z, 下游面 z)（`beam_setups` 填；沒有就在 `phantom_for` 用估算的厚度）。"""


def _rs_thickness(rs: dict[str, Any], tb: Any = None, energy_mev: float | None = None) -> float:
    """range shifter 的實體厚度（PMMA）：計畫寫的 WET，不然照機器設定檔。有質子表（`tb`）就用跟輸運同一個表的
    CSDA 射程差（`patient.slab_thickness_mm`，在 `energy_mev`）—— MC 裡這片板子的 WET 就是標的那個值；沒有表才用
    Bethe 公式估（差約 0.2 %）。"""
    wet = rs.get("wet_mm")
    if wet is None:
        machine, _named = machine_for([])
        known = machine.range_shifter(str(rs.get("id") or ""))
        if known is None:
            raise ProtonPlanError(f"range shifter {rs.get('id') or '?'} 計畫沒寫水等效厚度，機器設定檔裡也沒有")
        wet = known.wet_mm
    pmma = IMPLANT_MATERIALS["pmma"]
    if tb is not None and energy_mev and "implant_pmma" in tb.media:
        return slab_thickness_mm(tb, "implant_pmma", float(pmma["density"]), float(wet), float(energy_mev))
    return float(wet) / (bethe_spr_per_density(pmma["composition"], pmma["mean_ev"]) * float(pmma["density"]))


def _rs_key(rs: dict[str, Any] | None) -> tuple[Any, ...]:
    if rs is None:
        return ()
    return (str(rs.get("id") or ""), rs.get("wet_mm"), rs.get("isocenter_distance_mm"))


def rs_slabs(beam: IonBeam, model: ProtonBeamModel, tb: Any = None) -> dict[tuple[Any, ...], tuple[float, float]]:
    """每個 range shifter 設定 → 板子的 (上游面 z, 下游面 z)（相對等中心、往下游為正）。厚度在用它的層的平均能量
    （依質子數加權）換算。"""
    acc: dict[tuple[Any, ...], tuple[dict[str, Any], float, float]] = {}
    for lay in beam.layers:
        if not lay.range_shifter:
            continue
        lm = model.interpolate(lay.nominal_mev)
        n = sum(m for m in lay.meterset if m > 0) * (1.0 if beam.unit.upper() == "NP" else lm.protons_per_mu)
        key = _rs_key(lay.range_shifter)
        rs, we, w = acc.get(key, (lay.range_shifter, 0.0, 0.0))
        acc[key] = (rs, we + n * lm.energy_mev, w + n)
    out = {}
    for key, (rs, we, w) in acc.items():
        energy = we / w if w > 0 else None
        down = -float(rs.get("isocenter_distance_mm") or DEFAULT_RS_DISTANCE_MM)
        out[key] = (down - _rs_thickness(rs, tb, energy), down)
    return out


def beam_extent(beam: IonBeam, model: ProtonBeamModel) -> tuple[float, float, float]:
    """(|X| 最大、|Y| 最大、σ 最大)：等中心平面上所有 spot 的範圍與最寬的 spot。"""
    xs = [abs(p[0]) for lay in beam.layers for p in lay.positions_mm]
    ys = [abs(p[1]) for lay in beam.layers for p in lay.positions_mm]
    sig = max(max(model.interpolate(lay.nominal_mev).x.sigma_mm, model.interpolate(lay.nominal_mev).y.sigma_mm)
              for lay in beam.layers)  # fmt: skip
    return max(xs), max(ys), sig


def beam_grid(beam: IonBeam, model: ProtonBeamModel, rho_ct: np.ndarray, mat_ct: np.ndarray, ct_grid: Any,
              voxel_mm: float = VOXEL_MM, tb: Any = None) -> tuple[BeamGrid, list[tuple[float, float]]]:  # fmt: skip
    """射束網格（`BeamGrid` 的 `sad_mm` ＝ 0、`top_mm` ＝ 前表面在等中心下游的距離，負的是上游）與 range shifter 的
    範圍 [(上游面 z, 下游面 z), ...]（相對等中心、往下游為正；`tb`：質子表，見 `_rs_thickness`）。"""
    rot = bld_to_lps(beam.gantry_deg, beam.collimator_deg, beam.couch_deg, beam.patient_position)
    iso = np.asarray(beam.isocenter_lps, dtype=np.float64)
    hx, hy, sig = beam_extent(beam, model)
    probe = BeamGrid(np.empty(0), np.empty(0), (0, 0, 0), (0, 0, 0), 0.0, rot, iso, 0.0, (0, 0), None)
    xs = np.linspace(-hx, hx, 15)
    ys = np.linspace(-hy, hy, 15)
    xx, yy = np.meshgrid(xs, ys, indexing="xy")
    zs = np.arange(-800.0, 800.0, 2.5)
    vx, vy = beam.virtual_sad_mm
    p = probe.to_lps(xx.ravel()[None, :] * (1 + zs[:, None] / vx), yy.ravel()[None, :] * (1 + zs[:, None] / vy),
                     zs[:, None])  # fmt: skip
    body = _sample(rho_ct, ct_grid, p, 1, 0.0) > BODY_DENSITY
    hit = np.flatnonzero(body.any(axis=1))
    if not len(hit):
        raise ProtonPlanError(f"{beam.name}：射束沒有打到病人（spot 範圍裡沒有 CT 的身體）")
    z_in, z_out = float(zs[hit[0]]), float(zs[hit[-1]])
    shifters = list(rs_slabs(beam, model, tb).values())
    top = min([z_in - 10.0, *[a - 2.0 for a, _b in shifters]])
    if shifters and max(b for _a, b in shifters) > z_in:
        raise ProtonPlanError(f"{beam.name}：range shifter 跟病人重疊（下游面比身體表面還靠近等中心）")
    end = z_out + 10.0
    grow = max(1.0 + abs(top) / min(vx, vy), 1.0 + abs(end) / min(vx, vy))
    half_x = math.ceil((hx * grow + 3 * sig + LATERAL_MARGIN_MM) / voxel_mm) * voxel_mm
    half_y = math.ceil((hy * grow + 3 * sig + LATERAL_MARGIN_MM) / voxel_mm) * voxel_mm
    nx, ny = int(round(2 * half_x / voxel_mm)), int(round(2 * half_y / voxel_mm))
    nz = int(math.ceil((end - top) / voxel_mm))
    if nx * ny * nz > MAX_VOXELS:
        raise ProtonPlanError(f"{beam.name}：射束的計算網格太大（{nx * ny * nz:,} 個體素）")
    u = (np.arange(nx) + 0.5) * voxel_mm - half_x
    v = (np.arange(ny) + 0.5) * voxel_mm - half_y
    uu, vv = np.meshgrid(u, v, indexing="xy")
    mat = np.zeros((nz, ny, nx), dtype=np.uint8)
    rho = np.zeros((nz, ny, nx), dtype=np.float32)
    for k in range(nz):
        q = probe.to_lps(uu, vv, np.full(uu.shape, top + (k + 0.5) * voxel_mm))
        rho[k] = _sample(rho_ct, ct_grid, q, 1, AIR_DENSITY)
        mat[k] = np.rint(_sample(mat_ct.astype(np.float32), ct_grid, q, 0, 0.0)).astype(np.uint8)
    rho = np.maximum(rho, AIR_DENSITY)
    bg = BeamGrid(mat, rho, (voxel_mm, voxel_mm, voxel_mm), (-half_x, -half_y, 0.0), top, rot, iso, 0.0,
                  (half_x, half_y), None)  # fmt: skip
    return bg, shifters


def spot_groups(beam: IonBeam, model: ProtonBeamModel, top_mm: float, fractions: int) -> list[SpotGroup]:
    """每個 spot 在前表面（距等中心 `top_mm`）的參數與「整個療程」的質子數，依 range shifter 分組。"""
    vx, vy = beam.virtual_sad_mm
    groups: dict[tuple[Any, ...], tuple[dict[str, Any] | None, list[list[float]], list[float]]] = {}
    for lay in beam.layers:
        lm = model.interpolate(lay.nominal_mev)
        src = model.source_at(lay.nominal_mev, top_mm)
        per = 1.0 if beam.unit.upper() == "NP" else lm.protons_per_mu
        g = groups.setdefault(_rs_key(lay.range_shifter), (lay.range_shifter, [], []))
        for (x, y), m in zip(lay.positions_mm, lay.meterset, strict=True):
            if m <= 0:
                continue
            g[1].append([x * (1 + top_mm / vx), y * (1 + top_mm / vy), math.atan(x / vx), math.atan(y / vy),
                         src.energy_mev, src.sigma_e_mev, src.sigma_x_mm, src.sigma_y_mm, src.sigma_tx_rad,
                         src.sigma_ty_rad, src.cov_x_mm_rad, src.cov_y_mm_rad])  # fmt: skip
            g[2].append(m * per * fractions)
    return [SpotGroup(rs, np.asarray(p, dtype=np.float32), np.asarray(w, dtype=np.float64))
            for rs, p, w in groups.values() if p]  # fmt: skip


def phantom_for(bg: BeamGrid, shifters: list[tuple[float, float]], rs: dict[str, Any] | None,
                media: list[Any], slab: tuple[float, float] | None = None) -> Phantom:  # fmt: skip
    """射束網格 → 假體（這一組 spot 的 range shifter 放進去，其他的拿掉）。板子的面不在體素邊界上時，邊上的體素是
    PMMA、密度照蓋到的比例縮小 —— 質量厚度（也就是 WET）跟板子一樣，不會被網格量化掉（2 mm 的網格上可差到 2 mm）。"""
    mat, rho = bg.mat, bg.rho
    if rs is not None:
        mat, rho = mat.copy(), rho.copy()
        if slab is None:
            down = -float(rs.get("isocenter_distance_mm") or DEFAULT_RS_DISTANCE_MM)
            slab = (down - _rs_thickness(rs), down)
        up, down = slab
        dz = bg.spacing[2]
        lo = bg.top_mm + np.arange(mat.shape[0]) * dz
        frac = np.clip((np.minimum(lo + dz, down) - np.maximum(lo, up)) / dz, 0.0, 1.0)
        sel = frac > 1e-6
        pmma = IMPLANT_BASE + IMPLANT_KEYS.index("pmma")
        mat[sel] = pmma
        rho[sel] = (float(IMPLANT_MATERIALS["pmma"]["density"]) * frac[sel]).astype(np.float32)[:, None, None]
    sx, sy, sz = bg.spacing
    return Phantom(mat.shape, (sz, sy, sx), media, mat.astype(np.uint16), rho=rho)  # type: ignore[arg-type]


@dataclass
class BeamSetup:
    """一個射束在某個擺位下的網格與 spot（同一個擺位的射程情境共用）。"""

    beam: IonBeam
    grid: BeamGrid
    shifters: list[tuple[float, float]]
    groups: list[SpotGroup]


def beam_setups(plan: IonDelivery, model: ProtonBeamModel, rho_ct: np.ndarray, mat_ct: np.ndarray, ct_grid: Any,
                voxel_mm: float = VOXEL_MM, setup_mm: tuple[float, float, float] = (0.0, 0.0, 0.0),
                tb: Any = None) -> list[BeamSetup]:  # fmt: skip
    """有 meterset 的射束的網格與 spot；`setup_mm`：等中心在 LPS 裡移（擺位誤差的情境，病人等於往反方向移）；
    `tb`：質子表（range shifter 的厚度，見 `_rs_thickness`）。"""
    out = []
    for beam in plan.beams:
        if beam.total_meterset <= 0:
            continue
        if any(setup_mm):
            iso = tuple(float(c + s) for c, s in zip(beam.isocenter_lps, setup_mm, strict=True))
            beam = replace(beam, isocenter_lps=iso)  # type: ignore[arg-type]
        bg, shifters = beam_grid(beam, model, rho_ct, mat_ct, ct_grid, voxel_mm, tb)
        groups = spot_groups(beam, model, bg.top_mm, plan.fractions)
        slabs = rs_slabs(beam, model, tb)
        for g in groups:
            g.slab = slabs.get(_rs_key(g.rs))
        out.append(BeamSetup(beam, bg, shifters, groups))
    return out


def scaled_density(bg: BeamGrid, scale: float) -> BeamGrid:
    """射程情境：CT 換出來的體素（Schneider 段）的密度 × `scale`；材料覆寫（植入物、床板）不變，range shifter 在
    `phantom_for` 才放進去、也不變。"""
    if scale == 1.0:
        return bg
    rho = np.where(bg.mat < IMPLANT_BASE, bg.rho * np.float32(scale), bg.rho)
    return replace(bg, rho=np.maximum(rho, AIR_DENSITY).astype(np.float32))


def group_histories(setups: list[BeamSetup], histories: int) -> list[list[int]]:
    """整個計畫 `histories` 個歷史怎麼分給每個射束、每組 spot（依質子數；各有下限）。"""
    total = sum(s.beam.total_meterset for s in setups) or 1.0
    out = []
    for st in setups:
        n_beam = max(MIN_HISTORIES_PER_BEAM, int(round(histories * st.beam.total_meterset / total)))
        protons = sum(float(g.protons.sum()) for g in st.groups)
        out.append([max(MIN_HISTORIES_PER_BEAM // 4, int(round(n_beam * float(g.protons.sum()) / protons)))
                    for g in st.groups])  # fmt: skip
    return out


class Resampler:
    """射束網格 → 劑量網格的三線性內插（跟 `to_dose_grid` 同一個，`valid` 外的體素不參與）存成每個劑量體素 8 個
    （射束網格的索引, 權重）：同一個射束的很多個陣列（每一批的劑量）照同一組權重換過去，不用每次重算座標。"""

    def __init__(self, valid: np.ndarray, bg: BeamGrid, grid: Any) -> None:
        ni, nj, nk = grid.size
        self.shape = (nk, nj, ni)
        inv = bg.rotation.T
        sx, sy, sz = bg.spacing
        dims = np.asarray(valid.shape)
        flat_valid = valid.ravel()
        jj, ii = np.meshgrid(np.arange(nj), np.arange(ni), indexing="ij")
        rows, idxs, ws = [], [], []
        for k in range(nk):
            ijk = np.stack([ii, jj, np.full(ii.shape, k)], axis=-1).reshape(-1, 3).astype(np.float64)
            pts = grid.index_to_world(ijk)
            q = (pts - bg.iso) @ inv.T
            f = np.stack([(bg.sad_mm - q[:, 2] - bg.top_mm) / sz - 0.5, (q[:, 1] - bg.corner[1]) / sy - 0.5,
                          (q[:, 0] - bg.corner[0]) / sx - 0.5], axis=1)  # fmt: skip
            near = np.all((f > -1.0) & (f < dims), axis=1)
            if not near.any():
                continue
            f = f[near]
            base = np.floor(f).astype(np.int64)
            t = f - base
            idx = np.zeros((len(f), 8), dtype=np.int64)
            w = np.zeros((len(f), 8))
            for corner in range(8):
                off = np.array([(corner >> 2) & 1, (corner >> 1) & 1, corner & 1])
                c = base + off
                inside = np.all((c >= 0) & (c < dims), axis=1)
                c = np.clip(c, 0, dims - 1)
                flat = (c[:, 0] * dims[1] + c[:, 1]) * dims[2] + c[:, 2]
                idx[:, corner] = flat
                w[:, corner] = np.where(inside & flat_valid[flat], np.prod(np.where(off == 1, t, 1.0 - t), axis=1), 0.0)
            den = w.sum(axis=1)
            ok = den > 1e-3
            rows.append(k * nj * ni + np.flatnonzero(near)[ok])
            idxs.append(idx[ok])
            ws.append((w[ok] / den[ok, None]).astype(np.float32))
        self.rows = np.concatenate(rows) if rows else np.zeros(0, np.int64)
        self.idx = np.concatenate(idxs) if idxs else np.zeros((0, 8), np.int64)
        self.w = np.concatenate(ws) if ws else np.zeros((0, 8), np.float32)

    def __call__(self, values: np.ndarray) -> np.ndarray:
        out = np.zeros(int(np.prod(self.shape)))
        out[self.rows] = (values.ravel()[self.idx] * self.w).sum(axis=1)
        return out.reshape(self.shape)


def batch_variance(batches: np.ndarray) -> np.ndarray:
    """每一批的劑量（(批數, ...)，同樣的歷史數）→ 平均的變異數（樣本變異數 ÷ 批數）。"""
    n = batches.shape[0]
    if n < 2:
        return np.zeros(batches.shape[1:])
    return np.var(batches, axis=0, ddof=1) / n


@dataclass
class PlanDose:
    """一次整個計畫的劑量（劑量網格；還沒標空氣）。"""

    per_beam: dict[int, np.ndarray]
    var: np.ndarray
    """劑量網格上的變異數（每一批換到劑量網格上再算：內插與相鄰體素的相關都算進去）。"""
    batches: np.ndarray
    """(批數, nk, nj, ni) 每一批的整個計畫劑量（同一個種子的情境逐批相減就是 correlated sampling 的差）。"""
    let_num: np.ndarray
    let_den: np.ndarray
    beam_info: list[dict[str, Any]]
    seconds: float

    def total(self) -> np.ndarray:
        return np.sum(list(self.per_beam.values()), axis=0)


def plan_dose(setups: list[BeamSetup], plan: IonDelivery, prep: Any, media: list[Any], out_grid: Any, histories: int,
              seed: int, *, to_water: bool = True, rbe: float = RBE, density_scale: float = 1.0,
              progress: Any = None) -> PlanDose:  # fmt: skip
    """每個射束一次 GPU（range shifter 設定不同的分開跑），換回劑量網格。`progress(比例 0–1, 射束名稱)`。
    亂數種子只看 `seed`、射束編號與組別：同一個 `seed` 的情境用同一串亂數（correlated sampling）。"""
    from . import gpu

    ni, nj, nk = out_grid.size
    total = sum(s.beam.total_meterset for s in setups) or 1.0
    split = group_histories(setups, histories)
    per_beam: dict[int, np.ndarray] = {}
    batch_out = np.zeros((BATCHES, nk, nj, ni))
    let_num = np.zeros((nk, nj, ni))
    let_den = np.zeros((nk, nj, ni))
    beam_info: list[dict[str, Any]] = []
    seconds = 0.0
    done = 0.0
    physics = Physics("full", neutrons="kill")
    for st, counts in zip(setups, split, strict=True):
        beam, groups, shifters = st.beam, st.groups, st.shifters
        bg = scaled_density(st.grid, density_scale)
        share = beam.total_meterset / total
        protons = sum(float(g.protons.sum()) for g in groups)
        n_beam = max(MIN_HISTORIES_PER_BEAM, int(round(histories * share)))
        dose_b = np.zeros(bg.mat.shape)
        let_b = np.zeros(bg.mat.shape)
        valid = bg.rho >= AIR_DENSITY_LIMIT
        for a, b in shifters:
            z = bg.top_mm + (np.arange(bg.mat.shape[0]) + 0.5) * bg.spacing[2]
            valid[(z > a - bg.spacing[2]) & (z < b + bg.spacing[2])] = False
        resample = Resampler(valid, bg, out_grid)
        for gi, g in enumerate(groups):
            ph = phantom_for(bg, shifters, g.rs, media, g.slab)
            n = counts[gi]
            if progress is not None:
                progress(done + share * gi / len(groups), beam.name)
            scale = float(g.protons.sum()) * (rbe if rbe > 0 else 1.0)
            mass_kg = ph.density() * ph.voxel_volume_cm3 / 1000.0
            gy_per_mev = np.where(mass_kg > 0, MeV_J / np.where(mass_kg > 0, mass_kg, 1.0), 0.0) * scale

            def on_batch(b: int, edep: np.ndarray, dw: np.ndarray, per: int, gy_per_mev: Any = gy_per_mev,
                         resample: Resampler = resample) -> None:  # fmt: skip
                batch_out[b] += resample((dw if to_water else edep).reshape(gy_per_mev.shape) * gy_per_mev / per)

            r = gpu.simulate(prep, ph, PencilBeam("proton"), physics, n, seed * 1000 + 7 * beam.number + gi,
                             batches=BATCHES, spots=g.params, spot_weights=g.protons, let_in_water=True,
                             on_batch=on_batch)  # fmt: skip
            seconds += r.seconds
            d = (r.dose_to_water_gy(ph) if to_water else r.dose_gy(ph)) * scale
            dose_b += d
            let_b += np.nan_to_num(r.letd) * d
        d_out, l_out = to_dose_grid([dose_b, let_b], valid, bg, out_grid)
        per_beam[beam.number] = d_out.astype(np.float32)
        let_num += l_out
        let_den += d_out
        beam_info.append({"number": beam.number, "name": beam.name, "protons": protons, "histories": n_beam,
                          "spots": beam.spot_count, "layers": len(beam.layers),
                          "grid": [int(s) for s in bg.mat.shape[::-1]], "front_mm": round(bg.top_mm, 1),
                          "range_shifters": [round(b - a, 2) for a, b in shifters]})  # fmt: skip
        done += share
    return PlanDose(per_beam, batch_variance(batch_out), batch_out.astype(np.float32), let_num, let_den, beam_info,
                    seconds)


def run(inp: CalcInput, workdir: Any, progress: Any) -> CalcResult:
    from .. import robustness as rb
    from ..engines import topas
    from . import gpu

    t0 = time.time()
    data_dir = Path(workdir).parent.parent
    plan = ion_delivery(inp)
    model = ProtonBeamModel.from_json(__import__("json").dumps(inp.beam_model["params"]))
    histories = int(inp.options.get("histories") or DEFAULT_HISTORIES)
    seed = int(inp.options.get("seed") or 1)
    voxel = float(inp.options.get("calc_spacing_mm") or VOXEL_MM)
    to_water = str(inp.options.get("dose_quantity") or "to water") == "to water"
    rbe = float(inp.options.get("rbe", RBE))
    spec = inp.options.get("robustness") or None
    scen = rb.scenarios(spec) if spec else []
    m = rb.histories_for(spec, histories) if spec else histories
    need_s0 = bool(spec) and m < histories
    units = 1.0 + (len(scen) - 1 + (1 if need_s0 else 0)) * m / histories if spec else 1.0
    progress("preparing", 0.0, "proton physics tables")
    media = patient_media()
    prep = gpu.prepare(media, data_dir / "proton")
    conv = with_material_override(convert(inp.calibration, inp.ct_hu), inp.material_override, inp.override_density,
                                  IMPLANT_BASE)  # fmt: skip
    rho_ct, mat_ct = conv.density.astype(np.float32), conv.material.astype(np.uint8)
    out_grid = inp.dose_grid
    ni, nj, nk = out_grid.size

    def stage(start: float, weight: float, text: str) -> Any:
        def p(frac: float, beam: str) -> None:
            progress("calculating", 5.0 + 90.0 * (start + weight * frac) / units, f"{text}: {beam}" if text else beam)

        return p

    progress("preparing", 5.0, "beam grids")
    setups = beam_setups(plan, model, rho_ct, mat_ct, inp.ct_grid, voxel, tb=prep.tb)
    if need_s0 and group_histories(setups, m) == group_histories(setups, histories):
        # 每個射束的下限讓兩者一樣：情境就用標稱的統計量（S₀ 會跟標稱一模一樣，不必算）
        m, need_s0 = histories, False
        units = 1.0 + (len(scen) - 1)
    nom = plan_dose(setups, plan, prep, media, out_grid, histories, seed, to_water=to_water, rbe=rbe,
                    progress=stage(0.0, 1.0, "nominal" if spec else ""))  # fmt: skip
    per_beam = {b.number: nom.per_beam.get(b.number, np.zeros((nk, nj, ni), dtype=np.float32)) for b in plan.beams}
    _c, rho_o, mat_o, _info = topas.patient_on_grid(inp)
    air = rho_o < AIR_DENSITY_LIMIT
    numbers = list(per_beam)
    dose = np.where(air, np.nan, np.sum([per_beam[n] for n in numbers], axis=0))
    sigma = np.where(air, np.nan, np.sqrt(nom.var))
    with np.errstate(invalid="ignore", divide="ignore"):
        unc = np.where(dose > 0, sigma / dose, np.nan)
        letd = np.where((nom.let_den > 0) & ~air, nom.let_num / np.where(nom.let_den > 0, nom.let_den, 1.0), np.nan)
    unc = np.where(np.isnan(dose), np.nan, unc).astype(np.float32)
    seconds = nom.seconds
    robust = None
    if spec:
        robust, extra = _scenarios(spec, scen, m, need_s0, dose, sigma, air, histories, workdir, stage, setups, plan,
                                   model, rho_ct, mat_ct, inp, voxel, prep, media, out_grid, seed, to_water, rbe,
                                   t0, nom)  # fmt: skip
        seconds += extra
    machine, named = machine_for(plan.machine_names)
    return CalcResult(
        dose_gy=np.asarray(dose, dtype=np.float32),
        uncertainty=unc,
        per_beam_gy={n: np.where(air, np.nan, per_beam[n]).astype(np.float32) for n in numbers},
        letd_kev_um=letd.astype(np.float32),
        info={
            "engine": ENGINE,
            "engine_version": ENGINE_VERSION,
            "seconds": round(time.time() - t0, 1),
            "seconds_transport": round(seconds, 1),
            "histories": int(sum(b["histories"] for b in nom.beam_info)),
            "dose_quantity": "to water" if to_water else "to medium",
            "rbe": rbe if rbe > 0 else 1.0,
            "dose_type": "EFFECTIVE" if rbe > 1.0 else "PHYSICAL",
            "letd": {"definition": "dose-averaged LET of primary and secondary protons, unrestricted, in water at unit"
                                   " density (EPTN 2024)", "units": "keV/um"},
            "beam_details": nom.beam_info,  # `beams` 是寫檔時的射束編號清單
            "beam_model": {"model_id": model.id, "name": model.name, "demo": model.source.get("kind") != "measured"},
            "machine": {"machine_id": machine.machine_id, "matched": named, "demo": machine.demo},
            "calc_spacing_mm": voxel,
            "notes": [],
            **({"robustness": robust} if robust else {}),
        },
    )


def _scenarios(spec: dict[str, Any], scen: list[Any], m: int, need_s0: bool, dose: np.ndarray, sigma: np.ndarray,
               air: np.ndarray, histories: int, workdir: Any, stage: Any, setups: list[BeamSetup], plan: IonDelivery,
               model: ProtonBeamModel, rho_ct: np.ndarray, mat_ct: np.ndarray, inp: CalcInput, voxel: float, prep: Any,
               media: list[Any], out_grid: Any, seed: int, to_water: bool, rbe: float, t0: float,
               nom: PlanDose) -> tuple[dict[str, Any], float]:  # fmt: skip
    """穩健性的情境（`robustness`）：同一個擺位的網格只建一次，射程情境縮放密度；物理表、GPU 上的表都重用。
    雜訊：情境跟 S_ref（S₀，或歷史數一樣時的標稱）同一個種子、同樣的批 → 逐批相減算差值的變異數；correlated
    sampling 實際省了多少（跟兩份各自獨立的差比）每個情境都量。情境劑量用哪一個估計照量到的雜訊挑：
    D_標稱 ＋ (S_k − S₀)（`correlated`，差值的雜訊 σ_Δ ＝ 逐批的）或 S_k 本身（`direct`，σ_Δ ≈ √(σ_k² ＋ σ_標稱²)）——
    相關性不夠（同一個種子在射程或擺位改了之後，歷史很快就走散）時 S_k − S₀ 的雜訊反而比 S_k 對標稱還大。
    回 (結果摘要, 輸送的秒數)。"""
    from .. import robustness as rb

    t_scen = time.time()
    w = m / histories
    pos = 1.0
    seconds = 0.0
    writer = rb.Writer(workdir, dose, spec, histories=m, nominal_histories=histories, correlated=need_s0,
                       nominal_uncertainty=rb.high_dose_uncertainty(dose, sigma),
                       nominal_sigma=np.where(air, np.nan, sigma))  # fmt: skip
    s0 = None
    ref = nom
    if need_s0:
        r0 = plan_dose(setups, plan, prep, media, out_grid, m, seed, to_water=to_water, rbe=rbe,
                       progress=stage(pos, w, "S0"))  # fmt: skip
        s0 = np.where(air, np.nan, r0.total())
        seconds += r0.seconds
        pos += w
        ref = r0
    hi = rb.high_dose_region(dose)
    groups: dict[tuple[float, float, float], list[Any]] = {}
    for sc in scen[1:]:
        groups.setdefault(sc.setup_mm, []).append(sc)
    for setup, group in groups.items():
        st = setups if not any(setup) else beam_setups(plan, model, rho_ct, mat_ct, inp.ct_grid, voxel, setup,
                                                            prep.tb)
        for sc in group:
            r = plan_dose(st, plan, prep, media, out_grid, m, seed, to_water=to_water, rbe=rbe,
                          density_scale=1.0 + sc.range_pct / 100.0, progress=stage(pos, w, sc.label))  # fmt: skip
            pos += w
            seconds += r.seconds
            d = np.where(air, np.nan, r.total())
            var_paired = batch_variance(r.batches.astype(np.float64) - ref.batches)
            indep = r.var + ref.var
            gain = (float(np.median(np.sqrt(var_paired[hi] / np.maximum(indep[hi], 1e-30)))) if hi.any() else None)
            # 兩種估計相對標稱的雜訊：D_標稱 ＋ (S_k − S₀) → σ_Δ² ＝ 逐批差的變異數；S_k 本身 → σ_k² ＋ σ_標稱²
            # （S_k 跟標稱前段的歷史共用亂數，這樣算偏保守）。歷史數一樣時兩者是同一個（S_k，σ_Δ 照逐批的）
            var_direct = r.var + nom.var
            use_corr = not need_s0 or (hi.any() and float(np.median(var_paired[hi])) < float(np.median(
                var_direct[hi])))  # fmt: skip
            if need_s0 and use_corr:
                c, var_c, var_delta, how = rb.corrected(dose, s0, d), sigma**2 + var_paired, var_paired, "correlated"
            elif need_s0:
                c, var_c, var_delta, how = rb.corrected(dose, None, d), r.var, var_direct, "direct"
            else:
                c, var_c, var_delta, how = rb.corrected(dose, None, d), r.var, var_paired, "direct"
            writer.add(sc, c, histories=int(sum(b["histories"] for b in r.beam_info)),
                       uncertainty=rb.high_dose_uncertainty(c, np.where(air, np.nan, np.sqrt(var_c))),
                       raw_uncertainty=rb.high_dose_uncertainty(d, np.where(air, np.nan, np.sqrt(r.var))),
                       sigma_difference=np.where(air, np.nan, np.sqrt(var_delta)), gain=gain, estimator=how,
                       seconds=r.seconds)  # fmt: skip
    progress_note = f"{len(scen)} scenarios in {time.time() - t_scen:.0f} s"
    return writer.finish(time.time() - t_scen, [progress_note]), seconds
