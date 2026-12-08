"""質子病人引擎的驗證（GPU，小統計量）：

* **單一 spot**：計畫的路徑（CT → 射束網格、spot 表、MU → 質子數、換回劑量網格）對同一支鉛筆束直接在水假體裡跑
  `gpu.simulate` —— 積分深度劑量（IDD）的形狀、R80、絕對值一致。
* **range shifter**：30、57 mm WET 的 range shifter 讓 R80 往前移那麼多水等效深度（1 mm 網格 ±0.3 mm）；
  板子的質量厚度不受網格量化影響。
* **機架、治療床的角度**：Bragg 峰落在預期的方向（HFS：機架 0° 往後、90° 從病人左邊進、couch 90° 沿頭腳方向）。
* **LETd 的定義**：水中（單位密度）跟介質中的 LETd 在水裡一樣、在骨裡差骨的阻擋本領比。
* **驗證 CT**：API 上算在驗證 CT（肺變成水，G270 的射程短約 56 mm）→ 靶區一側劑量不足 → 觸發範本會抓到。

物理表在 Geant4 容器裡產生（第一次約 7 分鐘），所有測試共用 `$TMPDIR/rtgaia-proton-cache`。沒有 GPU 就略過。
"""

from __future__ import annotations

import json
import math
import tempfile
import time
from pathlib import Path

import numpy as np
import pytest
from rtgaia_dosecalc import gpumc
from rtgaia_dosecalc.ct_calibration import builtin_calibration
from rtgaia_dosecalc.delivery import Delivery, bld_to_lps
from rtgaia_dosecalc.engines import topas
from rtgaia_dosecalc.package import CalcInput
from rtgaia_dosecalc.physval.model import Physics
from rtgaia_dosecalc.proton import beam_model as pbm
from rtgaia_dosecalc.proton import plan_dose
from rtgaia_dosecalc.proton.ion_plan import EnergyLayer, IonBeam, IonDelivery
from rtgaia_dosecalc.proton.patient import patient_media, patient_phantom
from rtgaia_geom import Grid

_GPU = gpumc.status()
_TOPAS = topas.status()
pytestmark = pytest.mark.skipif(not (_GPU["ready"] and _TOPAS["ready"]),
                                reason=f"GPU 不能用：{_GPU.get('reason') or _TOPAS.get('reason')}")  # fmt: skip
IDENT = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
MU = 10.0
HISTORIES = 200_000


def shared_cache() -> Path:
    """物理表的共用快取（內容雜湊當鍵，不同測試、不同次執行都能共用）。"""
    p = Path(tempfile.gettempdir()) / "rtgaia-proton-cache"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _workdir(tmp: Path) -> Path:
    """`plan_dose.run` 的工作目錄：它在上兩層找 `proton/`（物理表）→ 指到共用快取。"""
    tmp.mkdir(parents=True, exist_ok=True)
    (tmp / "proton").symlink_to(shared_cache())
    return tmp / "job" / "out"


@pytest.fixture(scope="module")
def model() -> pbm.ProtonBeamModel:
    entry, _why = pbm.model_for()
    assert entry is not None
    return pbm.ProtonBeamModel.from_json(json.dumps(entry["params"]))


@pytest.fixture(scope="module")
def prep():  # type: ignore[no-untyped-def]
    from rtgaia_dosecalc.proton import gpu

    return gpu.prepare(patient_media(), shared_cache())


def _box_ct(half: tuple[float, float, float], water: tuple[tuple[float, float], ...], spacing: float = 2.0,
            hu_of=None) -> tuple[np.ndarray, Grid]:  # type: ignore[no-untyped-def]  # fmt: skip
    """CT：網格 ±half（mm），`water` 範圍裡 HU 0（`hu_of(x, y, z)` 可以改），外面空氣。"""
    n = [int(round(2 * h / spacing)) for h in half]
    origin = tuple(-h + spacing / 2 for h in half)
    g = Grid(size=tuple(n), spacing=(spacing,) * 3, origin=origin, direction=IDENT, frame_of_reference_uid="W")  # type: ignore[arg-type]
    z, y, x = np.meshgrid(*(origin[a] + spacing * np.arange(n[a]) for a in (2, 1, 0)), indexing="ij")
    inside = np.ones(x.shape, dtype=bool)
    for (lo, hi), c in zip(water, (x, y, z), strict=True):
        inside &= (c >= lo) & (c <= hi)
    hu = np.where(inside, 0.0, -1000.0)
    if hu_of is not None:
        hu = np.where(inside, hu_of(x, y, z), hu)
    return hu.astype(np.float32), g


