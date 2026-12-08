"""模型為本的近接治療劑量（TG-186 的方向；**研究用**）：低能光子 GPU Monte Carlo，CT 的組織與密度。

## 做法

* kernel：`brachy_mc.cu`（自己的、只追光子的 kernel —— 不用 `gpumc/transport.cu`：那邊的點射源是往一個平面矩形
  均勻發射，不是 4π 等向，也沒有射源外殼的幾何）。電子能量就地（比釋動能近似：Ir-192 的二次電子在水中射程 < 1 mm）。
  計分用追跡長度的期望值估計（每個 Woodcock 試探點計 E·(μ_en/ρ)／majorant），比類比沉積的雜訊小得多。
* 截面：Geant4（OpenTOPAS 映像裡同一版、G4EmStandardPhysics_option4 —— 低能是 Livermore 光電、含束縛效應的康普頓）
  用 `gpumc/g4tables` 算，材質是病人的 Schneider 25 段 ＋ 水 ＋ 植入物，再加銥、不鏽鋼（AISI 316L）、空氣；快取在資料
  目錄。G4EMLOW 的資料檔只在 Geant4 裡面用（EPICS2017 的授權條款），這裡不直接讀。
* μ_en ＝ μ_光電 ＋ μ_康普頓 × Klein–Nishina 的平均能量轉移比例（不扣螢光逃逸與制動輻射；組織裡 < 0.5 %）。
* 射源：`mc_model` 的圓柱活性核心（銥）＋ 圓柱外殼（不鏽鋼）＋ 一段導線（不鏽鋼，選配），在裡面照實際截面作用。
* 歸一：同一個射源模型在真空中算空氣比釋動能強度（離開外殼、方向在橫向 ±`SK_BAND` 的光子，E·(μ_en/ρ)_air）→
  每單位 S_K 的劑量；計畫的劑量 ＝ Σ 停留點的 S_K × 時間（U·h）×（每個 U·h 的劑量）。
* 劑量：預設介質中的劑量 D_m,m（TG-186 建議）；`dose_quantity: to water` ＝ D_w,m（水的 μ_en/ρ、同一個光子通量）。
  空氣體素照 GPU 引擎的規則不給值（NaN）。

## 限制（研究用）

* 不做雷利散射、螢光、康普頓的束縛角分佈 —— Ir-192 在 1 cm 外對 TG-43 的影響約 1 % 以內（`validate` 的數字），
  低能（I-125、28 keV）不行：只開放 Ir-192。
* 導線只有一段（`cable.length_mm`）、外殼是平頭圓柱；施源器只照 CT 的 HU（塑膠可以；金屬要用結構的材料覆寫）。
"""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from .isotopes import ISOTOPES

MC_VERSION = "rtgaia-brachy-mc 1"
KERNEL = Path(__file__).with_name("brachy_mc.cu")
XS_GRID = (0.001, 1.5, 300)
"""截面的能量格子（MeV）：1 keV–1.5 MeV、對數等距 300 點。"""
ECUT_MEV = 0.005
"""光子低於這個就地沉積（水中平均自由程 < 0.1 mm）。"""
SK_BAND = 0.05
"""空氣比釋動能強度：|cos θ| < 0.05（橫向 ± 2.9°）的光子。"""
SK_HISTORIES = 20_000_000
DEFAULT_HISTORIES = 100_000_000
BATCHES = 10
THREADS = 128
SUPPORTED_ISOTOPES = ("Ir-192",)
MATERIALS: dict[str, tuple[str, float, dict[str, float]]] = {
    "iridium": ("brachy_iridium", 22.42, {"Ir": 1.0}),
    "steel": ("brachy_steel", 8.02, {"Fe": 0.655, "Cr": 0.17, "Ni": 0.12, "Mo": 0.025, "Mn": 0.02, "Si": 0.01}),
    "air": ("brachy_air", 0.00120479, {"C": 0.000124, "N": 0.755268, "O": 0.231781, "Ar": 0.012827}),
}
"""射源用的材質（接在病人材質後面）：銥（22.42 g/cm³）、AISI 316L 不鏽鋼、乾空氣（S_K 用）。"""
MEV_PER_G_TO_GY = 1.602176634e-10


