"""質子 PBS 計畫的一致性與可照射性檢查（第二檢查）：讀進來的 Ion Plan 對照機器設定檔。

每一條是 `{check, status, detail, beam}`：status 是 `fail`（照不出來或計畫自相矛盾）、`warn`（要人看）、`ok`、`info`
（只是記錄，例如這份計畫用的寫法）。項目照研究整理的第二檢查清單：機器、能量、spot 範圍與 MU、meterset 一致、
range shifter、snout、paintings、等中心、照射時間、處方。

讀不進來的計畫（`read_ion_plan` 的問題）也變成 `fail` 列出來，不丟例外。
"""

from __future__ import annotations

from typing import Any

from .ion_plan import IonDelivery, read_ion_plan
from .machine import IonMachine, machine_for

METERSET_TOL = 1e-3
"""BeamMeterset 跟每 spot meterset 加總的容許相對差。"""
ISO_TOL_MM = 1.0


def _row(check: str, status: str, detail: str, beam: str = "", **values: Any) -> dict[str, Any]:
    return {"check": check, "status": status, "detail": detail, "beam": beam, **({"values": values} if values else {})}


def check_plan(path: Any, machine_id: str | None = None) -> dict[str, Any]:
    """讀 Ion Plan 並檢查：`{machine, machine_matched, conventions, checks, summary, beams}`。"""
    delivery, problems = read_ion_plan(path)
    if delivery is None:
        rows = [_row("readable", "fail", p) for p in problems]
        return {"machine": None, "machine_matched": False, "conventions": {}, "checks": rows,
                "summary": _summary(rows), "beams": []}  # fmt: skip
    machine, matched = machine_for(delivery.machine_names, machine_id)
    rows = run_checks(delivery, machine, matched)
    beams = [{"number": b.number, "name": b.name, "layers": len(b.layers), "spots": b.spot_count, "unit": b.unit,
              "meterset": round(b.beam_meterset, 4),
              "energy_mev": [min(lay.nominal_mev for lay in b.layers), max(lay.nominal_mev for lay in b.layers)],
              "time_s": round(delivery_time_s(b, machine), 1)} for b in delivery.beams]  # fmt: skip
    return {"machine": machine.to_json(), "machine_matched": matched, "conventions": delivery.conventions,
            "checks": rows, "summary": _summary(rows), "beams": beams}  # fmt: skip


MU_REL_TOL = 1e-5
"""每 spot MU 上下限的相對容許誤差：`ScanSpotMetersetWeights` 是 FL（float32），剛好等於最小值的 spot
讀回來會差一點點。"""


def _summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    out = {"fail": 0, "warn": 0, "ok": 0, "info": 0}
    for r in rows:
        out[r["status"]] += 1
    return out


def spot_mu(meterset: float, unit: str, machine: IonMachine) -> float:
    return meterset if unit == "MU" else meterset / machine.protons_per_mu


def delivery_time_s(beam: Any, machine: IonMachine) -> float:
    """估計照射時間：換能量層 ＋ 換 spot ＋ 照射（每 spot 的 MU ÷ MU 率）；paintings 每一遍都要走一次。"""
    t = 0.0
    for lay in beam.layers:
        n = len(lay.meterset) * lay.paintings
        mu = sum(spot_mu(m, beam.unit, machine) for m in lay.meterset)
        t += machine.layer_switch_s + n * machine.spot_switch_ms / 1000.0 + mu / machine.mu_per_s
    return t