def _plan(energy: float, gantry: float = 0.0, couch: float = 0.0, rs: dict | None = None) -> IonDelivery:  # type: ignore[type-arg]
    lay = EnergyLayer(nominal_mev=energy, positions_mm=[[0.0, 0.0]], meterset=[MU], range_shifter=rs)
    beam = IonBeam(number=1, name="B1", radiation_type="PROTON", machine="SYNTH-PBS", unit="MU", beam_meterset=MU,
                   final_weight=MU, virtual_sad_mm=(2000.0, 1800.0), isocenter_lps=(0.0, 0.0, 0.0),
                   patient_position="HFS", gantry_deg=gantry, collimator_deg=0.0, couch_deg=couch,
                   layers=[lay])  # fmt: skip
    return IonDelivery(beams=[beam], fractions=1, plan_label="VAL")


def _run(tmp: Path, hu: np.ndarray, grid: Grid, plan: IonDelivery, voxel: float = 1.0) -> np.ndarray:
    entry, _ = pbm.model_for()
    assert entry is not None
    inp = CalcInput(engine="proton", delivery=Delivery([], fractions=plan.fractions), ct_hu=hu, ct_grid=grid,
                    dose_grid=grid, calibration=builtin_calibration(), beam_model=entry,
                    options={"ion_delivery": plan.to_wire(), "histories": HISTORIES, "calc_spacing_mm": voxel,
                             "rbe": 1.0, "dose_quantity": "to water", "seed": 3})  # fmt: skip
    res = plan_dose.run(inp, _workdir(tmp), lambda *a: None)
    assert res.info["dose_type"] == "PHYSICAL"
    return np.nan_to_num(res.dose_gy)


def _r80(depth: np.ndarray, idd: np.ndarray) -> float:
    """遠端 80%：最大值之後第一個掉到 80% 的位置（線性內插）。"""
    k = int(np.argmax(idd))
    lim = 0.8 * idd[k]
    for i in range(k, len(idd) - 1):
        if idd[i] >= lim > idd[i + 1]:
            return float(depth[i] + (idd[i] - lim) / (idd[i] - idd[i + 1]) * (depth[i + 1] - depth[i]))
    raise AssertionError("no distal fall-off")


def test_single_spot_matches_the_reference_simulation(tmp_path: Path, model, prep) -> None:  # type: ignore[no-untyped-def]
    """計畫路徑 vs 直接模擬：同一支 120 MeV 鉛筆束、同一個材質（HU 0 的水）。IDD 形狀與 R80 一樣（< 0.3 mm）、
    絕對值（MU × 每 MU 質子數）一樣（< 2%）。"""
    from rtgaia_dosecalc.proton import gpu

    hu, g = _box_ct((60.0, 150.0, 60.0), ((-50, 50), (-80, 140), (-50, 50)), spacing=1.0)
    dose = _run(tmp_path, hu, g, _plan(120.0))
    # 機架 0°（HFS）：射束往 +y（前 → 後）；水面在 y ＝ −80
    y = g.origin[1] + np.arange(g.size[1]) * g.spacing[1]
    idd_plan = dose.sum(axis=(0, 2)) * g.spacing[0] * g.spacing[2]  # Gy·mm²
    depth_plan = y + 80.0
    # 直接模擬：前表面上的鉛筆束（光學與能量照射束模型移到表面），同一個材質的水箱
    src = model.source_at(120.0, -80.0)  # 水面在等中心上游 80 mm
    nz = 220
    water_hu = np.zeros((nz, 100, 100), dtype=np.float32)
    ph, _ = patient_phantom(water_hu, builtin_calibration(), (1.0, 1.0, 1.0), patient_media())
    r = gpu.simulate(prep, ph, src, Physics("full", neutrons="kill"), HISTORIES, 11, batches=10, let_in_water=True)
    protons = MU * model.interpolate(120.0).protons_per_mu
    idd_ref = (r.dose_to_water_gy(ph) * protons).sum(axis=(1, 2)) * 1.0
    depth_ref = (np.arange(nz) + 0.5) * 1.0
    r80_plan, r80_ref = _r80(depth_plan, idd_plan), _r80(depth_ref, idd_ref)
    assert abs(r80_plan - r80_ref) < 0.3, (r80_plan, r80_ref)
    assert 100.0 < r80_ref < 112.0, "120 MeV 在水中的射程約 10.6 cm"
    plateau = (depth_ref > 10) & (depth_ref < 60)
    on_plan = np.interp(depth_ref[plateau], depth_plan, idd_plan)
    ratio = float(np.median(on_plan / idd_ref[plateau]))
    assert abs(ratio - 1.0) < 0.02, ratio
    peak_ratio = float(idd_plan.max() / idd_ref.max())
    assert abs(peak_ratio - 1.0) < 0.03, peak_ratio


