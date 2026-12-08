"""起始模板：從處方與結構名稱（對 TG-263）帶出一份條件，使用者再改。

* **結構名稱**：`standard_name` 把常見的寫法（`Lt Parotid`、`PAROTID_L`、`cord`、`BODY`…）對到 AAPM TG-263 的標準名稱
  （Mayo et al., Med Phys 2018;45(1):e1–e52 / AAPM Report 263）。對不到的回 None，讓使用者自己選結構。
* **處方**：target 是名稱以 PTV 開頭的結構；劑量先看名稱（PTV70、PTV_5400 cGy），名稱看不出來、計畫只有一個處方
  劑量時用計畫的；都沒有 → 處方未知，要使用者填。
* **模板的數值**是文獻常見的起始值（每條寫出處），**不是**建議的臨床限制；科部要自己審核，介面上也這樣標示。
  劑量 ＝ 常規分次（每次 1.8–2 Gy）；低分次、SBRT 不適用。
"""

from __future__ import annotations

import re
from typing import Any

from .goals import Goal, dose_from_name, new_goal_id, resolve

# ── TG-263 名稱 ───────────────────────────────────────────────────────────────

_LEFT = frozenset({"l", "lt", "left", "lft", "sin"})
_RIGHT = frozenset({"r", "rt", "right", "rgt", "dx"})
_LATERAL: dict[str, tuple[str, ...]] = {
    # 標準名稱的底 → 去掉左右之後的寫法
    "Parotid": ("parotid", "parotis", "parotidgland", "glndparotid"),
    "Glnd_Submand": ("glndsubmand", "submand", "submandibular", "smg", "submandibulargland", "submandibularglnd"),
    "Cochlea": ("cochlea", "cochlear"),
    "OpticNrv": ("opticnrv", "opticnerve", "opticn", "on", "nerveoptic"),
    "Eye": ("eye", "globe", "eyeball"),
    "Lens": ("lens",),
    "Lung": ("lung",),
    "Kidney": ("kidney", "kid"),
    "Femur_Head": ("femurhead", "femoralhead", "femhead", "headfemur", "femur", "fem"),
    "BrachialPlex": ("brachialplex", "brachialplexus", "bplex", "plexus"),
    "Hippocampus": ("hippocampus", "hippo"),
}
_SINGLE: dict[str, tuple[str, ...]] = {
    "External": ("external", "body", "outline", "skin", "ext", "patient", "bodycontour"),
    "SpinalCord": ("spinalcord", "cord", "spcord", "spinal", "medulla", "medullaspinalis"),
    "Brainstem": ("brainstem", "bstem", "stem"),
    "Brain": ("brain",),
    "OpticChiasm": ("opticchiasm", "chiasm", "chiasma"),
    "Pituitary": ("pituitary", "hypophysis"),
    "Mandible": ("mandible", "mandibula", "jaw"),
    "Larynx": ("larynx", "glotticlarynx", "larynxglottic"),
    "Musc_Constrict": ("muscconstrict", "constrictors", "constrictor", "pharynxconstrictors", "pcm", "pharynx"),
    "OralCavity": ("oralcavity", "oral", "mouth", "cavityoral"),
    "Lips": ("lips", "lip"),
    "Esophagus": ("esophagus", "oesophagus", "eso"),
    "Trachea": ("trachea",),
    "Heart": ("heart",),
    "Lungs": ("lungs", "lungtotal", "totallung", "lungbilat", "bilatlung", "lungsbilat", "lungboth", "bothlungs"),
    "Liver": ("liver",),
    "Kidneys": ("kidneys", "kidneybilat", "bilatkidney", "kidneystotal"),
    "Stomach": ("stomach",),
    "Duodenum": ("duodenum",),
    "Bowel_Small": ("bowelsmall", "smallbowel", "sb", "smallintestine"),
    "Bowel_Large": ("bowellarge", "largebowel", "colon"),
    "Bowel": ("bowel", "bowelbag", "bag", "bowelspace", "peritoneal"),
    "Rectum": ("rectum", "rect"),
    "Bladder": ("bladder", "blad"),
    "PenileBulb": ("penilebulb", "bulb", "bulbpenis", "penbulb"),
    "CaudaEquina": ("caudaequina", "cauda"),
    "Thyroid": ("thyroid",),
}
_ALIAS: dict[str, str] = {a: base for base, aliases in _SINGLE.items() for a in aliases}
_LATERAL_ALIAS: dict[str, str] = {a: base for base, aliases in _LATERAL.items() for a in aliases}
_TARGET = re.compile(r"^(ptv|ctv|gtv|itv)", re.IGNORECASE)
_PRV = re.compile(r"(?:(\w*?)prv\d*|prv\d*(\w+))")


