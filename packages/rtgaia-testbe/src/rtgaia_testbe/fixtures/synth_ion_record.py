"""合成的 RT Ion Beams Treatment Record（質子 PBS 的照射記錄）—— 照 `synth_ion_plan` 的計畫「照」一次，可以加擾動。

零 PHI、完全確定性（擾動用固定的亂數種子）。記錄的寫法：

* `ReferencedRTPlanSequence` 指向計畫；每個照到的射束一個 `TreatmentSessionIonBeamSequence` 項目（射束編號、
  `CurrentFractionNumber`、`Specified／DeliveredPrimaryMeterset`、`TreatmentTerminationStatus`）。
* `IonControlPointDeliverySequence` 跟計畫一樣每層一對控制點（`ReferencedControlPointIndex` 指回計畫的控制點），
  第一點寫實際的 `ScanSpotPositionMap`、`ScanSpotMetersetsDelivered`（絕對量，單位照 `PrimaryDosimeterUnit`）、
  `ScanSpotSizesDelivered`、`ScanSpotTimeOffset`；第二點的 spot meterset 全為 0。
* 擾動（`RecordPerturbation`）：位置與 meterset 的高斯雜訊、位置的系統偏移、meterset 的系統倍率、整層沒照
  （`drop_layer`）、照到一半停（`terminate_at`：射束照到某個比例就停，狀態 MACHINE／OPERATOR）、spot 換順序
  （`reorder`：`ScanSpotReordered` ＝ YES ＋ `ScanSpotPrescribedIndices`，1 起算）、不寫位置、改單位（只改標籤，或給
  `protons_per_mu` 真的換算 MU ↔ NP）。

`write(case, plan_path, sop_uid, perturb, name)` 寫進 `case.root / "RR"`，回傳路徑與期望值。
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pydicom
from pydicom.dataset import Dataset
from pydicom.sequence import Sequence

from .synth4d import Case, _base, _save, uid

RT_ION_RECORD_SOP = "1.2.840.10008.5.1.4.1.1.481.9"
RT_ION_PLAN_SOP = "1.2.840.10008.5.1.4.1.1.481.8"
SPOT_TIME_US = 2000.0
"""每個 spot 的照射時間（µs；`ScanSpotTimeOffset` 用）。"""


@dataclass
class RecordPerturbation:
    position_sigma_mm: float = 0.0
    """每個 spot 的 x、y 各加這麼大的高斯雜訊（mm）。"""
    meterset_sigma_pct: float = 0.0
    """每個 spot 的 meterset 乘上 (1 ＋ N(0, σ))（％）。"""
    shift_mm: tuple[float, float] = (0.0, 0.0)
    """所有 spot 的系統偏移（等中心平面，IEC BLD x、y）。"""
    meterset_scale: float = 1.0
    drop_layer: tuple[int, int] | None = None
    """(射束編號, 層的索引 0 起)：這一層整層沒照（不寫進記錄）。"""
    terminate_at: tuple[int, float, str] | None = None
    """(射束編號, 照到計畫 meterset 的比例, 狀態)：照到這裡就停；最後一個 spot 只照一部分，之後的不寫。"""
    truncated_spots: str = "omit"
    """照到一半的那一層：`omit`（只寫照到的 spot）或 `zeros`（全部寫，沒照到的 meterset 為 0）。"""
    reorder: bool = False
    beams: tuple[int, ...] | None = None
    """記錄裡有哪些射束（None ＝ 全部）。"""
    fraction: int = 1
    write_positions: bool = True
    unit: str | None = None
    """記錄的 `PrimaryDosimeterUnit`（None ＝ 跟計畫一樣）。"""
    protons_per_mu: Callable[[float], float] | None = None
    """單位跟計畫不同時：給這個（標稱能量 → 每 MU 質子數）就把 meterset 真的換算成 `unit`；沒給只改標籤。"""
    delivery_type: str = "TREATMENT"
    seed: int = 1


def _floats(v: Any) -> list[float]:
    if v is None:
        return []
    if isinstance(v, (int, float)):
        return [float(v)]
    return [float(x) for x in v]


def _plan_layers(beam: Any, mu: float) -> list[dict[str, Any]]:
    """計畫射束 → 每層（有權重的控制點）的控制點索引、能量、spot 位置、每 spot 的絕對 meterset。"""
    final = float(beam.FinalCumulativeMetersetWeight)
    energy = None
    out = []
    for n, cp in enumerate(beam.IonControlPointSequence):
        if "NominalBeamEnergy" in cp:
            energy = float(cp.NominalBeamEnergy)
        w = _floats(cp.get("ScanSpotMetersetWeights"))
        if not w or not any(w):
            continue
        pos = _floats(cp.ScanSpotPositionMap)
        out.append({"cp": int(cp.get("ControlPointIndex", n)), "energy": energy,
                    "xy": np.asarray(pos, dtype=np.float64).reshape(-1, 2),
                    "mu": np.asarray(w, dtype=np.float64) * mu / final,
                    "fwhm": _floats(cp.get("ScanningSpotSize")) or [8.0, 8.0],
                    "tune": str(cp.get("ScanSpotTuneID") or "")})  # fmt: skip
    return out


def write(case: Case, plan_path: str | Path, sop_uid: str, perturb: RecordPerturbation | None = None,
          name: str = "RR.synthPBS.dcm", series_number: int = 903) -> tuple[Path, dict[str, Any]]:  # fmt: skip
    p = perturb or RecordPerturbation()
    rng = np.random.default_rng(p.seed)
    plan = pydicom.dcmread(str(plan_path))
    mus = {int(rb.ReferencedBeamNumber): float(rb.BeamMeterset)
           for rb in plan.FractionGroupSequence[0].ReferencedBeamSequence}  # fmt: skip
    ds = _base(case, sop_class=RT_ION_RECORD_SOP, sop_uid=sop_uid, modality="RTRECORD",
               series_uid=uid(f"ionrecord-series-{name}", case.case_id), series_number=series_number,
               description=f"synth PBS treatment record fx{p.fraction}", for_uid=None)  # fmt: skip
    ds.InstanceNumber = p.fraction
    ds.TreatmentDate = "20260105"
    ds.TreatmentTime = f"{8 + p.fraction % 10:02d}3000"
    ref = Dataset()
    ref.ReferencedSOPClassUID = RT_ION_PLAN_SOP
    ref.ReferencedSOPInstanceUID = str(plan.SOPInstanceUID)
    ds.ReferencedRTPlanSequence = Sequence([ref])
    machine = Dataset()
    machine.TreatmentMachineName = str(plan.IonBeamSequence[0].TreatmentMachineName)
    machine.Manufacturer = "Synthetic"
    ds.TreatmentMachineSequence = Sequence([machine])
    ds.NumberOfFractionsPlanned = int(plan.FractionGroupSequence[0].NumberOfFractionsPlanned)
    plan_unit = str(plan.IonBeamSequence[0].PrimaryDosimeterUnit)
    unit = p.unit or plan_unit

    def factor(energy: float) -> float:
        """計畫的 meterset → 記錄單位的倍率。"""
        if unit == plan_unit or p.protons_per_mu is None:
            return 1.0
        per = p.protons_per_mu(energy)
        return per if plan_unit == "MU" else 1.0 / per

    ds.PrimaryDosimeterUnit = unit
    items = []
    expected: dict[str, Any] = {"beams": {}, "unit": unit, "plan_sop_uid": str(plan.SOPInstanceUID)}
    for b in plan.IonBeamSequence:
        number = int(b.BeamNumber)
        if p.beams is not None and number not in p.beams:
            continue
        layers = _plan_layers(b, mus[number])
        planned_total = float(sum(lay["mu"].sum() for lay in layers))
        stop_at = (p.terminate_at[1] * planned_total) if p.terminate_at and p.terminate_at[0] == number else None
        status = p.terminate_at[2] if stop_at is not None else "NORMAL"  # type: ignore[index]
        delivered_so_far = 0.0
        written_so_far = 0.0
        stopped = False
        cps = []
        spot_count = 0
        first = b.IonControlPointSequence[0]
        for k, lay in enumerate(layers):
            if stopped:
                break
            if p.drop_layer == (number, k):
                continue
            n = len(lay["mu"])
            order = rng.permutation(n) if p.reorder else np.arange(n)
            xy = lay["xy"][order] + np.asarray(p.shift_mm)
            if p.position_sigma_mm > 0:
                xy = xy + rng.normal(0.0, p.position_sigma_mm, size=xy.shape)
            mu = lay["mu"][order] * p.meterset_scale
            if p.meterset_sigma_pct > 0:
                mu = mu * (1.0 + rng.normal(0.0, p.meterset_sigma_pct / 100.0, size=mu.shape))
            mu = np.maximum(mu, 0.0)
            keep = n
            if stop_at is not None:
                cum = delivered_so_far + np.cumsum(mu)
                over = np.nonzero(cum >= stop_at)[0]
                if over.size:
                    i = int(over[0])
                    mu = mu.copy()
                    before = float(cum[i - 1]) if i else delivered_so_far
                    mu[i] = max(0.0, stop_at - before)
                    keep = i + 1
                    stopped = True
            if keep < n:
                if p.truncated_spots == "zeros":
                    mu = mu.copy()
                    mu[keep:] = 0.0
                else:
                    xy, mu, order = xy[:keep], mu[:keep], order[:keep]
            delivered_so_far += float(mu.sum())
            f = factor(float(lay["energy"]))
            written = mu * f
            written_so_far += float(written.sum())
            spot_count += int(np.count_nonzero(mu))
            sizes = np.repeat(np.asarray([lay["fwhm"][:2]], dtype=np.float64), len(mu), axis=0)
            sizes = sizes * (1.0 + rng.normal(0.0, 0.02, size=sizes.shape))
            for half in (0, 1):
                cp = Dataset()
                cp.ReferencedControlPointIndex = lay["cp"] + half
                cp.NominalBeamEnergy = lay["energy"]
                cp.ScanSpotTuneID = lay["tune"]
                cp.NumberOfScanSpotPositions = len(mu)
                if p.write_positions:
                    cp.ScanSpotPositionMap = [float(v) for v in xy.reshape(-1)]
                cp.ScanSpotMetersetsDelivered = [float(v) for v in written] if half == 0 else [0.0] * len(mu)
                if half == 0:
                    cp.ScanSpotSizesDelivered = [float(v) for v in sizes.reshape(-1)]
                    cp.ScanSpotTimeOffset = [SPOT_TIME_US * i for i in range(len(mu))]
                    cp.ScanSpotReordered = "YES" if p.reorder else "NO"
                    if p.reorder:
                        # PS3.3 C.8.8.26：從 1 起算（1 ＝ 計畫的第一個 spot）
                        cp.ScanSpotPrescribedIndices = [int(i) + 1 for i in order]
                cp.NumberOfPaintings = 1
                cp.SpecifiedMeterset = float(sum(x["mu"].sum() * factor(float(x["energy"]))
                                                 for x in layers[: k + half]))
                cp.DeliveredMeterset = written_so_far if half else written_so_far - float(written.sum())
                if not cps:
                    cp.GantryAngle = float(first.GantryAngle)
                    cp.PatientSupportAngle = float(first.get("PatientSupportAngle") or 0.0)
                    cp.TreatmentControlPointDate = ds.TreatmentDate
                    cp.TreatmentControlPointTime = ds.TreatmentTime
                cps.append(cp)
        item = Dataset()
        item.ReferencedBeamNumber = number
        item.BeamName = str(b.BeamName)
        item.BeamType = "STATIC"
        item.RadiationType = "PROTON"
        item.ScanMode = "MODULATED"
        item.TreatmentMachineName = str(b.TreatmentMachineName)
        item.PrimaryDosimeterUnit = unit
        item.TreatmentDeliveryType = p.delivery_type
        item.CurrentFractionNumber = p.fraction
        item.TreatmentTerminationStatus = status
        if status != "NORMAL":
            item.TreatmentTerminationCode = "SYN-STOP"
        item.TreatmentVerificationStatus = "VERIFIED"
        item.SpecifiedPrimaryMeterset = float(sum(x["mu"].sum() * factor(float(x["energy"])) for x in layers))
        item.DeliveredPrimaryMeterset = written_so_far
        item.NumberOfControlPoints = len(cps)
        item.IonControlPointDeliverySequence = Sequence(cps)
        items.append(item)
        expected["beams"][number] = {"planned": planned_total, "delivered": delivered_so_far, "spots": spot_count,
                                     "termination": status, "layers": len(cps) // 2,
                                     "delivered_recorded": written_so_far}  # fmt: skip
    ds.TreatmentSessionIonBeamSequence = Sequence(items)
    path = case.root / "RR" / name
    _save(ds, path)
    expected["series_instance_uid"] = str(ds.SeriesInstanceUID)
    return path, expected
