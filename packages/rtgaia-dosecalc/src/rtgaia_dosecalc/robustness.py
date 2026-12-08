"""穩健性評估的情境（擺位誤差 × 射程不確定度）與結果檔：同一個劑量計算工作裡把每個情境各算一次。

* **擺位**：等中心在病人 LPS 裡移 `setup_mm`（＝ 病人往反方向移）—— 六個軸向 ±，可選再加八個對角
  （長度一樣是 `setup_mm`）。所有射束一起移（靜態靶區、系統誤差）。
* **射程**：CT 換出來的密度 ×(1 ＋ `range_pct`／100)（所有射束一起；材料覆寫與 range shifter 不變）。只給質子；
  光子的工作只算擺位。
* **組合**（`scenarios`）：`eptn21` ＝ 7 個擺位（含不動）× 3 個射程（含不變）＝ 21 個，擺位與射程同時考慮；
  `axes` ＝ 標稱 ＋ 6 個擺位 ＋ 2 個射程 ＝ 9 個；或自訂清單 `[{setup_mm: [x, y, z], range_pct}, …]`。
  第 0 個一定是標稱。
* **統計**：情境用 `histories_per_scenario`（Monte Carlo 預設是標稱的 1/4）。跟標稱同一個亂數種子再算一個低統計量的
  標稱 S₀，情境劑量可以存 D_標稱 ＋ (S_k − S₀)：同一個歷史編號用同一串亂數（correlated sampling），相關性夠的話
  差值的雜訊比 S_k 本身小。質子引擎逐個情境量（見下），只在真的比較不吵時才用它，否則存 S_k（`estimator`）。
  歷史數跟標稱一樣（或確定性的引擎）就直接用 S_k。
* **雜訊**：質子引擎逐批（同一個種子、同樣的批）算差值 S_k − S_ref 的變異數（S_ref ＝ S₀，或歷史數一樣時的標稱）——
  這才是修正後情境劑量相對標稱的雜訊 σ_Δ；修正後情境劑量本身的不確定度 ＝ √(σ_標稱² ＋ σ_Δ²)（S₀ 是標稱前段的同一批
  歷史、兩者的共變異是負的，這樣算偏保守）。correlated sampling 省了多少 ＝ σ_Δ ÷ √(σ_k² ＋ σ_ref²)（各自獨立時
  的差的雜訊），每個情境都量、報中位數。
* **逐體素最小／最大的偏差**：K 個情境裡取最小（最大），雜訊會把它往下（往上）拉：情境之間真的沒差時期望偏差
  ＝ σ_Δ × E[max(0, Z₁…Z_K)]（`extreme_factor`，K ＝ 20 約 1.9）；情境之間差得多時偏差比這小 —— 所以這是上限。
  標稱的雜訊 σ_標稱 是每個情境共有的，不會造成這個偏差。存 σ_標稱 與 σ_Δ 的均方根（劑量網格），評估時拿來判斷
  「沒達成、但差距在雜訊造成的偏差以內」，報告裡也說最小與最大之間的差有多少是雜訊撐出來的。

輸出（引擎的輸出目錄）：

```
scenarios.json       規格、每個情境（編號、標籤、擺位、射程、歷史數、高劑量區的統計不確定度、檔名）
scenario_<n>.npy     第 n 個情境的整份劑量（n ≥ 1；float16、劑量網格；第 0 個是 dose.npy）
scenario_min.npy     逐體素最小（含標稱；float32）
scenario_max.npy     逐體素最大
scenario_sigma_nominal.npy     標稱劑量的統計不確定度（Gy，1σ；float32）
scenario_sigma_difference.npy  情境 − 標稱的雜訊 σ_Δ 在所有情境的均方根（Gy；float32）
```
"""

from __future__ import annotations

import copy
import json
import math
import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import numpy as np

FORMAT_VERSION = 1
DEFAULT_SETUP_MM = 3.0
DEFAULT_RANGE_PCT = 3.5
SCENARIO_SETS = ("eptn21", "axes")
MAX_SCENARIOS = 81
"""自訂清單與對角組合的上限（含標稱）。"""
HISTORY_FRACTION = 0.25
"""沒指定時，情境的歷史數 ＝ 標稱的這個比例。"""
MIN_HISTORIES = 1_000
AXES = ((1, 0, 0), (-1, 0, 0), (0, 1, 0), (0, -1, 0), (0, 0, 1), (0, 0, -1))
DIAGONALS = tuple((sx, sy, sz) for sx in (1, -1) for sy in (1, -1) for sz in (1, -1))
SCENARIO_DTYPE = np.float16
"""情境劑量存半精度：70 Gy 的解析度約 0.03 Gy，21 個情境的檔案小一半。"""
DETERMINISTIC_ENGINES = frozenset({"cccs", "pipeline-test"})


