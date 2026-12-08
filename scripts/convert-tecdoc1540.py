"""把 IAEA-TECDOC-1540 光碟裡的 Excel（輸出因子、12 個測例的量測點）轉成 JSON。

    uv run --no-project --with xlrd python scripts/convert-tecdoc1540.py [資料目錄]

資料目錄預設是 `.rtgaia/validation-data`；讀 `tecdoc1540/CD_ROM_TECDOC_1540.zip`，寫 `tecdoc1540/derived/`：
* `output_factors_XXMV.json`：水中 5 cm 深的 Sc,p（X × Y 長方形射野，相對 10 × 10）
* `tests_XXMV.json`：每個測例的量測點（深度 cm、離軸 cm、劑量；相對 10 × 10 參考射野 dmax ＝ 100）

`xlrd` 只有這支腳本用（光碟是舊的 .xls），不是產品的相依套件。
"""

from __future__ import annotations

import io
import json
import re
import sys
import zipfile
from pathlib import Path

import xlrd

ENERGIES = {6: "06", 10: "10", 18: "18"}
TEST_ID = re.compile(r"^\s*(?:Test\s*)?(\d+\.?[a-z]?)\b", re.IGNORECASE)


def _cells(sheet: xlrd.sheet.Sheet, r: int) -> list[object]:
    return list(sheet.row_values(r)) if r < sheet.nrows else []


def output_factors(book: xlrd.book.Book) -> dict[str, object]:
    """`XxxX_ofme.xls` 的第一張表：標題列含 "waterphantom"，下面是 Y 的射野、再下面每列「X, 值…」。"""
    s = book.sheet_by_index(0)
    title_row = next(r for r in range(s.nrows) if "waterphantom" in str(s.cell_value(r, 0)).lower())
    head_row = next(r for r in range(title_row, s.nrows) if str(s.cell_value(r, 0)).strip().upper() == "X")
    ys = {k: v for k, v in enumerate(_cells(s, head_row)) if k > 0 and isinstance(v, float)}  # 欄 → Y 射野 cm
    rows = []
    for r in range(head_row + 1, s.nrows):
        c = _cells(s, r)
        if not c or not isinstance(c[0], float):
            if rows:
                break
            continue
        for k, y in ys.items():
            v = c[k] if k < len(c) else ""
            if isinstance(v, float):
                rows.append([c[0] * 10, y * 10, round(v, 5)])
    return {
        "title": str(s.cell_value(title_row, 0)).strip(),
        "columns": ["field_x_mm", "field_y_mm", "scp"],
        "rows": rows,
    }


def tests(book: xlrd.book.Book) -> list[dict[str, object]]:
    """測例表的「Data」：測例標題在第一欄（「Test 1a  5x5」、「10a Missing Tissue 10 x 10」…），接著一列含
    「Off-axis=」（後一格是離軸 cm；該組的量測值在「Off-axis=」前一欄），再隔兩列標題是深度列（數字或 "d_max"）。"""
    s = book.sheet_by_name("Data")
    out: list[dict[str, object]] = []
    titles: list[str] = []
    r = 0
    while r < s.nrows:
        c = _cells(s, r)
        offs = [(k - 1, c[k + 1]) for k in range(len(c) - 1) if str(c[k]).strip().lower() == "off-axis="]
        if not offs:
            first = str(c[0]).strip() if c else ""
            if first and not isinstance(c[0], float) and first.lower() not in ("d_max",):
                if not first.lower().startswith(("measured", "depth", "mean", "st. dev", "conf", "open field")):
                    titles.append(first)
            r += 1
            continue
        label = str(c[0]).strip() if c and not str(c[0]).strip().lower().startswith("off-axis") else ""
        points = []
        rr = r + 1
        while rr < s.nrows:
            d = _cells(s, rr)
            depth = d[0] if d else ""
            is_depth = isinstance(depth, float) or str(depth).strip().lower() == "d_max"
            if not is_depth:
                if points:
                    break
                rr += 1
                continue
            for col, off in offs:
                v = d[col] if col < len(d) else ""
                if isinstance(v, float) and isinstance(off, float):
                    points.append({"depth_cm": depth if isinstance(depth, float) else "d_max", "off_axis_cm": off,
                                   "measured": v})  # fmt: skip
            rr += 1
        title = next((t for t in reversed(titles) if TEST_ID.match(t)), "")
        m = TEST_ID.match(title)
        out.append({"title": title, "id": m.group(1) if m else title, "label": label, "points": points})
        r = rr
    return out


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parents[1] / ".rtgaia" / "validation-data"
    src = root / "tecdoc1540" / "CD_ROM_TECDOC_1540.zip"
    dst = root / "tecdoc1540" / "derived"
    dst.mkdir(parents=True, exist_ok=True)
    outer = zipfile.ZipFile(src)
    tests_zip = zipfile.ZipFile(io.BytesIO(outer.read("IAEA_test data_package.ZIP")))
    for energy, tag in ENERGIES.items():
        pack = zipfile.ZipFile(io.BytesIO(outer.read(f"IAEApack{tag}MV.zip")))
        name = next(n for n in pack.namelist() if n.lower().endswith(f"x{tag}_ofme.xls"))
        of = output_factors(xlrd.open_workbook(file_contents=pack.read(name)))
        (dst / f"output_factors_{tag}MV.json").write_text(json.dumps(of, indent=1), encoding="utf-8")
        cases = []
        for part in ("1-9", "10-12"):
            fname = next(n for n in tests_zip.namelist() if n.endswith(f"IAEAtest_{part}_{tag}MV_V2.xls"))
            cases += tests(xlrd.open_workbook(file_contents=tests_zip.read(fname)))
        (dst / f"tests_{tag}MV.json").write_text(json.dumps(cases, indent=1), encoding="utf-8")
        print(f"{energy} MV: {len(of['rows'])} output factors; {len(cases)} test blocks, "
              f"{sum(len(c['points']) for c in cases)} points")  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
