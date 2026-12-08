"""近接治療：TG-43 公式與內插、共識資料（本機才有）的 QA 劑量率表、衰變、停留點加總、GPU／CPU 一致、DICOM 讀取器
（合成計畫與各種寫法、不支援的情況）、引擎、API 來回（送算 → 載入 → 跟 TPS 比對 → 存成 RTDOSE）。"""

from __future__ import annotations

import io
import json
import math
import os
import time
from pathlib import Path

import numpy as np
import pydicom
import pytest
from rtgaia_dosecalc.brachy import engine, isotopes, sources, tg43
from rtgaia_dosecalc.brachy.brachy_plan import NOT_BRACHY_PLAN, BrachyDelivery, read_brachy_plan
from rtgaia_dosecalc.brachy.sources import TG43Source, validate
from rtgaia_geom import Grid
from rtgaia_testbe import Session
from rtgaia_testbe.fixtures import synth_brachy_plan as sbp
from rtgaia_testbe.fixtures import synth_plan
from rtgaia_testbe.fixtures.synth4d import Case, uid

LOCAL = Path(os.environ.get("RTGAIA_BRACHY_VALIDATION")
             or Path(__file__).resolve().parents[3] / ".rtgaia" / "validation-data" / "brachy")
"""共識資料（AAPM／ESTRO 的 TG-43 表，BRAPHYQS 整理）：授權不明、不進 repo；本機有才跑。"""


def demo() -> TG43Source:
    return sources.library()["rtgaia-demo-hdr-ir192"]


def _grid(n: int = 41, sp: float = 2.0, center: tuple[float, float, float] = (0.0, 0.0, 0.0)) -> Grid:
    o = tuple(c - sp * (n - 1) / 2 for c in center)
    return Grid(size=(n, n, n), spacing=(sp, sp, sp), origin=o, direction=(1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0),  # type: ignore[arg-type]
                frame_of_reference_uid="1.2.3")  # fmt: skip


# ── TG-43 公式 ──────────────────────────────────────────────────────────────


def test_geometry_function_limits() -> None:
    L = 0.35
    # 軸上（θ ＝ 0）：1／(r² − L²／4)；橫軸：β／(L r)；L → 0：1／r²
    for r in (0.5, 1.0, 3.0):
        assert tg43.geometry(r, 0.0, L) == pytest.approx(1.0 / (r * r - L * L / 4), rel=1e-6)
        assert tg43.geometry(r, 90.0, L) == pytest.approx(2 * math.atan(L / (2 * r)) / (L * r), rel=1e-9)
        assert tg43.geometry(r, 37.0, 0.0) == pytest.approx(1 / r**2)
    # 遠處線射源 → 點射源
    assert tg43.geometry(20.0, 30.0, L) * 400 == pytest.approx(1.0, abs=2e-4)


def test_dose_rate_at_reference_point_is_lambda_and_far_field_matches_point_source() -> None:
    src = demo()
    assert tg43.dose_rate(src, 1.0, 90.0) == pytest.approx(src.dose_rate_constant, rel=1e-9)
    # 1D 的 φ_an 是立體角加權的平均：球面上 2D 的平均 ＝ 1D（同一個 r）
    r = 3.0
    th = np.linspace(0, 180, 3601)
    avg = 0.5 * np.trapezoid(tg43.dose_rate(src, r, th) * np.sin(np.radians(th)), np.radians(th))
    assert avg == pytest.approx(float(tg43.dose_rate(src, r, 90.0, "1d")), rel=2e-3)
    # 很遠：2D 的橫軸劑量 → Λ·g_L(r)·(1／r²)／G_L(r₀, θ₀)（線射源 ≈ 點射源）
    d10 = float(tg43.dose_rate(src, 10.0, 90.0))
    g0 = float(tg43.geometry(1.0, 90.0, src.active_length_cm))
    assert d10 / src.dose_rate_constant == pytest.approx(float(tg43.g_l(src, 10.0)) / 100 / g0, rel=2e-4)


