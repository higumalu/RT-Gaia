"""重新計畫的觸發範本：驗證 CT（或當日影像、虛擬 CT）上重算的劑量 vs 原計畫的劑量，照文獻的門檻逐條判定，最後給
「建議重新計畫／建議審查／不需要」。只是提示，不是臨床決定；門檻是各中心發表的做法，科部要自己審核。

內建範本（每條寫出處）：

* **Mayo 頭頸**（Evans et al., Int J Part Ther 2020;7(1):41）：CTV D95 < 100% 處方、V100 < 90%、D1 > 115% 處方 →
  重新計畫；器官優先級 1–2 的關鍵指標增加 > 5%、優先級 3 > 10% → 審查。
* **UF 頭頸 CBCT**（Reiners et al., Cancers 2023;15:3881）：高風險 CTV D99 比原計畫降 > 3%、標準風險 > 5% → 審查。
* **Emory 虛擬 CT**（Stanforth et al., JACMP 2022;23(5):e13550）：CTV D95 比原計畫降 > 2.6% → 重新計畫。
* **通用**（RT-Gaia 的起始值）：靶區 D95 降 > 3%、D99 降 > 5%、D2 升 > 5% → 審查；器官優先級 1 升 > 5%、其他 > 10% →
  審查。

判定：

* 「對處方」的條件（D95 < 100% 處方…）：驗證的劑量沒過、原計畫有過 → 觸發；兩個都沒過 → `nominal_fails`（原計畫
  本來就不合，不算這次的變化）。
* 「對原計畫」的條件：變化（%）超過門檻 → 觸發。器官另外要絕對變化 > 處方的 1%（沒處方就不限）—— 低劑量器官
  0.2 → 0.25 Gy 不該叫人重新計畫。
* 結構有一部分在劑量網格外 → `na`（統計算不出來）。

結構的角色（target／oar／ignore、器官優先級、靶區風險、器官的關鍵指標、靶區的處方）照名稱推（`suggest_roles`），
使用者可以逐一改。有 CTV（或 ITV）時 CTV 是靶區、PTV 只是報告用；沒有 CTV 時才拿 PTV 當靶區。
"""

from __future__ import annotations

import math
import re
from datetime import UTC, datetime
from typing import Any

import numpy as np

TEMPLATES: list[dict[str, Any]] = [
    {
        "template_id": "mayo-hn-2020",
        "name": "Mayo Clinic head and neck (Evans 2020)",
        "reference": "Evans JD, et al. Int J Part Ther 2020;7(1):41. doi:10.14338/IJPT-20-00006.1",
        "criteria": [
            {"id": "ctv_d95_rx", "role": "target", "metric": "D95", "test": "below_rx", "limit": 100.0,
             "action": "replan"},
            {"id": "ctv_v100", "role": "target", "metric": "V100", "test": "below", "limit": 90.0, "action": "replan"},
            {"id": "ctv_d1_rx", "role": "target", "metric": "D1", "test": "above_rx", "limit": 115.0,
             "action": "replan"},
            {"id": "oar_p12", "role": "oar", "priorities": [1, 2], "metric": "key", "test": "increase", "limit": 5.0,
             "action": "review"},
            {"id": "oar_p3", "role": "oar", "priorities": [3], "metric": "key", "test": "increase", "limit": 10.0,
             "action": "review"},
        ],
    },
    {
        "template_id": "uf-hn-cbct-2023",
        "name": "University of Florida head and neck CBCT (Reiners 2023)",
        "reference": "Reiners K, et al. Cancers 2023;15:3881. doi:10.3390/cancers15153881",
        "criteria": [
            {"id": "hr_ctv_d99", "role": "target", "risk": "high", "metric": "D99", "test": "decrease", "limit": 3.0,
             "action": "review"},
            {"id": "sr_ctv_d99", "role": "target", "risk": "standard", "metric": "D99", "test": "decrease",
             "limit": 5.0, "action": "review"},
        ],
    },
    {
        "template_id": "emory-vct-2022",
        "name": "Emory virtual CT (Stanforth 2022)",
        "reference": "Stanforth A, et al. J Appl Clin Med Phys 2022;23(5):e13550. doi:10.1002/acm2.13550",
        "criteria": [
            {"id": "ctv_d95", "role": "target", "metric": "D95", "test": "decrease", "limit": 2.6, "action": "replan"},
        ],
    },
    {
        "template_id": "generic",
        "name": "Generic (RT-Gaia starting values)",
        "reference": "RT-Gaia starting values; review and adapt to your department",
        "criteria": [
            {"id": "target_d95", "role": "target", "metric": "D95", "test": "decrease", "limit": 3.0,
             "action": "review"},
            {"id": "target_d99", "role": "target", "metric": "D99", "test": "decrease", "limit": 5.0,
             "action": "review"},
            {"id": "target_d2", "role": "target", "metric": "D2", "test": "increase", "limit": 5.0,
             "action": "review"},
            {"id": "oar_p1", "role": "oar", "priorities": [1], "metric": "key", "test": "increase", "limit": 5.0,
             "action": "review"},
            {"id": "oar_p23", "role": "oar", "priorities": [2, 3], "metric": "key", "test": "increase",
             "limit": 10.0, "action": "review"},
        ],
    },
]  # fmt: skip
TEMPLATE_IDS = tuple(t["template_id"] for t in TEMPLATES)
ROLES = ("target", "oar", "ignore")
RISKS = ("high", "standard")
KEY_METRICS = ("max", "mean")
D_MAX_CC = 0.03
"""器官的「最大劑量」用 D0.03cc（單一體素的最大值是雜訊）。"""
OAR_FLOOR_RX_FRACTION = 0.01
"""器官的增加還要超過處方的 1%（絕對值）才算。"""
OVERALL = ("none", "review", "replan")

