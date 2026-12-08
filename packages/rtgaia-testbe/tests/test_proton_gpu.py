"""GPU 質子引擎自己的檢查（不需要參考解）：能量收支、可重現、旋鈕的方向、離子、跟物理表的一致。

跟 Geant4 的逐項比對在驗證套件（`rtgaia-dosecalc physval --test gpu`），結果寫在說明文件。
要 NVIDIA GPU ＋ CuPy、docker 與 OpenTOPAS 映像（物理表在它裡面產生）。約 2 分鐘（第一次產生表）。
"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.physval import cases, metrics
from rtgaia_dosecalc.physval.model import PencilBeam, Physics

pytestmark = pytest.mark.skipif(
    not (gpumc.status()["ready"] and topas.status()["ready"]), reason="要 GPU、docker 與 OpenTOPAS 映像"
)


@pytest.fixture(scope="module")
def prep(tmp_path_factory):  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.proton import gpu

    media = [cases.WATER, cases.BONE, cases.LUNG, cases.AIR, cases.TITANIUM]
    return gpu.prepare(media, tmp_path_factory.mktemp("proton-gpu"), events=(200, 100))


def _water(depth: float = 180.0):  # type: ignore[no-untyped-def]
    return cases.slab_phantom([(cases.WATER, depth)], dz=0.5)


def test_energy_budget_closes(prep) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.proton import gpu

    for mode in ("em", "full"):
        r = gpu.simulate(prep, _water(), PencilBeam(energy_mev=150.0), Physics(mode), 50_000, 1, batches=5)
        b = r.budget
        rest = sum(v for k, v in b.items() if k != "incident")
        assert abs(b["incident"] - rest) / b["incident"] < 1e-6, (mode, b)
        assert r.meta["lost"] == 0
        assert np.allclose(sum(r.categories.values()), r.edep, rtol=1e-12, atol=1e-15)
        if mode == "em":
            assert b["deposit"] / b["incident"] > 0.9999  # 全部停在假體裡
            assert r.categories["secondary_proton"].sum() == 0


def test_same_seed_same_result(prep) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.proton import gpu

    a = gpu.simulate(prep, _water(), PencilBeam(energy_mev=100.0), Physics("full"), 20_000, 7, batches=2)
    b = gpu.simulate(prep, _water(), PencilBeam(energy_mev=100.0), Physics("full"), 20_000, 7, batches=2)
    assert np.array_equal(a.edep, b.edep)  # 整數計分：跟執行順序無關


def test_stopping_power_knob_moves_the_range(prep) -> None:  # type: ignore[no-untyped-def]
    """`sp` 只放大受限阻擋本領（δ 電子帶走的那部分不變）：R80 縮短理想值 R80·(1 − 1／1.01) 的約 90 %
    （六個亂數種子 0.89–0.95）。"""
    from rtgaia_dosecalc.proton import gpu

    ph = _water()
    z = ph.z_centers()
    base = gpu.simulate(prep, ph, PencilBeam(energy_mev=150.0), Physics("em"), 50_000, 1, batches=5)
    hard = gpu.simulate(prep, ph, PencilBeam(energy_mev=150.0), Physics("em"), 50_000, 1, batches=5,
                        knobs=gpu.Knobs(sp=1.01))  # fmt: skip
    r0 = metrics.distal_range(z, base.idd(), 0.8).value
    r1 = metrics.distal_range(z, hard.idd(), 0.8).value
    ideal = r0 * (1 - 1 / 1.01)
    assert 0.8 * ideal < r0 - r1 < 1.05 * ideal


def test_range_matches_the_csda_table(prep) -> None:  # type: ignore[no-untyped-def]
    """只開電磁：R80 跟（受限 ＋ δ ＝ 全部的）CSDA 射程差在多重散射的迂迴與歧離範圍內（R80 比 CSDA 短 0.0–0.5%）。"""
    from rtgaia_dosecalc.proton import gpu, tables

    tb = prep.tb
    m = tb.media.index("water")
    s_tot = tb.em["proton"]["s_el"][m] + tb.em["proton"]["s_nuc"][m]
    csda = tables._range(tb.energies, s_tot[None, :])[0]
    ph = _water()
    for e in (70.0, 150.0):
        r = gpu.simulate(prep, ph, PencilBeam(energy_mev=e), Physics("em"), 50_000, 1, batches=5)
        r80 = metrics.distal_range(ph.z_centers(), r.idd(), 0.8).value
        ref = float(np.exp(np.interp(np.log(e), np.log(tb.energies), np.log(csda))))
        assert 0.995 < r80 / ref < 1.0005, (e, r80, ref)


def test_alpha_beam_runs_and_stops_short(prep) -> None:  # type: ignore[no-untyped-def]
    """α（同每核子能量的射程約同質子，電荷 2、質量 4 → 射程 ≈ 質子的 1.0 倍）：離子的表與輸運接得上。"""
    from rtgaia_dosecalc.proton import gpu

    ph = _water(60.0)
    z = ph.z_centers()
    p = gpu.simulate(prep, ph, PencilBeam("proton", 50.0), Physics("em"), 20_000, 1, batches=4)
    a = gpu.simulate(prep, ph, PencilBeam("alpha", 200.0), Physics("em"), 20_000, 1, batches=4)
    rp = metrics.distal_range(z, p.idd(), 0.8).value
    ra = metrics.distal_range(z, a.idd(), 0.8).value
    assert ra == pytest.approx(rp, rel=0.03)
    assert a.budget["deposit"] / a.budget["incident"] > 0.999


def test_dij_columns_add_up_to_the_field(prep) -> None:  # type: ignore[no-untyped-def]
    """dij 的每一行是一個 spot；權重加總 ＝ 同時照這些 spot 的劑量（同統計量內）。"""
    from rtgaia_dosecalc.proton import gpu

    ph = cases.slab_phantom([(cases.WATER, 120.0)], dz=2.0, lateral=(41, 2.0), lateral_y=(1, 400.0))
    spots = [
        PencilBeam(energy_mev=100.0, sigma_x_mm=3.0, sigma_y_mm=3.0),
        PencilBeam(energy_mev=80.0, sigma_x_mm=3.0, sigma_y_mm=3.0),
    ]
    m = gpu.dij(prep, ph, spots, 20_000, threshold=0.0)
    assert m.shape == (ph.index.size, 2)
    for j, b in enumerate(spots):
        r = gpu.simulate(prep, ph, b, Physics("full", neutrons="kill"), 20_000, 99)
        ref = r.dose_gy(ph).ravel()
        col = m[:, j].toarray().ravel()
        assert col.sum() == pytest.approx(ref.sum(), rel=0.02)
        assert np.argmax(col) == np.argmax(ref) or abs(int(np.argmax(col)) - int(np.argmax(ref))) <= 41