def test_interpolation_rules() -> None:
    src = demo()
    # g_L：表外近端取端點、遠端對數線性外插
    assert float(tg43.g_l(src, 0.01)) == pytest.approx(float(src.g_l[0]))
    r1, r2 = src.r_g[-2], src.r_g[-1]
    expect = src.g_l[-1] * (src.g_l[-1] / src.g_l[-2]) ** ((r2 + 2 - r2) / (r2 - r1))
    assert float(tg43.g_l(src, r2 + 2)) == pytest.approx(expect, rel=1e-9)
    # F：只有 0–90° 的表照對稱
    half = TG43Source.from_dict({**src.to_dict(), "anisotropy": {
        "r_cm": [1.0, 2.0], "theta_deg": [0.0, 45.0, 90.0], "F": [[0.6, 0.7], [0.9, 0.95], [1.0, 1.0]]}})  # fmt: skip
    assert float(tg43.anisotropy(half, 1.5, 135.0)) == pytest.approx(0.925)
    assert float(tg43.anisotropy(half, 9.0, 0.0)) == pytest.approx(0.7), "表外取最近"
    # 低能種子的表只到 80°：讀進來時補 F(r, 90°) ＝ 1
    seed = TG43Source.from_dict({**src.to_dict(), "anisotropy": {
        "r_cm": [1.0], "theta_deg": [0.0, 80.0], "F": [[0.4], [0.98]]}})  # fmt: skip
    assert list(seed.theta_f) == [0.0, 80.0, 90.0] and float(tg43.anisotropy(seed, 1.0, 85.0)) == pytest.approx(0.99)


def test_source_library_and_validation() -> None:
    lib = sources.library()
    assert lib and all(not validate(s) for s in lib.values())
    d = demo()
    assert d.demo and d.isotope == "Ir-192" and d.origin == "builtin"
    bad = TG43Source.from_dict({**d.to_dict(), "dose_rate_constant": 5.0,
                                "radial_dose": {"r_cm": [1, 2], "g_L": [0.9, 1]}})
    probs = validate(bad)
    assert any("Λ" in p for p in probs) and any("g_L(1 cm)" in p for p in probs)
    # 比對：型號 → 那個射源；不認得的型號 → 同位素的示範資料（說明）；沒有資料的同位素 → 原因
    assert sources.match_source("IR192", "RTG-DEMO-HDR", "")[0].id == d.id
    src, why, fallback = sources.match_source("Ir-192", "mHDR-v2", "Elekta")
    assert fallback == (src.origin == "builtin") and (why is None) == (not fallback)
    assert sources.match_source("Cs-131", "x", "")[0] is None
    assert sources.match_source("Ir-192", "", "", wanted_id="nope")[1] == "沒有射源資料 nope"


def test_local_source_directory_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    d = demo().to_dict()
    (tmp_path / "x.json").write_text(json.dumps({**d, "id": "site-hdr", "demo": False, "match": ["SITE-HDR"]}))
    (tmp_path / "broken.json").write_text("{")
    monkeypatch.setenv("RTGAIA_BRACHY_SOURCES", str(tmp_path))
    lib = sources.library()
    assert lib["site-hdr"].origin == "local" and "rtgaia-demo-hdr-ir192" in lib
    assert sources.match_source("Ir-192", "site-hdr", "")[0].id == "site-hdr"


