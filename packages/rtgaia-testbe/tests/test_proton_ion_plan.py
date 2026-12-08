"""質子 PBS 的 RT Ion Plan：讀取（每 spot 的 meterset、能量層、寫法的變體）與拒算、計畫一致性檢查（對照機器設定檔）、
計畫面板用的讀取（射束表、BEV 的 spot map）與 API。測資是合成的 Ion Plan（`synth_ion_plan`）。"""

from __future__ import annotations

from pathlib import Path

import pydicom
import pytest
from rtgaia_core.loaders.rtplan import read_beam_control_points, read_plan_beams
from rtgaia_dosecalc.proton import machine as pm
from rtgaia_dosecalc.proton.ion_plan import read_ion_plan
from rtgaia_dosecalc.proton.plan_check import check_plan, delivery_time_s, run_checks
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_ion_plan as si
from rtgaia_testbe.fixtures import synth_plan


@pytest.fixture(scope="module")
def case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("synth-ion"), ion=True)


def _plan(case) -> Path:  # type: ignore[no-untyped-def]
    return case.root / "RP" / "RP.synthPBS.dcm"


def _variant(case, tmp_path: Path, **kw) -> Path:  # type: ignore[no-untyped-def]
    path, _ = si.write(case, case.expected["frame_of_reference_uid"], "1.2.826.0.1.3680043.10.9", si.IonVariant(**kw),
                       name=f"RP.{tmp_path.name}.dcm")  # fmt: skip
    return path


def _edited(case, tmp_path: Path, edit) -> Path:  # type: ignore[no-untyped-def]
    ds = pydicom.dcmread(_plan(case))
    edit(ds.IonBeamSequence[0])
    p = tmp_path / "edited.dcm"
    ds.save_as(p)
    return p


# ── 讀取 ──────────────────────────────────────────────────────────────────────


def test_read_ion_plan(case) -> None:  # type: ignore[no-untyped-def]
    d, problems = read_ion_plan(_plan(case))
    assert problems == [] and d is not None and d.fractions == 2 and d.prescription_gy == [60.0]
    assert [b.name for b in d.beams] == ["G090", "G270"] and [b.gantry_deg for b in d.beams] == [90.0, 270.0]
    b = d.beams[0]
    n = len(si.spot_grid())
    assert len(b.layers) == len(si.ENERGIES_MEV) and b.spot_count == n * len(si.ENERGIES_MEV)
    assert [lay.nominal_mev for lay in b.layers] == list(si.ENERGIES_MEV)
    assert b.total_meterset == pytest.approx(si.BEAM_MU)
    shares = si.layer_shares()
    assert sum(b.layers[-1].meterset) == pytest.approx(si.BEAM_MU * shares[-1]), "深的層權重大"
    assert b.unit == "MU" and b.virtual_sad_mm == (2000.0, 1800.0) and b.layers[0].snout_position_mm == si.SNOUT_MM
    assert b.layers[0].positions_mm == [[x, y] for x, y in si.spot_grid()]
    assert d.conventions == {"weights": "absolute", "max_paintings": 1, "snout_moves": False, "units": ["MU"],
                             "tune_ids": ["3.0"]}  # fmt: skip


