"""質子 PBS 機器設定檔：計畫檢查要對照的機器限制（能量表、每 spot 的 MU 上下限、掃描範圍、range shifter、snout、
照射時間的模型）。

內建一台**示範機器**：數值是一般 PBS 機器的典型量級，不代表任何一台實機；能量範圍跟虛擬噴嘴（`nozzle.NOMINALS`
70–220 MeV）一致、每 MU 的質子數也一樣。實機的設定檔之後從合作中心的資料建（同一個格式）。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class RangeShifter:
    id: str
    wet_mm: float
    """水等效厚度。"""
    material: str = ""
    thickness_mm: float | None = None


@dataclass
class IonMachine:
    machine_id: str
    name: str
    names: list[str]
    """對得上的 `TreatmentMachineName`（不分大小寫）；空 ＝ 不限。"""
    energy_min_mev: float
    energy_max_mev: float
    energy_table_mev: list[float] | None = None
    """可用的標稱能量（None ＝ 範圍內連續）。"""
    energy_tol_mev: float = 0.05
    protons_per_mu: float = 1.0e8
    min_spot_mu: float = 0.01
    max_spot_mu: float = 100.0
    scan_half_mm: tuple[float, float] = (150.0, 200.0)
    """等中心平面上最大掃描範圍的半寬（x、y）。"""
    range_shifters: list[RangeShifter] = field(default_factory=list)
    snout_range_mm: tuple[float, float] | None = None
    spot_tune_ids: list[str] = field(default_factory=list)
    """認得的 `ScanSpotTuneID`（空 ＝ 不檢查）。"""
    layer_switch_s: float = 1.0
    spot_switch_ms: float = 2.0
    mu_per_s: float = 20.0
    """一個 spot 照射時的 MU 率（估照射時間用）。"""
    virtual_sad_mm: tuple[float, float] = (2000.0, 1800.0)
    """掃描磁鐵的虛擬射源距離（x、y；建計畫時寫進 VirtualSourceAxisDistances）。"""
    demo: bool = False
    note: str = ""

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    def range_shifter(self, rs_id: str) -> RangeShifter | None:
        return next((r for r in self.range_shifters if r.id.strip().upper() == rs_id.strip().upper()), None)

    def matches(self, machine_name: str) -> bool:
        return not self.names or machine_name.strip().lower() in [n.lower() for n in self.names]


def demo_machine() -> IonMachine:
    return IonMachine(
        machine_id="demo-pbs",
        name="Demo PBS machine",
        names=[],
        energy_min_mev=70.0,
        energy_max_mev=220.0,
        protons_per_mu=1.0e8,
        min_spot_mu=0.01,
        max_spot_mu=100.0,
        scan_half_mm=(150.0, 200.0),
        range_shifters=[RangeShifter("RS30", 30.0, "PMMA"), RangeShifter("RS57", 57.0, "PMMA")],
        snout_range_mm=(100.0, 500.0),
        layer_switch_s=1.0,
        spot_switch_ms=2.0,
        mu_per_s=20.0,
        demo=True,
        note="Typical PBS values for demonstration; not any real machine.",
    )


def builtin_machines() -> list[IonMachine]:
    return [demo_machine()]


def machine_for(machine_names: list[str], machine_id: str | None = None) -> tuple[IonMachine, bool]:
    """(設定檔, 是不是對到計畫的機器名稱)：指定 id 就用它；不然挑名稱對得上的；都沒有 → 示範機器。"""
    machines = builtin_machines()
    if machine_id:
        m = next((x for x in machines if x.machine_id == machine_id), None)
        if m is None:
            raise KeyError(f"沒有質子機器設定檔 {machine_id}")
        return m, all(m.matches(n) for n in machine_names) and bool(m.names)
    named = [m for m in machines if m.names and machine_names and all(m.matches(n) for n in machine_names)]
    if named:
        return named[0], True
    return demo_machine(), False
