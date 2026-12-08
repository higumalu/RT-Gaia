"""驗證機制本身：規格表的完備性、每個判定都接得上、對已知的錯誤一定抓得到（用合成結果，不需要 Geant4／GPU）。"""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest
from rtgaia_dosecalc.physval import cases, checks, run, spec
from rtgaia_dosecalc.physval.model import BUDGET_FIELDS, CATEGORIES, ExitBins, PencilBeam, Phantom, Physics, SimResult


def test_every_process_is_checked_by_some_case() -> None:
    covered = {p for c in cases.CASES for p in c.processes}
    assert set(spec.PROCESS_KEYS) <= covered, f"沒有基準題的過程：{set(spec.PROCESS_KEYS) - covered}"
    assert covered <= spec.PROCESS_KEYS, f"基準題標了不存在的過程：{covered - spec.PROCESS_KEYS}"


def test_every_check_has_tolerance_and_reason() -> None:
    for c in cases.CASES:
        ids = [k.id for k in c.checks]
        assert len(ids) == len(set(ids)), c.id
        assert set(c.checks_by_mode) <= set(ids), c.id
        assert c.modes and all(m in ("em", "elastic", "full") for m in c.modes)
        for k in c.checks:
            assert k.tolerance > 0, (c.id, k.id)
            assert len(k.rationale) >= 6, (c.id, k.id)
            assert k.unit, (c.id, k.id)


def test_every_process_has_model_data_and_relevance() -> None:
    for p in spec.PROCESSES:
        assert p.reference and p.gpu and p.data and p.relevance, p.key


# ---------- 合成結果：形狀像質子的劑量，可以精確地改一個地方 ----------


def synthetic(
    ph: Phantom,
    beam: PencilBeam,
    physics: Physics,
    histories: int,
    seed: int,
    exit_bins: ExitBins | None,
    *,
    shift_mm: float = 0.0,
    sigma_scale: float = 1.0,
    budget_delta: dict[str, float] | None = None,
    category_shift: float = 0.0,
    plateau_scale: float = 1.0,
    exit_theta_scale: float = 1.0,
) -> SimResult:
    z = ph.z_centers()
    r0 = 0.0022 * beam.energy_mev**1.77 * 10 + shift_mm
    g = np.exp(-((z - r0) ** 2) / (2 * 2.0**2))
    idd = np.where(z <= r0, plateau_scale * (1.0 + 3.0 * g), 4.0 * g)
    # 介質對劑量沒有影響（只驗判定的接線）
    x = ph.x_centers()
    sig = np.sqrt(max(beam.sigma_x_mm, 0.5) ** 2 + (0.02 * z) ** 2) * sigma_scale
    lat = np.exp(-(x[None, :] ** 2) / (2 * sig[:, None] ** 2)) + 1e-3 * np.exp(-(x[None, :] ** 2) / (2 * 30.0**2))
    lat /= lat.sum(axis=1, keepdims=True)
    ny = ph.shape[1]
    edep = (idd[:, None] * lat)[:, None, :].repeat(ny, axis=1) / ny
    sd = 1e-4 * edep + 1e-9
    frac = {"primary": 0.87 - category_shift, "secondary_proton": 0.06 + category_shift, "ion": 0.013,
            "electron": 0.057, "other": 0.0}  # fmt: skip
    cats = {k: edep * v for k, v in frac.items()}
    letd = np.broadcast_to((1.0 + 10.0 * np.clip(z / r0, 0, 1) ** 4)[:, None, None], edep.shape).copy()
    e = beam.energy_mev
    b = {k: 0.0 for k in BUDGET_FIELDS}
    b.update(incident=e, out_neutron=0.013 * e, out_gamma=0.0025 * e, q_hadronic=0.02 * e)
    for k, v in (budget_delta or {}).items():
        b[k] += v * e
    b["deposit"] = e - sum(v for k, v in b.items() if k not in ("incident", "deposit"))
    ex: dict[str, np.ndarray] = {}
    if exit_bins is not None:

        def hist(lo: float, hi: float, n: int, mu: float, s: float) -> np.ndarray:
            c = lo + (np.arange(n) + 0.5) * (hi - lo) / n
            h = np.exp(-((c - mu) ** 2) / (2 * s * s))
            return 0.9 * h / h.sum()

        ex = {"energy": hist(0, exit_bins.e_max_mev, exit_bins.n_e, e - 50, 1.5),
              "theta_x": hist(-exit_bins.t_max_rad, exit_bins.t_max_rad, exit_bins.n_t, 0, 0.01 * exit_theta_scale),
              "x": hist(-exit_bins.x_max_mm, exit_bins.x_max_mm, exit_bins.n_x, 0, 1.0)}  # fmt: skip
    return SimResult(engine="synthetic", edep=edep, edep_sd=sd, categories=cats, dose_to_water_edep=edep, letd=letd,
                     budget=b, budget_sd={k: 1e-6 for k in b}, exit=ex, histories=histories)  # fmt: skip