def _tokens(name: str) -> list[str]:
    toks = [t for t in re.split(r"[^a-z0-9]+", name.lower()) if t]
    # Agent 畫的結構結尾是 `_AI`（`SpinalCord_AI`、`External_AI`）：不是名稱的一部分
    return toks[:-1] if len(toks) > 1 and toks[-1] == "ai" else toks


def target_kind(name: str) -> str | None:
    """`PTV`／`CTV`／`GTV`／`ITV`，不是 target → None。"""
    m = _TARGET.match(name.strip())
    return m.group(1).upper() if m else None


def standard_name(name: str) -> str | None:
    """結構名稱 → TG-263 標準名稱（含左右 `_L`／`_R`、`_PRV`、`Lungs-GTV` 這類減去 target 的）；對不到 → None。"""
    if target_kind(name):
        return None
    toks = _tokens(name)
    if not toks:
        return None
    side = ""
    rest: list[str] = []
    prv = False
    minus = ""
    for t in toks:
        if t in _LEFT:
            side = "_L"
        elif t in _RIGHT:
            side = "_R"
        elif (m := _PRV.fullmatch(t)) is not None:
            prv = True
            core = m.group(1) or m.group(2)
            if core:
                rest.append(core)
        elif re.fullmatch(r"(gtv|ctv|itv|ptv)\w*", t):
            minus = t[:3].upper()
        elif t.isdigit():
            continue
        else:
            rest.append(t)
    joined = "".join(rest)
    base = _ALIAS.get(joined)
    lateral = _LATERAL_ALIAS.get(joined)
    if base is None and lateral is None and len(joined) > 2:
        # 左右黏在名稱上：parotidl、lparotid、lungrt
        for pre, s in (("lt", "_L"), ("rt", "_R"), ("l", "_L"), ("r", "_R")):
            if joined.endswith(pre) and joined[: -len(pre)] in _LATERAL_ALIAS:
                lateral, side = _LATERAL_ALIAS[joined[: -len(pre)]], s
                break
            if joined.startswith(pre) and joined[len(pre) :] in _LATERAL_ALIAS:
                lateral, side = _LATERAL_ALIAS[joined[len(pre) :]], s
                break
    if lateral is not None:
        if not side:
            if lateral == "Lung":
                base = "Lungs"
            elif lateral == "Kidney":
                base = "Kidneys"
            else:
                return None
        else:
            base = f"{lateral}{side}"
    if base is None:
        return None
    if prv:
        return f"{base}_PRV"
    if minus and base in ("Lungs", "Liver", "Brain", "Lung_L", "Lung_R"):
        return f"{base}-{minus}"
    return base


# ── 處方 ──────────────────────────────────────────────────────────────────────


