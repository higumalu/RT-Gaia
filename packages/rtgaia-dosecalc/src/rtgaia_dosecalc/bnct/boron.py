"""BNCT 的硼濃度：血硼（量測的時間序列 → 照射期間的有效值）與組織／血比。

**血硼**存成時間序列（時間、值、量測方法、前處理、照射前或後），不是一個數字；處理方式：

* `mean_pre_post`（預設）：照射前、後即刻採血的平均（KURRI；北榮 2023 的頭頸試驗）。
* `constant`：照射前最後一次的量測（日本用照射前即刻的血樣決定照射時間）。
* `interpolate`：樣本之間線性內插，取照射期間的平均（照射期間射束強度固定）。
* `two_compartment`：開放式二室模型（Kiger 2001，Harvard-MIT 24 人的族群參數）由輸注方案預測；有樣本時整條曲線
  乘一個比例去貼樣本（對數平均比），取照射期間的平均。

有效血硼 ＝ ∫ C(t) Ṁ(t) dt ／ ∫ Ṁ(t) dt；這一版射束強度在照射期間固定（Ṁ 為常數）。雙指數擬合之後再加。

**組織／血比**：每個結構一個比值（臨床主流）。腫瘤可以用 ¹⁸F-FBPA PET 的 T/N：
腫瘤／血 ＝ T/N ×（參考區的組織／血比，預設 1）；T/N 的參考區（對側正常組織、皮下、血池）要一起記下。
PET 推的逐體素硼分布只保留資料模型（`BoronDistribution`），這一版不推導。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

import numpy as np

METHODS = ("mean_pre_post", "constant", "interpolate", "two_compartment")
DEFAULT_METHOD = "mean_pre_post"
DEFAULT_PLANNING_PPM = 25.0
"""計畫用的血硼：IAEA 2023 的參考假設與 JHN002 都是 25 ppm。"""
MAX_SAMPLES = 50

B10_FRACTION_OF_BPA = 10.013 / 208.99
"""BPA（C₉H₁₂BNO₄，¹⁰B 濃化）每 mg 含的 ¹⁰B（mg）。"""

KIGER_2001 = {"k12_per_min": 0.0227, "k21_per_min": 0.0099, "k10_per_min": 0.0052, "v1_kg_per_kg": 0.235}
"""開放式二室模型的族群平均（Kiger WS 3rd et al., Radiat Res 2001;155:611–8；BPA-fructose，24 人）。"""

STEBORONINE_SCHEDULE = [
    {"start_min": 0.0, "end_min": 120.0, "rate_mg_per_kg_h": 200.0},
    {"start_min": 120.0, "end_min": 180.0, "rate_mg_per_kg_h": 100.0},
]
"""兩段輸注（200 mg/kg/h × 2 h，照射中 100 mg/kg/h）：日本 Steboronine 的核准用法、北榮 2023 的 500 mg/kg 方案。"""


@dataclass
class BloodSample:
    time_min: float
    ppm: float
    role: str = ""
    """"pre"（照射前）、"post"（照射後）或空。"""
    method: str = ""
    """量測方法（ICP-AES、ICP-OES、ICP-MS、PGA…）：不同方法之間有 5–10% 的系統差，要跟值一起存。"""
    prep: str = ""
    """前處理（例：TCA 去蛋白、濕式灰化）。"""


@dataclass
class BoronSettings:
    samples: list[BloodSample] = field(default_factory=list)
    method: str = DEFAULT_METHOD
    planning_ppm: float = DEFAULT_PLANNING_PPM
    irradiation_start_min: float | None = None
    irradiation_end_min: float | None = None
    infusion: list[dict[str, float]] = field(default_factory=list)
    model: dict[str, float] = field(default_factory=lambda: dict(KIGER_2001))
    enrichment: float = 1.0
    """¹⁰B 的濃化比例（臨床的 BPA 是濃化到 > 95% 的 ¹⁰B）。"""

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EffectiveBoron:
    ppm: float
    method: str
    notes: list[str] = field(default_factory=list)
    curve: list[list[float]] = field(default_factory=list)
    """[[時間 min, ppm], …]：模型或內插的曲線（介面畫圖用）。"""
    scale: float | None = None
    """二室模型貼到樣本的比例（沒有樣本時 None）。"""

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class BoronDistribution:
    """PET 推的逐體素硼分布（跟 CT、劑量同一個空間定義的參與者）：這一版只保留資料模型，不推導、不用在劑量上。"""

    series_id: str
    quantity: str = "tissue_to_blood"
    """"tissue_to_blood"（每個體素的組織／血比）或 "ppm"。"""
    derivation: str = ""


def check_settings(body: Any) -> tuple[BoronSettings | None, list[str]]:
    """輸入（API 的 JSON）→ `BoronSettings`；不合格的列出原因。"""
    if body is None:
        return BoronSettings(), []
    if not isinstance(body, dict):
        return None, ["血硼的設定格式不對"]
    problems: list[str] = []
    method = str(body.get("method") or DEFAULT_METHOD)
    if method not in METHODS:
        problems.append(f"血硼的處理方式要是 {', '.join(METHODS)}")
    samples = []
    raw = body.get("samples") or []
    if not isinstance(raw, list) or len(raw) > MAX_SAMPLES:
        return None, [f"血硼樣本最多 {MAX_SAMPLES} 個"]
    for i, s in enumerate(raw):
        try:
            t, ppm = float(s["time_min"]), float(s["ppm"])
        except (KeyError, TypeError, ValueError):
            problems.append(f"第 {i + 1} 個血硼樣本要有時間與濃度")
            continue
        if not 0 <= ppm <= 500:
            problems.append(f"第 {i + 1} 個血硼樣本的濃度要在 0–500 ppm")
            continue
        role = str(s.get("role") or "")
        if role not in ("", "pre", "post"):
            problems.append(f"第 {i + 1} 個血硼樣本的照射前後要是 pre 或 post")
            continue
        samples.append(BloodSample(time_min=t, ppm=ppm, role=role, method=str(s.get("method") or "")[:40],
                                   prep=str(s.get("prep") or "")[:80]))  # fmt: skip
    samples.sort(key=lambda s: s.time_min)
    try:
        planning = float(body.get("planning_ppm", DEFAULT_PLANNING_PPM))
    except (TypeError, ValueError):
        planning = -1.0
    if not 0 < planning <= 500:
        problems.append("計畫用的血硼要在 0–500 ppm")
    start, end = body.get("irradiation_start_min"), body.get("irradiation_end_min")
    try:
        start = None if start in (None, "") else float(start)
        end = None if end in (None, "") else float(end)
    except (TypeError, ValueError):
        problems.append("照射的開始與結束時間要是數字")
        start = end = None
    if start is not None and end is not None and end <= start:
        problems.append("照射的結束時間要晚於開始時間")
    infusion = []
    for seg in body.get("infusion") or []:
        try:
            a, b, r = float(seg["start_min"]), float(seg["end_min"]), float(seg["rate_mg_per_kg_h"])
        except (KeyError, TypeError, ValueError):
            problems.append("輸注方案的每一段要有開始、結束與速率")
            continue
        if b <= a or not 0 <= r <= 2000:
            problems.append("輸注方案的時間或速率不對")
            continue
        infusion.append({"start_min": a, "end_min": b, "rate_mg_per_kg_h": r})
    model = dict(KIGER_2001)
    for k, v in (body.get("model") or {}).items():
        if k in model:
            try:
                model[k] = float(v)
            except (TypeError, ValueError):
                problems.append(f"二室模型的參數 {k} 要是數字")
    try:
        enrichment = float(body.get("enrichment", 1.0))
    except (TypeError, ValueError):
        enrichment = -1.0
    if not 0 < enrichment <= 1:
        problems.append("¹⁰B 的濃化比例要在 0–1")
    if problems:
        return None, problems
    settings = BoronSettings(samples=samples, method=method, planning_ppm=planning, irradiation_start_min=start,
                             irradiation_end_min=end, infusion=infusion, model=model, enrichment=enrichment)
    return settings, []


# ── 二室模型 ──────────────────────────────────────────────────────────────────


def two_compartment(
    times_min: np.ndarray, infusion: list[dict[str, float]], model: dict[str, float] | None = None,
    enrichment: float = 1.0,
) -> np.ndarray:  # fmt: skip
    """開放式二室模型的血中 ¹⁰B（ppm ＝ µg/g）。輸注速率分段固定，每段用矩陣指數精確解：
    dA₁/dt ＝ R(t) − (k₁₀ ＋ k₁₂) A₁ ＋ k₂₁ A₂；dA₂/dt ＝ k₁₂ A₁ − k₂₁ A₂；C ＝ A₁ ／ V₁（A 是每 kg 體重的 ¹⁰B mg）。"""
    from scipy.linalg import expm

    m = {**KIGER_2001, **(model or {})}
    k12, k21, k10, v1 = m["k12_per_min"], m["k21_per_min"], m["k10_per_min"], m["v1_kg_per_kg"]
    a_mat = np.array([[-(k10 + k12), k21], [k12, -k21]], dtype=np.float64)
    a_inv = np.linalg.inv(a_mat)
    times = np.asarray(times_min, dtype=np.float64)
    edges = sorted({0.0, *[s["start_min"] for s in infusion], *[s["end_min"] for s in infusion],
                    *[float(t) for t in times if t > 0]})  # fmt: skip

    def rate(t0: float, t1: float) -> float:
        mid = 0.5 * (t0 + t1)
        r = sum(s["rate_mg_per_kg_h"] for s in infusion if s["start_min"] <= mid < s["end_min"])
        return r / 60.0 * B10_FRACTION_OF_BPA * enrichment  # ¹⁰B mg/kg/min

    state = np.zeros(2)
    at: dict[float, float] = {0.0: 0.0}
    for t0, t1 in zip(edges[:-1], edges[1:], strict=True):
        r = np.array([rate(t0, t1), 0.0])
        e = expm(a_mat * (t1 - t0))
        # x(t) ＝ e^{AΔt}(x₀ ＋ A⁻¹r) − A⁻¹r
        state = e @ (state + a_inv @ r) - a_inv @ r
        at[t1] = state[0] / v1
    return np.array([at.get(float(t), 0.0) if t > 0 else 0.0 for t in times], dtype=np.float64)


# ── 有效血硼 ──────────────────────────────────────────────────────────────────


def _window(s: BoronSettings) -> tuple[float, float] | None:
    if s.irradiation_start_min is None or s.irradiation_end_min is None:
        return None
    return float(s.irradiation_start_min), float(s.irradiation_end_min)


def effective_blood_ppm(s: BoronSettings) -> EffectiveBoron:
    """照射期間射束強度加權的平均血硼（射束強度固定）。沒有樣本 → 計畫用的血硼（並註明）。"""
    notes: list[str] = []
    samples = s.samples
    if not samples:
        return EffectiveBoron(ppm=s.planning_ppm, method="planning", notes=["沒有血硼量測：用計畫用的血硼"])
    win = _window(s)
    if s.method == "constant":
        pre = [x for x in samples if x.role == "pre"] or (
            [x for x in samples if x.time_min <= win[0]] if win else samples
        )
        pick = (pre or samples)[-1]
        return EffectiveBoron(ppm=pick.ppm, method="constant", notes=notes)
    if s.method == "mean_pre_post":
        pre = [x for x in samples if x.role == "pre"]
        post = [x for x in samples if x.role == "post"]
        if win is not None:
            pre = pre or [x for x in samples if x.time_min <= win[0]]
            post = post or [x for x in samples if x.time_min >= win[1]]
        if pre and post:
            return EffectiveBoron(ppm=0.5 * (pre[-1].ppm + post[0].ppm), method="mean_pre_post", notes=notes)
        if pre:
            notes.append("只有照射前的血硼：用照射前的值（照射後的量到之後再修正）")
            return EffectiveBoron(ppm=pre[-1].ppm, method="mean_pre_post", notes=notes)
        notes.append("分不出照射前後的樣本：用全部樣本的平均")
        return EffectiveBoron(ppm=float(np.mean([x.ppm for x in samples])), method="mean_pre_post", notes=notes)
    if s.method == "interpolate":
        t = np.array([x.time_min for x in samples])
        c = np.array([x.ppm for x in samples])
        if win is None:
            notes.append("沒有照射時間：用全部樣本的平均")
            return EffectiveBoron(ppm=float(c.mean()), method="interpolate", notes=notes)
        if win[0] < t[0] or win[1] > t[-1]:
            notes.append("照射期間超出樣本的時間範圍：範圍外用最近的樣本值（不外插）")
        grid = np.linspace(win[0], win[1], 121)
        vals = np.interp(grid, t, c)
        curve = [[float(a), float(b)] for a, b in zip(t, c, strict=True)]
        return EffectiveBoron(ppm=float(np.trapezoid(vals, grid) / (win[1] - win[0])), method="interpolate",
                              notes=notes, curve=curve)  # fmt: skip
    # two_compartment
    infusion = s.infusion or STEBORONINE_SCHEDULE
    if not s.infusion:
        notes.append("沒有輸注方案：用兩段輸注（200 mg/kg/h × 2 h，之後 100 mg/kg/h）")
    if win is None:
        win = (120.0, 180.0)
        notes.append("沒有照射時間：用輸注開始後 120–180 min")
    tt = np.array([x.time_min for x in samples])
    pred = two_compartment(tt, infusion, s.model, s.enrichment)
    ok = pred > 0
    scale = float(np.exp(np.mean(np.log(np.array([x.ppm for x in samples])[ok] / pred[ok])))) if ok.any() else 1.0
    grid = np.linspace(win[0], win[1], 121)
    vals = two_compartment(grid, infusion, s.model, s.enrichment) * scale
    t_end = max(win[1], max(seg["end_min"] for seg in infusion)) + 60.0
    show = np.linspace(0.0, t_end, 97)
    curve = [[float(a), float(b)] for a, b in zip(show, two_compartment(show, infusion, s.model, s.enrichment) * scale,
                                                  strict=True)]  # fmt: skip
    return EffectiveBoron(ppm=float(np.trapezoid(vals, grid) / (win[1] - win[0])), method="two_compartment",
                          notes=notes, curve=curve, scale=scale)  # fmt: skip


# ── 組織／血比 ────────────────────────────────────────────────────────────────

TISSUES = ("tumour", "mucosa", "skin", "brain", "blood", "normal")
"""組織類別：決定 CBE 與預設的組織／血比。"""

TISSUE_PRIORITY = {"tumour": 0, "mucosa": 1, "skin": 2, "blood": 3, "brain": 4, "normal": 5}
"""結構重疊時加權劑量圖上那個體素算哪一種（小的優先）；每個結構自己的指標一律用它自己的參數。"""

_NAME_HINTS = (
    ("tumour", ("gtv", "ctv", "ptv", "tumor", "tumour", "itv")),
    ("mucosa", ("mucosa", "oral", "pharyn", "laryn", "tongue", "buccal", "lip")),
    ("skin", ("skin", "derm")),
    ("blood", ("carotid", "vessel", "artery", "aorta", "jugular", "blood")),
    ("brain", ("brain", "cerebr", "brainstem", "brain_stem", "hippocamp")),
)


def tissue_of(name: str, roi_type: str = "") -> str:
    """結構名稱與 ROI 類型 → 組織類別（介面可以改）。"""
    if roi_type.upper() in ("GTV", "CTV", "PTV"):
        return "tumour"
    low = name.lower()
    for tissue, hints in _NAME_HINTS:
        if any(h in low for h in hints):
            return tissue
    return "normal"


def tumour_ratio_from_pet(t_n: float, reference_ratio: float = 1.0) -> float:
    """腫瘤／血 ＝ PET 的 T/N ×（參考區的組織／血比）。台灣的做法是直接以 T/N 當腫瘤比（參考區比值 1）。"""
    if not t_n > 0 or not reference_ratio > 0:
        raise ValueError("T/N 與參考區的比值要是正的")
    return float(t_n) * float(reference_ratio)
