"""IAEA-TECDOC-1540 光碟的量測資料（NCS：Venselaar & Welleweerd 2001，Elekta 6／10／18 MV）→ 射束資料集。

光碟內容（放在 `tecdoc1540/`，原始 zip 不解開也行，`load_pack` 直接讀 zip）：
* `IAEApack06MV.zip`…：`6MV-X/Pdd100/X06Pxx.HLX`（開放射野 PDD，SSD 100，xx ＝ 邊長 cm）、`Ab100/X06Axxn.HLX`
  （cross-plane profile）、`Gt100/X06Gxxn.HLX`（in-plane）、`X06_offi.xls`（輸出因子）。擋塊、star 掃描、SSD 90
  那組不讀。楔形板（Elekta 的 60° 電動楔形，楔形方向 ＝ AB）另外讀：`wedge_data`。
* `IAEA_test data_package.ZIP`：12 個測例的量測點（Excel；`scripts/convert-tecdoc1540.py` 轉成 JSON）。

`.HLX` 是 Nucletron WMS 的 ASCII：`"!!鍵",值…` 的表頭，之後每列「掃描座標 cm, 劑量, x, y, z」。PDD 與 profile
都以同一個射野中心軸的 dmax 為 100（profile 中心點的值就是那個深度的 PDD）。
光碟的條款：只用於驗收測試與比對，不得用於臨床計畫；不再散布 → 不進 repo。
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import numpy as np

from . import validation_data_dir

ENERGIES = {6: "06", 10: "10", 18: "18"}
CITATION = (
    "IAEA-TECDOC-1540 (2007) CD-ROM; data of Venselaar J, Welleweerd H, Radiother Oncol 60 (2001) 203-213 "
    "(Netherlands Commission on Radiation Dosimetry)"
)
LICENCE = "IAEA: for acceptance testing and comparison only; not for clinical treatment planning; no redistribution"
_PDD = re.compile(r"X(\d\d)P(\d\d)\d?\.HLX$", re.IGNORECASE)
BROKEN = ("X10A404.HLX",)
"""光碟裡已知壞掉的檔（40 × 40、20 cm 深的 profile 是 −99 的填充值；Dyk 2011 也提過）。"""
_PROFILE = re.compile(r"X(\d\d)([AG])(\d\d)(\d)\.HLX$", re.IGNORECASE)


def data_dir(root: Path | None = None) -> Path:
    return (root or validation_data_dir()) / "tecdoc1540"


def available(root: Path | None = None) -> bool:
    return (data_dir(root) / "CD_ROM_TECDOC_1540.zip").is_file()


def read_hlx(text: str) -> tuple[dict[str, list[str]], list[list[float]]]:
    """→ (表頭 {鍵: 值…}, 資料列 [掃描座標 cm, 劑量, x, y, z])。"""
    head: dict[str, list[str]] = {}
    rows: list[list[float]] = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('"!!'):
            parts = [p.strip().strip('"') for p in line.split(",")]
            head[parts[0][2:]] = parts[1:]
        elif line:
            try:
                vals = [float(v) for v in line.split(",")]
            except ValueError:
                continue
            if len(vals) >= 5:
                rows.append(vals[:5])
    return head, rows


def _pack(root: Path | None, energy: int) -> zipfile.ZipFile:
    outer = zipfile.ZipFile(data_dir(root) / "CD_ROM_TECDOC_1540.zip")
    inner = outer.read(f"IAEApack{ENERGIES[energy]}MV.zip")
    return zipfile.ZipFile(io.BytesIO(inner))


def measurements(energy: int, *, root: Path | None = None) -> list[dict[str, Any]]:
    """開放射野的 PDD 與 profile（SSD 100）→ `beam_data` 的量測（還沒經過 `check_measurement`）。"""
    out: list[dict[str, Any]] = []
    with _pack(root, energy) as z:
        for name in sorted(z.namelist()):
            base = name.rsplit("/", 1)[-1]
            m_pdd, m_prof = _PDD.match(base), _PROFILE.match(base)
            if not (m_pdd or m_prof):
                continue
            head, rows = read_hlx(z.read(name).decode("latin-1"))
            if head.get("WEDID", ["NONE"])[0].upper() != "NONE" or float(head["SSD"][0]) != 100.0 or not rows:
                continue
            if base.upper() in BROKEN:
                continue
            fx, fy = (float(v) * 10 for v in head["FLDSIZE"][:2])
            cond: dict[str, Any] = {
                "field_mm": f"{fx:g} x {fy:g}", "ssd_mm": 1000.0, "normalization": "dmax",
                "detector": "ionisation chamber (NCS; Nucletron WMS water phantom)",
                "note": f"{base}; collimator {head.get('COLLANG', ['?'])[0]} deg",
            }  # fmt: skip
            common = {"measurement_id": f"tecdoc1540-{base[:-4].lower()}", "unit": "percent"}
            if m_pdd:
                pts = [[round(r[4] * 10, 3), r[1]] for r in rows if r[4] >= 0]
                out.append({"kind": "depth_dose", "quantity": "pdd", **common, "conditions": cond, "points": pts})
            else:
                cond["axis"] = "x" if m_prof.group(2).upper() == "A" else "y"  # AB ＝ cross-plane、GT ＝ in-plane
                cond["depth_mm"] = round(rows[0][4] * 10, 3)
                pts = [[round(r[0] * 10, 3), r[1]] for r in rows]
                out.append({"kind": "profile", **common, "conditions": cond, "points": pts})
    of = data_dir(root) / "derived" / f"output_factors_{ENERGIES[energy]}MV.json"
    if of.is_file():  # `scripts/convert-tecdoc1540.py` 從光碟的 Excel 轉出來
        doc = json.loads(of.read_text(encoding="utf-8"))
        out.append({
            "kind": "output_factor", "measurement_id": f"tecdoc1540-x{ENERGIES[energy]}-scp", "unit": "ratio",
            "columns": ["field_x_mm", "field_y_mm", "value"], "points": [r[:3] for r in doc["rows"]],
            "conditions": {
                "ssd_mm": 1000.0, "depth_mm": 50.0, "reference_field_mm": "100 x 100", "collimation": "jaw",
                "detector": "RK01 ionisation chamber", "note": f"Sc,p in water; {doc['title']}",
            },
        })  # fmt: skip
    return out


def wedge_data(energy: int, *, root: Path | None = None) -> dict[str, Any]:
    """楔形板的量測（Elekta 的 60° 電動楔形，楔形方向 AB）：
    * `air`：空氣中（迷你假體）有楔形 30 × 30 ÷ 沒有楔形 40 × 40 的剖面 → (位置 mm, 穿透比)；
    * `profiles`：10 × 10、SSD 100 的剖面 {深度 mm: (位置 mm, 有楔形, 沒有楔形)}（1.6、5、10、20、30 cm）；
    * `pdd_open`、`pdd_wedge`：10 × 10 的 PDD (深度 mm, 劑量)。
    位置的正向是楔形板的厚端（穿透比遞減的那側）。"""
    e = ENERGIES[energy]

    def read(z: zipfile.ZipFile, name: str) -> tuple[dict[str, list[str]], np.ndarray]:
        head, rows = read_hlx(z.read(f"{energy}MV-X/{name}").decode("latin-1"))
        return head, np.asarray(rows, dtype=np.float64)

    with _pack(root, energy) as z:
        _hw, w_air = read(z, f"Ab100/X{e}TWLAB.HLX")
        _ho, o_air = read(z, f"Ab100/X{e}TOLAB.HLX")
        pairs = [(read(z, f"Ab100/X{e}WA10{n}.HLX"), read(z, f"Ab100/X{e}A10{n}.HLX")) for n in range(1, 6)]
        _h1, pw = read(z, f"Pdd100/X{e}WP10.HLX")
        _h2, po = read(z, f"Pdd100/X{e}P10.HLX")
    x = w_air[:, 0] * 10
    ratio = w_air[:, 1] / np.interp(w_air[:, 0], o_air[:, 0], o_air[:, 1])
    sign = 1.0 if ratio[x > 0].mean() < ratio[x < 0].mean() else -1.0
    order = np.argsort(sign * x)
    profiles: dict[float, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for (hw, w), (_ho2, o) in pairs:
        px = sign * w[:, 0] * 10
        k = np.argsort(px)
        ox = sign * o[:, 0] * 10
        ko = np.argsort(ox)
        profiles[float(hw["XYZSTART"][2]) * 10] = (px[k], w[k, 1], np.interp(px[k], ox[ko], o[ko, 1]))
    return {
        "air": (sign * x[order], ratio[order]),
        "profiles": profiles,
        "pdd_open": (po[:, 4] * 10, po[:, 1]),
        "pdd_wedge": (pw[:, 4] * 10, pw[:, 1]),
    }


def dataset(energy: int, *, root: Path | None = None) -> dict[str, Any]:
    """一個能量的資料集草稿（給 `beam_data.check_dataset`）。"""
    return {
        "name": f"IAEA TECDOC-1540 / NCS {energy} MV (Elekta)",
        "machine": {"manufacturer": "Elekta", "model": "SL series (NCS data set)", "name": "NCS TECDOC-1540"},
        "beam": {"energy_mv": energy, "fluence_mode": "STANDARD"},
        "source": {"kind": "literature", "citation": CITATION, "licence": LICENCE, "url": ""},
        "measurements": measurements(energy, root=root),
    }


def to_csv(ms: list[dict[str, Any]]) -> str:
    """量測 → `beam_data.parse_csv` 的通用 CSV（管理頁「射束資料」貼上匯入用）。"""
    out: list[str] = []
    for m in ms:
        out.append(f"# kind: {m['kind']}")
        for k in ("quantity", "unit"):
            if m.get(k):
                out.append(f"# {k}: {m[k]}")
        if m.get("columns"):
            out.append("# columns: " + ", ".join(m["columns"]))
        out += [f"# {k}: {v}" for k, v in m["conditions"].items()]
        out += [", ".join(f"{v:g}" for v in row) for row in m["points"]]
        out.append("")
    return "\n".join(out)
