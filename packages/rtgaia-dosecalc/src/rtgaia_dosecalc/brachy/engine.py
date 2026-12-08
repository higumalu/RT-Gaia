"""近接治療的劑量計算引擎 `brachy`：`run(input, workdir, progress) -> CalcResult`。

選項（`CalcInput.options`）：

* `brachy_delivery`：`BrachyDelivery.to_wire()`（`dosecalc_jobs` 讀 RTPLAN 放進來）。
* `brachy_sources`：{射源編號: TG-43 射源資料（`TG43Source.to_dict()`）} —— 資料跟著計算封包走，事後可重現。
* `brachy_model`：`tg43`（預設；水中劑量、不管組織與施源器）或 `mc`（研究用：GPU Monte Carlo，介質中的劑量）。
* `tg43_mode`：`2d`（預設，線射源）或 `1d`；沒有方向的停留點（種子）一律 1D。
* `treatment_datetime`：治療的日期時間（ISO）—— 射源強度從參考日期衰變到這時候；沒給用計畫日期（RTPlanDate／Time），
  再沒有就不做衰變（說明裡寫）。
* `dose_quantity`（MC）：`to medium`（預設，TG-186 建議的 D_m,m）或 `to water`（D_w,m）。

劑量是整份計畫（每分次 × 分次數），Gy；永久植入是衰變完的總劑量。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np

from ..package import CalcInput, CalcResult
from . import tg43
from .brachy_plan import BrachyDelivery
from .isotopes import ISOTOPES, decay_factor, effective_hours
from .sources import TG43Source

ENGINE_VERSION = "rtgaia-brachy 1"
MODELS = ("tg43", "mc")


@dataclass
class SourceState:
    number: int
    dataset: TG43Source
    sk_ref_u: float
    sk_u: float
    """治療時的空氣比釋動能強度（U）。"""
    decay: float
    half_life_days: float
    reference_datetime: str | None


def source_states(plan: BrachyDelivery, datasets: dict[int, TG43Source],
                  treatment: str | None) -> tuple[dict[int, SourceState], list[str]]:  # fmt: skip
    """每個射源在治療時的強度（衰變校正）＋ 說明。"""
    notes: list[str] = []
    when = treatment or plan.plan_datetime
    out: dict[int, SourceState] = {}
    for s in plan.sources:
        ds = datasets[s.number]
        half = s.half_life_days or ISOTOPES[ds.isotope].half_life_days
        factor = 1.0
        if s.reference_datetime and when:
            factor = decay_factor(half, datetime.fromisoformat(s.reference_datetime), datetime.fromisoformat(when))
            label = "treatment date" if treatment else "plan date"
            notes.append(f"Source {s.number}: S_K {s.air_kerma_rate:.4g} U on {s.reference_datetime} decayed to the "
                         f"{label} {when}: {s.air_kerma_rate * factor:.4g} U (x{factor:.4f}, T1/2 {half:g} d)")
        else:
            notes.append(f"Source {s.number}: no reference or treatment date, S_K {s.air_kerma_rate:.4g} U used as is "
                         "(no decay correction)")
        out[s.number] = SourceState(s.number, ds, s.air_kerma_rate, s.air_kerma_rate * factor, factor, half,
                                    s.reference_datetime)  # fmt: skip
    return out, notes


def dwell_arrays(plan: BrachyDelivery, states: dict[int, SourceState]) -> dict[int, tg43.Dwells]:
    """每個射源的停留點：位置、軸、權重（U·h ＝ S_K × 有效時間，含照射期間的衰變；永久植入到衰變完）。"""
    out: dict[int, tg43.Dwells] = {}
    for number, st in states.items():
        pos, axes, w = [], [], []
        for c in plan.channels:
            if c.source_number != number:
                continue
            for d in c.dwells:
                hours = None if plan.permanent else d.time_s / 3600.0
                pos.append(d.position_mm)
                axes.append(d.axis if d.axis is not None else [0.0, 0.0, 0.0])
                w.append(st.sk_u * effective_hours(st.half_life_days, hours))
        if pos:
            out[number] = tg43.Dwells(np.asarray(pos, dtype=np.float64), np.asarray(axes, dtype=np.float64),
                                      np.asarray(w, dtype=np.float64))  # fmt: skip
    return out


def run(inp: CalcInput, workdir: Any, progress: Any) -> CalcResult:
    t0 = time.time()
    opts = inp.options
    plan = BrachyDelivery.from_wire(opts["brachy_delivery"])
    datasets = {int(k): TG43Source.from_dict(v, str(v.get("origin") or "builtin"))
                for k, v in (opts.get("brachy_sources") or {}).items()}  # fmt: skip
    model = str(opts.get("brachy_model") or "tg43")
    if model not in MODELS:
        raise ValueError(f"brachy_model must be one of {MODELS}")
    states, notes = source_states(plan, datasets, opts.get("treatment_datetime"))
    dwells = dwell_arrays(plan, states)
    progress("calculating", 5.0, f"{sum(len(d) for d in dwells.values())} dwell positions")
    if model == "mc":
        from .mc import run_plan

        dose, unc, info = run_plan(inp, plan, states, dwells, workdir, progress)
        notes += info.pop("notes", [])
    else:
        mode = str(opts.get("tg43_mode") or "2d")
        dose = np.zeros(tuple(reversed(inp.dose_grid.size)), dtype=np.float64)
        device = "cpu"
        for number, dw in dwells.items():
            d, device = tg43.dose_on_grid(states[number].dataset, inp.dose_grid, dw, mode=mode)
            dose += d
        unc = np.zeros_like(dose, dtype=np.float32)
        oned = sum(int(np.sum(~np.any(dw.axes, axis=1))) for dw in dwells.values())
        if oned and mode == "2d":
            notes.append(f"{oned} dwell positions without a source direction (seeds) use the 1D point formalism")
        notes.append("TG-43: dose to water in water (no tissue heterogeneity, applicator or shielding effects)")
        info = {"device": device, "formalism": f"TG-43 {mode.upper()}", "dose_quantity": "to water"}
    dose *= plan.fractions
    for st in states.values():
        if st.dataset.demo:
            notes.append(f"Source data '{st.dataset.name}' is demo data, not a commercial source model")
    if plan.permanent:
        notes.append("Permanent implant: total dose to complete decay (S_K x mean life)")
    progress("done", 100.0, "")
    return CalcResult(
        dose_gy=dose.astype(np.float32),
        uncertainty=unc.astype(np.float32),
        per_beam_gy={},
        info={
            "engine": "brachy", "engine_version": ENGINE_VERSION, "seconds": time.time() - t0, "model": model,
            "fractions": plan.fractions, "dwell_positions": plan.dwell_count,
            "sources": [{"number": st.number, "dataset": st.dataset.id, "dataset_name": st.dataset.name,
                         "demo": st.dataset.demo, "sk_reference_u": st.sk_ref_u, "sk_treatment_u": st.sk_u,
                         "decay_factor": st.decay} for st in states.values()],
            **info, "notes": notes,
        },
    )  # fmt: skip