def unsupported(plan: Any) -> list[str]:
    """這個計畫 Monte Carlo 算不算得了（同位素）：空 ＝ 可以。"""
    out = []
    for s in plan.sources:
        if s.isotope not in SUPPORTED_ISOTOPES:
            out.append(f"Monte Carlo 只開放 {'/'.join(SUPPORTED_ISOTOPES)}：射源 {s.number} 是 {s.isotope}"
                       "（低能光子的雷利散射與螢光還沒做）")  # fmt: skip
    return out


def kn_transfer_fraction(e_mev: np.ndarray) -> np.ndarray:
    """Klein–Nishina 的平均能量轉移比例 σ_tr／σ（Attix 的式子）。"""
    k = np.asarray(e_mev, dtype=np.float64) / 0.51099895
    l2k = np.log1p(2 * k)
    sig = (1 + k) / k**2 * (2 * (1 + k) / (1 + 2 * k) - l2k / k) + l2k / (2 * k) - (1 + 3 * k) / (1 + 2 * k) ** 2
    tr = (2 * (1 + k) ** 2 / (k**2 * (1 + 2 * k)) - (1 + 3 * k) / (1 + 2 * k) ** 2
          - (1 + k) * (2 * k**2 - 2 * k - 1) / (k**2 * (1 + 2 * k) ** 2) - 4 * k**2 / (3 * (1 + 2 * k) ** 3)
          - ((1 + k) / k**3 - 1 / (2 * k) + 1 / (2 * k**3)) * l2k)  # fmt: skip
    return tr / sig


@dataclass
class CrossSections:
    energies: np.ndarray
    mu_rho: np.ndarray
    """(nmat, ne)：(光電 ＋ 康普頓)／ρ，(1/mm)/(g/cm³)。"""
    pphot: np.ndarray
    muen_rho: np.ndarray
    rho_ref: np.ndarray
    names: list[str]
    key: str
    rayl_rho: np.ndarray
    """雷利（沒用在輸運，報告用）。"""

    def index(self, name: str) -> int:
        return self.names.index(name)

    @property
    def lne0(self) -> float:
        return float(np.log(self.energies[0]))

    @property
    def dlne(self) -> float:
        return float(np.log(self.energies[1] / self.energies[0]))


def material_list() -> tuple[Any, ...]:
    from ..gpumc import tables

    return tuple(tables.PATIENT_EXTRA) + tuple(MATERIALS.values())


def build_xs(cache_dir: Path, *, image: str, g4data: Path) -> CrossSections:
    """有快取就讀；沒有就在 OpenTOPAS 容器裡跑 `gpumc/g4tables`（同一份程式，材質加上射源的）。"""
    from ..gpumc import tables

    extra = material_list()
    lines = tables.material_lines(extra)
    src = (tables.SOURCE_DIR / "g4tables.cc").read_bytes()
    key = hashlib.sha256(json.dumps({"v": MC_VERSION, "image": image, "grid": XS_GRID, "materials": lines,
                                     "source": hashlib.sha256(src).hexdigest()}, sort_keys=True).encode()
                         ).hexdigest()[:16]  # fmt: skip
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"brachy-xs-{key}.npz"
    names = [m[0] for m in tables.materials(extra)]
    if not path.exists():
        bdir = cache_dir / f"brachy-g4tables-{key}"
        if bdir.exists():
            shutil.rmtree(bdir)
        bdir.mkdir(parents=True)
        lo, hi, n = XS_GRID
        stdin = "\n".join([f"cuts {tables.DELTA_CUT_MEV} {tables.BREM_CUT_MEV}", f"grid {lo} {hi} {n}", *lines]) + "\n"
        script = ("set -e; cd /work && cmake -DGeant4_DIR=/Applications/GEANT4/geant4-install/lib/cmake/Geant4 /src "
                  "> cmake.log 2>&1 && make -j8 > make.log 2>&1 && ./g4tables")  # fmt: skip
        text = tables._docker(image, g4data, [(tables.SOURCE_DIR, "/src", "ro"), (bdir, "/work", "rw")], script, stdin)
        parsed = tables.parse(text)
        missing = [m for m in names if m not in parsed]
        if missing:
            raise RuntimeError(f"g4tables: missing materials {missing}")
        cols = list(tables._COLUMNS)
        arr = np.stack([parsed[m] for m in names])
        np.savez(path, e=arr[0, :, cols.index("e")], phot=arr[:, :, cols.index("phot")],
                 compt=arr[:, :, cols.index("compt")], rayl=arr[:, :, cols.index("rayl")],
                 rho=np.asarray([parsed["__rho__"][m] for m in names]), names=np.asarray(names))  # fmt: skip
        shutil.rmtree(bdir, ignore_errors=True)
    z = np.load(path, allow_pickle=False)
    e = z["e"].astype(np.float64)
    rho = z["rho"].astype(np.float64)[:, None]
    phot, compt = z["phot"].astype(np.float64), z["compt"].astype(np.float64)
    mu = (phot + compt) / rho
    muen = (phot + compt * kn_transfer_fraction(e)[None, :]) / rho
    return CrossSections(energies=e, mu_rho=mu, pphot=phot / np.maximum(phot + compt, 1e-300), muen_rho=muen,
                         rho_ref=rho[:, 0], names=[str(x) for x in z["names"]], key=key,
                         rayl_rho=z["rayl"].astype(np.float64) / rho)  # fmt: skip


