"""判定：一個 `Check` 是「某個量、怎麼比、容許多少、為什麼是這個數」。`evaluate` 算出參考與受測的量、判定通過與否。

判定的種類：
* 兩個結果比（參考 vs 受測）：`|受測 − 參考| ≤ 容許 ＋ k·σ合併`（k ＝ 3），或通過率 ≥ 容許（γ）。
* 單一結果自己的一致性（`self_` 開頭）：例如能量收支閉合、導航卡住的次數。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from . import metrics
from .model import CATEGORIES, ExitBins, Phantom, SimResult

K_SIGMA = 3.5
"""單一量的判定：|差| ≤ 容許 ＋ 3.5σ。整套約兩百個判定，3σ 會有約 0.5 個統計上的假警報；3.5σ 約 0.1 個。"""
K_POINT, K_POINT_MAX, POINT_PASS = 3.0, 5.0, 0.99
"""逐點判定（幾百點）：≥ 99% 的點在容許 ＋ 3σ 內、全部在容許 ＋ 5σ 內、平均差 ≤ 容許／2（抓整體偏差）；
σ 先沿曲線平滑。"""


@dataclass(frozen=True)
class Check:
    id: str
    quantity: str
    tolerance: float
    unit: str
    rationale: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass
class Outcome:
    check: Check
    passed: bool
    value: float
    """判定用的量：差（兩邊比）或通過率／自身的量。"""
    sd: float
    limit: float
    """實際的門檻（容許 ＋ k·σ，或容許）。"""
    reference: float | None = None
    test: float | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    known: Any = None
    """`known.Known`：這個判定是查清楚原因的已知差異（照樣判定，報告另外標）。"""


def _idd(r: SimResult) -> tuple[np.ndarray, np.ndarray]:
    """側向積分的深度沉積與它的 σ（沿深度平滑過，見 `metrics.smooth_sd`）。"""
    return r.idd(), metrics.smooth_sd(r.idd_sd())


def _diff_outcome(check: Check, ref: metrics.Value, test: metrics.Value, *, relative: bool = False) -> Outcome:
    if any(math.isnan(v) for v in (ref.value, test.value)):
        return Outcome(
            check, False, math.nan, math.nan, check.tolerance, ref.value, test.value, {"why": "not measurable"}
        )
    d = test.value - ref.value
    sd = math.hypot(ref.sd, test.sd)
    if relative:
        d, sd = d / ref.value, sd / abs(ref.value)
    limit = check.tolerance + K_SIGMA * sd
    return Outcome(check, abs(d) <= limit, d, sd, limit, ref.value, test.value)


def _lateral(r: SimResult, ph: Phantom, depth_mm: float, axis: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    k = int(np.argmin(np.abs(ph.z_centers() - depth_mm)))
    slab, slab_sd = r.edep[k], r.edep_sd[k]
    if axis == "x":
        return ph.x_centers(), slab.sum(axis=0), np.sqrt((slab_sd**2).sum(axis=0))
    return ph.y_centers(), slab.sum(axis=1), np.sqrt((slab_sd**2).sum(axis=1))


def _depth_letd(r: SimResult) -> tuple[np.ndarray, np.ndarray]:
    """每個深度的質子 LETd（同深度各體素以質子沉積加權）與 1σ（各體素獨立近似）。"""
    w = r.categories["primary"] + r.categories["secondary_proton"]
    let = np.nan_to_num(r.letd if r.letd is not None else np.zeros_like(w))
    lsd = np.nan_to_num(r.letd_sd) if r.letd_sd is not None else np.zeros_like(w)
    den = w.sum(axis=(1, 2))
    with np.errstate(invalid="ignore", divide="ignore"):
        val = np.where(den > 0, (let * w).sum(axis=(1, 2)) / den, np.nan)
        sd = np.where(den > 0, np.sqrt(((w * lsd) ** 2).sum(axis=(1, 2))) / den, np.nan)
    return val, sd


def evaluate(check: Check, phantom: Phantom, ref: SimResult, test: SimResult | None) -> Outcome:
    q, p = check.quantity, check.params
    z = phantom.z_centers()
    if q.startswith("self_"):
        return _self(check, phantom, ref)
    assert test is not None
    if q in ("r80", "r90", "r20"):
        frac = {"r80": 0.8, "r90": 0.9, "r20": 0.2}[q]
        (a, asd), (b, bsd) = _idd(ref), _idd(test)
        return _diff_outcome(check, metrics.distal_range(z, a, frac, asd), metrics.distal_range(z, b, frac, bsd))
    if q == "falloff":
        (a, asd), (b, bsd) = _idd(ref), _idd(test)
        return _diff_outcome(check, metrics.distal_falloff(z, a, asd), metrics.distal_falloff(z, b, bsd))
    if q == "peak_entrance":
        (a, asd), (b, bsd) = _idd(ref), _idd(test)
        ent = tuple(p.get("entrance", (2.0, 10.0)))
        return _diff_outcome(check, metrics.peak_to_entrance(z, a, asd, ent), metrics.peak_to_entrance(z, b, bsd, ent),
                             relative=True)  # fmt: skip
    if q == "idd_pointwise":
        (a, asd), (b, bsd) = _idd(ref), _idd(test)
        # 劑量差只用在低梯度區：入射到峰值。峰後遠端的梯度約 30%／mm，0.05 mm 的射程差就是 1.5% 的劑量差 ——
        # 那裡由 R80／R90、遠端落差與 γ（DTA）判定
        mask = (z >= p.get("from_mm", 0.0)) & (z <= z[metrics.peak_index(a)]) & (a >= 0.05 * a.max())
        # 局部相對：質子的平台只有峰值的 1/3–1/4，用峰值歸一會把平台的容許放大三四倍
        return _pointwise_outcome(check, a, b, asd, bsd, mask, norm=np.where(a > 0, a, 1.0))
    if q == "dw_pointwise":
        # dose-to-water（逐步用阻擋本領比換算）的深度曲線：D_w ＝ 換算後的沉積 ÷ 介質密度（同一深度的體素同材質時，
        # 側向加總就是 D_w 的側向積分）；σ 用沉積的相對誤差近似
        rho = phantom.density()

        def dw(r: SimResult) -> tuple[np.ndarray, np.ndarray]:
            if r.dose_to_water_edep is None:
                return np.zeros(len(z)), np.zeros(len(z))
            d = (r.dose_to_water_edep / rho).sum(axis=(1, 2))
            e, s = _idd(r)
            return d, np.where(e > 0, s / np.where(e > 0, e, 1.0), 0.0) * d

        (a, asd), (b, bsd) = dw(ref), dw(test)
        r = metrics.distal_range(z, a, p.get("until_fraction", 0.9)).value
        mask = (z <= min(r, z[metrics.peak_index(a)])) & (a >= 0.05 * a.max())  # 同 idd_pointwise：到峰值
        return _pointwise_outcome(check, a, b, asd, bsd, mask, norm=np.where(a > 0, a, 1.0))
    if q == "idd_gamma":
        (a, _), (b, _) = _idd(ref), _idd(test)
        _, rate = metrics.gamma_1d(z, a, b, dose_tol=p["dose"], dta_mm=p["dta_mm"])
        return Outcome(check, rate >= check.tolerance, rate, 0.0, check.tolerance)
    if q == "lateral_sigma":
        xa, pa, sa = _lateral(ref, phantom, p["depth_mm"], p.get("axis", "x"))
        _, pb, sb = _lateral(test, phantom, p["depth_mm"], p.get("axis", "x"))
        return _diff_outcome(
            check, metrics.gaussian_sigma(xa, pa, sa), metrics.gaussian_sigma(xa, pb, sb), relative=True
        )
    if q == "halo":
        # halo 比例（相對差）；σ：外圈沉積的批次誤差（各體素獨立近似）÷ 總量
        def frac(r: SimResult) -> metrics.Value:
            x, prof, sd = _lateral(r, phantom, p["depth_mm"], p.get("axis", "x"))
            out = np.abs(x) > p["radius_mm"]
            tot = float(prof.sum())
            return metrics.Value(float(prof[out].sum()) / tot, float(np.sqrt(np.sum(sd[out] ** 2))) / tot)

        return _diff_outcome(check, frac(ref), frac(test), relative=True)
    if q == "dw_equals_edep":
        # 全水的假體：dose-to-water 換算後的沉積必須 ≡ 沉積（比值 1）—— 抓「某一類沉積沒進 dose-to-water」
        dw = test.dose_to_water_edep if test.dose_to_water_edep is not None else np.zeros_like(test.edep)
        v = float(abs(dw.sum() / test.edep.sum() - 1))
        return Outcome(check, v <= check.tolerance, v, 0.0, check.tolerance)
    if q == "budget":
        # 每一欄 ÷ 入射能量；容許 ＝ min(容許值, max(5% × 參考值, 2e−5)) ＋ 3.5σ：大欄位看絕對差，小欄位（γ、離子…）看
        # 相對差 —— 不然 0.2% 的絕對容許對 0.02% 的欄位等於沒驗。
        inc = ref.budget["incident"]

        # 電磁帳合併：逸出的 γ、電子與「其他質量變化」（正子互毀的 2m_e 等）一起比 —— GPU 的電子／光子輸運只回報總帳
        em_fields = ("out_gamma", "out_electron", "q_other")

        def merged(b: dict[str, float], sd: bool = False) -> dict[str, float]:
            m = {k: v for k, v in b.items() if k not in ("incident", *em_fields)}
            vals = [b[k] for k in em_fields]
            m["em_balance"] = math.sqrt(sum(v * v for v in vals)) if sd else sum(vals)
            return m

        bref, btest = merged(ref.budget), merged(test.budget)
        sref, stest = merged(ref.budget_sd, sd=True), merged(test.budget_sd, sd=True)
        worst, worst_f, out = 0.0, "", {}
        ok = True
        for f in bref:
            d = (btest[f] - bref[f]) / inc
            sd = math.hypot(sref[f], stest[f]) / inc
            tol = min(check.tolerance, max(0.05 * abs(bref[f]) / inc, 2e-5))
            out[f] = {"ref": bref[f] / inc, "test": btest[f] / inc, "diff": d, "sd": sd, "tol": tol}
            if abs(d) > tol + K_SIGMA * sd:
                ok = False
            if abs(d) - K_SIGMA * sd - tol > worst - check.tolerance:
                worst, worst_f = abs(d) - K_SIGMA * sd - tol + check.tolerance, f
        return Outcome(check, ok, worst + check.tolerance if worst > 0 else 0.0, 0.0, check.tolerance,
                       detail={"fields": out, "worst_field": worst_f})  # fmt: skip
    if q == "category":
        ta, tb = ref.edep.sum(), test.edep.sum()
        ok, out, worst = True, {}, 0.0
        for c in CATEGORIES:
            fa, fb = float(ref.categories[c].sum() / ta), float(test.categories[c].sum() / tb)
            tol = min(check.tolerance, max(0.05 * fa, 5e-4))  # 小類別（離子 ~1%）看相對差
            out[c] = {"ref": fa, "test": fb, "diff": fb - fa, "tol": tol}
            ok &= abs(fb - fa) <= tol
            worst = max(worst, abs(fb - fa) - tol + check.tolerance)
        return Outcome(check, ok, worst, 0.0, check.tolerance, detail={"categories": out})
    if q == "letd":
        (la, lsa), (lb, lsb) = _depth_letd(ref), _depth_letd(test)
        a, _ = _idd(ref)
        r = metrics.distal_range(z, a, p.get("until_fraction", 0.9)).value
        mask = (z <= r) & np.isfinite(la) & np.isfinite(lb)
        return _pointwise_outcome(check, la, lb, metrics.smooth_sd(lsa), metrics.smooth_sd(lsb), mask,
                                  norm=np.where(mask, la, 1.0))  # fmt: skip
    if q in ("exit_energy_mean", "exit_energy_sd", "exit_theta_sigma", "exit_x_sigma", "exit_transmission"):
        bins: ExitBins = p["bins"]
        # 全部加總後擬合、σ 用刪一批的 jackknife；能譜用核心（≥ 10% 峰值）的高斯擬合：尾巴（核反應、大角度散射）由
        # 穿透率與能量去向另外判定
        key, lo, hi, pick = {
            "exit_energy_mean": ("energy", 0.0, bins.e_max_mev, 0),
            "exit_energy_sd": ("energy", 0.0, bins.e_max_mev, 1),
            "exit_theta_sigma": ("theta_x", -bins.t_max_rad, bins.t_max_rad, 1),
            "exit_x_sigma": ("x", -bins.x_max_mm, bins.x_max_mm, 1), "exit_transmission": ("energy", 0.0, 0.0, 2),
        }[q]  # fmt: skip

        def per_batch(r: SimResult) -> metrics.Value:
            rows = np.atleast_2d(r.exit[key])
            if pick == 2:  # 穿透率：每批的機率，平均 ± 標準誤
                return metrics.batch_value([float(h.sum()) for h in rows])
            return metrics.jackknife(rows, lambda h: metrics.histogram_core_fit(lo, hi, h)[pick])

        return _diff_outcome(
            check, per_batch(ref), per_batch(test), relative=q not in ("exit_energy_mean", "exit_transmission")
        )
    if q == "dose_pointwise":
        a, b = ref.edep, test.edep
        mask = a >= p.get("threshold", 0.1) * a.max()
        pw = metrics.pointwise(a, b, ref.edep_sd, test.edep_sd, norm=float(a.max()), tol=check.tolerance, mask=mask)
        frac = float(np.mean(pw.passed[mask])) if mask.any() else math.nan
        need = p.get("min_pass_rate", 1.0)
        return Outcome(check, frac >= need, frac, 0.0, need, detail={"worst": pw.worst + check.tolerance,
                                                                       "points": int(mask.sum())})  # fmt: skip
    if q == "range_map":
        # 每一個 x 欄（y 加總）沿 z 的 R80：側向界面後的射程差
        xs = phantom.x_centers()
        ea, eb = ref.edep.sum(axis=1), test.edep.sum(axis=1)  # (nz, nx)
        sa, sb = np.sqrt((ref.edep_sd**2).sum(axis=1)), np.sqrt((test.edep_sd**2).sum(axis=1))
        lo, hi = p.get("x_range_mm", (-math.inf, math.inf))
        worst, ok, cols = 0.0, True, {}
        for j, x in enumerate(xs):
            if not (lo <= x <= hi) or ea[:, j].max() < p.get("column_threshold", 0.2) * ea.max():
                continue
            o = _diff_outcome(check, metrics.distal_range(z, ea[:, j], 0.8, sa[:, j]),
                              metrics.distal_range(z, eb[:, j], 0.8, sb[:, j]))  # fmt: skip
            cols[f"{x:.1f}"] = o.value
            ok &= o.passed
            if not math.isnan(o.value):
                worst = max(worst, abs(o.value))
        return Outcome(check, ok and bool(cols), worst, 0.0, check.tolerance, detail={"columns": cols})
    raise KeyError(f"Unknown check quantity {q}")


def _pointwise_outcome(
    check: Check,
    a: np.ndarray,
    b: np.ndarray,
    asd: np.ndarray,
    bsd: np.ndarray,
    mask: np.ndarray,
    *,
    norm: float | np.ndarray,
) -> Outcome:
    pw = metrics.pointwise(a, b, asd, bsd, norm=norm, tol=check.tolerance, mask=mask, k=K_POINT)
    if not mask.any():
        return Outcome(check, False, math.nan, math.nan, check.tolerance, detail={"why": "no points to judge"})
    d, s = pw.diff[mask], pw.sd[mask]
    frac = float(np.mean(np.abs(d) <= check.tolerance + K_POINT * s))
    hard = bool(np.all(np.abs(d) <= check.tolerance + K_POINT_MAX * s))
    mean_sd = float(np.sqrt(np.sum(s**2)) / s.size)
    bias_ok = abs(float(d.mean())) <= check.tolerance / 2 + K_SIGMA * mean_sd
    return Outcome(check, frac >= POINT_PASS and hard and bias_ok, float(np.max(np.abs(d))), float(np.max(s)),
                   check.tolerance, detail={"pass_fraction": frac, "within_5sigma": hard, "mean": float(d.mean()),
                                            "mean_ok": bias_ok, "points": int(mask.sum())})  # fmt: skip


def _self(check: Check, phantom: Phantom, r: SimResult) -> Outcome:
    q = check.quantity
    if q == "self_budget_closure":
        b = r.budget
        rest = sum(v for k, v in b.items() if k != "incident")
        d = (b["incident"] - rest) / b["incident"]
        return Outcome(check, abs(d) <= check.tolerance, d, 0.0, check.tolerance)
    if q in ("self_stuck_tracks", "self_lost"):
        # 參考引擎的導航卡住次數、GPU 的堆疊溢位（溢位時粒子就地沉積）次數：都要是 0
        n = float(r.meta.get("stuck_tracks", 0)) + float(r.meta.get("lost", 0))
        return Outcome(check, n <= check.tolerance, n, 0.0, check.tolerance)
    if q == "self_categories_sum":
        tot = sum(v for v in r.categories.values())
        d = float(np.max(np.abs(tot - r.edep)) / max(float(r.edep.max()), 1e-300))
        return Outcome(check, d <= check.tolerance, d, 0.0, check.tolerance)
    raise KeyError(f"Unknown self check {q}")
