"""GPU 質子引擎的物理資料表（`proton.tables`，由 Geant4 產生）對公認資料與守恆律的檢查（驗證的 L0 層）。

* 電子阻擋本領、CSDA 射程對 NIST PSTAR：I 值跟 Geant4 一樣的材質（鋁 166、鈦 233、空氣 85.7、PMMA 74、脂肪 63.2 eV）
  在 1–300 MeV 差 ≤ 2%、CSDA 射程（≥ 10 MeV）≤ 1%。2026-10-18 的實測：多數點 < 0.3%；最大差在殼層修正那一段 ——
  鈦 −1.9%（6 MeV）、鋁 −1.3%（15 MeV），Geant4 Bethe–Bloch 的殼層修正跟 PSTAR 的原始資料不同（ICRU 49 對元素的
  不確定度 1–2%）；CSDA 射程 鈦 +0.1～0.95%、鋁 +0.03～0.8%、脂肪 +0.25～0.5%、空氣、PMMA ≤ 0.2%；
  水（Geant4 78 eV、PSTAR 75 eV）只要求 ≤ 2%，而且 Geant4 一定比較小（I 大 → 阻擋本領小）。
* 能量分配：受限阻擋本領 ＋ δ 截面 × δ 平均能量 ＝ 電子阻擋本領（δ 門檻兩邊的切法沒有漏掉或重複的能量）：
  ≤ 2e−5；空氣例外（δ 門檻到 Geant4 的下限 990 eV，自由電子的 δ 截面跟含殼層修正的受限阻擋本領在這麼低的能量
  對不齊，0.36%；這是 Geant4 本身連續 ＋ 離散的切法，GPU 用一樣的兩塊）。
* 射程表：R(E) 的反函數回到原能量。
* 核事件庫：彈性事件能量守恆；非彈性事件重子數守恆（產物 ＝ 靶核 ＋ 1 的天然同位素之一）與電荷守恆。
* 多重散射：全部角度的 1／λ1 跟 Highland 估計同量級（±25%；精確的比較在 L1 薄板題對 Geant4 全模擬）。

要 docker 與 OpenTOPAS 映像；PSTAR 那幾項另外要 validation-data/pstar。約 2 分鐘（第一次）。
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from rtgaia_dosecalc.benchmarks import pstar
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.physval.model import Medium
from rtgaia_dosecalc.proton import tables

pytestmark = pytest.mark.skipif(not topas.status()["ready"], reason="要 docker 與 OpenTOPAS 映像")

MEDIA = [
    Medium("water", 1.0, nist="G4_WATER"),
    Medium("aluminum", 2.699, nist="G4_Al"),
    Medium("titanium", 4.54, nist="G4_Ti"),
    Medium("air", 0.00120479, nist="G4_AIR"),
    Medium("pmma", 1.19, nist="G4_PLEXIGLASS"),
    Medium("adipose_icrp", 0.95, nist="G4_ADIPOSE_TISSUE_ICRP"),
    Medium("bone", 1.85, nist="G4_BONE_CORTICAL_ICRP"),
]
SAME_I = ("aluminum", "titanium", "air", "pmma", "adipose_icrp")


@pytest.fixture(scope="module")
def tb(tmp_path_factory):  # type: ignore[no-untyped-def]
    return tables.build(tmp_path_factory.mktemp("ptables"), MEDIA, events=(200, 100))


def _pstar_ratio(tb, name: str, quantity: str) -> tuple[np.ndarray, np.ndarray]:  # type: ignore[no-untyped-def]
    ps = pstar.load(name)
    m = tb.media.index(name)
    e = tb.energies
    sel = (ps["energy_mev"] >= 1.0) & (ps["energy_mev"] <= 300.0)
    ep = ps["energy_mev"][sel]
    if quantity == "electronic":
        ours = np.exp(np.interp(np.log(ep), np.log(e), np.log(tb.em["proton"]["s_el"][m]))) / tb.rho_ref[m] * 10.0
        return ep, ours / ps["electronic"][sel]
    s_tot = tb.em["proton"]["s_el"][m] + tb.em["proton"]["s_nuc"][m]
    rng = tables._range(e, s_tot[None, :])[0] * tb.rho_ref[m] / 10.0  # mm → g/cm²
    ours = np.exp(np.interp(np.log(ep), np.log(e), np.log(rng)))
    return ep, ours / ps["csda"][sel]


@pytest.mark.skipif(not pstar.available("aluminum"), reason="沒有 NIST PSTAR 資料")
@pytest.mark.parametrize("name", SAME_I)
def test_stopping_power_and_range_match_pstar(tb, name: str) -> None:  # type: ignore[no-untyped-def]
    _, r = _pstar_ratio(tb, name, "electronic")
    assert np.max(np.abs(r - 1)) < 0.02, (name, r.min(), r.max())
    # CSDA 射程積分從 0.01 MeV 開始：只看 ≥ 10 MeV（1 MeV 以下佔射程 < 1%）
    ep, r = _pstar_ratio(tb, name, "csda")
    sel = ep >= 10.0
    assert np.max(np.abs(r[sel] - 1)) < 0.01, (name, r[sel].min(), r[sel].max())


@pytest.mark.skipif(not pstar.available("water"), reason="沒有 NIST PSTAR 資料")
def test_water_differs_from_pstar_by_the_i_value(tb) -> None:  # type: ignore[no-untyped-def]
    assert tb.i_value_ev[tb.media.index("water")] == pytest.approx(78.0)
    _, r = _pstar_ratio(tb, "water", "electronic")
    assert np.all(r < 1.0) and np.all(r > 0.98)  # I 大 3 eV → 阻擋本領小 0.5–1.5%
    ep, r = _pstar_ratio(tb, "water", "csda")
    sel = ep >= 10.0
    assert np.all(r[sel] > 1.0) and np.all(r[sel] < 1.02)


def test_energy_partition_across_the_delta_cut(tb) -> None:  # type: ignore[no-untyped-def]
    mp = tables.MASS_MEV["proton"]
    em = tb.em["proton"]
    for m in range(len(tb.media)):
        tc = tb.delta_cut[m]
        for target in (5.0, 50.0, 150.0, 250.0):
            i = int(np.argmin(np.abs(tb.energies - target)))
            e, tmax = tb.energies[i], em["t_max"][m, i]
            if tmax <= tc:
                continue
            etot = e + mp
            b2 = e * (e + 2 * mp) / etot**2
            t = np.logspace(math.log10(tc), math.log10(tmax), 20001)
            f = (1 - b2 * t / tmax + 0.5 * t * t / etot**2) / t**2
            mean_t = np.trapezoid(t * f, t) / np.trapezoid(f, t)
            total = em["s_res"][m, i] + em["x_delta"][m, i] * mean_t
            tol = 5e-3 if tb.media[m] == "air" else 1e-4
            assert total == pytest.approx(em["s_el"][m, i], rel=tol), (tb.media[m], e)


def test_range_table_inverts(tb) -> None:  # type: ignore[no-untyped-def]
    e = tb.energies
    for m in range(len(tb.media)):
        r = tb.em["proton"]["range"][m]
        assert np.all(np.diff(r) > 0)
        back = np.exp(np.interp(r, r, np.log(e)))
        assert np.allclose(back, e, rtol=1e-9)


def test_event_bank_conserves_energy_baryons_and_charge(tb) -> None:  # type: ignore[no-untyped-def]
    bank = tb.events
    assert bank is not None
    natural = {1: (1, 2), 6: (12, 13), 7: (14, 15), 8: (16, 17, 18), 11: (23,), 12: (24, 25, 26), 13: (27,),
               15: (31,), 16: (32, 33, 34, 36), 17: (35, 37), 18: (36, 38, 40), 19: (39, 40, 41),
               20: (40, 42, 43, 44, 46, 48),
               22: (46, 47, 48, 49, 50), 26: (54, 56, 57, 58), 30: (64, 66, 67, 68, 70)}  # fmt: skip
    codes_az = {0: (0, 0), 1: (0, -1), 2: (0, 1), 3: (1, 0), 4: (1, 1), 5: (2, 1), 6: (3, 1), 7: (3, 2), 8: (4, 2)}
    for iz, z in enumerate(bank.elements):
        for je, e in enumerate(bank.energies):
            first, count = bank.block[iz, 1, je]
            for i in range(first, first + count):  # 彈性：入射粒子 ＋ 反衝 ＋ 就地 ＝ E
                loc, sec = bank.event(i)
                assert float(sec[:, 1].sum()) + loc == pytest.approx(e, rel=2e-3, abs=1e-4), (z, e)
            first, count = bank.block[iz, 0, je]
            bad = 0
            for i in range(first, first + count):
                _, sec = bank.event(i)
                a = z_sum = 0
                for code, _, _, _, aa, zz in sec:
                    if int(code) in codes_az:
                        da, dz = codes_az[int(code)]
                    else:
                        da, dz = int(round(aa)), int(round(zz))
                    a += da
                    z_sum += dz
                if z_sum != z + 1 or (a - 1) not in natural[z]:
                    bad += 1
            assert bad <= max(1, 0.001 * count), (z, e, bad, count)


def test_msc_strength_is_of_highland_order(tb) -> None:  # type: ignore[no-untyped-def]
    m = tb.media.index("water")
    raw = tables._parse(__import__("pathlib").Path(tb.info["path"]) / "tables.txt")
    i = int(np.argmin(np.abs(tb.energies - 150.0)))
    inv_l1 = tables.msc_total_inv_l1(raw["water"], i)
    e = tb.energies[i]
    mp = tables.MASS_MEV["proton"]
    pv = e * (e + 2 * mp) / (e + mp)
    theta2_per_mm = (13.6 / pv) ** 2 / 360.8  # Rossi（Highland 不含對數修正），投影角平方每 mm
    assert inv_l1 == pytest.approx(theta2_per_mm, rel=0.25)
    assert tb.msc["inv_l1"][m, i] < inv_l1  # 軟碰撞只是一部分