def run_checks(d: IonDelivery, machine: IonMachine, matched: bool) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    # 機器
    if matched:
        rows.append(_row("machine", "ok", f"機器 {', '.join(d.machine_names)} 對到設定檔 {machine.name}"))
    else:
        names = ", ".join(d.machine_names) or "（沒寫）"
        rows.append(_row("machine", "warn", f"機器 {names} 沒有對應的設定檔：用 {machine.name} 檢查"))
    if machine.demo:
        rows.append(_row("machine_demo", "info", "這個機器設定檔是示範用的典型值，不代表任何實機"))
    # 寫法
    c = d.conventions
    kind = "絕對 meterset" if c.get("weights") == "absolute" else "相對（照 BeamMeterset 換算）"
    units = "、".join(c.get("units") or [])
    rows.append(_row("conventions", "info", f"權重：{kind}；單位：{units}", weights=c.get("weights"),
                     units=c.get("units")))  # fmt: skip
    if int(c.get("max_paintings") or 1) > 1:
        n = c["max_paintings"]
        rows.append(_row("paintings", "warn",
                         f"NumberOfPaintings 最多 {n}：IHE-RO TPPC-ION 要求 1，重複照射要寫成重複的 spot 或控制點；"
                         "機器是否照同樣的方式分遍要確認"))  # fmt: skip
    if not d.prescription_gy:
        rows.append(_row("prescription", "warn", "計畫沒有處方劑量（DoseReferenceSequence 的 TargetPrescriptionDose）"))
    else:
        rx = ", ".join(f"{x:g}" for x in d.prescription_gy)
        rows.append(_row("prescription", "ok", f"處方 {rx} Gy、{d.fractions} 次"))
    isos = {b.isocenter_lps for b in d.beams}
    far = max((max(abs(a - b) for a, b in zip(p, q, strict=True)) for p in isos for q in isos), default=0.0)
    if far > ISO_TOL_MM:
        rows.append(_row("isocenter", "info", f"射束有 {len(isos)} 個不同的等中心（最遠差 {far:.1f} mm）"))
    for b in d.beams:
        rows += _beam_checks(b, machine)
    return rows


