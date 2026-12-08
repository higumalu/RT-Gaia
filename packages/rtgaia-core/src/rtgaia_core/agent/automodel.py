"""Agent 用自動圈選模型（nnU-Net plugin，預設 TotalSegmentator）畫 OAR：一次跑完計畫裡模型涵蓋的器官。

模型畫 OAR 快又穩（整組一分鐘左右）；Agent 用 nnInteractive 一筆一筆點要幾十分鐘、細長的器官還常錯。所以模型涵蓋的 OAR
交給模型，Agent 專心做模型做不到的：從概述找目標、決定邊距、檢查結果、用布林／形態學做推得的結構。

* 模型的標籤 → TG-263：照 plugin 給的 `tg263`；肺葉另外合成左右肺與雙肺（`COMPOSITE`）；股骨是整根骨頭，不當股骨頭。
* 跑法：用觸發者的身分開 plugin 的 job（跟人在面板按一樣：權限、稽核、暫存區都照舊）→ 等它做完 → 結果在觸發者的
  暫存區 → 照名稱合成需要的結構（呼叫端寫進 Agent 建的 `<name>_AI`）→ 這次 job 的暫存結構丟掉。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import numpy as np

from . import checks

PLUGIN_ID = "nnunet-oar"
TIMEOUT_S = 900.0

_LOBES_R = ("lung_upper_lobe_right", "lung_middle_lobe_right", "lung_lower_lobe_right")
_LOBES_L = ("lung_upper_lobe_left", "lung_lower_lobe_left")
#: TG-263 名稱 → 合成它的模型標籤（全部都有才算涵蓋）
COMPOSITE: dict[str, tuple[str, ...]] = {
    "Lung_R": _LOBES_R,
    "Lung_L": _LOBES_L,
    "Lungs": _LOBES_R + _LOBES_L,
}
#: 標籤有 tg263 但不是那個器官的（整根股骨 ≠ 股骨頭）
_NOT_THE_ORGAN = ("femur_left", "femur_right")


class AutoModelError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def recipes(labels: dict[Any, dict[str, Any]]) -> dict[str, list[str]]:
    """plugin 的標籤（`GET /labels`：值 → {name, tg263}）→ TG-263 名稱 → 要合起來的標籤名稱。"""
    names = {str(v["name"]) for v in labels.values()}
    out: dict[str, list[str]] = {}
    for v in labels.values():
        name, tg = str(v["name"]), v.get("tg263")
        if not tg or name in _NOT_THE_ORGAN or any(name in parts for parts in COMPOSITE.values()):
            continue
        out.setdefault(str(tg), []).append(name)
    for tg, parts in COMPOSITE.items():
        if all(p in names for p in parts):
            out[tg] = list(parts)
    return out


def match(name: str, available: dict[str, list[str]]) -> str | None:
    """計畫裡的 ROI 名稱（可能帶 `_AI`、別名）→ 模型涵蓋的 TG-263 名稱；沒有 → None。PRV 之類推得的不給模型畫。"""
    if checks.is_derived(name):
        return None
    key = checks.canonical(name) or checks.normalize(name)
    for tg in available:
        if (checks.canonical(tg) or checks.normalize(tg)) == key:
            return tg
    return None


async def _plugin(app: Any) -> tuple[Any, Any]:
    from ..plugins import PluginError

    pm = await app.plugins_async()
    try:
        rec = await pm.get_active(PLUGIN_ID)
    except (KeyError, PluginError) as exc:
        raise AutoModelError("NO_MODEL", "自動圈選的模型（nnU-Net plugin）沒有啟用") from exc
    return pm, rec


async def available(app: Any, *, user: str, role: str) -> dict[str, list[str]]:
    """模型涵蓋哪些 OAR（TG-263 名稱 → 標籤）；plugin 沒啟用或連不上 → 空的（Agent 照舊用 nnInteractive 畫）。"""
    try:
        pm, rec = await _plugin(app)
        r = await pm.proxy(
            rec, method="GET", path="labels", query="", body=b"", content_type=None, actor=user, role=role
        )
        if r.status_code != 200:
            return {}
        return recipes(r.json())
    except Exception:  # noqa: BLE001 —— 模型不在就是沒有，不擋 Agent 的其他事
        return {}


async def segment(
    app: Any,
    session: Any,
    *,
    user: str,
    role: str,
    wanted: dict[str, list[str]],
    timeout_s: float = TIMEOUT_S,
) -> tuple[dict[str, np.ndarray], dict[str, Any]]:
    """跑一次模型 → 每個要的名稱一份 mask（`(k, j, i)`，primary 的 MaskGrid）；模型沒畫到的 → 全零。

    `wanted`：名稱 → 要合起來的標籤（`recipes` 的值）。回 (masks, {job_id, seconds})。
    """
    from ..plugins import PluginError

    pm, rec = await _plugin(app)
    labels = sorted({label for parts in wanted.values() for label in parts})
    t0 = time.monotonic()
    try:
        job = await pm.start_run(
            rec,
            session=session,
            principal_name=user,
            params={"structures": labels},
            image_series_id=None,
            structure_ids=[],
            actor_role=role,
        )
    except PluginError as exc:
        raise AutoModelError("MODEL_FAILED", str(exc)) from exc
    queue = await app.job_queue_async()
    while True:
        fresh = await queue.get(job.job_id)
        if fresh is not None and fresh.status == "done":
            break
        if fresh is not None and fresh.status == "failed":
            reason = fresh.error or "沒有原因"
            raise AutoModelError("MODEL_FAILED", f"模型失敗：{reason}")
        if time.monotonic() - t0 > timeout_s:
            await pm.cancel(fresh or job, by=user)
            seconds = int(timeout_s)
            raise AutoModelError("MODEL_TIMEOUT", f"模型 {seconds} 秒內沒有做完")
        await asyncio.sleep(1.0)
    case = session.case
    prefix = f"pl_{job.job_id[-6:]}_"
    made = [st for st in case.transient_structures(user) if st.structure_id.startswith(prefix)]
    by_label: dict[str, np.ndarray] = {}
    for st in made:
        grid = session.grid_for_frame(st.frame_of_reference_uid)
        dense = np.asarray(st.dense(grid)) > 0
        by_label[st.name] = by_label[st.name] | dense if st.name in by_label else dense
    primary = session.grid_for_frame(session.dataset.primary.frame_of_reference_uid)
    shape = tuple(int(v) for v in reversed(primary.size))
    out: dict[str, np.ndarray] = {}
    for name, parts in wanted.items():
        m = np.zeros(shape, dtype=bool)
        for p in parts:
            if p in by_label:
                m |= by_label[p]
        out[name] = m
    await _discard(app, session, user, [st.structure_id for st in made])
    return out, {"job_id": job.job_id, "seconds": round(time.monotonic() - t0, 1)}


async def _discard(app: Any, session: Any, user: str, structure_ids: list[str]) -> None:
    """這次 job 的暫存結構丟掉（已經合進 Agent 的結構；跟使用者按「丟棄」一樣）。"""
    case = session.case
    gone = set(structure_ids)
    for k in [k for k, st in case.structures.items() if st.structure_id in gone]:
        case.structures.pop(k, None)
    case.structure_sets[:] = [
        s
        for s in case.structure_sets
        if not (
            s.get("kind") == "transient"
            and s.get("owner") == user
            and not any(x.structure_set_id == s["structure_set_id"] for x in case.structures.values())
        )
    ]
    case.touch()
    for s in app.store.sessions_of(case.case_id):
        if s.user != user:
            continue
        for sid in sorted(gone):
            await app.publish(s.session_id, "layer.remove", {"layerId": f"mask:{sid}"})
        await app.publish(s.session_id, "structure_sets.changed", {"caseId": case.case_id})
