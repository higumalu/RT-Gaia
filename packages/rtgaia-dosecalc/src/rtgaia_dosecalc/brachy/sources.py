"""近接治療射源的資料庫：TG-43 參數表（Λ、g_L(r)、F(r,θ)、φ_an(r)）＋ Monte Carlo 用的射源幾何。

## 檔案格式（JSON，一個射源一個檔）

```
id, name, manufacturer, model, isotope ("Ir-192"…), kind ("HDR"|"PDR"|"LDR"|"MDR")
active_length_cm          幾何函數用的 L（線射源）
dose_rate_constant        Λ，cGy h⁻¹ U⁻¹
radial_dose               {"r_cm": [...], "g_L": [...]}
anisotropy                {"r_cm": [...], "theta_deg": [...], "F": [[每個 r] 每個 θ 一列]}
anisotropy_factor_1d      {"r_cm": [...], "phi_an": [...]} 或 null（null 就從 F 積分）
match                     DICOM 的 SourceModelID／SourceDescription／Manufacturer 認得的字（不分大小寫）
demo                      true ＝ 示範資料（不代表任何商用射源）
reference, licence_note   資料來源與授權
mc_model                  Monte Carlo 的射源幾何（選配；見 `mc.py`）
```

## 從哪裡讀

* 內建：`brachy/sources/*.json`（只放可以公開散布的資料：示範射源是 RT-Gaia 自己的 Monte Carlo 算的）。
* 本機：`$RTGAIA_DATA_DIR/brachy/sources/*.json`，或 `RTGAIA_BRACHY_SOURCES` 指的目錄 —— 共識資料（AAPM／ESTRO、
  CLRP、BRAPHYQS 的表）授權不一定允許散布，各單位自己下載、轉成這個格式放這裡。同一個 id 時本機的優先。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from .isotopes import ISOTOPES, normalize_name

BUILTIN_DIR = Path(__file__).with_name("sources")
KINDS = ("HDR", "PDR", "MDR", "LDR")


@dataclass
class TG43Source:
    id: str
    name: str
    isotope: str
    kind: str
    active_length_cm: float
    dose_rate_constant: float
    r_g: np.ndarray
    g_l: np.ndarray
    r_f: np.ndarray
    theta_f: np.ndarray
    f: np.ndarray
    """(len(theta_f), len(r_f))。"""
    r_phi: np.ndarray | None = None
    phi_an: np.ndarray | None = None
    manufacturer: str = ""
    model: str = ""
    match: list[str] = field(default_factory=list)
    demo: bool = False
    reference: str = ""
    licence_note: str = ""
    origin: str = "builtin"
    """`builtin` 或 `local`（本機目錄）。"""
    mc_model: dict[str, Any] | None = None

    @property
    def half_life_days(self) -> float:
        iso = ISOTOPES.get(self.isotope)
        if iso is None:
            raise ValueError(f"不認得的同位素 {self.isotope}")
        return iso.half_life_days

    @classmethod
    def from_dict(cls, d: dict[str, Any], origin: str = "builtin") -> TG43Source:
        g = d["radial_dose"]
        an = d["anisotropy"]
        phi = d.get("anisotropy_factor_1d") or None
        theta = [float(t) for t in an["theta_deg"]]
        f = [[float(v) for v in row] for row in an["F"]]
        if theta and theta[-1] < 90.0 - 1e-6:
            # TG-43U1 的低能種子表只到 80°：F(r, 90°) ＝ 1 是定義，補一列
            theta.append(90.0)
            f.append([1.0] * len(an["r_cm"]))
        return cls(
            id=str(d["id"]),
            name=str(d.get("name") or d["id"]),
            isotope=normalize_name(str(d["isotope"])),
            kind=str(d.get("kind") or "HDR").upper(),
            active_length_cm=float(d["active_length_cm"]),
            dose_rate_constant=float(d["dose_rate_constant"]),
            r_g=np.asarray(g["r_cm"], dtype=np.float64),
            g_l=np.asarray(g["g_L"], dtype=np.float64),
            r_f=np.asarray(an["r_cm"], dtype=np.float64),
            theta_f=np.asarray(theta, dtype=np.float64),
            f=np.asarray(f, dtype=np.float64),
            r_phi=np.asarray(phi["r_cm"], dtype=np.float64) if phi else None,
            phi_an=np.asarray(phi["phi_an"], dtype=np.float64) if phi else None,
            manufacturer=str(d.get("manufacturer") or ""),
            model=str(d.get("model") or ""),
            match=[str(m) for m in d.get("match") or []],
            demo=bool(d.get("demo", False)),
            reference=str(d.get("reference") or ""),
            licence_note=str(d.get("licence_note") or ""),
            origin=origin,
            mc_model=d.get("mc_model") or None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "isotope": self.isotope, "kind": self.kind,
            "manufacturer": self.manufacturer, "model": self.model,
            "active_length_cm": self.active_length_cm, "dose_rate_constant": self.dose_rate_constant,
            "radial_dose": {"r_cm": self.r_g.tolist(), "g_L": self.g_l.tolist()},
            "anisotropy": {"r_cm": self.r_f.tolist(), "theta_deg": self.theta_f.tolist(), "F": self.f.tolist()},
            "anisotropy_factor_1d": ({"r_cm": self.r_phi.tolist(), "phi_an": self.phi_an.tolist()}
                                     if self.r_phi is not None and self.phi_an is not None else None),
            "match": list(self.match), "demo": self.demo, "reference": self.reference,
            "licence_note": self.licence_note, "origin": self.origin,
            **({"mc_model": self.mc_model} if self.mc_model else {}),
        }  # fmt: skip

    def summary(self) -> dict[str, Any]:
        """API 與計算摘要用（不含表）。"""
        return {
            "id": self.id, "name": self.name, "isotope": self.isotope, "kind": self.kind,
            "manufacturer": self.manufacturer, "model": self.model, "demo": self.demo, "origin": self.origin,
            "dose_rate_constant": self.dose_rate_constant, "active_length_cm": self.active_length_cm,
            "r_range_cm": [float(self.r_g.min()), float(self.r_g.max())], "reference": self.reference,
            "licence_note": self.licence_note, "has_mc_model": bool(self.mc_model),
        }  # fmt: skip


def validate(src: TG43Source) -> list[str]:
    """表的形狀與數值合理性：空 ＝ 沒問題。"""
    out: list[str] = []
    if src.isotope not in ISOTOPES:
        out.append(f"不認得的同位素 {src.isotope}")
    if src.kind not in KINDS:
        out.append(f"kind 要是 {'/'.join(KINDS)}")
    if not 0.0 <= src.active_length_cm < 2.0:
        out.append("active_length_cm 要在 0–2 cm")
    if not 0.1 < src.dose_rate_constant < 2.0:
        out.append("dose_rate_constant（Λ）要在 0.1–2 cGy h⁻¹ U⁻¹")
    if src.r_g.ndim != 1 or src.r_g.shape != src.g_l.shape or len(src.r_g) < 2:
        out.append("radial_dose 的 r_cm 與 g_L 要一樣長（至少兩點）")
    elif np.any(np.diff(src.r_g) <= 0) or np.any(src.g_l <= 0):
        out.append("radial_dose 的 r_cm 要遞增、g_L 要大於 0")
    elif not np.any(np.isclose(src.r_g, 1.0)) or abs(float(np.interp(1.0, src.r_g, src.g_l)) - 1.0) > 0.005:
        out.append("g_L(1 cm) 要是 1")
    if src.f.shape != (len(src.theta_f), len(src.r_f)):
        out.append("anisotropy.F 要是 len(theta_deg) × len(r_cm)")
    elif np.any(np.diff(src.theta_f) <= 0) or np.any(np.diff(src.r_f) <= 0) or np.any(src.f < 0):
        out.append("anisotropy 的 r_cm、theta_deg 要遞增，F 不能是負的")
    elif src.theta_f[0] > 0.0 or src.theta_f[-1] < 90.0 - 1e-6:
        out.append("anisotropy.theta_deg 要從 0 到 90 或 180")
    else:
        j = int(np.argmin(np.abs(src.theta_f - 90.0)))
        if abs(src.theta_f[j] - 90.0) < 1e-6 and np.any(np.abs(src.f[j] - 1.0) > 0.01):
            out.append("F(r, 90°) 要是 1")
    if (src.r_phi is None) != (src.phi_an is None) or (src.r_phi is not None and src.phi_an is not None
                                                        and src.r_phi.shape != src.phi_an.shape):  # fmt: skip
        out.append("anisotropy_factor_1d 的 r_cm 與 phi_an 要一樣長")
    return out


def source_dirs() -> list[Path]:
    """本機射源資料的目錄（存在的才回）。"""
    out = []
    env = os.environ.get("RTGAIA_BRACHY_SOURCES", "").strip()
    if env:
        out.append(Path(env).expanduser())
    data = os.environ.get("RTGAIA_DATA_DIR", "").strip()
    if data:
        out.append(Path(data).expanduser() / "brachy" / "sources")
    return [p for p in out if p.is_dir()]


def _read(path: Path, origin: str) -> TG43Source | None:
    try:
        src = TG43Source.from_dict(json.loads(path.read_text(encoding="utf-8")), origin)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return src if not validate(src) else None


def library() -> dict[str, TG43Source]:
    """內建 ＋ 本機的射源（同 id 本機優先）；表不合格的略過。"""
    out: dict[str, TG43Source] = {}
    for path in sorted(BUILTIN_DIR.glob("*.json")):
        src = _read(path, "builtin")
        if src is not None:
            out[src.id] = src
    for d in source_dirs():
        for path in sorted(d.glob("*.json")):
            src = _read(path, "local")
            if src is not None:
                out[src.id] = src
    return out


def _norm(text: str) -> str:
    return "".join(ch for ch in text.upper() if ch.isalnum())


def match_source(isotope: str, model_id: str, manufacturer: str, description: str = "",
                 wanted_id: str | None = None) -> tuple[TG43Source | None, str | None, bool]:  # fmt: skip
    """DICOM 的射源 → 資料庫的射源：(射源, 說明, 是不是退回同位素的示範資料)。

    指定 `wanted_id` 就用它（同位素要一樣）；不然依 `match` 的字（型號、說明、廠商）比對；都沒有 → 同一個同位素的
    示範射源（說明裡寫）；同位素也沒有 → (None, 原因, False)。"""
    lib = library()
    iso = normalize_name(isotope)
    if wanted_id:
        src = lib.get(wanted_id)
        if src is None:
            return None, f"沒有射源資料 {wanted_id}", False
        if src.isotope != iso:
            return None, f"射源資料 {wanted_id} 是 {src.isotope}，計畫的射源是 {iso}", False
        return src, None, False
    keys = {_norm(x) for x in (model_id, description) if x and _norm(x)}
    same = [s for s in lib.values() if s.isotope == iso]
    # 本機（共識資料）優先於內建
    for s in sorted(same, key=lambda s: (s.origin != "local", s.demo, s.id)):
        names = {_norm(m) for m in [*s.match, s.model] if m}
        if keys & names or any(k and n and (k in n or n in k) and min(len(k), len(n)) >= 4 for k in keys
                               for n in names):  # fmt: skip
            return s, None, False
    demo = next((s for s in sorted(same, key=lambda s: (not s.demo, s.id))), None)
    if demo is None:
        return None, f"沒有 {iso} 的射源資料（TG-43 參數表）", False
    label = model_id or description or manufacturer or "?"
    return demo, f"射源 {label} 沒有對應的 TG-43 資料：用 {demo.name}", True
