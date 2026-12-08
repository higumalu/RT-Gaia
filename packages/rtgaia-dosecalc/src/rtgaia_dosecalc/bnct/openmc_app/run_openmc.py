"""在 OpenMC 容器裡執行（openmc/openmc 映像，MIT）：`python3 run_openmc.py <工作目錄>`。

讀 `<工作目錄>/job.json`、`index.npy`，建同一個體素假體（RectLattice）、同一個圓盤射源，跑固定源的中子＋光子耦合輸運，
計分寫到 `<工作目錄>/out.npz`。也可以 `python3 run_openmc.py --prepare <資料目錄>`：用 NJOY 從 ENDF/B-VIII.0 的
原始檔產生水的 S(α,β)（c_H_in_H2O）並寫 cross_sections.xml。

這支程式只在容器裡跑，RT-Gaia 的程式不 import OpenMC（授權與相依性都留在容器那一邊）。
"""

from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

import numpy as np
import openmc
import openmc.data

THERMAL_EV = 0.5
EPI_EV = 1e4


def prepare(data: Path) -> None:
    src = data / "endf"
    out = data / "neutron" / "c_H_in_H2O.h5"
    if not out.exists():
        ts = openmc.data.ThermalScattering.from_njoy(str(src / "n-001_H_001.endf"), str(src / "tsl-HinH2O.endf"),
                                                     temperatures=[293.6], stdout=False)  # fmt: skip
        ts.export_to_hdf5(str(out))
    lib = openmc.data.DataLibrary()
    for kind in ("neutron", "photon"):
        for p in sorted((data / kind).glob("*.h5")):
            lib.register_file(str(p))
    lib.export_to_xml(str(data / "cross_sections.xml"))
    print("prepared", len(lib.libraries), "libraries")