@dataclass(frozen=True)
class Scenario:
    index: int
    setup_mm: tuple[float, float, float]
    range_pct: float
    label: str

    @property
    def nominal(self) -> bool:
        return not any(self.setup_mm) and not self.range_pct

    def to_wire(self) -> dict[str, Any]:
        return {"index": self.index, "setup_mm": list(self.setup_mm), "range_pct": self.range_pct, "label": self.label}


def label(setup: tuple[float, float, float], range_pct: float) -> str:
    """「L 3 mm · SPR +3.5%」：等中心往哪個方向（L/R、P/A、S/I）移多少；射程是阻擋本領（密度）的比例。"""
    parts = []
    if any(setup):
        dirs = "".join(pos if v > 0 else neg for v, pos, neg in zip(setup, "LPS", "RAI", strict=True) if v)
        parts.append(f"{dirs} {math.sqrt(sum(v * v for v in setup)):g} mm")
    if range_pct:
        parts.append(f"SPR {range_pct:+g}%")
    return " · ".join(parts) or "nominal"


def scenarios(spec: dict[str, Any], ranges: bool = True) -> list[Scenario]:
    """規格 → 情境清單（第 0 個是標稱、不重複）。`ranges` ＝ False（光子）：射程的情境拿掉。"""
    setup = float(spec.get("setup_mm", DEFAULT_SETUP_MM))
    rng = float(spec.get("range_pct", DEFAULT_RANGE_PCT)) if ranges else 0.0
    kind = spec.get("scenarios", "eptn21")
    dirs = [*AXES, *(DIAGONALS if spec.get("diagonals") else ())]
    shifts = [tuple(round(setup * c / math.sqrt(sum(x * x for x in d)), 4) for c in d) for d in dirs]
    pairs: list[tuple[tuple[float, ...], float]] = []
    if isinstance(kind, list):
        for s in kind:
            v = s.get("setup_mm") or [0.0, 0.0, 0.0]
            pairs.append((tuple(float(x) for x in v), float(s.get("range_pct") or 0.0) if ranges else 0.0))
    elif kind == "axes":
        pairs = [(s, 0.0) for s in shifts] + [((0.0, 0.0, 0.0), r) for r in (rng, -rng)]
    else:  # eptn21：擺位與射程同時
        pairs = [(s, r) for s in [(0.0, 0.0, 0.0), *shifts] for r in (0.0, rng, -rng)]
    out = [Scenario(0, (0.0, 0.0, 0.0), 0.0, "nominal")]
    seen = {((0.0, 0.0, 0.0), 0.0)}
    for s, r in pairs:
        key = (tuple(float(x) + 0.0 for x in s), float(r) + 0.0)
        if key in seen:
            continue
        seen.add(key)
        out.append(Scenario(len(out), key[0], key[1], label(key[0], key[1])))  # type: ignore[arg-type]
    return out


def histories_for(spec: dict[str, Any], nominal: int) -> int:
    n = spec.get("histories_per_scenario")
    if n:
        return max(MIN_HISTORIES, min(int(n), nominal))
    return max(MIN_HISTORIES, int(round(nominal * HISTORY_FRACTION)))


def corrected(nominal: np.ndarray, s0: np.ndarray | None, s: np.ndarray) -> np.ndarray:
    """D_標稱 ＋ (S_k − S₀)（不會是負的；標稱沒有值的地方 NaN）。`s0` 是 None ＝ S_k 本身就是同統計量的估計。"""
    if s0 is None:
        out = np.asarray(s, dtype=np.float32)
    else:
        out = np.asarray(nominal, dtype=np.float32) + (np.nan_to_num(s) - np.nan_to_num(s0)).astype(np.float32)
        out = np.maximum(out, 0.0)
    return np.where(np.isfinite(nominal), out, np.nan).astype(np.float32)


