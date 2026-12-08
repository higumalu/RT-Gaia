"""BNCT 參考引擎：kerma（G4NDL）、射源描述、輸出格式、病人假體；有 docker 時跑小統計量的 Geant4（能量收支、kerma 法對
直接沉積法、S(α,β) 變異測試、`run(calc_dir)` 從頭到尾）；有 OpenMC 映像與資料時跑一題交叉比對。

完整的驗證報告（大統計量）是 `scripts/validate-bnct.py`。docker 那幾項約 2 分鐘。
"""

from __future__ import annotations

import json
import math

import numpy as np
import pytest
from rtgaia_dosecalc.bnct import components, engine, g4run, kerma, materials, phantoms, source, validate
from rtgaia_geom import Grid

needs_g4ndl = pytest.mark.skipif(not kerma.available(), reason="要 Geant4 的 G4NDL 4.7.1 資料")
needs_docker = pytest.mark.skipif(not g4run.status()["ready"], reason="要 docker、OpenTOPAS 映像與 G4NDL")


@pytest.fixture(scope="module")
def demo() -> source.BeamSource:
    if not kerma.available():
        pytest.skip("要 G4NDL")
    return source.demo_thor_like()


# ── kerma ─────────────────────────────────────────────────────────────────────


@needs_g4ndl
def test_boron_kerma_matches_literature_and_is_one_over_v() -> None:
    k = validate.kerma_check()
    assert abs(k["b10_vs_literature"]) < 0.005
    assert abs(k["one_over_v_ratio"] - 1.0) < 0.02
    assert 3800 < k["b10_sigma_barn"] < 3880
    # 局部能量：Q − 0.937 × 478 keV（478 keV 的 γ 歸光子）
    assert kerma.b10_q_mev() == pytest.approx(2.7895, abs=1e-3)


@needs_g4ndl
def test_nitrogen_kerma_is_linear_in_the_nitrogen_fraction() -> None:
    brain = dict(materials.ICRU46_BRAIN)
    a = kerma.material_kerma(brain)
    b = kerma.material_kerma({**brain, "N": 0.0184, "O": brain["O"] + 0.0036})
    assert b[1, 0] / a[1, 0] == pytest.approx(0.0184 / 0.022, rel=1e-9)
    assert np.array_equal(a[0], b[0])  # 硼每 ppm 跟組成無關
    # 熱中子區的氮 kerma（腦，N 2.2%）≈ 1.7×10⁻¹³ Gy·cm²
    k_th = np.interp(np.log(2.53e-8), np.log(kerma.energies()), a[1])
    assert 1.6e-13 < k_th < 1.8e-13


@needs_g4ndl
def test_fast_kerma_is_dominated_by_hydrogen_recoil() -> None:
    e = np.array([0.1, 1.0])
    h = kerma.fast_per_fraction("H", e) * 0.107
    o = kerma.fast_per_fraction("O", e) * 0.712
    # ¹H 彈性：k ＝ N_H σ E／2；1 MeV 時 σ ≈ 4.26 b
    analytic = 0.107 / 1.00794 * 6.02214076e23 * 4.26e-24 * 0.5 * 1.602176634e-13 * 1000
    assert h[1] == pytest.approx(analytic, rel=0.03)
    assert np.all(o < 0.25 * h)
    tissue = kerma.material_kerma(materials.ICRU46_BRAIN)
    k1 = np.interp(0.0, np.log(kerma.energies()), tissue[2])  # 1 MeV
    assert 2.3e-11 < k1 < 2.9e-11  # 組織的中子 kerma 在 1 MeV 約 2.6 pGy·cm²


@needs_g4ndl
def test_kerma_interpolates_g4ndl_lin_lin_like_geant4() -> None:
    # ¹H 彈性在 0.0253 eV 與 8 keV 之間只有兩個點；Geant4 線性內插（log–log 會在 1 keV 少 3.6%）
    t = kerma._xs_file(kerma._elastic_file(1, 1)[0])  # type: ignore[arg-type]
    inside = (t.e_mev > 2.6e-8) & (t.e_mev < 8e-3)
    assert not inside.any()
    e = np.array([1e-3])
    lin = np.interp(e, t.e_mev, t.sigma_b)
    assert kerma._interp(e, t.e_mev, t.sigma_b) == pytest.approx(lin, rel=1e-12)
    assert 20.2 < float(lin[0]) < 20.4
    # 快中子 kerma 跟著連續：1 keV 的 H 彈性反衝 ≈ N_H σ E／2（質心系等向）
    k = kerma.fast_per_fraction("H", e)[0]
    analytic = 1 / 1.00794 * 6.02214076e23 * lin[0] * 1e-24 * 1e-3 * 0.5 * 1.602176634e-13 * 1000
    assert k == pytest.approx(analytic, rel=0.01)


