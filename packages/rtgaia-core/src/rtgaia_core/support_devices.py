"""床板與固定裝置的模型庫：裝置 ＝ 幾層水平的板（厚度、材料、密度）＋ 選配的 rails；放進計畫 CT 就是幾個帶材料覆寫的
結構（`interpreted_type` SUPPORT），劑量計算照一般的密度覆寫處理（光子、電子、質子都一樣）。

* **為什麼要**：CT 上掃到的床跟治療床不一定一樣（CT 床、治療床、有沒有延伸板）；質子穿過床板與板子的 WET 要算對
  （公開量測：平板延伸 5.39 mm、咬塊 5.35 mm，TPS 跟量測差 −0.07～0.65 mm）。TPS 從 CT 推的板子 SPR 常偏低 ——
  用材料與密度描述的模型比較可靠，量到的 WET 另外記著比較。
* **幾何**（病人座標 LPS）：板的上表面 ＝ 病人躺的那一面，往重力方向（仰臥 +y、俯臥 −y）一層一層往下；左右以
  `center_mm`（LPS x）為中心、寬 `width_mm`；縱向（z）整個 CT，或給 `length_mm` 時以 `z_center_mm` 為中心。
  rails 是兩側對稱的長條（離中心 `offset_mm`、寬、高、從上表面往下的深度）。
* **移除掃到的床**（`remove_below`）：上表面以下、裝置以外、身體以外的體素設成空氣（另一個結構）。
* **內建的裝置都是示範用**（通用的碳纖維床板、質子用薄床板、頭頸板），不代表任何廠牌型號；科部量過的裝置由管理者
  新增（`app_setting` 的 `support_devices`）。
"""

from __future__ import annotations

import math
import time
import uuid
from typing import Any

import numpy as np

SETTINGS_KEY = "support_devices"
KINDS = ("couch", "board", "headrest", "mask", "other")
AIR_DENSITY = 0.0012
MAX_LAYERS = 12
MAX_RAILS = 4

BUILTIN_DEVICES: list[dict[str, Any]] = [
    {
        "device_id": "builtin-cf-couch", "name": "Generic carbon-fibre couch top (demo)", "kind": "couch",
        "width_mm": 530.0, "length_mm": None,
        "layers": [
            {"name": "Skin top", "thickness_mm": 2.0, "material": "carbonfibre", "density": 1.5},
            {"name": "Core", "thickness_mm": 46.0, "material": "pmifoam", "density": 0.052},
            {"name": "Skin bottom", "thickness_mm": 2.0, "material": "carbonfibre", "density": 1.5},
        ],
        "rails": [{"offset_mm": 245.0, "width_mm": 30.0, "height_mm": 50.0, "depth_mm": 0.0,
                   "material": "carbonfibre", "density": 0.6}],
        "wet_measured_mm": None, "demo": True, "builtin": True,
        "note": "Typical sandwich construction (carbon-fibre skins, foam core); not any particular product.",
    },
    {
        "device_id": "builtin-proton-couch", "name": "Generic thin proton couch top (demo)", "kind": "couch",
        "width_mm": 500.0, "length_mm": None,
        "layers": [
            {"name": "Skin top", "thickness_mm": 1.5, "material": "carbonfibre", "density": 1.5},
            {"name": "Core", "thickness_mm": 40.0, "material": "pmifoam", "density": 0.052},
            {"name": "Skin bottom", "thickness_mm": 1.5, "material": "carbonfibre", "density": 1.5},
        ],
        "rails": [], "wet_measured_mm": None, "demo": True, "builtin": True,
        "note": "Sized to a WET of about 6 mm, the order of published measurements of proton couch tops.",
    },
    {
        "device_id": "builtin-hn-board", "name": "Generic head-and-neck board (demo)", "kind": "board",
        "width_mm": 300.0, "length_mm": 500.0,
        "layers": [{"name": "Board", "thickness_mm": 3.0, "material": "carbonfibre", "density": 1.5}],
        "rails": [], "wet_measured_mm": None, "demo": True, "builtin": True,
        "note": "A flat carbon-fibre board; place its centre at the head.",
    },
]  # fmt: skip


def _material(key: str) -> dict[str, Any]:
    from rtgaia_dosecalc.ct_calibration import IMPLANT_MATERIALS

    return IMPLANT_MATERIALS[key]


def layer_wet_mm(layer: dict[str, Any]) -> float:
    """這一層（或 rail）垂直穿過的 WET 估算：厚度 × 密度 × 質量阻擋本領比（Bethe，100 MeV）。"""
    from rtgaia_dosecalc.proton.patient import bethe_spr_per_density

    m = _material(layer["material"])
    t = float(layer.get("thickness_mm") or layer.get("height_mm") or 0.0)
    return t * float(layer["density"]) * bethe_spr_per_density(m["composition"], m.get("mean_ev"))