@pytest.mark.parametrize(("wet", "distance"), [(30.0, 233.3), (57.0, 250.0)])
def test_range_shifter_pulls_back_r80_by_its_wet(tmp_path: Path, prep, wet: float, distance: float) -> None:  # type: ignore[no-untyped-def]
    """range shifter（PMMA，實體厚度用跟輸運同一個表換、板子的面不在體素邊界上照比例縮密度）：R80 往前移的量 ＝
    同一個 WET 換成假體材質（HU 0 是 CT 曲線的軟組織，不是水）的厚度（同一個表的 CSDA 射程差），1 mm 網格 ±0.3 mm。
    板子的位置故意不對齊網格（233.3 mm）。"""
    from rtgaia_dosecalc.proton.patient import slab_thickness_mm

    hu, g = _box_ct((50.0, 150.0, 50.0), ((-40, 40), (-80, 140), (-40, 40)), spacing=1.0)
    open_ = _run(tmp_path / "a", hu, g, _plan(150.0))
    rs = {"id": f"RS{int(wet)}", "setting": "IN", "isocenter_distance_mm": distance, "wet_mm": wet}
    shifted = _run(tmp_path / "b", hu, g, _plan(150.0, rs=rs))
    y = g.origin[1] + np.arange(g.size[1]) * g.spacing[1]
    r_open = _r80(y, open_.sum(axis=(0, 2)))
    r_rs = _r80(y, shifted.sum(axis=(0, 2)))
    ph, _ = patient_phantom(np.zeros((1, 1, 1), dtype=np.float32), builtin_calibration(), (1.0, 1.0, 1.0),
                            patient_media())  # fmt: skip
    tissue, rho = ph.media[int(ph.index[0, 0, 0])].name, float(ph.density()[0, 0, 0])
    expected = slab_thickness_mm(prep.tb, tissue, rho, wet, 150.0)
    assert abs((r_open - r_rs) - expected) < 0.3, (r_open, r_rs, expected)


def test_range_shifter_slab_keeps_its_mass_thickness_on_any_grid() -> None:
    """板子的面落在體素中間：邊上的體素照蓋到的比例縮密度，質量厚度（∑ρ·dz）跟板子一樣（網格 1、2、3 mm）。"""
    from rtgaia_dosecalc.electron_plan import BeamGrid
    from rtgaia_dosecalc.proton.patient import IMPLANT_BASE

    media = patient_media()
    for dz in (1.0, 2.0, 3.0):
        nz = int(120 / dz)
        mat = np.zeros((nz, 2, 2), dtype=np.uint8)
        rho = np.full((nz, 2, 2), 0.0012, dtype=np.float32)
        bg = BeamGrid(mat, rho, (dz, dz, dz), (-dz, -dz, 0.0), -300.0, np.eye(3), np.zeros(3), 0.0, (dz, dz), None)
        slab = (-277.3, -228.4)
        ph = plan_dose.phantom_for(bg, [slab], {"id": "RS", "wet_mm": 57.0}, media, slab)
        dens = ph.density()[:, 0, 0]
        pmma = ph.index[:, 0, 0] >= IMPLANT_BASE
        assert float((dens[pmma]).sum() * dz) == pytest.approx(1.19 * (slab[1] - slab[0]), rel=1e-5), dz
        assert pmma.sum() <= (slab[1] - slab[0]) / dz + 2


