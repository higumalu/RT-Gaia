"""呼叫 `proton.cu`：把體素假體、質子表、核事件庫、電子／光子表交給 GPU，回驗證機制的 `SimResult`。

kernel 跟 `gpumc/transport.cu` 編成同一個 NVRTC 模組（δ 電子與核反應的 γ／電子用那裡的輸運）。電子／光子表用
`gpumc.tables`（同一個 Geant4），材質接在它的 Schneider 25 段 ＋ 水後面。
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ..gpumc import tables as em_tables
from ..gpumc import transport as em_transport
from ..physval.model import BUDGET_FIELDS, CATEGORIES, ExitBins, PencilBeam, Phantom, Physics, SimResult
from . import tables as ptables

KERNEL = Path(__file__).with_name("proton.cu")
ENGINE = "gpu-proton"
ENGINE_VERSION = 2
"""物理或數值做法改了就加一。"""
ESCALE = float(2**24)
LSCALE = float(2**20)
THREADS = 128
FRAC_E = 0.02
"""每一步最多損失動能的這個比例。"""
SMAX_MM = 1.0
"""最長步長（mm）：random hinge 的側向誤差跟步長成正比。"""
PCUT, ECUT = 0.01, 0.05
"""光子、電子在電子／光子輸運的截止（MeV；同 `gpumc`）。"""
PARTICLE_INDEX = {p: i for i, p in enumerate(ptables.PARTICLES)}
NUCLEAR_MODE = {"em": 0, "elastic": 1, "full": 2}
WATER = ptables.Medium("water", 1.0, nist="G4_WATER")


@dataclass(frozen=True)
class Knobs:
    """變異測試用：故意把物理改錯（驗證機制一定要抓得到）。正常全部是 1。"""

    sp: float = 1.0
    msc: float = 1.0
    straggle: float = 1.0
    inel: float = 1.0
    el: float = 1.0
    g4fluct: int = 0
    """1：能量損失漲落改用 Geant4 opt4 的高斯區公式（只用來證明跟參考引擎的差異來自那裡）。"""


@dataclass
class Prepared:
    tb: ptables.ProtonTables
    et: Any
    em_offset: int
    water_index: int
    arrays: dict[str, Any] = field(default_factory=dict)


_MODULE: Any = None


def _module() -> Any:
    global _MODULE
    if _MODULE is None:
        import cupy as cp

        code = em_transport.KERNEL.read_text(encoding="utf-8") + "\n" + KERNEL.read_text(encoding="utf-8")
        _MODULE = cp.RawModule(code=code, options=("-std=c++17",), backend="nvrtc")
    return _MODULE


def _em_composition(name: str, rho: float, comp: list[tuple[int, float, float, float]]) -> em_tables.Material:
    """電子／光子表的材質：光子表不認得的微量元素（< 1%，例如骨與肺的 Fe、Zn）去掉後重新歸一。"""
    sym = {z: s for s, (z, _) in em_tables.ATOMIC.items()}
    known = {sym[z]: frac for z, _, _, frac in comp if z in sym}
    dropped = sum(frac for z, _, _, frac in comp if z not in sym)
    if dropped > 0.01:
        raise ValueError(f"{dropped:.1%} of medium {name} is elements the photon tables do not know")
    tot = sum(known.values())
    return (f"p_{name}", rho, {k: v / tot for k, v in known.items()})


def prepare(media: list[ptables.Medium], cache_dir: Path, *, model: str = "BIC",
            events: tuple[int, int] = (ptables.EVENTS_INELASTIC, ptables.EVENTS_ELASTIC)) -> Prepared:  # fmt: skip
    """表給 `media` 裡所有的材質（之後的假體可以用其中任何幾個）；沒有水就加上（dose-to-water 換算要用）。"""
    from ..engines import topas

    media = list(dict.fromkeys(media))
    if not any(m.nist == "G4_WATER" and m.density == 1.0 for m in media):
        media.append(WATER)  # dose-to-water 換算要水的阻擋本領
    water = next(i for i, m in enumerate(media) if m.nist == "G4_WATER" and m.density == 1.0)
    tb = ptables.build(cache_dir / "proton-tables", media, model=model, events=events)
    extra = tuple(_em_composition(n, float(r), c) for n, r, c in zip(tb.media, tb.rho_ref, tb.composition, strict=True))
    et = em_tables.build(cache_dir / "gpumc", image=topas.IMAGE, g4data=topas.g4data(), extra=extra)
    return Prepared(tb=tb, et=et, em_offset=em_tables.WATER + 1, water_index=water)


def _pack(prep: Prepared) -> dict[str, np.ndarray]:
    tb = prep.tb
    nmat, ne = len(tb.media), len(tb.energies)
    t = np.zeros((8, len(ptables.PARTICLES), nmat, ne), dtype=np.float32)
    for ip, p in enumerate(ptables.PARTICLES):
        em = tb.em[p]
        w = prep.water_index
        s_el_mass = em["s_el"] / tb.rho_ref[:, None]
        ratio = s_el_mass[w][None, :] / np.maximum(s_el_mass, 1e-30)
        # 停下來時剩下的動能 E 就地沉積：它的劑量平均 LET ＝ (1／E)∫₀^E S_el dE'（梯形，最低點以下當常數）
        e_part = tb.energies * ptables.MASS_MEV[p] / ptables.MASS_MEV["proton"]
        s_el = em["s_el"]
        steps = np.cumsum(0.5 * (s_el[:, 1:] + s_el[:, :-1]) * np.diff(e_part), axis=1)
        cum = np.concatenate([s_el[:, :1] * e_part[0], s_el[:, :1] * e_part[0] + steps], axis=1)
        let_tail = cum / e_part[None, :]
        for q, arr in enumerate((em["s_res"] + em["s_nuc"], em["s_el"], em["x_delta"], em["t_max"], em["range"],
                                 em["bohr"], ratio, let_tail)):  # fmt: skip
            t[q, ip] = arr
    msc = np.stack([tb.msc["inv_l1"], tb.msc["inv_l2"], tb.msc["sigma_hard"], tb.msc["z_c"], tb.msc["inv_l1_total"],
                    tb.msc["inv_l2_total"]]).astype(np.float32)  # fmt: skip
    hq = np.ascontiguousarray(tb.msc["hard"], dtype=np.float32)
    had = np.stack([tb.had["inel"], tb.had["el"]]).astype(np.float32)
    bank = tb.events
    assert bank is not None
    kmax = max(len(c) for c in tb.composition)
    elcdf = np.ones((2, nmat, ne, kmax), dtype=np.float32)
    elidx = np.full((nmat, kmax), -1, dtype=np.int32)
    for m, comp in enumerate(tb.composition):
        atom = tb.had["atom"][m]  # (ne, 2·nel)：每個元素「非彈性 彈性」
        for k, (z, *_) in enumerate(comp):
            elidx[m, k] = bank.elements.index(z)
        for kind in (0, 1):
            w = np.stack([comp[k][2] * atom[:, 2 * k + kind] for k in range(len(comp))], axis=1)  # (ne, nel)
            tot = w.sum(axis=1, keepdims=True)
            cdf = np.where(tot > 0, np.cumsum(w, axis=1) / np.where(tot > 0, tot, 1.0),
                           (np.arange(1, len(comp) + 1) / len(comp))[None, :])  # fmt: skip
            elcdf[kind, m, :, : len(comp)] = cdf
    return {
        "t": t, "msc": msc, "hq": hq, "had": had, "elcdf": elcdf, "elidx": elidx,
        "rho_ref": tb.rho_ref.astype(np.float32), "tcut": tb.delta_cut.astype(np.float32),
        "nel": tb.electron_density.astype(np.float32),
        "mass": np.array([ptables.MASS_MEV[p] for p in ptables.PARTICLES], dtype=np.float32),
        "charge": np.array([ptables.CHARGE[p] for p in ptables.PARTICLES], dtype=np.float32),
        "block": bank.block.astype(np.int32), "local": bank.ev_local.astype(np.float32),
        "nsec": bank.ev_nsec.astype(np.int32), "start": bank.ev_start.astype(np.int32),
        "sec": np.ascontiguousarray(bank.sec, dtype=np.float32),
    }  # fmt: skip


def simulate(
    prep: Prepared,
    phantom: Phantom,
    beam: PencilBeam,
    physics: Physics,
    histories: int,
    seed: int,
    *,
    batches: int = 20,
    exit_bins: ExitBins | None = None,
    knobs: Knobs | None = None,
    spots: np.ndarray | None = None,
    spot_weights: np.ndarray | None = None,
    let_in_water: bool = False,
    on_batch: Any = None,
) -> SimResult:
    """假體的每個材質都要在 `prepare` 的 media 裡（依名稱對應到表的編號）。

    `spots`（(n, 12) float32：前表面上的中心 x、y，中心方向 θx、θy，E、σE、σx、σy、σθx、σθy、cov_x、cov_y）＋
    `spot_weights`（每個 spot 的質子數）：計畫的整個射束 —— 每個歷史照質子數抽一個 spot（`beam` 只用 `particle`）；
    結果仍是「每個歷史」的平均，乘上總質子數就是整個射束。`let_in_water`：LETd 照單位密度的水算（EPTN 的定義：
    水中、單位密度、一次 ＋ 二次質子、不限制）；預設是體素的介質。`on_batch(b, 沉積, 水的沉積, 每批歷史數)`：每一批
    跑完呼叫一次（(nvox,) MeV，這一批的總和）—— 呼叫端可以把每一批換到別的網格上，自己算那裡的統計不確定度。"""
    import cupy as cp

    knobs = knobs or Knobs()
    if beam.particle != "proton" and physics.mode != "em":
        # 離子當一次粒子：離子的核反應（事件庫）與逐次的硬碰撞散射還沒做 —— 離子的輸運只給核反應產生的二次離子用
        # （射程短、劑量少）；只開電磁可以跑（驗證離子的表與輸運）
        raise ValueError(
            f"With {beam.particle} primaries only electromagnetic physics is available"
            " (ion nuclear reactions are not done yet)"
        )
    tb = prep.tb
    missing = [m.name for m in phantom.media if m.name not in tb.media]
    if missing:
        raise ValueError(f"The tables have no medium {missing}")
    lut = np.array([tb.media.index(m.name) for m in phantom.media], dtype=np.uint8)
    t0 = time.time()
    if not prep.arrays:
        prep.arrays = {k: cp.asarray(v) for k, v in _pack(prep).items()}
    a = prep.arrays
    et = prep.et
    nz, ny, nx = phantom.shape
    dz, dy, dx = phantom.spacing
    mat = lut[phantom.index]
    mat_em = (mat.astype(np.int32) + prep.em_offset).astype(np.uint8)
    rho = phantom.density().astype(np.float32)
    d_mat, d_mat_em, d_rho = cp.asarray(mat), cp.asarray(mat_em), cp.asarray(rho)
    d_etab = cp.asarray(et.values)
    d_mumax = cp.asarray(em_transport.mumax_table(et, mat_em, rho))
    d_erho = cp.asarray(et.rho_ref)
    nvox = mat.size
    d_cat = cp.zeros(len(CATEGORIES) * nvox, dtype=cp.uint64)
    d_letn = cp.zeros(nvox, dtype=cp.uint64)
    d_letd = cp.zeros(nvox, dtype=cp.uint64)
    d_dw = cp.zeros(nvox, dtype=cp.uint64)
    d_budget = cp.zeros(13, dtype=cp.float64)
    d_lost = cp.zeros(1, dtype=cp.uint32)
    eb = exit_bins
    d_ex = [cp.zeros(max(1, n), dtype=cp.uint32) for n in ((eb.n_e, eb.n_t, eb.n_x) if eb else (0, 0, 0))]
    f32, i32 = np.float32, np.int32
    tcut, kcut = (float(c) for c in et.info.get("cuts_mev", [0.1, 0.05]))
    smax_geo = float(min(phantom.spacing)) * em_transport.STEP_VOXEL_FRACTION
    lo, hi, n = ptables.GRID
    elo, ehi, en = ptables.EVENT_GRID
    per = max(1, histories // batches)
    sm = cp.cuda.Device().attributes["MultiProcessorCount"]
    blocks = int(min(sm * 16, math.ceil(per / THREADS)))
    kernel = _module().get_function("proton_run")
    if spots is not None:
        sp = np.ascontiguousarray(spots, dtype=np.float32)
        w = np.asarray(spot_weights, dtype=np.float64)
        if sp.ndim != 2 or sp.shape[1] != 12 or w.shape != (sp.shape[0],) or not (w >= 0).all() or w.sum() <= 0:
            raise ValueError("spots must be (n, 12) with n non-negative weights that are not all zero")
        cdf = np.cumsum(w) / w.sum()
        cdf[-1] = 1.0
        d_spots, d_cdf, nspots = cp.asarray(sp.ravel()), cp.asarray(cdf.astype(np.float32)), int(sp.shape[0])
    else:
        d_spots, d_cdf, nspots = cp.zeros(1, dtype=cp.float32), cp.zeros(1, dtype=cp.float32), 0
    let_water = prep.water_index if let_in_water else -1
    # 電子的 (S/ρ)水 ／ (S/ρ)介質（0.2 MeV）：表的材質 → 體素
    ie02 = int(np.argmin(np.abs(et.energies - 0.2)))
    se_mass = et.se_total[:, ie02] / et.rho_ref
    re_mat = se_mass[em_tables.WATER] / se_mass[lut.astype(np.int64) + prep.em_offset]
    re_vox = re_mat[phantom.index.ravel()]
    shape = phantom.shape
    s1 = np.zeros(nvox)
    s2 = np.zeros(nvox)
    cats = np.zeros((len(CATEGORIES), nvox))
    dw = np.zeros(nvox)
    ln = np.zeros(nvox)
    ld = np.zeros(nvox)
    ln2 = np.zeros(nvox)
    ld2 = np.zeros(nvox)
    lnd = np.zeros(nvox)
    rows = []
    exits: dict[str, list[np.ndarray]] = {"energy": [], "theta_x": [], "x": []}
    for b in range(batches):
        for d in (d_cat, d_letn, d_letd, d_dw, d_budget, *d_ex):
            d.fill(0)
        kernel(
            (blocks,), (THREADS,),
            (d_mat, d_mat_em, d_rho, i32(nx), i32(ny), i32(nz), f32(dx), f32(dy), f32(dz),
             f32(-nx * dx / 2), f32(-ny * dy / 2), f32(0.0),
             a["t"], a["msc"], a["hq"], a["had"], a["elcdf"], a["elidx"], a["rho_ref"], a["tcut"], a["nel"], a["mass"],
             a["charge"],
             i32(len(tb.media)), i32(len(tb.energies)), i32(a["hq"].shape[2]), i32(a["elidx"].shape[1]),
             f32(math.log(lo)), f32(math.log(hi / lo) / (n - 1)),
             a["block"], a["local"], a["nsec"], a["start"], a["sec"], i32(a["block"].shape[0]),
             i32(a["block"].shape[2]), f32(math.log(elo)), f32(math.log(ehi / elo) / (en - 1)),
             d_etab, d_mumax, d_erho, i32(et.values.shape[1]), i32(et.values.shape[2]), f32(et.lne0), f32(et.dlne),
             d_cat, d_letn, d_letd, d_dw, d_budget, d_ex[0], d_ex[1], d_ex[2],
             i32(eb.n_e if eb else 0), i32(eb.n_t if eb else 0), i32(eb.n_x if eb else 0),
             f32(eb.e_max_mev if eb else 1), f32(eb.t_max_rad if eb else 1), f32(eb.x_max_mm if eb else 1),
             i32(PARTICLE_INDEX[beam.particle]), f32(beam.energy_mev), f32(beam.sigma_e_mev), f32(beam.sigma_x_mm),
             f32(beam.sigma_y_mm), f32(beam.sigma_tx_rad), f32(beam.sigma_ty_rad), f32(beam.cov_x_mm_rad),
             f32(beam.cov_y_mm_rad), d_spots, d_cdf, i32(nspots), i32(let_water),
             np.uint64(seed), np.uint64(b * per), i32(per), f32(ESCALE), f32(LSCALE), f32(FRAC_E), f32(SMAX_MM),
             f32(tcut), f32(PCUT), f32(ECUT), f32(kcut), f32(smax_geo), f32(knobs.sp), f32(knobs.msc),
             f32(knobs.straggle), f32(knobs.inel), f32(knobs.el), i32(NUCLEAR_MODE[physics.mode]), i32(knobs.g4fluct),
             d_lost),
        )  # fmt: skip
        c = cp.asnumpy(d_cat).reshape(len(CATEGORIES), nvox).astype(np.float64) / ESCALE
        e_b = c.sum(axis=0)
        s1 += e_b
        s2 += e_b * e_b
        cats += c
        # 電子／光子輸運的沉積（kernel 裡沒法逐步換算）：乘上電子在 0.2 MeV 的阻擋本領比（水裡 ＝ 1；骨裡電子的比在
        # 0.05–1 MeV 變化 < 1%，這一類只佔總沉積約 5%）
        dw_b = cp.asnumpy(d_dw).astype(np.float64) / ESCALE + c[CATEGORIES.index("electron")] * re_vox
        dw += dw_b
        if on_batch is not None:
            on_batch(b, e_b, dw_b, per)
        nb = cp.asnumpy(d_letn).astype(np.float64) / LSCALE
        db = cp.asnumpy(d_letd).astype(np.float64) / ESCALE
        ln += nb
        ld += db
        ln2 += nb * nb
        ld2 += db * db
        lnd += nb * db
        bud = cp.asnumpy(d_budget)
        em_dep = float(c[CATEGORIES.index("electron")].sum())
        row = dict.fromkeys(BUDGET_FIELDS, 0.0)
        row.update(incident=bud[0], deposit=float(e_b.sum()), out_proton=bud[2], out_neutron=bud[3],
                   out_gamma=bud[12] - em_dep, out_ion=bud[6], q_hadronic=bud[8], q_other=bud[9])  # fmt: skip
        rows.append([row[k] for k in BUDGET_FIELDS])
        if eb:
            for name, d in zip(("energy", "theta_x", "x"), d_ex, strict=True):
                exits[name].append(cp.asnumpy(d).astype(np.float64) / per)
    cp.cuda.Stream.null.synchronize()
    nh = per * batches
    var_xb = np.maximum(s2 - s1 * s1 / batches, 0.0) / max(batches - 1, 1)
    with np.errstate(invalid="ignore", divide="ignore"):
        let = np.where(ld > 0, ln / ld, np.nan)
        dof = max(batches - 1, 1)
        var_n, var_d = (ln2 - ln * ln / batches) / dof, (ld2 - ld * ld / batches) / dof
        cov = (lnd - ln * ld / batches) / dof
        r0 = np.nan_to_num(let)
        var_r = np.maximum(var_n - 2 * r0 * cov + r0 * r0 * var_d, 0.0) / (batches * (ld / batches) ** 2)
        let_sd = np.where(ld > 0, np.sqrt(var_r), np.nan)
    rr = np.asarray(rows)
    mean = rr.sum(axis=0) / nh
    bsd = rr.std(axis=0, ddof=1) / per / math.sqrt(batches) if batches > 1 else np.zeros_like(mean)
    return SimResult(
        engine=ENGINE, edep=(s1 / nh).reshape(shape), edep_sd=(np.sqrt(var_xb / batches) / per).reshape(shape),
        categories={k: (cats[i] / nh).reshape(shape) for i, k in enumerate(CATEGORIES)},
        dose_to_water_edep=(dw / nh).reshape(shape), letd=let.reshape(shape), letd_sd=let_sd.reshape(shape),
        budget=dict(zip(BUDGET_FIELDS, map(float, mean), strict=True)),
        budget_sd=dict(zip(BUDGET_FIELDS, map(float, bsd), strict=True)),
        exit={k: np.stack(v) for k, v in exits.items()} if eb else {}, histories=nh, batches=batches,
        seconds=time.time() - t0,
        meta={"engine_version": ENGINE_VERSION, "lost": int(cp.asnumpy(d_lost)[0]), "knobs": knobs.__dict__,
              "tables": tb.info.get("path")},
    )  # fmt: skip


def dij(
    prep: Prepared,
    phantom: Phantom,
    spots: list[PencilBeam],
    histories_per_spot: int,
    *,
    seed: int = 1,
    physics: Physics | None = None,
    threshold: float = 1e-4,
) -> Any:
    """每個 spot 的劑量（逆向計畫用）：稀疏矩陣 (體素, spot)，Gy／質子（dose-to-medium）。
    每一行只留 ≥ threshold × 該 spot 最大值的體素（尾巴的統計雜訊對最佳化沒有用、只佔記憶體）。"""
    from scipy import sparse

    physics = physics or Physics("full", neutrons="kill")
    mass_kg = (phantom.density() * phantom.voxel_volume_cm3 / 1000.0).ravel()
    rows, cols, vals = [], [], []
    for j, beam in enumerate(spots):
        r = simulate(prep, phantom, beam, physics, histories_per_spot, seed + j, batches=2)
        d = np.where(mass_kg > 0, r.edep.ravel() * 1.602176634e-13 / np.where(mass_kg > 0, mass_kg, 1.0), 0.0)
        keep = np.flatnonzero(d >= threshold * d.max()) if d.max() > 0 else np.zeros(0, dtype=np.int64)
        rows.append(keep)
        cols.append(np.full(keep.size, j))
        vals.append(d[keep])
    return sparse.csc_matrix(
        (np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))), shape=(mass_kg.size, len(spots))
    )