def test_neutron_emitting_channel_deposit() -> None:
    e = np.array([1.0, 5.0, 10.0])
    # 只出中子、Q ＝ 0 ＝ 質心系等向的彈性反衝 2AE／(A＋1)²
    assert np.allclose(kerma._neutron_channel_deposit(e, 0.0, 16, 1, 0), 2 * 16 * e / 17**2)
    # 門檻以下不留能量；有帶電粒子的通道把 E ＋ Q 依粒子數分
    assert np.all(kerma._neutron_channel_deposit(e, -6.0, 16, 1, 0) >= 0.0)
    assert kerma._neutron_channel_deposit(np.array([10.0]), -7.0, 16, 1, 1)[0] == pytest.approx(1.5)
    assert "F22" not in kerma.CHARGED_CHANNELS and kerma.NEUTRON_CHANNELS["F22"] == (1, 2)


# ── 熱散射資料與交叉比較 ──────────────────────────────────────────────────────


def test_thermal_scattering_data_option(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.delenv(g4run.TSL_ENV, raising=False)
    assert g4run.tsl_dir() is None
    assert g4run.tsl_id(None) == f"{kerma.G4NDL} built-in"
    with pytest.raises(FileNotFoundError):
        g4run.tsl_id(tmp_path)
    alt = tmp_path / "ThermalScattering_alt"
    (alt / g4run.TSL_PROBE).parent.mkdir(parents=True)
    (alt / g4run.TSL_PROBE).write_bytes(b"h_water")
    monkeypatch.setenv(g4run.TSL_ENV, str(alt))
    assert g4run.tsl_dir() == alt
    assert g4run.tsl_id(alt).startswith("ThermalScattering_alt ")
    # 替代資料唯讀地掛在 G4NDL 的 ThermalScattering 上（不改共用的資料目錄）
    seen: list[list[str]] = []

    class Stop(Exception):
        pass

    def fake_popen(cmd, **kw):  # type: ignore[no-untyped-def]
        seen.append(cmd)
        raise Stop

    monkeypatch.setattr(g4run.subprocess, "Popen", fake_popen)
    with pytest.raises(Stop):
        g4run._docker([], "true", None, 10, tsl=alt)
    mount = f"{alt.resolve()}:/Applications/G4Data/{kerma.G4NDL}/ThermalScattering:ro"
    assert mount in seen[0]
    # 驗證用的 ENDF/B-VIII.0 熱散射：環境變數指定
    monkeypatch.setenv(validate.MATCHED_TSL_ENV, str(alt))
    assert validate.matched_tsl_dir() == alt


def _fake_sim(value: float, sd: float, shape: tuple[int, int, int]) -> g4run.BnctSim:
    a = np.full(shape, value)
    s = np.full(shape, sd)
    keys = ("boron", "nitrogen", "fast", "photon", "thermal_flux", "epithermal_flux", "fast_flux")
    return g4run.BnctSim(a, a, a, a, a, a, a, {k: s for k in keys}, {}, {}, 1, 0.0)


def test_cross_compare_regions_statistics_and_limits() -> None:
    ph, _ = phantoms.water_box(spacing_mm=(5.0, 10.0, 10.0))
    a, b = _fake_sim(1.02, 0.0, ph.shape), _fake_sim(1.0, 0.0, ph.shape)
    lib = validate.compare(a, b, ph)
    matched = validate.compare(a, b, ph, kind="matched")
    assert lib["thermal_flux"]["sum_ratio_minus_1"] == pytest.approx(0.02)
    assert lib["thermal_flux"]["pass"] and not matched["thermal_flux"]["pass"]  # 4% 對 1%
    assert matched["fast_gy"]["pass"] and matched["fast_gy"]["region"].startswith("+-50 mm")
    assert matched["photon_gy"]["region"].endswith("depth 20-100 mm")  # 光子不比增建區
    # 統計：每個體素 10%、N 個體素 → 總和 10%/√N（兩個引擎平方和）；3σ 內不算不過
    noisy = validate.compare(_fake_sim(1.02, 0.1, ph.shape), _fake_sim(1.0, 0.1, ph.shape), ph, kind="matched")
    n = int(np.sum(ph.centers(0) <= 100.0)) * 2 * 2
    assert noisy["thermal_flux"]["stat_1sigma"] == pytest.approx(0.1 * math.sqrt(2) / math.sqrt(n), rel=1e-6)


# ── 射源 ──────────────────────────────────────────────────────────────────────


def test_demo_source_reproduces_its_public_parameters(demo) -> None:  # type: ignore[no-untyped-def]
    q = source.beam_quality(demo)
    ref = demo.reference
    assert q["phi_epi_cm2_s"] == pytest.approx(ref["phi_epi_cm2_s"], rel=1e-3)
    assert q["fast_dose_per_epi_gy_cm2"] == pytest.approx(ref["fast_dose_per_epi_gy_cm2"], rel=5e-3)
    assert q["gamma_dose_per_epi_gy_cm2"] == pytest.approx(ref["gamma_dose_per_epi_gy_cm2"], rel=5e-3)
    assert q["phi_th_over_phi_epi"] == pytest.approx(ref["thermal_to_epi"], rel=5e-3)
    assert q["current_to_flux"] == pytest.approx(0.8, abs=2e-3)
    assert demo.demo and "demo" in demo.label.lower()
    # 1 MU ＝ 出口 1e9 超熱中子／cm²：φ_epi 1.69e9（2 MW）→ 101.4 MU/min
    assert demo.rate_mu_per_min() == pytest.approx(60.0 * 1.69)
    assert demo.particles_per_monitor() == pytest.approx(demo.rate_per_s() * 1e9 / 1.69e9)
    half = demo.with_aperture(70.0)
    assert half.particles_per_monitor() == pytest.approx(demo.particles_per_monitor() / 4)
    assert source.group_flux(half)["epithermal"] == pytest.approx(source.group_flux(demo)["epithermal"])


def test_source_round_trip_and_g4_text(demo, tmp_path) -> None:  # type: ignore[no-untyped-def]
    demo.write_json(tmp_path / "s.json")
    back = source.BeamSource.read_json(tmp_path / "s.json")
    assert back.to_dict() == demo.to_dict()
    text = demo.g4_text((1.0, 2.0, 3.0), (0.0, 0.0, 2.0))
    first = text.splitlines()[0].split()
    assert first[0] == "disc" and float(first[6]) == 1.0 and float(first[7]) == demo.radius_mm
    comps = [ln for ln in text.splitlines() if ln.startswith("component")]
    assert [c.split()[1] for c in comps] == ["neutron", "gamma"]
    assert sum(float(c.split()[2]) for c in comps) == pytest.approx(1.0)


def test_mean_inverse_mu_matches_power_law() -> None:
    edges, prob = source._mu_histogram(4.0, bins=400, mu_min=0.01)
    c = source.SourceComponent("neutron", 1.0, [0.0, 1.0], [1.0], edges, prob)
    assert 1.0 / c.mean_inverse_mu() == pytest.approx(0.8, abs=1e-3)


# ── 輸出格式 ──────────────────────────────────────────────────────────────────


def test_components_round_trip_and_linear_boron(tmp_path) -> None:  # type: ignore[no-untyped-def]
    shape = (3, 2, 2)
    rng = np.random.default_rng(1)
    arrays = {k: rng.random(shape).astype(np.float32) for k in components.KEYS}
    sd = {k: np.full(shape, 0.02, np.float32) for k in components.KEYS}
    c = components.Components(arrays, sd, np.full(shape, 0.022, np.float32), np.ones(shape, np.float32),
                              {"source": {"id": "x"}})  # fmt: skip
    c.write(tmp_path)
    back = components.Components.read(tmp_path)
    assert back.meta["format_version"] == components.FORMAT_VERSION and back.meta["source"]["id"] == "x"
    for k in components.KEYS:
        assert np.array_equal(back.arrays[k], arrays[k]) and back.arrays[k].dtype == np.float32
    d = back.physical_dose(25.0, monitor_units=2.0)
    assert np.allclose(d["boron"], 50.0 * arrays["boron_gy_per_ppm"])
    assert np.allclose(d["photon"], 2.0 * arrays["photon_gy"])
    with pytest.raises(ValueError):
        components.Components({k: arrays[k] for k in components.KEYS[:-1]}, sd, arrays["photon_gy"],
                              arrays["photon_gy"])  # fmt: skip


# ── 病人假體 ──────────────────────────────────────────────────────────────────


def _ct_input(tmp_path, n: int = 24, spacing: float = 8.0, histories: int = 20_000):  # type: ignore[no-untyped-def]
    """空氣裡的水球（半徑 80 mm），中間一塊指定成 ICRU 46 腦；射源在 −x 側往 +x 打。"""
    grid = Grid(size=(n, n, n), spacing=(spacing,) * 3, origin=(-(n - 1) * spacing / 2,) * 3,
                direction=(1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0), frame_of_reference_uid="1.2.3")  # fmt: skip
    c = (np.arange(n) - (n - 1) / 2) * spacing
    zz, yy, xx = np.meshgrid(c, c, c, indexing="ij")
    r = np.sqrt(xx**2 + yy**2 + zz**2)
    hu = np.where(r < 80.0, 0.0, -1000.0).astype(np.float32)
    ov = np.where(r < 30.0, 1, 0).astype(np.uint8)
    inp = engine.BnctInput(
        ct_hu=hu, ct_grid=grid, dose_grid=grid, aperture_centre_lps_mm=(-90.0, 0.0, 0.0), direction_lps=(1.0, 0, 0),
        composition_overrides=[{"tissue": "brain"}], composition_override=ov, histories=histories, threads=4,
        transport_boron_ppm=15.0,
    )  # fmt: skip
    return inp, r


@needs_g4ndl
def test_patient_phantom_materials_overrides_and_placement(tmp_path) -> None:  # type: ignore[no-untyped-def]
    inp, r = _ct_input(tmp_path)
    inp.write(tmp_path)
    back = engine.BnctInput.read(tmp_path)
    assert back.transport_boron_ppm == 15.0 and back.composition_overrides == [{"tissue": "brain"}]
    ph, info = engine.patient_phantom(back)
    nf = ph.nitrogen_fraction()
    assert np.allclose(nf[r < 25.0], 0.022, rtol=1e-4)
    rho = ph.density()
    # 組成覆寫不改密度（用 CT 的）
    assert np.allclose(rho[r < 25.0], rho[(r > 40.0) & (r < 60.0)].mean(), rtol=0.02)
    assert np.all(rho[r > 100.0] < 0.01)
    assert info["composition_overrides"]["brain"] > 0
    # 輸運放的硼只在組織裡
    tissue = [m for m in ph.materials if m.density >= engine.AIR_DENSITY_LIMIT]
    assert all(dict(m.composition).get("B10") == pytest.approx(15e-6) for m in tissue)
    pl = engine.placement(back)
    corner = np.asarray(inp.dose_grid.origin) - 4.0
    assert pl.centre_mm == pytest.approx(tuple(np.array([-90.0, 0.0, 0.0]) - corner))
    assert pl.axis == pytest.approx((1.0, 0.0, 0.0))


def test_oblique_dose_grid_is_rejected(tmp_path) -> None:  # type: ignore[no-untyped-def]
    inp, _ = _ct_input(tmp_path, n=4)
    g = inp.dose_grid
    c, s = math.cos(0.3), math.sin(0.3)
    inp.dose_grid = Grid(size=g.size, spacing=g.spacing, origin=g.origin, direction=(c, -s, 0, s, c, 0, 0, 0, 1.0),
                         frame_of_reference_uid="1.2.3")  # fmt: skip
    with pytest.raises(ValueError, match="aligned"):
        engine.patient_phantom(inp)


def _plan_dir(tmp_path, n: int = 24, spacing: float = 8.0):  # type: ignore[no-untyped-def]
    """BNCT 計畫工作的輸入目錄（`bnct_jobs.prepare` 的格式）：水球、腦裡有腫瘤、射束從 −x 進來。"""
    grid = Grid(size=(n, n, n), spacing=(spacing,) * 3, origin=(-(n - 1) * spacing / 2,) * 3,
                direction=(1.0, 0, 0, 0, 1.0, 0, 0, 0, 1.0), frame_of_reference_uid="1.2.3")  # fmt: skip
    c = (np.arange(n) - (n - 1) / 2) * spacing
    zz, yy, xx = np.meshgrid(c, c, c, indexing="ij")
    r = np.sqrt(xx**2 + yy**2 + zz**2)
    hu = np.where(r < 80.0, 0.0, -1000.0).astype(np.float32)
    masks = {"brain": r < 60.0, "gtv": np.sqrt((xx + 20) ** 2 + yy**2 + zz**2) < 15.0, "skin": (r >= 75) & (r < 80)}
    plan = {"beam": {"entry_lps": [-80.0, 0.0, 0.0], "direction_lps": [1.0, 0.0, 0.0], "aperture_mm": 100.0,
                     "gap_mm": 10.0}, "source_id": source.DEMO_SYNTHETIC_ID, "boron": {"planning_ppm": 25.0},
            "histories": 20_000}  # fmt: skip
    structures = [{"structure_id": "brain", "name": "Brain", "tissue": "brain"},
                  {"structure_id": "gtv", "name": "GTV", "tissue": "tumour"},
                  {"structure_id": "skin", "name": "Skin", "tissue": "skin"}]  # fmt: skip
    d = tmp_path / "in"
    d.mkdir(parents=True)
    np.save(d / "ct_hu.npy", hu)
    np.savez_compressed(d / "masks.npz", __body__=r < 80.0, **masks)
    (d / "input.json").write_text(json.dumps({"plan": plan, "structures": structures, "grid": grid.to_wire()}))
    return d, r, masks


@needs_g4ndl
def test_plan_input_overrides_tissues_and_places_the_aperture(tmp_path) -> None:  # type: ignore[no-untyped-def]
    d, r, masks = _plan_dir(tmp_path)
    inp = engine.plan_input(d)
    assert inp.transport_boron_ppm == 25.0 and inp.histories == 20_000
    assert inp.aperture_centre_lps_mm == pytest.approx((-90.0, 0.0, 0.0))
    src = inp.beam_source()
    assert src.id == source.DEMO_SYNTHETIC_ID and src.radius_mm == pytest.approx(50.0)
    # 1 MU ＝ 1e9 超熱中子／cm²：φ_epi 1e9 → 60 MU/min，跟後處理那一層的示範射源一致
    assert src.rate_mu_per_min() == pytest.approx(60.0)
    ph, _ = engine.patient_phantom(inp)
    nf = ph.nitrogen_fraction()
    assert np.allclose(nf[masks["brain"] & ~masks["gtv"]], 0.022, rtol=1e-4)  # ICRU 46 腦
    assert np.allclose(nf[masks["skin"]], 0.042, rtol=1e-4)  # ICRU 46 皮膚
    gtv_nf = nf[masks["gtv"]]
    assert np.all(gtv_nf != 0.022)  # 腫瘤優先：不覆寫，用 CT 的 Schneider 組成


# ── Geant4（docker）──────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def water_runs(tmp_path_factory, demo):  # type: ignore[no-untyped-def]
    if not g4run.status()["ready"]:
        pytest.skip("要 docker 與 OpenTOPAS 映像")
    cache = tmp_path_factory.mktemp("bnct")
    ph, place = phantoms.water_box(spacing_mm=(2.0, 10.0, 10.0), boron_ppm=100.0)
    b100 = g4run.simulate(ph, demo, place, 60_000, 1, cache_dir=cache, nthreads=4)
    ph0, place0 = phantoms.water_box(spacing_mm=(4.0, 20.0, 20.0))
    on = g4run.simulate(ph0, demo, place0, 60_000, 2, cache_dir=cache, nthreads=4)
    off = g4run.simulate(ph0, demo, place0, 60_000, 2, cache_dir=cache, nthreads=4, thermal=False)
    return cache, (ph, b100), (ph0, on, off)


@needs_docker
def test_energy_budget_closes(water_runs) -> None:  # type: ignore[no-untyped-def]
    _, (_, b100), (_, on, off) = water_runs
    for sim in (b100, on, off):
        assert abs(validate.budget_residual(sim)) < 1e-6
        assert sim.meta["stuck_tracks"] == 0
    assert on.meta["physics_list"] == "QGSP_BIC_HPT" and off.meta["physics_list"] == "QGSP_BIC_HP_EMZ"


@needs_docker
def test_kerma_method_matches_direct_deposition_for_boron(water_runs) -> None:  # type: ignore[no-untyped-def]
    _, (ph, b100), _ = water_runs
    deep = slice(3, 40)
    kb = (b100.boron_gy_per_ppm[deep] * 100.0).sum()
    db = b100.direct["boron"][deep].sum()
    assert db / kb == pytest.approx(1.0, abs=0.02)
    # 每次 ¹⁰B 反應局部沉積 ≈ 2.34 MeV（478 keV 的 γ 跑掉）
    mass_kg = ph.voxel_volume_cm3 / 1000.0
    count = b100.direct["count_boron"].sum()
    e = b100.direct["boron"].sum() * mass_kg / g4run.MEV_TO_J / count
    assert e == pytest.approx(2.342, abs=0.02)


@needs_docker
def test_thermal_peak_and_sab_mutation(water_runs) -> None:  # type: ignore[no-untyped-def]
    _, _, (ph0, on, off) = water_runs
    th_on = validate._central(on.thermal_flux, ph0, 20.0)
    th_off = validate._central(off.thermal_flux, ph0, 20.0)
    assert validate.PEAK_RANGE_MM[0] <= validate.peak_depth(th_on, ph0.spacing[0]) <= validate.PEAK_RANGE_MM[1]
    # 關掉 S(α,β)：熱中子峰要明顯改變（文獻 25–37%）
    assert abs(th_off.max() / th_on.max() - 1.0) > 0.2


@needs_docker
def test_run_calc_dir_end_to_end(tmp_path, water_runs) -> None:  # type: ignore[no-untyped-def]
    cache = water_runs[0]
    inp, r = _ct_input(tmp_path, histories=20_000)
    inp.write(tmp_path / "calc")
    comp = engine.run(tmp_path / "calc", cache_dir=cache)
    back = components.Components.read(tmp_path / "calc")
    assert back.shape == (24, 24, 24)
    meta = json.loads((tmp_path / "calc" / components.META).read_text())
    assert meta["source"]["demo"] is True and meta["source"]["particles_per_monitor"] > 0
    assert meta["transport_boron_ppm"] == 15.0 and meta["data_library"].startswith("G4NDL4.7.1")
    inside = r < 60.0
    for k in components.DOSE_KEYS:
        assert np.all(back.arrays[k][r > 100.0] == 0.0)  # 空氣
        assert np.nansum(back.arrays[k][inside]) > 0
    assert np.allclose(back.nitrogen_fraction[r < 25.0], 0.022, rtol=1e-4)
    # 每 MU（出口 1e9 超熱中子／cm²）的熱中子注量約 1e9 量級
    assert 2e8 < np.nanmax(back.arrays["thermal_flux"][inside]) < 5e9
    assert comp.meta["engine"] == engine.ENGINE
    prog = json.loads((tmp_path / "calc" / "progress.json").read_text())
    assert prog["phase"] == "done"


@needs_docker
def test_run_transport_writes_what_the_planning_layer_reads(tmp_path, water_runs) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.bnct import component_maps as cm

    d, r, masks = _plan_dir(tmp_path)
    seen: list[float] = []
    engine.run_transport(d, tmp_path / "out" / "transport", lambda p, m="": seen.append(p), cache_dir=water_runs[0])
    maps = cm.read(tmp_path / "out" / "transport")
    assert cm.check(maps) == []
    for k in cm.ALL_KEYS:
        assert k in maps.maps and k in maps.sd
    m = maps.meta
    assert m["engine"] == "g4bnct" and m["source_id"] == source.DEMO_SYNTHETIC_ID and m["demo"] is True
    assert m["monitor"]["unit"] == "MU" and m["monitor"]["rate_mu_per_min"] == pytest.approx(60.0)
    assert m["histories"] == 20_000 and m["transport_boron_ppm"] == 25.0
    assert seen and seen[-1] == 100.0 and all(0 <= p <= 100 for p in seen)
    # 熱中子在腦裡：每 MU（1e9 超熱中子／cm² 入射）約 1e9 量級
    assert 2e8 < float(np.nanmax(maps["thermal_flux"][masks["brain"]])) < 5e9


@needs_docker
def test_openmc_cross_check_small(tmp_path_factory, demo) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.bnct import openmc_ref

    st = openmc_ref.status()
    if not st["ready"]:
        pytest.skip(st["reason"])
    cache = tmp_path_factory.mktemp("bnct-openmc")
    ph, place = phantoms.water_box(spacing_mm=(5.0, 20.0, 20.0))
    g = g4run.simulate(ph, demo, place, 100_000, 5, cache_dir=cache, nthreads=4)
    o = openmc_ref.simulate(ph, demo, place, 100_000, 5, cache_dir=cache, nthreads=4)
    cmp = validate.compare(g, o, ph, depth_mm=60.0)
    # 熱中子與硼（主要的量）：不同的程式與評價資料，在幾個百分比內
    assert abs(cmp["thermal_flux"]["sum_ratio_minus_1"]) < 0.06
    assert abs(cmp["boron_gy_per_ppm"]["sum_ratio_minus_1"]) < 0.06
    assert g.meta["reactions_per_history"]["h_n_gamma"] == pytest.approx(o.meta["h_captures_per_history"], rel=0.05)


@needs_docker
def test_openmc_matches_geant4_with_the_same_thermal_scattering_data(tmp_path_factory, demo) -> None:  # type: ignore[no-untyped-def]
    """Geant4 對 OpenMC 的 2–3% 熱中子差來自水的 S(α,β) 評價：Geant4 改用 ENDF/B-VIII.0 的熱散射資料（跟 OpenMC
    同一個）就在 1% 內；Geant4 自帶的（JEFF-3.3）比它高。"""
    from rtgaia_dosecalc.bnct import openmc_ref

    st = openmc_ref.status()
    if not st["ready"]:
        pytest.skip(st["reason"])
    matched = validate.matched_tsl_dir()
    if matched is None:
        pytest.skip("要 ENDF/B-VIII.0 的 Geant4 熱散射資料（RTGAIA_BNCT_MATCHED_TSL）")
    cache = tmp_path_factory.mktemp("bnct-matched")
    ph, place = phantoms.water_box(spacing_mm=(5.0, 20.0, 20.0))
    o = openmc_ref.simulate(ph, demo, place, 400_000, 6, cache_dir=cache, nthreads=4)
    gm = g4run.simulate(ph, demo, place, 400_000, 6, cache_dir=cache, nthreads=4, tsl=matched)
    g = g4run.simulate(ph, demo, place, 400_000, 6, cache_dir=cache, nthreads=4, tsl=None)
    assert gm.meta["thermal_data"].startswith(validate.MATCHED_TSL_NAME)
    m = validate.compare(gm, o, ph, depth_mm=60.0, kind="matched")
    d = validate.compare(g, o, ph, depth_mm=60.0)
    for key in ("thermal_flux", "boron_gy_per_ppm"):
        assert m[key]["pass"], m[key]["sum_ratio_minus_1"]
        effect = (1 + d[key]["sum_ratio_minus_1"]) / (1 + m[key]["sum_ratio_minus_1"]) - 1
        assert effect > 0.008  # JEFF-3.3 的 S(α,β)：中央軸的熱中子高約 2%（統計約 0.4%）
    assert gm.meta["reactions_per_history"]["h_n_gamma"] == pytest.approx(o.meta["h_captures_per_history"], rel=0.01)


def test_thermal_scattering_data_selection(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """病人計算的熱散射資料：環境變數 → `RTGAIA_DATA_DIR/bnct-tsl/` 裝好的 ENDF/B-VIII.0 → 自帶的（JEFF-3.3）；
    `builtin` 強制自帶。"""
    from rtgaia_dosecalc.bnct import g4run

    monkeypatch.delenv(g4run.TSL_ENV, raising=False)
    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    assert g4run.tsl_dir() is None, "沒裝 → 自帶的"
    installed = tmp_path / "data" / g4run.TSL_SUBDIR / g4run.RECOMMENDED_TSL
    (installed / g4run.TSL_PROBE).parent.mkdir(parents=True)
    (installed / g4run.TSL_PROBE).write_bytes(b"x")
    assert g4run.tsl_dir() == installed, "裝好的建議資料優先於自帶的"
    other = tmp_path / "other"
    monkeypatch.setenv(g4run.TSL_ENV, str(other))
    assert g4run.tsl_dir() == other, "環境變數最優先"
    monkeypatch.setenv(g4run.TSL_ENV, "builtin")
    assert g4run.tsl_dir() is None, "builtin 強制用自帶的"
