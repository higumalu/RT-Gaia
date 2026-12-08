"""結構的密度覆寫套到計畫 CT：劑量計算與逆向計畫在封包前把覆寫區域的 CT 值換掉。

TPS（例如 Eclipse 的 assigned HU）對床板、支撐裝置、假牙偽影、bolus、咬合器指定密度，匯出時寫在 RTSTRUCT 的
`ROIPhysicalPropertiesSequence`（相對電子密度等）。TPS 算劑量時用的是覆寫後的密度 —— 我們重算時不照做，比對就不公平
（PROTEAS 的 SRS 計畫有四個：支撐裝置 1.07、偽影 1.05、牙齒 2.46、咬合器 0.41）。

做法跟 TPS 一樣「指定 HU」：在 CT 校正曲線上找出這個密度對應的 HU（`ct_calibration.hu_for_override`），把結構裡的
體素換成它 —— 所有引擎（OpenTOPAS、GPU Monte Carlo、CCCS、逆向計畫）吃的都是同一份 HU，結果自然一致，材質也跟著
那個 HU 的 Schneider 段。曲線表達不了的值（比曲線最重的還重）夾到端點並在報告裡標出來。

**材料覆寫**（`property` ＝ MATERIAL，植入物與裝置：鈦、鈦合金、不鏽鋼、鈷鉻合金、金、PMMA、矽膠 ——
`ct_calibration.IMPLANT_MATERIALS`）不改 HU（曲線表達不了組成）：另外回一組 CT 網格上的「材料代號 ＋ 1」與密度，各引擎
把那些體素換成自己表裡的植入物材質（OpenTOPAS 不支援，劑量計算的準備會擋）。

* 只套靜態結構（不是 4D 某一幀的）、跟 CT 同一個空間或有配準的。
* 依結構清單的順序套，重疊的地方後面的贏（報告列出每個結構實際蓋到幾個體素）。
"""

from __future__ import annotations

from typing import Any

import numpy as np
from rtgaia_dosecalc import ct_calibration as cc


def apply(
    session: Any, ct: Any, hu: np.ndarray, calibration: dict[str, Any]
) -> tuple[np.ndarray, list[dict[str, Any]], tuple[np.ndarray, np.ndarray] | None]:
    """回 `(覆寫後的 HU, 報告, 材料覆寫)`；沒有覆寫 → 原陣列、空報告、None。`hu` 是 CT 網格 (k, j, i)；材料覆寫是
    同形狀的 (uint8 材料代號 ＋ 1, float32 密度)，沒有材料覆寫的結構時是 None。"""
    from .planning_jobs import rasterize

    entries = [
        e for e in session.structure_list()
        if e.get("density_override") and e.get("frame_count") in (None, 1) and not e.get("temporal_group_id")
    ]  # fmt: skip
    if not entries:
        return hu, [], None
    out = np.array(hu, dtype=np.float32, copy=True)
    report: list[dict[str, Any]] = []
    code: np.ndarray | None = None
    density: np.ndarray | None = None
    for e in entries:
        dens = e["density_override"]
        if dens.get("property") == "MATERIAL":
            key = str(dens.get("material") or "")
            if key not in cc.IMPLANT_KEYS:
                continue
            mask = rasterize(session, e["structure_id"], ct.grid, ct.frame_of_reference_uid)
            if code is None or density is None:
                code = np.zeros(out.shape, dtype=np.uint8)
                density = np.zeros(out.shape, dtype=np.float32)
            code[mask] = cc.IMPLANT_KEYS.index(key) + 1
            density[mask] = float(dens["value"])
            report.append({
                "structure_id": e["structure_id"], "name": e.get("name"), "property": "MATERIAL", "material": key,
                "material_name": cc.IMPLANT_MATERIALS[key]["name"], "value": float(dens["value"]),
                "source": dens.get("source"), "hu": None, "achieved": float(dens["value"]), "clamped": False,
                "voxels": int(mask.sum()),
            })  # fmt: skip
            continue
        target_hu, achieved, clamped = cc.hu_for_override(calibration, str(dens["property"]), float(dens["value"]))
        mask = rasterize(session, e["structure_id"], ct.grid, ct.frame_of_reference_uid)
        n = int(mask.sum())
        if n:
            out[mask] = target_hu
            if code is not None and density is not None:  # 後面的贏：蓋掉前面的材料覆寫
                code[mask] = 0
                density[mask] = 0.0
        report.append({
            "structure_id": e["structure_id"], "name": e.get("name"), "property": dens["property"],
            "value": float(dens["value"]), "source": dens.get("source"), "hu": round(float(target_hu), 1),
            "achieved": round(float(achieved), 4), "clamped": bool(clamped), "voxels": n,
        })  # fmt: skip
    return out, report, (code, density) if code is not None and density is not None else None
