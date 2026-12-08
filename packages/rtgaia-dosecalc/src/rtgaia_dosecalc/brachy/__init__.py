"""近接治療（brachytherapy）的劑量計算 —— 研究用。

## 組成

* `brachy_plan.py`：讀 DICOM 近接治療 RT Plan（射源、通道、停留點與時間；不支援的列原因拒算）。
* `isotopes.py`：半衰期、能譜、衰變。
* `sources.py`：射源資料庫（TG-43 參數表 ＋ Monte Carlo 的射源幾何）；內建只有示範射源，共識資料放本機目錄。
* `tg43.py`：AAPM TG-43U1 的劑量率（線射源 2D、1D），GPU（CuPy）或 CPU。
* `mc.py`：模型為本的劑量（TG-186 的方向）：低能光子 GPU Monte Carlo，CT 的組織與密度、介質中的劑量（研究選項）。
* `engine.py`：劑量計算引擎 `brachy`（`dosecalc` 工作用）。

## 量與單位

TG-43 是**水中的劑量**（整個病人當水、無限大的散射體、不管施源器與遮蔽）；Monte Carlo 是介質中的劑量
（D_m,m，或選 D_w,m）。射源強度用空氣比釋動能強度 S_K（U ＝ µGy m² h⁻¹ ＝ cGy cm² h⁻¹），劑量率常數 Λ 是
cGy h⁻¹ U⁻¹。
"""

from __future__ import annotations

from typing import Any


def status() -> dict[str, Any]:
    """TG-43 只需要 numpy（有 CuPy 與 GPU 會快很多）：一直能用。Monte Carlo 要 GPU，截面要用 OpenTOPAS 映像裡的
    Geant4 算（第一次；之後快取）。"""
    from .. import gpumc
    from ..engines.topas import status as topas_status

    gpu = gpumc.status()
    reason = "" if gpu.get("ready") else str(gpu.get("reason") or "")
    if not reason:
        t = topas_status()
        if not t.get("ready"):
            reason = f"截面要用 OpenTOPAS 映像裡的 Geant4 算：{t.get('reason')}"
    return {"ready": True, "reason": "", "gpu": bool(gpu.get("ready")), "mc_ready": not reason, "mc_reason": reason}