@dataclass
class SourceModel:
    core_radius_mm: float
    core_z_mm: tuple[float, float]
    core_material: str
    capsule_radius_mm: float
    capsule_z_mm: tuple[float, float]
    capsule_material: str
    isotope: str
    cable_radius_mm: float = 0.0
    cable_length_mm: float = 0.0
    """導線（跟外殼同一個材質，接在外殼的 −z 端）；長 0 ＝ 沒有。"""

    @classmethod
    def from_dict(cls, d: dict[str, Any], isotope: str) -> SourceModel:
        c, s, b = d["core"], d["capsule"], d.get("cable") or {}
        return cls(float(c["radius_mm"]), (float(c["z_mm"][0]), float(c["z_mm"][1])), str(c.get("material", "iridium")),
                   float(s["radius_mm"]), (float(s["z_mm"][0]), float(s["z_mm"][1])), str(s.get("material", "steel")),
                   isotope, float(b.get("radius_mm") or 0.0), float(b.get("length_mm") or 0.0))  # fmt: skip

    def key(self) -> str:
        return hashlib.sha256(json.dumps(self.__dict__, sort_keys=True).encode()).hexdigest()[:12]


_MODULE: Any = None


def _kernel() -> Any:
    global _MODULE
    if _MODULE is None:
        import cupy as cp

        _MODULE = cp.RawModule(code=KERNEL.read_text(encoding="utf-8"), options=("-std=c++17",), backend="nvrtc")
    return _MODULE.get_function("brachy")