# 器官的優先級與關鍵指標（TG-263 標準名稱）：串聯型看 D0.03cc、並聯型看平均
_OAR_CLASS: dict[str, tuple[int, str]] = {
    "SpinalCord": (1, "max"), "Brainstem": (1, "max"), "OpticNrv": (1, "max"), "OpticChiasm": (1, "max"),
    "CaudaEquina": (1, "max"), "BrachialPlex": (2, "max"), "Parotid": (2, "mean"), "Glnd_Submand": (2, "mean"),
    "Cochlea": (2, "mean"), "Larynx": (2, "mean"), "Musc_Constrict": (2, "mean"), "OralCavity": (2, "mean"),
    "Mandible": (2, "max"), "Esophagus": (2, "mean"), "Lung": (2, "mean"), "Lungs": (2, "mean"), "Heart": (2, "mean"),
    "Kidney": (2, "mean"), "Kidneys": (2, "mean"), "Liver": (2, "mean"), "Rectum": (2, "max"), "Bladder": (2, "mean"),
    "Bowel": (2, "max"), "Bowel_Small": (2, "max"), "Bowel_Large": (2, "max"), "Stomach": (2, "max"),
    "Duodenum": (2, "max"), "Lens": (2, "max"), "Eye": (2, "max"), "Hippocampus": (2, "mean"),
    "Pituitary": (2, "mean"), "Brain": (2, "mean"), "Trachea": (2, "max"), "Lips": (3, "mean"),
    "Thyroid": (3, "mean"), "Femur_Head": (3, "max"), "PenileBulb": (3, "mean"),
}  # fmt: skip
_HIGH = re.compile(r"(^|[^a-z])(high|hi|hr|boost)([^a-z]|$)", re.IGNORECASE)
_STANDARD = re.compile(r"(^|[^a-z])(low|lo|lr|sr|elective|int|mr|standard)([^a-z]|$)", re.IGNORECASE)


def template(template_id: str) -> dict[str, Any] | None:
    return next((t for t in TEMPLATES if t["template_id"] == template_id), None)