def _beam_checks(b: Any, machine: IonMachine) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    name = b.name
    energies = [lay.nominal_mev for lay in b.layers]
    lo, hi = min(energies), max(energies)
    out_range = [e for e in energies if e < machine.energy_min_mev - machine.energy_tol_mev
                 or e > machine.energy_max_mev + machine.energy_tol_mev]  # fmt: skip
    if out_range:
        a, z = machine.energy_min_mev, machine.energy_max_mev
        rows.append(_row("energy_range", "fail", f"{len(out_range)} 層的能量在機器範圍 {a:g}–{z:g} MeV 外"
                                                 f"（{min(out_range):g}–{max(out_range):g}）", name))  # fmt: skip
    else:
        rows.append(_row("energy_range", "ok", f"{len(energies)} 層、{lo:g}–{hi:g} MeV", name))
    if machine.energy_table_mev:
        off = [e for e in energies if min(abs(e - t) for t in machine.energy_table_mev) > machine.energy_tol_mev]
        if off:
            rows.append(_row("energy_table", "fail", f"{len(off)} 層的能量不在機器的能量表上（例如 {off[0]:g} MeV）",
                             name))  # fmt: skip
    if len(set(energies)) < len(energies):
        rows.append(_row("energy_repeat", "info", f"有 {len(energies) - len(set(energies))} 層的能量重複", name))
    hx, hy = machine.scan_half_mm
    outside = sum(1 for lay in b.layers for x, y in lay.positions_mm if abs(x) > hx or abs(y) > hy)
    if outside:
        rows.append(_row("scan_field", "fail", f"{outside} 個 spot 在最大掃描範圍（±{hx:g} × ±{hy:g} mm）外", name))
    mus = [spot_mu(m, b.unit, machine) / lay.paintings for lay in b.layers for m in lay.meterset]
    low = [m for m in mus if 0 < m < machine.min_spot_mu * (1 - MU_REL_TOL)]
    high = [m for m in mus if m > machine.max_spot_mu * (1 + MU_REL_TOL)]
    zero = sum(1 for m in mus if m <= 0)
    if low:
        rows.append(_row("min_spot_mu", "fail", f"{len(low)} 個 spot 每遍低於機器最小 {machine.min_spot_mu:g} MU（最小 "
                                                f"{min(low):.4g} MU）", name, count=len(low)))  # fmt: skip
    else:
        rows.append(_row("min_spot_mu", "ok", f"每 spot 每遍 ≥ {machine.min_spot_mu:g} MU（最小 {min(mus):.4g}）",
                         name))  # fmt: skip
    if high:
        rows.append(_row("max_spot_mu", "fail", f"{len(high)} 個 spot 超過機器最大 {machine.max_spot_mu:g} MU", name))
    if zero:
        rows.append(_row("zero_spots", "info", f"{zero} 個 spot 的權重是 0", name))
    total = b.total_meterset
    rel = abs(total - b.beam_meterset) / max(b.beam_meterset, 1e-12)
    if rel > METERSET_TOL:
        rows.append(_row("meterset_sum", "fail", f"spot 加總 {total:.4g} 跟 BeamMeterset {b.beam_meterset:.4g} 差 "
                                                 f"{100 * rel:.2f}%（FinalCumulativeMetersetWeight 與權重不一致）",
                         name))  # fmt: skip
    else:
        rows.append(_row("meterset_sum", "ok", f"spot 加總 ＝ BeamMeterset {b.beam_meterset:.4g} {b.unit}",
                         name))  # fmt: skip
    rows += _range_shifter_checks(b, machine)
    snouts = sorted({lay.snout_position_mm for lay in b.layers} - {None})
    if len(snouts) > 1:
        rows.append(_row("snout", "warn", f"snout 位置在射束裡會變（{snouts[0]:g}–{snouts[-1]:g} mm）：IHE-RO TPPC-ION "
                                          "要求固定；確認機器支援", name))  # fmt: skip
    if snouts and machine.snout_range_mm:
        a, z = machine.snout_range_mm
        bad = [s for s in snouts if not a <= s <= z]
        if bad:
            rows.append(_row("snout_range", "fail", f"snout 位置 {bad[0]:g} mm 在機器範圍 {a:g}–{z:g} mm 外", name))
    if machine.spot_tune_ids:
        unknown = sorted({lay.tune_id for lay in b.layers} - set(machine.spot_tune_ids) - {""})
        if unknown:
            rows.append(_row("tune_id", "warn", f"ScanSpotTuneID {', '.join(unknown)} 不在機器設定檔裡", name))
    if b.virtual_sad_mm == (0.0, 0.0):
        rows.append(_row("virtual_sad", "warn", "沒有 VirtualSourceAxisDistances：spot 位置的發散要另外確認", name))
    rows.append(_row("delivery_time", "info", f"估計照射時間 {delivery_time_s(b, machine):.0f} 秒（{len(b.layers)} 層、"
                                              f"{b.spot_count} 個 spot）", name))  # fmt: skip
    return rows


def _range_shifter_checks(b: Any, machine: IonMachine) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    used = [lay.range_shifter for lay in b.layers if lay.range_shifter]
    for rs in b.range_shifters:
        known = machine.range_shifter(rs["id"])
        if known is None:
            rs_id = rs["id"] or "（沒有 ID）"
            rows.append(_row("range_shifter", "fail", f"range shifter {rs_id} 不在機器設定檔裡", b.name))
    for rs in used:
        known = machine.range_shifter(rs.get("id") or "")
        if known and rs.get("wet_mm") is not None and abs(rs["wet_mm"] - known.wet_mm) > 0.5:
            rows.append(_row("range_shifter_wet", "fail", f"range shifter {known.id} 計畫寫 WET {rs['wet_mm']:g} mm、"
                                                          f"機器是 {known.wet_mm:g} mm", b.name))  # fmt: skip
            break
    if b.range_shifters and not used:
        rows.append(_row("range_shifter_unused", "warn", "射束定義了 range shifter，但沒有任何一層放進來", b.name))
    if used and len(used) < len(b.layers):
        rows.append(_row("range_shifter_partial", "info", f"{len(used)}／{len(b.layers)} 層放了 range shifter", b.name))
    if used and not any(r["status"] == "fail" for r in rows):
        ids = sorted({str(r.get("id") or "") for r in used})
        rows.append(_row("range_shifter", "ok", f"range shifter {', '.join(ids)}", b.name))
    return rows
