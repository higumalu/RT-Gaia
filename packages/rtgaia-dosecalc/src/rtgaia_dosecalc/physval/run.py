"""驗證套件的執行與報告：每一題 × 每個物理設定 → 參考解、受測結果、每個判定 → `results.json`、`report.md`。

受測引擎是一個 `Engine`：名字 ＋ `simulate(phantom, beam, physics, histories, seed, exit_bins) -> SimResult`。
參考引擎本身也可以當受測引擎（換種子、換門檻、換核模型）—— 那是「驗證驗證機制」：
* 換種子 → 一定要過（容許值不能比統計雜訊還緊）；
* 只有電磁 vs 全物理 → 一定要不過（驗證要抓得到少了核反應）；
* 換產生門檻 → 要過（結果不該依賴門檻）；
* BIC vs BERT／INCLXX → 只記錄（核模型帶）。
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import cases as cases_mod
from . import known as known_mod
from .cases import Case
from .checks import Outcome, evaluate
from .model import ExitBins, PencilBeam, Phantom, Physics, SimResult

Simulate = Callable[[Phantom, PencilBeam, Physics, int, int, ExitBins | None], SimResult]


@dataclass
class Engine:
    name: str
    simulate: Simulate
    version: str = ""


@dataclass
class CaseRun:
    case: str
    mode: str
    level: str
    title: str
    outcomes: list[Outcome] = field(default_factory=list)
    reference_seconds: float = 0.0
    test_seconds: float = 0.0
    error: str | None = None

    @property
    def passed(self) -> bool:
        """全部通過，或沒過的都是已知差異。"""
        return self.error is None and all(o.passed or o.known is not None for o in self.outcomes)

    @property
    def stale_known(self) -> list[str]:
        """列在已知差異、其實通過了的判定（清單要更新）。"""
        return [o.check.id for o in self.outcomes if o.passed and o.known is not None and not o.known.may_pass]


def run_suite(
    reference: Engine,
    test: Engine | None,
    *,
    case_ids: Iterable[str] | None = None,
    modes: Iterable[str] | None = None,
    reference_physics: Callable[[str], Physics] | None = None,
    test_physics: Callable[[str], Physics] | None = None,
    test_histories_factor: float = 1.0,
    seed: int = 1,
    test_seed: int = 2,
    progress: Callable[[str], None] | None = None,
) -> list[CaseRun]:
    """`test` 為 None 時只做參考解自己的一致性判定（self_*）。"""
    ref_phys = reference_physics or (lambda m: Physics(mode=m))
    tst_phys = test_physics or (lambda m: Physics(mode=m))
    wanted = set(case_ids) if case_ids else None
    want_modes = set(modes) if modes else None
    out: list[CaseRun] = []
    for case in cases_mod.CASES:
        if wanted is not None and case.id not in wanted:
            continue
        ph = case.phantom()
        for mode in case.modes:
            if want_modes is not None and mode not in want_modes:
                continue
            run = CaseRun(case.id, mode, case.level, case.title)
            if progress:
                progress(f"{case.id} [{mode}]")
            try:
                t0 = time.time()
                ref = reference.simulate(ph, case.beam, ref_phys(mode), case.histories, seed, case.exit_bins)
                run.reference_seconds = time.time() - t0
                tst = None
                if test is not None:
                    t0 = time.time()
                    n = int(case.histories * test_histories_factor)
                    tst = test.simulate(ph, case.beam, tst_phys(mode), n, test_seed, case.exit_bins)
                    run.test_seconds = time.time() - t0
                for chk in case.checks_for(mode):
                    if tst is None and not chk.quantity.startswith("self_"):
                        continue
                    # self_ 判定看受測的那一份（沒有受測時看參考解）
                    if chk.quantity.startswith("self_"):
                        o = evaluate(chk, ph, tst if tst is not None else ref, None)
                    else:
                        o = evaluate(_with_bins(chk, case), ph, ref, tst)
                    if test is not None:
                        o.known = known_mod.lookup(test.name, case.id, mode, chk.id, o.value)
                    run.outcomes.append(o)
            except Exception as exc:  # noqa: BLE001 - 一題壞掉不能讓整份報告沒有
                run.error = f"{type(exc).__name__}: {exc}"
            out.append(run)
    return out


def _with_bins(chk: Any, case: Case) -> Any:
    if chk.quantity.startswith("exit_") and "bins" not in chk.params:
        from dataclasses import replace

        return replace(chk, params={**chk.params, "bins": case.exit_bins})
    return chk


def _num(v: Any) -> Any:
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def to_json(runs: list[CaseRun], meta: dict[str, Any]) -> dict[str, Any]:
    def outcome(o: Outcome) -> dict[str, Any]:
        c = asdict(o.check)
        c["params"] = {k: (asdict(v) if hasattr(v, "__dataclass_fields__") else v) for k, v in o.check.params.items()}
        return {
            "check": c, "passed": o.passed,
            "known": None if o.known is None else {"reason": o.known.reason, "evidence": o.known.evidence},
            "value": _num(o.value), "sd": _num(o.sd), "limit": _num(o.limit),
            "reference": _num(o.reference), "test": _num(o.test),
            "detail": json.loads(json.dumps(o.detail, default=str)),
        }  # fmt: skip

    return {
        "meta": meta,
        "passed": all(r.passed for r in runs),
        "known_failures": sum(1 for r in runs for o in r.outcomes if not o.passed and o.known is not None),
        "stale_known": [f"{r.case}/{r.mode}/{c}" for r in runs for c in r.stale_known],
        "runs": [
            {"case": r.case, "mode": r.mode, "level": r.level, "title": r.title, "passed": r.passed, "error": r.error,
             "reference_seconds": r.reference_seconds, "test_seconds": r.test_seconds,
             "outcomes": [outcome(o) for o in r.outcomes]}
            for r in runs
        ],
    }  # fmt: skip


def _fmt(v: float | None, unit: str) -> str:
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return "—"
    if unit in ("relative", "÷ peak", "÷ incident", "of total deposit", "÷ integral", "÷ histories", "pass rate"):
        return f"{v * 100:+.3f}%" if unit != "pass rate" else f"{v * 100:.2f}%"
    return f"{v:+.4g} {unit}"


def to_markdown(runs: list[CaseRun], meta: dict[str, Any]) -> str:
    lines = [f"# Physics validation report: {meta.get('test') or '(reference only)'} vs {meta.get('reference')}", ""]
    lines += [f"* {k}: {v}" for k, v in meta.items()]
    n_ok = sum(r.passed for r in runs)
    lines += ["", f"**{n_ok}/{len(runs)} cases passed**", ""]
    lines += [
        (
            "✅ passed · ⚠️ known difference (cause established, see each case) · ❌ failed · ❗ listed as a known "
            "difference but passed (update the list)"
        ),
        "",
    ]
    lines += ["| Case | Physics | Checks | Result |", "|---|---|---|---|"]
    for r in runs:
        bad = [o.check.id for o in r.outcomes if not o.passed and o.known is None]
        warn = [o.check.id for o in r.outcomes if not o.passed and o.known is not None]
        if r.error:
            verdict = "💥 " + r.error
        else:
            parts = (["❌ " + ", ".join(bad)] if bad else []) + (["⚠️ " + ", ".join(warn)] if warn else [])
            parts += ["❗ " + ", ".join(r.stale_known)] if r.stale_known else []
            verdict = "; ".join(parts) or "✅"
        lines.append(f"| {r.case} | {r.mode} | {len(r.outcomes)} | {verdict} |")
    for r in runs:
        lines += ["", f"## {r.case} ({r.mode}, {r.level})", "", r.title, ""]
        if r.error:
            lines += [f"Did not run: `{r.error}`"]
            continue
        lines += [f"Reference {r.reference_seconds:.0f} s, test {r.test_seconds:.0f} s", ""]
        lines += [
            "| Check | Reference | Test | Difference/value | Limit | Result | Rationale |",
            "|---|---|---|---|---|---|---|",
        ]
        for o in r.outcomes:
            u = o.check.unit
            ref = "—" if o.reference is None else f"{o.reference:.5g}"
            tst = "—" if o.test is None else f"{o.test:.5g}"
            mark = ("❗" if o.known is not None else "✅") if o.passed else ("⚠️" if o.known is not None else "❌")
            lines.append(
                f"| {o.check.id} | {ref} | {tst} | {_fmt(o.value, u)} | {_fmt(o.limit, u)} "
                f"| {mark} "
                f"| {o.check.rationale} |"
            )
            if o.known is not None:
                lines.append(f"| ↳ known difference | {o.known.reason}; evidence: {o.known.evidence} | | | | | |")
            if o.check.quantity == "budget":
                f = o.detail.get("fields", {})
                parts = [
                    f"{k} {v['ref'] * 100:.3f}%→{v['test'] * 100:.3f}%" for k, v in f.items() if abs(v["ref"]) > 1e-5
                ]
                lines.append(f"| ↳ energy budget | {'; '.join(parts)} | | | | | |")
            if o.check.quantity == "category":
                c = o.detail.get("categories", {})
                parts = [f"{k} {v['ref'] * 100:.2f}%→{v['test'] * 100:.2f}%" for k, v in c.items()]
                lines.append(f"| ↳ categories | {'; '.join(parts)} | | | | | |")
    return "\n".join(lines) + "\n"


def write_report(runs: list[CaseRun], meta: dict[str, Any], out_dir: Path) -> dict[str, Any]:
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = to_json(runs, meta)
    (out_dir / "results.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1), encoding="utf-8")
    (out_dir / "report.md").write_text(to_markdown(runs, meta), encoding="utf-8")
    return doc