def suggest_roles(rows: list[dict[str, Any]], plan_rx_gy: float | None) -> dict[str, dict[str, Any]]:
    """`planning.structure_rows` 的列 → 每個結構的角色建議 `{role, priority?, risk?, metric?, rx_gy?, source}`。"""
    from .dosecalc_report import SKIP_TYPES

    kinds = {r["structure_id"]: (r.get("target_kind") or (r.get("roi_type") if r.get("roi_type") in
                                                          ("PTV", "CTV", "GTV", "ITV") else None))
             for r in rows}  # fmt: skip
    has_ctv = any(k in ("CTV", "ITV") for k in kinds.values())
    targets = [r for r in rows if kinds[r["structure_id"]] in (("CTV", "ITV") if has_ctv else ("PTV",))]
    doses = {r["structure_id"]: r.get("dose_in_name_gy") for r in targets}
    top = max([d for d in doses.values() if d] or [0.0])
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        sid, name = r["structure_id"], str(r.get("name") or "")
        rtype = str(r.get("roi_type") or "").upper()
        if r in targets:
            d = doses.get(sid)
            if _HIGH.search(name):
                risk = "high"
            elif _STANDARD.search(name):
                risk = "standard"
            else:
                risk = "standard" if d and top and d < top - 1e-6 else "high"
            out[sid] = {"role": "target", "risk": risk, "rx_gy": d or plan_rx_gy, "source": "name"}
        elif kinds[sid] or rtype in SKIP_TYPES or rtype == "EXTERNAL" or r.get("standard_name") == "External":
            out[sid] = {"role": "ignore", "source": "name"}
        else:
            std = str(r.get("standard_name") or "")
            base = re.sub(r"_(L|R|PRV\d*)$", "", std.replace("_PRV", "")) if std else ""
            pri, metric = _OAR_CLASS.get(base, (3, "mean"))
            if std.endswith("_PRV") or "_PRV" in std:
                pri = min(pri + 1, 3)
            out[sid] = {"role": "oar", "priority": pri, "metric": metric, "source": "name" if std else "default"}
    return out


def check_roles(body: Any) -> tuple[dict[str, dict[str, Any]] | None, list[str]]:
    """使用者改的角色 `{structure_id: {role, priority?, risk?, metric?, rx_gy?}}` → 正規化；不合理的列出原因。"""
    if body is None:
        return {}, []
    if not isinstance(body, dict) or len(body) > 200:
        return None, ["roles 要是 {結構 id: 角色} 的物件（最多 200 個）"]
    out: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for sid, v in body.items():
        if not isinstance(v, dict) or v.get("role") not in ROLES:
            problems.append(f"{sid}：role 要是 target、oar 或 ignore")
            continue
        r: dict[str, Any] = {"role": v["role"], "source": "user"}
        if v.get("priority") is not None:
            if v["priority"] not in (1, 2, 3):
                problems.append(f"{sid}：priority 要是 1、2 或 3")
            r["priority"] = v["priority"]
        if v.get("risk") is not None:
            if v["risk"] not in RISKS:
                problems.append(f"{sid}：risk 要是 high 或 standard")
            r["risk"] = v["risk"]
        if v.get("metric") is not None:
            if v["metric"] not in KEY_METRICS:
                problems.append(f"{sid}：metric 要是 max 或 mean")
            r["metric"] = v["metric"]
        if v.get("rx_gy") is not None:
            x = v["rx_gy"]
            if isinstance(x, bool) or not isinstance(x, int | float) or not 0 < float(x) <= 200:
                problems.append(f"{sid}：rx_gy 要是 0–200 的數字")
            else:
                r["rx_gy"] = float(x)
        out[str(sid)] = r
    return (None, problems) if problems else (out, [])