@pytest.mark.skipif(not (LOCAL / "mhdr-v2.json").exists(), reason="共識資料不在本機（不進 repo）")
def test_consensus_qa_dose_rate_tables_are_reproduced() -> None:
    """AAPM／ESTRO 共識資料的 QA 劑量率表（沿軸 z、離軸 y，cGy h⁻¹ U⁻¹）：HDR／PDR Ir-192 的 2D TG-43 在 r ≥ 0.5 cm
    差 ≤ 0.5 %（離軸 ≥ 0.5 cm、r ≤ 7 cm 時 ≤ 0.35 %，軸上 ≤ 1 %；mHDR-v2 是 0.16 %）；I-125 6711 在 F 的表內
    （r ≤ 5 cm）≤ 0.1 %
    （表外 F 照 TG-43U1 取最近值，QA 表用的是外插 → 遠處近軸差到 10 %，不比）。"""
    checked = 0
    for path in sorted(LOCAL.glob("*.json")):
        doc = json.loads(path.read_text())
        qa = doc.get("qa_dose_rate")
        if not qa:
            continue
        src = TG43Source.from_dict(doc, "local")
        assert not validate(src), path.name
        z = np.asarray(qa["z_cm"], float)
        y = np.asarray(qa["y_cm"], float)
        tab = np.asarray([[np.nan if v is None else v for v in row] for row in qa["dose_rate_per_u"]], float)
        zz, yy = np.meshgrid(z, y, indexing="ij")
        r = np.hypot(zz, yy)
        calc = tg43.dose_rate(src, r, np.degrees(np.arctan2(yy, zz)))
        dev = np.abs(calc / tab - 1)
        ok = np.isfinite(tab) & (r >= 0.5)
        if src.isotope == "I-125":
            sel = ok & (r <= src.r_f[-1])
            assert np.nanmax(dev[sel]) < 1e-3, path.name
        else:
            assert np.nanmax(dev[ok & (yy > 0)]) < 5e-3, path.name
            assert np.nanmax(dev[ok & (yy >= 0.5) & (r <= 7)]) < 3.5e-3, path.name
            assert np.nanmax(dev[ok & (yy == 0)]) < 1e-2, path.name
        assert float(tg43.dose_rate(src, 1.0, 90.0)) == pytest.approx(src.dose_rate_constant, rel=1e-6)
        checked += 1
    assert checked >= 2


# ── 衰變、停留點、GPU／CPU ─────────────────────────────────────────────────


def test_decay() -> None:
    from datetime import datetime, timedelta

    ir = isotopes.ISOTOPES["Ir-192"]
    t0 = datetime(2026, 1, 1)
    assert isotopes.decay_factor(ir.half_life_days, t0, t0 + timedelta(days=ir.half_life_days)) == pytest.approx(0.5)
    assert isotopes.decay_factor(ir.half_life_days, t0, t0 - timedelta(days=ir.half_life_days)) == pytest.approx(2.0)
    tau = ir.half_life_days * 24 / math.log(2)
    assert isotopes.effective_hours(ir.half_life_days, None) == pytest.approx(tau)
    assert isotopes.effective_hours(ir.half_life_days, 0.1) == pytest.approx(0.1, rel=1e-4), "HDR：照射中的衰變可以忽略"
    assert isotopes.effective_hours(59.4, 24 * 59.4) == pytest.approx(0.5 * 59.4 * 24 / math.log(2))
    assert {isotopes.normalize_name(x) for x in ("IR192", "192Ir", "Iridium-192", "ir-192")} == {"Ir-192"}
    e, w = ir.spectrum_mev()
    mean = float(np.dot(e, w))
    assert 0.33 < mean < 0.37 and sum(w) == pytest.approx(1.0)


def _dwells(pos, axes, w) -> tg43.Dwells:  # type: ignore[no-untyped-def]
    return tg43.Dwells(np.asarray(pos, float), np.asarray(axes, float), np.asarray(w, float))


def test_dwell_summation_and_point_values() -> None:
    src = demo()
    g = _grid(31, 2.0)
    a = _dwells([[0, 0, -5]], [[0, 0, 1]], [100.0])
    b = _dwells([[0, 0, 5]], [[0, 0, 1]], [50.0])
    both = _dwells([[0, 0, -5], [0, 0, 5]], [[0, 0, 1], [0, 0, 1]], [100.0, 50.0])
    da, _ = tg43.dose_on_grid(src, g, a, use_gpu=False)
    db, _ = tg43.dose_on_grid(src, g, b, use_gpu=False)
    dab, _ = tg43.dose_on_grid(src, g, both, use_gpu=False)
    np.testing.assert_allclose(dab, da + db, rtol=1e-5)
    # 體素 (i, j, k) ＝ (20, 15, 15) 在 (10, 0, 0) mm：離 a 的 (r, θ)
    p = np.array([10.0, 0.0, 0.0]) - np.array([0.0, 0.0, -5.0])
    r = float(np.linalg.norm(p)) / 10
    th = math.degrees(math.acos(p[2] / 10 / r))
    expect = float(tg43.dose_rate(src, r, th)) * 100.0 / 100.0
    assert float(da[15, 15, 20]) == pytest.approx(expect, rel=2e-3)
    # 1D：方向全 0 的點用 1D（同一個 r 的 φ_an）
    one = _dwells([[0, 0, -5]], [[0, 0, 0]], [100.0])
    d1, _ = tg43.dose_on_grid(src, g, one, use_gpu=False)
    assert float(d1[15, 15, 20]) == pytest.approx(float(tg43.dose_rate(src, r, 0.0, "1d")), rel=2e-3)


