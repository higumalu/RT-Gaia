"""BNCT 的材質：元素組成（質量分率）＋ 密度。

BNCT 要的是**元素**：H 決定熱化與快中子劑量、N 決定氮劑量、Cl 有捕獲 γ。CT 推不準 N（Schneider 法對 N 的不確定度
約 3 個百分點，腦的 N 才 2.2%），所以組織最好依結構指定（ICRU 46）；沒有指定的地方用 CT 的 Schneider 25 段組成。

* ICRU 46 的成人腦、皮膚、顱骨：Goorley 2002 修改的 Snyder 頭假體用的組成（表 I）。
* 輸運時可以放入硼（`with_boron`，¹⁰B 的質量分率；計畫濃度）：影響通量壓低（約 0.5%／ppm）。硼劑量另外按每 ppm
  計分，跟輸運放了多少硼無關（照射當天的濃度在後處理乘）。
"""

from __future__ import annotations

from dataclasses import dataclass

WATER = {"H": 0.111894, "O": 0.888106}
ICRU46_BRAIN = {"H": 0.107, "C": 0.145, "N": 0.022, "O": 0.712, "Na": 0.002, "P": 0.004, "S": 0.002, "Cl": 0.003,
                "K": 0.003}  # fmt: skip
ICRU46_SKIN = {"H": 0.100, "C": 0.204, "N": 0.042, "O": 0.645, "Na": 0.002, "P": 0.001, "S": 0.002, "Cl": 0.003,
               "K": 0.001}  # fmt: skip
ICRU46_SKULL = {"H": 0.050, "C": 0.212, "N": 0.040, "O": 0.435, "Na": 0.001, "Mg": 0.002, "P": 0.081, "S": 0.003,
                "Ca": 0.176}  # fmt: skip
ICRU46_BLOOD = {"H": 0.102, "C": 0.110, "N": 0.033, "O": 0.745, "Na": 0.001, "P": 0.001, "S": 0.002, "Cl": 0.003,
                "K": 0.002, "Fe": 0.001}  # fmt: skip
ICRU46_SOFT_TISSUE = {"H": 0.105, "C": 0.256, "N": 0.027, "O": 0.602, "Na": 0.001, "P": 0.002, "S": 0.003,
                      "Cl": 0.002, "K": 0.002}  # fmt: skip
AIR = {"C": 0.000124, "N": 0.755268, "O": 0.231781, "Ar": 0.012827}

TISSUES: dict[str, tuple[dict[str, float], float]] = {
    "water": (WATER, 1.0),
    "brain": (ICRU46_BRAIN, 1.04),
    "skin": (ICRU46_SKIN, 1.09),
    "skull": (ICRU46_SKULL, 1.61),
    "air": (AIR, 0.0012048),
    "blood": (ICRU46_BLOOD, 1.06),
    "soft_tissue": (ICRU46_SOFT_TISSUE, 1.03),
}
"""內建的組成與參考密度（g/cm³）。"""

TISSUE_CLASS_COMPOSITION = {"brain": "brain", "skin": "skin", "blood": "blood", "mucosa": "soft_tissue"}
"""後處理的組織類別 → 輸運用的組成（密度仍用 CT 的）。黏膜沒有 ICRU 46 的專門組成，用成人軟組織（假設）；
腫瘤與「一般」不覆寫，用 CT 的 Schneider 組成。"""


@dataclass(frozen=True)
class Material:
    name: str
    density: float
    """g/cm³。"""
    composition: tuple[tuple[str, float], ...]
    """(元素, 質量分率)；"B10" ＝ ¹⁰B。空的 ＝ 真空。"""

    @property
    def fractions(self) -> dict[str, float]:
        return dict(self.composition)

    @property
    def nitrogen_fraction(self) -> float:
        return float(self.fractions.get("N", 0.0))

    def composition_key(self) -> tuple[tuple[str, float], ...]:
        """kerma 表的鍵：同組成（不論密度、硼）共用一組係數。"""
        return tuple((e, round(w, 9)) for e, w in self.composition if e != "B10")

    def line(self, kerma_row: int) -> str:
        comp = " ".join(f"{e} {w:.9g}" for e, w in self.composition)
        return f"material {self.name} {self.density:.6g} {kerma_row} {len(self.composition)} {comp}".rstrip()


def tissue(name: str, density: float | None = None, boron_ppm: float = 0.0) -> Material:
    comp, rho = TISSUES[name]
    return with_boron(Material(name, density if density is not None else rho, tuple(comp.items())), boron_ppm)


def with_boron(m: Material, ppm: float) -> Material:
    """把 ¹⁰B（ppm ＝ µg/g）加進材質：其他元素等比例縮小，總和仍是 1。"""
    if ppm <= 0 or not m.composition:
        return m
    w = ppm * 1e-6
    comp = tuple((e, f * (1.0 - w)) for e, f in m.composition if e != "B10") + (("B10", w),)
    return Material(m.name, m.density, comp)


def vacuum(name: str = "vacuum") -> Material:
    return Material(name, 0.0, ())