def summary(dev: dict[str, Any]) -> dict[str, Any]:
    layers = list(dev.get("layers") or [])
    return {
        **{k: dev.get(k) for k in ("device_id", "name", "kind", "width_mm", "length_mm", "wet_measured_mm", "demo",
                                   "builtin", "note", "created_by", "created_at")},  # fmt: skip
        "layers": layers,
        "rails": list(dev.get("rails") or []),
        "thickness_mm": round(sum(float(x["thickness_mm"]) for x in layers), 3),
        "wet_estimated_mm": round(sum(layer_wet_mm(x) for x in layers), 2),
        "rail_wet_estimated_mm": [round(layer_wet_mm(r), 2) for r in dev.get("rails") or []],
    }


def builtin_devices() -> list[dict[str, Any]]:
    return [dict(d) for d in BUILTIN_DEVICES]


def _num(raw: Any, name: str, lo: float, hi: float, problems: list[str], *, optional: bool = False) -> float | None:
    if raw is None and optional:
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        v = math.nan
    if not (lo <= v <= hi):
        problems.append(f"{name} 要在 {lo:g}–{hi:g}")
        return None
    return v


def _piece(raw: Any, what: str, problems: list[str], *, rail: bool = False) -> dict[str, Any] | None:
    from rtgaia_dosecalc.ct_calibration import IMPLANT_MATERIALS

    if not isinstance(raw, dict):
        problems.append(f"{what} 格式不對")
        return None
    key = str(raw.get("material") or "")
    if key not in IMPLANT_MATERIALS:
        problems.append(f"{what} 的 material 要是材料表裡的（{'、'.join(IMPLANT_MATERIALS)}）")
        return None
    dens = _num(raw.get("density", IMPLANT_MATERIALS[key]["density"]), f"{what} 的密度", 0.001, 25.0, problems)
    out: dict[str, Any] = {"material": key, "density": dens}
    if rail:
        for k, lo, hi in (("offset_mm", 0.0, 600.0), ("width_mm", 1.0, 200.0), ("height_mm", 1.0, 200.0),
                          ("depth_mm", 0.0, 200.0)):  # fmt: skip
            out[k] = _num(raw.get(k, 0.0 if k == "depth_mm" else None), f"{what} 的 {k}", lo, hi, problems)
    else:
        out["name"] = str(raw.get("name") or what)[:40]
        out["thickness_mm"] = _num(raw.get("thickness_mm"), f"{what} 的厚度（mm）", 0.1, 300.0, problems)
    return out


