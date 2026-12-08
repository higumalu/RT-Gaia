"""近接治療的同位素：半衰期與光子能譜（衰變校正、Monte Carlo 射源用）。

半衰期與能譜線取自 NNDC／ENSDF 的衰變資料（美國政府的公開資料；數值是物理常數）。能譜只列每 100 次衰變
≥ 0.05 個的 γ 與 K 殼層 X 光；L 殼層 X 光（< 15 keV）在不鏽鋼／鈦外殼裡全被吸收，不列。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Isotope:
    name: str
    half_life_days: float
    lines_kev: tuple[tuple[float, float], ...] = ()
    """(能量 keV, 每 100 次衰變的光子數)。"""

    @property
    def mean_life_days(self) -> float:
        return self.half_life_days / math.log(2.0)

    def spectrum_mev(self) -> tuple[list[float], list[float]]:
        """(能量 MeV, 相對機率) —— Monte Carlo 射源用。"""
        if not self.lines_kev:
            raise ValueError(f"{self.name} 沒有能譜資料")
        total = sum(w for _, w in self.lines_kev)
        return [e / 1000.0 for e, _ in self.lines_kev], [w / total for _, w in self.lines_kev]

    def photons_per_decay(self) -> float:
        return sum(w for _, w in self.lines_kev) / 100.0


IR192_LINES = (
    (61.486, 1.20), (63.000, 2.07), (65.122, 2.65), (66.832, 4.53), (71.5, 0.71), (73.6, 0.18), (75.7, 1.55),
    (77.9, 0.43), (136.343, 0.199), (201.311, 0.471), (205.794, 3.34), (283.267, 0.266), (295.957, 28.71),
    (308.455, 29.70), (316.506, 82.86), (374.485, 0.726), (416.469, 0.669), (468.069, 47.84), (484.575, 3.19),
    (489.06, 0.438), (588.581, 4.52), (604.411, 8.20), (612.462, 5.34), (884.537, 0.291), (1061.48, 0.053),
)  # fmt: skip
"""Ir-192：γ（β⁻ 到 Pt-192 95 %、EC 到 Os-192 5 %）與 Os／Pt 的 K X 光。平均（γ）約 0.38 MeV。"""

I125_LINES = ((27.202, 40.6), (27.472, 75.7), (30.98, 20.2), (31.71, 4.4), (35.4925, 6.68))
"""I-125：Te 的 K X 光與 35.5 keV γ。"""

ISOTOPES: dict[str, Isotope] = {
    "Ir-192": Isotope("Ir-192", 73.827, IR192_LINES),
    "I-125": Isotope("I-125", 59.40, I125_LINES),
    "Pd-103": Isotope("Pd-103", 16.991),
    "Cs-131": Isotope("Cs-131", 9.689),
    "Co-60": Isotope("Co-60", 1925.28),
    "Cs-137": Isotope("Cs-137", 10976.0),
    "Yb-169": Isotope("Yb-169", 32.018),
    "Se-75": Isotope("Se-75", 119.78),
}


def normalize_name(text: str) -> str:
    """DICOM 的 SourceIsotopeName 寫法很多（`Ir-192`、`IR192`、`192Ir`、`Iridium-192`）→ `Ir-192` 這種；
    認不得回原字串。"""
    t = "".join(ch for ch in str(text).strip().upper() if ch.isalnum())
    aliases = {"IRIDIUM": "IR", "IODINE": "I", "PALLADIUM": "PD", "CESIUM": "CS", "CAESIUM": "CS", "COBALT": "CO",
               "YTTERBIUM": "YB", "SELENIUM": "SE"}  # fmt: skip
    for long, short in aliases.items():
        t = t.replace(long, short)
    for name in ISOTOPES:
        sym, mass = name.split("-")
        if t in (f"{sym.upper()}{mass}", f"{mass}{sym.upper()}"):
            return name
    return str(text).strip()


def decay_factor(half_life_days: float, from_dt: datetime, to_dt: datetime) -> float:
    """從 `from_dt` 到 `to_dt` 的衰變：A(to)／A(from)（to 早於 from 時 > 1）。"""
    days = (to_dt - from_dt).total_seconds() / 86400.0
    return math.exp(-math.log(2.0) * days / half_life_days)


def effective_hours(half_life_days: float, hours: float | None) -> float:
    """照射期間的衰變：∫₀ᵗ e^{−λs} ds（小時）；`hours` 是 None ＝ 永久植入（到衰變完：平均壽命 τ）。"""
    tau_h = half_life_days * 24.0 / math.log(2.0)
    if hours is None:
        return tau_h
    return tau_h * (1.0 - math.exp(-hours / tau_h))