def test_gpu_matches_cpu() -> None:
    if tg43._gpu() is None:
        pytest.skip("沒有 CuPy／GPU")
    src = demo()
    g = _grid(37, 2.5, (1.0, -2.0, 3.0))
    rng = np.random.default_rng(3)
    ax = rng.normal(size=(20, 3))
    ax /= np.linalg.norm(ax, axis=1, keepdims=True)
    ax[::5] = 0.0  # 幾個沒有方向的
    dw = _dwells(rng.uniform(-20, 20, size=(20, 3)), ax, rng.uniform(1, 50, size=20))
    dg, dev = tg43.dose_on_grid(src, g, dw, use_gpu=True)
    dc, _ = tg43.dose_on_grid(src, g, dw, use_gpu=False)
    assert dev == "gpu"
    np.testing.assert_allclose(dg, dc, rtol=1e-4)


# ── DICOM 讀取器 ────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def plan_case(tmp_path_factory):  # type: ignore[no-untyped-def]
    return synth_plan.build(tmp_path_factory.mktemp("synth-brachy"), brachy=True)


def _variant(tmp_path: Path, v: sbp.BrachyVariant) -> tuple[BrachyDelivery | None, list[str], dict]:
    case = Case(case_id="brachyvar", title="", modality="CT", pattern="", source=[], root=tmp_path)
    case.patient_id = "SYNBRACHY"
    case.study_uid = uid("study", "brachyvar")
    path, exp = sbp.write(case, uid("for", "brachyvar"), uid("plan", "brachyvar"), v)
    plan, problems = read_brachy_plan(path)
    return plan, problems, exp


def test_reader_on_synthetic_hdr_plan(plan_case) -> None:  # type: ignore[no-untyped-def]
    exp = plan_case.expected["brachy"]
    plan, problems = read_brachy_plan(plan_case.root / "RP" / "RP.synthHDR.dcm")
    assert problems == [] and plan is not None
    assert plan.treatment_type == "HDR" and plan.technique == "INTRACAVITARY" and plan.fractions == 2
    assert plan.plan_datetime == "2026-10-15T09:00:00"
    s = plan.sources[0]
    assert s.isotope == "Ir-192" and s.air_kerma_rate == sbp.RAKR_UGY_H
    assert s.reference_datetime == "2026-10-01T12:00:00"
    for c, e in zip(plan.channels, exp["channels"], strict=True):
        assert len(c.dwells) == e["dwells"]
        assert [d.time_s for d in c.dwells] == pytest.approx(e["times"])
        np.testing.assert_allclose([d.position_mm for d in c.dwells], e["positions"])
        assert all(d.axis == pytest.approx([0.0, 0.0, 1.0]) for d in c.dwells), "尖端在 +z（相對位置大的那端）"
    assert plan.total_time_s == pytest.approx(176.0)
    wire = BrachyDelivery.from_wire(json.loads(json.dumps(plan.to_wire())))
    assert wire == plan
    # 光子計畫不是近接治療
    assert read_brachy_plan(plan_case.root / "RP" / "RP.synth6x.dcm") == (None, [NOT_BRACHY_PLAN])


