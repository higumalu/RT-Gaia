"""已知差異：受測引擎跟參考引擎不一致、原因已經查清楚、有證據的判定。

驗證不靠放寬容許值過關：判定照樣算、照樣不過，只是報告標成「⚠️ 已知差異」並附上原因與證據。如果某一條其實
已經通過（例如修好了），報告會標「已知差異但通過了」—— 清單要跟著更新，不能留著過期的說明。

每一條：(受測引擎的名字開頭, 題目, 物理設定, 判定) → 說明。物理設定或判定寫 "*" 代表全部。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Known:
    engine: str
    case: str
    mode: str
    check: str
    reason: str
    evidence: str
    bound: tuple[str, float] | None = None
    """預期的幅度：("max", x) ＝ 判定量 ≤ x、("min", x) ＝ ≥ x、("abs", x) ＝ |判定量| ≤ x 才算這個已知差異；
    超出 ＝ 另有問題，照樣是不通過。"""

    may_pass: bool = False
    """系統性、貼著門檻的差異（統計起伏時有時剛好過）：通過了也不標「清單要更新」。"""

    def covers(self, value: float) -> bool:
        if self.bound is None:
            return True
        kind, x = self.bound
        if kind == "abs":
            return abs(value) <= x
        return value <= x if kind == "max" else value >= x


K4_REASON = (
    "Range: the GPU is 0.02/0.085/0.1% shorter than Geant4 (70/150/230 MeV; about 0.13 mm at 150 MeV and 0.35 mm"
    " at 230 MeV), so the GPU is 1–2% higher on the rise before the peak. Geant4 loses too little energy: its"
    " true-path correction for multiple scattering is small (the detour costs no extra energy loss), and the delta"
    " electron term is also lower"
)
K4_EVIDENCE = (
    "Mean exit energy for 230 MeV through 200 mm of water: CSDA 134.616; GPU without multiple scattering 134.625"
    " (= CSDA), normal 134.580 (detour −0.045); Geant4 134.679, without delta 134.637, without fluctuations 134.669."
    " R80 ÷ (CSDA × PSTAR detour factor): GPU 1.0007/1.0006/1.0008 (70/150/230 MeV, nearly constant), Geant4"
    " 1.0010/1.0015/1.0018 (growing with energy = missing detour)"
)


KNOWN: tuple[Known, ...] = (
    Known(
        "gpu",
        "water-idd-70",
        "*",
        "idd_gamma",
        "Different energy loss fluctuation models: the GPU uses the restricted Bohr variance (collisions above the"
        " delta threshold are produced explicitly); Geant4 opt4 uses Tmax/β² − tc/2 in its Gaussian regime with"
        " tc < Tmax ≤ 2tc (about 26–50 MeV in water), the unrestricted width, while still producing deltas above the"
        " threshold, so straggling is counted twice. About 28% of the range straggling at 70 MeV comes from this"
        " region, so Geant4's distal fall-off is 1.8% wider and its peak 1% lower; at 150 MeV it is only about 2%"
        " and not visible",
        "Exit energy width for 70 MeV through 36 mm of water: Bohr theory 1.123, GPU 1.131 (+0.6%), Geant4 1.178"
        " (+4.9%), GPU with the Geant4 formula 1.195 (+6.3%); with the same formula the 70 MeV peak-to-entrance"
        " ratio is 5.93 against Geant4's 5.94. Open: Tschalär's higher-order theory is a few percent above Bohr for"
        " such large energy losses, so the truth may lie between the two",
        ("min", 0.97),
    ),  # fmt: skip
    Known(
        "gpu",
        "thin-water-70",
        "em",
        "exit_e_sd",
        "As above (fluctuation model): this case exists to measure that difference",
        "As above",
        ("max", 0.07),
    ),  # fmt: skip
    Known(
        "gpu",
        "thin-ti-10",
        "*",
        "exit_x",
        "Lateral displacement behind a thin high-Z slab: angles agree (0.4%), the GPU displacement is about 5% larger."
        " Geant4 WentzelVI samples the lateral displacement approximately (its correlation with the angle is weak for"
        " high Z and long steps); the GPU uses a random hinge plus individual hard collisions, so the displacement"
        " accumulates from the angle along the path",
        "x/θ ratio from Fermi–Eyges theory (integrating the same scattering power along the path): titanium 10 mm"
        " theory 5.60 mm, GPU 5.51 (−1.6%), Geant4 5.25 (−6.2%); water 100 mm theory 50.2, GPU 49.5 (−1.4%),"
        " Geant4 49.2 (−2.0%); the GPU follows the theory in both materials",
        ("max", 0.08),
    ),  # fmt: skip
)


def _k4() -> tuple[Known, ...]:
    """K4（高能射程）影響的題目：150 MeV 射束的各題與 230 MeV；每一項都有幅度上限。"""
    out = []
    for case, rng, pw, let in (
        ("water-idd-150", 0.2, 0.025, 0.06),
        ("slab-bone-lung", 0.2, 0.025, None),
        ("slab-titanium", 0.2, 0.025, None),
        ("slab-air", 0.2, 0.025, None),
        ("water-idd-230", 0.5, 0.035, 0.08),
    ):
        borderline = case != "water-idd-230"
        checks: list[tuple[str, tuple[str, float]]] = [("r80", ("abs", rng)), ("r90", ("abs", rng))]
        checks.append(("idd_pointwise", ("max", pw)))
        if case in ("slab-bone-lung", "slab-titanium"):
            checks.append(("dw_pointwise", ("max", pw)))
        if let is not None:
            checks.append(("letd", ("max", let)))
        for chk, bound in checks:
            out.append(Known("gpu", case, "*", chk, K4_REASON, K4_EVIDENCE, bound, may_pass=borderline))
    return tuple(out)


KNOWN = KNOWN + _k4()


def lookup(engine: str, case: str, mode: str, check: str, value: float | None = None) -> Known | None:
    """有這一條、而且判定量在預期的幅度裡才算（`value` 是 Outcome.value）。"""
    for k in KNOWN:
        if engine.startswith(k.engine) and k.case == case and k.mode in ("*", mode) and k.check in ("*", check):
            return k if value is None or k.covers(value) else None
    return None