def merge_roles(suggested: dict[str, dict[str, Any]], user: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """使用者改的蓋過建議（沒寫的欄位用建議的）。"""
    out = {k: dict(v) for k, v in suggested.items()}
    for sid, r in user.items():
        base = out.get(sid, {}) if out.get(sid, {}).get("role") == r["role"] else {}
        out[sid] = {**base, **r}
        if r["role"] == "oar":
            out[sid].setdefault("priority", 3)
            out[sid].setdefault("metric", "mean")
        if r["role"] == "target":
            out[sid].setdefault("risk", "high")
    return out


def metrics(doses_gy: np.ndarray, voxel_cc: float, rx_gy: float | None) -> dict[str, float | None]:
    """一個結構的體素劑量 → D95、D98、D99、D50、D2、D1、平均、D0.03cc、V95、V100（% 結構體積，對 `rx_gy`）。"""
    d = np.asarray(doses_gy, dtype=np.float64)
    if not d.size:
        return dict.fromkeys(("D95", "D98", "D99", "D50", "D2", "D1", "mean", "max", "V95", "V100"))
    desc = np.sort(d)[::-1]
    k = min(len(desc) - 1, max(0, math.ceil(D_MAX_CC / max(voxel_cc, 1e-9)) - 1))
    out: dict[str, float | None] = {f"D{x}": float(np.percentile(d, 100 - x)) for x in (95, 98, 99, 50, 2, 1)}
    out["mean"] = float(d.mean())
    out["max"] = float(desc[k])
    for x in (95, 100):
        out[f"V{x}"] = float((d >= rx_gy * x / 100.0).mean() * 100.0) if rx_gy else None
    return out


def _change_pct(nominal: float | None, verif: float | None) -> float | None:
    if nominal is None or verif is None or nominal <= 0:
        return None
    return (verif / nominal - 1.0) * 100.0


def evaluate_criterion(c: dict[str, Any], role: dict[str, Any], nominal: dict[str, float | None],
                       verif: dict[str, float | None], partial: bool,
                       plan_rx_gy: float | None) -> dict[str, Any]:  # fmt: skip
    """一條條件對一個結構 → `{metric, nominal, verification, change_pct, status}`；status ＝ trigger／ok／
    nominal_fails／na。"""
    metric = c["metric"] if c["metric"] != "key" else role.get("metric", "mean")
    rx = role.get("rx_gy") or plan_rx_gy
    n, v = nominal.get(metric), verif.get(metric)
    row: dict[str, Any] = {"metric": metric, "nominal": _r(n), "verification": _r(v),
                           "change_pct": _r(_change_pct(n, v), 2), "limit": c["limit"]}  # fmt: skip
    if partial or n is None or v is None:
        return {**row, "status": "na"}
    test = c["test"]
    if test in ("below_rx", "above_rx"):
        if not rx:
            return {**row, "status": "na", "why": "no_rx"}
        lim = rx * c["limit"] / 100.0
        bad = (lambda x: x < lim) if test == "below_rx" else (lambda x: x > lim)
        row["limit_gy"] = _r(lim)
        if not bad(v):
            return {**row, "status": "ok"}
        return {**row, "status": "nominal_fails" if bad(n) else "trigger"}
    if test == "below":  # 體積百分比（V100 < 90%）
        if v >= c["limit"]:
            return {**row, "status": "ok"}
        return {**row, "status": "nominal_fails" if n < c["limit"] else "trigger"}
    ch = _change_pct(n, v)
    if ch is None:
        return {**row, "status": "na"}
    if test == "decrease":
        return {**row, "status": "trigger" if -ch > c["limit"] else "ok"}
    # increase（器官另外要絕對值超過處方的 1%）
    floor = (plan_rx_gy or 0.0) * OAR_FLOOR_RX_FRACTION if c["role"] == "oar" else 0.0
    return {**row, "status": "trigger" if ch > c["limit"] and (v - n) > floor else "ok"}


def _r(x: float | None, nd: int = 3) -> float | None:
    return None if x is None else round(float(x), nd)


def applies(c: dict[str, Any], role: dict[str, Any]) -> bool:
    if role.get("role") != c["role"]:
        return False
    if c.get("priorities") and role.get("priority") not in c["priorities"]:
        return False
    return not (c.get("risk") and role.get("risk", "high") != c["risk"])


def evaluate(tpl: dict[str, Any], structures: list[dict[str, Any]], roles: dict[str, dict[str, Any]],
             plan_rx_gy: float | None) -> dict[str, Any]:  # fmt: skip
    """`structures`：`{structure_id, name, nominal: metrics, verification: metrics, partial}`（`metrics` 的輸出）。
    → 每條條件 × 每個適用的結構的判定、整體結論（none／review／replan）。"""
    results = []
    for c in tpl["criteria"]:
        for s in structures:
            role = roles.get(s["structure_id"]) or {"role": "ignore"}
            if not applies(c, role):
                continue
            r = evaluate_criterion(c, role, s["nominal"], s["verification"], bool(s.get("partial")), plan_rx_gy)
            results.append({"criterion": c["id"], "test": c["test"], "action": c["action"],
                            "structure_id": s["structure_id"], "name": s["name"], **r})  # fmt: skip
    fired = [r for r in results if r["status"] == "trigger"]
    overall = "replan" if any(r["action"] == "replan" for r in fired) else ("review" if fired else "none")
    return {"overall": overall, "results": results, "triggered": len(fired),
            "nominal_fails": sum(r["status"] == "nominal_fails" for r in results),
            "not_evaluated": sum(r["status"] == "na" for r in results)}  # fmt: skip


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