def _centroid(dose: np.ndarray, g: Grid) -> np.ndarray:
    hi = dose >= 0.5 * dose.max()
    k, j, i = np.nonzero(hi)
    w = dose[hi]
    pts = g.index_to_world(np.stack([i, j, k], axis=1).astype(np.float64))
    return (pts * w[:, None]).sum(axis=0) / w.sum()


@pytest.mark.parametrize(("gantry", "couch", "direction"), [
    (0.0, 0.0, (0, 1, 0)), (90.0, 0.0, (-1, 0, 0)), (180.0, 0.0, (0, -1, 0)), (270.0, 0.0, (1, 0, 0)),
    (90.0, 90.0, (0, 0, 1)),
])  # fmt: skip
def test_gantry_and_couch_put_the_bragg_peak_where_expected(tmp_path: Path, gantry: float, couch: float,
                                                           direction: tuple[int, int, int]) -> None:  # fmt: skip
    """水立方（±100 mm）、等中心在中心、100 MeV（射程約 77 mm）：高劑量區的重心在射束軸上（< 2 mm）、在等中心上游
    約 25 mm（前表面在上游 100 mm）。方向：HFS 機架 0° 往 +y、90° 往 −x（從病人左邊進）、180° 往 −y、270° 往 +x；
    couch 90° ＋ 機架 90° 沿 +z（往頭）—— 跟光子引擎同一個 `bld_to_lps`。"""
    hu, g = _box_ct((110.0, 110.0, 110.0), ((-100, 100),) * 3, spacing=2.0)
    dose = _run(tmp_path, hu, g, _plan(100.0, gantry, couch), voxel=2.0)
    d = np.asarray(direction, dtype=np.float64)
    beam_dir = -bld_to_lps(gantry, 0.0, couch, "HFS")[:, 2]
    assert np.allclose(beam_dir, d, atol=1e-6), (beam_dir, d)
    c = _centroid(dose, g)
    s = float(c @ d)
    lateral = float(np.linalg.norm(c - s * d))
    assert lateral < 2.0, (c, lateral)
    assert -40.0 < s < -10.0, s


def test_letd_in_water_and_in_medium_differ_by_the_stopping_power_ratio_in_bone(prep, model) -> None:  # type: ignore[no-untyped-def]
    """同一個假體（HU 0 30 mm、骨 20 mm、HU 0）跑兩次：LETd 照單位密度的水（EPTN）與照體素的介質。兩者的比 ＝ 那個
    介質的阻擋本領比（質量阻擋本領比 × 密度，100 MeV 的值）：HU 0（CT 曲線的軟組織，接近水）± 2%、骨 ± 6%。"""
    from rtgaia_dosecalc.proton import gpu
    from rtgaia_dosecalc.proton.patient import spr_per_density

    nz = 150
    hu = np.zeros((nz, 40, 40), dtype=np.float32)
    hu[30:50] = 1200.0
    ph, _ = patient_phantom(hu, builtin_calibration(), (1.0, 1.0, 1.0), patient_media())
    beam = model.source_at(150.0, 0.0)
    phys = Physics("full", neutrons="kill")
    w = gpu.simulate(prep, ph, beam, phys, HISTORIES, 5, batches=10, let_in_water=True)
    m = gpu.simulate(prep, ph, beam, phys, HISTORIES, 5, batches=10, let_in_water=False)
    dose = w.dose_gy(ph)

    def mean_let(r, sl: slice) -> float:  # type: ignore[no-untyped-def]
        d = dose[sl, 15:25, 15:25]
        letd = np.nan_to_num(r.letd[sl, 15:25, 15:25])
        return float((letd * d).sum() / d.sum())

    def spr(z: int) -> float:
        k = int(ph.index[z, 20, 20])
        return float(spr_per_density(prep.tb, [ph.media[k]])[0] * ph.density()[z, 20, 20])

    water_ratio = mean_let(m, slice(5, 25)) / mean_let(w, slice(5, 25))
    bone_ratio = mean_let(m, slice(33, 47)) / mean_let(w, slice(33, 47))
    assert abs(spr(10) - 1.0) < 0.06 and spr(40) > 1.3, "HU 0 接近水、HU 1200 是骨"
    assert abs(water_ratio / spr(10) - 1.0) < 0.02, (water_ratio, spr(10))
    assert abs(bone_ratio / spr(40) - 1.0) < 0.06, (bone_ratio, spr(40))
    assert bone_ratio > 1.25 * water_ratio


