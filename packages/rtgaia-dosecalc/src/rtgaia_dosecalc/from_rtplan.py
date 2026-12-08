"""RTPLAN（光子、電子）→ `Delivery`。不支援的項目一律擋下並說明，不默默近似。

* 只算治療射束（`TreatmentDeliveryType = TREATMENT`）；SETUP 射束略過。
* 控制點只寫有變的欄位（PS3.3 C.8.8.14.5）→ 往後帶，每個控制點都是完整狀態。
* 射束的 MU ＝ 第一個 fraction group 的 `BeamMeterset`；累積 MU ＝ 累積權重 ÷ 最終權重 × MU。
* 沒有 X jaw → 用 MLC 的最外側葉片；沒有 Y jaw → 用葉片邊界的兩端；都沒有 → 擋。

楔形：動態楔形 EDW 計算前由 `edw.expand` 展開；物理楔形板（STANDARD、MOTORIZED）照射束模型的配件算，電動楔形
每個控制點的 `WedgePositionSequence`（IN／OUT）讀成 `wedge_in`。
**擋下的**：光子與電子以外的射束；光子的擋塊、補償器、施照筒；
機架俯仰、床 pitch／roll 不為 0；一個射束裡准直器或床角
會變；沒有 MU；擺位不是 HFS／HFP／FFS／FFP；MLCY、不認得的裝置。
bolus 只讀參照的 ROI 編號：它是病人模型的一部分（BOLUS 結構要有密度覆寫，見 `rtgaia_core.density_overrides`）。
雙層 MLC（Halcyon 的 MLCX1 ＋ MLCX2）：第一層放在 `mlc_a／mlc_b`、第二層 `mlc2_a／mlc2_b`，兩層都開才透光。

電子射束（`_electron`）：開口 ＝ cutout（`BlockSequence` 裡唯一的 APERTURE 擋塊，`BlockData` 是投影到等中心平面的
輪廓）；沒有 cutout 就用施源器的開口（`ApplicatorGeometrySequence`，沒有的話從 `ApplicatorID` 讀「10x10」「A10」
這類寫法，單位 cm）。擋下的：弧形照射、遮擋塊（SHIELDING）、不只一個 cutout 或施源器、楔形板、補償器。
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

from . import edw
from .delivery import DEFAULT_SAD_MM, PATIENT_TO_LPS, Beam, ControlPoint, Delivery

JAW_X = frozenset({"X", "ASYMX"})
JAW_Y = frozenset({"Y", "ASYMY"})
MLC_X = frozenset({"MLCX"})
ANGLE_TOL = 1e-3


def _f(v: Any) -> float | None:
    try:
        return None if v is None or v == "" else float(v)
    except (TypeError, ValueError):
        return None


def _s(v: Any) -> str:
    return str(v).strip() if v is not None else ""


def read_delivery(path: str | Path, beam_numbers: list[int] | None = None) -> tuple[Delivery | None, list[str]]:
    """回 `(Delivery, 問題)`；有任何問題 → Delivery 是 None（整份計畫不算，避免算出缺射束的劑量還以為是完整的）。"""
    import pydicom

    ds = pydicom.dcmread(str(path), stop_before_pixels=True)
    problems: list[str] = []
    if _s(ds.get("Modality")) != "RTPLAN":
        return None, ["不是 RTPLAN"]
    if ds.get("IonBeamSequence"):
        return None, ["RT Ion Plan（質子）：劑量計算還沒接上，目前可以看計畫與做計畫檢查"]
    fgs = list(ds.get("FractionGroupSequence") or [])
    if not fgs:
        return None, ["計畫沒有 fraction group"]
    fg = fgs[0]
    if len(fgs) > 1:
        problems.append("計畫有不只一個 fraction group：只支援一個")
    fractions = int(fg.get("NumberOfFractionsPlanned") or 0) or 1
    meterset = {
        int(rb.ReferencedBeamNumber): _f(rb.get("BeamMeterset"))
        for rb in fg.get("ReferencedBeamSequence") or []
        if rb.get("ReferencedBeamNumber") is not None
    }
    setups = {
        int(p.PatientSetupNumber): _s(p.get("PatientPosition"))
        for p in ds.get("PatientSetupSequence") or []
        if p.get("PatientSetupNumber") is not None
    }
    beams: list[Beam] = []
    for b in ds.get("BeamSequence") or []:
        number = int(b.BeamNumber) if b.get("BeamNumber") is not None else None
        name = _s(b.get("BeamName")) or f"beam {number}"
        if (_s(b.get("TreatmentDeliveryType")) or "TREATMENT") != "TREATMENT":
            continue
        if number is None or number not in meterset:
            continue  # 不在 fraction group 裡的射束不照
        if beam_numbers is not None and number not in beam_numbers:
            continue
        beam, why = _beam(b, number, name, meterset.get(number), setups)
        problems += [f"{name}：{w}" for w in why]
        if beam is not None:
            beams.append(beam)
    if not beams and not problems:
        problems.append("計畫裡沒有可以計算的治療射束")
    if problems:
        return None, problems
    return (
        Delivery(
            beams=beams,
            fractions=fractions,
            plan_label=_s(ds.get("RTPlanLabel")),
            plan_sop_uid=_s(ds.get("SOPInstanceUID")),
        ),
        [],
    )


def _tilts(cp: Any, why: list[str]) -> None:
    for attr, label in (
        ("GantryPitchAngle", "機架俯仰"),
        ("TableTopPitchAngle", "床的 pitch"),
        ("TableTopRollAngle", "床的 roll"),
    ):
        v = _f(cp.get(attr))
        if v is not None and abs(v) > ANGLE_TOL and f"{label} {v:g}°：還不支援" not in why:
            why.append(f"{label} {v:g}°：還不支援")


def _beam(b: Any, number: int, name: str, mu: float | None, setups: dict[int, str]) -> tuple[Beam | None, list[str]]:
    why: list[str] = []
    rt = _s(b.get("RadiationType"))
    if rt == "ELECTRON":
        return _electron(b, number, name, mu, setups)
    if rt != "PHOTON":
        why.append(f"射束種類 {rt or '(缺)'}：只支援光子與電子")
    wedge = None
    if int(b.get("NumberOfWedges") or 0) > 0:
        items = list(b.get("WedgeSequence") or [])
        if len(items) != 1:
            why.append("楔形板不只一個（或缺 WedgeSequence）：還不支援")
        else:
            wedge, problem = edw.parse_wedge(items[0])
            if problem:
                why.append(problem)
    boli = [int(r.ReferencedROINumber) for r in b.get("ReferencedBolusSequence") or [] if r.get("ReferencedROINumber")]
    if int(b.get("NumberOfBoli") or 0) > 0 and not boli:
        why.append("有 bolus 但沒有參照的結構（ReferencedBolusSequence）：不知道 bolus 在哪")
    for attr, label in (
        ("NumberOfBlocks", "擋塊"),
        ("NumberOfCompensators", "補償器"),
    ):
        if int(b.get(attr) or 0) > 0:
            why.append(f"有{label}：還不支援")
    if b.get("ApplicatorSequence"):
        why.append("有施照筒：還不支援")
    if mu is None or mu <= 0:
        why.append("沒有 MU（fraction group 的 BeamMeterset）")
    position = setups.get(int(b.get("ReferencedPatientSetupNumber") or 0), "") or (
        next(iter(setups.values())) if len(setups) == 1 else ""
    )
    if position not in PATIENT_TO_LPS:
        why.append(f"病人擺位 {position or '(缺)'}：只支援 HFS／HFP／FFS／FFP")
    devices = {_s(d.get("RTBeamLimitingDeviceType")): d for d in b.get("BeamLimitingDeviceSequence") or []}
    dual = "MLCX1" in devices or "MLCX2" in devices
    mlc_dev = devices.get("MLCX1") if dual else next((d for k, d in devices.items() if k in MLC_X), None)
    mlc2_dev = devices.get("MLCX2") if dual else None
    if any(k.startswith("MLCY") for k in devices):
        why.append("MLCY（沿 Y 的 MLC）：還不支援")
    if dual and not ("MLCX1" in devices and "MLCX2" in devices):
        why.append("只有一層的雙層 MLC（MLCX1／MLCX2 只出現一個）：不知道怎麼算")
    if dual and "MLCX" in devices:
        why.append("同時有 MLCX 與 MLCX1／MLCX2：不知道怎麼算")
    unknown = sorted(
        k for k in devices if k not in JAW_X | JAW_Y | MLC_X | {"MLCX1", "MLCX2"} and not k.startswith("MLCY")
    )
    if unknown:
        why.append(f"不認得的射束限制裝置 {'、'.join(unknown)}：不知道怎麼算")
    bounds = (
        [float(v) for v in mlc_dev.LeafPositionBoundaries]
        if mlc_dev is not None and mlc_dev.get("LeafPositionBoundaries")
        else None
    )
    bounds2 = (
        [float(v) for v in mlc2_dev.LeafPositionBoundaries]
        if mlc2_dev is not None and mlc2_dev.get("LeafPositionBoundaries")
        else None
    )
    final = _f(b.get("FinalCumulativeMetersetWeight"))
    if final is None or final <= 0:
        why.append("FinalCumulativeMetersetWeight 無效")
    fluence = "STANDARD"
    for fm in b.get("PrimaryFluenceModeSequence") or []:
        if _s(fm.get("FluenceMode")) == "NON_STANDARD":
            fluence = _s(fm.get("FluenceModeID")) or "NON_STANDARD"
    if fluence not in ("STANDARD", "FFF"):
        why.append(f"射束模式 {fluence}：只支援 STANDARD 與 FFF")
    state: dict[str, Any] = {
        "gantry": None,
        "coll": None,
        "couch": None,
        "weight": None,
        "x": None,
        "y": None,
        "mlc": None,
        "mlc2": None,
        "energy": None,
        "wedge_in": None,
    }
    cps: list[ControlPoint] = []
    for cp in b.get("ControlPointSequence") or []:
        for attr, key in (
            ("GantryAngle", "gantry"),
            ("BeamLimitingDeviceAngle", "coll"),
            ("PatientSupportAngle", "couch"),
            ("CumulativeMetersetWeight", "weight"),
            ("NominalBeamEnergy", "energy"),
        ):
            if attr in cp:
                state[key] = _f(cp.get(attr))
        _tilts(cp, why)
        for wp in cp.get("WedgePositionSequence") or []:
            v = _s(wp.get("WedgePosition"))
            if v in ("IN", "OUT"):
                state["wedge_in"] = v == "IN"
        for pos in cp.get("BeamLimitingDevicePositionSequence") or []:
            kind = _s(pos.get("RTBeamLimitingDeviceType"))
            values = [float(v) for v in pos.get("LeafJawPositions") or []]
            if kind in JAW_X and len(values) == 2:
                state["x"] = (values[0], values[1])
            elif kind in JAW_Y and len(values) == 2:
                state["y"] = (values[0], values[1])
            elif kind in (MLC_X | {"MLCX1"}) and values and len(values) % 2 == 0:
                n = len(values) // 2
                state["mlc"] = (values[:n], values[n:])
            elif kind == "MLCX2" and values and len(values) % 2 == 0:
                n = len(values) // 2
                state["mlc2"] = (values[:n], values[n:])
        if None in (state["gantry"], state["weight"]):
            why.append("控制點缺機架角或累積權重")
            break
        jaw_x, jaw_y = state["x"], state["y"]
        if jaw_x is None and state["mlc"] is not None:
            jaw_x = (min(state["mlc"][0]), max(state["mlc"][1]))
        if jaw_y is None and bounds is not None:
            jaw_y = (bounds[0], bounds[-1])
        if jaw_x is None or jaw_y is None:
            why.append("沒有 jaw 也沒有 MLC：不知道開口")
            break
        cps.append(
            ControlPoint(
                cumulative_mu=(state["weight"] / final * mu) if final and mu else 0.0,
                gantry_deg=float(state["gantry"]) % 360.0,
                collimator_deg=float(state["coll"] or 0.0),
                couch_deg=float(state["couch"] or 0.0),
                jaw_x=jaw_x,
                jaw_y=jaw_y,
                mlc_a=list(state["mlc"][0]) if state["mlc"] is not None else None,
                mlc_b=list(state["mlc"][1]) if state["mlc"] is not None else None,
                mlc2_a=list(state["mlc2"][0]) if state["mlc2"] is not None else None,
                mlc2_b=list(state["mlc2"][1]) if state["mlc2"] is not None else None,
                wedge_in=state["wedge_in"] if wedge is not None and wedge.get("type") == "PHYSICAL" else None,
            )
        )
    if len(cps) < 2 and not why:
        why.append("控制點少於兩個")
    if cps:
        if any(abs(c.collimator_deg - cps[0].collimator_deg) > ANGLE_TOL for c in cps):
            why.append("准直器角在射束裡會變：還不支援")
        if any(abs(c.couch_deg - cps[0].couch_deg) > ANGLE_TOL for c in cps):
            why.append("床角在射束裡會變：還不支援")
    iso = None
    for cp in b.get("ControlPointSequence") or []:
        if cp.get("IsocenterPosition") is not None:
            iso = tuple(float(v) for v in cp.IsocenterPosition)
            break
    if iso is None:
        why.append("沒有等中心（IsocenterPosition）")
    if why:
        return None, why
    assert iso is not None and mu is not None
    return (
        Beam(
            number=number,
            name=name,
            energy_mv=float(state["energy"] or 0.0),
            fluence_mode=fluence,
            sad_mm=_f(b.get("SourceAxisDistance")) or DEFAULT_SAD_MM,
            isocenter_lps=iso,  # type: ignore[arg-type]
            patient_position=position,
            mu=float(mu),
            control_points=cps,
            leaf_boundaries_mm=bounds,
            machine=_s(b.get("TreatmentMachineName")),
            mlc_devices=["MLCX1", "MLCX2"] if dual else (["MLCX"] if mlc_dev is not None else []),
            leaf2_boundaries_mm=bounds2,
            wedge=wedge,
            bolus_roi_numbers=boli,
        ),
        [],
    )


CIRCLE_POINTS = 72
"""圓形施源器的開口用幾邊形近似。"""


def applicator_of(a: Any) -> dict[str, Any]:
    """施源器 → `{id, type, shape, opening_mm, opening_from, defines_aperture}`；`opening_mm` 是等中心平面的
    (x, y)，讀不到是 None。"""
    app_id, kind = _s(a.get("ApplicatorID")), _s(a.get("ApplicatorType"))
    shape = "circle" if kind == "ELECTRON_CIRC" else "rectangle"
    opening: tuple[float, float] | None = None
    source = ""
    for g in a.get("ApplicatorGeometrySequence") or []:
        aperture = _s(g.get("ApplicatorApertureShape"))
        if aperture == "SYM_CIRCULAR":
            shape = "circle"
        ox, oy, o = _f(g.get("ApplicatorOpeningX")), _f(g.get("ApplicatorOpeningY")), _f(g.get("ApplicatorOpening"))
        if aperture == "SYM_RECTANGLE" and ox and oy:
            opening, source = (ox, oy), "geometry"
        elif o:
            opening, source = (o, o), "geometry"
        break
    if opening is None:
        # 施源器名稱的慣用寫法（cm）：「10x10」「6 X 10」、「A10」「E15」「10」
        m = re.search(r"(\d+(?:\.\d+)?)\s*[xX×]\s*(\d+(?:\.\d+)?)", app_id)
        m1 = re.fullmatch(r"[A-Za-z]{0,3}\s*(\d+(?:\.\d+)?)\s*(?:cm)?", app_id)
        if m:
            opening, source = (float(m.group(1)) * 10.0, float(m.group(2)) * 10.0), "id"
        elif m1:
            opening, source = (float(m1.group(1)) * 10.0, float(m1.group(1)) * 10.0), "id"
    return {"id": app_id, "type": kind, "shape": shape, "opening_mm": list(opening) if opening else None,
            "opening_from": source, "defines_aperture": False}  # fmt: skip


def opening_polygon(applicator: dict[str, Any]) -> list[list[float]]:
    x, y = applicator["opening_mm"]
    if applicator["shape"] == "circle":
        t = [2 * math.pi * i / CIRCLE_POINTS for i in range(CIRCLE_POINTS)]
        return [[x / 2 * math.cos(a), y / 2 * math.sin(a)] for a in t]
    return [[-x / 2, -y / 2], [x / 2, -y / 2], [x / 2, y / 2], [-x / 2, y / 2]]


def _electron(
    b: Any, number: int, name: str, mu: float | None, setups: dict[int, str]
) -> tuple[Beam | None, list[str]]:
    """電子射束：施源器、cutout、角度、MU（只支援固定角度的射束）。"""
    why: list[str] = []
    for attr, label in (("NumberOfWedges", "楔形板"), ("NumberOfCompensators", "補償器")):
        if int(b.get(attr) or 0) > 0:
            why.append(f"電子射束有{label}：還不支援")
    boli = [int(r.ReferencedROINumber) for r in b.get("ReferencedBolusSequence") or [] if r.get("ReferencedROINumber")]
    if int(b.get("NumberOfBoli") or 0) > 0 and not boli:
        why.append("有 bolus 但沒有參照的結構（ReferencedBolusSequence）：不知道 bolus 在哪")
    if mu is None or mu <= 0:
        why.append("沒有 MU（fraction group 的 BeamMeterset）")
    position = setups.get(int(b.get("ReferencedPatientSetupNumber") or 0), "") or (
        next(iter(setups.values())) if len(setups) == 1 else ""
    )
    if position not in PATIENT_TO_LPS:
        why.append(f"病人擺位 {position or '(缺)'}：只支援 HFS／HFP／FFS／FFP")
    apps = list(b.get("ApplicatorSequence") or [])
    if len(apps) > 1:
        why.append("不只一個施源器：不知道怎麼算")
    applicator = applicator_of(apps[0]) if apps else None
    blocks = list(b.get("BlockSequence") or []) if int(b.get("NumberOfBlocks") or 0) > 0 else []
    cutouts = [k for k in blocks if _s(k.get("BlockType")) == "APERTURE"]
    if len(cutouts) < len(blocks):
        why.append("電子射束的遮擋塊（SHIELDING）：還不支援")
    aperture: list[list[float]] | None = None
    cutout: dict[str, Any] | None = None
    if len(cutouts) > 1:
        why.append("不只一個 cutout：不知道怎麼算")
    elif cutouts:
        data = [float(v) for v in cutouts[0].get("BlockData") or []]
        n = int(cutouts[0].get("BlockNumberOfPoints") or len(data) // 2)
        if n < 3 or len(data) != 2 * n:
            why.append("cutout 的輪廓（BlockData）不完整")
        else:
            aperture = [[data[2 * i], data[2 * i + 1]] for i in range(n)]
        k = cutouts[0]
        cutout = {
            "material_id": _s(k.get("MaterialID")),
            "thickness_mm": _f(k.get("BlockThickness")),
            "tray_mm": _f(k.get("SourceToBlockTrayDistance")),
            "mounting": _s(k.get("BlockMountingPosition")),
            "divergent": _s(k.get("BlockDivergence")) != "ABSENT",
        }
    elif applicator is not None and applicator["opening_mm"]:
        aperture = opening_polygon(applicator)
        applicator["defines_aperture"] = True
    else:
        why.append("沒有 cutout，也讀不到施源器的開口：不知道照野")
    state: dict[str, Any] = {"gantry": None, "coll": None, "couch": None, "weight": None, "energy": None}
    angles: list[tuple[float, float, float]] = []
    ssd = iso = None
    weights: list[float] = []
    for cp in b.get("ControlPointSequence") or []:
        for attr, key in (
            ("GantryAngle", "gantry"),
            ("BeamLimitingDeviceAngle", "coll"),
            ("PatientSupportAngle", "couch"),
            ("CumulativeMetersetWeight", "weight"),
            ("NominalBeamEnergy", "energy"),
        ):
            if attr in cp:
                state[key] = _f(cp.get(attr))
        _tilts(cp, why)
        if ssd is None and cp.get("SourceToSurfaceDistance") is not None:
            ssd = _f(cp.SourceToSurfaceDistance)
        if iso is None and cp.get("IsocenterPosition") is not None:
            iso = tuple(float(v) for v in cp.IsocenterPosition)
        if None in (state["gantry"], state["weight"]):
            why.append("控制點缺機架角或累積權重")
            break
        angles.append((float(state["gantry"]) % 360.0, float(state["coll"] or 0.0), float(state["couch"] or 0.0)))
        weights.append(float(state["weight"]))
    final = _f(b.get("FinalCumulativeMetersetWeight"))
    if final is None or final <= 0:
        why.append("FinalCumulativeMetersetWeight 無效")
    if not state["energy"]:
        why.append("沒有標稱能量（NominalBeamEnergy）")
    if len(angles) < 2 and "控制點缺機架角或累積權重" not in why:
        why.append("控制點少於兩個")
    for k, label in ((0, "機架角"), (1, "准直器角"), (2, "床角")):
        if angles and any(abs(((a[k] - angles[0][k] + 180.0) % 360.0) - 180.0) > ANGLE_TOL for a in angles):
            why.append(f"電子射束的{label}在射束裡會變（弧形照射）：還不支援")
    if iso is None:
        why.append("沒有等中心（IsocenterPosition）")
    if why:
        return None, why
    assert iso is not None and mu is not None and aperture is not None and final is not None
    xs, ys = [p[0] for p in aperture], [p[1] for p in aperture]
    gantry, coll, couch = angles[0]
    cps = [
        ControlPoint(cumulative_mu=w / final * mu, gantry_deg=gantry, collimator_deg=coll, couch_deg=couch,
                     jaw_x=(min(xs), max(xs)), jaw_y=(min(ys), max(ys)))  # fmt: skip
        for w in (weights[0], weights[-1])
    ]
    return (
        Beam(
            number=number,
            name=name,
            energy_mv=float(state["energy"]),
            fluence_mode="STANDARD",
            sad_mm=_f(b.get("SourceAxisDistance")) or DEFAULT_SAD_MM,
            isocenter_lps=iso,  # type: ignore[arg-type]
            patient_position=position,
            mu=float(mu),
            control_points=cps,
            machine=_s(b.get("TreatmentMachineName")),
            bolus_roi_numbers=boli,
            radiation_type="ELECTRON",
            applicator=applicator,
            aperture_mm=aperture,
            ssd_mm=ssd,
            cutout=cutout,
        ),
        [],
    )
