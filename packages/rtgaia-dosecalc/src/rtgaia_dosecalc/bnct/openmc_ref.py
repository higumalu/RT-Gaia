"""第二個獨立引擎：OpenMC（MIT 授權）＋ ENDF/B-VIII.0，只做驗證，不進日常計算。

跟 Geant4 參考引擎（JEFF-3.3 的 G4NDL）用**不同的程式與不同的評價資料**：兩者的差 ＝ 「資料＋實作帶」。OpenMC 在自己的
容器裡跑（`openmc/openmc` 映像，`RTGAIA_OPENMC_IMAGE`），RT-Gaia 不 import 它；這裡只寫輸入、讀輸出。

同一題：同一個體素假體（RectLattice，每個材質一個 universe）、同一個射源描述（能量與 μ 都是格內均勻的直方圖、
圓盤上均勻；只支援 +z 方向的射束）、同樣的網格計分。分量的算法（每個都用 OpenMC 自己的截面）：

* 硼（每 ppm）：材質裡放微量 ¹⁰B（輸運的硼濃度；0 ppm 時放 1e-3 ppm，對通量沒有影響），計分 ¹⁰B(n,α) 的反應率，
  × 局部能量（Q − 0.937·0.4776 MeV ＋ 熱中子能量可忽略）÷ 濃度 ÷ 質量。
* 氮：¹⁴N(n,p) 反應率 × 0.626 MeV ÷ 質量。
* 快中子：中子的 heating（NJOY 的 kerma，開光子輸運時不含 γ 的能量）減掉 ¹⁰B 與 ¹⁴N 那兩項。
* 光子：光子的 heating（電子用 thick-target bremsstrahlung 近似，局部沉積）。
* 通量：三個能群（< 0.5 eV、0.5 eV–10 keV、> 10 keV）。

資料：`RTGAIA_OPENMC_DATA`（預設 `.rtgaia/tools/openmc-data/endfb80-nndc`）放 OpenMC 的 HDF5（openmc-data-storage 的
ENDF-B-VIII.0-NNDC，只取 BNCT 用得到的核種與光子資料），水的 S(α,β) 由 `prepare_data()` 用容器裡的 NJOY 從 NNDC 的
ENDF/B-VIII.0 原始檔（`endf/n-001_H_001.endf`、`endf/tsl-HinH2O.endf`）產生。資料不進 repo。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

from . import g4run, kerma, materials
from .g4run import BnctSim, Placement, VoxelPhantom
from .source import BeamSource

IMAGE = os.environ.get("RTGAIA_OPENMC_IMAGE", "openmc/openmc:v0.16.0")
APP_DIR = Path(__file__).parent / "openmc_app"
VERSION = 1
LIBRARY = "ENDF/B-VIII.0 (NNDC HDF5; water S(a,b) from NJOY)"
TRACE_PPM = 1e-3
N14_Q_MEV = 0.62587
B10_LOCAL_MEV = 2.78952 - kerma.B10_EXCITED_FRACTION * kerma.LI7_GAMMA_MEV
EV_TO_J = 1.602176634e-19


def data_dir() -> Path:
    if os.environ.get("RTGAIA_OPENMC_DATA"):
        return Path(os.environ["RTGAIA_OPENMC_DATA"])
    return Path(__file__).resolve().parents[5] / ".rtgaia" / "tools" / "openmc-data" / "endfb80-nndc"


def status() -> dict[str, Any]:
    if shutil.which("docker") is None:
        return {"ready": False, "reason": "no docker"}
    r = subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        return {"ready": False, "reason": f"no OpenMC image {IMAGE}"}
    d = data_dir()
    if not (d / "neutron" / "H1.h5").exists():
        return {"ready": False, "reason": f"no OpenMC nuclear data in {d}"}
    if not (d / "cross_sections.xml").exists() and not (d / "endf" / "tsl-HinH2O.endf").exists():
        return {"ready": False, "reason": f"no water S(a,b) source files in {d / 'endf'}"}
    return {"ready": True, "reason": "", "image": IMAGE}


def _docker(mounts: list[tuple[Path, str, str]], args: list[str], timeout: float, threads: int) -> str:
    cmd = ["docker", "run", "--rm", "--user", f"{os.getuid()}:{os.getgid()}", "-e", f"OMP_NUM_THREADS={threads}",
           "-e", "HOME=/tmp", "--entrypoint", "/usr/bin/env"]  # fmt: skip
    for host, ctr, mode in mounts:
        cmd += ["-v", f"{host}:{ctr}:{mode}"]
    # 映像預設的 OPENMC_CROSS_SECTIONS 指到 /root（非 root 使用者讀不到）：拿掉，資料由 job.json 指定
    cmd += [IMAGE, "-u", "OPENMC_CROSS_SECTIONS", "/openmc_venv/bin/python3", "/app/run_openmc.py", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"OpenMC failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-2000:]}")
    return proc.stdout


def prepare_data() -> Path:
    """第一次用：產生水的 S(α,β) 與 cross_sections.xml（已經有就跳過）。"""
    d = data_dir()
    xml = d / "cross_sections.xml"
    if xml.exists() and (d / "neutron" / "c_H_in_H2O.h5").exists():
        return xml
    with open(d / ".prepare.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not (xml.exists() and (d / "neutron" / "c_H_in_H2O.h5").exists()):
            _docker([(APP_DIR, "/app", "ro"), (d, "/data", "rw")], ["--prepare", "/data"], timeout=3600, threads=1)
    return xml


def simulate(
    phantom: VoxelPhantom,
    source: BeamSource,
    place: Placement,
    histories: int,
    seed: int,
    *,
    cache_dir: Path,
    batches: int = 10,
    thermal: bool = True,
    transport_ppm: float = 0.0,
    nthreads: int | None = None,
) -> BnctSim:
    """跑 OpenMC（有快取就讀）→ 跟 Geant4 同一個格式的 `BnctSim`（每個射源粒子；沒有直接沉積法的量）。

    `transport_ppm`：假體材質裡已經放的 ¹⁰B（`materials.with_boron`）；0 時另外放微量給計分用。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    xml = prepare_data()
    per = max(1, histories // batches)
    app = hashlib.sha256((APP_DIR / "run_openmc.py").read_bytes()).hexdigest()[:16]
    doc = {"v": VERSION, "app": app, "image": IMAGE, "phantom": phantom.digest(), "source": source.digest_doc(),
           "place": [place.centre_mm, place.axis], "n": per * batches, "seed": seed, "thermal": thermal,
           "ppm": transport_ppm}  # fmt: skip
    key = hashlib.sha256(json.dumps(doc, sort_keys=True, default=str).encode()).hexdigest()[:16]
    path = cache_dir / f"openmc-{key}.npz"
    if path.exists():
        return BnctSim.from_npz(path)
    trace = transport_ppm if transport_ppm > 0 else TRACE_PPM
    mats = []
    for m in phantom.materials:
        mm = m if transport_ppm > 0 or not m.composition else materials.with_boron(m, TRACE_PPM)
        mats.append({"name": m.name, "density": m.density, "composition": [list(c) for c in mm.composition]})
    with tempfile.TemporaryDirectory(prefix="openmc-run-", dir=cache_dir) as td:
        work = Path(td)
        np.save(work / "index.npy", phantom.index.astype(np.int32))
        job = {
            "cross_sections": "/data/cross_sections.xml", "spacing_mm": list(phantom.spacing), "materials": mats,
            "air": list(materials.AIR.items()), "thermal": thermal, "batches": batches, "per_batch": per,
            "seed": seed, "threads": nthreads or g4run.threads(), "library": LIBRARY,
            "world_half_mm": g4run.world_half_mm(phantom, place, source),
            "source": {"centre_mm": list(place.centre_mm), "axis": list(place.axis), "radius_mm": source.radius_mm,
                       "components": [vars(c) for c in source.components]},
        }  # fmt: skip
        (work / "job.json").write_text(json.dumps(job), encoding="utf-8")
        _docker([(APP_DIR, "/app", "ro"), (xml.parent, "/data", "ro"), (work, "/w", "rw")], ["/w"],
                timeout=48 * 3600, threads=job["threads"])  # fmt: skip
        result = _read(work / "out.npz", phantom, trace, source)
    result.to_npz(path)
    return result


def _read(path: Path, phantom: VoxelPhantom, trace_ppm: float, source: BeamSource) -> BnctSim:
    with np.load(path) as z:
        meta = json.loads(bytes(z["__meta__"]).decode())
        a = {k: z[k] for k in z.files if k != "__meta__"}
    # OpenMC 的計分是每個「單位強度」的射源粒子（各成分的 strength 歸一）：已經是每個射源粒子
    vol = phantom.voxel_volume_cm3
    mass_kg = phantom.density() * vol / 1000.0
    to_flux = 1.0 / vol  # 網格的 flux 計分是 track-length（cm）

    def rel(m: np.ndarray, s: np.ndarray) -> np.ndarray:
        with np.errstate(invalid="ignore", divide="ignore"):
            return np.where(m > 0, s / m, np.nan)

    with np.errstate(invalid="ignore", divide="ignore"):
        e_b = a["rate_b10_n_alpha"] * B10_LOCAL_MEV * 1e6  # eV
        e_n = a["rate_n14_n_p"] * N14_Q_MEV * 1e6
        fast_ev = a["heating_neutron_ev"] - e_b - e_n

        def gy(ev: np.ndarray) -> np.ndarray:
            return np.where(mass_kg > 0, ev * EV_TO_J / mass_kg, 0.0)

        boron = gy(e_b) / trace_ppm
        sim = BnctSim(
            boron_gy_per_ppm=boron, nitrogen_gy=gy(e_n), fast_gy=gy(fast_ev), photon_gy=gy(a["heating_photon_ev"]),
            thermal_flux=a["flux_thermal"] * to_flux, epithermal_flux=a["flux_epithermal"] * to_flux,
            fast_flux=a["flux_fast"] * to_flux,
            sd={"boron": rel(a["rate_b10_n_alpha"], a["rate_b10_n_alpha_sd"]),
                "nitrogen": rel(a["rate_n14_n_p"], a["rate_n14_n_p_sd"]),
                "fast": rel(fast_ev, a["heating_neutron_ev_sd"]),
                "photon": rel(a["heating_photon_ev"], a["heating_photon_ev_sd"]),
                "thermal_flux": rel(a["flux_thermal"], a["flux_thermal_sd"]),
                "epithermal_flux": rel(a["flux_epithermal"], a["flux_epithermal_sd"]),
                "fast_flux": rel(a["flux_fast"], a["flux_fast_sd"])},
            direct={}, budget={}, histories=int(meta["histories"]), seconds=float(meta["seconds"]),
            meta={"engine": "openmc", "openmc": meta["openmc"], "library": meta.get("library", LIBRARY),
                  "image": IMAGE, "h_captures_per_history": meta["h_captures_per_history"], "source_id": source.id},
        )  # fmt: skip
    return sim
