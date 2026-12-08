"""BNCT 輸運的輸出格式（參考引擎跟硼濃度／加權／照射量那一層之間的約定）。後處理那一層用 `component_maps.read`
讀同一個目錄（它把每個沒有 `_sd` 的陣列都當成分量圖；`meta.json` 要有 `grid`）。

一次計算 ＝ 一個目錄：

```
components.npz   陣列都在劑量網格 (k, j, i)、float32：
                   boron_gy_per_ppm   硼劑量，每 MU、每 ppm ¹⁰B（Gy／MU／ppm；ppm ＝ µg ¹⁰B／g 組織）
                   nitrogen_gy        氮劑量 ¹⁴N(n,p)（Gy／MU；用的是那個體素組成的 N 質量分率）
                   fast_neutron_gy    快中子（其他中子 kerma：H 等的彈性反衝、其他帶電粒子通道、捕獲反衝；Gy／MU）
                   photon_gy          光子劑量（輸運：¹H(n,γ) 2.2 MeV、射束 γ、¹⁰B 的 478 keV、Cl 等的捕獲 γ；Gy／MU）
                   thermal_flux       熱中子注量（< 0.5 eV，cm⁻²／MU）
                   epithermal_flux    超熱中子注量（0.5 eV–10 keV，cm⁻²／MU）
                   fast_flux          快中子注量（> 10 keV，cm⁻²／MU）
                   <上面每個>_sd       相對統計不確定度（1σ，0–1；沒有值的 NaN）
                   nitrogen_fraction  每個體素用的 N 質量分率
                   density_g_cm3      每個體素的質量密度
meta.json        版本、射源（id、是否示範、監測量單位、每 MU 的射源粒子數）、網格、材質表、引擎／版本／資料庫、
                 歷史數、秒數、輸運時放的硼濃度、說明
```

劑量都是**介質劑量**、**物理劑量**（沒有加權）；空氣（密度 < 0.02 g/cm³）的體素是 0。劑量分解成立的條件見
`engine.py`：照射當天的硼濃度跟 `transport_boron_ppm` 差不多（±20–30%）時，硼劑量 ＝ 濃度 × boron_gy_per_ppm。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

FORMAT_VERSION = 1
DOSE_KEYS = ("boron_gy_per_ppm", "nitrogen_gy", "fast_neutron_gy", "photon_gy")
FLUX_KEYS = ("thermal_flux", "epithermal_flux", "fast_flux")
KEYS = DOSE_KEYS + FLUX_KEYS
EXTRA_KEYS = ("nitrogen_fraction", "density_g_cm3")
FLUX_GROUPS_EV = {"thermal": [0.0, 0.5], "epithermal": [0.5, 1e4], "fast": [1e4, 2e7]}
NPZ = "components.npz"
META = "meta.json"


@dataclass
class Components:
    arrays: dict[str, np.ndarray]
    """`KEYS` 每一個（(k, j, i) float32，每 MU）。"""
    sd: dict[str, np.ndarray]
    """`KEYS` 每一個的相對不確定度。"""
    nitrogen_fraction: np.ndarray
    density_g_cm3: np.ndarray
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        missing = [k for k in KEYS if k not in self.arrays or k not in self.sd]
        if missing:
            raise ValueError(f"BNCT components missing: {missing}")
        shape = self.arrays[KEYS[0]].shape
        for k in KEYS:
            if self.arrays[k].shape != shape or self.sd[k].shape != shape:
                raise ValueError(f"BNCT component {k} has shape {self.arrays[k].shape}, expected {shape}")

    @property
    def shape(self) -> tuple[int, ...]:
        return tuple(self.arrays[KEYS[0]].shape)

    def write(self, directory: str | Path) -> None:
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        out: dict[str, np.ndarray] = {}
        for k in KEYS:
            out[k] = np.ascontiguousarray(self.arrays[k], dtype=np.float32)
            out[f"{k}_sd"] = np.ascontiguousarray(self.sd[k], dtype=np.float32)
        out["nitrogen_fraction"] = np.ascontiguousarray(self.nitrogen_fraction, dtype=np.float32)
        out["density_g_cm3"] = np.ascontiguousarray(self.density_g_cm3, dtype=np.float32)
        tmp = d / f"{NPZ}.tmp{os.getpid()}.npz"
        np.savez_compressed(tmp, **out)
        os.replace(tmp, d / NPZ)
        meta = {"format_version": FORMAT_VERSION, **self.meta}
        tmpj = d / f"{META}.tmp{os.getpid()}"
        tmpj.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmpj, d / META)

    @classmethod
    def read(cls, directory: str | Path) -> Components:
        d = Path(directory)
        meta = json.loads((d / META).read_text(encoding="utf-8"))
        # 後處理那一層（`component_maps`）寫的檔沒有版本欄：當成第 1 版
        if meta.get("format_version", FORMAT_VERSION) != FORMAT_VERSION:
            raise ValueError(f"BNCT components format {meta.get('format_version')}, expected {FORMAT_VERSION}")
        with np.load(d / NPZ) as z:
            arrays = {k: z[k] for k in KEYS}
            sd = {k: z[f"{k}_sd"] for k in KEYS}
            shape = arrays[KEYS[0]].shape
            nf = z["nitrogen_fraction"] if "nitrogen_fraction" in z.files else np.full(shape, np.nan, np.float32)
            rho = z["density_g_cm3"] if "density_g_cm3" in z.files else np.full(shape, np.nan, np.float32)
            return cls(arrays, sd, nf, rho, meta)

    def physical_dose(self, boron_ppm: np.ndarray | float, monitor_units: float = 1.0) -> dict[str, np.ndarray]:
        """物理劑量（Gy，**沒有加權**）：硼 ＝ 濃度 × 每 ppm；其他三項跟硼無關。加權與照射量在後處理那一層。"""
        b = np.asarray(boron_ppm, dtype=np.float64)
        return {
            "boron": monitor_units * b * self.arrays["boron_gy_per_ppm"],
            "nitrogen": monitor_units * self.arrays["nitrogen_gy"].astype(np.float64),
            "fast_neutron": monitor_units * self.arrays["fast_neutron_gy"].astype(np.float64),
            "photon": monitor_units * self.arrays["photon_gy"].astype(np.float64),
        }
