"""引擎登錄：名字 → `run(input, workdir, progress) -> CalcResult`。引擎在自己的行程裡跑（`cli.py`）。"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

PIPELINE_TEST = "pipeline-test"
TOPAS = "topas"
GPU = "gpu"
CCCS = "cccs"
PROTON = "proton"
BRACHY = "brachy"

Progress = Callable[[str, float, str], None]


def get(name: str) -> Callable[..., Any]:
    if name == PIPELINE_TEST:
        from .pipeline_test import run

        return run
    if name == TOPAS:
        from .topas import run

        return run
    if name == GPU:
        from ..gpumc.engine import run

        return run
    if name == CCCS:
        from ..cccs.engine import run

        return run
    if name == PROTON:
        from ..proton.plan_dose import run

        return run
    if name == BRACHY:
        from ..brachy.engine import run

        return run
    raise KeyError(f"沒有引擎 {name}")


def available() -> list[dict[str, Any]]:
    """這台機器上能用的引擎（API 列給介面）：OpenTOPAS 要有 docker、映像與 Geant4 物理資料；GPU 引擎另外要 CuPy 與
    NVIDIA GPU；測試引擎只在
    `RTGAIA_DOSECALC_TEST_ENGINE=1` 時列出（它不是劑量計算）。"""
    from .. import gpumc
    from .topas import status

    topas_status = status()
    out: list[dict[str, Any]] = [{"name": TOPAS, **topas_status}]
    gpu = gpumc.status()
    if gpu["ready"] and not topas_status["ready"]:
        # 物理表在 OpenTOPAS 映像裡的 Geant4 產生：映像不能用，GPU 引擎也不能用
        gpu = {"ready": False, "reason": f"物理表要用 OpenTOPAS 映像產生：{topas_status.get('reason')}"}
    if gpu["ready"]:
        from ..gpumc.engine import ENGINE_VERSION

        gpu = {**gpu, "version": ENGINE_VERSION}
    # 能用 GPU 就排第一（介面預設選第一個能用的）：統計量大一百倍，雜訊不再主導比對結果；OpenTOPAS 當參考引擎
    out.insert(0 if gpu["ready"] else len(out), {"name": GPU, **gpu})
    # CCCS（GPU，collapsed cone）：逆向計畫的快速引擎；也能當第二個獨立的演算法（同樣要物理表與 GPU）
    cccs = dict(gpu)
    if cccs["ready"]:
        from ..cccs.engine import ENGINE_VERSION as CCCS_VERSION

        cccs["version"] = CCCS_VERSION
    out.append({"name": CCCS, **cccs, "deterministic": True})
    # 質子（GPU Monte Carlo，RT Ion Plan）：同樣要物理表與 GPU；只給質子計畫用
    proton = {k: v for k, v in gpu.items() if k != "version"}
    if proton["ready"]:
        from ..proton.plan_dose import ENGINE_VERSION as PROTON_VERSION

        proton["version"] = PROTON_VERSION
    out.append({"name": PROTON, **proton, "protons_only": True})
    # 近接治療（TG-43；有 GPU 時另有研究用的 Monte Carlo）：只給近接治療計畫用
    from ..brachy import status as brachy_status
    from ..brachy.engine import ENGINE_VERSION as BRACHY_VERSION

    out.append({"name": BRACHY, **brachy_status(), "version": BRACHY_VERSION, "brachy_only": True,
                "deterministic": True})
    if os.environ.get("RTGAIA_DOSECALC_TEST_ENGINE") == "1":
        out.append({"name": PIPELINE_TEST, "ready": True, "reason": "", "test_only": True})
    return out


def cancel(label: str) -> None:
    """停掉這個工作在引擎那邊還在跑的東西（OpenTOPAS 的容器）。引擎行程本身由呼叫端殺掉。"""
    from .topas import cancel as topas_cancel

    try:
        topas_cancel(label)
    except Exception:  # noqa: BLE001 - 取消是盡力而為：沒有 docker 也不能讓取消失敗
        pass
