"""在當日影像（CBCT、重新模擬的 CT）上算劑量：影像照已提交的對位剛性重取樣到計畫 CT 的網格 →「虛擬 CT」，之後
跟一般的劑量計算一樣（射束、結構、劑量都在計畫空間；結果直接跟計畫劑量比）。

* **對位**：影像的 FrameGroup（REG、自動或手動對位）；不同空間又沒對位 → 拒算。對位的意思是「當天照對位修正了
  擺位」，算的是那一天的解剖在原本的等中心下的劑量。
* **視野外**：CBCT 的視野常比病人小（頭腳方向更短）—— 視野外用計畫 CT 補，報告補了多少（身體裡的比例）。
* **HU**（`hu_method`）：
  - `histogram`（CBCT 預設）：視野內、身體裡的 HU 分位數對到計畫 CT 同一區域的分位數（單調映射）—— CBCT 的
    HU 有散射與杯狀偏差，這是不需要校正曲線的常用作法；解剖變化大時映射會偏。
  - `calibration`：用影像自己掃描儀的校正曲線（設定頁的 CT 校正，照廠牌／型號／kVp 對）換成質量密度，再換回
    計畫 CT 曲線上的 HU（虛擬 CT 只能有一條曲線）。
  - `override`：分區覆寫（空氣、肺、軟組織、骨，門檻 `OVERRIDE_CLASSES`）—— 最穩、最粗。
"""

from __future__ import annotations

from typing import Any

import numpy as np

HU_METHODS = ("histogram", "calibration", "override")
QUANTILES = np.linspace(0.5, 99.5, 100)
OVERRIDE_CLASSES = (
    # (上界 HU（不含）, 名稱, 指定的 HU)；最後一類沒有上界
    (-850.0, "air", -1000.0),
    (-350.0, "lung", -750.0),
    (250.0, "soft_tissue", 20.0),
    (float("inf"), "bone", 700.0),
)
BODY_HU = -400.0
"""身體（算視野比例、直方圖的區域）：計畫 CT 的 HU 高於這個。"""


class DailyImageError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _monotone(x: np.ndarray) -> np.ndarray:
    return np.maximum.accumulate(x)


def histogram_map(src: np.ndarray, ref: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """分位數對分位數：(來源的節點, 對應的參考值)，兩邊都單調。"""
    a = _monotone(np.percentile(src, QUANTILES))
    b = _monotone(np.percentile(ref, QUANTILES))
    keep = np.r_[True, np.diff(a) > 1e-6]
    return a[keep], b[keep]


def override_hu(values: np.ndarray) -> np.ndarray:
    out = np.empty_like(values)
    lo = -np.inf
    for hi, _name, hu in OVERRIDE_CLASSES:
        out[(values >= lo) & (values < hi)] = hu
        lo = hi
    return out


def calibration_hu(values: np.ndarray, image_cal: dict[str, Any], ct_cal: dict[str, Any]) -> np.ndarray:
    """影像曲線的質量密度 → 計畫 CT 曲線上同密度的 HU。"""
    from rtgaia_dosecalc import ct_calibration as cc

    dens = cc.density_of(image_cal, values)
    lo, hi = cc.hu_range(ct_cal)
    table_hu = np.arange(lo, min(hi, 4000.0) + 1.0, 1.0)
    table_d = _monotone(cc.density_of(ct_cal, table_hu))
    keep = np.r_[True, np.diff(table_d) > 1e-9]
    return np.interp(dens, table_d[keep], table_hu[keep]).astype(np.float32)


def virtual_ct(
    session: Any, ct: Any, image: Any, *, ct_hu: np.ndarray, hu_method: str, image_calibration: dict[str, Any] | None,
    ct_calibration: dict[str, Any],
) -> tuple[np.ndarray, dict[str, Any]]:  # fmt: skip
    """`image` 重取樣到 `ct` 的網格（`ct_hu` 是計畫 CT 的 HU）→ (虛擬 CT 的 HU, 說明)。"""
    from .dose_ops import resample_onto

    if hu_method not in HU_METHODS:
        raise DailyImageError("BAD_HU_METHOD", f"HU 的處理要是 {'、'.join(HU_METHODS)}")
    fg = {g.series_id: g for g in session.frame_groups}
    if image.series_id not in fg or ct.series_id not in fg:
        raise DailyImageError("NO_FRAME_GROUP", "這組影像沒有對位資訊")
    g_img, g_ct = fg[image.series_id], fg[ct.series_id]
    same_space = image.frame_of_reference_uid == ct.frame_of_reference_uid
    source = g_img.registration.source if g_img.registration else "none"
    if not same_space and source in ("none",):
        raise DailyImageError("NOT_REGISTERED", "這組影像跟計畫 CT 不在同一個空間、也還沒對位：先在「對位」做剛性配準")
    from .auto_registration import outside_view

    values = np.asarray(image.image(image.grid, 0), dtype=np.float32)
    values = np.where(outside_view(values), np.nan, values)  # 視野外的填值不是解剖
    on_ct = resample_onto(values, image.grid, g_img.matrix, ct.grid, g_ct.matrix).astype(np.float32)
    fov = np.isfinite(on_ct)
    body = ct_hu > BODY_HU
    if not (fov & body).any():
        raise DailyImageError("NO_OVERLAP", "這組影像對位後跟計畫 CT 的身體沒有重疊")
    info: dict[str, Any] = {
        "image_series_id": image.series_id,
        "modality": str(image.modality),
        "registration": source if not same_space else "same_frame",
        "hu_method": hu_method,
        "fov_body_fraction": round(float((fov & body).sum()) / max(int(body.sum()), 1), 4),
    }
    inside = on_ct[fov]
    if hu_method == "histogram":
        region = fov & body
        a, b = histogram_map(on_ct[region], ct_hu[region])
        inside = np.interp(inside, a, b).astype(np.float32)
        def pct(x: np.ndarray) -> list[float]:
            return [round(float(v), 1) for v in np.percentile(x, (5, 50, 95))]

        info["histogram"] = {"image_p5_p50_p95": pct(on_ct[region]), "ct_p5_p50_p95": pct(ct_hu[region])}
    elif hu_method == "override":
        inside = override_hu(inside)
        info["override_classes"] = [{"name": n, "below_hu": None if hi == float("inf") else hi, "hu": hu}
                                    for hi, n, hu in OVERRIDE_CLASSES]  # fmt: skip
    else:
        if image_calibration is None:
            raise DailyImageError("NO_CALIBRATION", "沒有這組影像掃描儀的校正曲線")
        inside = calibration_hu(inside, image_calibration, ct_calibration)
    out = ct_hu.copy()
    out[fov] = inside
    return out, info
