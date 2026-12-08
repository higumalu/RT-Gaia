"""BNCT 的生物加權：參數組（CBE、RBE、γ 的權重、預設的組織／血比）與加權劑量、不確定度。

固定加權：D_w ＝ CBE_t · C_t · b ＋ RBE_N · n ＋ RBE_H · h ＋ w_γ · g（單位 Gy-Eq；文獻也寫 Gy(W)、Gy-RBE）。

* CBE 是「以血中濃度定義」的、依藥物與組織而定，而且跟組織／血比要**成組**定義（例：日本的黏膜 CBE 4.9 配黏膜／血
  1.0；芬蘭的黏膜 CBE 2.5 配黏膜／血 2），所以每一組參數都帶自己的預設組織比。
* 同一個「Gy-Eq」數字在不同參數組下不能互換、不能相加：介面與報告一律寫參數組名與各因子。
* 參數組是資料（附來源），不做「調參數去貼某個 TPS」。光子等效劑量（photon iso-effective dose）之後才做。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

from .boron import TISSUES


@dataclass(frozen=True)
class ParameterSet:
    set_id: str
    name: str
    version: str
    drug: str
    rbe_fast: float
    """快中子（氫反衝質子）的 RBE。"""
    rbe_nitrogen: float
    """¹⁴N(n,p) 質子的 RBE。"""
    w_gamma: float
    cbe: dict[str, float | None]
    """每種組織的 CBE（BPA）；None ＝ 這一組沒有定義（用 normal 的值並註明）。"""
    ratios: dict[str, float]
    """預設的組織／血比（腫瘤可以改用 PET 的 T/N）。"""
    sources: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    builtin: bool = True

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)

    def cbe_for(self, tissue: str) -> tuple[float, bool]:
        """(CBE, 是否用了 normal 代替)。"""
        v = self.cbe.get(tissue)
        if v is None:
            return float(self.cbe["normal"] or 1.0), True
        return float(v), False

    def label(self) -> str:
        """報告與 RTDOSE 用的一行描述（IAEA 2023 建議寫明模型與各因子）。"""
        cbe = ", ".join(f"{k} {v:g}" for k, v in self.cbe.items() if v is not None)
        return (f"{self.name} [{self.set_id} v{self.version}]: RBE_H {self.rbe_fast:g}, RBE_N {self.rbe_nitrogen:g}, "
                f"w_gamma {self.w_gamma:g}, CBE ({self.drug}) {cbe}")  # fmt: skip


_FUKUDA = "Fukuda H. Cells 2021;10:2883. doi:10.3390/cells10112883 (CBE summary table, CC BY)"
_IAEA_2023 = "IAEA. Advances in Boron Neutron Capture Therapy. CRCP/BOR/002, Vienna, 2023 (Table 28)"
_CODERRE_1997 = "Coderre JA et al. J Neurooncol 1997;33:141-52. doi:10.1023/a:1005741919442"

BUILTIN_SETS: tuple[ParameterSet, ...] = (
    ParameterSet(
        set_id="taipei-vgh-2023",
        name="Taipei Veterans General 2023",
        version="1",
        drug="BPA",
        rbe_fast=3.2,
        rbe_nitrogen=3.2,
        w_gamma=1.0,
        cbe={"tumour": 3.8, "mucosa": 4.9, "skin": 2.5, "brain": 1.3, "blood": 1.3, "normal": 1.3},
        ratios={"tumour": 3.0, "mucosa": 1.0, "skin": 1.5, "brain": 1.0, "blood": 1.0, "normal": 1.0},
        sources=[
            "Wang LW et al. BNCT followed by image-guided IMRT for locally recurrent head and neck cancer. "
            "Cancers 2023;15:2762. doi:10.3390/cancers15102762 (CC BY)",
            "Wang LW et al. Int J Radiat Oncol Biol Phys 2016;95:396-403. doi:10.1016/j.ijrobp.2016.02.028",
            "Lan TL et al. J Neurooncol 2025;175:879-86. doi:10.1007/s11060-025-05184-w (fixed T/B without PET)",
            _FUKUDA,
        ],
        notes=[
            "Tumour/blood comes from the patient's 18F-FBPA PET T/N; 3.0 is used only when no PET is entered "
            "(fixed ratios of 3 or 2.5 are reported without PET).",
            "Mucosa CBE 4.9 is defined on the blood concentration (mucosa/blood 1.0); skin/blood 1.5 follows BNL.",
            "A photon weight of 0.5 appears in one THOR positioning study (Lee 2018); 1.0 is used here until "
            "confirmed.",
        ],
    ),
    ParameterSet(
        set_id="japan-neucure-jhn002",
        name="Japan NeuCure / JHN002",
        version="1",
        drug="BPA",
        rbe_fast=2.4,
        rbe_nitrogen=2.9,
        w_gamma=1.0,
        cbe={"tumour": 4.0, "mucosa": 4.9, "skin": 2.5, "brain": 1.34, "blood": 1.34, "normal": 1.34},
        ratios={"tumour": 3.5, "mucosa": 1.0, "skin": 1.5, "brain": 1.0, "blood": 1.0, "normal": 1.0},
        sources=[
            "Hirose K et al. J Radiat Res 2022;63:393-401. doi:10.1093/jrr/rrac012",
            "Hirose K et al. Radiother Oncol 2021;155:182-7. doi:10.1016/j.radonc.2020.11.001",
            _IAEA_2023,
        ],
        notes=["Mucosa limit used clinically: maximum 12 Gy-Eq (oral cavity, pharynx, larynx).",
               "Skin/blood 1.5 is assumed (BNL); measured 1.31 +/- 0.22 in melanoma patients (Fukuda 2021)."],
    ),
    ParameterSet(
        set_id="finland-fir1-hn",
        name="Finland FiR 1 head and neck",
        version="1",
        drug="BPA",
        rbe_fast=3.2,
        rbe_nitrogen=3.2,
        w_gamma=1.0,
        cbe={"tumour": 3.8, "mucosa": 2.5, "skin": 2.5, "brain": 1.3, "blood": 1.3, "normal": 1.3},
        ratios={"tumour": 3.5, "mucosa": 2.0, "skin": 1.5, "brain": 1.0, "blood": 1.0, "normal": 1.0},
        sources=[
            "Malkia T et al. Acta Oncol 2025;64:1307-11. doi:10.2340/1651-226X.2025.44039 (CC BY)",
            "Kankaanranta L et al. Int J Radiat Oncol Biol Phys 2012;82:e67-75. doi:10.1016/j.ijrobp.2010.09.057",
            "Koivunoro H. Clinical BNCT dosimetry in Finland (conference slides, Grenoble 2015; mucosa/blood 2)",
        ],
        notes=["Mucosa CBE 2.5 with mucosa/blood 2: about the same per-blood weight as CBE 4.9 with ratio 1.",
               "Skin CBE 2.5 is not given for this set and is taken from BNL."],
    ),
    ParameterSet(
        set_id="bnl-brain",
        name="BNL brain (BPA)",
        version="1",
        drug="BPA",
        rbe_fast=3.2,
        rbe_nitrogen=3.2,
        w_gamma=1.0,
        cbe={"tumour": 3.8, "mucosa": None, "skin": 2.5, "brain": 1.3, "blood": 1.3, "normal": 1.3},
        ratios={"tumour": 3.5, "mucosa": 1.0, "skin": 1.5, "brain": 1.0, "blood": 1.0, "normal": 1.0},
        sources=[_CODERRE_1997, "IAEA-TECDOC-1223. Current Status of Neutron Capture Therapy. Vienna, 2001 (annex)"],
        notes=["No mucosa CBE in this set: mucosa structures use the normal-tissue value (flagged)."],
    ),
)
DEFAULT_SET_ID = "taipei-vgh-2023"


def builtin_sets() -> list[ParameterSet]:
    return list(BUILTIN_SETS)


def find_set(set_id: str | None) -> ParameterSet | None:
    return next((p for p in BUILTIN_SETS if p.set_id == (set_id or DEFAULT_SET_ID)), None)


# ── 加權劑量 ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TissueWeights:
    """一個組織在一組參數下的加權因子；`boron_factor` ＝ CBE × 組織／血比 × 有效血硼（乘在每 ppm 的硼劑量上）。"""

    tissue: str
    cbe: float
    ratio: float
    blood_ppm: float
    rbe_nitrogen: float
    rbe_fast: float
    w_gamma: float

    @property
    def tissue_ppm(self) -> float:
        return self.ratio * self.blood_ppm

    @property
    def boron_factor(self) -> float:
        return self.cbe * self.tissue_ppm


def weights_for(pset: ParameterSet, tissue: str, ratio: float | None, blood_ppm: float) -> TissueWeights:
    if tissue not in TISSUES:
        tissue = "normal"
    cbe, _ = pset.cbe_for(tissue)
    r = pset.ratios.get(tissue, 1.0) if ratio is None else float(ratio)
    return TissueWeights(tissue=tissue, cbe=cbe, ratio=r, blood_ppm=float(blood_ppm), rbe_nitrogen=pset.rbe_nitrogen,
                         rbe_fast=pset.rbe_fast, w_gamma=pset.w_gamma)  # fmt: skip


def weighted_components(
    b: np.ndarray | float, n: np.ndarray | float, h: np.ndarray | float, g: np.ndarray | float, w: TissueWeights,
    monitor: float = 1.0,
) -> dict[str, Any]:  # fmt: skip
    """每個加權分量（Gy-Eq）與總和；`b` 是每 ppm 的硼劑量、`n`、`h`、`g` 是氮、快中子、光子（全部每單位監測量）。"""
    out = {
        "boron": monitor * w.boron_factor * np.asarray(b),
        "nitrogen": monitor * w.rbe_nitrogen * np.asarray(n),
        "fast": monitor * w.rbe_fast * np.asarray(h),
        "photon": monitor * w.w_gamma * np.asarray(g),
    }
    out["total"] = out["boron"] + out["nitrogen"] + out["fast"] + out["photon"]
    return out


# ── 不確定度 ─────────────────────────────────────────────────────────────────

UNCERTAINTY_DEFAULTS: dict[str, float] = {
    "blood_boron": 0.05,
    "blood_boron_method": 0.075,
    "tissue_ratio_tumour": 0.15,
    "tissue_ratio_normal": 0.10,
    "thermal_fluence": 0.05,
    "nitrogen_cross_section": 0.025,
    "fast_neutron": 0.10,
    "photon": 0.05,
    "cbe": 0.20,
    "rbe": 0.20,
}
"""相對不確定度（1σ）的預設值與依據：

