"""通量最佳化（fluence map optimization）：子射束權重 x ≥ 0，劑量 d ＝ A·x ＋ c（c ＝ 修正項）。

## 求解

外圈：每一輪用 L-BFGS-B（SciPy，函數值與梯度在 GPU 上算）解 min Σ w_t f_t(A x ＋ c) ＋ 平滑項；
解完用**真正的指標**（`goals.metric_value`）檢查每條硬限制，沒達成的權重 × `CONSTRAINT_GROWTH` 再解（最多
`MAX_OUTER` 輪、權重上限 `CONSTRAINT_MAX_WEIGHT`）。目標的權重固定（優先序決定）。

## 做不到的時候（不偷偷放寬）

* **最佳化前的幾何檢查**：target 的下限 ＞ OAR 的上限、兩個結構重疊超過允許的體積 → 直接列出（「PTV 跟脊髓重疊
  2.3 cc：D98 ≥ 57 Gy 跟 Dmax ≤ 45 Gy 不能同時成立」）。
* **最佳化後還沒達成的硬限制**：值、差多少，加上「跟哪幾條在拉扯」—— 在子射束空間裡這條的懲罰梯度跟其他項的梯度
  方向相反（餘弦 < `CONFLICT_COS`）的，依程度排。使用者決定放寬哪條、或把某條改成目標。

## 修正項

c ＝ D_full(x) − A·x：矩陣只有每個子射束 `radius_mm` 以內的劑量、沒有機頭散射與漏射；每次外圈收斂後用完整的 CCCS
（或 Monte Carlo）算一次真正的劑量，差值加回去再解（`correct`）—— 跟著每個射束的通量比例縮放（`Correction`）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from . import goals as gl
from . import objectives as ob
from . import problem as pr

MAX_OUTER = 8
MAX_INNER = 300
CONSTRAINT_MARGIN = 0.005
"""硬限制內部的餘裕（0.5%）：懲罰在條件的邊界上幾乎是 0，不留餘裕常常差一點點。"""
CONSTRAINT_MARGIN_MAX = 0.04
CONFLICT_COS = -0.1
ACTIVE_MARGIN = 0.02
"""達成但差距 ≤ 2% 的硬限制算「停在邊界上」：報告衝突時也算它。"""
OVERLAP_CC_TOL = 0.05


@dataclass
class Problem:
    A: Any
    """CuPy CSR (N_voi, N_beamlet)。"""
    terms: list[ob.Term]
    goals: list[gl.Goal]
    rows: dict[str, Any]
    """structure_id → 在 VOI 裡的列（CuPy int32）。"""
    voxel_cc: float
    correction: Correction | None = None
    smoothing: float = 0.0
    pairs: Any = None
    l1: Any = None
    """每個子射束的線性懲罰係數（CuPy；自動選角的群組稀疏用），None ＝ 沒有。"""
    names: dict[str, str] = field(default_factory=dict)
    samplers: dict[str, Any] = field(default_factory=dict)
    """structure_id → `sampling.Sampler`（有子取樣點的結構：條件在點上評估）。"""
    user_smoothing: float | None = None
    """使用者設定的平滑（MU 效率那一層加大 `smoothing` 之前的值）。"""
    mu_weight: float = 0.0
    """DAO 的 MU 代價：λ × 目標函數起點的值 × (ΣMU ／ 起點的 ΣMU)（線性；目標做到之後 MU 往下降）。"""
    robust: Any = None
    """穩健最佳化（`robust.Robust`）：目標函數與條件的判定都看誤差情境的劑量（`A` 是標稱情境）；None ＝ 只看標稱。"""
    lower: np.ndarray | None = None
    """每個權重的下限／上限（質子 spot 的最小 MU：0 或 ≥ 最小值）；None ＝ [0, ∞)。"""
    upper: np.ndarray | None = None


@dataclass
class FmoResult:
    x: np.ndarray
    dose_voi: np.ndarray
    evaluation: list[dict[str, Any]]
    feasible: bool
    violated: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    overlaps: list[dict[str, Any]]
    history: list[dict[str, Any]]
    seconds: float
    weights: dict[str, float]


@dataclass
class Correction:
    """修正項：真正的劑量（完整 CCCS、真正的開口、Monte Carlo）− 矩陣劑量，**跟著每一組子射束的通量總和縮放**。

    當成常數加回去的話，最佳化以為不管通量怎麼降、矩陣沒算到的散射都還在 —— C 形 core 這種被 target 包住的器官，
    矩陣半徑外的散射有好幾 Gy，最佳化只好把通量壓到幾乎是零（PTV 整個崩掉），下一輪的修正再從崩掉的通量算、越修越偏。
    散射與漏射跟通量成正比：c_g(x) ＝ c_g · Σx_g ／ Σx0_g（g ＝ 一個射束，或整個計畫一組）。"""

    groups: list[tuple[slice, Any, float | None]]
    """(子射束範圍, 修正向量 c_g（VOI，CuPy）, 建立時那一組的通量總和；None ＝ 那一組沒有通量，當常數)。"""

    def dose(self, x: Any) -> Any:
        out = None
        for sl, c, s0 in self.groups:
            term = c if s0 is None else c * (float(x[sl].sum()) / s0)
            out = term if out is None else out + term
        return out

    def grad(self, gd: Any, n: int) -> Any:
        """對子射束的梯度：同一組每個子射束都是 (c_g · ∂f/∂d)／Σx0_g。"""
        import cupy as cp

        g = cp.zeros(n, dtype=cp.float32)
        for sl, c, s0 in self.groups:
            if s0 is not None:
                g[sl] += float(cp.dot(c, gd)) / s0
        return g


def correct(p: Problem, x: Any, true_voi: Any, groups: list[tuple[slice, Any]] | None = None) -> None:
    """在通量 x 時真正的劑量是 `true_voi`（或每組 `groups` ＝ [(子射束範圍, 那一組真正的劑量)]）→ `p.correction`：
    x 處 `dose_of` 剛好等於真正的劑量，通量改變時修正項跟著那一組的通量比例縮放。"""
    import cupy as cp

    x = cp.asarray(x, dtype=cp.float32)
    n = int(x.shape[0])
    parts = groups if groups is not None else [(slice(0, n), true_voi)]
    out: list[tuple[slice, Any, float | None]] = []
    # 通量幾乎是 0 的組當常數：除以很小的 Σx0 的話梯度爆掉（全部 MU ≈ 1e-7 時每段的梯度都是 ＋5000，再也長不回來）
    floor = max(float(x.sum()) * 1e-6, 1e-3)
    for sl, t in parts:
        xm = cp.zeros_like(x)
        xm[sl] = x[sl]
        s0 = float(x[sl].sum())
        out.append((sl, cp.asarray(t, dtype=cp.float32) - p.A @ xm, s0 if s0 > floor else None))
    p.correction = Correction(out)


def correction_grad(p: Problem, gd: Any) -> Any:
    """修正項對子射束的梯度（沒有修正項 → 0）。"""
    import cupy as cp

    n = int(p.A.shape[1])
    return p.correction.grad(gd, n) if p.correction is not None else cp.zeros(n, dtype=cp.float32)


def dose_of(p: Problem, x: Any) -> Any:
    d = p.A @ x
    return d + p.correction.dose(x) if p.correction is not None else d


def evaluate(p: Problem, dose_voi: Any) -> list[dict[str, Any]]:
    """每條條件在 VOI 劑量上的值（CCCS／修正後）。CI 的 PIV 用 VOI 裡的體素（身體在 VOI 裡）。"""
    import cupy as cp

    d_all = dose_voi if isinstance(dose_voi, np.ndarray) else cp.asnumpy(dose_voi)
    sd = {sid: structure_doses(p, sid, d_all) for sid in p.rows}

    def dvc(ref: float) -> float:
        return float((d_all >= ref).sum()) * p.voxel_cc

    return gl.evaluate(p.goals, sd, dvc)


def structure_doses(p: Problem, sid: str, d_all: np.ndarray) -> gl.StructureDoses:
    """一個結構的劑量：有子取樣點就是點上的內插（NaN 鄰居不參與），沒有就是體素中心。"""
    smp = p.samplers.get(sid)
    if smp is None:
        return gl.StructureDoses(doses=d_all[cp_rows(p, sid)], voxel_cc=p.voxel_cc)
    peak = smp.peak
    near_max = (lambda cc, floor: peak.near_max(d_all, cc, floor)) if peak is not None else None
    return gl.StructureDoses(doses=sample(p, sid, d_all), voxel_cc=smp.point_cc, near_max=near_max,
                             inner=peak.inner if peak is not None else ())  # fmt: skip


def cp_rows(p: Problem, sid: str) -> np.ndarray:
    import cupy as cp

    return cp.asnumpy(p.rows[sid])


def sample(p: Problem, sid: str, values_voi: np.ndarray) -> np.ndarray:
    """VOI 上的量 → 這個結構的評估點（子取樣點或體素中心）。"""
    import cupy as cp

    smp = p.samplers.get(sid)
    if smp is None:
        return values_voi[cp_rows(p, sid)]
    return cp.asnumpy(smp.take_known(cp.asarray(values_voi, dtype=cp.float32))).astype(np.float64)


def overlaps(p: Problem) -> list[dict[str, Any]]:
    """硬限制兩兩之間的幾何衝突：target 的下限高於 OAR 的上限、而兩者重疊的體積超過允許的。"""
    import cupy as cp

    out = []
    lows = [t for t in p.terms if t.role == "constraint" and t.kind in ("under", "dvh_under")]
    highs = [t for t in p.terms if t.role == "constraint" and t.kind in ("over", "dvh_over")]
    for lo in lows:
        for hi in highs:
            if lo.dose <= hi.dose or lo.goal_id == hi.goal_id:
                continue
            both = cp.intersect1d(lo.rows, hi.rows)
            n = int(both.size)
            if n == 0:
                continue
            cc = n * p.voxel_cc
            # target 最多可以有 (1 − v) 的體積低於下限；OAR 最多可以有 v 的體積高於上限
            lo_allow = (1.0 - lo.fraction) * int(lo.rows.size) if lo.kind == "dvh_under" else 0
            hi_allow = hi.fraction * int(hi.rows.size) if hi.kind == "dvh_over" else 0
            if n > lo_allow + hi_allow and cc > OVERLAP_CC_TOL:
                out.append({"low_goal": lo.goal_id, "high_goal": hi.goal_id, "overlap_cc": round(cc, 3),
                            "low_gy": lo.dose, "high_gy": hi.dose})  # fmt: skip
    return out


def _fun(p: Problem, terms: list[ob.Term], scale: float = 1.0) -> Any:
    """目標函數 × `scale`（讓起點的值是 1 左右：L-BFGS-B 的停止條件是相對的，值太小會提早停）。"""
    import cupy as cp

    At = p.A.T.tocsr()

    def f(xh: np.ndarray) -> tuple[float, np.ndarray]:
        x = cp.asarray(xh, dtype=cp.float32)
        if p.robust is not None:
            val, gx = p.robust.value_grad(p, terms, x)
        else:
            d = dose_of(p, x)
            val, gd, _parts = ob.total(terms, d)
            gx = At @ gd
            if p.correction is not None:
                gx = gx + p.correction.grad(gd, int(x.shape[0]))
        if p.smoothing > 0:
            sv, sg = ob.smoothness(x, p.pairs, p.smoothing)
            val += sv
            gx = gx + sg
        if p.l1 is not None:
            val += float(cp.dot(p.l1, x))
            gx = gx + p.l1
        return float(val) * scale, cp.asnumpy(gx).astype(np.float64) * scale

    return f


def _status(p: Problem, d: Any, x: Any = None) -> dict[str, dict[str, Any]]:
    if p.robust is not None and x is not None:
        return {r["goal_id"]: r for r in p.robust.evaluate(p, x)}
    return {r["goal_id"]: r for r in evaluate(p, d)}


def bounds(p: Problem, n: int) -> list[tuple[float, float | None]]:
    if p.lower is None and p.upper is None:
        return [(0.0, None)] * n
    lo = np.zeros(n) if p.lower is None else np.asarray(p.lower, dtype=np.float64)
    hi = None if p.upper is None else np.asarray(p.upper, dtype=np.float64)
    return [(float(lo[i]), None if hi is None or not np.isfinite(hi[i]) else float(hi[i])) for i in range(n)]


def initial_x(p: Problem, rx_gy: float, target_rows: Any) -> np.ndarray:
    """全部子射束一樣大，target 平均劑量 ＝ 處方。"""
    import cupy as cp

    x = cp.ones(p.A.shape[1], dtype=cp.float32)
    d = dose_of(p, x)
    m = float(cp.mean(d[target_rows])) if target_rows is not None and int(target_rows.size) else float(cp.mean(d))
    return cp.asnumpy(x * (rx_gy / max(m, 1e-9))).astype(np.float64)


def solve(
    p: Problem, x0: np.ndarray, *, max_outer: int = MAX_OUTER, max_inner: int = MAX_INNER, progress: Any = None,
    locks_hard: bool = False,
) -> FmoResult:  # fmt: skip
    import cupy as cp
    from scipy.optimize import minimize

    t0 = time.time()
    by_goal = {g.goal_id: g for g in p.goals}
    box = bounds(p, len(x0))
    x = np.clip(np.asarray(x0, dtype=np.float64), [b[0] for b in box], [np.inf if b[1] is None else b[1] for b in box])
    history = []
    geom = overlaps(p)
    # 硬限制在內部多留一點餘裕（只改懲罰項的劑量，判定用真正的條件）；還沒達成的每輪餘裕加倍
    for t in p.terms:
        if t.role == "constraint":
            t.extra.setdefault("goal_dose", t.dose)
            t.extra["margin"] = CONSTRAINT_MARGIN
            _apply_margin(t)
    best: tuple[int, float, float, np.ndarray] | None = None
    stale = 0
    for outer in range(max_outer):
        f0, _g = _fun(p, p.terms)(x)
        scale = 1.0 / f0 if f0 > 0 else 1.0
        res = minimize(_fun(p, p.terms, scale), x, jac=True, method="L-BFGS-B", bounds=box,
                       options={"maxiter": max_inner, "maxcor": 20, "ftol": 1e-12, "gtol": 1e-10})  # fmt: skip
        x = np.maximum(res.x, 0.0)
        d = dose_of(p, cp.asarray(x, dtype=cp.float32))
        st = _status(p, d, cp.asarray(x, dtype=cp.float32))
        bad = [t for t in p.terms if t.role == "constraint" and (locks_hard or not is_lock(t.goal_id))
               and st.get(t.goal_id, {}).get("status") == "fail"]  # fmt: skip
        v = violation(p, st, include_locks=locks_hard)
        obj = objective_shortfall(p, st)
        history.append({"outer": outer, "objective": float(res.fun), "iterations": int(res.nit),
                        "violated": len({t.goal_id for t in bad}), "violation": round(v, 5)})  # fmt: skip
        if progress is not None:
            progress((outer + 1) / max_outer)
        # 做不到的時候保留沒達成的條數最少、其次違反最少的那一輪（一樣的話目標比較好的）；不再進步就停 —— 硬加權重
        # 只會讓計畫越來越怪。條數先比：互相矛盾的兩條做不到時，其他硬限制不該跟著差一點點（以前只看總量，挑到脊髓
        # 超 0.3%、總量少一點的那一輪）
        n_bad = len({t.goal_id for t in bad})
        if best is None or (n_bad, v) < (best[0], best[1] - 1e-6) or (
            n_bad == best[0] and abs(v - best[1]) <= 1e-6 and obj < best[2]
        ):
            best = (n_bad, v, obj, x.copy())
            stale = 0
        else:
            stale += 1
        if not bad or stale >= 2:
            break
        grown = False
        for t in bad:
            if t.weight < ob.CONSTRAINT_MAX_WEIGHT:
                t.weight = min(ob.CONSTRAINT_MAX_WEIGHT, t.weight * ob.CONSTRAINT_GROWTH)
                grown = True
            if t.extra["margin"] < CONSTRAINT_MARGIN_MAX:
                t.extra["margin"] = min(CONSTRAINT_MARGIN_MAX, 2 * t.extra["margin"])
                _apply_margin(t)
                grown = True
        if not grown:
            break
    if best is not None:
        x = best[3]
    d = dose_of(p, cp.asarray(x, dtype=cp.float32))
    evaluation = [r for r in (p.robust.evaluate(p, cp.asarray(x, dtype=cp.float32)) if p.robust is not None
                              else evaluate(p, d)) if not is_lock(r["goal_id"])]  # fmt: skip
    st = {r["goal_id"]: r for r in evaluation}
    violated = [
        {"goal_id": gid, "label": by_goal[gid].label(), "value": st[gid]["value"], "margin": st[gid]["margin"]}
        for gid in dict.fromkeys(t.goal_id for t in p.terms if t.role == "constraint" and not is_lock(t.goal_id))
        if st.get(gid, {}).get("status") == "fail"
    ]
    conflicts = _conflicts(p, d, [v["goal_id"] for v in violated]) if violated else []
    return FmoResult(
        x=x, dose_voi=cp.asnumpy(d), evaluation=evaluation, feasible=not violated, violated=violated,
        conflicts=conflicts, overlaps=geom, history=history, seconds=time.time() - t0,
        weights={t.goal_id or t.kind: t.weight for t in p.terms},
    )  # fmt: skip


LOCK = "#lock"
EFFICIENCY_DEFAULT = 1.0
"""MU 效率那一層的通量平滑權重（`objectives.smoothness` 的 scale）。"""
LOCK_WEIGHT_FACTOR = 10.0
"""鎖的權重 ＝ 原目標權重 × 10，固定（不像使用者的硬限制沒達成就加碼）：鎖只保護優先序，跟使用者的硬限制衝突時
硬限制贏（違反量、加碼、Monte Carlo 的餘裕都只算使用者的硬限制）。"""
LOCK_SLACK = 0.005
"""依優先序最佳化：沒達成的目標鎖在達成值往差的方向 0.5%（硬限制的內部餘裕會再往好的方向 0.5%，約等於原值）。"""


def is_lock(goal_id: str) -> bool:
    return goal_id.endswith(LOCK)


def unlocked(p: Problem) -> Problem:
    """拿掉依優先序加的鎖（取捨的錨點、導航用：要探索目標之間的取捨，不能被鎖住）。"""
    import dataclasses

    return dataclasses.replace(
        p, terms=[t for t in p.terms if not is_lock(t.goal_id)], goals=[g for g in p.goals if not is_lock(g.goal_id)]
    )


def _lock_goal(g: gl.Goal, value: float | None) -> gl.Goal | None:
    """一條目標在這一層做到的值 → 之後的層不能讓它變差的硬限制（達成的鎖在條件值，沒達成的鎖在達成值）。"""
    import dataclasses

    if value is None:
        return None
    worse_is_higher = g.op == "<="
    met = value <= g.value if worse_is_higher else value >= g.value
    if met:
        lock = g.value
    else:
        lock = value * (1 + LOCK_SLACK) if worse_is_higher else value * (1 - LOCK_SLACK)
    return dataclasses.replace(g, goal_id=g.goal_id + LOCK, role="constraint", value=float(lock))


def solve_prioritized(p: Problem, x0: np.ndarray, *, progress: Any = None, efficiency: float = 0.0) -> FmoResult:
    """依優先序最佳化（lexicographic；Breedveld et al., Med Phys 2009 的 2pεc 的精神）：

    1. 硬限制 ＋ 優先序最高的目標（＋ 正常組織項）→ 解；
    2. 這一層每條目標做到的值鎖成內部的硬限制（達成的鎖在條件值，沒達成的鎖在達成值），換下一層；
    3. `efficiency` > 0：最後一層也鎖住，只留硬限制與鎖、加通量平滑（權重 `efficiency`）再解一次 —— 劑量差不多好
       的通量很多（兩顆小病灶的放射手術特別多），沒有這一步最佳化會停在很尖、MU 很多的那種；這一步在不讓任何
       目標變差的前提下挑最平滑的（PROTEAS 58 個方向的 IMRT：9322 → 5368 MU；C 形 1666 → 1093）。這時鎖跟硬限制
       一樣會加碼（之後還原）；
    4. 全部目標照原本的權重放回去（給葉片序列與 DAO 用），鎖留著；平滑留在問題裡。

    只用權重（10 的次方）的話，二次懲罰會在幾個目標之間取一個平衡：C 形假體的 PTV D95 ≥ 50 停在 49.4，因為
    D10 ≤ 55 與正常組織項一起往下拉；照優先序的話優先序 1 先做滿，後面的只能在不破壞它的範圍裡做。"""
    import dataclasses

    by_goal = {g.goal_id: g for g in p.goals}
    objectives = [t for t in p.terms if t.role == "objective" and t.goal_id in by_goal]
    levels = sorted({by_goal[t.goal_id].priority for t in objectives})
    if len(levels) <= 1 and efficiency <= 0:
        return solve(p, x0, progress=progress)
    base_terms = list(p.terms)
    base_goals = list(p.goals)
    regular = [t for t in base_terms if t.role != "objective" or t.goal_id not in by_goal]
    locks: list[ob.Term] = []
    lock_goals: list[gl.Goal] = []
    x = x0
    res: FmoResult | None = None
    for i, lev in enumerate(levels):
        level_terms = [dataclasses.replace(t, extra=dict(t.extra)) for t in objectives
                       if by_goal[t.goal_id].priority == lev]  # fmt: skip
        p.terms = [*regular, *locks, *level_terms]
        p.goals = [*base_goals, *lock_goals]
        res = solve(p, x, progress=None if progress is None else (lambda f, i=i: progress((i + f) / len(levels))))
        x = res.x
        if i == len(levels) - 1 and efficiency <= 0:
            break
        st = {r["goal_id"]: r for r in res.evaluation}
        for t in level_terms:
            g = by_goal[t.goal_id]
            if any(lg.goal_id == g.goal_id + LOCK for lg in lock_goals):
                continue
            lg = _lock_goal(g, (st.get(g.goal_id) or {}).get("value"))
            if lg is None:
                continue
            lock_goals.append(lg)
            for lt in pr.goal_terms(lg, p.rows[lg.structure_id], p.samplers.get(lg.structure_id), p.voxel_cc):
                lt.weight = LOCK_WEIGHT_FACTOR * ob.priority_weight(g)
                locks.append(lt)
    if efficiency > 0:
        p.terms = [*regular, *locks]
        p.goals = [*base_goals, *lock_goals]
        user_smoothing = float(p.smoothing)
        p.smoothing = max(user_smoothing, float(efficiency))
        saved = [(t, t.weight) for t in locks]
        res = solve(p, x, max_outer=4, locks_hard=True)
        for t, w in saved:  # 這一層加碼的鎖還原：之後的修正輪、DAO 還是讓使用者的硬限制優先
            t.weight = w
        # 平滑留著（之後的修正輪不會把通量又調尖）；sliding window 的開口模型就是通量，它最後幾輪跟硬限制拉扯時
        # 只用使用者設定的平滑（`user_smoothing`）
        p.user_smoothing = user_smoothing
    p.terms = [*regular, *locks, *objectives]
    p.goals = [*base_goals, *lock_goals]
    assert res is not None
    return res


def violation(p: Problem, st: dict[str, dict[str, Any]], include_locks: bool = False) -> float:
    """硬限制違反的總量：Σ max(0, −餘裕)／|條件值|（相對值，不同單位可以相加）。"""
    out = 0.0
    for g in p.goals:
        r = st.get(g.goal_id)
        if g.role != "constraint" or (is_lock(g.goal_id) and not include_locks):
            continue
        if r and r["status"] == "fail" and r["margin"] is not None:
            out += -float(r["margin"]) / max(abs(g.value), 1e-6)
    return out


def objective_shortfall(p: Problem, st: dict[str, dict[str, Any]]) -> float:
    """目標沒做到的量（權重同懲罰項）：保留最佳的一輪時當第二個比較條件。"""
    out = 0.0
    for g in p.goals:
        r = st.get(g.goal_id)
        if g.role == "objective" and r and r["status"] == "fail" and r["margin"] is not None:
            out += ob.priority_weight(g) * -float(r["margin"]) / max(abs(g.value), 1e-6)
    return out


def _apply_margin(t: ob.Term) -> None:
    """上限類（≤）往下、下限類（≥）往上收 margin。"""
    up = t.kind in ("over", "mean_over", "dvh_over", "geud_over", "nto")
    m = float(t.extra.get("margin") or 0.0)
    t.dose = float(t.extra.setdefault("goal_dose", t.dose)) * ((1.0 - m) if up else (1.0 + m))


def _conflicts(p: Problem, d: Any, violated_ids: list[str]) -> list[dict[str, Any]]:
    """沒達成的硬限制 → 跟它拉扯的條件（子射束空間的梯度方向相反）。"""
    import dataclasses

    import cupy as cp

    At = p.A.T.tocsr()
    grads: dict[str, Any] = {}
    status = {r["goal_id"]: r for r in evaluate(p, d)}
    goal_of = {g.goal_id: g for g in p.goals}
    for t in p.terms:
        v, gd = ob.value_grad(t, d)
        if v <= 0:
            # 剛好停在邊界上的硬限制（達成、差距 ≤ ACTIVE_MARGIN）也在拉扯：用收緊一點的劑量算它的方向
            r, g = status.get(t.goal_id), goal_of.get(t.goal_id)
            if t.role != "constraint" or not r or r["status"] != "pass" or r["margin"] is None or g is None:
                continue
            if r["margin"] > ACTIVE_MARGIN * max(abs(g.value), 1e-6):
                continue
            up = t.kind in ("over", "mean_over", "dvh_over", "geud_over")
            tight = dataclasses.replace(t, dose=t.dose * ((1 - 2 * ACTIVE_MARGIN) if up else (1 + 2 * ACTIVE_MARGIN)))
            v, gd = ob.value_grad(tight, d)
            if v <= 0:
                continue
        gx = At @ gd
        key = t.goal_id or t.kind
        grads[key] = gx if key not in grads else grads[key] + gx
    out = []
    for gid in violated_ids:
        gk = grads.get(gid)
        if gk is None:
            continue
        nk = float(cp.linalg.norm(gk)) or 1.0
        rivals = []
        for other, go in grads.items():
            if other == gid:
                continue
            c = float(cp.dot(gk, go)) / (nk * (float(cp.linalg.norm(go)) or 1.0))
            if c < CONFLICT_COS:
                rivals.append({"goal_id": other, "cos": round(c, 3)})
        rivals.sort(key=lambda r: r["cos"])
        out.append({"goal_id": gid, "with": rivals[:4]})
    return out