def extreme_factor(k: int) -> float:
    """E[max(0, Z₁…Z_k)]（Z 是獨立的標準常態）＝ ∫₀^∞ (1 − Φ(z)ᵏ) dz：k 個雜訊 σ 的情境跟沒有雜訊的標稱一起取最大，
    期望值被雜訊拉高 σ × 這個數（取最小同理往下）。"""
    if k <= 0:
        return 0.0
    z = np.linspace(0.0, 12.0, 4801)
    phi = 0.5 * (1.0 + np.vectorize(math.erf)(z / math.sqrt(2.0)))
    f = 1.0 - phi**k
    return float(np.sum(0.5 * (f[1:] + f[:-1]) * np.diff(z)))


def high_dose_region(dose: np.ndarray) -> np.ndarray:
    """劑量 ≥ 50% 參考最大值（第 99.5 百分位）的體素。"""
    ok = np.isfinite(dose) & (dose > 0)
    if not ok.any():
        return ok
    return ok & (dose >= 0.5 * float(np.percentile(dose[ok], 99.5)))


def high_dose_uncertainty(dose: np.ndarray, sigma: np.ndarray) -> float | None:
    """劑量 ≥ 50% 參考最大值（第 99.5 百分位）的體素裡，相對統計不確定度（1σ）的中位數。"""
    ok = np.isfinite(dose) & np.isfinite(sigma) & (dose > 0)
    if not ok.any():
        return None
    hi = ok & (dose >= 0.5 * float(np.percentile(dose[ok], 99.5)))
    return float(np.median(sigma[hi] / dose[hi])) if hi.any() else None


