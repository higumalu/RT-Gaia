"""床板與固定裝置的模型庫：WET 估算（Bethe）、檢查、幾何（上表面往重力方向一層一層、rails、移除掃到的床）、API
（清單、管理者新增與刪除、建議位置、放進 CT 變成帶材料覆寫的結構、劑量計算吃得到）。"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_core import support_devices as sd
from rtgaia_dosecalc.ct_calibration import IMPLANT_MATERIALS
from rtgaia_dosecalc.proton.patient import bethe_spr_per_density
from rtgaia_geom import Grid


def test_bethe_spr_matches_known_values() -> None:
    water = bethe_spr_per_density({"H": 0.111894, "O": 0.888106})
    assert water == pytest.approx(1.0, abs=1e-3), "有機物照組織的規則：水 ＝ 78 eV"
    pmma = IMPLANT_MATERIALS["pmma"]
    assert bethe_spr_per_density(pmma["composition"], pmma["mean_ev"]) * 1.19 == pytest.approx(1.165, abs=0.01)
    ti = IMPLANT_MATERIALS["titanium"]
    assert 3.1 < bethe_spr_per_density(ti["composition"]) * 4.51 < 3.3


def test_builtin_devices_and_check() -> None:
    rows = {d["device_id"]: sd.summary(d) for d in sd.builtin_devices()}
    assert all(r["demo"] and r["builtin"] for r in rows.values())
    assert 5.0 < rows["builtin-proton-couch"]["wet_estimated_mm"] < 7.0
    cf = rows["builtin-cf-couch"]
    assert cf["thickness_mm"] == 50.0 and len(cf["rail_wet_estimated_mm"]) == 1
    board = {"name": "Board", "thickness_mm": 4, "material": "carbonfibre"}
    ok, problems = sd.check_device({"name": "Ours", "kind": "board", "width_mm": 300, "wet_measured_mm": 5.4,
                                    "layers": [board]})  # fmt: skip
    assert ok is not None and not problems and ok["layers"][0]["density"] == 1.5
    wood, pmma = [{"thickness_mm": 4, "material": "wood"}], [{"thickness_mm": 4, "material": "pmma"}]
    for bad, msg in (({"name": "", "width_mm": 300, "layers": []}, "名稱"),
                     ({"name": "x", "width_mm": 300, "layers": wood}, "material"),
                     ({"name": "x", "width_mm": 5, "layers": pmma}, "寬")):  # fmt: skip
        dev, problems = sd.check_device(bad)
        assert dev is None and any(msg in p for p in problems), problems


def test_device_geometry_supine_and_prone() -> None:
    g = Grid(size=(40, 30, 4), spacing=(5.0, 2.0, 5.0), origin=(-97.5, -29.0, 0.0),
             direction=(1, 0, 0, 0, 1, 0, 0, 0, 1), frame_of_reference_uid="1.2.3")  # fmt: skip
    dev = {"width_mm": 100.0, "length_mm": None,
           "layers": [{"name": "A", "thickness_mm": 4.0, "material": "carbonfibre", "density": 1.5},
                      {"name": "B", "thickness_mm": 10.0, "material": "pmifoam", "density": 0.05}],
           "rails": [{"offset_mm": 60.0, "width_mm": 10.0, "height_mm": 8.0, "depth_mm": 0.0, "material": "pmma",
                      "density": 1.19}]}  # fmt: skip
    pieces = sd.device_masks(g, dev, "HFS", top_mm=10.0, center_mm=0.0)
    names = [p["name"] for p, _m in pieces]
    assert names == ["A", "B", "Rail 1L", "Rail 1R"]
    y = -29.0 + 2.0 * np.arange(30)
    x = -97.5 + 5.0 * np.arange(40)
    a, b = pieces[0][1], pieces[1][1]
    assert set(y[a[0].any(axis=1)]) == {11.0, 13.0}, "仰臥：上表面 y ＝ 10 往 +y 4 mm"
    assert set(y[b[0].any(axis=1)]) == {15.0, 17.0, 19.0, 21.0, 23.0}
    assert np.abs(x[a[0].any(axis=0)]).max() <= 50.0
    rail_x = x[pieces[2][1][0].any(axis=0)]
    assert rail_x.min() >= 55.0 and rail_x.max() <= 65.0
    prone = sd.device_masks(g, dev, "HFP", top_mm=-10.0, center_mm=0.0)
    assert set(y[prone[0][1][0].any(axis=1)]) == {-11.0, -13.0}, "俯臥：往 −y"
    union = np.logical_or.reduce([m for _p, m in pieces])
    body = np.zeros_like(union)
    body[:, :, 18:22] = True
    rem = sd.removal_mask(g, "HFS", 10.0, union, body)
    assert not (rem & union).any() and not (rem & body).any() and rem[0, -1, 0]
    with pytest.raises(ValueError, match="擺位"):
        sd.device_masks(g, dev, "HFDL", 10.0, 0.0)
    board = {**dev, "length_mm": 12.0, "rails": []}
    by_k = [bool(m.any()) for m in sd.device_masks(g, board, "HFS", 10.0, 0.0, z_center_mm=5.0)[0][1]]
    assert by_k == [True, True, True, False], "z ＝ 0、5、10 在 5 ± 6 mm 裡"


def test_api_insert_couch_into_the_ct(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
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
        devices = {d["device_id"]: d for d in s._get("/api/v1/support-devices")}
        assert {"builtin-cf-couch", "builtin-proton-couch", "builtin-hn-board"} <= set(devices)
        layers = [{"thickness_mm": 3, "material": "carbonfibre"}]
        made = s._post("/api/v1/support-devices", {"name": "Our board", "kind": "board", "width_mm": 300,
                                                   "layers": layers})  # fmt: skip
        assert made["wet_estimated_mm"] > 3.0
        with pytest.raises(RuntimeError, match="BUILTIN"):
            s._delete("/api/v1/support-devices/builtin-cf-couch")
        s._delete(f"/api/v1/support-devices/{made['device_id']}")
        with pytest.raises(RuntimeError, match="BAD_DEVICE"):
            s._post("/api/v1/support-devices", {"name": "x"})
        sug = s._get(f"{api}/support-devices/suggest")
        assert sug["position"] == "HFS" and sug["top_mm"] == pytest.approx(90.0, abs=1.5)
        assert sug["center_mm"] == pytest.approx(0.0, abs=2.0)
        out = s._post(f"{api}/support-devices/insert", {"device_id": "builtin-proton-couch"})
        names = [c["name"] for c in out["created"]]
        assert names[0].endswith("Skin top") and names[1].endswith("Core")
        assert any(n.endswith("Skin bottom") for n in out["empty"]), "CT 只到 y ＝ 119：底層在 CT 外"
        assert "Couch removal" in out["empty"], "床板比 CT 寬、一直到 CT 底：下面沒有要移除的"
        rows = {x["structure_id"]: x for x in s._get(f"{api}/structures")}
        skin = rows[out["created"][0]["structure_id"]]
        assert skin["interpreted_type"] == "SUPPORT"
        assert skin["density_override"]["property"] == "MATERIAL"
        assert skin["density_override"]["material"] == "carbonfibre"
        job = s._post(f"{api}/dosecalc", {"plan_sop_uid": e["plan_sop_instance_uid"], "engine": "pipeline-test",
                                           "grid": "ct"})  # fmt: skip
        mats = {o["material"] for o in job["summary"]["density_overrides"] if o["property"] == "MATERIAL"}
        assert mats == {"carbonfibre", "pmifoam"}
        inp = CalcInput.read(tmp_path / "data" / "dosecalc" / job["job_id"] / "in")
        assert inp.material_override is not None and int((inp.material_override > 0).sum()) > 0
