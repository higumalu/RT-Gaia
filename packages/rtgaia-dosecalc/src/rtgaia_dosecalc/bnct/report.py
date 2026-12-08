"""BNCT 驗算報告：計畫的假設（血硼、組織比、參數組與來源、射源、輸運）、照射量、每個結構的指標、修正表、
敏感度與不確定度。JSON（`build`）與純文字（`to_text`，英文，可以列印或附在紀錄裡）。

報告的寫法照 IAEA 2023 的建議：加權劑量寫明模型與各因子，同時報四個物理分量；不同參數組的 Gy-Eq 不能比較。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from . import DEMO_SOURCE_LABEL, RESEARCH_LABEL

ASSUMPTIONS = [
    "Transport and post-processing are separated: the engine gives per-monitor-unit maps (boron per ppm 10B); "
    "blood boron, tissue/blood ratios, weighting factors and exposure are applied afterwards.",
    "Fixed weighting: D_w = CBE * (tissue/blood) * C_blood * D_B(per ppm) + RBE_N * D_N + RBE_H * D_H + w_gamma * "
    "D_gamma (Gy-Eq). Photon iso-effective dose is not modelled.",
    "Each structure is evaluated with its own tissue class and ratio; on the single weighted-dose map overlapping "
    "voxels follow the priority tumour > mucosa > skin > blood > brain > other; body voxels outside all structures "
    "are normal tissue.",
    "Blood boron is beam-weighted over the irradiation with a constant beam intensity.",
    "Tissue/blood ratios are constant during the irradiation (a known limitation).",
    "The linear decomposition holds while the actual blood boron is within about 25% of the boron used in transport.",
    "Weighted doses from different parameter sets cannot be compared or added.",
]


def build(*, plan: dict[str, Any], summary: dict[str, Any], result: dict[str, Any], job_id: str,
          name: str = "") -> dict[str, Any]:  # fmt: skip
    demo = bool(summary.get("demo") or (result.get("transport") or {}).get("demo"))
    labels = [RESEARCH_LABEL] + ([DEMO_SOURCE_LABEL] if demo else [])
    return {
        "kind": "bnct-report",
        "version": 1,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "job_id": job_id,
        "name": name,
        "labels": labels,
        "demo": demo,
        "plan": plan,
        "summary": summary,
        "parameter_set": result.get("parameter_set"),
        "parameter_label": result.get("parameter_label"),
        "boron": result.get("boron"),
        "blood_ppm": result.get("blood_ppm"),
        "tumour_ratio": result.get("tumour_ratio"),
        "transport": result.get("transport"),
        "exposure": result.get("exposure"),
        "structures": result.get("structures"),
        "correction_table": result.get("correction_table"),
        "sensitivity": result.get("sensitivity"),
        "uncertainty_inputs": result.get("uncertainty_inputs"),
        "notes": result.get("notes"),
        "assumptions": ASSUMPTIONS,
    }


def _f(v: Any, nd: int = 2) -> str:
    if v is None:
        return "-"
    try:
        return f"{float(v):.{nd}f}"
    except (TypeError, ValueError):
        return str(v)


def to_text(r: dict[str, Any], translate: Any = None) -> str:
    """純文字報告（英文）。`translate`：把中文的提示換成英文（API 的 `translate`）。"""
    tr = translate or (lambda s: s)
    out = ["RT-Gaia BNCT dose report (research use)", "=" * 40]
    out += [f"! {tr(x)}" for x in r.get("labels") or []]
    out += ["", f"Name: {r.get('name') or '-'}", f"Job: {r.get('job_id')}", f"Generated: {r.get('generated_at')}", ""]
    t = r.get("transport") or {}
    s = r.get("summary") or {}
    beam = s.get("beam") or {}
    entry = [round(x, 1) for x in beam.get("entry_lps") or []]
    direction = [round(x, 3) for x in beam.get("direction_lps") or []]
    out += [
        "Source and transport", "-" * 20,
        f"Source: {t.get('source_id')}  engine: {t.get('engine')} {t.get('engine_version') or ''}"
        f"  histories: {t.get('histories')}",
        f"Monitor: {(t.get('monitor') or {}).get('definition')}",
        f"Boron in transport: {_f(t.get('transport_boron_ppm'), 1)} ppm",
        f"Beam: entry {entry} mm, direction {direction}, aperture {_f(beam.get('aperture_mm'), 0)} mm,",
        f"      collimator-to-skin {_f(beam.get('gap_mm'), 0)} mm, target depth {_f(beam.get('depth_mm'), 1)} mm",
        "",
    ]  # fmt: skip
    b = r.get("boron") or {}
    out += ["Boron", "-" * 5, f"Effective blood boron: {_f(r.get('blood_ppm'))} ppm (method: {b.get('method')})"]
    out += [f"  note: {tr(n)}" for n in b.get("notes") or []]
    ratio = r.get("tumour_ratio")
    out += [f"Tumour/blood: {_f(ratio) if ratio is not None else 'parameter-set default'}", ""]
    ps = r.get("parameter_set") or {}
    out += ["Weighting", "-" * 9, str(r.get("parameter_label") or "")]
    out += [f"  source: {x}" for x in ps.get("sources") or []]
    out += [f"  note: {x}" for x in ps.get("notes") or []]
    e = r.get("exposure") or {}
    line = f"{_f(e.get('monitor'), 1)} {e.get('unit') or 'MU'}"
    if e.get("minutes"):
        line += f" = {_f(e.get('minutes'), 1)} min"
    if e.get("limiting"):
        line += f"  (limited by {e.get('limiting')})"
    out += ["", "Exposure", "-" * 8, line]
    for row in e.get("rows") or []:
        met = "met" if row.get("met") else "NOT met"
        out.append(f"  {row['kind']:<12} {row['name']:<20} {row['metric']:<5} goal {_f(row['goal_gy_eq'])} Gy-Eq  "
                   f"value {_f(row.get('value_gy_eq'))}  {met}")  # fmt: skip
    out += ["", "Structures (Gy-Eq unless noted)", "-" * 31,
            f"{'name':<20} {'tissue':<7} {'CBE':>5} {'T/B':>5} {'max':>7} {'mean':>7} {'D98':>7} {'D80':>7} {'D2':>7} "
            f"{'boron%':>6} {'phys mean Gy':>12} {'u(max)':>7}"]  # fmt: skip
    for st in r.get("structures") or []:
        share = st.get("boron_share")
        doses = " ".join(f"{_f(st[k]):>7}" for k in ("max_gy_eq", "mean_gy_eq", "d98_gy_eq", "d80_gy_eq", "d2_gy_eq"))
        pct = _f(100 * share, 0) if share is not None else "-"
        out.append(f"{st['name'][:20]:<20} {st['tissue']:<7} {_f(st['cbe']):>5} {_f(st['ratio']):>5} {doses} "
                   f"{pct:>6} {_f(st['physical_mean_gy']):>12} {_f(100 * st['uncertainty_max'], 1):>6}%")  # fmt: skip
    out += ["", "Same-day correction (exposure vs blood boron)", "-" * 45]
    for row in r.get("correction_table") or []:
        out.append(f"  {_f(row['blood_ppm'], 0):>4} ppm  {_f(row['monitor'], 1):>10} MU  "
                   f"{_f(row.get('minutes'), 1):>6} min  x{_f(row.get('ratio_to_plan'), 3)}  "
                   f"({row.get('limiting') or '-'})")  # fmt: skip
    out += ["", "Sensitivity at the same exposure", "-" * 32]
    for case in r.get("sensitivity") or []:
        vals = ", ".join(f"{x['name']} {x['metric']} {_f(x['value_gy_eq'])}" for x in case["rows"])
        out.append(f"  {case['label']}: {vals}")
    out += ["", "Assumptions", "-" * 11] + [f"* {a}" for a in r.get("assumptions") or []]
    if r.get("notes"):
        out += ["", "Notes", "-" * 5] + [f"* {tr(n)}" for n in r["notes"]]
    return "\n".join(out) + "\n"