def infer_prescription(structures: list[dict[str, Any]], plan_rx_gy: list[float] | None) -> list[dict[str, Any]]:
    """每個 PTV 的處方：`{structure_id, name, dose_gy, source}`，`source` ＝ `name`／`plan`／`unknown`。"""
    ptvs = [s for s in structures if target_kind(str(s.get("name") or "")) == "PTV"]
    plan = sorted({round(float(x), 4) for x in plan_rx_gy or [] if x and float(x) > 0})
    out = []
    for s in ptvs:
        d = dose_from_name(str(s["name"]))
        if d is not None:
            out.append({"structure_id": s["structure_id"], "name": s["name"], "dose_gy": d, "source": "name"})
        elif len(plan) == 1:
            out.append({"structure_id": s["structure_id"], "name": s["name"], "dose_gy": plan[0], "source": "plan"})
        else:
            out.append({"structure_id": s["structure_id"], "name": s["name"], "dose_gy": None, "source": "unknown"})
    if len(out) > 1 and all(o["source"] == "plan" for o in out):
        for o in out:  # 很多個 PTV 都只能用計畫唯一的處方：多半只有一個是真的 target，要使用者確認
            o["source"] = "plan_ambiguous"
    return sorted(out, key=lambda o: -(o["dose_gy"] or 0))


# ── 模板 ──────────────────────────────────────────────────────────────────────

QUANTEC = "QUANTEC (Marks et al., IJROBP 2010;76(3 Suppl):S10–S19)"
ICRU83 = "ICRU Report 83 (2010)"
COMMON = "常用的起始值（非文獻建議的臨床限制）"


def _g(structure: str, metric: str, op: str, value: float, unit: str, role: str, priority: int, source: str,
       **params: Any) -> dict[str, Any]:  # fmt: skip
    return {"structure": structure, "metric": metric, "op": op, "value": value, "unit": unit, "role": role,
            "priority": priority, "weight": 1.0, "params": params, "source": source}  # fmt: skip


TARGET_GOALS: list[dict[str, Any]] = [
    _g("TARGET", "dose_at_volume", ">=", 95.0, "%Rx", "constraint", 1, ICRU83, volume=98.0, volume_unit="%"),
    _g("TARGET", "dose_at_volume", ">=", 100.0, "%Rx", "objective", 1, COMMON, volume=95.0, volume_unit="%"),
    _g("TARGET", "max", "<=", 107.0, "%Rx", "objective", 2, ICRU83, near_max_cc=0.03),
]
"""每個 PTV 都套（`TARGET` 換成那個 PTV、`%Rx` 換成它的處方）。"""
EXTERNAL_GOALS: list[dict[str, Any]] = [
    _g("External", "max", "<=", 110.0, "%Rx", "constraint", 1, COMMON, near_max_cc=0.03),
]
"""身體的熱點：`%Rx` 用最高的處方。"""

_CORD = _g("SpinalCord", "max", "<=", 45.0, "Gy", "constraint", 1, f"{COMMON}；{QUANTEC}: Dmax 50 Gy → 0.2%")
_CORD_PRV = _g("SpinalCord_PRV", "max", "<=", 50.0, "Gy", "constraint", 1, COMMON)
_STEM = _g("Brainstem", "max", "<=", 54.0, "Gy", "constraint", 1, QUANTEC)
_OPTIC = [
    _g(n, "max", "<=", 54.0, "Gy", "constraint", 1, f"{QUANTEC}: Dmax < 55 Gy")
    for n in ("OpticChiasm", "OpticNrv_L", "OpticNrv_R")
]
_COCHLEA = [_g(n, "mean", "<=", 45.0, "Gy", "objective", 2, QUANTEC) for n in ("Cochlea_L", "Cochlea_R")]
_LENS = [_g(n, "max", "<=", 10.0, "Gy", "objective", 3, COMMON) for n in ("Lens_L", "Lens_R")]

