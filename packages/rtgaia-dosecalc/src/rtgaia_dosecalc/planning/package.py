"""逆向計畫的工作封包：輸入與輸出都是一個目錄（跟劑量計算的封包同一種做法）。

輸入（API 行程寫）：

```
input.json   版本、CT 與計算網格、CT 校正曲線、射束模型、結構清單、條件組、情境（技術、射束、選項）、臨床計畫
ct_hu.npy    CT（HU，float32，(k, j, i)）
masks.npz    每個結構在計算網格上的遮罩（uint8 0/1，(k, j, i)；鍵 m0、m1…，對照在 input.json 的 structures）
             ＋ 取樣點（鍵 s0、s1…；`sampling`：(n, 4) float32 的點或 uint8 位元；沒有就在體素中心評估）
report.npy   報劑量的體素（uint8，計算網格）：身體 ＋ 體外的實體物件；其他當空氣（劑量另存 `dose_air.npy`，只顯示）
```

輸出（工作行程寫）：`progress.json`、`result.json`（候選計畫、評估、做不到的報告、時間）、
`<candidate>/dose.npy`（計算網格，整個療程 Gy）、`<candidate>/intensity_<n>.npy`（理想通量，每次 MU）。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_geom import Grid

from ..delivery import Delivery

FORMAT_VERSION = 1


@dataclass
class PlanInput:
    ct_hu: np.ndarray
    ct_grid: Grid
    calc_grid: Grid
    calibration: dict[str, Any]
    beam_model: dict[str, Any]
    structures: list[dict[str, Any]]
    """`{structure_id, name, role: target|oar|body, key}`。"""
    masks: dict[str, np.ndarray]
    """structure_id → (k, j, i) bool。"""
    goalset: dict[str, Any]
    scenario: dict[str, Any]
    clinical: Delivery | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    subs: dict[str, np.ndarray] = field(default_factory=dict)
    """structure_id → 取樣點（`sampling`：(n, 4) float32 的點，或 (k, j, i) uint8 的子取樣位元）。"""
    material_override: np.ndarray | None = None
    """CT 網格上的材料覆寫（同 `package.CalcInput`）。"""
    override_density: np.ndarray | None = None
    report: np.ndarray | None = None
    """計算網格上報劑量的體素（bool）：身體（BODY，沒有就用 CT 推的）往外一個體素 ＋ 體外的實體物件（床、面罩）。
    沒有（舊封包）→ 只有密度判斷的空氣不報。"""

    def write(self, directory: str | Path) -> None:
        d = Path(directory)
        d.mkdir(parents=True, exist_ok=True)
        np.save(d / "ct_hu.npy", np.ascontiguousarray(self.ct_hu, dtype=np.float32))
        if self.material_override is not None and self.override_density is not None:
            np.save(d / "material_override.npy", np.ascontiguousarray(self.material_override, dtype=np.uint8))
            np.save(d / "override_density.npy", np.ascontiguousarray(self.override_density, dtype=np.float32))
        keys = {}
        arrays = {}
        for i, s in enumerate(self.structures):
            key = f"m{i}"
            keys[s["structure_id"]] = key
            arrays[key] = np.ascontiguousarray(self.masks[s["structure_id"]], dtype=np.uint8)
            if s["structure_id"] in self.subs:
                sub = self.subs[s["structure_id"]]
                arrays[f"s{i}"] = np.ascontiguousarray(sub, dtype=np.float32 if sub.ndim == 2 else np.uint8)
        np.savez_compressed(d / "masks.npz", **arrays)
        if self.report is not None:
            np.save(d / "report.npy", np.ascontiguousarray(self.report, dtype=np.uint8))
        doc = {
            "format_version": FORMAT_VERSION,
            "ct_grid": self.ct_grid.to_wire(),
            "calc_grid": self.calc_grid.to_wire(),
            "calibration": self.calibration,
            "beam_model": self.beam_model,
            "structures": [{**s, "key": keys[s["structure_id"]]} for s in self.structures],
            "goalset": self.goalset,
            "scenario": self.scenario,
            "clinical": self.clinical.to_wire() if self.clinical is not None else None,
            "meta": self.meta,
        }
        _atomic_json(d / "input.json", doc)

    @classmethod
    def read(cls, directory: str | Path) -> PlanInput:
        d = Path(directory)
        doc = json.loads((d / "input.json").read_text(encoding="utf-8"))
        if doc.get("format_version") != FORMAT_VERSION:
            raise ValueError(f"逆向計畫封包版本 {doc.get('format_version')}，這一版只認 {FORMAT_VERSION}")
        z = np.load(d / "masks.npz")
        masks = {s["structure_id"]: z[s["key"]].astype(bool) for s in doc["structures"]}
        return cls(
            subs=_subs(z, doc["structures"]),
            ct_hu=np.load(d / "ct_hu.npy"),
            ct_grid=Grid.from_wire(doc["ct_grid"]),
            calc_grid=Grid.from_wire(doc["calc_grid"]),
            calibration=doc["calibration"],
            beam_model=doc["beam_model"],
            structures=list(doc["structures"]),
            masks=masks,
            goalset=doc["goalset"],
            scenario=doc["scenario"],
            clinical=Delivery.from_wire(doc["clinical"]) if doc.get("clinical") else None,
            meta=dict(doc.get("meta") or {}),
            material_override=np.load(d / "material_override.npy") if (d / "material_override.npy").exists() else None,
            override_density=np.load(d / "override_density.npy") if (d / "override_density.npy").exists() else None,
            report=np.load(d / "report.npy").astype(bool) if (d / "report.npy").exists() else None,
        )


EDGE_DENSITY_LIMIT = 0.1
"""密度比這個低、四周一半以上是不報的體素（`air_edge`）也不報（g/cm³）。"""


def not_reported(inp: PlanInput, rho: np.ndarray, mat: np.ndarray) -> np.ndarray:
    """計算網格上不報劑量的體素：密度判斷的空氣，以及（封包有範圍時）身體與實體物件以外的地方 —— 頭旁邊 CT 讀
    −950～−900 的空氣密度 0.05～0.1 g/cm³，過得了密度門檻，Monte Carlo 在那裡的「介質劑量」高又雜。"""
    from ..engines.topas import AIR_DENSITY_LIMIT

    return unreported(inp, (rho < AIR_DENSITY_LIMIT) | (mat == 0), rho)


def unreported(inp: PlanInput, air: np.ndarray, rho: np.ndarray) -> np.ndarray:
    """`air`（引擎不算的體素）＋ 封包範圍以外 ＋ 貼著它們的低密度孤立體素（`air_edge`）。"""
    out = air if inp.report is None else air | ~inp.report
    return out | air_edge(out, rho)


def air_edge(air: np.ndarray, rho: np.ndarray) -> np.ndarray:
    """皮膚邊上、密度剛過空氣門檻（< `EDGE_DENSITY_LIMIT`）而且 26 個鄰居有一半以上不報的體素：幾乎是空氣的
    部分體積。質量很小，Monte Carlo 的介質劑量雜訊大到不能用 —— 一個肺癌 VMAT 計畫前胸皮膚上一個 0.025 g/cm³
    的體素 80.4 Gy（σ 4.2 Gy；同一組開口 CCCS 最高 65.8），周圍的點內插只剩它有值、全拿它的值，身體 D0.03cc 報
    75 Gy、硬限制沒過，MC 修正輪判「沒有進展」停在第一輪。一般的皮膚表面（平的一面，9 個鄰居是空氣）、床板與
    bolus（密度高）不受影響。計算網格外當成有值（CT 頭腳的邊界不是皮膚）。"""
    from scipy.ndimage import convolve

    k = np.ones((3, 3, 3), dtype=np.uint8)
    k[1, 1, 1] = 0
    n = convolve(air.astype(np.uint8), k, mode="constant", cval=0)
    return ~air & (n >= 13) & (rho < EDGE_DENSITY_LIMIT)


def write_result(directory: str | Path, doc: dict[str, Any]) -> None:
    _atomic_json(Path(directory) / "result.json", doc)


def read_result(directory: str | Path) -> dict[str, Any]:
    return json.loads((Path(directory) / "result.json").read_text(encoding="utf-8"))


def _atomic_json(path: Path, doc: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _subs(z: Any, structures: list[dict[str, Any]]) -> dict[str, np.ndarray]:
    out = {}
    for s in structures:
        key = "s" + str(s["key"])[1:]
        if key in z.files:
            out[s["structure_id"]] = z[key]
    return out


def read_subs(directory: str | Path) -> dict[str, np.ndarray]:
    """子取樣點（導航評估用）；舊的封包沒有 → 空。"""
    d = Path(directory)
    doc = json.loads((d / "input.json").read_text(encoding="utf-8"))
    return _subs(np.load(d / "masks.npz"), doc["structures"])


def read_masks(directory: str | Path) -> tuple[dict[str, np.ndarray], list[dict[str, Any]], Grid]:
    """只讀結構遮罩、結構清單與計算網格（導航評估用，不讀 CT）。"""
    d = Path(directory)
    doc = json.loads((d / "input.json").read_text(encoding="utf-8"))
    z = np.load(d / "masks.npz")
    masks = {s["structure_id"]: z[s["key"]].astype(bool) for s in doc["structures"]}
    return masks, list(doc["structures"]), Grid.from_wire(doc["calc_grid"])
