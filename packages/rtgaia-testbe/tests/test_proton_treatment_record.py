"""質子 PBS 的照射記錄（RT Ion Beams Treatment Record）：合成記錄 → 讀取（對回計畫的 spot、換順序、漏照、中斷、
沒寫位置）
→ 逐 spot 分析的數字 → 拒絕的情況 → 目錄（掛在計畫底下、DB 的派生列）。"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pydicom
import pytest
from rtgaia_dosecalc.proton.ion_plan import IonDelivery, read_ion_plan
from rtgaia_dosecalc.proton.record_analysis import analyze
from rtgaia_dosecalc.proton.treatment_record import read_treatment_records, record_header
from rtgaia_testbe.fixtures import synth_plan
from rtgaia_testbe.fixtures.synth_ion_record import RecordPerturbation, write

SPOTS_PER_BEAM = 8 * 149


@pytest.fixture(scope="module")
def case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("ionrec") / "case", ion=True)


@pytest.fixture(scope="module")
def plan_path(case) -> Path:  # type: ignore[no-untyped-def]
    return next(Path(case.root).rglob("RP.synthPBS.dcm"))


@pytest.fixture(scope="module")
def plan(plan_path: Path) -> IonDelivery:
    p, problems = read_ion_plan(plan_path)
    assert p is not None, problems
    return p


_n = iter(range(1, 10_000))


def _record(case, plan_path: Path, perturb: RecordPerturbation | None = None):  # type: ignore[no-untyped-def]
    k = next(_n)
    path, expected = write(case, plan_path, f"1.2.826.0.1.3680043.10.999.{k}", perturb, name=f"RR.{k}.dcm")
    return path, expected


def _read(paths, plan_path: Path):  # type: ignore[no-untyped-def]
    rec, problems = read_treatment_records(paths, plan_path)
    assert rec is not None, problems
    return rec


def test_nominal_record_reproduces_the_plan(case, plan_path: Path, plan: IonDelivery) -> None:  # type: ignore[no-untyped-def]
    """照計畫照：每個 spot 都對到、位置與 meterset 完全一樣，實際照的計畫跟計畫一樣（分次數照計畫），
    可以 to/from wire。"""
    path, exp = _record(case, plan_path)
    header = record_header(path)
    assert header["ion"] and header["referenced_plan_sop_uids"] == [plan.plan_sop_uid]
    assert [b["termination_status"] for b in header["beams"]] == ["NORMAL", "NORMAL"]
    rec = _read(path, plan_path)
    assert rec.fraction == 1 and not rec.notes and [b.number for b in rec.beams] == [1, 2]
    assert all(link.mapping == "order" for b in rec.beams for link in b.links)
    d = IonDelivery.from_wire(rec.delivered.to_wire())
    assert d.fractions == plan.fractions and d.conventions["source"] == "record"
    for pb, db in zip(plan.beams, d.beams, strict=True):
        assert db.gantry_deg == pb.gantry_deg and db.isocenter_lps == pb.isocenter_lps
        assert db.total_meterset == pytest.approx(pb.total_meterset, rel=1e-6)
        for pl, dl in zip(pb.layers, db.layers, strict=True):
            assert dl.nominal_mev == pl.nominal_mev
            np.testing.assert_allclose(dl.meterset, pl.meterset, rtol=1e-6)
            np.testing.assert_allclose(dl.positions_mm, pl.positions_mm, atol=1e-4)
    a = analyze(plan, rec)
    o = a["overall"]
    assert o["spots_planned"] == 2 * SPOTS_PER_BEAM == o["spots_matched"] and o["spots_missing"] == 0
    assert o["flagged"] == 0 and o["verdict"] == "pass" and o["within_both_pct"] == 100.0
    assert o["position"]["dr"]["max_abs"] < 1e-4 and o["meterset"]["max_abs"] < 1e-3
    assert a["beams"][0]["delivered_vs_specified_pct"] == pytest.approx(0.0, abs=1e-6)
    assert a["beams"][0]["layers"][0]["cp"] == 0 and a["beams"][0]["layers"][1]["cp"] == 2
    assert sum(a["histograms"]["dr_mm"]["counts"]) == 2 * SPOTS_PER_BEAM


def test_noise_and_systematic_errors_show_in_the_statistics(case, plan_path: Path, plan: IonDelivery) -> None:  # type: ignore[no-untyped-def]
    """高斯雜訊：dx 的標準差 ≈ σ、dr 平均 ≈ σ√(π/2)；系統偏移：平均 dx ＝ 偏移、全部超過 1 mm；
    meterset 倍率：平均差 ＝ 倍率。"""
    rec = _read(_record(case, plan_path, RecordPerturbation(position_sigma_mm=0.4, meterset_sigma_pct=3.0))[0],
                plan_path)  # fmt: skip
    o = analyze(plan, rec)["overall"]
    assert o["position"]["dx"]["sd"] == pytest.approx(0.4, rel=0.08)
    assert o["position"]["dr"]["mean"] == pytest.approx(0.4 * np.sqrt(np.pi / 2), rel=0.08)
    assert o["meterset"]["sd"] == pytest.approx(3.0, rel=0.1) and o["within_meterset_pct"] > 99.5
    p_out = np.exp(-1.0 / (2 * 0.4**2))  # dr > 1 mm 的機率（Rayleigh）
    assert o["within_position_pct"] == pytest.approx(100 * (1 - p_out), abs=1.0)
    strict = analyze(plan, rec, position_mm=0.5, meterset_pct=2.0)
    assert strict["overall"]["flagged"] > o["flagged"]
    assert strict["criteria"] == {"position_mm": 0.5, "meterset_pct": 2.0}
    rec = _read(_record(case, plan_path, RecordPerturbation(shift_mm=(1.5, -0.5), meterset_scale=1.05))[0], plan_path)
    a = analyze(plan, rec)
    o = a["overall"]
    assert o["position"]["dx"]["mean"] == pytest.approx(1.5, abs=1e-4)
    assert o["position"]["dy"]["mean"] == pytest.approx(-0.5, abs=1e-4)
    assert o["within_position_pct"] == 0.0 and o["meterset"]["mean"] == pytest.approx(5.0, abs=1e-3)
    assert o["within_meterset_pct"] == 100.0 and o["verdict"] == "review"
    assert o["flagged"] == 2 * SPOTS_PER_BEAM and len(a["flagged"]) == 500 and a["flagged_truncated"]
    assert a["flagged"][0]["reasons"] == ["position"] and a["histograms"]["dr_mm"]["counts"][15] > 0


def test_dropped_layer_and_partial_termination(case, plan_path: Path, plan: IonDelivery) -> None:  # type: ignore[no-untyped-def]
    """漏一整層：那一層 `missing`、149 個 spot −100 %；照到 60 % 停（MACHINE）：之後的層漏照、那一層 `partial`、
    註明結束狀態；只寫照到的 spot 時用最近的位置對回，寫零時照順序對回，兩種結果一樣。"""
    rec = _read(_record(case, plan_path, RecordPerturbation(drop_layer=(1, 3)))[0], plan_path)
    a = analyze(plan, rec)
    b1 = a["beams"][0]
    assert b1["layers"][3]["status"] == "missing" and b1["layers"][3]["spots_missing"] == 149
    assert b1["layers_delivered"] == 7 and a["overall"]["spots_missing"] == 149
    assert all(f["reasons"] == ["missing"] and f["layer"] == 3 and f["cp"] == 6 for f in a["flagged"])
    assert b1["delivered_vs_planned_pct"] < -5
    results = []
    for mode in ("omit", "zeros"):
        path, exp = _record(case, plan_path, RecordPerturbation(terminate_at=(2, 0.6, "MACHINE"), truncated_spots=mode))
        rec = _read(path, plan_path)
        assert any("MACHINE" in n for n in rec.notes)
        b2 = rec.beams[1]
        assert b2.termination_status == "MACHINE" and b2.delivered_meterset == pytest.approx(0.6 * BEAM_TOTAL(plan, 2))
        assert b2.links[-1].mapping == ("nearest" if mode == "omit" else "order")
        a = analyze(plan, rec)
        b = a["beams"][1]
        assert b["delivered_vs_specified_pct"] == pytest.approx(-40.0, abs=1e-6)
        assert [r["status"] for r in b["layers"]].count("partial") == 1 and b["layers"][-1]["status"] == "missing"
        assert not a["overall"]["terminated_normally"]
        results.append((a["overall"]["spots_missing"], a["overall"]["flagged"], round(b["spot_sum"], 6)))
    assert results[0] == results[1]


def BEAM_TOTAL(plan: IonDelivery, number: int) -> float:  # noqa: N802
    return next(b for b in plan.beams if b.number == number).total_meterset


def test_reordered_spots_map_through_prescribed_indices(case, plan_path: Path, plan: IonDelivery) -> None:  # type: ignore[no-untyped-def]
    """換順序（ScanSpotReordered YES）：照 ScanSpotPrescribedIndices（1 起算）對回，位置差是 0；沒有索引 → 拒絕。"""
    path, _ = _record(case, plan_path, RecordPerturbation(reorder=True))
    rec = _read(path, plan_path)
    assert all(link.mapping == "indices" and link.reordered for b in rec.beams for link in b.links)
    o = analyze(plan, rec)["overall"]
    assert o["flagged"] == 0 and o["position"]["dr"]["max_abs"] < 1e-4
    ds = pydicom.dcmread(str(path))
    del ds.TreatmentSessionIonBeamSequence[0].IonControlPointDeliverySequence[0].ScanSpotPrescribedIndices
    bad = path.with_name("RR.noindices.dcm")
    ds.save_as(str(bad))
    rec, problems = read_treatment_records(bad, plan_path)
    assert rec is None and any("ScanSpotPrescribedIndices" in p for p in problems)


def test_prescribed_indices_are_one_based(case, plan_path: Path, plan: IonDelivery) -> None:  # type: ignore[no-untyped-def]
    """PS3.3 C.8.8.26（Ion Control Point Delivery Sequence）：ScanSpotPrescribedIndices 從 1 起算（1 ＝ 計畫
    ScanSpotMetersetWeights 的第一個 spot）。手寫的記錄（不經合成器）：倒序照、第一個 spot 中途暫停分成兩筆
    （C.8.8.26.2 的 Use Case 2，同一個索引出現兩次）、索引 n…1 → 對回計畫的 spot n−1…0，逐 spot 完全吻合；
    當成 0 起算就會錯一格（最後一個索引超出範圍、其餘位置差一個 spot）。索引 0 → 拒絕。"""
    path, _ = _record(case, plan_path)
    ds = pydicom.dcmread(str(path))
    cp = ds.TreatmentSessionIonBeamSequence[0].IonControlPointDeliverySequence[0]
    xy = np.asarray([float(v) for v in cp.ScanSpotPositionMap]).reshape(-1, 2)
    mu = np.asarray([float(v) for v in cp.ScanSpotMetersetsDelivered])
    n = len(mu)
    rows = []  # (位置, meterset, 1 起算的計畫索引)
    for s in reversed(range(n)):
        if s == 0:
            rows += [(xy[0], mu[0] / 2, 1), (xy[0], mu[0] / 2, 1)]  # 暫停：同一個 spot 分兩筆
        else:
            rows.append((xy[s], mu[s], s + 1))
    cp.NumberOfScanSpotPositions = len(rows)
    cp.ScanSpotPositionMap = [float(v) for r in rows for v in r[0]]
    cp.ScanSpotMetersetsDelivered = [float(r[1]) for r in rows]
    cp.ScanSpotReordered = "YES"
    cp.ScanSpotPrescribedIndices = [r[2] for r in rows]
    for tag in ("ScanSpotSizesDelivered", "ScanSpotTimeOffset"):
        if tag in cp:
            delattr(cp, tag)
    ds.save_as(str(path))
    rec = _read(path, plan_path)
    link = rec.beams[0].links[0]
    assert link.mapping == "indices" and link.reordered
    assert link.plan_spots == [*range(n - 1, 0, -1), 0, 0]
    o = analyze(plan, rec)["overall"]
    assert o["flagged"] == 0 and o["position"]["dr"]["max_abs"] < 1e-4 and abs(o["meterset"]["mean"]) < 1e-6
    cp.ScanSpotPrescribedIndices = [r[2] - 1 for r in rows]  # 0 起算（錯的）
    ds.save_as(str(path))
    rec, problems = read_treatment_records(path, plan_path)
    assert rec is None and any("超出" in p for p in problems)


def test_missing_fields_fall_back_and_are_noted(case, plan_path: Path, plan: IonDelivery) -> None:  # type: ignore[no-untyped-def]
    """沒寫位置：用計畫的位置、只比 meterset、註明；沒寫控制點索引：照能量依序對；沒寫單位：當成計畫的單位並註明。"""
    path, _ = _record(case, plan_path, RecordPerturbation(write_positions=False, meterset_scale=1.02))
    rec = _read(path, plan_path)
    assert not rec.beams[0].positions_recorded and any("位置" in n for n in rec.notes)
    a = analyze(plan, rec)
    assert a["overall"]["position"]["dr"]["n"] == 0 and a["overall"]["within_position_pct"] is None
    assert a["overall"]["meterset"]["mean"] == pytest.approx(2.0, abs=1e-3) and a["overall"]["flagged"] == 0
    path, _ = _record(case, plan_path)
    ds = pydicom.dcmread(str(path))
    for item in ds.TreatmentSessionIonBeamSequence:
        del item.PrimaryDosimeterUnit
        for cp in item.IonControlPointDeliverySequence:
            del cp.ReferencedControlPointIndex
    del ds.PrimaryDosimeterUnit
    ds.save_as(str(path))
    rec = _read(path, plan_path)
    assert any("單位" in n for n in rec.notes) and rec.beams[0].unit == "MU"
    assert [link.plan_layer for link in rec.beams[0].links] == list(range(8))
    assert analyze(plan, rec)["overall"]["flagged"] == 0


def test_refusals(case, plan_path: Path, plan: IonDelivery) -> None:  # type: ignore[no-untyped-def]
    """拒絕：單位不是 MU／NP、參照別的計畫、沒有逐 spot 的 meterset、索引超出範圍、計畫檔當記錄、不同分次合併。"""
    path, _ = _record(case, plan_path, RecordPerturbation(unit="MINUTE"))
    rec, problems = read_treatment_records(path, plan_path)
    assert rec is None and any("單位 MINUTE" in p and "換算不了" in p for p in problems)
    path, _ = _record(case, plan_path)
    ds = pydicom.dcmread(str(path))
    ds.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID = "1.2.3.4"
    ds.save_as(str(path))
    assert any("不是這份計畫" in p for p in read_treatment_records(path, plan_path)[1])
    path, _ = _record(case, plan_path)
    ds = pydicom.dcmread(str(path))
    for item in ds.TreatmentSessionIonBeamSequence:
        for cp in item.IonControlPointDeliverySequence:
            del cp.ScanSpotMetersetsDelivered
    ds.save_as(str(path))
    assert any("ScanSpotMetersetsDelivered" in p for p in read_treatment_records(path, plan_path)[1])
    path, _ = _record(case, plan_path, RecordPerturbation(reorder=True))
    ds = pydicom.dcmread(str(path))
    cp = ds.TreatmentSessionIonBeamSequence[0].IonControlPointDeliverySequence[0]
    cp.ScanSpotPrescribedIndices = [999] * len(cp.ScanSpotMetersetsDelivered)
    ds.save_as(str(path))
    assert any("超出" in p for p in read_treatment_records(path, plan_path)[1])
    not_record = f"{plan.plan_sop_uid}：不是 RT Ion Beams Treatment Record"
    assert read_treatment_records(plan_path, plan_path)[1] == [not_record]
    a, _ = _record(case, plan_path, RecordPerturbation(fraction=1, beams=(1,)))
    b, _ = _record(case, plan_path, RecordPerturbation(fraction=2, beams=(2,)))
    assert any("不同的分次" in p for p in read_treatment_records([a, b], plan_path)[1])


def _model_with_ppmu(lo_mev: float = 0.0):  # type: ignore[no-untyped-def]
    """內建示範模型，每 MU 質子數改成跟能量有關（70 MeV 0.8e8 → 220 MeV 1.4e8）；`lo_mev`：只留這個能量以上的層。"""
    import json

    from rtgaia_dosecalc.proton import beam_model as pbm

    entry, _ = pbm.model_for()
    assert entry is not None
    m = pbm.ProtonBeamModel.from_json(json.dumps(entry["params"]))
    m.layers = [lay for lay in m.layers if lay.nominal_mev >= lo_mev]
    for lay in m.layers:
        lay.protons_per_mu = 0.8e8 + 0.6e8 * (lay.nominal_mev - 70.0) / 150.0
    return m


def test_np_record_of_a_mu_plan_converts_per_energy_layer(case, plan_path: Path, plan: IonDelivery) -> None:  # type: ignore[no-untyped-def]
    """記錄是 NP（質子數）、計畫是 MU：每一層照射束模型在那個能量的每 MU 質子數換回 MU —— 跟計畫的 spot 一模一樣、
    換算寫在 `conversion` 與註明；射束模型範圍外的層用機器設定檔的常數（`mixed`）；不給模型 ＝ 內建模型。"""
    model = _model_with_ppmu()

    def per(e: float) -> float:
        return model.interpolate(e).protons_per_mu

    path, exp = _record(case, plan_path, RecordPerturbation(unit="NP", protons_per_mu=per))
    assert exp["beams"][1]["delivered_recorded"] > 1e10, "記錄裡真的是質子數"
    rec, problems = read_treatment_records(path, plan_path, model=model)
    assert rec is not None, problems
    b = rec.beams[0]
    assert (b.unit, b.recorded_unit) == ("MU", "NP")
    planned = [m for lay in plan.beams[0].layers for m in lay.meterset]
    got = [m for lay in b.layers for m in lay.meterset]
    assert np.allclose(got, planned, rtol=1e-6)
    assert b.delivered_meterset == pytest.approx(plan.beams[0].total_meterset, rel=1e-6)
    c = b.conversion
    assert c is not None and (c["from"], c["to"], c["source"]) == ("NP", "MU", "beam_model")
    assert c["protons_per_mu"][0] == pytest.approx(per(105.0)) and c["protons_per_mu"][1] == pytest.approx(per(140.0))
    assert len(c["layers"]) == 8 and any("換成計畫的 MU" in n for n in rec.notes)
    assert analyze(plan, rec)["overall"]["flagged"] == 0
    # 射束模型只有 120 MeV 以上：105–115 MeV 的層用機器設定檔（1e8）—— 換出來的量就跟計畫不同，分析會抓到
    rec2, _ = read_treatment_records(path, plan_path, model=_model_with_ppmu(120.0))
    assert rec2 is not None and rec2.beams[0].conversion["source"] == "mixed"  # type: ignore[index]
    low = rec2.beams[0].layers[0]
    assert low.meterset[0] == pytest.approx(plan.beams[0].layers[0].meterset[0] * per(105.0) / 1e8, rel=1e-6)
    # 不給模型：內建的示範模型（每 MU 1e8，跟合成記錄換算用的不同 → 量差幾 %）
    rec3, _ = read_treatment_records(path, plan_path)
    assert rec3 is not None and rec3.beams[0].conversion["model_id"] == "demo-pbs-synthetic"  # type: ignore[index]


def test_mu_record_of_an_np_plan_converts_to_protons(case, plan_path: Path) -> None:  # type: ignore[no-untyped-def]
    """反方向：計畫是 NP、記錄是 MU → 換成質子數，跟計畫的 spot 一樣。"""
    from rtgaia_testbe.fixtures import synth_ion_plan as si

    for_uid = str(pydicom.dcmread(str(plan_path), stop_before_pixels=True).FrameOfReferenceUID)
    np_path, info = si.write(case, for_uid, "1.2.826.0.1.3680043.10.999.77001", si.IonVariant(unit="NP"),
                             name="RP.np.dcm")  # fmt: skip
    assert info["unit"] == "NP"
    np_plan, _ = read_ion_plan(np_path)
    assert np_plan is not None and np_plan.beams[0].unit == "NP"
    model = _model_with_ppmu()
    path, _ = _record(case, np_path, RecordPerturbation(unit="MU", protons_per_mu=lambda e: model.interpolate(e)
                                                        .protons_per_mu))  # fmt: skip
    ds = pydicom.dcmread(str(path), stop_before_pixels=True)
    assert ds.TreatmentSessionIonBeamSequence[0].PrimaryDosimeterUnit == "MU"
    assert ds.TreatmentSessionIonBeamSequence[0].DeliveredPrimaryMeterset < 1e6, "記錄裡真的是 MU"
    rec, problems = read_treatment_records(path, np_path, model=model)
    assert rec is not None, problems
    b = rec.beams[0]
    assert (b.unit, b.recorded_unit) == ("NP", "MU") and b.conversion["to"] == "NP"  # type: ignore[index]
    planned = [m for lay in np_plan.beams[0].layers for m in lay.meterset]
    assert np.allclose([m for lay in b.layers for m in lay.meterset], planned, rtol=1e-6)
    assert rec.delivered.beams[0].unit == "NP"
    assert analyze(np_plan, rec)["overall"]["flagged"] == 0


def test_records_of_one_fraction_combine(case, plan_path: Path, plan: IonDelivery) -> None:  # type: ignore[no-untyped-def]
    """一份記錄一個射束：只統計記錄裡的射束（另一個列在 `beams_not_recorded`、不算漏照）；同一分次的兩份一起讀 ＝ 完整的
    一次照射；同一個射束出現兩次 → meterset 加起來（+100 %）。"""
    a, _ = _record(case, plan_path, RecordPerturbation(beams=(1,)))
    b, _ = _record(case, plan_path, RecordPerturbation(beams=(2,)))
    one = analyze(plan, _read(a, plan_path))
    assert one["beams_not_recorded"] == [{"number": 2, "name": "G270"}] and one["overall"]["spots_missing"] == 0
    rec = _read([a, b], plan_path)
    assert [x.number for x in rec.delivered.beams] == [1, 2] and len(rec.record_sop_uids) == 2
    both = analyze(plan, rec)
    assert both["overall"]["flagged"] == 0 and both["overall"]["spots_matched"] == 2 * SPOTS_PER_BEAM
    a2, _ = _record(case, plan_path, RecordPerturbation(beams=(1,)))
    twice = analyze(plan, _read([a, a2], plan_path))
    assert twice["overall"]["meterset"]["mean"] == pytest.approx(100.0, abs=1e-3)
    assert twice["beams"][0]["delivered_vs_planned_pct"] == pytest.approx(100.0, abs=1e-6)


def test_catalog_hangs_records_under_their_plan(case, plan_path: Path, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    """目錄：記錄是 RT 物件（`record`），掛在它參照的計畫底下；計畫不在庫 → study 的「未關聯」；開病例時跟著計畫來；
    DB 的派生列：kind `rtrecord`、參照 `record->plan`。"""
    import shutil

    from rtgaia_core.library import LibraryIndex
    from rtgaia_core.library.catalog import Catalog
    from rtgaia_core.loaders.case import plan_records
    from rtgaia_server.db.store import _refs_of, _series_row

    root = tmp_path / "lib"
    shutil.copytree(case.root, root / "case", ignore=shutil.ignore_patterns("RR*"))
    _record_into = write(_case_at(case, root / "case"), plan_path, "1.2.826.0.1.3680043.10.999.5000", None,
                         name="RR.cat.dcm")  # fmt: skip
    index = LibraryIndex.scan(root, use_cache=False)
    rec_series = index.by_modality("RTRECORD")
    assert len(rec_series) == 1 and rec_series[0].refs["beam_numbers"] == [1, 2]
    plan_uid = case.expected["ion_plan_series_instance_uid"]
    assert rec_series[0].links["plan_uid"] == plan_uid
    cat = Catalog(index)
    rows = cat.rt(case.expected["ct_series_instance_uid"])
    plan_row = next(r for r in rows if r["series_instance_uid"] == plan_uid)
    assert [r["kind"] for r in plan_row["records"]] == ["record"] and not plan_row["records"][0]["plan_missing"]
    recs = plan_records(index, plan_uid)
    assert recs[0]["record_id"] == "1.2.826.0.1.3680043.10.999.5000" and recs[0]["fractions"] == [1]
    assert _series_row(rec_series[0])["kind"] == "rtrecord"
    assert [(r["kind"], r["resolved"]) for r in _refs_of(rec_series[0], index, cat)] == [("record->plan", True)]
    hits = cat.search(cat.match(modality="RTRECORD"))
    assert hits[0]["kind"] == "record" and hits[0]["path"]["plan_series_uid"] == plan_uid
    # 計畫不在庫
    for p in (root / "case").rglob("RP.synthPBS.dcm"):
        p.unlink()
    index = LibraryIndex.scan(root, use_cache=False)
    cat = Catalog(index)
    study = case.study_uid
    assert index.by_modality("RTRECORD")[0].series_instance_uid in cat.unlinked_by_study[study]
    assert cat.rt_row(index.by_modality("RTRECORD")[0])["plan_missing"]


def _case_at(case, root: Path):  # type: ignore[no-untyped-def]
    from dataclasses import replace

    return replace(case, root=root)


def test_dimse_accepts_ion_treatment_records() -> None:
    from rtgaia_core.dimse import ACCEPTED_SOP_CLASSES

    assert ACCEPTED_SOP_CLASSES["1.2.840.10008.5.1.4.1.1.481.9"] == "RT Ion Beams Treatment Record Storage"