* 血硼量測：ICP-AES 日內、日間 CV < 5%（Laakso 2001）；方法之間的系統差 5–10%（Linko 2008）取 7.5%。
* 組織／血比：PET 的 TBR ±10–20%（部分體積）取 15%；正常組織 10%（假設）。
* 熱中子注量 5%、快中子 10%、光子 5%：IAEA 2023 的劑量學目標（1σ）。
* ¹⁴N(n,p) 截面 2.5%（Torres-Sánchez 2023 的新量測 1.809 ± 0.045 b）。
* 生物因子（CBE、RBE）：固定加權對光子等效劑量的差 20–45%，取 20% 當示意；預設不併進物理的不確定度，另外報。
"""


def check_uncertainty(body: Any) -> tuple[dict[str, float], list[str]]:
    out = dict(UNCERTAINTY_DEFAULTS)
    if not body:
        return out, []
    if not isinstance(body, dict):
        return out, ["不確定度的設定格式不對"]
    problems = []
    for k, v in body.items():
        if k not in out:
            problems.append(f"不認得的不確定度項目 {k}")
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            problems.append(f"不確定度 {k} 要是數字")
            continue
        if not 0 <= f <= 2:
            problems.append(f"不確定度 {k} 要在 0–2（比例）")
            continue
        out[k] = f
    return out, problems


def relative_uncertainty(
    parts: dict[str, Any], sd: dict[str, Any], u: dict[str, float], *, tumour: bool, biological: bool = False,
) -> Any:  # fmt: skip
    """加權劑量的相對不確定度（1σ）：各分量互相獨立、平方和。

    * 硼：統計（硼分量的 MC σ）、熱中子注量、血硼量測與方法、組織比（腫瘤或正常組織）。
    * 氮：統計、熱中子注量、截面。快中子：統計、快中子劑量學。光子：統計、光子劑量學。
    * `biological`：再加 CBE 與 RBE（γ 的權重不算）。
    `parts` 是 `weighted_components` 的輸出（不含 total 也可），`sd` 是各分量的相對統計不確定度（同形狀或純量）。"""
    ratio_u = u["tissue_ratio_tumour"] if tumour else u["tissue_ratio_normal"]
    terms = {
        "boron": (sd.get("boron", 0.0), u["thermal_fluence"], u["blood_boron"], u["blood_boron_method"], ratio_u,
                  *((u["cbe"],) if biological else ())),
        "nitrogen": (sd.get("nitrogen", 0.0), u["thermal_fluence"], u["nitrogen_cross_section"],
                     *((u["rbe"],) if biological else ())),
        "fast": (sd.get("fast", 0.0), u["fast_neutron"], *((u["rbe"],) if biological else ())),
        "photon": (sd.get("photon", 0.0), u["photon"]),
    }  # fmt: skip
    var = 0.0
    total = 0.0
    for k, rel in terms.items():
        d = np.asarray(parts[k], dtype=np.float64)
        r2 = sum(np.asarray(x, dtype=np.float64) ** 2 for x in rel)
        var = var + (d**2) * r2
        total = total + d
    total = np.asarray(total, dtype=np.float64)
    with np.errstate(divide="ignore", invalid="ignore"):
        return np.where(total > 0, np.sqrt(var) / np.where(total > 0, total, 1.0), 0.0)
