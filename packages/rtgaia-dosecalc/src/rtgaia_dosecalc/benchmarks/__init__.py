"""公開基準題：拿文獻上公認的參考結果檢查劑量引擎。

* `iccr2000`：Rogers & Mohan 在 ICCR 2000 提出的 Monte Carlo 比對題（水／鋁／肺／水板狀假體、18 MV 光子與
  20 MeV 電子），參考答案是 EGS4/PRESTA 的絕對劑量（每單位入射通量）。只檢查輸運，不需要射束模型與 MU 校正。

基準題的資料檔不在 repo 裡（授權沒寫明或不允許再散布）：放在 `validation_data_dir()`，缺檔時測試略過。
"""

from __future__ import annotations

import os
from pathlib import Path

ENV = "RTGAIA_VALIDATION_DATA"


def validation_data_dir() -> Path:
    """基準題資料的根目錄：環境變數 `RTGAIA_VALIDATION_DATA`，沒設就用 repo 根目錄的 `.rtgaia/validation-data`。"""
    if os.environ.get(ENV):
        return Path(os.environ[ENV])
    return Path(__file__).resolve().parents[5] / ".rtgaia" / "validation-data"