def test_reader_variants(tmp_path: Path) -> None:
    base, _, _ = _variant(tmp_path / "a", sbp.BrachyVariant())
    rel, _, _ = _variant(tmp_path / "b", sbp.BrachyVariant(weights="relative"))
    assert base is not None and rel is not None
    assert [d.time_s for c in rel.channels for d in c.dwells] == pytest.approx(
        [d.time_s for c in base.channels for d in c.dwells], rel=1e-4), "相對權重 × ChannelTotalTime ＝ 同樣的秒數"
    nopos, _, _ = _variant(tmp_path / "c", sbp.BrachyVariant(relative_positions=False))
    assert nopos is not None and nopos.channels[0].dwells[0].axis == pytest.approx([0.0, 0.0, 1.0])
    assert any("第一個控制點" in c for c in nopos.conventions)
    pdr, _, _ = _variant(tmp_path / "d", sbp.BrachyVariant(treatment_type="PDR"))
    assert pdr is not None and pdr.total_time_s == pytest.approx(3 * base.total_time_s)
    assert any("NumberOfPulses" in c for c in pdr.conventions)
    seeds, _, _ = _variant(tmp_path / "e", sbp.BrachyVariant(seeds=True))
    assert seeds is not None and seeds.permanent and seeds.fractions == 1 and seeds.sources[0].isotope == "I-125"
    assert all(len(c.dwells) == 1 and c.dwells[0].axis is None for c in seeds.channels)
    moving, _, _ = _variant(tmp_path / "f", sbp.BrachyVariant(moving=True))
    assert moving is not None
    tandem = moving.channels[0]
    assert len(tandem.dwells) == 50 and sum(d.time_s for d in tandem.dwells) == pytest.approx(116.0)
    assert any("移動中照射" in c for c in moving.conventions)
    for v, words in (
        (sbp.BrachyVariant(no_3d=True), "沒有 3D 位置"),
        (sbp.BrachyVariant(strength_units="DOSE_RATE_WATER"), "AIR_KERMA_RATE"),
        (sbp.BrachyVariant(treatment_type="MANUAL"), "MANUAL"),
        (sbp.BrachyVariant(no_strength=True), "ReferenceAirKermaRate"),
    ):
        plan, problems, _ = _variant(tmp_path / words[:6], v)
        assert plan is None and any(words in p for p in problems), problems


# ── 引擎 ────────────────────────────────────────────────────────────────────


def test_engine_run_matches_direct_sum_with_decay_and_fractions(plan_case, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.delivery import Delivery
    from rtgaia_dosecalc.package import CalcInput

    plan, _ = read_brachy_plan(plan_case.root / "RP" / "RP.synthHDR.dcm")
    assert plan is not None
    g = _grid(25, 3.0, (0.0, 0.0, 5.0))
    inp = CalcInput(
        engine="brachy", delivery=Delivery([], fractions=plan.fractions), ct_hu=np.zeros((1, 1, 1), np.float32),
        ct_grid=g, dose_grid=g, calibration={}, beam_model={},
        options={"brachy_delivery": plan.to_wire(), "brachy_sources": {"1": demo().to_dict()}},
    )  # fmt: skip
    res = engine.run(inp, tmp_path / "out", lambda *a: None)
    decay = sbp.decay_to_plan_date()
    assert res.info["sources"][0]["decay_factor"] == pytest.approx(decay, rel=1e-4)
    assert res.info["dose_quantity"] == "to water" and any("demo" in n for n in res.info["notes"])
    # 手算：每個停留點 Ḋ／S_K × S_K × t
    sk = sbp.RAKR_UGY_H * decay
    p = np.array([15.0, 0.0, 5.0])  # 體素 (17, 12, 12)
    want = 0.0
    for c in plan.channels:
        for d in c.dwells:
            v = (p - np.asarray(d.position_mm)) / 10
            r = float(np.linalg.norm(v))
            th = math.degrees(math.acos(v[2] / r))
            want += float(tg43.dose_rate(demo(), r, th)) / 100 * sk * d.time_s / 3600
    assert float(res.dose_gy[12, 12, 17]) == pytest.approx(want * 2, rel=3e-3)
    # 治療日期晚 73.83 天 → 劑量減半
    import dataclasses
    from datetime import datetime, timedelta

    when = datetime(2026, 10, 15, 9) + timedelta(days=73.83)
    later = {**inp.options, "treatment_datetime": when.isoformat()}

    res2 = engine.run(dataclasses.replace(inp, options=later), tmp_path / "out2", lambda *a: None)
    assert float(res2.dose_gy[12, 12, 17]) / float(res.dose_gy[12, 12, 17]) == pytest.approx(0.5, rel=2e-3)


# ── API ─────────────────────────────────────────────────────────────────────


@pytest.fixture
def env(tmp_path: Path, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))