def _launch(xs: CrossSections, model: SourceModel, *, mat: np.ndarray, rho: np.ndarray, spacing: tuple[float, ...],
            corner: tuple[float, ...], dwells: np.ndarray, cdf: np.ndarray, histories: int, batches: int, seed: int,
            to_water: bool, sk_mode: bool, progress: Any = None) -> tuple[np.ndarray, np.ndarray, float]:  # fmt: skip
    """回 (每個歷史的計分平均, 1σ, 空氣比釋動能模式的總和／歷史)。計分單位 MeV·cm³/g（÷ 體素 cm³ ＝ MeV/g）。"""
    import cupy as cp

    nz, ny, nx = mat.shape
    f32 = np.float32
    iso = ISOTOPES[model.isotope]
    se, sw = iso.spectrum_mev()
    present = np.unique(mat)
    mumax = np.zeros(len(xs.energies))
    for m in present:
        mumax = np.maximum(mumax, xs.mu_rho[int(m)] * float(rho[mat == m].max()))
    rate_min = 2.0 / float(min(spacing))
    d = {
        "mat": cp.asarray(np.ascontiguousarray(mat, dtype=np.uint8)),
        "rho": cp.asarray(np.ascontiguousarray(rho, dtype=np.float32)),
        "mu": cp.asarray(xs.mu_rho.astype(np.float32)), "pphot": cp.asarray(xs.pphot.astype(np.float32)),
        "muen": cp.asarray(xs.muen_rho.astype(np.float32)), "mumax": cp.asarray(mumax.astype(np.float32)),
        "dw": cp.asarray(np.ascontiguousarray(dwells, dtype=np.float32)), "cdf": cp.asarray(cdf.astype(np.float32)),
        "se": cp.asarray(np.asarray(se, dtype=np.float32)),
        "scdf": cp.asarray((np.cumsum(sw) / np.sum(sw)).astype(np.float32)),
    }  # fmt: skip
    acc = cp.zeros(mat.size if not sk_mode else 1, dtype=cp.float64)
    sk = cp.zeros(1, dtype=cp.float64)
    core = MATERIALS[model.core_material]
    shell = MATERIALS[model.capsule_material]
    mcore, mshell = xs.index(core[0]), xs.index(shell[0])
    per = max(1, histories // batches)
    sm = cp.cuda.Device().attributes["MultiProcessorCount"]
    blocks = int(min(sm * 16, math.ceil(per / THREADS)))
    s1 = np.zeros(acc.size)
    s2 = np.zeros(acc.size)
    sk_total = 0.0
    for b in range(batches):
        acc.fill(0)
        _kernel()(
            (blocks,), (THREADS,),
            (acc, d["mat"], d["rho"], np.int32(nx), np.int32(ny), np.int32(nz), *(f32(v) for v in spacing),
             *(f32(v) for v in corner), d["mu"], d["pphot"], d["muen"], d["mumax"], np.int32(len(xs.energies)),
             f32(xs.lne0), f32(xs.dlne), f32(rate_min), d["dw"], d["cdf"], np.int32(len(cdf)), d["se"], d["scdf"],
             np.int32(len(se)), f32(model.core_radius_mm), f32(model.core_z_mm[0]), f32(model.core_z_mm[1]),
             f32(model.capsule_radius_mm), f32(model.capsule_z_mm[0]), f32(model.capsule_z_mm[1]),
             f32(model.cable_radius_mm), f32(model.cable_length_mm), f32(core[1]),
             f32(shell[1]), np.int32(mcore), np.int32(mshell), np.int32(1 if to_water else 0),
             np.int32(xs.index("water")), f32(ECUT_MEV), np.uint64(seed), np.uint64(b * per), np.int64(per),
             np.int32(1 if sk_mode else 0), np.int32(xs.index(MATERIALS["air"][0])), f32(SK_BAND), sk),
        )  # fmt: skip
        e = cp.asnumpy(acc) / per
        s1 += e
        s2 += e * e
        if progress is not None:
            progress((b + 1) / batches)
    sk_total = float(cp.asnumpy(sk)[0]) / (per * batches)
    mean = s1 / batches
    sigma = np.sqrt(np.maximum(s2 / batches - mean * mean, 0.0) / max(1, batches - 1))
    return mean, sigma, sk_total


def air_kerma_strength_per_history(xs: CrossSections, model: SourceModel, cache_dir: Path | None = None,
                                   histories: int = SK_HISTORIES) -> float:  # fmt: skip
    """每個放出的光子對應的 S_K（µGy m²，也就是 U·h）：真空中、橫向 ±`SK_BAND` 的光子的 E·(μ_en/ρ)_air，除以那一帶的
    立體角（4π·band）。有 `cache_dir` 就快取。"""
    key = f"sk-{xs.key}-{model.key()}-{histories}"
    path = cache_dir / f"{key}.json" if cache_dir is not None else None
    if path is not None and path.exists():
        return float(json.loads(path.read_text())["kd2_ugy_m2"])
    one = np.zeros((1, 1, 1), dtype=np.uint8)
    dw = np.zeros((1, 6))
    dw[0, 5] = 1.0
    _m, _s, s = _launch(xs, model, mat=one, rho=np.ones((1, 1, 1)), spacing=(1.0, 1.0, 1.0), corner=(0.0, 0.0, 0.0),
                        dwells=dw, cdf=np.ones(1), histories=histories, batches=1, seed=7, to_water=False,
                        sk_mode=True)  # fmt: skip
    # s：MeV·(1/mm)/(g/cm³) ＝ MeV × 10 cm²/g；→ Gy m²：×10 × 1.602e-10 Gy/(MeV/g) × 1e-4 m²/cm²；→ µGy：× 1e6
    kd2 = s * 10.0 / (4 * math.pi * SK_BAND) * MEV_PER_G_TO_GY * 1e-4 * 1e6
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"kd2_ugy_m2": kd2, "histories": histories, "version": MC_VERSION}))
    return kd2


