"""用數字檢查 agent 畫的結構（模型自己說「畫好了」不可信）：體積在不在常見範圍、跟同一套結構集裡的其他結構重疊多少。

執行中每畫完一個就檢查，不過就退回重畫；最後的審閱表也顯示同一份結果。

常見範圍是成人的粗略範圍（文獻與臨床經驗的寬鬆值），只用來抓「錯得離譜」：把主動脈當腫瘤（256 cc 對 5 cm 腫瘤）、
點到食道當主動脈（50 cc）這種。管狀器官（脊髓、食道、氣管、主動脈）的體積跟掃描範圍有關，範圍放得更寬。
體積對了形狀也可能錯（把椎體當脊髓也是 60 cc），所以再看大小：管狀器官每張橫切面的寬度、其他器官的頭腳長度。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

import numpy as np

#: 正規化的名稱 → (最小 cc, 最大 cc)
RANGES: dict[str, tuple[float, float]] = {
    "lungs": (1500, 9000),
    "lung_l": (600, 4500),
    "lung_r": (700, 5000),
    "heart": (300, 1300),
    "esophagus": (8, 120),
    "spinalcord": (8, 150),
    "spinalcanal": (15, 250),
    "trachea": (10, 150),
    "aorta": (60, 700),
    "liver": (800, 3200),
    "kidney_l": (70, 350),
    "kidney_r": (70, 350),
    "spleen": (40, 700),
    "stomach": (80, 2000),
    "pancreas": (30, 160),
    "bladder": (40, 900),
    "rectum": (20, 250),
    "femur_head_l": (30, 250),
    "femur_head_r": (30, 250),
    "brain": (900, 1800),
    "brainstem": (12, 45),
    "parotid_l": (8, 60),
    "parotid_r": (8, 60),
    "mandible": (30, 130),
    "eye_l": (4, 14),
    "eye_r": (4, 14),
    "lens_l": (0.05, 0.6),
    "lens_r": (0.05, 0.6),
    "opticchiasm": (0.05, 2),
    "thyroid": (4, 60),
    "prostate": (10, 120),
}

#: 正規化的名稱 → 橫切面最寬幾 mm（每張軸向切面的左右、前後取大的，取各切面的第 75 百分位，少數切面寬不算）
MAX_WIDTH_MM: dict[str, float] = {
    "spinalcord": 25,
    "spinalcanal": 32,
    "esophagus": 40,
    "trachea": 45,
    "brainstem": 45,
    "eye_l": 35,
    "eye_r": 35,
    "lens_l": 15,
    "lens_r": 15,
}

#: 正規化的名稱 → 頭腳最長幾 mm（管狀器官跟掃描範圍有關，不限）
MAX_HEAD_FOOT_MM: dict[str, float] = {
    "lungs": 350,
    "lung_l": 340,
    "lung_r": 340,
    "heart": 180,
    "liver": 280,
    "kidney_l": 170,
    "kidney_r": 170,
    "spleen": 200,
    "pancreas": 150,
    "bladder": 160,
    "prostate": 80,
    "femur_head_l": 80,
    "femur_head_r": 80,
    "brain": 200,
    "brainstem": 70,
    "parotid_l": 90,
    "parotid_r": 90,
    "mandible": 130,
    "eye_l": 35,
    "eye_r": 35,
    "lens_l": 12,
    "lens_r": 12,
    "opticchiasm": 25,
    "thyroid": 90,
}

_ALIASES: dict[str, str] = {
    "lung": "lungs",
    "lungtotal": "lungs",
    "lungsboth": "lungs",
    "lungboth": "lungs",
    "lungsgtv": "lungs",
    "lunggtv": "lungs",
    "lungl": "lung_l",
    "leftlung": "lung_l",
    "lunglt": "lung_l",
    "lungleft": "lung_l",
    "lungr": "lung_r",
    "rightlung": "lung_r",
    "lungrt": "lung_r",
    "lungright": "lung_r",
    "oesophagus": "esophagus",
    "cord": "spinalcord",
    "spinal": "spinalcord",
    "spinalcordprv": "spinalcord",
    "aaorta": "aorta",
    "greatves": "aorta",
    "kidneyl": "kidney_l",
    "kidneyr": "kidney_r",
    "leftkidney": "kidney_l",
    "rightkidney": "kidney_r",
    "femurheadl": "femur_head_l",
    "femurheadr": "femur_head_r",
    "parotidl": "parotid_l",
    "parotidr": "parotid_r",
    "eyel": "eye_l",
    "eyer": "eye_r",
    "globel": "eye_l",
    "glober": "eye_r",
    "lensl": "lens_l",
    "lensr": "lens_r",
    "chiasm": "opticchiasm",
    "bowelbag": "",
}

_TARGET = re.compile(r"^(gtv|ctv|itv|ptv|igtv|tumou?r|primary|node|ln\d?|boost)", re.I)
_CONTAINER = re.compile(r"^(body|external|skin|patient|outline)", re.I)
# 推得的結構：PRV（器官外擴）、器官扣掉目標（Lungs-GTV）。名字裡有器官，但大小不是那個器官的
_DERIVED = re.compile(r"prv|[-−]\s*(gtv|ctv|itv|igtv|ptv)", re.I)
# 器官扣掉目標的「扣掉」那段：`Lungs-PTV_AI` → `Lungs`
_MINUS_TARGET = re.compile(r"\s*[-−]\s*(gtv|ctv|itv|igtv|ptv)\w*$", re.I)


def normalize(name: str) -> str:
    """`Lung_L_AI` → `lungl`；`SpinalCord` → `spinalcord`。"""
    n = re.sub(r"[_\s-]*ai$", "", name.strip(), flags=re.I)
    return re.sub(r"[^a-z0-9]", "", n.lower())


def canonical(name: str) -> str | None:
    # 器官扣掉目標（Lungs-PTV）跟器官本身同一類：跟兩肺、單側肺重疊是預期的
    key = normalize(_MINUS_TARGET.sub("", name.strip()))
    if key in RANGES:
        return key
    if key in _ALIASES:
        return _ALIASES[key] or None
    stripped = key.rstrip("0123456789")
    return _ALIASES.get(stripped) or (stripped if stripped in RANGES else None)


def is_target(name: str) -> bool:
    return bool(_TARGET.match(normalize(name)))


def is_container(name: str) -> bool:
    return bool(_CONTAINER.match(normalize(name)))


def is_derived(name: str) -> bool:
    """`SpinalCord_PRV05`、`Lungs-PTV`：從器官推得的，不套那個器官的體積、寬度、長度範圍（重疊照樣當同一個器官）。"""
    return bool(_DERIVED.search(name))


def expected_range(name: str) -> tuple[float, float] | None:
    key = None if is_derived(name) else canonical(name)
    return RANGES.get(key) if key else None


def size_mm(block: Any, spacing: Sequence[float]) -> tuple[float, float]:
    """mask（k, j, i）→（橫切面寬度 mm、頭腳長度 mm）；寬度見 `MAX_WIDTH_MM`。空的 → (0, 0)。"""
    blk = np.asarray(block) > 0
    ks = np.flatnonzero(blk.any(axis=(1, 2)))
    if ks.size == 0:
        return 0.0, 0.0
    sx, sy, sz = (float(v) for v in spacing)
    blk = blk[ks[0] : ks[-1] + 1]
    on = blk.any(axis=(1, 2))

    def span(a: np.ndarray) -> np.ndarray:
        # 每張切面在這個方向有體素的第一格到最後一格
        n = a.shape[1]
        first = np.argmax(a, axis=1)
        last = n - 1 - np.argmax(a[:, ::-1], axis=1)
        return (last - first + 1).astype(float)

    lr = span(blk.any(axis=1))[on] * sx
    ap = span(blk.any(axis=2))[on] * sy
    width = float(np.percentile(np.maximum(lr, ap), 75))
    return width, float((ks[-1] - ks[0] + 1) * sz)


def sphere_cc(diameter_cm: float) -> float:
    return 4.0 / 3.0 * np.pi * (diameter_cm / 2.0) ** 3


def _bbox(st: Any) -> tuple[np.ndarray, np.ndarray]:
    lo = np.asarray(st.offset_ijk, dtype=int)
    return lo, lo + np.asarray(st.size_ijk, dtype=int)


def overlap_voxels(a: Any, b: Any) -> int:
    """兩個同一 FoR 的結構重疊幾個體素（只比外框交集那一塊）。"""
    alo, ahi = _bbox(a)
    blo, bhi = _bbox(b)
    lo, hi = np.maximum(alo, blo), np.minimum(ahi, bhi)
    if np.any(hi <= lo):
        return 0

    def crop(st: Any, slo: np.ndarray) -> np.ndarray:
        s = lo - slo
        e = hi - slo
        return np.asarray(st.block)[s[2] : e[2], s[1] : e[1], s[0] : e[0]] > 0

    return int(np.count_nonzero(crop(a, alo) & crop(b, blo)))


def _skip_pair(a: str, b: str) -> bool:
    """預期會重疊的組合不算：外輪廓包住一切、目標在器官裡（肺裡的腫瘤）、目標套目標（GTV 在 CTV 裡）、
    同一個器官（重畫的 Heart_AI 對上一次的 Heart_AI、對人畫的 Heart）。"""
    if is_container(a) or is_container(b):
        return True
    if normalize(a) == normalize(b) or (canonical(a) is not None and canonical(a) == canonical(b)):
        return True
    ta, tb = is_target(a), is_target(b)
    if ta and tb:
        return True
    if ta or tb:
        organ = b if ta else a
        return canonical(organ) in ("lungs", "lung_l", "lung_r", "liver", "brain", "prostate")
    # 雙肺對單側肺（Lungs 與 Lung_L）
    ca, cb = canonical(a), canonical(b)
    return {ca, cb} <= {"lungs", "lung_l", "lung_r"}


def overlap_expected(a: str, b: str) -> bool:
    """這兩個結構重疊是正常的（見 `_skip_pair`）。"""
    return _skip_pair(a, b)


def check_structures(
    targets: list[Any],
    neighbours: list[Any],
    *,
    voxel_cc: float,
    expected: dict[str, tuple[float, float]] | None = None,
    overlap_fraction: float = 0.1,
    spacing: Sequence[float] | None = None,
) -> list[dict[str, Any]]:
    """每個目標一列：體積、常見範圍、重疊、旗標（`empty`、`too_small`、`too_large`、`too_wide`、`too_long`、`overlap`）。

    `neighbours`：要比重疊的結構（同一 FoR、同一套結構集；呼叫端挑好）。`expected`：structure_id → 範圍
    （目標用概述裡的大小換算，呼叫端給）。`spacing`：體素大小 mm（x, y, z），給了才看寬度與長度。
    """
    out: list[dict[str, Any]] = []
    for st in targets:
        vox = int(np.count_nonzero(st.block))
        vol = vox * voxel_cc
        rng = (expected or {}).get(st.structure_id) or expected_range(st.name)
        flags: list[str] = []
        if vox == 0:
            flags.append("empty")
        elif rng is not None and vol < rng[0]:
            flags.append("too_small")
        elif rng is not None and vol > rng[1]:
            flags.append("too_large")
        size: dict[str, float] | None = None
        key = None if is_derived(st.name) else canonical(st.name)
        if spacing is not None and vox > 0 and key is not None:
            width, length = size_mm(st.block, spacing)
            size = {"width": round(width, 1), "head_foot": round(length, 1)}
            if key in MAX_WIDTH_MM and width > MAX_WIDTH_MM[key]:
                flags.append("too_wide")
                size["max_width"] = MAX_WIDTH_MM[key]
            if key in MAX_HEAD_FOOT_MM and length > MAX_HEAD_FOOT_MM[key]:
                flags.append("too_long")
                size["max_head_foot"] = MAX_HEAD_FOOT_MM[key]
        overlaps = []
        for other in neighbours:
            if other.structure_id == st.structure_id or other.frame_of_reference_uid != st.frame_of_reference_uid:
                continue
            n = overlap_voxels(st, other)
            if n == 0:
                continue
            other_vox = int(np.count_nonzero(other.block))
            frac = n / max(1, min(vox, other_vox))
            expected_pair = _skip_pair(st.name, other.name)
            overlaps.append(
                {
                    "structure_id": other.structure_id,
                    "name": other.name,
                    "cc": round(n * voxel_cc, 2),
                    "fraction": round(frac, 3),
                    "expected": expected_pair,
                }
            )
            if not expected_pair and frac >= overlap_fraction and "overlap" not in flags:
                flags.append("overlap")
        out.append(
            {
                "structure_id": st.structure_id,
                "name": st.name,
                "volume_cc": round(vol, 2),
                "range_cc": [rng[0], rng[1]] if rng else None,
                "size_mm": size,
                "target": is_target(st.name),
                "overlaps": sorted(overlaps, key=lambda o: -o["cc"]),
                "flags": flags,
                "ok": not flags,
            }
        )
    return out