def _wait(s, base: str, job_id: str, timeout: float) -> dict:  # type: ignore[no-untyped-def]
    deadline = time.time() + timeout
    while True:
        row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            return row
        assert time.time() < deadline, row
        time.sleep(1.0)


def test_verification_ct_recalculation_and_triggers(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """整個流程（質子 GPU 引擎、最少的歷史數）：計畫 CT 與驗證 CT 各算一次 → 載入（Gy(RBE)、LETd 圖）→ LET 統計
    → 觸發（Emory：CTV D95 降 > 2.6%）。驗證 CT 的肺變成水：G270 的射程短約 56 mm，PTV 的 D95 降一成多
    （GPU 上 400k 個質子：−13.6%）。"""
    from rtgaia_testbe import Session
    from rtgaia_testbe.fixtures import synth_plan

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    (tmp_path / "data" / "dosecalc").mkdir(parents=True)
    (tmp_path / "data" / "dosecalc" / "proton").symlink_to(shared_cache())
    case = synth_plan.build(tmp_path / "case", ion=True)
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"], e["verification_ct_series_instance_uid"]],
           "plan_uids": [e["ion_plan_series_instance_uid"]], "dose_uids": [e["ion_tps_dose_series_instance_uid"]],
           "structure_set_uids": [e["rtstruct_series_instance_uid"]]}  # fmt: skip
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        vct = next(x["contentRef"] for x in s.state["layers"]
                   if x["kind"] == "image" and "verification" in str(x.get("label") or "").lower())  # fmt: skip
        body = {"plan_sop_uid": e["ion_plan_sop_instance_uid"], "engine": "proton", "histories": 400_000,
                "grid": "ct", "calc_spacing_mm": 3}  # fmt: skip
        nominal = s._post(base, body)
        assert _wait(s, base, nominal["job_id"], 900)["status"] == "done"
        verif = s._post(base, {**body, "image_series_id": vct})
        assert _wait(s, base, verif["job_id"], 900)["status"] == "done"
        loaded = s._post(f"{base}/{verif['job_id']}/load", {})["results"]
        assert loaded[0]["dose_type"] == "EFFECTIVE" and any(r["quantity"] == "letd" for r in loaded)
        st = s._post(f"{base}/{verif['job_id']}/let-stats", {})
        ptv = next(r for r in st["structures"] if r["name"] == "PTV_60")
        assert 1.0 < ptv["letd_mean"] < 8.0 and ptv["letd_l2"] >= ptv["letd_median"]
        ev = s._post(f"{base}/{verif['job_id']}/triggers", {"template_id": "emory-vct-2022"})
        assert ev["reference"]["job_id"] == nominal["job_id"] and ev["method"] == "rigid"
        row = next(r for r in ev["results"] if r["name"] == "PTV_60")
        assert row["change_pct"] is not None and row["change_pct"] < -8.0, row
        assert row["status"] == "trigger" and ev["overall"] == "replan"
        assert not math.isnan(row["verification"])
        # UF：高風險靶區 D99 降 > 3% → 審查（沒有 CTV：PTV 當靶區，名稱推不出風險 → 高風險）
        uf = s._post(f"{base}/{verif['job_id']}/triggers", {"template_id": "uf-hn-cbct-2023"})
        assert uf["overall"] == "review", uf["results"]
