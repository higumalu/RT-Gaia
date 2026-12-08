"""物理規格表：質子（3–250 MeV）在物質裡發生的每一個過程，參考引擎與 GPU 引擎各用什麼模型、資料從哪來、
對劑量的意義。基準題（`cases.py`）每一題標明它檢驗哪些過程；`test_physval_spec.py` 保證每個過程至少被一題檢驗、
每個判定都有容許值與理由 —— 「物理完備」是能被檢查的，不是口頭說。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Process:
    key: str
    name: str
    reference: str
    """參考引擎（Geant4 11.4.2）用的模型。"""
    gpu: str
    """GPU 引擎的做法。"""
    data: str
    """資料來源。"""
    relevance: str
    """對劑量的意義。"""
    gpu_done: bool = False
    """GPU 引擎做好了沒（做好並通過該過程的基準題才改成 True）。"""


PROCESSES: tuple[Process, ...] = (
    Process(
        "ionisation",
        "Ionisation energy loss (continuous slowing down)",
        "G4EmStandardPhysics_option4: G4BraggModel (< 2 MeV) + G4BetheBlochModel"
        " (shell, density effect, Barkas, Bloch and Mott corrections)",
        "Restricted stopping power tables (computed by Geant4) × voxel density ÷ reference density;"
        " the energy loss per step is limited",
        "Geant4 G4EMLOW 8.8; water I value 78 eV (ICRU 90, G4_WATER); compounds by Bragg additivity"
        " with ICRU 37 elemental I values",
        "Range and Bragg peak position: 3 eV in the I value is about 1% in range",
    ),
    Process(
        "delta",
        "Delta electrons (ionisation electrons above the threshold)",
        "Produced above the threshold and fully transported (opt4 electron physics; range cut 0.05 mm)",
        "Produced explicitly above the threshold and handed to the existing electron transport",
        "Geant4 (Bhabha/Møller maximum energy transfer for heavy charged particles)",
        "Moves a small part of the energy from the track to within a few millimetres: peak shape, interfaces",
    ),
    Process(
        "straggling",
        "Energy loss fluctuations (range straggling)",
        "G4UniversalFluctuation (opt4 uses an Urban/Bohr–Vavilov mix for protons)",
        "Mainly Bohr Gaussian, with a non-Gaussian correction in thin layers",
        "Geant4",
        "Distal fall-off (R80–R20), peak width",
    ),
    Process(
        "mcs",
        "Multiple Coulomb scattering",
        "G4WentzelVIModel + G4eCoulombScatteringModel (single scattering at large angles)",
        "Mixed: accumulated small-angle deflection + single large-angle scattering (as for electrons)",
        "Geant4 (Wentzel screening, nuclear size)",
        "Lateral penumbra, spot size with depth, peak degradation behind interfaces",
    ),
    Process(
        "nuclear_elastic",
        "Nuclear elastic scattering (including p–p)",
        "G4HadronElasticPhysicsHP (G4ChipsElastic/G4BGG cross sections, G4DiffuseElastic etc.)",
        "Cross section tables + angular distribution tables; recoil nuclei deposit locally",
        "Geant4 G4PARTICLEXS 4.2",
        "Spot halo (protons scattered to large angles)",
    ),
    Process(
        "nuclear_inelastic",
        "Nuclear inelastic reactions",
        "QGSP_BIC_HP: G4BinaryCascade + precompound + de-excitation; cross sections G4BGGNucleonInelasticXS",
        "Nuclear event bank: Geant4 thin-target reactions per element × energy; the GPU samples events",
        "Geant4 G4PARTICLEXS 4.2, G4ENSDFSTATE, PhotonEvaporation",
        "Primary proton loss (about 1%/cm of water at high energy), halo, secondary particle dose;"
        " peak-to-plateau ratio",
    ),
    Process(
        "secondary_ions",
        "Secondary light ions (d, t, ³He, α) and recoil nuclei",
        "Full transport (G4IonPhysics, ion BIC)",
        "Transported by the same charged particle kernel with tables by (Z, A); heavy recoils deposit locally",
        "Geant4",
        "Local, high-LET dose near nuclear reactions",
    ),
    Process(
        "neutrons",
        "Neutrons",
        "HP transport (G4NDL 4.7.1, < 20 MeV)",
        "First version only books the energy they carry away; transport is optional later",
        "Geant4 G4NDL 4.7.1",
        "In-field dose < 1%; out-of-field dose is a separate case",
    ),
    Process(
        "activation",
        "Radioactive decay of activation products (delayed)",
        "G4RadioactiveDecay (built into QGSP_BIC_HP; off by default in the reference engine, measurable with decay on)",
        "Not modelled: the dose at irradiation does not include decays minutes later"
        " (¹⁵O 2 min, ¹¹C 20 min, ¹³N 10 min)",
        "Geant4 RadioactiveDecay 6.1.2",
        "About 0.1% of the incident energy for 150 MeV in water (positron annihilation + neutrinos),"
        " spread out and delayed; useful later for PET range verification",
    ),
    Process(
        "gammas",
        "Prompt gammas (de-excitation)",
        "Full transport (opt4)",
        "Handed to the existing photon transport",
        "Geant4 PhotonEvaporation 6.1.2",
        "Very small dose; useful later for range verification (prompt gamma)",
    ),
)

PROCESS_KEYS = frozenset(p.key for p in PROCESSES)


def by_key(key: str) -> Process:
    for p in PROCESSES:
        if p.key == key:
            return p
    raise KeyError(key)