def _wait(s: Session, base: str, job_id: str, timeout: float = 240.0) -> dict:
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        if time.time() > deadline:
            raise TimeoutError(row)
        time.sleep(0.2)


def test_api_round_trip(plan_case, env) -> None:  # type: ignore[no-untyped-def]
    e = plan_case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]],
           "plan_uids": [e["plan_series_instance_uid"], e["brachy_plan_series_instance_uid"]],
           "dose_uids": [e["brachy_tps_dose_series_instance_uid"]]}  # fmt: skip
    with Session(library_root=str(plan_case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        engines = {x["name"]: x for x in s._get("/api/v1/dosecalc/engines")["engines"]}
        assert engines["brachy"]["ready"] and engines["brachy"]["brachy_only"]
        lib = s._get("/api/v1/dosecalc/brachy-sources")["sources"]
        assert any(x["id"] == "rtgaia-demo-hdr-ir192" and x["demo"] for x in lib)
        # 計畫面板：近接治療計畫的通道與停留點（primary 座標）
        plans = {p["sop_instance_uid"]: p for p in s._get(f"/api/v1/studies/{s.study_id}/plans")["plans"]}
        bp = plans[e["brachy_plan_sop_instance_uid"]]
        assert bp["technique"] == "brachy" and bp["beams"] == [] and bp["brachy"]["supported"]
        ch = bp["brachy"]["channels"][0]
        assert len(ch["dwells"]) == 11 and ch["dwells"][0]["position_primary_mm"] == pytest.approx([0, 0, 30])
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        plan = e["brachy_plan_sop_instance_uid"]
        with pytest.raises(RuntimeError, match="BAD_BRACHY_MODEL"):
            s._post(base, {"plan_sop_uid": plan, "engine": "brachy", "brachy_model": "x"})
        with pytest.raises(RuntimeError, match="BRACHY_OPTIONS"):
            s._post(base, {"plan_sop_uid": plan, "engine": "brachy", "dose_quantity": "to medium"})
        with pytest.raises(RuntimeError, match="BRACHY_ENGINE_ONLY"):
            s._post(base, {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "brachy"})
        job = s._post(base, {"plan_sop_uid": plan, "engine": "brachy", "grid": "tps"})
        summ = job["summary"]
        assert summ["engine"] == "brachy" and summ["brachy"]["treatment_type"] == "HDR"
        assert summ["brachy"]["dwell_positions"] == 17 and summ["total_mu"] == pytest.approx(176.0)
        assert summ["calc_spacing_mm"] is None and summ["tps_dose_series_id"] and summ["beam_model"]["demo"]
        row = _wait(s, base, job["job_id"])
        assert row["status"] == "done", row
        loaded = s._post(f"{base}/{job['job_id']}/load", {})["results"]
        assert len(loaded) == 1, "TG-43 沒有不確定度圖、沒有逐通道劑量"
        total = loaded[0]
        assert total["dose_type"] == "PHYSICAL" and total["summation_type_for_save"] == "PLAN"
        assert any("decayed" in w for w in total["warnings"])
        # 驗算報告照常（跟「TPS」＝ TG-43 1D 比；全域 γ 的正規化是射源旁邊的最大值，數字本身參考就好）
        r = s._post(f"{base}/{job['job_id']}/report", {})
        assert 0.5 < r["gamma"]["pass_rate"] <= 1.0 and r["overall"], r["gamma"]
        saved = s._post(f"/api/v1/dose/{total['series_id']}/save", {"purpose": "download"})
        deadline = time.time() + 60
        while (j := s._get(f"/api/v1/jobs/{saved['job_id']}"))["status"] not in ("done", "failed"):
            assert time.time() < deadline
            time.sleep(0.1)
        assert j["status"] == "done", j
        ds = pydicom.dcmread(
            io.BytesIO(s._client.get(f"/api/v1/jobs/{saved['job_id']}/download", headers=s._headers).content)
        )
        from rtgaia_core.rtdose_export import conformance_problems

        assert conformance_problems(ds) == []
        assert ds.DoseSummationType == "PLAN" and ds.ReferencedRTPlanSequence[0].ReferencedSOPInstanceUID == plan
        assert "brachy" in ds.DerivationDescription
