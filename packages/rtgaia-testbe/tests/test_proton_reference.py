"""質子參考引擎（g4proton，Geant4 全物理）本身的檢查：小統計量就能看出的錯。

* 能量收支閉合、分解加總、導航沒有卡住；
* 150 MeV 在水裡的 R80 對 NIST PSTAR 的 CSDA 射程：Geant4 的水 I ＝ 78 eV、PSTAR 用 75 eV → Geant4 長約 0.6–0.8%；
* 只開電磁 vs 全物理：核反應讓峰／入射比下降、中子帶走能量。

要 docker 與 OpenTOPAS 映像（topas.status()）；PSTAR 那一項另外要 `.rtgaia/validation-data/pstar`。約 1 分鐘。
"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_dosecalc.benchmarks import pstar
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.physval import cases, metrics
from rtgaia_dosecalc.physval.model import PencilBeam, Physics
from rtgaia_dosecalc.proton import g4ref

pytestmark = pytest.mark.skipif(not topas.status()["ready"], reason="要 docker 與 OpenTOPAS 映像")


@pytest.fixture(scope="module")
def runs(tmp_path_factory):  # type: ignore[no-untyped-def]
    cache = tmp_path_factory.mktemp("g4proton")
    ph = cases.slab_phantom([(cases.WATER, 180.0)], dz=0.5)
    beam = PencilBeam(energy_mev=150.0)
    full = g4ref.simulate(ph, beam, Physics("full"), 40_000, 1, cache_dir=cache, batches=10, nthreads=8)
    em = g4ref.simulate(ph, beam, Physics("em"), 40_000, 1, cache_dir=cache, batches=10, nthreads=8)
    return ph, full, em


def test_budget_closes_and_categories_add_up(runs) -> None:  # type: ignore[no-untyped-def]
    _, full, em = runs
    for r in (full, em):
        b = r.budget
        rest = sum(v for k, v in b.items() if k != "incident")
        assert abs(b["incident"] - rest) / b["incident"] < 1e-5
        assert b["incident"] == pytest.approx(150.0)
        tot = sum(r.categories.values())
        assert np.allclose(tot, r.edep, rtol=1e-9, atol=1e-15)
        assert r.meta["stuck_tracks"] == 0


def test_nuclear_reactions_change_the_curve(runs) -> None:  # type: ignore[no-untyped-def]
    ph, full, em = runs
    z = ph.z_centers()
    assert em.budget["out_neutron"] == 0 and em.budget["q_hadronic"] == 0
    assert 0.005 < full.budget["out_neutron"] / 150.0 < 0.03
    assert 0.01 < full.budget["q_hadronic"] / 150.0 < 0.04
    pe_full = metrics.peak_to_entrance(z, full.idd()).value
    pe_em = metrics.peak_to_entrance(z, em.idd()).value
    assert pe_full < 0.85 * pe_em
    assert full.categories["secondary_proton"].sum() > 0.03 * full.edep.sum()
    # 只開電磁時的二次質子只有庫倫散射打出的氫反衝（opt4 的 WentzelVI／單次散射帶反衝），很少
    assert em.categories["secondary_proton"].sum() < 1e-4 * em.edep.sum()


@pytest.mark.skipif(not pstar.available(), reason="沒有 NIST PSTAR 資料（validation-data/pstar）")
def test_range_matches_pstar_after_i_value(runs) -> None:  # type: ignore[no-untyped-def]
    ph, full, _ = runs
    w = pstar.load("water")
    ref = float(np.interp(150.0, w["energy_mev"], w["csda"])) * 10.0  # g/cm² → mm（水 1 g/cm³）
    r80 = metrics.distal_range(ph.z_centers(), full.idd(), 0.8).value
    assert 1.000 < r80 / ref < 1.015, (r80, ref)


def test_letd_rises_toward_the_peak(runs) -> None:  # type: ignore[no-untyped-def]
    ph, full, em = runs
    z = ph.z_centers()
    ent = (z > 2) & (z < 10)
    let_em, let_full = em.letd[:, 0, 0], full.letd[:, 0, 0]
    # 只有一次質子：150 MeV 在水裡的電子阻擋本領 0.544 keV/µm（PSTAR 5.443 MeV cm²/g）
    assert 0.52 < np.nanmean(let_em[ent]) < 0.58
    # 全物理：核反應的低能二次質子 LET 高，入射區的 LETd 明顯升高（文獻約 0.7–1 keV/µm）
    assert np.nanmean(let_full[ent]) > 1.2 * np.nanmean(let_em[ent])
    r80 = metrics.distal_range(z, full.idd(), 0.8).value
    assert np.nanmax(let_em[z < r80]) > 4.0
