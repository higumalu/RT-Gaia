"""公開基準題的讀取器（ICCR 2000、IAEA-TECDOC-1540）—— 純 Python 的部分。

基準題的資料不在 repo 裡（`.rtgaia/validation-data`，或環境變數 `RTGAIA_VALIDATION_DATA`）：缺檔的測試略過。
GPU 對 ICCR 參考解的比對在 `test_benchmarks_iccr2000.py`。
"""

from __future__ import annotations

import pytest
from rtgaia_dosecalc import beam_data
from rtgaia_dosecalc.benchmarks import iccr2000, tecdoc1540

ENSRC = """NRC spectrum test
  3,   0.00000, 0
 1.000E+00,  2.0E-01
 2.000E+00,  5.0E-01
 4.000E+00,  3.0E-01
"""

HLX = """"!!DVC","u06"
"!!WEDID","NONE"
"!!SSD",100.0
"!!FLDSIZE",10.0,10.0
"!!COLLANG",90
"!!XYZSTART",0.00,-7.00,0.50
"!!",
"!!cm","dose","x","y","z"
  -1.00,   5.10,      0.00,     -1.00,      0.50
   0.00,  88.64,      0.00,      0.00,      0.50
   1.00,   6.02,      0.00,      1.00,      0.50
"""


def test_ensrc_splits_each_bin_and_keeps_probabilities() -> None:
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "s.ensrc"
        p.write_text(ENSRC)
        e, w = iccr2000.read_ensrc(p, sub=2)
    assert e == [0.25, 0.75, 1.25, 1.75, 2.5, 3.5]
    assert w == pytest.approx([0.1, 0.1, 0.25, 0.25, 0.15, 0.15])


def test_xvgr_skips_headers() -> None:
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "dd.xvgr"
        p.write_text("@TYPE xydy\n0.1 1.0e-12 1e-14\n0.3 2.0e-12 1e-14\n&\n")
        a = iccr2000.read_xvgr(p)
    assert a.shape == (2, 3) and a[1, 1] == 2.0e-12


def test_hlx_header_and_rows() -> None:
    head, rows = tecdoc1540.read_hlx(HLX)
    assert head["FLDSIZE"] == ["10.0", "10.0"] and head["WEDID"] == ["NONE"]
    assert rows[1] == [0.0, 88.64, 0.0, 0.0, 0.5]


def test_csv_export_round_trips_through_beam_data() -> None:
    ms = [
        {
            "kind": "profile", "unit": "percent",
            "conditions": {"field_mm": "100 x 100", "ssd_mm": 1000.0, "normalization": "dmax", "axis": "x",
                           "depth_mm": 5.0, "note": "X06A100.HLX; collimator 90 deg"},
            "points": [[-10.0, 5.1], [0.0, 88.64], [10.0, 6.02]],
        },
        {
            "kind": "output_factor", "unit": "ratio", "columns": ["field_x_mm", "field_y_mm", "value"],
            "conditions": {"ssd_mm": 1000.0, "depth_mm": 50.0, "reference_field_mm": "100 x 100"},
            "points": [[30.0, 50.0, 0.91], [100.0, 100.0, 1.0]],
        },
    ]  # fmt: skip
    parsed, problems = beam_data.parse_csv(tecdoc1540.to_csv(ms))
    assert problems == []
    a = [beam_data.check_measurement(m)[0] for m in ms]
    b = [beam_data.check_measurement(m)[0] for m in parsed]
    strip = [{k: v for k, v in (m or {}).items() if k != "measurement_id"} for m in a]
    assert strip == [{k: v for k, v in (m or {}).items() if k != "measurement_id"} for m in b]


@pytest.mark.skipif(not tecdoc1540.available(), reason="沒有 TECDOC-1540 光碟（.rtgaia/validation-data/tecdoc1540）")
@pytest.mark.parametrize("energy", [6, 10, 18])
def test_tecdoc1540_datasets_pass_the_beam_data_checks(energy: int) -> None:
    draft, problems = beam_data.check_dataset(tecdoc1540.dataset(energy))
    assert problems == [] and draft is not None
    kinds = [m["kind"] for m in draft["measurements"]]
    assert kinds.count("depth_dose") == 9  # 3–40 cm 開放射野
    assert kinds.count("profile") >= 40
    assert draft["demo"] is True and draft["source"]["kind"] == "literature"
    pdd10 = next(
        m
        for m in draft["measurements"]
        if m["kind"] == "depth_dose" and f"X{energy:02d}P10" in m["conditions"]["note"].upper()
    )
    assert max(v for _x, v in pdd10["points"]) == pytest.approx(100.0, abs=0.5)
