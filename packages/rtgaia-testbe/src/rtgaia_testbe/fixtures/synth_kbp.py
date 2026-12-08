"""知識導向計畫（KBP）用的合成病例 —— 零 PHI、完全確定性、劑量是解析函數（預測可以手算）。

每個病例跟 `synth_plan` 同一個水假體 CT 與 6X 計畫，結構：

* `PTV_60`：等中心半徑 30 mm 的球；
* `SpinalCord`：中線後方半徑 6 mm、|z| ≤ 30 mm 的圓柱（在劑量網格裡），離 PTV 表面 `gap` mm（每個病例不同）；
* `Lt Parotid`：(60, 0, 15) 半徑 10 mm 的球（每個病例一樣）；
* `BODY`。

RTDOSE（PLAN、引用計畫）＝ 60 Gy × f(d)，d 是到 PTV 表面的距離：PTV 裡 1、外面 exp(−d／15 mm)。器官離 target 越近
劑量越高 —— 跟 OVH 的假設一致，所以「比較近的病例做得到的劑量」就是預測。
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from .synth4d import Case, _sphere_at, _write_ct_series, _write_rtstruct, uid
from .synth_beams import DOSE_SCALE, _dose, _dose_grid
from .synth_plan import GEOM, ISO, _hu, _plan

PTV_R = 30.0
CORD_R = 6.0
FALLOFF_MM = 15.0
RX_GY = 60.0


def dose_counts() -> np.ndarray:
    (ni, nj, nk), sp, origin = _dose_grid()
    kk, jj, ii = np.meshgrid(np.arange(nk), np.arange(nj), np.arange(ni), indexing="ij")
    p = np.stack([origin[0] + ii * sp, origin[1] + jj * sp, origin[2] + kk * sp], axis=-1) - np.asarray(ISO)
    d = np.linalg.norm(p, axis=-1) - PTV_R
    gy = RX_GY * np.where(d <= 0, 1.0, np.exp(-np.maximum(d, 0) / FALLOFF_MM))
    return np.round(gy / DOSE_SCALE).astype(np.uint32)


def build_case(root: Path, gap_mm: float) -> Case:
    key = f"kbp{int(gap_mm):02d}"
    case = Case(case_id=key, title=f"KBP 合成病例：脊髓離 PTV {gap_mm:g} mm", modality="CT", pattern="kbp",
                source=["synthetic"], root=root)  # fmt: skip
    case.patient_id = f"SYNKBP-{int(gap_mm):02d}"
    for_uid = uid("for", key)
    ct = _write_ct_series(case, key="ct", number=1, description="synth KBP CT", for_uid=for_uid, values=_hu,
                          image_type=["ORIGINAL", "PRIMARY", "AXIAL"], geom=GEOM, role="ct")  # fmt: skip
    plan_sop = uid("plan-sop", key)
    _plan(case, for_uid, plan_sop)
    cy = PTV_R + gap_mm + CORD_R

    def cylinder(cx: float, cyy: float, r: float, half_z: float):  # type: ignore[no-untyped-def]
        return lambda z: (cx, cyy, z, r) if abs(z) <= half_z else None

    rs = _write_rtstruct(
        case, ct, for_uid=for_uid, key="rs", label="synth KBP RS",
        rois=[
            ("PTV_60", "PTV", (255, 0, 0), _sphere_at(ISO, PTV_R)),
            ("SpinalCord", "ORGAN", (255, 255, 0), cylinder(0.0, cy, CORD_R, 30.0)),
            ("Lt Parotid", "ORGAN", (0, 255, 255), _sphere_at((60.0, 0.0, 15.0), 10.0)),
            ("BODY", "EXTERNAL", (0, 255, 0), cylinder(0.0, 0.0, 88.0, 85.0)),
        ],
    )  # fmt: skip
    dose = _dose(case, for_uid=for_uid, plan_sop=plan_sop, key="tps", description="synth KBP dose", summation="PLAN",
                 counts=dose_counts(), beam=None, number=3)  # fmt: skip
    case.expected = {"ct_series_instance_uid": ct.series_uid, "rtstruct_series_instance_uid": rs,
                     "dose_series_instance_uid": dose, "plan_series_instance_uid": uid("plan-series", key),
                     "gap_mm": gap_mm}  # fmt: skip
    case.write_expected()
    return case


def build(out: Path, gaps: tuple[float, ...] = (5.0, 15.0, 25.0, 35.0)) -> list[Case]:
    return [build_case(out / f"kbp{int(g):02d}", g) for g in gaps]