class Writer:
    """一個一個情境寫檔，順便累積逐體素最小／最大（不必把所有情境放在記憶體裡）。"""

    def __init__(self, out_dir: str | Path, nominal: np.ndarray, spec: dict[str, Any], *, histories: int,
                 nominal_histories: int | None, correlated: bool, nominal_uncertainty: float | None,
                 nominal_sigma: np.ndarray | None = None) -> None:  # fmt: skip
        self.out = Path(out_dir)
        self.out.mkdir(parents=True, exist_ok=True)
        self.spec = spec
        nom = np.asarray(nominal, dtype=np.float32)
        self.nominal = nom
        self.vmin = nom.copy()
        self.vmax = nom.copy()
        self.sigma_nominal = None if nominal_sigma is None else np.asarray(nominal_sigma, dtype=np.float64)
        self.diff2 = np.zeros(nom.shape)
        self.n_diff = 0
        self.gains: list[float] = []
        self.histories = histories
        self.correlated = correlated
        self.rows: list[dict[str, Any]] = [
            {**Scenario(0, (0.0, 0.0, 0.0), 0.0, "nominal").to_wire(), "file": "dose.npy",
             "histories": nominal_histories, "uncertainty_rel_50": nominal_uncertainty, "seconds": None}
        ]  # fmt: skip

    def add(self, sc: Scenario, dose: np.ndarray, *, histories: int | None, uncertainty: float | None,
            seconds: float | None, sigma_difference: np.ndarray | None = None, raw_uncertainty: float | None = None,
            gain: float | None = None, estimator: str | None = None) -> None:  # fmt: skip
        """`uncertainty`：存下來的（修正後）情境劑量在高劑量區的相對不確定度中位數；`raw_uncertainty`：S_k 本身的；
        `sigma_difference`：情境 − 標稱的雜訊 σ_Δ（Gy，劑量網格）；`gain`：correlated sampling 讓差值的雜訊剩幾成；
        `estimator`：存的是 D_標稱 ＋ (S_k − S₀)（`correlated`）還是 S_k 本身（`direct`）。"""
        d = np.asarray(dose, dtype=np.float32)
        name = f"scenario_{sc.index}.npy"
        np.save(self.out / name, np.ascontiguousarray(d, dtype=SCENARIO_DTYPE))
        np.fmin(self.vmin, d, out=self.vmin)
        np.fmax(self.vmax, d, out=self.vmax)
        diff_rel = None
        if sigma_difference is not None:
            sd = np.nan_to_num(np.asarray(sigma_difference, dtype=np.float64))
            self.diff2 += sd * sd
            self.n_diff += 1
            diff_rel = high_dose_uncertainty(self.nominal, sd)
        if gain is not None and math.isfinite(gain):
            self.gains.append(float(gain))
        self.rows.append({**sc.to_wire(), "file": name, "histories": histories, "uncertainty_rel_50": uncertainty,
                          "uncertainty_raw_rel_50": raw_uncertainty, "difference_rel_50": diff_rel,
                          "correlated_gain": None if gain is None else round(float(gain), 4),
                          "estimator": estimator or ("correlated" if self.correlated else "direct"),
                          "seconds": None if seconds is None else round(seconds, 1)})  # fmt: skip

    def noise_summary(self) -> dict[str, Any] | None:
        """雜訊的摘要（高劑量區的中位數）：σ_Δ、逐體素最小／最大的偏差上限、最小與最大之間的差有幾成是雜訊。"""
        if not self.n_diff:
            return None
        k = len(self.rows) - 1
        e = extreme_factor(k)
        sd = np.sqrt(self.diff2 / self.n_diff)
        hi = high_dose_region(self.nominal)
        if not hi.any():
            return {"extreme_factor": round(e, 4), "scenarios": k}
        nom = self.nominal[hi].astype(np.float64)
        bias = e * sd[hi]
        spread = (self.vmax[hi] - self.vmin[hi]).astype(np.float64)
        frac = np.where(spread > 0, np.minimum(1.0, 2.0 * bias / np.maximum(spread, 1e-12)), 1.0)
        sn = self.sigma_nominal
        return {
            "scenarios": k, "extreme_factor": round(e, 4),
            "nominal_rel_50": None if sn is None else round(float(np.median(sn[hi] / nom)), 5),
            "difference_rel_50": round(float(np.median(sd[hi] / nom)), 5),
            "voxel_bias_rel_50": round(float(np.median(bias / nom)), 5),
            "voxel_bias_gy_50": round(float(np.median(bias)), 4),
            "spread_gy_50": round(float(np.median(spread)), 4),
            "spread_noise_fraction_50": round(float(np.median(frac)), 4),
            "correlated_gain_50": round(float(np.median(self.gains)), 4) if self.gains else None,
        }  # fmt: skip

    def finish(self, seconds: float, notes: list[str] | None = None) -> dict[str, Any]:
        np.save(self.out / "scenario_min.npy", np.ascontiguousarray(self.vmin, dtype=np.float32))
        np.save(self.out / "scenario_max.npy", np.ascontiguousarray(self.vmax, dtype=np.float32))
        noise = self.noise_summary()
        files = {}
        if self.n_diff:
            np.save(self.out / "scenario_sigma_difference.npy",
                    np.sqrt(self.diff2 / self.n_diff).astype(np.float32))  # fmt: skip
            files["sigma_difference"] = "scenario_sigma_difference.npy"
            if self.sigma_nominal is not None:
                np.save(self.out / "scenario_sigma_nominal.npy", np.nan_to_num(self.sigma_nominal).astype(np.float32))
                files["sigma_nominal"] = "scenario_sigma_nominal.npy"
        doc = {
            "format_version": FORMAT_VERSION,
            "spec": self.spec,
            "scenarios": self.rows,
            "histories_per_scenario": self.histories,
            "correlated_sampling": self.correlated,
            "dtype": np.dtype(SCENARIO_DTYPE).name,
            "voxel_min": "scenario_min.npy",
            "voxel_max": "scenario_max.npy",
            "noise": {**noise, "files": files} if noise else None,
            "seconds": round(seconds, 1),
            "notes": list(notes or []),
        }
        tmp = self.out / f"scenarios.json.tmp{os.getpid()}"
        tmp.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.out / "scenarios.json")
        return {"scenarios": len(self.rows), "histories_per_scenario": self.histories,
                "correlated_sampling": self.correlated, "seconds": round(seconds, 1),
                "spec": self.spec, "noise": noise}  # fmt: skip


def read(out_dir: str | Path) -> dict[str, Any] | None:
    p = Path(out_dir) / "scenarios.json"
    if not p.is_file():
        return None
    return json.loads(p.read_text(encoding="utf-8"))


def load_dose(out_dir: str | Path, row: dict[str, Any]) -> np.ndarray:
    return np.load(Path(out_dir) / str(row["file"])).astype(np.float32)


def shifted_delivery(delivery: Any, setup_mm: tuple[float, float, float]) -> Any:
    """光子／電子的 `Delivery`：每個射束的等中心移 `setup_mm`（LPS）。"""
    out = copy.deepcopy(delivery)
    for b in out.beams:
        b.isocenter_lps = tuple(float(c + s) for c, s in zip(b.isocenter_lps, setup_mm, strict=True))
    return out


