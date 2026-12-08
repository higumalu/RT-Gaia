"""逆向計畫（實驗用）的工作：從病例準備封包 → `planning` job → 工作子行程 → 候選計畫載回成暫存劑量。

* **準備**（API 行程，`prepare`）：CT（臨床計畫所在空間的 CT，沒有計畫就用主影像的 CT）、CT 校正曲線、射束模型
  （能量、模式、MLC 種類；臨床計畫的射束或情境指定的）、計算網格（身體的範圍 ＋ 10 mm，`calc_spacing_mm`）、
  條件用到的結構在計算網格上的遮罩（每個體素 2 × 2 × 2 取樣、過半算在裡面）、射束（情境寫的，沒寫就照臨床計畫，
  再沒有就等角度的 7 個）。封包寫到 `RTGAIA_DATA_DIR/dosecalc/<job>/in`（跟劑量計算共用物理表與點核的快取）。
* **執行**（worker，`run_planning`）：`python -m rtgaia_dosecalc plan` 子行程；進度、取消同劑量計算。
* **載回**（API，`routes_planning`）：候選計畫的劑量 → 暫存劑量（只有發起的人看得到），標示實驗用。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_dosecalc import beam_models, electron_plan
from rtgaia_dosecalc import ct_calibration as cc
from rtgaia_dosecalc.from_rtplan import read_delivery
from rtgaia_dosecalc.planning import sampling
from rtgaia_dosecalc.planning.package import PlanInput
from rtgaia_geom import Grid
from scipy.ndimage import map_coordinates

from . import density_overrides
from .dosecalc_jobs import PrepareError, work_root

KIND = "planning"
DEFAULT_CALC_SPACING_MM = 4.0
CALC_SPACINGS = (2.0, 2.5, 3.0, 4.0, 5.0)
MAX_CALC_VOXELS = 12_000_000
"""計算網格的體素上限（身體 ＋ 床 ＋ 固定器的外框）：超過就自動放大間距並在備註寫明。頭部 2 mm 約 830 萬
（PROTEAS），GPU 上 CCCS／MC 的網格本身不是瓶頸，瓶頸是結構裡的最佳化體素與劑量矩陣。"""
BODY_MARGIN_MM = 10.0
BODY_HU = -400.0
CT_BODY_ID = "__ct_body__"
CT_BODY_NAME = "BODY (CT)"
"""病例沒有身體的結構時，由 CT（HU > BODY_HU）推出的身體 —— 給模板的「身體熱點」條件用。"""
SOLID_HU = -600.0
"""計算網格的範圍：HU 高於這個的都算（身體 ＋ 床 ＋ 固定器）；空氣與 CT 視野外的空白不用算。"""
DEFAULT_BEAM_COUNT = 7
IMRT_ARC_STEP_DEG = 40.0
MAX_BEAMS = 30
PROGRESS_EVERY_SECONDS = 1.0
TECHNIQUES = ("imrt", "vmat", "3dcrt", "dca", "electron", "impt")
IMRT_DELIVERIES = ("step_and_shoot", "sliding_window")
VMAT_SEQUENCINGS = ("aperture", "sweep")
MAX_ARCS = 6
MAX_FIF_LEVELS = 3


def _f(v: Any, what: str, lo: float, hi: float) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError) as exc:
        raise PrepareError("BAD_SCENARIO", [f"{what} 不對"]) from exc
    if not math.isfinite(x) or not lo <= x <= hi:
        raise PrepareError("BAD_SCENARIO", [f"{what} 要在 {lo:g}–{hi:g}"])
    return x


def _wedge(w: Any, technique: str) -> dict[str, Any]:
    """射束的動態楔形（Varian EDW）：只有 3D 順形用；角度是 EDW 的那幾個，方向 IN（Y1 移動）或 OUT（Y2 移動）。"""
    from rtgaia_dosecalc import edw

    if technique != "3dcrt":
        raise PrepareError("BAD_SCENARIO", ["動態楔形只有 3D 順形能用"])
    if not isinstance(w, dict):
        raise PrepareError("BAD_SCENARIO", ["楔形的格式不對"])
    angle = _f(w.get("angle_deg"), "楔形角", 0, 90)
    if angle not in edw.ANGLES:
        raise PrepareError("BAD_SCENARIO", [f"楔形角要是 {'、'.join(f'{v:g}' for v in edw.ANGLES)}°"])
    orientation = str(w.get("orientation") or "").upper()
    if orientation not in edw.ORIENTATIONS:
        raise PrepareError("BAD_SCENARIO", ["楔形的方向要是 IN 或 OUT"])
    return {"angle_deg": angle, "orientation": orientation}


def _electron_beam(b: dict[str, Any]) -> dict[str, Any]:
    """電子射束的能量（0 ＝ 自動挑）與 SSD。"""
    out = {"energy_mev": _f(b.get("energy_mev", 0), "電子的能量", 0, 25),
           "ssd_mm": _f(b.get("ssd_mm", 1000), "SSD", 900, 1200)}  # fmt: skip
    if out["energy_mev"] and electron_plan.model_for(out["energy_mev"])[0] is None:
        raise PrepareError("BAD_SCENARIO", [str(electron_plan.model_for(out["energy_mev"])[1])])
    return out


SCENARIO_KEYS = frozenset(
    {"technique", "plan_sop_uid", "beams", "arcs", "isocenter", "machine", "options", "density_overrides"}
)
MACHINE_KEYS = ("beam_model_id", "energy_mv", "fluence_mode", "machine_id")
OPTION_KEYS = frozenset({
    "calc_spacing_mm", "beamlet_mm", "margin_mm", "smoothing", "correction_rounds", "cp_step_deg", "sector_deg",
    "max_leaf_mm_per_deg", "imrt_delivery", "vmat_sequencing", "leaf_speed_mm_s", "jaw_tracking", "cap_mu_per_deg",
    "robustness_mm", "auto_angles", "candidates", "anchors", "deliverable", "mc_histories", "magnetic_field",
    "dao_sector_deg", "mu_efficiency", "dao_mu_weight", "dao_radius_mm", "dao_trust_mm", "dao_rounds", "levels",
    "min_mu", "conformal_margin_mm", "arc_sector_deg", "cutout_margin_mm", "rx_isodose", "auto_gantry", "fif_levels",
    "nto",
    # IMPT（`_impt_options`）；換技術時前端可能還帶著，不算錯
    "spot_spacing_mm", "layer_factor", "spot_margin_mm", "distal_margin_mm", "proximal_margin_mm", "setup_mm",
    "range_pct", "mc_uncertainty_pct", "mc_max_histories", "robust", "compare_nominal", "layer_reduction",
    "robust_mode", "scenario_set",
})  # fmt: skip
"""情境認得的欄位。不認得的擋下來：以前靜默略過，外部 Agent 把 `candidates` 放在情境最上層、`model_id` 放在機型裡，
以為設好了，結果三個候選照做、機型用預設。"""


def _unknown_fields(body: dict[str, Any]) -> list[str]:
    """情境裡不認得的欄位 → 每個一句，認得出放錯地方的說該放哪裡。"""
    out = []
    for k in body:
        if k in OPTION_KEYS:
            out.append(f"scenario.{k} 是選項：要放在 scenario.options 裡")
        elif k not in SCENARIO_KEYS:
            out.append(f"不認得的欄位 scenario.{k}")
    machine = body.get("machine")
    for k in machine if isinstance(machine, dict) else []:
        if k in ("model_id", "beam_model", "model"):
            out.append(f"scenario.machine.{k}：射束模型要用 scenario.machine.beam_model_id")
        elif k not in MACHINE_KEYS:
            out.append(f"不認得的欄位 scenario.machine.{k}")
    opts = body.get("options")
    for k in opts if isinstance(opts, dict) else []:
        if k not in OPTION_KEYS:
            out.append(f"不認得的欄位 scenario.options.{k}")
    return out


def check_scenario(body: Any) -> dict[str, Any]:
    """情境（技術、射束、等中心、機型、選項）→ 正規化；不合格（含不認得的欄位）→ `PrepareError`。"""
    if not isinstance(body, dict):
        raise PrepareError("BAD_SCENARIO", ["情境的格式不對"])
    if unknown := _unknown_fields(body):
        raise PrepareError("BAD_SCENARIO", unknown)
    technique = str(body.get("technique") or "imrt")
    if technique not in TECHNIQUES:
        raise PrepareError("BAD_SCENARIO", [f"技術 {technique}：只有 IMRT、VMAT、3D 順形、順形弧、電子與 IMPT"])
    beams = []
    for i, b in enumerate(body.get("beams") or []):
        if not isinstance(b, dict):
            raise PrepareError("BAD_SCENARIO", [f"第 {i + 1} 個射束的格式不對"])
        beams.append(
            {
                "name": str(b.get("name") or f"B{i + 1}")[:16],
                "gantry_deg": _f(b.get("gantry_deg", 0), "機架角", 0, 360) % 360.0,
                "collimator_deg": _f(b.get("collimator_deg", 0), "准直器角", -360, 360) % 360.0,
                "couch_deg": _f(b.get("couch_deg", 0), "床角", -360, 360) % 360.0,
                **({"wedge": _wedge(b["wedge"], technique)} if b.get("wedge") else {}),
                **(_electron_beam(b) if technique == "electron" else {}),
            }
        )
    if len(beams) > MAX_BEAMS:
        raise PrepareError("BAD_SCENARIO", [f"射束最多 {MAX_BEAMS} 個"])
    arcs = []
    for i, a in enumerate(body.get("arcs") or []):
        if not isinstance(a, dict):
            raise PrepareError("BAD_SCENARIO", [f"第 {i + 1} 條弧的格式不對"])
        direction = str(a.get("direction") or "cw")
        if direction not in ("cw", "ccw"):
            raise PrepareError("BAD_SCENARIO", ["弧的方向要是 cw 或 ccw"])
        arcs.append(
            {
                "name": str(a.get("name") or f"ARC{i + 1}")[:16],
                "start_deg": _f(a.get("start_deg", 181), "弧的起點", 0, 360) % 360.0,
                "stop_deg": _f(a.get("stop_deg", 179), "弧的終點", 0, 360) % 360.0,
                "direction": direction,
                "collimator_deg": _f(a.get("collimator_deg", 0), "准直器角", -360, 360) % 360.0,
                "couch_deg": _f(a.get("couch_deg", 0), "床角", -360, 360) % 360.0,
            }
        )
    if len(arcs) > MAX_ARCS:
        raise PrepareError("BAD_SCENARIO", [f"弧最多 {MAX_ARCS} 條"])
    iso = body.get("isocenter", "plan")
    if isinstance(iso, list):
        if len(iso) != 3:
            raise PrepareError("BAD_SCENARIO", ["等中心要是三個座標"])
        iso = [_f(v, "等中心", -2000, 2000) for v in iso]
    elif iso not in ("plan", "target"):
        raise PrepareError("BAD_SCENARIO", ["等中心要是 plan、target 或座標"])
    opts_in = body.get("options") or {}
    if not isinstance(opts_in, dict):
        raise PrepareError("BAD_SCENARIO", ["選項的格式不對"])
    opts: dict[str, Any] = {}
    spacing = opts_in.get("calc_spacing_mm", DEFAULT_CALC_SPACING_MM)
    if float(spacing) not in CALC_SPACINGS:
        raise PrepareError("BAD_SCENARIO", [f"計算網格要是 {'、'.join(f'{v:g}' for v in CALC_SPACINGS)} mm"])
    opts["calc_spacing_mm"] = float(spacing)
    if "beamlet_mm" in opts_in:
        opts["beamlet_mm"] = _f(opts_in["beamlet_mm"], "子射束寬度", 2.5, 20)
    if "margin_mm" in opts_in:
        opts["margin_mm"] = _f(opts_in["margin_mm"], "子射束的外擴", 0, 30)
    if "smoothing" in opts_in:
        opts["smoothing"] = _f(opts_in["smoothing"], "通量平滑", 0, 10)
    if "correction_rounds" in opts_in:
        opts["correction_rounds"] = int(_f(opts_in["correction_rounds"], "修正的輪數", 0, 5))
    if "cp_step_deg" in opts_in:
        opts["cp_step_deg"] = _f(opts_in["cp_step_deg"], "控制點間隔", 1, 10)
    if "sector_deg" in opts_in:
        opts["sector_deg"] = _f(opts_in["sector_deg"], "扇區", 10, 90)
    if "max_leaf_mm_per_deg" in opts_in:
        opts["max_leaf_mm_per_deg"] = _f(opts_in["max_leaf_mm_per_deg"], "每度的葉片移動", 1, 50)
    if "imrt_delivery" in opts_in:
        if opts_in["imrt_delivery"] not in IMRT_DELIVERIES:
            raise PrepareError("BAD_SCENARIO", ["IMRT 的照射方式要是 step-and-shoot 或 sliding window"])
        opts["imrt_delivery"] = str(opts_in["imrt_delivery"])
    if "vmat_sequencing" in opts_in:
        if opts_in["vmat_sequencing"] not in VMAT_SEQUENCINGS:
            raise PrepareError("BAD_SCENARIO", ["弧的葉片序列要是 aperture 或 sweep"])
        opts["vmat_sequencing"] = str(opts_in["vmat_sequencing"])
    if "leaf_speed_mm_s" in opts_in:
        opts["leaf_speed_mm_s"] = _f(opts_in["leaf_speed_mm_s"], "葉片最快的速度", 5, 60)
    if "jaw_tracking" in opts_in:
        opts["jaw_tracking"] = bool(opts_in["jaw_tracking"])
    if "cap_mu_per_deg" in opts_in:
        opts["cap_mu_per_deg"] = bool(opts_in["cap_mu_per_deg"])
    if "robustness_mm" in opts_in:
        opts["robustness_mm"] = _f(opts_in["robustness_mm"], "擺位誤差", 0, 10)
    if "auto_angles" in opts_in:
        opts["auto_angles"] = int(_f(opts_in["auto_angles"], "自動選的方向數", 0, 12))
    if "candidates" in opts_in:
        opts["candidates"] = int(_f(opts_in["candidates"], "建議計畫的數目", 0, 5))
    if "anchors" in opts_in:
        opts["anchors"] = bool(opts_in["anchors"])
    if "deliverable" in opts_in:
        opts["deliverable"] = bool(opts_in["deliverable"])
    if "mc_histories" in opts_in:
        lo_h, hi_h = (1e5, 1e9) if technique == "impt" else (1e7, 1e10)
        opts["mc_histories"] = int(_f(opts_in["mc_histories"], "Monte Carlo 的歷史數", lo_h, hi_h))
    if technique == "impt":
        opts.update(_impt_options(opts_in))
    if opts_in.get("magnetic_field") not in (None, False):
        opts["magnetic_field"] = _magnetic_option(opts_in["magnetic_field"], technique, opts)
    if "dao_sector_deg" in opts_in:
        opts["dao_sector_deg"] = _f(opts_in["dao_sector_deg"], "開口最佳化的扇區", 4, 90)
    if "mu_efficiency" in opts_in:
        opts["mu_efficiency"] = _f(opts_in["mu_efficiency"], "MU 效率", 0, 3)
    if "dao_mu_weight" in opts_in:
        opts["dao_mu_weight"] = _f(opts_in["dao_mu_weight"], "開口最佳化的 MU 代價", 0, 1)
    if "dao_radius_mm" in opts_in:
        opts["dao_radius_mm"] = _f(opts_in["dao_radius_mm"], "開口最佳化的散射半徑", 5, 60)
    if "dao_trust_mm" in opts_in:
        opts["dao_trust_mm"] = _f(opts_in["dao_trust_mm"], "開口最佳化每一輪的葉片移動上限", 0, 50)
    if "dao_rounds" in opts_in:
        opts["dao_rounds"] = int(_f(opts_in["dao_rounds"], "開口最佳化的 CCCS 修正輪數", 1, 8))
    if "levels" in opts_in:
        opts["levels"] = int(_f(opts_in["levels"], "葉片序列的階數", 3, 20))
    if "min_mu" in opts_in:
        opts["min_mu"] = _f(opts_in["min_mu"], "每個開口的最小 MU", 0, 20)
    if "conformal_margin_mm" in opts_in:
        opts["conformal_margin_mm"] = _f(opts_in["conformal_margin_mm"], "順形開口的邊距", 0, 30)
    if "arc_sector_deg" in opts_in:
        v = _f(opts_in["arc_sector_deg"], "順形弧每段 MU 的扇區", 0, 180)
        if 0 < v < 10:
            raise PrepareError("BAD_SCENARIO", ["順形弧每段 MU 的扇區要是 0（整條弧一個 MU）或 10–180°"])
        opts["arc_sector_deg"] = v
    if "cutout_margin_mm" in opts_in:
        opts["cutout_margin_mm"] = _f(opts_in["cutout_margin_mm"], "cutout 的邊距", 0, 30)
    if "rx_isodose" in opts_in:
        opts["rx_isodose"] = _f(opts_in["rx_isodose"], "處方等劑量線", 0.5, 1.0)
    if "auto_gantry" in opts_in:
        opts["auto_gantry"] = bool(opts_in["auto_gantry"])
    if "fif_levels" in opts_in:
        levels = opts_in["fif_levels"]
        if not isinstance(levels, list) or len(levels) > MAX_FIF_LEVELS:
            raise PrepareError("BAD_SCENARIO", [f"field-in-field 的熱區門檻最多 {MAX_FIF_LEVELS} 個"])
        opts["fif_levels"] = sorted((_f(v, "field-in-field 的熱區門檻", 1.0, 1.3) for v in levels), reverse=True)
    nto = opts_in.get("nto")
    if nto is not None:
        if not isinstance(nto, dict):
            raise PrepareError("BAD_SCENARIO", ["正常組織項的格式不對"])
        opts["nto"] = {"enabled": bool(nto.get("enabled", True))}
        for k, lo, hi in (("f_start", 0.5, 1.5), ("f_end", 0.0, 1.0), ("k_per_mm", 0.0, 1.0), ("r0_mm", 0.0, 50.0)):
            if k in nto:
                opts["nto"][k] = _f(nto[k], f"正常組織項 {k}", lo, hi)
    machine = body.get("machine") or {}
    if not isinstance(machine, dict):
        raise PrepareError("BAD_SCENARIO", ["機型的格式不對"])
    return {
        "technique": technique,
        "plan_sop_uid": str(body.get("plan_sop_uid") or ""),
        "beams": beams,
        "arcs": arcs,
        "isocenter": iso,
        "machine": {
            k: machine[k] for k in MACHINE_KEYS if machine.get(k) is not None
        },
        "options": opts,
        "density_overrides": bool(body.get("density_overrides", True)),
    }


def _magnetic_option(doc: Any, technique: str, opts: dict[str, Any]) -> dict[str, Any]:
    """MR-Linac 的磁場：只給光子計畫、要做可照射的計畫 —— 磁場只在 Monte Carlo 修正與最後的劑量裡（最佳化內圈的
    CCCS 不含磁場，MC 修正把磁場的影響帶進來）。"""
    from rtgaia_dosecalc import magnetic

    if technique in ("electron", "impt"):
        raise PrepareError("BAD_SCENARIO", ["磁場（MR-Linac）只用在光子計畫"])
    if not opts.get("deliverable", True):
        raise PrepareError("BAD_SCENARIO", ["有磁場時要做可照射的計畫：磁場只在 Monte Carlo 修正與最後的劑量裡"])
    field, why = magnetic.parse(doc)
    if field is None:
        raise PrepareError("BAD_SCENARIO", why)
    return field.to_wire()


def _impt_options(o: dict[str, Any]) -> dict[str, Any]:
    """IMPT 的選項：spot 間距、層距、邊距、穩健最佳化（情境）、對照的標稱計畫。"""
    from rtgaia_dosecalc.planning import robust

    out: dict[str, Any] = {}
    for key, what, lo, hi in (("spot_spacing_mm", "spot 間距", 2.5, 15), ("layer_factor", "能量層間距的倍數", 0.5, 2),
                              ("spot_margin_mm", "spot 的側向邊距", 0, 20), ("distal_margin_mm", "遠端邊距", 0, 15),
                              ("proximal_margin_mm", "近端邊距", 0, 15), ("setup_mm", "擺位誤差", 0, 10),
                              ("range_pct", "射程誤差", 0, 10),
                              ("mc_uncertainty_pct", "最後一次 MC 的不確定度目標", 0, 10)):  # fmt: skip
        if key in o:
            out[key] = _f(o[key], what, lo, hi)
    if "mc_max_histories" in o:
        out["mc_max_histories"] = int(_f(o["mc_max_histories"], "最後一次 Monte Carlo 的歷史數上限", 1e6, 1e9))
    for key in ("robust", "compare_nominal", "layer_reduction"):
        if key in o:
            out[key] = bool(o[key])
    if "robust_mode" in o:
        if o["robust_mode"] not in robust.MODES:
            raise PrepareError("BAD_SCENARIO", ["穩健最佳化的方式要是 vwwc 或 minimax"])
        out["robust_mode"] = str(o["robust_mode"])
    if "scenario_set" in o:
        if o["scenario_set"] not in ("axes", "combined"):
            raise PrepareError("BAD_SCENARIO", ["誤差情境要是 axes 或 combined"])
        out["scenario_set"] = str(o["scenario_set"])
    return out


def _ct_for(session: Any, for_uid: str | None) -> Any:
    cts = [s for s in session.dataset.image_series if str(s.modality).upper() == "CT"]
    if for_uid:
        cts = [s for s in cts if s.frame_of_reference_uid == for_uid]
    primary = [s for s in cts if s.role == "primary"]
    return (primary or cts or [None])[0]


def _to_primary(session: Any, for_uid: str) -> np.ndarray:
    fg = next((f for f in session.frame_groups if f.frame_of_reference_uid == for_uid), None)
    return fg.matrix if fg is not None else np.eye(4)


def calc_grid(ct: Any, body_world: tuple[np.ndarray, np.ndarray], spacing: float) -> Grid:
    """CT 方向、身體範圍 ＋ 10 mm 的立方體素網格。"""
    lo, hi = body_world
    lo = lo - BODY_MARGIN_MM
    hi = hi + BODY_MARGIN_MM
    for s in (spacing, *[v for v in CALC_SPACINGS if v > spacing]):
        n = np.maximum(1, np.ceil((hi - lo) / s)).astype(int)
        if int(np.prod(n)) <= MAX_CALC_VOXELS:
            break
    else:
        raise PrepareError("GRID_TOO_LARGE", ["計算網格太大：身體的範圍超過上限"])
    origin = lo + s / 2
    return Grid(size=(int(n[0]), int(n[1]), int(n[2])), spacing=(float(s),) * 3,
                origin=(float(origin[0]), float(origin[1]), float(origin[2])), direction=ct.grid.direction,
                frame_of_reference_uid=ct.frame_of_reference_uid)  # fmt: skip


def _centers(grid: Grid) -> np.ndarray:
    ni, nj, nk = grid.size
    kk, jj, ii = np.meshgrid(np.arange(nk), np.arange(nj), np.arange(ni), indexing="ij")
    return grid.index_to_world(np.stack([ii, jj, kk], axis=-1).reshape(-1, 3).astype(np.float64))


def _ct_body_on(grid: Grid, ct: Any, hu: np.ndarray) -> np.ndarray:
    """計算網格的每個體素中心落在 CT 的哪裡、那裡的 HU 是否 > BODY_HU（最近的 CT 體素）。"""
    idx = np.rint(ct.grid.world_to_index(_centers(grid))).astype(int)
    size = np.asarray(ct.grid.size)
    ok = np.all((idx >= 0) & (idx < size), axis=1)
    out = np.zeros(len(idx), dtype=bool)
    out[ok] = hu[idx[ok, 2], idx[ok, 1], idx[ok, 0]] > BODY_HU
    ni, nj, nk = grid.size
    return out.reshape(nk, nj, ni)


def _hu_on(grid: Grid, ct: Any, hu: np.ndarray) -> np.ndarray:
    """計算網格每個體素中心的 HU（最近的 CT 體素；CT 外面當空氣 −1000）。"""
    idx = np.rint(ct.grid.world_to_index(_centers(grid))).astype(int)
    size = np.asarray(ct.grid.size)
    ok = np.all((idx >= 0) & (idx < size), axis=1)
    out = np.full(len(idx), -1000.0, dtype=np.float32)
    out[ok] = hu[idx[ok, 2], idx[ok, 1], idx[ok, 0]]
    ni, nj, nk = grid.size
    return out.reshape(nk, nj, ni)


def report_mask(session: Any, ct: Any, grid: Grid, for_uid: str, hu: np.ndarray, body_id: str | None) -> np.ndarray:
    """報劑量的體素（計算網格）：身體（BODY 結構，沒有就用 CT 的 HU > BODY_HU）往外一個體素（皮膚表面的體素只有
    一部分在身體裡）＋ 體外的實體物件（HU > SOLID_HU：床、面罩、頭枕）。其他當空氣 —— 頭旁邊的空氣 CT 常讀 −950～−900，
    密度 0.05～0.1 g/cm³ 過得了引擎的密度門檻，Monte Carlo 在那裡的「介質劑量」高又雜，不是病人的劑量。"""
    from scipy.ndimage import binary_dilation

    hu_g = _hu_on(grid, ct, hu)
    body = rasterize(session, body_id, grid, for_uid) if body_id else hu_g > BODY_HU
    return np.asarray(binary_dilation(body) | (hu_g > SOLID_HU))


def _box_in(grid: Grid, mg: Grid, block: np.ndarray, off: np.ndarray, to_calc: np.ndarray) -> Any:
    """結構（遮罩網格上的 `block`）在計算網格裡的索引外框 ((i0, i1), (j0, j1), (k0, k1))，多一個體素；空的 → None。"""
    kk, jj, ii = np.nonzero(block)
    if not len(kk):
        return None
    lo = np.array([ii.min(), jj.min(), kk.min()], dtype=np.float64) + off - 1
    hi = np.array([ii.max(), jj.max(), kk.max()], dtype=np.float64) + off + 1
    corners = np.array([[x, y, z] for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])])
    w = mg.index_to_world(corners)
    g = grid.world_to_index(w @ to_calc[:3, :3].T + to_calc[:3, 3])
    size = np.asarray(grid.size)
    a = np.clip(np.floor(g.min(axis=0)) - 1, 0, size).astype(int)
    b = np.clip(np.ceil(g.max(axis=0)) + 2, 0, size).astype(int)
    if np.any(b <= a):
        return None
    return (a[0], b[0]), (a[1], b[1]), (a[2], b[2])


def rasterize(session: Any, structure_id: str, grid: Grid, ct_for: str, *, with_sub: bool = False) -> Any:
    """結構 → 計算網格的遮罩：每個體素 2 × 2 × 2 個取樣點有幾個在結構裡，過半算在裡面；整個結構都不到一半（很小的
    結構）→ 碰到就算；一個取樣點都沒碰到（很薄的結構落在取樣點之間）→ 結構的每個體素標記它所在的計算體素。
    跨 FoR：計算網格（CT 的空間）→ primary → 結構的空間。`with_sub`：另外回最佳化評估條件的取樣點（`sampling`）——
    結構自己網格上的每個體素中心（換到計算網格的索引，跟檢視器的 DVH 同一組點）；點太多（身體）時每軸等間隔抽樣到
    `sampling.MAX_POINTS` 以下，第五欄記抽樣間隔。"""
    st = session.structure(structure_id, None)
    mg = session.mask_grid_for(st.frame_of_reference_uid).grid
    m = np.linalg.inv(_to_primary(session, st.frame_of_reference_uid)) @ _to_primary(session, ct_for)
    ni, nj, nk = grid.size
    acc = np.zeros(nk * nj * ni, dtype=np.float32)
    bits = np.zeros(nk * nj * ni, dtype=np.uint8)
    # 外圍補一圈 0：取樣點在體素中心 ±¼ 體素，最外圈的點落在 −¼ —— 最近點取樣（mode constant）把它當成區塊外，
    # 結構跟計算網格同一個網格時邊緣整圈不見
    off = np.asarray(st.offset_ijk, dtype=np.float64) - 1
    block = np.pad((np.asarray(st.block) > 0).astype(np.float32), 1)
    box = _box_in(grid, mg, block, off, np.linalg.inv(m))
    if box is not None:
        # 只取樣結構外框（多一個體素）裡的計算體素：計算網格是整個 CT 的範圍，逐一取樣整個網格很慢
        (i0, i1), (j0, j1), (k0, k1) = box
        kk, jj, ii = np.meshgrid(np.arange(k0, k1), np.arange(j0, j1), np.arange(i0, i1), indexing="ij")
        ijk = np.stack([ii, jj, kk], axis=-1).reshape(-1, 3).astype(np.float64)
        flat = np.ravel_multi_index((kk.ravel(), jj.ravel(), ii.ravel()), (nk, nj, ni))
        b = 0
        for dx in (-0.25, 0.25):
            for dy in (-0.25, 0.25):
                for dz in (-0.25, 0.25):
                    p = grid.index_to_world(ijk + np.array([dx, dy, dz]))  # 位移在索引空間（子取樣點的位元跟著它）
                    q = p @ m[:3, :3].T + m[:3, 3]
                    idx = mg.world_to_index(q) - off
                    hit = map_coordinates(block, [idx[:, 2], idx[:, 1], idx[:, 0]], order=0, mode="constant", cval=0.0,
                                          prefilter=False)  # fmt: skip
                    acc[flat] += hit
                    bits[flat] |= (hit > 0.5).astype(np.uint8) << b
                    b += 1
    frac = (acc / 8).reshape(nk, nj, ni)
    mask = frac >= 0.5
    if not mask.any():
        mask = frac > 0
    if not mask.any() and block.any():
        # 很薄、很小的結構（視交叉只有一兩張切片）：取樣點可能全部落在它的切片之間 → 反過來，結構的每個體素標記
        # 它所在的計算體素
        kk, jj, ii = np.nonzero(block)
        world = mg.index_to_world(np.stack([ii, jj, kk], axis=1).astype(np.float64) + off)
        back = np.linalg.inv(m)
        q = world @ back[:3, :3].T + back[:3, 3]
        idx = np.rint(grid.world_to_index(q)).astype(int)
        ok = np.all((idx >= 0) & (idx < np.array([ni, nj, nk])), axis=1)
        mask[idx[ok, 2], idx[ok, 1], idx[ok, 0]] = True
    if not with_sub:
        return mask
    n_vox = int(block.sum())
    if n_vox:
        kk, jj, ii = np.nonzero(block)
        stride = 1
        if n_vox > sampling.MAX_POINTS:
            # 大結構（身體）：每軸每 s 個體素取一個，點數壓到上限以下；每個點代表的體積照比例放大
            stride = int(np.ceil((n_vox / sampling.MAX_POINTS) ** (1 / 3)))
            keep = (kk % stride == 0) & (jj % stride == 0) & (ii % stride == 0)
            kk, jj, ii = kk[keep], jj[keep], ii[keep]
        world = mg.index_to_world(np.stack([ii, jj, kk], axis=1).astype(np.float64) + off)
        back = np.linalg.inv(m)
        q = world @ back[:3, :3].T + back[:3, 3]
        idx = grid.world_to_index(q)
        idx = idx[np.all((idx >= -0.5) & (idx <= np.array([ni, nj, nk]) - 0.5), axis=1)]  # 計算網格外的不算
        cc = float(np.prod(mg.spacing)) / 1000.0 * n_vox / max(len(kk), 1)
        # 第五欄：抽樣間隔（> 1 ＝ 熱點可能落在點之間，最大劑量另外看計算網格；見 `sampling`）
        pts = np.column_stack([idx[:, 2], idx[:, 1], idx[:, 0], np.full(len(idx), cc),
                               np.full(len(idx), stride)]).astype(np.float32)  # fmt: skip
        return mask, pts
    return mask, bits.reshape(nk, nj, ni)


def default_beams(n: int = DEFAULT_BEAM_COUNT) -> list[dict[str, Any]]:
    return [
        {"name": f"G{round(360.0 * i / n) % 360:03d}", "gantry_deg": (360.0 * i / n) % 360.0, "collimator_deg": 0.0,
         "couch_deg": 0.0}
        for i in range(n)
    ]  # fmt: skip


def beams_from_plan(delivery: Any) -> list[dict[str, Any]]:
    """臨床計畫的射束 → 靜態方向：靜態的照抄；弧在弧走過的範圍裡平均放，大約每 `IMRT_ARC_STEP_DEG` 一個。"""
    out = []
    for b in delivery.beams:
        cps = b.control_points
        steps = [((y.gantry_deg - x.gantry_deg + 180) % 360) - 180 for x, y in zip(cps, cps[1:], strict=False)]
        span = sum(abs(d) for d in steps)
        base = {"collimator_deg": cps[0].collimator_deg, "couch_deg": cps[0].couch_deg}
        if span < 1.0:
            out.append({"name": b.name[:16], "gantry_deg": cps[0].gantry_deg, **base})
            continue
        sign = 1.0 if sum(steps) >= 0 else -1.0
        n = max(1, int(round(span / IMRT_ARC_STEP_DEG)))
        for k in range(n):
            g = (cps[0].gantry_deg + sign * span * (k + 0.5) / n) % 360.0
            out.append({"name": f"{b.name[:10]}-{k + 1}", "gantry_deg": round(g, 1), **base})
    return out


def _structure_center(session: Any, structure_id: str, ct_for: str) -> tuple[float, float, float] | None:
    """結構體素的中心（CT 的病人座標）：在結構自己的網格上算，經 primary 換到 CT 的空間。"""
    st = session.structure(structure_id, None)
    kk, jj, ii = np.nonzero(np.asarray(st.block) > 0)
    if not len(kk):
        return None
    ijk = np.array([[ii.mean(), jj.mean(), kk.mean()]]) + np.asarray(st.offset_ijk, dtype=np.float64)
    w = session.mask_grid_for(st.frame_of_reference_uid).grid.index_to_world(ijk)[0]
    m = np.linalg.inv(_to_primary(session, ct_for)) @ _to_primary(session, st.frame_of_reference_uid)
    c = m[:3, :3] @ w + m[:3, 3]
    return (round(float(c[0]), 1), round(float(c[1]), 1), round(float(c[2]), 1))


def beam_setup(session: Any, scenario: dict[str, Any], prescription: list[dict[str, Any]]) -> dict[str, Any]:
    """在影像上擺射束用的幾何：等中心、病人擺位、SAD、情境沒寫射束時會用的方向、CT 的病人座標 → primary。

    規則跟 `prepare` 一樣（等中心照臨床計畫或最高處方 target 的中心、擺位與 SAD 照臨床計畫的第一個射束）；
    target 的中心在結構自己的網格上算，`prepare` 在計算網格上算，兩者差不到一個計算體素。
    電子的等中心在皮膚上（工作行程裡才決定）→ `isocenter_lps` 是 `None`，射束畫成穿過 target 中心。"""
    from dataclasses import asdict

    from rtgaia_dosecalc.planning import vmat

    from .beam_geometry import SUPPORTED_POSITIONS

    technique = str(scenario.get("technique") or "imrt")
    plan_sop = str(scenario.get("plan_sop_uid") or "")
    delivery = None
    ion = None
    plan = None
    if plan_sop:
        plan = next((x for x in session.dataset.plans if str(x.get("sop_instance_uid") or "") == plan_sop), None)
        if plan is None:
            raise PrepareError("NO_PLAN", ["病例裡沒有這份計畫"])
        if technique == "impt":
            from rtgaia_dosecalc.proton import ion_plan

            ion, _why = ion_plan.read_ion_plan(plan["path"])
        if ion is None:
            delivery, _problems = read_delivery(plan["path"])
    ct = _ct_for(session, str(plan.get("frame_of_reference_uid") or "") if plan else None)
    if ct is None:
        raise PrepareError("NO_CT", ["病例裡沒有 CT（劑量要在 CT 上算）"])
    for_uid = ct.frame_of_reference_uid
    rx = [p for p in prescription if p.get("dose_gy") and p.get("structure_id")]
    top = max(rx, key=lambda p: float(p["dose_gy"])) if rx else None
    center = _structure_center(session, str(top["structure_id"]), for_uid) if top else None
    ref = ion if ion is not None and ion.beams else delivery if delivery is not None and delivery.beams else None
    ref_beam = ref.beams[0] if ref is not None else None
    if technique == "electron":
        iso = None
    elif scenario.get("isocenter", "plan") == "plan" and ref_beam is not None:
        iso = tuple(float(v) for v in ref_beam.isocenter_lps)
    elif isinstance(scenario.get("isocenter"), list):
        iso = tuple(float(v) for v in scenario["isocenter"])
    else:
        iso = center
    beams: list[dict[str, Any]] = []
    arcs: list[dict[str, Any]] = []
    if technique == "electron":
        beams = [dict(ELECTRON_DEFAULT_BEAM)]
    elif technique == "impt":
        beams = [{"name": b.name[:16], "gantry_deg": b.gantry_deg, "collimator_deg": b.collimator_deg,
                  "couch_deg": b.couch_deg} for b in ion.beams] if ion is not None else []  # fmt: skip
    elif technique in ("vmat", "dca"):
        arcs = [asdict(a) for a in (vmat.arcs_from_plan(delivery) if delivery else [])] or [
            asdict(a) for a in vmat.default_arcs()
        ]
    else:
        beams = beams_from_plan(delivery) if delivery else default_beams()
    m = _to_primary(session, for_uid)

    def primary(p: Any) -> list[float] | None:
        return None if p is None else [float(v) for v in m[:3, :3] @ np.asarray(p, dtype=np.float64) + m[:3, 3]]

    position = str(ref_beam.patient_position) if ref_beam is not None else "HFS"
    return {
        "ct_series_id": ct.series_id,
        "isocenter_lps": list(iso) if iso is not None else None,
        "isocenter_primary_mm": primary(iso),
        "target_center_lps": list(center) if center is not None else None,
        "target_center_primary_mm": primary(center),
        "patient_position": position,
        "supported_position": position in SUPPORTED_POSITIONS,
        "sad_mm": float(getattr(ref_beam, "sad_mm", None) or 1000.0),
        "lps_to_primary": [[float(v) for v in row] for row in m],
        "default_beams": beams,
        "default_arcs": arcs,
    }


def prepare(
    session: Any, *, goalset: dict[str, Any], scenario: dict[str, Any], calibrations: list[dict[str, Any]],
    user_models: list[dict[str, Any]] | None = None,
) -> tuple[PlanInput, dict[str, Any]]:  # fmt: skip
    """回 `(封包, 摘要)`；不能算 → `PrepareError`（列出全部原因）。"""
    delivery = None
    ion = None
    plan = None
    plan_sop = scenario.get("plan_sop_uid") or ""
    if plan_sop:
        plan = next((x for x in session.dataset.plans if str(x.get("sop_instance_uid") or "") == plan_sop), None)
        if plan is None:
            raise PrepareError("NO_PLAN", ["病例裡沒有這份計畫"])
        if scenario["technique"] == "impt":
            from rtgaia_dosecalc.proton import ion_plan

            ion, _why = ion_plan.read_ion_plan(plan["path"])
        delivery, problems = (None, []) if ion is not None else read_delivery(plan["path"])
        if delivery is None and ion is None:
            raise PrepareError("PLAN_NOT_SUPPORTED", problems)
        if delivery is not None and any(b.radiation_type == "ELECTRON" for b in delivery.beams):
            raise PrepareError("PLAN_NOT_SUPPORTED", ["電子計畫不能做逆向計畫"])
    ct = _ct_for(session, str(plan.get("frame_of_reference_uid") or "") if plan else None)
    if ct is None:
        raise PrepareError("NO_CT", ["病例裡沒有 CT（劑量要在 CT 上算）"])
    for_uid = ct.frame_of_reference_uid
    rx = [p for p in goalset.get("prescription") or [] if p.get("dose_gy")]
    if not rx:
        raise PrepareError("NO_PRESCRIPTION", ["條件組沒有處方劑量"])
    goals = [g for g in goalset.get("goals") or [] if g.get("structure_id")]
    from rtgaia_dosecalc.planning import templates as tp_

    unmatched_body = [
        g for g in goalset.get("goals") or []
        if not g.get("structure_id") and tp_.standard_name(str(g.get("structure") or "")) == "External"
    ]  # fmt: skip
    if not goals:
        raise PrepareError("NO_GOALS", ["條件組沒有對到結構的條件"])
    # 結構：條件用到的 ＋ 處方的 ＋ 身體
    rows = {s["structure_id"]: s for s in session.structure_list()}
    from rtgaia_dosecalc.planning import templates as tp

    body_id = next((sid for sid, s in rows.items() if tp.standard_name(str(s.get("name") or "")) == "External"), None)
    needed = list(dict.fromkeys([*(p["structure_id"] for p in rx), *(g["structure_id"] for g in goals),
                                 *([body_id] if body_id else [])]))  # fmt: skip
    missing = [sid for sid in needed if sid not in rows]
    if missing:
        raise PrepareError("NO_STRUCTURE", [f"看不到結構 {', '.join(missing)}"])
    hu = np.asarray(ct.image(ct.grid, 0), dtype=np.float32)
    # 密度覆寫（床板、支撐裝置、bolus…）先套：計算範圍與材質都看覆寫後的 CT
    overrides: list[dict[str, Any]] = []
    material: tuple[np.ndarray, np.ndarray] | None = None
    if scenario.get("density_overrides", True):
        resolved_cal = cc.resolve(calibrations, cc.scanner_of(ct.source_path or None))["calibration"]
        hu, overrides, material = density_overrides.apply(session, ct, hu, resolved_cal)
    # 身體的範圍：有身體的結構用它，沒有就用 CT 裡 HU > −400 的體素
    if body_id:
        bmask_ct = rasterize(session, body_id, ct.grid, for_uid)
    else:
        bmask_ct = hu > BODY_HU
    if not bmask_ct.any():
        raise PrepareError("NO_BODY", ["找不到身體的範圍"])
    # 計算的範圍：身體 ∪ CT 裡所有不是空氣的東西（床、頭架、面罩也會衰減射束）
    kk, jj, ii = np.nonzero(bmask_ct | (hu > SOLID_HU))
    corners = ct.grid.index_to_world(np.array([[ii.min(), jj.min(), kk.min()], [ii.max(), jj.max(), kk.max()]], float))
    spacing = float(scenario["options"].get("calc_spacing_mm", DEFAULT_CALC_SPACING_MM))
    grid = calc_grid(ct, (corners.min(axis=0), corners.max(axis=0)), spacing)
    rasterized = {sid: rasterize(session, sid, grid, for_uid, with_sub=True) for sid in needed}
    masks = {sid: m for sid, (m, _s) in rasterized.items()}
    subs = {sid: s for sid, (_m, s) in rasterized.items()}
    notes: list[str] = []
    if grid.spacing[0] > spacing + 1e-6:
        notes.append(f"計算網格 {spacing:g} mm 的體素超過上限（{MAX_CALC_VOXELS // 1_000_000} 百萬）：改用 "
                     f"{grid.spacing[0]:g} mm")  # fmt: skip
    ct_body_note = None
    if body_id is None and unmatched_body:
        # 病例沒有身體的結構：模板的「身體熱點」條件改用 CT 推出的身體（HU > BODY_HU），不然整條沒有了、熱點沒人管
        masks[CT_BODY_ID] = _ct_body_on(grid, ct, hu)
        rows[CT_BODY_ID] = {"structure_id": CT_BODY_ID, "name": CT_BODY_NAME}
        needed.append(CT_BODY_ID)
        body_id = CT_BODY_ID
        goals += [{**g, "structure_id": CT_BODY_ID, "structure": CT_BODY_NAME} for g in unmatched_body]
        goalset = {**goalset, "goals": [*(g for g in goalset.get("goals") or [] if g not in unmatched_body),
                                        *(x for x in goals if x["structure_id"] == CT_BODY_ID)]}  # fmt: skip
        ct_body_note = "沒有身體的結構：身體的熱點條件用 CT 推出的身體（HU > −400）"
    empty = [rows[sid]["name"] for sid in needed if not masks[sid].any()]
    if empty:
        raise PrepareError("EMPTY_STRUCTURE", [f"{n}：在計算網格裡是空的" for n in empty])
    roles = {p["structure_id"]: "target" for p in rx}
    structures = [{"structure_id": sid, "name": rows[sid]["name"],
                   "role": "body" if sid == body_id else roles.get(sid, "oar")} for sid in needed]  # fmt: skip
    report = report_mask(session, ct, grid, for_uid, hu, body_id if body_id != CT_BODY_ID else None)
    if scenario["technique"] == "impt":
        out = _prepare_impt(session, scenario, goalset, delivery, ion, ct, grid, hu, structures, masks, subs, rx,
                            goals, overrides, calibrations, [*notes, *([ct_body_note] if ct_body_note else [])],
                            plan_sop, material)  # fmt: skip
        out[0].report = report
        return out
    if scenario["technique"] == "electron":
        out = _prepare_electron(session, scenario, goalset, delivery, ct, grid, hu, structures, masks, subs, rx,
                                goals, overrides, calibrations, [*notes, *([ct_body_note] if ct_body_note else [])],
                                plan_sop, material)  # fmt: skip
        out[0].report = report
        return out
    # 射束與機型
    beams = list(scenario.get("beams") or []) or (beams_from_plan(delivery) if delivery else default_beams())
    ref_beam = delivery.beams[0] if delivery and delivery.beams else None
    machine = scenario.get("machine") or {}
    chosen = _chosen_model(machine.get("beam_model_id"), user_models)
    if chosen is not None:
        # 指定了射束模型（例如從零建計畫、或換一台機器）：能量、模式、MLC 照模型的；臨床計畫只提供方向與等中心
        model, why = beam_models.model_for(
            float(chosen["energy_mv"]), str(chosen["fluence_mode"]), chosen["model_id"],
            list(chosen.get("mlc_devices") or []), user_models=user_models,
        )  # fmt: skip
        if ref_beam is not None and not _same_mlc(ref_beam, chosen):
            ref_leaves = None
        else:
            ref_leaves = ref_beam
    else:
        energy = float(machine.get("energy_mv") or (ref_beam.energy_mv if ref_beam else 6.0))
        mode = str(machine.get("fluence_mode") or (ref_beam.fluence_mode if ref_beam else "STANDARD"))
        model, why = beam_models.model_for(
            energy, mode, None, ref_beam.mlc_devices if ref_beam else ["MLCX"],
            user_models=user_models, machine=ref_beam.machine if ref_beam else "",
            leaf_boundaries_mm=ref_beam.leaf_boundaries_mm if ref_beam else None,
        )  # fmt: skip
        ref_leaves = ref_beam
    if model is None:
        raise PrepareError("NO_BEAM_MODEL", [str(why)])
    from rtgaia_dosecalc.planning import dual

    layers: dict[str, Any] | None = None
    if dual.is_dual(model):
        # 雙層 MLC：最佳化在兩層錯開切出來的有效列上做（`dual`），寫成計畫時再拆回兩層
        same = ref_leaves is not None and ref_leaves.leaf2_boundaries_mm
        lay = dual.layers_for(model, ref_leaves.leaf_boundaries_mm if same else None,
                              ref_leaves.leaf2_boundaries_mm if same else None)  # fmt: skip
        layers = {"lower": [float(v) for v in lay.lower], "upper": [float(v) for v in lay.upper]}
        bounds = [float(v) for v in lay.effective]
    elif "jaw_x" not in model["params"]["collimators"]:
        raise PrepareError("MACHINE_NOT_SUPPORTED", ["這個機型沒有 jaw 也不是雙層 MLC：不支援"])
    else:
        bounds = ref_leaves.leaf_boundaries_mm if ref_leaves and ref_leaves.leaf_boundaries_mm else _model_bounds(model)
    if scenario["isocenter"] == "plan" and ref_beam is not None:
        iso = tuple(float(v) for v in ref_beam.isocenter_lps)
    elif isinstance(scenario["isocenter"], list):
        iso = tuple(scenario["isocenter"])
    else:
        top = max(rx, key=lambda p: float(p["dose_gy"]))
        kk, jj, ii = np.nonzero(masks[top["structure_id"]])
        c = grid.index_to_world(np.array([[ii.mean(), jj.mean(), kk.mean()]]))[0]
        iso = (round(float(c[0]), 1), round(float(c[1]), 1), round(float(c[2]), 1))
    position = ref_beam.patient_position if ref_beam else "HFS"
    sad = float(ref_beam.sad_mm if ref_beam else 1000.0)
    full_beams = [{**b, "isocenter_lps": list(iso), "sad_mm": sad, "patient_position": position,
                   "leaf_boundaries_mm": list(bounds)} for b in beams]  # fmt: skip
    arcs: list[dict[str, Any]] = []
    if scenario["technique"] in ("vmat", "dca"):
        from dataclasses import asdict

        from rtgaia_dosecalc.planning import vmat

        arcs = list(scenario.get("arcs") or []) or [
            asdict(a) for a in (vmat.arcs_from_plan(delivery) if delivery else [])
        ] or [asdict(a) for a in vmat.default_arcs()]
        full_beams = []
    scanner = cc.scanner_of(ct.source_path or None)
    resolved = cc.resolve(calibrations, scanner)
    fractions = int(goalset.get("fractions") or (delivery.fractions if delivery else 1))
    inp = PlanInput(
        ct_hu=hu, ct_grid=ct.grid, calc_grid=grid, calibration=resolved["calibration"], beam_model=model,
        structures=structures, masks=masks, goalset={**goalset, "fractions": fractions},
        scenario={**scenario, "beams": full_beams, "arcs": arcs,
                  "beam_defaults": {"isocenter_lps": list(iso), "sad_mm": sad, "patient_position": position,
                                    "leaf_boundaries_mm": list(bounds), "layers": layers}},
        clinical=delivery,
        meta={"plan_sop_uid": plan_sop, "ct_series_id": ct.series_id,
              **({"notes": [*notes, *([ct_body_note] if ct_body_note else [])]}
                 if notes or ct_body_note else {})},
        subs=subs, material_override=material[0] if material is not None else None,
        override_density=material[1] if material is not None else None, report=report,
    )  # fmt: skip
    summary = {
        "technique": scenario["technique"],
        "plan_sop_uid": plan_sop,
        "plan_label": delivery.plan_label if delivery else "",
        "beams": [{k: b[k] for k in ("name", "gantry_deg", "collimator_deg", "couch_deg", "wedge") if k in b}
                  for b in full_beams],
        "arcs": arcs,
        "isocenter_lps": list(iso),
        "fractions": fractions,
        "prescription": rx,
        "goals": len(goals),
        "constraints": sum(1 for g in goals if g.get("role") == "constraint"),
        "structures": [{k: s[k] for k in ("structure_id", "name", "role")} for s in structures],
        "calc_grid": {"size": list(grid.size), "spacing_mm": list(grid.spacing)},
        "ct_series_id": ct.series_id,
        "calibration": cc.summary(resolved["calibration"]),
        "calibration_fallback": resolved["fallback"],
        "density_overrides": overrides,
        "beam_model": {
            **{k: model[k] for k in ("model_id", "name", "demo", "energy_mv", "fluence_mode")},
            "model_hash": beam_models.model_hash(model),
        },
        "options": scenario["options"],
    }
    return inp, summary


ELECTRON_DEFAULT_BEAM = {"name": "E1", "gantry_deg": 0.0, "collimator_deg": 0.0, "couch_deg": 0.0, "energy_mev": 0.0,
                         "ssd_mm": 1000.0}  # fmt: skip


def _prepare_electron(session: Any, scenario: dict[str, Any], goalset: dict[str, Any], delivery: Any, ct: Any,
                      grid: Grid, hu: np.ndarray, structures: list[dict[str, Any]], masks: dict[str, np.ndarray],
                      subs: dict[str, np.ndarray], rx: list[dict[str, Any]], goals: list[dict[str, Any]],
                      overrides: list[dict[str, Any]], calibrations: list[dict[str, Any]], notes: list[str],
                      plan_sop: str, material: tuple[np.ndarray, np.ndarray] | None = None,
                      ) -> tuple[PlanInput, dict[str, Any]]:  # fmt: skip
    """電子的正向計畫：射束模型是示範電子模型，方向、能量、cutout、等中心在工作行程裡依 target 決定。"""
    model = electron_plan.beam_model()
    position = delivery.beams[0].patient_position if delivery and delivery.beams else "HFS"
    beams = [{**ELECTRON_DEFAULT_BEAM, **b, "sad_mm": 1000.0, "patient_position": position}
             for b in (scenario.get("beams") or [ELECTRON_DEFAULT_BEAM])]  # fmt: skip
    resolved = cc.resolve(calibrations, cc.scanner_of(ct.source_path or None))
    fractions = int(goalset.get("fractions") or (delivery.fractions if delivery else 1))
    inp = PlanInput(
        ct_hu=hu, ct_grid=ct.grid, calc_grid=grid, calibration=resolved["calibration"], beam_model=model,
        structures=structures, masks=masks, goalset={**goalset, "fractions": fractions},
        scenario={**scenario, "beams": beams, "arcs": []}, clinical=delivery,
        meta={"plan_sop_uid": plan_sop, "ct_series_id": ct.series_id, **({"notes": notes} if notes else {})},
        subs=subs, material_override=material[0] if material is not None else None,
        override_density=material[1] if material is not None else None,
    )  # fmt: skip
    summary = {
        "technique": "electron",
        "plan_sop_uid": plan_sop,
        "plan_label": delivery.plan_label if delivery else "",
        "beams": [{k: b[k] for k in ("name", "gantry_deg", "collimator_deg", "couch_deg", "energy_mev", "ssd_mm")}
                  for b in beams],
        "arcs": [],
        "isocenter_lps": None,
        "fractions": fractions,
        "prescription": rx,
        "goals": len(goals),
        "constraints": sum(1 for g in goals if g.get("role") == "constraint"),
        "structures": [{k: s[k] for k in ("structure_id", "name", "role")} for s in structures],
        "calc_grid": {"size": list(grid.size), "spacing_mm": list(grid.spacing)},
        "ct_series_id": ct.series_id,
        "calibration": cc.summary(resolved["calibration"]),
        "calibration_fallback": resolved["fallback"],
        "density_overrides": overrides,
        "beam_model": {
            **{k: model[k] for k in ("model_id", "name", "demo", "energy_mv", "fluence_mode")},
            "model_hash": beam_models.model_hash(model),
        },
        "options": scenario["options"],
    }
    return inp, summary


IMPT_AUTO_BEAMS = 2
"""IMPT 沒有指定射束、也沒有質子計畫可以照抄時：自動選這麼多個方向。"""


def _prepare_impt(session: Any, scenario: dict[str, Any], goalset: dict[str, Any], delivery: Any, ion: Any, ct: Any,
                  grid: Grid, hu: np.ndarray, structures: list[dict[str, Any]], masks: dict[str, np.ndarray],
                  subs: dict[str, np.ndarray], rx: list[dict[str, Any]], goals: list[dict[str, Any]],
                  overrides: list[dict[str, Any]], calibrations: list[dict[str, Any]], notes: list[str],
                  plan_sop: str, material: tuple[np.ndarray, np.ndarray] | None = None,
                  ) -> tuple[PlanInput, dict[str, Any]]:  # fmt: skip
    """IMPT：質子射束模型（示範的 PBS 模型）、射束方向（情境的，不然照質子計畫，再不然自動選）、等中心
    （質子或光子計畫的，不然 target 的中心）；spot 與能量層在工作行程裡依 target 擺。"""
    from rtgaia_dosecalc.proton import beam_model as proton_models

    machine = scenario.get("machine") or {}
    model, why = proton_models.model_for(machine.get("beam_model_id"))
    if model is None:
        raise PrepareError("NO_BEAM_MODEL", [str(why)])
    opts = dict(scenario["options"])
    beams = list(scenario.get("beams") or [])
    auto = int(opts.get("auto_angles") or 0)
    if not beams and not auto and ion is not None:
        beams = [{"name": b.name[:16], "gantry_deg": b.gantry_deg, "collimator_deg": b.collimator_deg,
                  "couch_deg": b.couch_deg} for b in ion.beams]  # fmt: skip
    # 有射束就照射束；沒有射束（也沒有質子計畫可以照抄）才自動選角
    opts["auto_angles"] = 0 if beams else (auto or IMPT_AUTO_BEAMS)
    ref_iso = (ion.beams[0].isocenter_lps if ion is not None and ion.beams
               else delivery.beams[0].isocenter_lps if delivery is not None and delivery.beams else None)  # fmt: skip
    if scenario["isocenter"] == "plan" and ref_iso is not None:
        iso = tuple(float(v) for v in ref_iso)
    elif isinstance(scenario["isocenter"], list):
        iso = tuple(scenario["isocenter"])
    else:
        top = max(rx, key=lambda p: float(p["dose_gy"]))
        kk, jj, ii = np.nonzero(masks[top["structure_id"]])
        c = grid.index_to_world(np.array([[ii.mean(), jj.mean(), kk.mean()]]))[0]
        iso = (round(float(c[0]), 1), round(float(c[1]), 1), round(float(c[2]), 1))
    ref = ion if ion is not None and ion.beams else delivery if delivery is not None and delivery.beams else None
    position = ref.beams[0].patient_position if ref is not None else "HFS"
    resolved = cc.resolve(calibrations, cc.scanner_of(ct.source_path or None))
    fractions = int(goalset.get("fractions") or (ion.fractions if ion is not None else
                                                 delivery.fractions if delivery is not None else 1))  # fmt: skip
    scen = {**scenario, "options": opts, "beams": beams, "arcs": [],
            "beam_defaults": {"isocenter_lps": list(iso), "patient_position": position}}  # fmt: skip
    inp = PlanInput(
        ct_hu=hu, ct_grid=ct.grid, calc_grid=grid, calibration=resolved["calibration"], beam_model=model,
        structures=structures, masks=masks, goalset={**goalset, "fractions": fractions}, scenario=scen,
        clinical=delivery,
        meta={"plan_sop_uid": plan_sop, "ct_series_id": ct.series_id, **({"notes": notes} if notes else {})},
        subs=subs, material_override=material[0] if material is not None else None,
        override_density=material[1] if material is not None else None,
    )  # fmt: skip
    summary = {
        "technique": "impt",
        "plan_sop_uid": plan_sop,
        "plan_label": (ion.plan_label if ion is not None else delivery.plan_label if delivery is not None else ""),
        "beams": [{k: b[k] for k in ("name", "gantry_deg", "collimator_deg", "couch_deg") if k in b} for b in beams],
        "arcs": [],
        "isocenter_lps": list(iso),
        "fractions": fractions,
        "prescription": rx,
        "goals": len(goals),
        "constraints": sum(1 for g in goals if g.get("role") == "constraint"),
        "structures": [{k: s[k] for k in ("structure_id", "name", "role")} for s in structures],
        "calc_grid": {"size": list(grid.size), "spacing_mm": list(grid.spacing)},
        "ct_series_id": ct.series_id,
        "calibration": cc.summary(resolved["calibration"]),
        "calibration_fallback": resolved["fallback"],
        "density_overrides": overrides,
        "beam_model": {**{k: model[k] for k in ("model_id", "name", "demo", "energy_mv", "fluence_mode")},
                       "particle": "proton", "model_hash": beam_models.model_hash(model)},
        "options": opts,
    }
    return inp, summary


def _chosen_model(model_id: Any, user_models: list[dict[str, Any]] | None) -> dict[str, Any] | None:
    if not model_id:
        return None
    m = next((x for x in beam_models.builtin_models() if x["model_id"] == model_id), None)
    if m is None:
        m = next((u["model"] for u in user_models or [] if u["model"]["model_id"] == model_id), None)
    if m is None:
        raise PrepareError("NO_BEAM_MODEL", [f"沒有射束模型 {model_id}"])
    return m


def _same_mlc(beam: Any, model: dict[str, Any]) -> bool:
    """臨床計畫的射束跟模型是同一種 MLC（裝置、Millennium／HD120）：葉片邊界照計畫的。"""
    if list(beam.mlc_devices or []) != list(model.get("mlc_devices") or []):
        return False
    fam = model.get("mlc_family")
    return fam is None or beam_models.mlc_family(beam.leaf_boundaries_mm) in (None, fam)


def _model_bounds(model: dict[str, Any]) -> list[float]:
    from rtgaia_dosecalc.water import MILLENNIUM_120

    if model.get("mlc_family") == beam_models.HD120:
        return list(beam_models.HD120_BOUNDARIES_MM)
    return list(MILLENNIUM_120)


# ── 執行（worker）──────────────────────────────────────────────────────────────


async def run_planning(app: Any, job: Any) -> None:
    from .jobs import TERMINAL

    work = Path(job.request["work_dir"])
    out = work / "out"
    if out.exists():
        shutil.rmtree(out)
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "rtgaia_dosecalc", "plan", "--input", str(work / "in"), "--output", str(out),
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE, env=dict(os.environ),
    )  # fmt: skip
    last: tuple[str, float, str] | None = None
    queue = await app.job_queue_async()
    try:
        while True:
            try:
                await asyncio.wait_for(proc.wait(), timeout=PROGRESS_EVERY_SECONDS)
                break
            except TimeoutError:
                pass
            fresh = await queue.get(job.job_id)
            if fresh is not None and fresh.status in TERMINAL:
                proc.kill()
                await proc.wait()
                return
            try:
                p = json.loads((out / "progress.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            key = (str(p.get("phase")), float(p.get("percent") or 0), str(p.get("message") or ""))
            if key == last:
                continue
            last = key

            def progress(f: Any, k: tuple[str, float, str] = key) -> bool:
                if f.status in TERMINAL:
                    return False
                f.phase, f.percent = k[0][:32], int(min(99, k[1]))
                f.result = {**f.result, "progress": k[2][:200]}
                return True

            await app.mutate_job(job.job_id, progress)
            push = {"jobId": job.job_id, "phase": key[0][:32], "percent": int(min(99, key[1]))}
            await app.notify_case(job.case_id, "job.progress", push)
    except asyncio.CancelledError:
        proc.kill()
        raise
    stderr = (await proc.stderr.read()).decode("utf-8", "replace")[-2000:] if proc.stderr else ""
    if proc.returncode != 0:
        err = out / "error.json"
        message = json.loads(err.read_text(encoding="utf-8")).get("message") if err.exists() else stderr
        raise RuntimeError(f"逆向計畫失敗：{message or f'exit {proc.returncode}'}")
    result = json.loads((out / "result.json").read_text(encoding="utf-8"))
    job.result = {**job.result, "planning": result}


def new_work_dir(job_id: str) -> Path:
    return work_root() / job_id


def navigate_package(parent_work: Path, new_work: Path, weights: dict[str, float]) -> dict[str, Any]:
    """導航點的封包：複製上一個工作的輸入，情境加 `navigate`（錨點的目錄、λ）。回錨點清單（檢查用）。"""
    from rtgaia_dosecalc.planning.package import read_result

    res = read_result(parent_work / "out")
    anchors = {a["anchor_id"]: a["dir"] for a in res.get("anchors") or []}
    bad = [k for k in weights if k not in anchors]
    if bad:
        raise PrepareError("BAD_WEIGHTS", [f"沒有這些錨點：{', '.join(bad)}"])
    if not any(v > 0 for v in weights.values()):
        raise PrepareError("BAD_WEIGHTS", ["權重都是 0"])
    shutil.copytree(parent_work / "in", new_work / "in")
    doc = json.loads((new_work / "in" / "input.json").read_text(encoding="utf-8"))
    doc["scenario"]["navigate"] = {"parent_out": str(parent_work / "out"), "dirs": anchors,
                                   "weights": {k: float(v) for k, v in weights.items() if v > 0}}  # fmt: skip
    (new_work / "in" / "input.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return res
