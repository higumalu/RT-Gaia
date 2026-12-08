"""ICCR 2000 Monte Carlo 比對題（Rogers & Mohan, "Questions for comparison of clinical Monte Carlo codes"）。

https://people.physics.carleton.ca/~drogers/pubs/papers/iccr00/iccr00.html 的檔案（放在 `iccr2000/`）：
* `nrc_18mv.ensrc`：NRC 用 BEAM 算的 Varian Clinac 2100 18 MV 能譜（EGS ensrc 格式，250 keV 一格）
* `iccr_18mv_dd.xvgr`、`iccr_20mev_dd.xvgr`：EGS4/PRESTA 的中心軸深度劑量（深度 cm、Gy·cm²、68% 不確定度）

題目（兩題相同的設定）：點射源在 SSD 100 cm、假體表面 1.5 × 1.5 cm² 均勻；假體 30.5 × 39.5 × 30 cm，
側向 5 mm、深度 2 mm 的體素，只看中心軸那一排。
* 光子：水 0–3 cm、鋁 3–5、肺（ICRU，0.26 g/cm³）5–12、水 12–30；18 MV 能譜。參考解 ±0.3%。
* 電子：水 0–2 cm、鋁 2–3、肺 3–6、水 6–30；20 MeV 單能電子。

劑量 ／ 入射通量：通量 ＝ 歷史數 ／ 表面射野面積，所以「每個歷史的劑量 × 2.25 cm²」就是 Gy·cm²。
報的是體素材質裡的劑量（跟 EGS4 一樣），不換成水。
比對照論文的建議看「差 ／ 最大劑量」：兩個慢而準的程式之間也有幾個 0.1%。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from . import validation_data_dir

ALUMINIUM = ("aluminium", 2.699, {"Al": 1.0})
"""EGS4 PEGS 的鋁密度。"""
LUNG_ICRU = ("lung_icru", 0.26, {
    "H": 0.103, "C": 0.105, "N": 0.031, "O": 0.749, "Na": 0.002, "P": 0.002, "S": 0.003, "Cl": 0.003, "K": 0.002,
})  # fmt: skip
"""ICRU 44 的成人肺組成，密度照題目的 0.26 g/cm³（MV 光子的劑量幾乎只看密度）。"""
EXTRA = (ALUMINIUM, LUNG_ICRU)
VOXEL_XY_MM = 5.0
VOXEL_Z_MM = 2.0
SHAPE = (150, 79, 61)
"""(nz, ny, nx)：30 cm 深 × 39.5 × 30.5 cm（奇數讓中心軸落在一個體素的正中）。"""
SSD_MM = 1000.0
FIELD_MM = 15.0


@dataclass(frozen=True)
class Case:
    name: str
    particle: str
    layers: tuple[tuple[float, float, str], ...]
    """(起 cm, 止 cm, 材質)：材質是 `water`、`aluminium`、`lung_icru`。"""
    reference: str


PHOTON = Case(
    "photon-18mv", "photon",
    ((0.0, 3.0, "water"), (3.0, 5.0, "aluminium"), (5.0, 12.0, "lung_icru"), (12.0, 30.0, "water")),
    "iccr_18mv_dd.xvgr",
)  # fmt: skip
ELECTRON = Case(
    "electron-20mev", "electron",
    ((0.0, 2.0, "water"), (2.0, 3.0, "aluminium"), (3.0, 6.0, "lung_icru"), (6.0, 30.0, "water")),
    "iccr_20mev_dd.xvgr",
)  # fmt: skip
CASES = {c.name: c for c in (PHOTON, ELECTRON)}


def data_dir(root: Path | None = None) -> Path:
    return (root or validation_data_dir()) / "iccr2000"


def available(root: Path | None = None) -> bool:
    d = data_dir(root)
    return all((d / f).is_file() for f in ("nrc_18mv.ensrc", PHOTON.reference, ELECTRON.reference))


def read_ensrc(path: Path, sub: int = 5) -> tuple[list[float], list[float]]:
    """EGS ensrc 能譜 → 離散能量與權重。第二行：格數、第一格下緣、模式（0 ＝ 每格機率、1 ＝ 每 MeV 機率）；
    之後每行是「這一格的上緣, 值」。每一格切成 `sub` 條等寬的線，讓離散抽樣接近格子裡均勻。"""
    lines = [ln.strip() for ln in path.read_text(encoding="ascii", errors="replace").splitlines() if ln.strip()]
    head = [v for v in lines[1].replace(",", " ").split()]
    nbin, lo, mode = int(float(head[0])), float(head[1]), int(float(head[2]))
    tops, vals = [], []
    for ln in lines[2 : 2 + nbin]:
        a, b = ln.replace(",", " ").split()[:2]
        tops.append(float(a))
        vals.append(float(b))
    energies: list[float] = []
    weights: list[float] = []
    edge = lo
    for top, v in zip(tops, vals, strict=True):
        p = v * (top - edge) if mode == 1 else v
        for k in range(sub):
            energies.append(edge + (top - edge) * (k + 0.5) / sub)
            weights.append(p / sub)
        edge = top
    return energies, weights


def read_xvgr(path: Path) -> np.ndarray:
    """xmgr 的 xydy 點 → (n, 3)：深度 cm、Gy·cm²、1σ。"""
    rows = []
    for ln in path.read_text(encoding="ascii", errors="replace").splitlines():
        parts = ln.split()
        if len(parts) >= 3 and not ln.startswith(("@", "&", "#")):
            rows.append([float(v) for v in parts[:3]])
    return np.asarray(rows, dtype=np.float64)


Vec3 = tuple[float, float, float]


def phantom(case: Case, tb: Any) -> tuple[np.ndarray, np.ndarray, Vec3, Vec3]:
    """(mat, rho, spacing, corner)：射束沿 +z，表面在 z ＝ 0。"""
    from ..gpumc import tables

    index = {"water": tables.WATER}
    names = [m[0] for m in tables.materials(EXTRA)]
    for name, _rho, _c in EXTRA:
        index[name] = names.index(name)
    nz, ny, nx = SHAPE
    mat = np.empty(SHAPE, np.uint8)
    rho = np.empty(SHAPE, np.float32)
    zc = (np.arange(nz) + 0.5) * VOXEL_Z_MM / 10.0
    for lo, hi, name in case.layers:
        sel = (zc >= lo) & (zc < hi)
        mat[sel] = index[name]
        rho[sel] = float(tb.rho_ref[index[name]])
    spacing = (VOXEL_XY_MM, VOXEL_XY_MM, VOXEL_Z_MM)
    corner = (-nx * VOXEL_XY_MM / 2, -ny * VOXEL_XY_MM / 2, 0.0)
    return mat, rho, spacing, corner


def source(case: Case, root: Path | None = None) -> Any:
    from ..gpumc import transport

    if case.particle == "photon":
        energies, weights = read_ensrc(data_dir(root) / "nrc_18mv.ensrc")
    else:
        energies, weights = [20.0], [1.0]
    h = FIELD_MM / 2
    return transport.Source(
        kind="point", origin=(0.0, 0.0, -SSD_MM), direction=(0.0, 0.0, 1.0), ex=(1.0, 0.0, 0.0), ey=(0.0, 1.0, 0.0),
        hx=h, hy=h, sad=SSD_MM, energies_mev=energies, weights=weights, particle=case.particle,
    )  # fmt: skip


def build_tables(cache_dir: Path) -> Any:
    from ..engines import topas
    from ..gpumc import tables

    return tables.build(cache_dir, image=topas.IMAGE, g4data=topas.g4data(), extra=EXTRA)


def run(case: Case, tb: Any, histories: int, *, seed: int = 1, root: Path | None = None) -> dict[str, Any]:
    """模擬一題、跟 EGS4 參考解逐點比；回每個深度的值與每一層的摘要。"""
    from ..gpumc import transport

    mat, rho, spacing, corner = phantom(case, tb)
    res = transport.simulate(tb, mat, rho, spacing, corner, source(case, root), histories, batches=10, seed=seed)
    area_cm2 = (FIELD_MM / 10.0) ** 2
    _nz, ny, nx = SHAPE
    dose = transport.dose_gy_per_history(res.edep_mev[:, ny // 2, nx // 2], rho[:, ny // 2, nx // 2], spacing)
    sig = transport.dose_gy_per_history(res.sigma_mev[:, ny // 2, nx // 2], rho[:, ny // 2, nx // 2], spacing)
    out = _compare(case, dose * area_cm2, sig * area_cm2, root)
    return out | {"histories": res.histories, "seconds": res.seconds, "lost": res.lost}


def _compare(case: Case, ours: np.ndarray, ours_sd: np.ndarray, root: Path | None) -> dict[str, Any]:
    """中心軸每個 2 mm 深度的 Gy·cm²（`ours`）對 EGS4 參考解。"""
    nz = SHAPE[0]
    ref = read_xvgr(data_dir(root) / case.reference)
    z = (np.arange(nz) + 0.5) * VOXEL_Z_MM / 10.0
    idx = np.searchsorted(z, ref[:, 0] - 1e-6)
    ok = (idx < nz) & (np.abs(z[np.minimum(idx, nz - 1)] - ref[:, 0]) < 1e-3)
    ref, idx = ref[ok], idx[ok]
    dmax = float(ref[:, 1].max())
    diff = (ours[idx] - ref[:, 1]) / dmax
    comb = np.sqrt(ours_sd[idx] ** 2 + ref[:, 2] ** 2) / dmax
    layers = []
    for lo, hi, name in case.layers:
        sel = (ref[:, 0] > lo) & (ref[:, 0] < hi)
        if sel.any():
            layers.append({
                "from_cm": lo, "to_cm": hi, "material": name, "points": int(sel.sum()),
                "mean_diff_of_max": float(diff[sel].mean()), "max_abs_diff_of_max": float(np.abs(diff[sel]).max()),
                "mean_ratio": float((ours[idx][sel] / ref[sel, 1]).mean()),
            })  # fmt: skip
    return {
        "case": case.name,
        "depth_cm": ref[:, 0].tolist(), "reference": ref[:, 1].tolist(), "reference_sd": ref[:, 2].tolist(),
        "ours": ours[idx].tolist(), "ours_sd": ours_sd[idx].tolist(), "diff_of_max": diff.tolist(),
        "combined_sd_of_max": comb.tolist(), "dmax_reference": dmax, "layers": layers,
    }  # fmt: skip


PHSP_PARTICLES = 10_000_000
"""給 OpenTOPAS 的 phase-space 檔有幾個粒子（每個 34 bytes）；歷史數超過就重複使用（`PhaseSpaceMultipleUse`）。"""


def write_phase_space(case: Case, path: Path, n: int, *, seed: int = 1, root: Path | None = None) -> None:
    """題目的射源寫成 TOPAS binary phase space（`path`.phsp／.header）：點射源在 SSD 100、表面 1.5 × 1.5 cm² 均勻；
    能譜在每一格裡連續均勻抽樣。OpenTOPAS 的 Beam 射源角度截止只有橢圓，做不出方形的點射源，所以自己產生粒子。"""
    rng = np.random.default_rng(seed)
    if case.particle == "photon":
        e_line, w_line = read_ensrc(data_dir(root) / "nrc_18mv.ensrc", sub=1)
        width = 0.25  # ensrc 每格 250 keV；sub=1 的能量是格子中心
        k = rng.choice(len(e_line), size=n, p=np.asarray(w_line) / np.sum(w_line))
        energy = np.asarray(e_line)[k] + (rng.random(n) - 0.5) * width
        pdg = 22
    else:
        energy, pdg = np.full(n, 20.0), 11
    h = FIELD_MM / 2
    x, y = rng.uniform(-h, h, n), rng.uniform(-h, h, n)  # 表面（z ＝ 0）上的位置，mm
    norm = np.sqrt(x * x + y * y + SSD_MM * SSD_MM)
    rec = np.zeros(n, dtype=[("x", "<f4"), ("y", "<f4"), ("z", "<f4"), ("u", "<f4"), ("v", "<f4"), ("e", "<f4"),
                             ("w", "<f4"), ("pdg", "<i4"), ("neg", "u1"), ("new", "u1")])  # fmt: skip
    rec["x"], rec["y"], rec["z"] = x / 10, y / 10, -1e-4  # cm；表面上方 1 µm（真空）
    rec["u"], rec["v"], rec["e"], rec["w"], rec["pdg"], rec["new"] = x / norm, y / norm, energy, 1.0, pdg, 1
    rec.tofile(path.with_suffix(".phsp"))
    path.with_suffix(".header").write_text(
        "TOPAS Binary Phase Space\n\n"
        f"Number of Original Histories: {n}\nNumber of Original Histories that Reached Phase Space: {n}\n"
        f"Number of Scored Particles: {n}\nNumber of Bytes per Particle: {rec.dtype.itemsize}\n",
        encoding="ascii",
    )


def topas_parameters(case: Case, histories: int, *, seed: int = 1, reuse: int = 1) -> str:
    """同一題的 OpenTOPAS 參數檔（參考引擎）：板子各一個 TsBox；中心軸 5 × 5 mm 的柱子是同材質的子體積，
    沿深度分格計分。"""
    from ..engines import topas

    lung = dict(LUNG_ICRU[2])
    mats = {"water": "G4_WATER", "aluminium": "G4_Al", "lung_icru": "LungICRU"}
    nx, ny = SHAPE[2], SHAPE[1]
    L = [
        f'sv:Ma/LungICRU/Components = {len(lung)} ' + " ".join(f'"{topas.G4_ELEMENT[e]}"' for e in lung),
        f"uv:Ma/LungICRU/Fractions = {len(lung)} " + " ".join(f"{v:g}" for v in lung.values()),
        f"d:Ma/LungICRU/Density = {LUNG_ICRU[1]} g/cm3",
        "d:Ge/World/HLX = 1500 mm", "d:Ge/World/HLY = 1500 mm", "d:Ge/World/HLZ = 1500 mm",
        's:Ge/World/Material = "G4_Galactic"',
        's:So/B/Type = "PhaseSpace"', 's:So/B/Component = "World"', 's:So/B/PhaseSpaceFileName = "iccr"',
        f"i:So/B/PhaseSpaceMultipleUse = {reuse}", 'b:So/B/PhaseSpacePreCheck = "False"',
        f"i:Ts/ShowHistoryCountAtInterval = {max(1000, histories // 20)}",
        topas._common(topas.threads(), seed),
    ]  # fmt: skip
    for k, (lo, hi, name) in enumerate(case.layers):
        hl, zc = (hi - lo) * 5.0, (lo + hi) * 5.0
        L += [
            f's:Ge/Slab{k}/Type = "TsBox"', f's:Ge/Slab{k}/Parent = "World"', f's:Ge/Slab{k}/Material = "{mats[name]}"',
            f"d:Ge/Slab{k}/HLX = {nx * VOXEL_XY_MM / 2} mm", f"d:Ge/Slab{k}/HLY = {ny * VOXEL_XY_MM / 2} mm",
            f"d:Ge/Slab{k}/HLZ = {hl} mm", f"d:Ge/Slab{k}/TransZ = {zc} mm",
            f's:Ge/Col{k}/Type = "TsBox"', f's:Ge/Col{k}/Parent = "Slab{k}"', f's:Ge/Col{k}/Material = "{mats[name]}"',
            f"d:Ge/Col{k}/HLX = {VOXEL_XY_MM / 2} mm", f"d:Ge/Col{k}/HLY = {VOXEL_XY_MM / 2} mm",
            f"d:Ge/Col{k}/HLZ = {hl} mm", f"i:Ge/Col{k}/ZBins = {round((hi - lo) * 10 / VOXEL_Z_MM)}",
            f's:Sc/D{k}/Quantity = "DoseToMedium"', f's:Sc/D{k}/Component = "Col{k}"',
            f's:Sc/D{k}/OutputType = "binary"', f's:Sc/D{k}/OutputFile = "col{k}"',
            f's:Sc/D{k}/IfOutputFileAlreadyExists = "Overwrite"', f'sv:Sc/D{k}/Report = 2 "Sum" "Standard_Deviation"',
        ]  # fmt: skip
    return "\n".join(L) + "\n"


def run_topas(case: Case, workdir: Path, histories: int, *, seed: int = 1, root: Path | None = None) -> dict[str, Any]:
    """OpenTOPAS 跑同一題 → 跟 `run` 一樣的比對結構（`ours` 是 TOPAS）。"""
    import time

    from ..engines import topas

    workdir.mkdir(parents=True, exist_ok=True)
    n = min(histories, PHSP_PARTICLES)
    reuse = max(1, round(histories / n))
    histories = n * reuse
    write_phase_space(case, workdir / "iccr", n, seed=seed, root=root)
    (workdir / "iccr.txt").write_text(topas_parameters(case, histories, seed=seed, reuse=reuse), encoding="utf-8")
    t0 = time.time()
    topas.run_topas(workdir, "iccr.txt", label="benchmark-iccr2000")
    dose, sd = [], []
    for k, (lo, hi, _n) in enumerate(case.layers):
        a = np.fromfile(workdir / f"col{k}.bin", dtype="<f8")
        nb = round((hi - lo) * 10 / VOXEL_Z_MM)
        if a.size != 2 * nb:
            raise RuntimeError(f"OpenTOPAS 輸出大小不對：{a.size} 個值，要 {2 * nb}")
        dose.append(a[0::2])
        sd.append(a[1::2])
    area_cm2 = (FIELD_MM / 10.0) ** 2
    ours = np.concatenate(dose) / histories * area_cm2
    ours_sd = np.concatenate(sd) / np.sqrt(histories) * area_cm2  # TOPAS 的 Standard_Deviation 是每個歷史的
    return _compare(case, ours, ours_sd, root) | {"histories": histories, "seconds": time.time() - t0, "lost": 0}
