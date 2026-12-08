"""NIST PSTAR（質子的阻擋本領與 CSDA 射程）：物理資料表的 L0 檢查用。

資料是 NIST Standard Reference Data（有版權），不進 repo：放在 `<validation-data>/pstar/<材質>.csv`
（`.rtgaia/validation-data/README.md` 寫了來源與取得日期）。注意 PSTAR 的水 I ＝ 75 eV，Geant4 的 G4_WATER 是 78 eV。
"""

from __future__ import annotations

import csv
from pathlib import Path

import numpy as np

from . import validation_data_dir

MATERIALS = ("water", "pmma", "bone_cortical_icrp", "air", "titanium", "aluminum", "adipose_icrp")
I_VALUE_EV = {"water": 75.0}
"""PSTAR 用的 I 值（只列跟 Geant4 不同、比對時要考慮的）。"""


def path(material: str, root: Path | None = None) -> Path:
    return (root or validation_data_dir()) / "pstar" / f"{material}.csv"


def available(material: str = "water", root: Path | None = None) -> bool:
    return path(material, root).is_file()


def load(material: str, root: Path | None = None) -> dict[str, np.ndarray]:
    """→ `energy_mev`、`electronic`、`nuclear`、`total`（MeV cm²/g）、`csda`、`projected`（g/cm²）。"""
    with path(material, root).open(encoding="utf-8") as f:
        rows = list(csv.reader(line for line in f if not line.startswith("#")))
    head, data = rows[0], np.array([[float(v) for v in r] for r in rows[1:]])
    names = {
        "energy_mev": "energy_mev",
        "electronic_mev_cm2_g": "electronic",
        "nuclear_mev_cm2_g": "nuclear",
        "total_mev_cm2_g": "total",
        "csda_g_cm2": "csda",
        "projected_g_cm2": "projected",
        "detour": "detour",
    }
    return {names[h]: data[:, i] for i, h in enumerate(head)}
