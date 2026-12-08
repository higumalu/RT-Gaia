"""BNCT 的計算入口：讀輸入、跑 Geant4 參考引擎、寫四個分量（`components.py` 的格式）。

* `run_transport(input_dir, out_dir, progress)`：BNCT 計畫工作（`bnct.run`）用的介面 —— 輸入是計畫目錄
  （`input.json` 的計畫與已解析的射束、`ct_hu.npy` 在計算網格上、`masks.npz` 每個結構的遮罩），結構的組織類別
  決定組成覆寫（`materials.TISSUE_CLASS_COMPOSITION`）。
* `run(calc_dir)`：獨立的計算目錄（`BnctInput`，下面的格式；驗證與測試用）。

輸入（呼叫端寫，`BnctInput.write`）：

```
bnct_input.json        版本、CT 與劑量網格、CT 校正曲線、射源（內建 id 或完整描述）、射束位置與方向（LPS）、
                       輸運時放的硼濃度、組成覆寫表、歷史數、種子
ct_hu.npy              CT（HU，float32，(k, j, i)，ct_grid）
composition_override.npy  選配：uint8，0 ＝ 沒有，k ＝ `composition_overrides[k−1]`（結構指定的組織組成）
```

## 病人

劑量網格就是模擬網格（要跟 LPS 軸對齊）。每個劑量體素：密度 ＝ CT 曲線的密度在體素裡 2×2×2 點的平均，組成 ＝ 體素中心的
Schneider 25 段組成；結構有組成覆寫的（例如腦、皮膚、黏膜指定 ICRU 46）換成那個組成（密度可一起改）。依「組成 ×
密度格（0.01 g/cm³）」去重成材質。**CT 推不準 N**：氮劑量最好靠結構的組成覆寫（輸出附每個體素用的 N 質量分率）。

## 射束

射源圓盤（射源描述的出口）的中心與射束方向用 LPS 給（`beam.aperture_centre_lps_mm`、`beam.direction_lps`，方向指向
病人）。準直器與射束口的結構不模擬（射源描述就在出口平面）；病人以外是空氣。

## 線性分解

輸出是每 MU 的四張圖，硼按每 ppm：照射當天的硼濃度、組織比、加權、照射量全在後處理（不重跑 MC）。成立的條件：
當天濃度跟 `transport_boron_ppm` 差不多（硼壓低熱中子通量約 0.5%／ppm；差 20–30% 以上建議用新濃度重算）。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_geom import Grid
from scipy.ndimage import map_coordinates

from .. import ct_calibration
from ..package import write_progress
from . import g4run, kerma, materials
from .components import Components
from .materials import Material
from .source import DEMO_ID, BeamSource, beam_quality, builtin

INPUT_JSON = "bnct_input.json"
FORMAT_VERSION = 1
DEFAULT_HISTORIES = 2_000_000
DENSITY_STEP = 0.01
AIR_DENSITY_LIMIT = 0.02
ENGINE = "g4bnct"
TISSUE_PRIORITY = ("normal", "brain", "blood", "skin", "mucosa", "tumour")
"""結構重疊時的組成覆寫順序（後面的蓋前面的）：腫瘤最優先、一般最後；腫瘤與一般「不覆寫」（用 CT 的組成）。"""


def status() -> dict[str, Any]:
    """這台機器能不能跑 BNCT 引擎（docker、OpenTOPAS 映像、G4NDL）。"""
    st = g4run.status()
    out = {"ready": bool(st.get("ready")), "reason": str(st.get("reason") or "")}
    if out["ready"]:
        out["version"] = g4run.engine_version()
        out["thermal_scattering_data"] = g4run.tsl_id(g4run.tsl_dir())
        if st.get("warning"):
            out["warning"] = str(st["warning"])
    return out


def builtin_source(source_id: str) -> BeamSource:
    return builtin(source_id)


@dataclass
class BnctInput:
    ct_hu: np.ndarray
    ct_grid: Grid
    dose_grid: Grid
    aperture_centre_lps_mm: tuple[float, float, float]
    direction_lps: tuple[float, float, float]
    calibration: dict[str, Any] | None = None
    """CT 校正曲線（`ct_calibration` 的格式）；None ＝ 內建 Schneider（示範用）。"""
    source: dict[str, Any] = field(default_factory=lambda: {"id": DEMO_ID})
    """`{"id": 內建射源}` 或完整的 `BeamSource.to_dict()`。"""
    transport_boron_ppm: float = 0.0
    composition_overrides: list[dict[str, Any]] = field(default_factory=list)
    """每項 `{"tissue": "brain"}`（內建組成）或 `{"name": ..., "composition": {元素: 質量分率}}`，可加 `"density"`。"""
    composition_override: np.ndarray | None = None
    histories: int = DEFAULT_HISTORIES
    seed: int = 1
    batches: int = 10
    threads: int | None = None
    thermal_scattering: bool = True
    meta: dict[str, Any] = field(default_factory=dict)

    def write(self, directory: str | Path) -> None:
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        np.save(d / "ct_hu.npy", np.ascontiguousarray(self.ct_hu, dtype=np.float32))
        if self.composition_override is not None:
            np.save(d / "composition_override.npy", np.ascontiguousarray(self.composition_override, dtype=np.uint8))
        doc = {
            "format_version": FORMAT_VERSION, "ct_grid": self.ct_grid.to_wire(), "dose_grid": self.dose_grid.to_wire(),
            "calibration": self.calibration, "source": self.source,
            "beam": {"aperture_centre_lps_mm": list(self.aperture_centre_lps_mm),
                     "direction_lps": list(self.direction_lps)},
            "transport_boron_ppm": self.transport_boron_ppm, "composition_overrides": self.composition_overrides,
            "histories": self.histories, "seed": self.seed, "batches": self.batches, "threads": self.threads,
            "thermal_scattering": self.thermal_scattering, "meta": self.meta,
        }  # fmt: skip
        (d / INPUT_JSON).write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")

    @classmethod
    def read(cls, directory: str | Path) -> BnctInput:
        d = Path(directory)
        doc = json.loads((d / INPUT_JSON).read_text(encoding="utf-8"))
        if doc.get("format_version") != FORMAT_VERSION:
            raise ValueError(f"BNCT input format {doc.get('format_version')}, expected {FORMAT_VERSION}")
        ov = d / "composition_override.npy"
        return cls(
            ct_hu=np.load(d / "ct_hu.npy"), ct_grid=Grid.from_wire(doc["ct_grid"]),
            dose_grid=Grid.from_wire(doc["dose_grid"]),
            aperture_centre_lps_mm=tuple(doc["beam"]["aperture_centre_lps_mm"]),  # type: ignore[arg-type]
            direction_lps=tuple(doc["beam"]["direction_lps"]),  # type: ignore[arg-type]
            calibration=doc.get("calibration"), source=doc.get("source") or {"id": DEMO_ID},
            transport_boron_ppm=float(doc.get("transport_boron_ppm", 0.0)),
            composition_overrides=list(doc.get("composition_overrides") or []),
            composition_override=np.load(ov) if ov.exists() else None,
            histories=int(doc.get("histories", DEFAULT_HISTORIES)), seed=int(doc.get("seed", 1)),
            batches=int(doc.get("batches", 10)), threads=doc.get("threads"),
            thermal_scattering=bool(doc.get("thermal_scattering", True)), meta=doc.get("meta") or {},
        )  # fmt: skip

    def beam_source(self) -> BeamSource:
        if "components" in self.source:
            return BeamSource.from_dict(self.source)
        return builtin_source(str(self.source.get("id")))


def _override_material(spec: dict[str, Any]) -> tuple[str, dict[str, float], float | None]:
    """→ (名稱, 組成, 密度)：密度沒給就用 CT 的。"""
    if "tissue" in spec:
        comp, _ = materials.TISSUES[spec["tissue"]]
        return spec["tissue"], dict(comp), spec.get("density")
    comp = {str(k): float(v) for k, v in spec["composition"].items()}
    s = sum(comp.values())
    if s <= 0:
        raise ValueError("Composition override has no elements")
    return str(spec.get("name", "override")), {k: v / s for k, v in comp.items()}, spec.get("density")


def patient_phantom(inp: BnctInput) -> tuple[g4run.VoxelPhantom, dict[str, Any]]:
    """CT → 劑量網格上的 BNCT 假體（材質 ＝ 組成 × 密度格）。"""
    g = inp.dose_grid
    if not np.allclose(g.direction_matrix, np.eye(3), atol=1e-6):
        raise ValueError("The dose grid is not aligned with the LPS axes (oblique CT): not supported yet")
    cal = inp.calibration or ct_calibration.builtin_calibration()
    conv = ct_calibration.convert(cal, inp.ct_hu)
    ni, nj, nk = g.size
    w2i = inp.ct_grid.world_to_index_matrix
    sp = np.asarray(g.spacing)
    kk, jj, ii = np.meshgrid(np.arange(nk), np.arange(nj), np.arange(ni), indexing="ij")
    base = g.index_to_world(np.stack([ii, jj, kk], axis=-1).reshape(-1, 3).astype(np.float64))

    def sample(vol: np.ndarray, pts: np.ndarray, order: int, cval: float) -> np.ndarray:
        idx = pts @ w2i[:3, :3].T + w2i[:3, 3]
        return map_coordinates(vol, [idx[:, 2], idx[:, 1], idx[:, 0]], order=order, mode="constant", cval=cval,
                               prefilter=False).reshape(nk, nj, ni)  # fmt: skip

    rho_ct = conv.density.astype(np.float32)
    acc = np.zeros((nk, nj, ni))
    for dx in (-0.25, 0.25):
        for dy in (-0.25, 0.25):
            for dz in (-0.25, 0.25):
                acc += sample(rho_ct, base + np.array([dx, dy, dz]) * sp, 1, 0.0012)
    rho = acc / 8.0
    mat = np.rint(sample(conv.material.astype(np.float32), base, 0, 0.0)).astype(np.int32)
    comps: list[tuple[str, dict[str, float]]] = [
        (f"schneider{m['index'] + 1}", dict(m["composition"])) for m in ct_calibration.schneider_materials()
    ]
    counts: dict[str, int] = {}
    if inp.composition_override is not None and inp.composition_overrides:
        ov = np.rint(sample(inp.composition_override.astype(np.float32), base, 0, 0.0)).astype(np.int32)
        for k, spec in enumerate(inp.composition_overrides, start=1):
            name, comp, dens = _override_material(spec)
            sel = ov == k
            if not sel.any():
                continue
            comps.append((name, comp))
            mat[sel] = len(comps) - 1
            if dens is not None:
                rho[sel] = float(dens)
            counts[name] = int(sel.sum())
    step = np.where(rho >= 0.1, DENSITY_STEP, 0.001)
    rho_q = np.maximum(np.rint(rho / step) * step, 0.0005)
    key = mat.astype(np.int64) * 1_000_000 + np.rint(rho_q * 10_000).astype(np.int64)
    uniq, inv = np.unique(key.ravel(), return_inverse=True)
    mats: list[Material] = []
    for u in uniq:
        ci, r = int(u // 1_000_000), (u % 1_000_000) / 10_000.0
        name, comp = comps[ci]
        m = Material(f"{name}_{r:.4f}", float(r), tuple((e, w) for e, w in comp.items() if w > 0))
        mats.append(materials.with_boron(m, inp.transport_boron_ppm) if r >= AIR_DENSITY_LIMIT else m)
    if len(mats) > 65535:
        raise ValueError("Too many BNCT materials")
    ph = g4run.VoxelPhantom((nk, nj, ni), (float(sp[2]), float(sp[1]), float(sp[0])), mats,
                            inv.reshape(nk, nj, ni).astype(np.uint16))  # fmt: skip
    info = {**conv.info, "materials": len(mats), "composition_overrides": counts}
    return ph, info


def placement(inp: BnctInput) -> g4run.Placement:
    """LPS 的射源位置 → 假體座標（假體的角 ＝ 劑量網格第一個體素的角）。"""
    g = inp.dose_grid
    corner = np.asarray(g.origin) - 0.5 * np.asarray(g.spacing)
    c = np.asarray(inp.aperture_centre_lps_mm, dtype=np.float64) - corner
    d = np.asarray(inp.direction_lps, dtype=np.float64)
    n = float(np.linalg.norm(d))
    if n == 0:
        raise ValueError("Beam direction is zero")
    return g4run.Placement((float(c[0]), float(c[1]), float(c[2])), tuple(float(v) for v in d / n))  # type: ignore[arg-type]


def cache_dir_for() -> Path:
    """編譯與模擬的快取（g4bnct 只編譯一次）：`RTGAIA_BNCT_CACHE`；沒設就是 `RTGAIA_DATA_DIR/dosecalc/bnct`（跟其他
    引擎的表放一起），再沒有就 `~/.cache/rtgaia/bnct`。"""
    if os.environ.get("RTGAIA_BNCT_CACHE"):
        return Path(os.environ["RTGAIA_BNCT_CACHE"])
    if os.environ.get("RTGAIA_DATA_DIR"):
        return Path(os.environ["RTGAIA_DATA_DIR"]) / "dosecalc" / "bnct"
    return Path.home() / ".cache" / "rtgaia" / "bnct"


def to_components(sim: g4run.BnctSim, phantom: g4run.VoxelPhantom, src: BeamSource, *, extra_meta: dict[str, Any],
                  engine_version: str) -> Components:  # fmt: skip
    """每個射源粒子 → 每 MU 的分量（空氣體素的劑量是 0）。"""
    per_mu = src.particles_per_monitor()
    rho = phantom.density()
    tissue = rho >= AIR_DENSITY_LIMIT
    src_map = {"boron_gy_per_ppm": "boron_gy_per_ppm", "nitrogen_gy": "nitrogen_gy", "fast_neutron_gy": "fast_gy",
               "photon_gy": "photon_gy", "thermal_flux": "thermal_flux", "epithermal_flux": "epithermal_flux",
               "fast_flux": "fast_flux"}  # fmt: skip
    sd_map = {"boron_gy_per_ppm": "boron", "nitrogen_gy": "nitrogen", "fast_neutron_gy": "fast", "photon_gy": "photon",
              "thermal_flux": "thermal_flux", "epithermal_flux": "epithermal_flux",
              "fast_flux": "fast_flux"}  # fmt: skip
    arrays: dict[str, np.ndarray] = {}
    sds: dict[str, np.ndarray] = {}
    for k, attr in src_map.items():
        v = getattr(sim, attr) * per_mu
        s = sim.sd.get(sd_map[k], np.full(v.shape, np.nan))
        if not k.endswith("flux"):
            v = np.where(tissue, v, 0.0)
            s = np.where(tissue, s, np.nan)
        arrays[k] = v.astype(np.float32)
        sds[k] = s.astype(np.float32)
    meta = {
        "engine": ENGINE, "engine_version": engine_version, "source_id": src.id, "demo": src.demo,
        "monitor": {"unit": "MU", "definition": src.monitor_unit, "rate_mu_per_min": src.rate_mu_per_min()},
        "source": {"id": src.id, "label": src.label, "demo": src.demo, "monitor_unit": src.monitor_unit,
                   "particles_per_monitor": src.particles_per_monitor(), "seconds_per_monitor": src.seconds_per_monitor,
                   "beam_quality": _jsonable(beam_quality(src))},
        "units": {"dose": "Gy per monitor unit (dose to medium, physical, unweighted)",
                  "boron_gy_per_ppm": "Gy per monitor unit per ppm 10B (ug 10B per g tissue)",
                  "flux": "neutrons per cm2 per monitor unit (fluence)"},
        "flux_groups_ev": {"thermal": [0.0, 0.5], "epithermal": [0.5, 1e4], "fast": [1e4, 2e7]},
        "materials": [{"name": m.name, "density": m.density, "composition": dict(m.composition),
                       "nitrogen_fraction": m.nitrogen_fraction} for m in phantom.materials],
        "histories": sim.histories, "seconds": sim.seconds, "data_library": f"{kerma.G4NDL} (JEFF-3.3 based)",
        "kerma": f"computed from {kerma.G4NDL} (kerma version {kerma.VERSION})",
        "physics_list": sim.meta.get("physics_list"), "geant4": sim.meta.get("geant4"),
        "thermal_scattering": sim.meta.get("thermal_scattering"),
        "thermal_scattering_data": sim.meta.get("thermal_data"),
        "energy_budget_mev_per_history": sim.budget,
        "notes": [*src.notes, "Doses are dose to medium; air voxels (density < 0.02 g/cm3) are 0.",
                  "Boron dose is per ppm of 10B: multiply by the tissue 10B concentration in post-processing.",
                  "Nitrogen dose uses each voxel's N mass fraction; CT alone cannot determine N reliably."],
        **extra_meta,
    }  # fmt: skip
    return Components(arrays, sds, phantom.nitrogen_fraction().astype(np.float32), rho.astype(np.float32), meta)


def _jsonable(v: Any) -> Any:
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, np.generic):
        return v.item()
    return v


def compute(inp: BnctInput, out_dir: Path, progress: Any, *, cache_dir: Path | None = None,
            label: str | None = None) -> Components:  # fmt: skip
    """共用的流程：假體 → 編譯 → Geant4 → 每 MU 的分量 → 寫到 `out_dir`。`progress(百分比 0–100, 訊息)`。"""
    progress(0.0, "BNCT phantom")
    src = inp.beam_source()
    ph, info = patient_phantom(inp)
    place = placement(inp)
    cache = cache_dir or cache_dir_for()
    progress(2.0, "g4bnct build")
    g4run.build(cache)

    def on_batch(done: int, total: int) -> None:
        progress(5.0 + 90.0 * done / max(total, 1), f"Geant4 batch {done}/{total}")

    progress(5.0, "Geant4")
    sim = g4run.simulate(ph, src, place, inp.histories, inp.seed, cache_dir=cache, batches=inp.batches,
                         thermal=inp.thermal_scattering, nthreads=inp.threads, label=label,
                         on_batch=on_batch, keep=False)  # fmt: skip
    extra = {"grid": inp.dose_grid.to_wire(), "transport_boron_ppm": inp.transport_boron_ppm,
             "beam": {"aperture_centre_lps_mm": list(inp.aperture_centre_lps_mm),
                      "direction_lps": list(inp.direction_lps), "aperture_mm": 2.0 * src.radius_mm},
             "ct": _jsonable(info), "input_meta": inp.meta}  # fmt: skip
    comp = to_components(sim, ph, src, extra_meta=extra, engine_version=g4run.engine_version())
    comp.write(out_dir)
    progress(100.0, "done")
    return comp


def run(calc_dir: str | Path, *, cache_dir: Path | None = None) -> Components:
    """讀 `calc_dir` 的輸入（`BnctInput`）、跑 Geant4、在同一個目錄寫 `components.npz` ＋ `meta.json`。"""
    d = Path(calc_dir)
    inp = BnctInput.read(d)

    def progress(pct: float, msg: str) -> None:
        write_progress(d, "done" if pct >= 100 else "simulate", pct, "" if pct >= 100 else msg)

    return compute(inp, d, progress, cache_dir=cache_dir, label=d.name)


def plan_input(input_dir: str | Path) -> BnctInput:
    """BNCT 計畫目錄（`input.json`、`ct_hu.npy`、`masks.npz`）→ `BnctInput`。

    射源圓盤 ＝ 開口：中心在皮膚入射點往射源退 `gap_mm`、直徑 `aperture_mm`（通量不變、粒子數照面積縮放）。
    輸運放的硼 ＝ 計畫用的血硼（`boron.planning_ppm`），所有組織一樣（近似：腫瘤實際較高，通量壓低差一點）。"""
    d = Path(input_dir)
    doc = json.loads((d / "input.json").read_text(encoding="utf-8"))
    grid = Grid.from_wire(doc["grid"])
    plan = doc["plan"]
    beam = plan["beam"]
    u = np.asarray(beam["direction_lps"], dtype=np.float64)
    u = u / np.linalg.norm(u)
    entry = np.asarray(beam["entry_lps"], dtype=np.float64)
    gap = float(beam.get("gap_mm") or 0.0)
    centre = entry - max(gap, 1.0) * u
    src = builtin(str(plan.get("source_id") or DEMO_ID))
    if beam.get("aperture_mm"):
        src = src.with_aperture(float(beam["aperture_mm"]))
    hu = np.load(d / "ct_hu.npy")
    shape = tuple(int(v) for v in reversed(grid.size))
    if hu.shape != shape:
        raise ValueError(f"ct_hu shape {hu.shape} does not match the calculation grid {shape}")
    overrides: list[dict[str, Any]] = []
    ov = np.zeros(shape, dtype=np.uint8)
    masks_path = d / "masks.npz"
    if masks_path.exists():
        with np.load(masks_path) as z:
            masks = {k: np.asarray(z[k], dtype=bool) for k in z.files}
        by_tissue: dict[str, list[str]] = {}
        for s in doc.get("structures") or []:
            if s.get("structure_id") in masks:
                by_tissue.setdefault(str(s.get("tissue") or "normal"), []).append(s["structure_id"])
        for tissue in TISSUE_PRIORITY:
            comp = materials.TISSUE_CLASS_COMPOSITION.get(tissue)
            code = 0
            if comp is not None and by_tissue.get(tissue):
                overrides.append({"tissue": comp})
                code = len(overrides)
            for sid in by_tissue.get(tissue, []):
                ov[masks[sid]] = code
    hist = plan.get("histories") or os.environ.get("RTGAIA_BNCT_HISTORIES") or DEFAULT_HISTORIES
    return BnctInput(
        ct_hu=hu, ct_grid=grid, dose_grid=grid, aperture_centre_lps_mm=tuple(float(v) for v in centre),  # type: ignore[arg-type]
        direction_lps=tuple(float(v) for v in u),  # type: ignore[arg-type]
        source=src.to_dict(), transport_boron_ppm=float((plan.get("boron") or {}).get("planning_ppm") or 0.0),
        composition_overrides=overrides, composition_override=ov if overrides else None, histories=int(hist),
        seed=int(plan.get("seed") or 1), meta={"entry_lps": entry.tolist(), "gap_mm": gap,
                                                "aperture_mm": beam.get("aperture_mm")},
    )  # fmt: skip


def run_transport(input_dir: str | Path, out_dir: str | Path, progress: Any = None, *,
                  cache_dir: Path | None = None) -> Components:  # fmt: skip
    """BNCT 計畫工作的輸運：`input_dir` 的計畫 → `out_dir/components.npz` ＋ `meta.json`（每 MU）。
    `progress(百分比 0–100, 訊息)`。"""
    inp = plan_input(input_dir)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    def prog(pct: float, msg: str) -> None:
        if progress is not None:
            progress(pct, msg)

    return compute(inp, out, prog, cache_dir=cache_dir, label=out.parent.name or None)
