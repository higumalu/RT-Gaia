"""結構的密度覆寫：RTSTRUCT 的 ROI 物理性質讀進來、匯出時寫回、使用者可以改；劑量計算與逆向計畫在封包前把覆寫區域的
CT 值換成「CT 校正曲線上對應這個密度的 HU」（跟 TPS 的 assigned HU 一樣）。

以前沒讀這些欄位：PROTEAS 的 SRS 計畫（Eclipse）有支撐裝置 1.07、偽影 1.05、牙齒 2.46、咬合器 0.41 的相對電子密度，
TPS 算劑量時用了，我們重算時照原始 CT 算。
"""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pydicom
import pytest
from pydicom.dataset import Dataset
from rtgaia_core.loaders.rtstruct import density_property
from rtgaia_dosecalc import ct_calibration as cc


def _observation(*props: tuple[str, object]) -> Dataset:
    o = Dataset()
    o.ReferencedROINumber = 1
    seq = []
    for name, value in props:
        p = Dataset()
        p.ROIPhysicalProperty = name
        p.ROIPhysicalPropertyValue = value
        seq.append(p)
    o.ROIPhysicalPropertiesSequence = seq
    return o


def test_physical_properties_are_read() -> None:
    got = density_property(_observation(("REL_ELEC_DENSITY", "1.07410016556291")))
    assert got == {"property": "REL_ELEC_DENSITY", "value": pytest.approx(1.0741), "source": "rtstruct"}
    # 不認得的性質跳過、取第一個認得的；值不是正數不算
    got = density_property(_observation(("EFFECTIVE_Z", 7.4), ("MASS_DENSITY", 1.85)))
    assert got is not None and got["property"] == "MASS_DENSITY"
    assert density_property(_observation(("REL_ELEC_DENSITY", 0))) is None
    assert density_property(Dataset()) is None


@pytest.mark.parametrize(("prop", "value"), [("REL_ELEC_DENSITY", 1.0741), ("REL_ELEC_DENSITY", 0.409),
                                             ("MASS_DENSITY", 1.85), ("REL_MASS_DENSITY", 1.2),
                                             ("REL_ELEC_DENSITY", 2.4637)])  # fmt: skip
def test_hu_for_override_round_trips_through_the_curve(prop: str, value: float) -> None:
    """找到的 HU 經過同一條曲線換回去，就是要的密度（相對電子密度看那個 HU 的材質的 Z/A）。"""
    cal = cc.builtin_calibration()
    hu, achieved, clamped = cc.hu_for_override(cal, prop, value)
    assert not clamped and achieved == pytest.approx(value, rel=2e-3)
    conv = cc.convert(cal, np.array([hu], dtype=np.float32))
    rho = float(conv.density[0])
    if prop == "REL_ELEC_DENSITY":
        za = cc.electrons_per_gram(int(conv.material[0])) / cc.electrons_per_gram_water()
        assert rho * za == pytest.approx(value, rel=2e-3)
    else:
        assert rho == pytest.approx(value, rel=2e-3)


def test_hu_for_override_clamps_what_the_curve_cannot_express() -> None:
    cal = cc.builtin_calibration()
    hu, achieved, clamped = cc.hu_for_override(cal, "MASS_DENSITY", 8.3)  # CoCr 合金：比曲線最重的鈦還重
    assert clamped and achieved < 8.3 and hu == pytest.approx(cc.hu_range(cal)[1])


