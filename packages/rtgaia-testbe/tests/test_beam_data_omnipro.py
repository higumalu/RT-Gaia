"""IBA OmniPro-Accept ASCII（RFA300 BDS 格式，Technical Note 997-103_TN006）匯入：深度劑量、X／Y 側向分佈、
對角線；楔形與等劑量線略過並說明；一個檔案不只一種射束 → 問題。測試檔是自己產生的（不是廠商的範例）。"""

from __future__ import annotations

import math

import pytest
from rtgaia_dosecalc import beam_data as bd


def _curve(n: int, scan: str, pts: list[tuple[float, float, float, float]], *, fsz=(100, 100), ssd=1000, prd=0,
           energy=6.0, weg=0, cpo=0, mod="RAT", typ="SCN") -> str:  # type: ignore[no-untyped-def]  # fmt: skip
    head = [
        "#", "# RFA300 ASCII Measurement Dump ( BDS format )", "#", f"# Measurement number \t{n}", "#",
        "%VNR 1.0", f"%MOD \t{mod}", f"%TYP \t{typ}", f"%SCN \t{scan}", "%FLD \tION", "%DAT \t10-21-2026",
        "%TIM \t12:00:00", f"%FSZ \t{fsz[0]}\t{fsz[1]}", f"%BMT \tPHO \t{energy:7.1f}", f"%SSD \t{ssd}", "%BUP \t0",
        "%BRD \t1000", "%FSH \t1", "%ASC \t0", f"%WEG \t{weg}", "%GPO \t0", f"%CPO \t{cpo}", "%MEA \t1",
        f"%PRD \t{prd}", f"%PTS \t{len(pts)}",
        f"%STS \t{pts[0][0]:7.1f}\t{pts[0][1]:7.1f}\t{pts[0][2]:7.1f} # Start Scan values in mm ( X , Y , Z )",
        f"%EDS \t{pts[-1][0]:7.1f}\t{pts[-1][1]:7.1f}\t{pts[-1][2]:7.1f} # End Scan values in mm ( X , Y , Z )",
        "! synthetic test data", "#", "#\t  X      Y      Z     Dose", "#",
    ]  # fmt: skip
    rows = [f"= \t{x:7.1f}\t{y:7.1f}\t{z:7.1f}\t{d:7.1f}" for x, y, z, d in pts]
    return "\r\n".join([*head, *rows, ":EOM  # End of Measurement"])


def _file(*curves: str) -> str:
    return "\r\n".join([f":MSR \t{len(curves)}\t # No. of measurement in file", ":SYS BDS 0 # Beam Data Scanner System",
                        *curves, ":EOF # End of File"])  # fmt: skip


def _pdd() -> list[tuple[float, float, float, float]]:
    return [(0.0, 0.0, z, 100.0 * math.exp(-0.0055 * max(z - 15.0, 0.0)) * min(1.0, 0.6 + z / 37.5))
            for z in (0.0, 5.0, 10.0, 15.0, 20.0, 50.0, 100.0, 200.0)]  # fmt: skip


def _profile(axis: str) -> list[tuple[float, float, float, float]]:
    out = []
    for p in range(-80, 81, 10):
        d = 100.0 if abs(p) <= 40 else max(2.0, 100.0 - 4.5 * (abs(p) - 40))
        out.append((float(p), 0.0, 100.0, d) if axis == "x" else (0.0, float(p), 100.0, d))
    return out


def test_detect_and_parse_depth_dose_profiles_and_diagonal() -> None:
    diag = [(p / math.sqrt(2), p / math.sqrt(2), 100.0, 100.0 if abs(p) <= 50 else 10.0) for p in range(-80, 81, 20)]
    text = _file(_curve(1, "DPT", _pdd()), _curve(2, "PRO", _profile("x"), prd=1000),
                 _curve(3, "PRO", _profile("y"), prd=1000), _curve(4, "DIA", diag, prd=1000))  # fmt: skip
    assert bd.is_omnipro(text) and not bd.is_omnipro("# kind: depth_dose\n100, 66")
    raw, problems, info = bd.parse_omnipro(text)
    assert problems == [] and info["curves"] == 4 and info["skipped"] == []
    assert info["beam"] == {"radiation": "photon", "energy": 6.0}
    pdd, px, py, pdia = raw
    assert pdd["kind"] == "depth_dose" and pdd["quantity"] == "pdd"
    assert pdd["conditions"] == {"field_mm": "100 x 100", "ssd_mm": 1000.0, "detector": "ion chamber",
                                 "normalization": "dmax"}  # fmt: skip
    assert [p[0] for p in pdd["points"]] == [0.0, 5.0, 10.0, 15.0, 20.0, 50.0, 100.0, 200.0]
    assert px["kind"] == "profile" and px["conditions"]["axis"] == "x" and px["conditions"]["depth_mm"] == 100.0
    assert px["conditions"]["normalization"] == "central_axis" and px["points"][0] == [-80.0, 2.0]
    assert py["conditions"]["axis"] == "y"
    assert pdia["conditions"]["axis"] == "diagonal"
    assert pdia["points"][0][0] == pytest.approx(-80.0, abs=0.2)
    assert pdia["points"][-1][0] == pytest.approx(80.0, abs=0.2)
    for m in raw:
        rec, p = bd.check_measurement(m)
        assert rec is not None and p == [], p


def test_wedged_and_isodose_curves_are_skipped_with_a_reason_and_collimator_90_swaps_axes() -> None:
    text = _file(_curve(1, "PRO", _profile("x"), prd=1000, weg=30), _curve(2, "UDF", _pdd(), typ="ISO"),
                 _curve(3, "PRO", _profile("x"), prd=1000, cpo=90))  # fmt: skip
    raw, problems, info = bd.parse_omnipro(text)
    assert problems == [] and len(raw) == 1 and raw[0]["conditions"]["axis"] == "y", "准直器 90°：X 掃描是 jaw Y"
    assert len(info["skipped"]) == 2 and "楔形" in info["skipped"][0]


def test_mixed_beams_in_one_file_are_a_problem() -> None:
    _raw, problems, _info = bd.parse_omnipro(_file(_curve(1, "DPT", _pdd()), _curve(2, "DPT", _pdd(), energy=10.0)))
    assert any("不只一種射束" in p for p in problems)


def test_api_parses_an_omnipro_file(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from rtgaia_testbe import Session

    monkeypatch.setenv("RTGAIA_DATA_DIR", str(tmp_path / "data"))
    with Session(library_root=str(tmp_path), user="admin") as s:
        text = _file(_curve(1, "DPT", _pdd()), _curve(2, "PRO", _profile("x"), weg=15))
        r = s._post("/api/v1/beam-data/parse-csv", {"text": text})
        assert r["format"] == "omnipro" and r["ok"] and len(r["measurements"]) == 1
        assert r["beam"]["energy"] == 6.0 and len(r["warnings"]) == 1