def _engine(name: str, **kw: object) -> run.Engine:
    return run.Engine(name, lambda ph, beam, phys, n, seed, eb: synthetic(ph, beam, phys, n, seed, eb, **kw))


def test_identical_results_pass_every_check() -> None:
    runs = run.run_suite(_engine("ref"), _engine("same"))
    assert runs
    for r in runs:
        assert r.error is None, (r.case, r.error)
        bad = [(o.check.id, o.value, o.limit) for o in r.outcomes if not o.passed]
        assert not bad, (r.case, r.mode, bad)
    # 每一個判定量都真的被算過（沒有接錯的 KeyError）
    seen = {o.check.quantity for r in runs for o in r.outcomes}
    assert seen == {k.quantity for c in cases.CASES for k in c.checks}


@pytest.mark.parametrize(
    ("kw", "case", "expected"),
    [
        ({"shift_mm": 0.3}, "water-idd-150", {"r80", "r90"}),
        ({"plateau_scale": 1.02}, "water-idd-150", {"idd_pointwise"}),
        ({"budget_delta": {"out_neutron": 0.005}}, "water-idd-150", {"budget"}),
        ({"category_shift": 0.01}, "water-idd-150", {"category"}),
        ({"sigma_scale": 1.05}, "water-lateral-150", {"sigma_20", "sigma_80", "sigma_140"}),
        ({"exit_theta_scale": 1.05}, "thin-water-100", {"exit_theta"}),
        ({"shift_mm": 1.0}, "lateral-bone-edge", {"range_map"}),
    ],
)
def test_known_errors_are_caught(kw: dict, case: str, expected: set[str]) -> None:
    runs = run.run_suite(_engine("ref"), _engine("bad", **kw), case_ids=[case], modes=["full"])
    failed = {o.check.id for r in runs for o in r.outcomes if not o.passed}
    assert expected <= failed, (kw, failed)


def test_budget_closure_is_checked() -> None:
    ph = cases.slab_phantom([(cases.WATER, 50.0)], dz=0.5)
    r = synthetic(ph, PencilBeam(), Physics(), 1, 1, None)
    chk = checks.Check("c", "self_budget_closure", 1e-4, "÷ incident", "closure")
    assert checks.evaluate(chk, ph, r, None).passed
    r.budget["deposit"] *= 0.99
    assert not checks.evaluate(chk, ph, r, None).passed


def test_report_is_written(tmp_path) -> None:  # type: ignore[no-untyped-def]
    runs = run.run_suite(_engine("ref"), _engine("bad", shift_mm=0.3), case_ids=["water-idd-150"])
    doc = run.write_report(runs, {"reference": "ref", "test": "bad"}, tmp_path)
    assert not doc["passed"]
    md = (tmp_path / "report.md").read_text(encoding="utf-8")
    assert "water-idd-150" in md and "❌" in md
    assert (tmp_path / "results.json").exists()


def test_simresult_roundtrip(tmp_path) -> None:  # type: ignore[no-untyped-def]
    ph = cases.slab_phantom([(cases.WATER, 50.0)], dz=0.5)
    r = synthetic(ph, PencilBeam(), Physics(), 7, 1, ExitBins())
    r.to_npz(tmp_path / "r.npz")
    back = SimResult.from_npz(tmp_path / "r.npz")
    assert np.array_equal(back.edep, r.edep) and back.budget == r.budget and back.histories == 7
    assert set(back.categories) == set(CATEGORIES) and set(back.exit) == {"energy", "theta_x", "x"}
    assert math.isclose(back.idd().sum(), r.idd().sum())
    assert replace(back, engine="x").engine == "x"


def test_known_differences_point_at_real_checks() -> None:
    from rtgaia_dosecalc.physval import known

    for k in known.KNOWN:
        case = cases.by_id(k.case)
        assert k.mode == "*" or k.mode in case.modes, k
        assert k.check == "*" or k.check in {c.id for c in case.checks}, k
        assert len(k.reason) > 20 and len(k.evidence) > 1, k


def test_known_difference_is_reported_not_hidden() -> None:
    from rtgaia_dosecalc.physval import known

    k = known.KNOWN[0]  # water-idd-70 的 γ：預期通過率 ≥ 97%
    assert known.lookup("gpu", k.case, "em", k.check, 0.985) is k
    assert known.lookup("gpu", k.case, "em", k.check, 0.80) is None  # 超出預期幅度：另有問題
    assert known.lookup("g4ref", k.case, "em", k.check, 0.985) is None  # 只對列出的引擎
    runs = run.run_suite(_engine("ref"), _engine("gpu", shift_mm=0.6), case_ids=[k.case], modes=["em"])
    o = next(o for r in runs for o in r.outcomes if o.check.id == k.check)
    assert not o.passed and o.known is None  # 合成資料的位移造成的 γ 遠低於預期 → 照樣是 ❌
    o.known = k
    md = run.to_markdown(runs, {"reference": "ref", "test": "gpu"})
    assert "⚠️" in md and "known difference" in md