def test_apply_replaces_hu_inside_the_structure() -> None:
    from rtgaia_core import density_overrides
    from rtgaia_geom import Grid

    eye = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    grid = Grid(size=(20, 20, 20), spacing=(2.0, 2.0, 2.0), origin=(0.0, 0.0, 0.0), direction=eye,
                frame_of_reference_uid="1.2.3")  # fmt: skip
    block = np.zeros((4, 4, 4), dtype=np.uint8)
    block[:] = 1
    st = SimpleNamespace(frame_of_reference_uid="1.2.3", offset_ijk=(5, 5, 5), block=block)
    entries = [
        {"structure_id": "couch", "name": "NS_Support", "frame_count": 1, "temporal_group_id": None,
         "density_override": {"property": "REL_ELEC_DENSITY", "value": 1.0741, "source": "rtstruct"}},
        {"structure_id": "plain", "name": "PTV", "frame_count": 1, "temporal_group_id": None, "density_override": None},
    ]  # fmt: skip
    session = SimpleNamespace(
        structure_list=lambda: entries, structure=lambda sid, frame: st,
        mask_grid_for=lambda f: SimpleNamespace(grid=grid), frame_groups=[],
    )  # fmt: skip
    ct = SimpleNamespace(grid=grid, frame_of_reference_uid="1.2.3")
    hu = np.full((20, 20, 20), -1000.0, dtype=np.float32)
    cal = cc.builtin_calibration()
    out, report, material = density_overrides.apply(session, ct, hu, cal)
    assert material is None, "沒有材料覆寫"
    assert hu.min() == -1000.0, "原陣列不動"
    want, _a, _c = cc.hu_for_override(cal, "REL_ELEC_DENSITY", 1.0741)
    assert np.all(out[5:9, 5:9, 5:9] == np.float32(want)) and (out != -1000.0).sum() == 64
    (r,) = report
    assert r["name"] == "NS_Support" and r["voxels"] == 64 and r["clamped"] is False
    assert r["achieved"] == pytest.approx(1.0741, rel=2e-3)


def test_export_writes_the_override_back_and_the_loader_reads_it(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """匯出的 RTSTRUCT 帶回 `ROIPhysicalPropertiesSequence`：TPS 與我們自己再讀回來都看得到同一個覆寫。"""
    from rtgaia_core.loaders.rtstruct import read_rtstruct
    from rtgaia_core.rtstruct import build_rtstruct
    from rtgaia_geom import Grid

    eye = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    g = Grid(size=(16, 16, 8), spacing=(2.0, 2.0, 2.0), origin=(0.0, 0.0, 0.0), direction=eye,
             frame_of_reference_uid="1.2.3.4")  # fmt: skip
    mask = np.zeros((8, 16, 16), dtype=bool)
    mask[2:6, 4:10, 4:10] = True
    dens = {"property": "REL_ELEC_DENSITY", "value": 2.46, "source": "user"}
    rs = build_rtstruct(
        structures=[{"structure_id": "t", "name": "Teeth", "color_rgb": [255, 255, 0], "mask_dense": mask,
                     "density_override": dens},
                    {"structure_id": "p", "name": "PTV", "color_rgb": [255, 0, 0], "mask_dense": mask}],
        grid=g, series_uid="1.2.3.5", study_uid="1.2.3.6", frame_of_reference_uid="1.2.3.4",
    )  # fmt: skip
    obs = {int(o.ReferencedROINumber): o for o in rs.RTROIObservationsSequence}
    (pp,) = obs[1].ROIPhysicalPropertiesSequence
    assert pp.ROIPhysicalProperty == "REL_ELEC_DENSITY" and float(pp.ROIPhysicalPropertyValue) == pytest.approx(2.46)
    assert "ROIPhysicalPropertiesSequence" not in obs[2]
    path = tmp_path / "rs.dcm"
    rs.save_as(path, enforce_file_format=True)
    loaded = {s.name: s for s in read_rtstruct(path, g)}
    assert loaded["Teeth"].density_override == {"property": "REL_ELEC_DENSITY", "value": pytest.approx(2.46),
                                                "source": "rtstruct"}  # fmt: skip
    assert loaded["PTV"].density_override is None


def test_api_override_set_cleared_and_used_by_dose_calc(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_testbe import Session
    from rtgaia_testbe.fixtures import synth_plan

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    case = synth_plan.build(tmp_path / "case")
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["plan_series_instance_uid"]]}
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        api = f"/api/v1/studies/{s.study_id}"
        bolus = {"property": "MASS_DENSITY", "value": 1.03}
        made = s._post(f"{api}/structures", {"name": "Bolus", "color_rgb": [0, 200, 0], "density_override": bolus})
        sid = made["structure_id"]
        row = next(x for x in s._get(f"{api}/structures") if x["structure_id"] == sid)
        assert row["density_override"] == {"property": "MASS_DENSITY", "value": 1.03, "source": "user"}
        with pytest.raises(RuntimeError, match="BAD_DENSITY_OVERRIDE"):
            s._patch(f"/api/v1/structures/{sid}", {"density_override": {"property": "HU", "value": 100}})
        with pytest.raises(RuntimeError, match="BAD_DENSITY_OVERRIDE"):
            s._patch(f"/api/v1/structures/{sid}", {"density_override": {"property": "MASS_DENSITY", "value": 300}})
        # 畫進一塊（閾值：CT 裡所有 > −500 HU 的體素）→ 劑量計算的摘要列出它、蓋到的體素數
        s._post(f"/api/v1/structures/{sid}/postprocess", {"op": "threshold", "params": {"hu_range": [-500, 3000]}})
        job = s._post(f"{api}/dosecalc", {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test",
                                           "grid": "ct"})  # fmt: skip
        (ov,) = job["summary"]["density_overrides"]
        assert ov["name"] == "Bolus" and ov["voxels"] > 0 and ov["achieved"] == pytest.approx(1.03, rel=2e-3)
        off = s._post(f"{api}/dosecalc", {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test",
                                           "grid": "ct", "density_overrides": False})  # fmt: skip
        assert off["summary"]["density_overrides"] == [] and off["summary"]["density_overrides_enabled"] is False
        s._patch(f"/api/v1/structures/{sid}", {"density_override": None})
        row = next(x for x in s._get(f"{api}/structures") if x["structure_id"] == sid)
        assert row["density_override"] is None