def run(work: Path) -> None:
    job = json.loads((work / "job.json").read_text())
    openmc.config["cross_sections"] = job["cross_sections"]
    index = np.load(work / "index.npy")
    nz, ny, nx = index.shape
    dz, dy, dx = (v / 10.0 for v in job["spacing_mm"])  # cm

    mats = []
    for k, m in enumerate(job["materials"]):
        mat = openmc.Material(material_id=k + 1, name=m["name"])
        comp = m["composition"]
        if not comp:
            mat.add_nuclide("H1", 1e-30)
            mat.set_density("g/cm3", 1e-30)
        else:
            for el, w in comp:
                if el == "B10":
                    mat.add_nuclide("B10", w, "wo")
                else:
                    mat.add_element(el, w, "wo")
            mat.set_density("g/cm3", m["density"])
            if "H" in dict(comp) and job["thermal"]:
                mat.add_s_alpha_beta("c_H_in_H2O")
        mats.append(mat)
    air = openmc.Material(name="air")
    for el, w in job["air"]:
        air.add_element(el, w, "wo")
    air.set_density("g/cm3", 0.0012048)
    materials = openmc.Materials([*mats, air])

    univ = [openmc.Universe(cells=[openmc.Cell(fill=m)]) for m in mats]
    lat = openmc.RectLattice()
    lat.lower_left = (0.0, 0.0, 0.0)
    lat.pitch = (dx, dy, dz)
    # OpenMC 的 RectLattice：universes[k][j][i]，k 沿 z 往上、j 沿 y「由上往下」
    lat.universes = [[[univ[int(index[k, j, i])] for i in range(nx)] for j in reversed(range(ny))] for k in range(nz)]
    box = openmc.model.RectangularParallelepiped(0.0, nx * dx, 0.0, ny * dy, 0.0, nz * dz)
    w = job["world_half_mm"] / 10.0
    outer = openmc.model.RectangularParallelepiped(-w, w, -w, w, -w, w, boundary_type="vacuum")
    phantom = openmc.Cell(fill=lat, region=-box)
    world = openmc.Cell(fill=air, region=-outer & +box)
    geometry = openmc.Geometry([phantom, world])

    src = job["source"]
    cx, cy, cz = (v / 10.0 for v in src["centre_mm"])
    if [round(v, 9) for v in src["axis"]] != [0.0, 0.0, 1.0]:
        raise SystemExit("OpenMC cross-check supports beams along +z only")
    space = openmc.stats.CylindricalIndependent(
        r=openmc.stats.PowerLaw(0.0, src["radius_mm"] / 10.0, 1), phi=openmc.stats.Uniform(0.0, 2 * math.pi),
        z=openmc.stats.Discrete([0.0], [1.0]), origin=(cx, cy, cz))  # fmt: skip
    sources = []
    total = sum(c["rate_per_s"] for c in src["components"])
    for c in src["components"]:
        e = np.asarray(c["e_edges_mev"]) * 1e6
        p = np.asarray(c["e_prob"], dtype=float)
        dens = np.append(p / np.diff(e), 0.0)
        mu = np.asarray(c["mu_edges"])
        q = np.asarray(c["mu_prob"], dtype=float)
        mdens = np.append(q / np.diff(mu), 0.0)
        angle = openmc.stats.PolarAzimuthal(mu=openmc.stats.Tabular(mu, mdens, "histogram"),
                                            phi=openmc.stats.Uniform(0.0, 2 * math.pi),
                                            reference_uvw=(0, 0, 1))  # fmt: skip
        sources.append(openmc.IndependentSource(
            space=space, angle=angle, energy=openmc.stats.Tabular(e, dens, "histogram"),
            particle="photon" if c["particle"] == "gamma" else "neutron",
            strength=c["rate_per_s"] / total))  # fmt: skip

    mesh = openmc.RegularMesh()
    mesh.lower_left = (0.0, 0.0, 0.0)
    mesh.upper_right = (nx * dx, ny * dy, nz * dz)
    mesh.dimension = (nx, ny, nz)
    mf = openmc.MeshFilter(mesh)
    t_flux = openmc.Tally(name="flux")
    t_flux.filters = [mf, openmc.ParticleFilter(["neutron"]), openmc.EnergyFilter([1e-5, THERMAL_EV, EPI_EV, 2e7])]
    t_flux.scores = ["flux"]
    t_rx = openmc.Tally(name="reactions")
    t_rx.filters = [mf]
    t_rx.nuclides = ["B10", "N14"]
    t_rx.scores = ["(n,a)", "(n,p)"]
    # 中子：track-length 的 heating（NJOY 的 kerma）；光子：類比估計（實際沉積的能量 —— NNDC 光子資料的
    # track-length heating 不完整，實測少了三個數量級以上）
    t_heat = openmc.Tally(name="heating")
    t_heat.filters = [mf, openmc.ParticleFilter(["neutron"])]
    t_heat.scores = ["heating"]
    t_pheat = openmc.Tally(name="photon_heating")
    t_pheat.filters = [mf, openmc.ParticleFilter(["photon", "electron", "positron"])]
    t_pheat.scores = ["heating"]
    t_pheat.estimator = "analog"
    t_glob = openmc.Tally(name="global")
    t_glob.nuclides = ["H1"]
    t_glob.scores = ["(n,gamma)"]
    tallies = openmc.Tallies([t_flux, t_rx, t_heat, t_pheat, t_glob])

    settings = openmc.Settings()
    settings.run_mode = "fixed source"
    settings.batches = job["batches"]
    settings.particles = job["per_batch"]
    settings.photon_transport = True
    settings.electron_treatment = "ttb"
    settings.source = sources
    settings.seed = job["seed"]
    settings.temperature = {"default": 293.6, "method": "nearest", "tolerance": 1000}
    settings.output = {"tallies": False}

    model = openmc.Model(geometry, materials, settings, tallies)
    t0 = time.time()
    sp_path = model.run(cwd=str(work), threads=job["threads"], output=False)
    secs = time.time() - t0
    with openmc.StatePoint(sp_path) as sp:
        def grab(name: str) -> tuple[np.ndarray, np.ndarray]:
            t = sp.get_tally(name=name)
            return t.mean.copy(), t.std_dev.copy()

        flux, flux_sd = grab("flux")
        rx, rx_sd = grab("reactions")
        heat, heat_sd = grab("heating")
        pheat, pheat_sd = grab("photon_heating")
        glob, _ = grab("global")
        n_part = sp.n_particles * sp.n_batches
    shp = (nz, ny, nx)

    def mesh_arr(a: np.ndarray, sub: int, nsub: int) -> np.ndarray:
        # 網格計分的順序：x 最快、然後 y、z
        return a.reshape(nz * ny * nx, nsub)[:, sub].reshape(shp)

    out = {}
    for g, name in enumerate(("thermal", "epithermal", "fast")):
        out[f"flux_{name}"] = mesh_arr(flux, g, 3)
        out[f"flux_{name}_sd"] = mesh_arr(flux_sd, g, 3)
    rx = rx.reshape(nz * ny * nx, 2, 2)
    rx_sd = rx_sd.reshape(nz * ny * nx, 2, 2)
    out["rate_b10_n_alpha"] = rx[:, 0, 0].reshape(shp)
    out["rate_b10_n_alpha_sd"] = rx_sd[:, 0, 0].reshape(shp)
    out["rate_n14_n_p"] = rx[:, 1, 1].reshape(shp)
    out["rate_n14_n_p_sd"] = rx_sd[:, 1, 1].reshape(shp)
    out["heating_neutron_ev"] = heat.reshape(shp)
    out["heating_neutron_ev_sd"] = heat_sd.reshape(shp)
    ph = pheat.reshape(nz * ny * nx, 3)
    out["heating_photon_ev"] = ph.sum(axis=1).reshape(shp)
    out["heating_photon_ev_sd"] = np.sqrt((pheat_sd.reshape(nz * ny * nx, 3) ** 2).sum(axis=1)).reshape(shp)
    meta = {"openmc": openmc.__version__, "seconds": secs, "histories": int(n_part),
            "h_captures_per_history": float(glob.ravel()[0]), "library": job.get("library", "")}  # fmt: skip
    np.savez_compressed(work / "out.npz", __meta__=np.frombuffer(json.dumps(meta).encode(), dtype=np.uint8), **out)


if __name__ == "__main__":
    if sys.argv[1] == "--prepare":
        prepare(Path(sys.argv[2]))
    else:
        run(Path(sys.argv[1]))