TG101 = "AAPM TG-101 (Benedict et al., Med Phys 2010;37:4078), 1 次"
LAWRENCE = "QUANTEC (Lawrence et al., IJROBP 2010;76:S20): V12 > 5–10 cc 壞死風險增加"
SRS_TARGET_GOALS: list[dict[str, Any]] = [
    _g("TARGET", "dose_at_volume", ">=", 100.0, "%Rx", "objective", 1, COMMON, volume=95.0, volume_unit="%"),
    _g("TARGET", "max", "<=", 125.0, "%Rx", "objective", 3, f"{COMMON}（處方在 80% 等劑量線）", near_max_cc=0.03),
]
"""單次的放射手術：處方常在 80% 等劑量線，target 裡的熱點是允許的 —— 只要覆蓋，最大值是低優先的目標。"""
SRS_EXTERNAL_GOALS: list[dict[str, Any]] = [
    _g("External", "max", "<=", 140.0, "%Rx", "constraint", 1, COMMON, near_max_cc=0.03),
]
SINGLE_FRACTION_MAX_DOSE_PER_FRACTION = 3.0
"""常規分次的模板：每次超過 3 Gy 就提醒（器官的耐受劑量跟分次有關）。"""

TEMPLATES: list[dict[str, Any]] = [
    {
        "template_id": "builtin:generic",
        "name": "通用（只有 target 與身體）",
        "site": "generic",
        "fractionation": "conventional",
        "goals": [],
    },
    {
        "template_id": "builtin:head-neck",
        "name": "頭頸（常規分次）",
        "site": "head_neck",
        "fractionation": "conventional",
        "goals": [
            _CORD,
            _CORD_PRV,
            _STEM,
            *_OPTIC,
            *[
                _g(n, "mean", "<=", 25.0, "Gy", "objective", 2, f"{QUANTEC}: 雙側平均 < 25 Gy 或單側 < 20 Gy")
                for n in ("Parotid_L", "Parotid_R")
            ],
            *[_g(n, "mean", "<=", 35.0, "Gy", "objective", 3, QUANTEC) for n in ("Glnd_Submand_L", "Glnd_Submand_R")],
            _g("Larynx", "mean", "<=", 44.0, "Gy", "objective", 2, QUANTEC),
            _g("Musc_Constrict", "mean", "<=", 50.0, "Gy", "objective", 2, QUANTEC),
            _g("Mandible", "max", "<=", 70.0, "Gy", "objective", 2, COMMON),
            *_COCHLEA,
            *_LENS,
        ],  # fmt: skip
    },
    {
        "template_id": "builtin:brain",
        "name": "腦（常規分次）",
        "site": "brain",
        "fractionation": "conventional",
        "goals": [_STEM, *_OPTIC, *_COCHLEA, *_LENS],
    },
    {
        "template_id": "builtin:brain-srs",
        "name": "腦（單次放射手術）",
        "site": "brain",
        "fractionation": "single",
        "target_goals": SRS_TARGET_GOALS,
        "external_goals": SRS_EXTERNAL_GOALS,
        "goals": [
            _g("Brainstem", "max", "<=", 15.0, "Gy", "constraint", 1, TG101),
            *[_g(n, "max", "<=", 10.0, "Gy", "constraint", 1, TG101)
              for n in ("OpticChiasm", "OpticNrv_L", "OpticNrv_R")],
            _g("SpinalCord", "max", "<=", 14.0, "Gy", "constraint", 1, TG101),
            *[_g(n, "max", "<=", 9.0, "Gy", "objective", 2, TG101) for n in ("Cochlea_L", "Cochlea_R")],
            _g("Brain", "volume_at_dose", "<=", 10.0, "cc", "objective", 2, LAWRENCE, dose_gy=12.0),
        ],  # fmt: skip
    },
    {
        "template_id": "builtin:thorax",
        "name": "胸腔／肺（常規分次）",
        "site": "thorax",
        "fractionation": "conventional",
        "goals": [
            _CORD,
            _g(
                "Lungs-GTV", "volume_at_dose", "<=", 30.0, "%", "objective", 1, f"{QUANTEC}: V20 ≤ 30–35%", dose_gy=20.0
            ),
            _g("Lungs-GTV", "mean", "<=", 20.0, "Gy", "objective", 1, f"{QUANTEC}: 平均 ≤ 20–23 Gy"),
            _g("Heart", "volume_at_dose", "<=", 10.0, "%", "objective", 2, QUANTEC, dose_gy=25.0),
            _g("Heart", "mean", "<=", 26.0, "Gy", "objective", 2, f"{QUANTEC}: 心包炎"),
            _g("Esophagus", "mean", "<=", 34.0, "Gy", "objective", 2, QUANTEC),
            *[
                _g(n, "max", "<=", 66.0, "Gy", "objective", 2, "RTOG 0617")
                for n in ("BrachialPlex_L", "BrachialPlex_R")
            ],
        ],  # fmt: skip
    },
    {
        "template_id": "builtin:abdomen",
        "name": "腹部（常規分次）",
        "site": "abdomen",
        "fractionation": "conventional",
        "goals": [
            _CORD,
            _g("Liver-GTV", "mean", "<=", 30.0, "Gy", "objective", 1, f"{QUANTEC}: 平均 < 30–32 Gy"),
            *[
                _g(n, "mean", "<=", 18.0, "Gy", "objective", 2, f"{QUANTEC}: 雙側平均 < 15–18 Gy")
                for n in ("Kidneys", "Kidney_L", "Kidney_R")
            ],
            _g("Stomach", "max", "<=", 45.0, "Gy", "objective", 2, f"{QUANTEC}: D100 < 45 Gy"),
            _g(
                "Bowel_Small",
                "volume_at_dose",
                "<=",
                120.0,
                "cc",
                "objective",
                2,
                f"{QUANTEC}: 個別腸段 V15 < 120 cc",
                dose_gy=15.0,
            ),
        ],  # fmt: skip
    },
    {
        "template_id": "builtin:prostate",
        "name": "前列腺（常規分次）",
        "site": "prostate",
        "fractionation": "conventional",
        "goals": [
            *[
                _g(
                    "Rectum",
                    "volume_at_dose",
                    "<=",
                    v,
                    "%",
                    "constraint" if d >= 75 else "objective",
                    1 if d >= 70 else 2,
                    QUANTEC,
                    dose_gy=float(d),
                )
                for d, v in ((50, 50.0), (60, 35.0), (65, 25.0), (70, 20.0), (75, 15.0))
            ],
            *[
                _g("Bladder", "volume_at_dose", "<=", v, "%", "objective", 2, QUANTEC, dose_gy=float(d))
                for d, v in ((65, 50.0), (70, 35.0), (75, 25.0), (80, 15.0))
            ],
            *[
                _g(n, "volume_at_dose", "<=", 10.0, "%", "objective", 3, COMMON, dose_gy=50.0)
                for n in ("Femur_Head_L", "Femur_Head_R")
            ],
            _g("PenileBulb", "mean", "<=", 52.5, "Gy", "objective", 3, QUANTEC),
            _g(
                "Bowel",
                "volume_at_dose",
                "<=",
                195.0,
                "cc",
                "objective",
                2,
                f"{QUANTEC}: 腹膜腔 V45 < 195 cc",
                dose_gy=45.0,
            ),
        ],  # fmt: skip
    },
]
TEMPLATE_NOTE = "模板是文獻常見的起始值，不是臨床限制；套用前請照科部的規範審核與修改"