def dose_per_uh(xs: CrossSections, model: SourceModel, *, mat: np.ndarray, rho: np.ndarray, spacing: tuple[float, ...],
                corner: tuple[float, ...], positions: np.ndarray, axes: np.ndarray, weights: np.ndarray,
                histories: int, batches: int = BATCHES, seed: int = 1, to_water: bool = False, kd2: float,
                progress: Any = None) -> tuple[np.ndarray, np.ndarray]:  # fmt: skip
    """權重（U·h）的停留點加起來的劑量（Gy）與 1σ（Gy）。"""
    dw = np.concatenate([np.asarray(positions, float), np.asarray(axes, float)], axis=1)
    w = np.asarray(weights, dtype=np.float64)
    cdf = np.cumsum(w) / w.sum()
    mean, sigma, _ = _launch(xs, model, mat=mat, rho=rho, spacing=spacing, corner=corner, dwells=dw, cdf=cdf,
                             histories=histories, batches=batches, seed=seed, to_water=to_water, sk_mode=False,
                             progress=progress)  # fmt: skip
    vol_cm3 = float(np.prod(spacing)) / 1000.0
    scale = MEV_PER_G_TO_GY / vol_cm3 * float(w.sum()) / kd2
    shape = mat.shape
    return (mean * scale).reshape(shape), (sigma * scale).reshape(shape)


def run_plan(inp: Any, plan: Any, states: dict[int, Any], dwells: dict[int, Any], workdir: Any,
             progress: Any) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:  # fmt: skip
    """引擎（`brachy_model: mc`）：每個射源各跑一次（自己的 S_K 歸一），加起來；回 (劑量 Gy, 相對不確定度, 說明)。
    劑量是一個分次的（分次數由引擎乘）。"""
    import dataclasses

    from ..engines import topas

    t0 = time.time()
    data_dir = Path(workdir).parent.parent / "brachy-mc"
    progress("preparing", 1.0, "physics tables")
    xs = build_xs(data_dir, image=topas.IMAGE, g4data=topas.g4data())
    out_grid = inp.dose_grid
    grid = topas.calc_grid(out_grid, inp.options.get("calc_spacing_mm"), ct_hu=inp.ct_hu, ct_grid=inp.ct_grid)
    _codes, rho, mat, pinfo = topas.patient_on_grid(dataclasses.replace(inp, dose_grid=grid))
    corner = tuple(float(o - s / 2) for o, s in zip(grid.origin, grid.spacing, strict=True))
    histories = int(inp.options.get("histories") or DEFAULT_HISTORIES)
    to_water = str(inp.options.get("dose_quantity") or "to medium") == "to water"
    dose = np.zeros(mat.shape)
    var = np.zeros(mat.shape)
    total_w = sum(float(d.weights_uh.sum()) for d in dwells.values())
    done = 0.0
    sk_info = {}
    for number, dw in dwells.items():
        st = states[number]
        model = SourceModel.from_dict(st.dataset.mc_model, st.dataset.isotope)
        kd2 = air_kerma_strength_per_history(xs, model, data_dir)
        share = float(dw.weights_uh.sum()) / total_w
        n = max(BATCHES * 1000, int(histories * share))

        def prog(f: float, base: float = done, span: float = share) -> None:
            progress("simulating", 5.0 + 90.0 * (base + f * span), "")

        d, s = dose_per_uh(xs, model, mat=mat, rho=rho, spacing=tuple(grid.spacing), corner=corner,
                           positions=dw.positions_mm, axes=dw.axes, weights=dw.weights_uh, histories=n,
                           seed=int(inp.options.get("seed") or 1) + number, to_water=to_water, kd2=kd2,
                           progress=prog)  # fmt: skip
        dose += d
        var += s * s
        done += share
        sk_info[str(number)] = {"kd2_ugy_m2_per_history": kd2, "histories": n}
    air = (rho < topas.AIR_DENSITY_LIMIT) | (mat == 0)
    dose = np.where(air, np.nan, dose)
    sigma = np.where(air, np.nan, np.sqrt(var))
    if grid is not out_grid:
        dose, sigma = topas.to_output([dose, sigma], grid, out_grid)
    with np.errstate(invalid="ignore", divide="ignore"):
        unc = np.where(dose > 0, sigma / dose, np.nan)
    quantity = "to water" if to_water else "to medium"
    return dose, unc, {
        "formalism": "Monte Carlo (model-based, research)", "dose_quantity": quantity, "histories": histories,
        "mc_version": MC_VERSION, "seconds_mc": round(time.time() - t0, 1), "calibration": pinfo,
        "calc_grid": {"size": list(grid.size), "spacing_mm": list(grid.spacing)}, "air_kerma": sk_info,
        "notes": [f"Monte Carlo (research): dose {quantity} (D_{'w' if to_water else 'm'},m); photons only with "
                  "collision kerma, no Rayleigh scattering or fluorescence; source capsule and cable modelled",
                  topas.AIR_NOTE, *topas.extended_notes(grid, out_grid)],
    }  # fmt: skip