def check_device(body: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """管理者新增的裝置：名稱、種類、寬（與選配的長）、1–12 層、0–4 組 rails、選配量到的 WET。"""
    problems: list[str] = []
    if not isinstance(body, dict):
        return None, ["內容要是物件"]
    name = str(body.get("name") or "").strip()
    if not name:
        problems.append("要有名稱")
    kind = str(body.get("kind") or "other")
    if kind not in KINDS:
        problems.append(f"kind 要是 {'、'.join(KINDS)}")
    width = _num(body.get("width_mm"), "寬（mm）", 10.0, 1000.0, problems)
    length = _num(body.get("length_mm"), "長（mm）", 10.0, 3000.0, problems, optional=True)
    raw_layers = body.get("layers")
    if not isinstance(raw_layers, list) or not 1 <= len(raw_layers) <= MAX_LAYERS:
        problems.append(f"要有 1–{MAX_LAYERS} 層")
        raw_layers = []
    layers = [_piece(x, f"第 {i + 1} 層", problems) for i, x in enumerate(raw_layers)]
    raw_rails = body.get("rails") or []
    if not isinstance(raw_rails, list) or len(raw_rails) > MAX_RAILS:
        problems.append(f"rails 最多 {MAX_RAILS} 組")
        raw_rails = []
    rails = [_piece(x, f"第 {i + 1} 組 rail", problems, rail=True) for i, x in enumerate(raw_rails)]
    wet = _num(body.get("wet_measured_mm"), "量到的 WET（mm）", 0.0, 300.0, problems, optional=True)
    if problems:
        return None, problems
    return {"name": name[:80], "kind": kind, "width_mm": width, "length_mm": length, "layers": layers, "rails": rails,
            "wet_measured_mm": wet, "note": str(body.get("note") or "")[:400], "demo": False,
            "builtin": False}, []  # fmt: skip


def new_record(draft: dict[str, Any], *, user: str) -> dict[str, Any]:
    return {**draft, "device_id": f"dev-{uuid.uuid4().hex[:12]}", "created_by": user,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}  # fmt: skip


# ── 放進 CT ──────────────────────────────────────────────────────────────────────


def down_sign(position: str) -> float:
    """重力方向在 LPS y 上的正負：仰臥（HFS、FFS）+1、俯臥（HFP、FFP）−1；側臥不支援。"""
    p = position.upper()
    if p in ("HFS", "FFS"):
        return 1.0
    if p in ("HFP", "FFP"):
        return -1.0
    raise ValueError(f"擺位 {position} 不支援放床板（只支援仰臥、俯臥）")


def _slice_world(grid: Any, k: int) -> np.ndarray:
    ni, nj, _nk = grid.size
    jj, ii = np.meshgrid(np.arange(nj), np.arange(ni), indexing="ij")
    idx = np.stack([ii, jj, np.full(ii.shape, k)], axis=-1).reshape(-1, 3).astype(np.float64)
    return grid.index_to_world(idx).reshape(nj, ni, 3)


def body_mask_from_hu(hu: np.ndarray, threshold: float = -350.0) -> np.ndarray:
    """沒有 EXTERNAL 結構時的身體：HU > −350 開運算（切開貼著背的薄床板殼）後最大的連通區。"""
    from scipy import ndimage

    m = ndimage.binary_opening(hu > threshold, iterations=2)
    lab, n = ndimage.label(m)
    if n == 0:
        return m
    sizes = ndimage.sum(m, lab, index=np.arange(1, n + 1))
    return lab == (int(np.argmax(sizes)) + 1)


def suggest_top(grid: Any, body: np.ndarray, position: str) -> dict[str, float]:
    """床板上表面的建議位置：身體在重力方向最遠的那一點（背）；左右中心 ＝ 身體的左右中點。"""
    sign = down_sign(position)
    ks = np.flatnonzero(body.any(axis=(1, 2)))
    if not len(ks):
        raise ValueError("CT 上找不到身體")
    down, xs = [], []
    for k in ks[:: max(1, len(ks) // 40)]:
        w = _slice_world(grid, int(k))
        sel = body[k]
        down.append(float((w[..., 1][sel] * sign).max()))
        xs += [float(w[..., 0][sel].min()), float(w[..., 0][sel].max())]
    top = max(down) * sign
    return {"top_mm": round(top, 1), "center_mm": round(0.5 * (min(xs) + max(xs)), 1)}


def device_masks(grid: Any, device: dict[str, Any], position: str, top_mm: float, center_mm: float,
                 z_center_mm: float | None = None) -> list[tuple[dict[str, Any], np.ndarray]]:  # fmt: skip
    """每一層與每一條 rail 在 `grid` 上的遮罩（(k, j, i) bool）：`[(那一層的描述, 遮罩), ...]`。"""
    sign = down_sign(position)
    ni, nj, nk = grid.size
    width = float(device["width_mm"])
    length = device.get("length_mm")
    pieces: list[tuple[dict[str, Any], float, float, float, float]] = []  # (描述, 深度起、迄, 左右起、迄)
    d = 0.0
    for lay in device["layers"]:
        t = float(lay["thickness_mm"])
        pieces.append((lay, d, d + t, center_mm - width / 2, center_mm + width / 2))
        d += t
    for i, r in enumerate(device.get("rails") or []):
        d0, h = float(r.get("depth_mm") or 0.0), float(r["height_mm"])
        off, w = float(r["offset_mm"]), float(r["width_mm"])
        for side, s in (("L", 1.0), ("R", -1.0)):
            lo, hi = center_mm + s * off - w / 2, center_mm + s * off + w / 2
            pieces.append(({**r, "name": f"Rail {i + 1}{side}", "thickness_mm": h}, d0, d0 + h, lo, hi))
    masks = [np.zeros((nk, nj, ni), dtype=bool) for _ in pieces]
    for k in range(nk):
        w = _slice_world(grid, k)
        depth = (w[..., 1] - top_mm) * sign
        if length is not None:
            zc = z_center_mm if z_center_mm is not None else 0.0
            if abs(float(w[..., 2].mean()) - zc) > float(length) / 2:
                continue
        x = w[..., 0]
        for m, (_p, a, b, lo, hi) in zip(masks, pieces, strict=True):
            m[k] = (depth >= a) & (depth < b) & (x >= lo) & (x <= hi)
    return [(p[0], m) for p, m in zip(pieces, masks, strict=True)]


def removal_mask(grid: Any, position: str, top_mm: float, devices: np.ndarray, body: np.ndarray | None) -> np.ndarray:
    """上表面以下、裝置以外、身體以外的體素（掃到的床、桌子）→ 設成空氣。"""
    sign = down_sign(position)
    ni, nj, nk = grid.size
    out = np.zeros((nk, nj, ni), dtype=bool)
    for k in range(nk):
        w = _slice_world(grid, k)
        out[k] = (w[..., 1] - top_mm) * sign >= 0.0
    out &= ~devices
    if body is not None:
        out &= ~body
    return out


def crop(mask: np.ndarray) -> tuple[np.ndarray, tuple[int, int, int]] | None:
    """(k, j, i) 遮罩 → (裁到外框的 uint8 block, offset_ijk)；空的回 None。"""
    nz = np.argwhere(mask)
    if not len(nz):
        return None
    lo, hi = nz.min(axis=0), nz.max(axis=0) + 1
    block = mask[lo[0] : hi[0], lo[1] : hi[1], lo[2] : hi[2]].astype(np.uint8)
    return block, (int(lo[2]), int(lo[1]), int(lo[0]))