def builtin_templates() -> list[dict[str, Any]]:
    return [{**t, "builtin": True, "target_goals": t.get("target_goals", TARGET_GOALS),
             "external_goals": t.get("external_goals", EXTERNAL_GOALS)} for t in TEMPLATES]  # fmt: skip


def find_template(template_id: str, user_templates: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    for t in [*builtin_templates(), *(user_templates or [])]:
        if t["template_id"] == template_id:
            return t
    return None


def suggest(
    template: dict[str, Any],
    structures: list[dict[str, Any]],
    prescription: list[dict[str, Any]],
    fractions: int | None = None,
) -> dict[str, Any]:
    """模板 × 這個病例的結構與處方 → 一份條件（`goals`，每條都對好結構 id；對不到的 `structure_id` 是空的）＋
    沒對到的模板項目（`unmatched`）＋ 處方。模板的分次跟這個計畫差很多（常規分次的模板、每次 > 3 Gy；單次的模板、
    不是 1 次）→ `problems` 提醒：器官的耐受劑量跟分次有關。"""
    by_std: dict[str, dict[str, Any]] = {}
    for s in structures:
        std = standard_name(str(s.get("name") or ""))
        if std is not None and std not in by_std:
            by_std[std] = s
    goals: list[Goal] = []
    unmatched: list[str] = []
    problems: list[str] = []
    rx = [p for p in prescription if p.get("dose_gy")]
    for p in rx:
        for tg in template.get("target_goals") or TARGET_GOALS:
            g = Goal(**{**tg, "structure": p["name"], "structure_id": p["structure_id"], "goal_id": new_goal_id()})
            goals.append(resolve(g, float(p["dose_gy"])))
    if not rx:
        problems.append("沒有處方劑量：target 的條件要先填處方")
    top = max((float(p["dose_gy"]) for p in rx), default=None)
    frac_kind = template.get("fractionation")
    if top and fractions:
        per = f"{top / fractions:.3g}"
        if frac_kind == "conventional" and top / fractions > SINGLE_FRACTION_MAX_DOSE_PER_FRACTION:
            problems.append(f"這個模板是常規分次（每次約 2 Gy）的值，這個計畫每次 {per} Gy：器官的耐受劑量要照分次調整")
        elif frac_kind == "single" and fractions != 1:
            problems.append(f"這個模板是單次的值，這個計畫分 {fractions} 次：器官的耐受劑量要照分次調整")
    for eg in template.get("external_goals") or EXTERNAL_GOALS:
        s = by_std.get("External")
        if top is None and eg.get("unit") == "%Rx":
            continue
        if s is None:
            # 沒有身體的結構：照樣帶出來（沒對到）—— 最佳化的工作會用 CT 推出的身體，熱點才有人管
            unmatched.append("External")
            goals.append(resolve(Goal(**{**eg, "structure_id": "", "goal_id": new_goal_id()}), top))
            continue
        g = Goal(**{**eg, "structure": s["name"], "structure_id": s["structure_id"], "goal_id": new_goal_id()})
        goals.append(resolve(g, top))
    alternatives = {"Lungs-GTV": ("Lungs-GTV", "Lungs-ITV", "Lungs-PTV", "Lungs"),
                    "Liver-GTV": ("Liver-GTV", "Liver-PTV", "Liver"),
                    "Bowel": ("Bowel", "Bowel_Small")}  # fmt: skip
    seen_kidneys = False
    for og in template.get("goals") or []:
        names = alternatives.get(og["structure"], (og["structure"],))
        s = next((by_std[n] for n in names if n in by_std), None)
        if og["structure"] == "Kidneys" and s is not None:
            seen_kidneys = True
        if og["structure"] in ("Kidney_L", "Kidney_R") and seen_kidneys:
            continue  # 有雙側合併的就不再各自套
        if s is None:
            unmatched.append(og["structure"])
            goals.append(Goal(**{**og, "structure_id": "", "goal_id": new_goal_id()}))
            continue
        g = Goal(**{**og, "structure": s["name"], "structure_id": s["structure_id"], "goal_id": new_goal_id()})
        goals.append(resolve(g, top) if g.unit == "%Rx" else g)
    return {
        "template_id": template["template_id"],
        "template_name": template["name"],
        "prescription": prescription,
        "goals": [g.to_wire() for g in goals],
        "unmatched": sorted(set(unmatched)),
        "problems": problems,
        "note": TEMPLATE_NOTE,
    }
