"""逆向計畫（實驗用）在 API 這一層的工作：病例的結構與處方、條件組的檢查、對任何劑量評估條件。

數值的部分（指標、模板、最佳化）在 `rtgaia_dosecalc.planning`，這裡只負責從病例取資料。
"""

from __future__ import annotations

from typing import Any

import numpy as np
from rtgaia_dosecalc.planning import goals as gl
from rtgaia_dosecalc.planning import templates as tp

from .dvh import PARTIAL_TOLERANCE, DvhTarget, sample_dose_for_target
from .export_profile import DICOM_ROI_TYPES, roi_type

TEMPLATES_KEY = "planning_templates"
"""`app_setting` 裡科部模板的鍵（少量、改得少，不另開資料表）。"""
MAX_GOALS = 300
MAX_PRESCRIPTIONS = 20


def structure_rows(session: Any) -> list[dict[str, Any]]:
    """看得到的結構 ＋ ROI 類型 ＋ TG-263 標準名稱 ＋ 是不是 target ＋ 名稱裡的劑量。

    `roi_type`：RTSTRUCT 的 RTROIInterpretedType（PTV、CTV、GTV、ORGAN、EXTERNAL…）；來源沒寫（或不是 DICOM 定義的詞，
    例如介面上新畫的結構）才照名稱推，`roi_type_source` ＝ `name`。"""
    out = []
    for s in session.structure_list():
        name = str(s.get("name") or "")
        declared = str(s.get("interpreted_type") or "").strip().upper()
        out.append(
            {
                "structure_id": s["structure_id"],
                "name": name,
                "roi_type": roi_type(declared, name),
                "roi_type_source": "rtstruct" if declared in DICOM_ROI_TYPES else "name",
                "frame_of_reference_uid": s.get("frame_of_reference_uid"),
                "color_rgb": s.get("color_rgb"),
                "standard_name": tp.standard_name(name),
                "target_kind": tp.target_kind(name),
                "dose_in_name_gy": gl.dose_from_name(name) if tp.target_kind(name) else None,
            }
        )
    return out


def check_goalset(body: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """條件組（`{prescription, goals, template_id?, fractions?}`）→ 正規化的形狀；不合格的列出原因。"""
    if not isinstance(body, dict):
        return None, ["條件組要是物件：{prescription: [{structure_id, dose_gy}], goals: [...], fractions}"]
    problems: list[str] = []
    goals_in = body.get("goals") or []
    if not isinstance(goals_in, list):
        return None, ["goals 要是清單"]
    if len(goals_in) > MAX_GOALS:
        return None, [f"條件最多 {MAX_GOALS} 條"]
    parsed: list[gl.Goal] = []
    for i, g in enumerate(goals_in):
        goal, why = gl.check_goal(g)
        if goal is None:
            problems += [f"第 {i + 1} 條：{w}" for w in why]
        else:
            parsed.append(goal)
    rx_in = body.get("prescription") or []
    if not isinstance(rx_in, list) or len(rx_in) > MAX_PRESCRIPTIONS:
        return None, ["處方的格式不對"]
    rx = []
    for p in rx_in:
        if not isinstance(p, dict) or not p.get("structure_id"):
            problems.append("處方缺結構")
            continue
        dose = p.get("dose_gy")
        try:
            dose = None if dose is None or dose == "" else float(dose)
        except (TypeError, ValueError):
            problems.append(f"{p.get('name') or p['structure_id']}：處方劑量不對")
            continue
        if dose is not None and not 0 < dose <= 150:
            problems.append(f"{p.get('name') or p['structure_id']}：處方劑量要在 0–150 Gy")
            continue
        rx.append({"structure_id": str(p["structure_id"]), "name": str(p.get("name") or ""), "dose_gy": dose,
                   "source": str(p.get("source") or "user")})  # fmt: skip
    fractions = body.get("fractions")
    try:
        fractions = None if fractions in (None, "") else int(fractions)
    except (TypeError, ValueError):
        problems.append("分次數不對")
        fractions = None
    if fractions is not None and not 1 <= fractions <= 100:
        problems.append("分次數要在 1–100")
    # 處方的百分比（%Rx）在這裡就換成 Gy：最佳化與評估只認 Gy
    resolved, rx_problems = gl.resolve_rx(parsed, rx)
    problems += rx_problems
    if problems:
        return None, problems
    goals = [g.to_wire() for g in resolved]
    return {
        "template_id": str(body.get("template_id") or ""),
        "fractions": fractions,
        "prescription": rx,
        "goals": goals,
    }, []


def structure_doses(
    session: Any, structure_ids: list[str], dose: np.ndarray, dose_grid: Any, dose_to_primary: np.ndarray,
    readable: Any,
) -> dict[str, gl.StructureDoses]:  # fmt: skip
    """每個結構裡每個體素的劑量（`readable(structure_id)` 回看得到的結構；看不到的 KeyError 由呼叫端決定）。"""

    def to_primary(for_uid: str) -> np.ndarray:
        fg = next((f for f in session.frame_groups if f.frame_of_reference_uid == for_uid), None)
        return fg.matrix if fg is not None else np.eye(4)

    out: dict[str, gl.StructureDoses] = {}
    for sid in structure_ids:
        st = readable(sid)
        target = DvhTarget(
            structure_id=st.structure_id,
            name=st.name,
            color_rgb=st.color_rgb,
            block=st.block,
            offset_ijk=tuple(int(v) for v in st.offset_ijk),  # type: ignore[arg-type]
            grid=session.mask_grid_for(st.frame_of_reference_uid).grid,
            to_primary=to_primary(st.frame_of_reference_uid),
        )
        values, inside = sample_dose_for_target(target, dose, dose_grid, dose_to_primary)
        outside = float(1.0 - inside.mean()) if inside.size else 0.0
        out[sid] = gl.StructureDoses(
            doses=values[inside], voxel_cc=target.grid.voxel_volume_mm3 / 1000.0, partial=outside > PARTIAL_TOLERANCE
        )
    return out


def dose_volume_fn(dose: np.ndarray, dose_grid: Any) -> Any:
    """CI 的 PIV：整個劑量網格裡 ≥ 參考劑量的體積（cc）。"""
    voxel_cc = float(np.prod(dose_grid.spacing)) / 1000.0
    finite = np.where(np.isfinite(dose), dose, 0.0)

    def fn(ref: float) -> float:
        return float((finite >= ref).sum()) * voxel_cc

    return fn