def test_plan_with_bolus_needs_a_bolus_structure_with_a_density(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """bolus 是病人模型的一部分：沒有 BOLUS 結構、或它沒有密度 → 拒算並說明；有密度就照它算（摘要列出來）。"""
    from rtgaia_testbe import Session
    from rtgaia_testbe.fixtures import synth_plan

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    case = synth_plan.build(tmp_path / "case")
    e = case.expected
    rp = next(p for p in case.root.rglob("*.dcm") if pydicom.dcmread(p, stop_before_pixels=True).Modality == "RTPLAN")
    ds = pydicom.dcmread(rp)
    ap = next(b for b in ds.BeamSequence if b.BeamName == "AP")
    ref = Dataset()
    ref.ReferencedROINumber = 99
    ap.NumberOfBoli = 1
    ap.ReferencedBolusSequence = [ref]
    ds.save_as(rp)
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["plan_series_instance_uid"]]}
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        api = f"/api/v1/studies/{s.study_id}"
        body = {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test", "grid": "ct"}
        with pytest.raises(RuntimeError, match="BOLUS_MISSING"):
            s._post(f"{api}/dosecalc", body)
        bolus = {"name": "Bolus5mm", "color_rgb": [0, 200, 200], "interpreted_type": "BOLUS"}
        made = s._post(f"{api}/structures", bolus)
        with pytest.raises(RuntimeError, match="BOLUS_DENSITY"):
            s._post(f"{api}/dosecalc", body)
        s._patch(f"/api/v1/structures/{made['structure_id']}",
                 {"density_override": {"property": "MASS_DENSITY", "value": 1.03}})  # fmt: skip
        job = s._post(f"{api}/dosecalc", body)
        assert job["summary"]["bolus"] == ["Bolus5mm"]
        with pytest.raises(RuntimeError, match="BOLUS_DENSITY"):
            s._post(f"{api}/dosecalc", {**body, "density_overrides": False})


# ── 材料覆寫（植入物）────────────────────────────────────────────────────────────


def test_material_override_apply_and_conversion() -> None:
    """材料覆寫不改 HU，另外回 CT 網格上的代號 ＋ 1 與密度；`with_material_override` 把那些體素換成引擎表裡的植入物
    材質（光子：水之後；質子：Schneider 之後）。"""
    from rtgaia_core import density_overrides
    from rtgaia_dosecalc.gpumc import tables
    from rtgaia_dosecalc.proton import patient
    from rtgaia_geom import Grid

    eye = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    grid = Grid(size=(10, 10, 10), spacing=(2.0, 2.0, 2.0), origin=(0.0, 0.0, 0.0), direction=eye,
                frame_of_reference_uid="1.2.3")  # fmt: skip
    block = np.ones((2, 2, 2), dtype=np.uint8)
    st = SimpleNamespace(frame_of_reference_uid="1.2.3", offset_ijk=(4, 4, 4), block=block)
    steel = {"property": "MATERIAL", "material": "steel316l", "value": 7.9, "source": "user"}
    entries = [{"structure_id": "rod", "name": "Rod", "frame_count": 1, "temporal_group_id": None,
                "density_override": steel}]  # fmt: skip
    session = SimpleNamespace(structure_list=lambda: entries, structure=lambda sid, frame: st,
                              mask_grid_for=lambda f: SimpleNamespace(grid=grid), frame_groups=[])  # fmt: skip
    ct = SimpleNamespace(grid=grid, frame_of_reference_uid="1.2.3")
    hu = np.zeros((10, 10, 10), dtype=np.float32)
    out, report, material = density_overrides.apply(session, ct, hu, cc.builtin_calibration())
    assert np.all(out == 0.0), "材料覆寫不改 HU"
    (r,) = report
    assert r["property"] == "MATERIAL" and r["material"] == "steel316l" and r["voxels"] == 8 and r["hu"] is None
    assert material is not None
    code, dens = material
    k = cc.IMPLANT_KEYS.index("steel316l")
    assert int(code.max()) == k + 1 and (code > 0).sum() == 8 and float(dens.max()) == pytest.approx(7.9)
    conv = cc.with_material_override(cc.convert(cc.builtin_calibration(), hu), code, dens, tables.IMPLANT_BASE)
    assert int(conv.material[4, 4, 4]) == tables.IMPLANT_BASE + k and conv.density[4, 4, 4] == pytest.approx(7.9)
    assert conv.info["material_override"] == ["steel316l"] and conv.info["material_override_voxels"] == 8
    names = [m[0] for m in tables.materials(tables.PATIENT_EXTRA)]
    assert names[tables.IMPLANT_BASE + k] == "implant_steel316l"
    ph, _info = patient.patient_phantom(hu, cc.builtin_calibration(), (2.0, 2.0, 2.0), material_override=code,
                                        override_density=dens)  # fmt: skip
    assert ph.media[int(ph.index[4, 4, 4])].name == "implant_steel316l" and ph.density()[4, 4, 4] == pytest.approx(7.9)


def test_material_override_round_trips_through_rtstruct(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """匯出寫質量密度 ＋ 元素組成（ELEM_FRACTION）；讀回來組成對得上材料表 → 同一個材料覆寫。組成對不上的只留密度。"""
    from rtgaia_core.loaders.rtstruct import read_rtstruct
    from rtgaia_core.rtstruct import build_rtstruct
    from rtgaia_geom import Grid

    eye = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    g = Grid(size=(16, 16, 8), spacing=(2.0, 2.0, 2.0), origin=(0.0, 0.0, 0.0), direction=eye,
             frame_of_reference_uid="1.2.3.4")  # fmt: skip
    mask = np.zeros((8, 16, 16), dtype=bool)
    mask[2:6, 4:10, 4:10] = True
    dens = {"property": "MATERIAL", "material": "ti6al4v", "value": 4.43, "source": "user"}
    rs = build_rtstruct(structures=[{"structure_id": "t", "name": "Screw", "color_rgb": [200, 200, 200],
                                     "mask_dense": mask, "density_override": dens}],
                        grid=g, series_uid="1.2.3.5", study_uid="1.2.3.6",
                        frame_of_reference_uid="1.2.3.4")  # fmt: skip
    props = {str(p.ROIPhysicalProperty): p for p in rs.RTROIObservationsSequence[0].ROIPhysicalPropertiesSequence}
    assert float(props["MASS_DENSITY"].ROIPhysicalPropertyValue) == pytest.approx(4.43)
    zs = {int(i.ROIElementalCompositionAtomicNumber) for i in props["ELEM_FRACTION"].ROIElementalCompositionSequence}
    assert zs == {22, 13, 23}
    path = tmp_path / "rs.dcm"
    rs.save_as(path, enforce_file_format=True)
    (loaded,) = read_rtstruct(path, g)
    assert loaded.density_override == {"property": "MATERIAL", "material": "ti6al4v", "value": pytest.approx(4.43),
                                       "source": "rtstruct"}  # fmt: skip
    obs = _observation(("MASS_DENSITY", 5.0))
    other = Dataset()
    other.ROIPhysicalProperty = "ELEM_FRACTION"
    other.ROIPhysicalPropertyValue = 1.0
    it = Dataset()
    it.ROIElementalCompositionAtomicNumber = 26
    it.ROIElementalCompositionAtomicMassFraction = 1.0
    other.ROIElementalCompositionSequence = [it]
    obs.ROIPhysicalPropertiesSequence = [*obs.ROIPhysicalPropertiesSequence, other]
    assert density_property(obs)["property"] == "MASS_DENSITY", "純鐵不在材料表：只留密度"  # type: ignore[index]


def test_api_material_override(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """API：材料覆寫的驗證；劑量計算的封包帶材料覆寫的陣列、摘要列出材料；OpenTOPAS 拒算。"""
    from rtgaia_dosecalc.package import CalcInput
    from rtgaia_testbe import Session
    from rtgaia_testbe.fixtures import synth_plan

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RTGAIA_DOSECALC_TEST_ENGINE", "1")
    case = synth_plan.build(tmp_path / "case")
    e = case.expected
    sel = {"image_series_uids": [e["ct_series_instance_uid"]], "plan_uids": [e["plan_series_instance_uid"]]}
    with Session(library_root=str(case.root.parent), user="dr") as s:
        s.load_case(sel, webgl2=False, tier="C")
        api = f"/api/v1/studies/{s.study_id}"
        rod = {"property": "MATERIAL", "material": "cocrmo"}
        made = s._post(f"{api}/structures", {"name": "Rod", "color_rgb": [200, 200, 200], "density_override": rod})
        sid = made["structure_id"]
        row = next(x for x in s._get(f"{api}/structures") if x["structure_id"] == sid)
        want = {"property": "MATERIAL", "material": "cocrmo", "value": 8.3, "source": "user"}
        assert row["density_override"] == want
        for bad in ({"property": "MATERIAL", "material": "unobtainium"},
                    {"property": "MATERIAL", "material": "gold", "value": 40}):  # fmt: skip
            with pytest.raises(RuntimeError, match="BAD_DENSITY_OVERRIDE"):
                s._patch(f"/api/v1/structures/{sid}", {"density_override": bad})
        s._post(f"/api/v1/structures/{sid}/postprocess", {"op": "threshold", "params": {"hu_range": [500, 3000]}})
        job = s._post(f"{api}/dosecalc", {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test",
                                           "grid": "ct"})  # fmt: skip
        (ov,) = job["summary"]["density_overrides"]
        assert ov["property"] == "MATERIAL" and ov["material"] == "cocrmo" and ov["voxels"] > 0
        work = tmp_path / "data" / "dosecalc" / job["job_id"] / "in"
        inp = CalcInput.read(work)
        assert inp.material_override is not None
        assert int(inp.material_override.max()) == cc.IMPLANT_KEYS.index("cocrmo") + 1
        assert float(inp.override_density.max()) == pytest.approx(8.3)  # type: ignore[union-attr]
        from rtgaia_dosecalc.engines import topas

        if topas.status()["ready"]:
            with pytest.raises(RuntimeError, match="MATERIAL_OVERRIDE_NOT_SUPPORTED"):
                s._post(f"{api}/dosecalc", {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "topas"})