def test_variants_give_the_same_spot_meterset(case, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """相對權重、NP、paintings、range shifter、snout 移動：每 spot 的量一樣（NP ＝ MU × 每 MU 質子數），寫法記在
    `conventions`。"""
    ref, _ = read_ion_plan(_plan(case))
    path = _variant(case, tmp_path, weights="relative", unit="NP", paintings=2, range_shifter=True, snout_moves=True)
    d, problems = read_ion_plan(path)
    assert problems == [] and d is not None
    assert d.conventions["weights"] == "relative" and d.conventions["units"] == ["NP"]
    assert d.conventions["max_paintings"] == 2 and d.conventions["snout_moves"] is True
    b, r = d.beams[0], ref.beams[0]  # type: ignore[union-attr]
    assert b.total_meterset == pytest.approx(r.total_meterset * si.PROTONS_PER_MU)
    assert b.layers[3].meterset[0] == pytest.approx(r.layers[3].meterset[0] * si.PROTONS_PER_MU)
    rs = b.layers[0].range_shifter
    assert rs == {"number": 1, "setting": "IN", "isocenter_distance_mm": 250.0, "wet_mm": 57.0, "id": "RS57"}
    assert b.layers[1].snout_position_mm == si.SNOUT_MM + 20.0


def _carbon(b) -> None:  # type: ignore[no-untyped-def]
    b.RadiationType = "ION"


def _passive(b) -> None:  # type: ignore[no-untyped-def]
    b.ScanMode = "UNIFORM"


def _arc(b) -> None:  # type: ignore[no-untyped-def]
    b.IonControlPointSequence[4].GantryAngle = 100.0


def _bad_sum(b) -> None:  # type: ignore[no-untyped-def]
    cp = b.IonControlPointSequence[2]
    cp.CumulativeMetersetWeight = float(cp.CumulativeMetersetWeight) + 5


def _bad_count(b) -> None:  # type: ignore[no-untyped-def]
    cp = b.IonControlPointSequence[0]
    cp.ScanSpotPositionMap = list(cp.ScanSpotPositionMap)[:-2]


def _compensator(b) -> None:  # type: ignore[no-untyped-def]
    b.NumberOfCompensators = 1


@pytest.mark.parametrize(
    ("edit", "message"),
    [(_carbon, "只支援質子"), (_passive, "只支援 PBS"), (_arc, "弧"), (_bad_sum, "不等於累積權重差"),
     (_bad_count, "spot 位置有"), (_compensator, "補償器")],
)  # fmt: skip
def test_unsupported_ion_plans_are_refused(case, tmp_path: Path, edit, message: str) -> None:  # type: ignore[no-untyped-def]
    d, problems = read_ion_plan(_edited(case, tmp_path, edit))
    assert d is None and any(message in p for p in problems), problems
    out = check_plan(_edited(case, tmp_path, edit))
    assert out["summary"]["fail"] >= 1 and out["checks"][0]["check"] == "readable", "讀不進來也列成檢查的 fail"


# ── 計畫檢查 ──────────────────────────────────────────────────────────────────


def test_plan_check_on_the_synthetic_plan(case) -> None:  # type: ignore[no-untyped-def]
    out = check_plan(_plan(case))
    assert out["summary"]["fail"] == 0 and out["machine"]["machine_id"] == "demo-pbs" and not out["machine_matched"]
    by = {(c["check"], c["beam"]): c for c in out["checks"]}
    assert by[("machine", "")]["status"] == "warn", "機器名稱沒有對應的設定檔"
    assert by[("machine_demo", "")]["status"] == "info"
    assert by[("energy_range", "G090")]["status"] == "ok" and by[("meterset_sum", "G090")]["status"] == "ok"
    assert [b["layers"] for b in out["beams"]] == [8, 8] and out["beams"][0]["time_s"] > 8.0


def test_plan_check_finds_what_the_machine_cannot_deliver(case) -> None:  # type: ignore[no-untyped-def]
    d, _ = read_ion_plan(_plan(case))
    assert d is not None
    m = pm.demo_machine()
    m.energy_min_mev, m.min_spot_mu, m.scan_half_mm = 110.0, 0.1, (30.0, 30.0)
    m.range_shifters = []
    d.beams[0].range_shifters = [{"number": 1, "id": "RS99", "type": "BINARY"}]
    rows = {(r["check"], r["beam"]): r for r in run_checks(d, m, False)}
    assert rows[("energy_range", "G090")]["status"] == "fail", "105 MeV 在 110 以下"
    assert rows[("min_spot_mu", "G090")]["status"] == "fail" and rows[("min_spot_mu", "G090")]["values"]["count"] > 0
    assert rows[("scan_field", "G090")]["status"] == "fail", "半徑 35 mm 的 spot 超出 ±30 mm"
    assert rows[("range_shifter", "G090")]["status"] == "fail"
    assert rows[("range_shifter_unused", "G090")]["status"] == "warn"
    m2 = pm.demo_machine()
    m2.energy_table_mev = [105.0, 110.0, 115.0]
    rows2 = {(r["check"], r["beam"]): r for r in run_checks(d, m2, True)}
    assert rows2[("energy_table", "G090")]["status"] == "fail" and rows2[("machine", "")]["status"] == "ok"


def test_plan_check_variants_and_wet(case, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    out = check_plan(_variant(case, tmp_path, paintings=2, range_shifter=True, snout_moves=True))
    status = {(c["check"], c["beam"]): c["status"] for c in out["checks"]}
    assert status[("paintings", "")] == "warn" and status[("snout", "G090")] == "warn"
    assert status[("range_shifter", "G090")] == "ok", "RS57 的 WET 跟示範機器一樣"
    d, _ = read_ion_plan(_variant(case, tmp_path, range_shifter=True))
    assert d is not None
    m = pm.demo_machine()
    m.range_shifters = [pm.RangeShifter("RS57", 40.0)]
    rows = {(r["check"], r["beam"]): r for r in run_checks(d, m, False)}
    assert rows[("range_shifter_wet", "G090")]["status"] == "fail"


def test_delivery_time_counts_layers_spots_and_paintings(case, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    m = pm.demo_machine()
    d1, _ = read_ion_plan(_plan(case))
    d2, _ = read_ion_plan(_variant(case, tmp_path, paintings=2))
    t1, t2 = delivery_time_s(d1.beams[0], m), delivery_time_s(d2.beams[0], m)  # type: ignore[union-attr]
    spots = d1.beams[0].spot_count  # type: ignore[union-attr]
    expected = 8 * m.layer_switch_s + spots * m.spot_switch_ms / 1000 + si.BEAM_MU / m.mu_per_s
    assert t1 == pytest.approx(expected) and t2 - t1 == pytest.approx(spots * m.spot_switch_ms / 1000)


# ── 顯示與 API ────────────────────────────────────────────────────────────────


def test_photon_dose_calculation_says_ion_plans_are_not_connected_yet(case) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.from_rtplan import read_delivery

    d, problems = read_delivery(_plan(case))
    assert d is None and problems and "RT Ion Plan" in problems[0]


def test_plan_panel_reading(case) -> None:  # type: ignore[no-untyped-def]
    info = read_plan_beams(_plan(case))
    assert info["technique"] == "proton_pbs" and [b["name"] for b in info["beams"]] == ["G090", "G270"]
    b = info["beams"][0]
    assert b["energy_unit"] == "MeV" and b["meterset"] == si.BEAM_MU and b["gantry_start_deg"] == 90.0
    assert b["ion"]["layers"] == 8 and b["ion"]["spots"] == 8 * len(si.spot_grid())
    assert b["ion"]["energy_range_mev"] == [105.0, 140.0] and b["isocenter_mm"] == [0.0, 0.0, 0.0]
    cps = read_beam_control_points(_plan(case), 1)
    assert cps["sad_mm"] == 1900.0 and len(cps["control_points"]) == 16
    first, second = cps["control_points"][:2]
    assert first["energy_mev"] == 105.0 and len(first["spots"]["xy"]) == len(si.spot_grid())
    assert second["spots"] is None and second["mu"] == pytest.approx(si.BEAM_MU * si.layer_shares()[0])


def test_api_ion_check(case, tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["ion_plan_series_instance_uid"]]}
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        plans = s._get(f"/api/v1/studies/{s.study_id}/plans")["plans"]
        ion = next(p for p in plans if p["technique"] == "proton_pbs")
        out = s._get(f"/api/v1/studies/{s.study_id}/plans/{ion['plan_id']}/ion-check")
        assert out["summary"]["fail"] == 0 and any(c["check"] == "delivery_time" for c in out["checks"])
        bev = s._get(f"/api/v1/studies/{s.study_id}/plans/{ion['plan_id']}/beams/1")
        assert bev["control_points"][0]["spots"]["weights"]
        with pytest.raises(RuntimeError, match="NO_MACHINE"):
            s._get(f"/api/v1/studies/{s.study_id}/plans/{ion['plan_id']}/ion-check", machine_id="nope")
        s._headers["Accept-Language"] = "en"
        en = s._get(f"/api/v1/studies/{s.study_id}/plans/{ion['plan_id']}/ion-check")
        assert any("Estimated delivery time" in c["detail"] for c in en["checks"])