def run_generic(engine: Any, name: str, inp: Any, workdir: Any, progress: Any) -> Any:
    """沒有自己做情境的引擎（光子 GPU、CCCS、流程測試）：標稱 ＋ 每個擺位情境各叫一次引擎（射程不做）。"""
    t0 = time.time()
    spec = dict(inp.options.get("robustness") or {})
    scen = scenarios(spec, ranges=False)
    nominal_h = int(inp.options.get("histories") or 0)
    deterministic = name in DETERMINISTIC_ENGINES or nominal_h <= 0
    m = nominal_h if deterministic else histories_for(spec, nominal_h)
    need_s0 = not deterministic and m < nominal_h
    units = 1.0 + (len(scen) - 1 + (1 if need_s0 else 0)) * (m / nominal_h if nominal_h > 0 else 1.0)
    done = [0.0]

    def sub(weight: float, text: str) -> Any:
        def p(phase: str, percent: float, message: str = "") -> None:
            frac = (done[0] + weight * max(0.0, min(100.0, percent)) / 100.0) / units
            progress(phase, 99.0 * frac, f"{text}: {message}" if message else text)

        return p

    nominal = engine(inp, workdir, sub(1.0, "nominal"))
    done[0] += 1.0
    w = m / nominal_h if nominal_h > 0 else 1.0
    base_opts = {k: v for k, v in inp.options.items() if k != "robustness"}
    if not deterministic:
        base_opts["histories"] = m
    s0 = None
    if need_s0:
        s0 = engine(replace(inp, options=base_opts), workdir, sub(w, "S0"))
        done[0] += w
    sig_nom = _sigma(nominal)
    writer = Writer(workdir, nominal.dose_gy, {**spec, "range_pct": 0.0}, histories=m, nominal_histories=nominal_h,
                    correlated=need_s0, nominal_uncertainty=high_dose_uncertainty(nominal.dose_gy, sig_nom),
                    nominal_sigma=None if deterministic else sig_nom)  # fmt: skip
    sig_ref = _sigma(s0) if s0 is not None else sig_nom
    for sc in scen[1:]:
        t1 = time.time()
        r = engine(replace(inp, delivery=shifted_delivery(inp.delivery, sc.setup_mm), options=base_opts), workdir,
                   sub(w, sc.label))  # fmt: skip
        done[0] += w
        dose = corrected(nominal.dose_gy, s0.dose_gy if s0 is not None else None, r.dose_gy)
        sig_k = _sigma(r)
        # 一般的引擎不給逐批的結果：差值的雜訊當成兩份各自獨立（偏保守；同一個種子的相關性量不到）
        sig_diff = None if deterministic else np.sqrt(sig_k**2 + sig_ref**2)
        sig_c = sig_k if s0 is None else np.sqrt(sig_nom**2 + sig_k**2 + sig_ref**2)
        writer.add(sc, dose, histories=None if deterministic else m,
                   uncertainty=high_dose_uncertainty(dose, sig_c),
                   raw_uncertainty=high_dose_uncertainty(r.dose_gy, sig_k), sigma_difference=sig_diff,
                   seconds=time.time() - t1)  # fmt: skip
    notes = ["Robustness: setup scenarios only (range scenarios are for protons)"]
    nominal.info["robustness"] = writer.finish(time.time() - t0, notes)
    nominal.info["seconds"] = round(time.time() - t0, 1)
    return nominal


def _sigma(result: Any) -> np.ndarray:
    """引擎結果的統計不確定度（Gy，1σ）；沒有就 0。"""
    d = np.nan_to_num(np.asarray(result.dose_gy, dtype=np.float64))
    if result.uncertainty is None:
        return np.zeros(d.shape)
    return d * np.nan_to_num(np.asarray(result.uncertainty, dtype=np.float64))


def run(engine: Any, name: str, inp: Any, workdir: Any, progress: Any) -> Any:
    """`cli` 用：沒有要情境 → 引擎本身；質子引擎自己做情境（重用物理表與射束網格）；其他引擎 → `run_generic`。"""
    if not inp.options.get("robustness") or name == "proton":
        return engine(inp, workdir, progress)
    return run_generic(engine, name, inp, workdir, progress)
