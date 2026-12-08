"""依治療部位的標準 OAR 清單：概述太簡短（例：「畫肺部OAR」）時，Agent 的計畫至少要有這些。

副駕駛把它併進模型列的清單（缺的補上；「雙肺」拆成左右肺分開畫，雙肺改成推得的）；自動駕駛在開執行時拿到同一份。
名稱照 TG-263；外輪廓（External）用結構運算畫，不用 nnInteractive。
"""

from __future__ import annotations

import re
from typing import Any

_EXTERNAL = {"name": "External", "type": "oar", "method": "op", "description": "body outline, from the image threshold"}


def _oar(name: str, description: str) -> dict[str, Any]:
    return {"name": name, "type": "oar", "method": "draw", "description": description}


def _derived(name: str, description: str) -> dict[str, Any]:
    return {"name": name, "type": "oar", "method": "derived", "description": description}


_LUNGS = [_oar("Lung_R", "right lung"), _oar("Lung_L", "left lung")]
_LUNGS_SUM = _derived("Lungs", "Lung_L + Lung_R")

SITES: list[tuple[str, re.Pattern[str], list[dict[str, Any]]]] = [
    (
        "esophagus",
        re.compile(r"esophag|oesophag|食道", re.I),
        [_EXTERNAL, *_LUNGS, _oar("Heart", "heart"), _oar("SpinalCord", "spinal cord"), _LUNGS_SUM],
    ),
    (
        "breast",
        re.compile(r"breast|乳", re.I),
        [_EXTERNAL, *_LUNGS, _oar("Heart", "heart"), _LUNGS_SUM],
    ),
    (
        "thorax",
        re.compile(r"lung|nsclc|sclc|thora|mesothel|mediastin|肺|胸|縱膈", re.I),
        [
            _EXTERNAL,
            *_LUNGS,
            _oar("Heart", "heart"),
            _oar("Esophagus", "oesophagus"),
            _oar("SpinalCord", "spinal cord"),
            _LUNGS_SUM,
        ],
    ),
    (
        "head_neck",
        re.compile(
            r"nasophar|oropharyn|hypophar|laryn|\boral\b|tongue|head.?and.?neck|h&n|鼻咽|口咽|喉|口腔|舌|頭頸", re.I
        ),
        [
            _EXTERNAL,
            _oar("SpinalCord", "spinal cord"),
            _oar("Brainstem", "brainstem"),
            _oar("Parotid_R", "right parotid gland"),
            _oar("Parotid_L", "left parotid gland"),
            _oar("Mandible", "mandible"),
        ],
    ),
    (
        "brain",
        re.compile(r"brain|glioma|glioblastoma|\bgbm\b|meningioma|腦", re.I),
        [
            _EXTERNAL,
            _oar("Brainstem", "brainstem"),
            _oar("Eye_R", "right eye"),
            _oar("Eye_L", "left eye"),
            _oar("OpticChiasm", "optic chiasm"),
        ],
    ),
    (
        "liver",
        re.compile(r"liver|hepat|hcc|肝", re.I),
        [
            _EXTERNAL,
            _oar("Liver", "liver"),
            _oar("Stomach", "stomach"),
            _oar("Kidney_R", "right kidney"),
            _oar("Kidney_L", "left kidney"),
            _oar("SpinalCord", "spinal cord"),
        ],
    ),
    (
        "pancreas",
        re.compile(r"pancrea|胰", re.I),
        [
            _EXTERNAL,
            _oar("Liver", "liver"),
            _oar("Stomach", "stomach"),
            _oar("Kidney_R", "right kidney"),
            _oar("Kidney_L", "left kidney"),
            _oar("SpinalCord", "spinal cord"),
        ],
    ),
    (
        "pelvis",
        re.compile(
            r"prostat|rectum|rectal|cervix|\buter|endometr|bladder|\banal\b|pelvi|攝護腺|前列腺|直腸|子宮|膀胱|肛|骨盆",
            re.I,
        ),
        [
            _EXTERNAL,
            _oar("Bladder", "urinary bladder"),
            _oar("Rectum", "rectum"),
            _oar("Femur_Head_R", "right femoral head"),
            _oar("Femur_Head_L", "left femoral head"),
        ],
    ),
]


def standard_rois(summary: str) -> dict[str, Any] | None:
    """概述 → `{site, rois}`（第一個對上的部位）；看不出部位 → None。"""
    for site, pattern, rois in SITES:
        if pattern.search(summary or ""):
            return {"site": site, "rois": [dict(r) for r in rois]}
    return None
