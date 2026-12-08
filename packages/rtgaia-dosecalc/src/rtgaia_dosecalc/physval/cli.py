"""`rtgaia-dosecalc physval`：跑物理驗證套件、寫報告。

    rtgaia-dosecalc physval --data-dir DIR --output DIR [--test ENGINE] [--cases ID ...] [--modes em full]

引擎：
* `g4ref`：參考引擎（Geant4）。可以加變體，驗證驗證機制本身：
  `--test-seed N`（換種子：一定要過）、`--test-cut MM`（換產生門檻：要過）、
  `--test-model BERT|INCLXX`（核模型帶：記錄）、
  `--test-mode em`（受測只開電磁、參考開全部：一定要不過）。
* `gpu`：自己寫的 GPU 質子引擎（`proton.gpu`）。`--knob sp=1.01` 之類故意把物理改錯（變異測試：一定要不過）：
  sp 阻擋本領、msc 多重散射、straggle 能量歧離、inel／el 核反應截面。`--events N,M` 改核事件庫的大小（開發用）。
* 沒有 `--test`：只產生參考解並做參考解自己的一致性判定。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any

from .model import Physics
from .run import Engine, run_suite, write_report


def add_parser(sub: Any) -> None:
    p = sub.add_parser("physval", help="Run the particle physics validation suite")
    p.add_argument("--data-dir", required=True, help="Cache for reference results and builds")
    p.add_argument("--output", required=True)
    p.add_argument("--test", default=None, help="Engine under test: g4ref (variants via --test-*)")
    p.add_argument("--cases", nargs="*", default=None)
    p.add_argument("--modes", nargs="*", default=None)
    p.add_argument("--seed", type=int, default=1)
    p.add_argument("--test-seed", type=int, default=2)
    p.add_argument("--test-cut", type=float, default=None)
    p.add_argument("--test-model", default=None)
    p.add_argument("--test-mode", default=None, help="Force the physics mode of the engine under test")
    p.add_argument("--histories-factor", type=float, default=1.0, help="Scale the histories of every case")
    p.add_argument("--threads", type=int, default=None)
    p.add_argument("--knob", action="append", default=[], help="GPU engine mutation, e.g. sp=1.01 (repeatable)")
    p.add_argument(
        "--neutrons",
        choices=("transport", "kill"),
        default=None,
        help="Neutrons in the reference (default: kill when testing the GPU engine, which only books them)",
    )
    p.add_argument("--test-neutrons", choices=("transport", "kill"), default=None)
    p.add_argument(
        "--mutations",
        action="store_true",
        help="Run the mutation suite on the GPU engine: every deliberate physics error must be caught",
    )
    p.add_argument("--events", default=None, help="Nuclear event bank size per energy point: INELASTIC,ELASTIC")
    p.add_argument("--test-histories-factor", type=float, default=1.0, help="Extra factor for the engine under test")


def _g4ref(cache: Path, *, cut: float | None = None, threads: int | None, factor: float) -> Engine:
    from ..proton import g4ref

    def sim(ph, beam, phys, n, seed, eb):  # type: ignore[no-untyped-def]
        kw: dict[str, Any] = {"cache_dir": cache, "exit_bins": eb, "nthreads": threads}
        if cut is not None:
            kw["cut_mm"] = cut
        return g4ref.simulate(ph, beam, phys, max(10, int(n * factor)), seed, **kw)

    name = "g4ref" if cut is None else f"g4ref(cut {cut} mm)"
    return Engine(name, sim, g4ref.engine_version())


def _gpu(cache: Path, *, knobs: list[str], events: str | None, factor: float) -> Engine:
    from ..proton import gpu
    from . import cases

    kw = {k: float(v) for k, v in (s.split("=", 1) for s in knobs)}
    kn = gpu.Knobs(**kw)
    ev = tuple(int(x) for x in events.split(",")) if events else None
    media = list(dict.fromkeys(m for c in cases.CASES for m in c.phantom().media))
    state: dict[str, Any] = {}

    def sim(ph, beam, phys, n, seed, eb):  # type: ignore[no-untyped-def]
        if "prep" not in state:
            state["prep"] = gpu.prepare(media, cache, model=phys.model, **({"events": ev} if ev else {}))
        return gpu.simulate(state["prep"], ph, beam, phys, max(10, int(n * factor)), seed, exit_bins=eb, knobs=kn)

    name = "gpu" + ("" if not knobs else f"({', '.join(knobs)})")
    return Engine(name, sim, f"{gpu.ENGINE} {gpu.ENGINE_VERSION}")


MUTATIONS: tuple[tuple[str, tuple[str, ...], tuple[str, ...], tuple[str, ...]], ...] = (
    # (變異, 題目, 物理設定, 預期會不過的判定（至少一個）)
    ("sp=1.005", ("water-idd-150",), ("em",), ("r80", "r90")),
    ("sp=0.997", ("water-idd-150",), ("em",), ("r80", "r90")),
    ("msc=1.1", ("thin-water-100",), ("em",), ("exit_theta", "exit_x")),
    ("msc=0.9", ("water-lateral-narrow-150",), ("em",), ("sigma_100", "sigma_140")),
    ("straggle=1.3", ("water-idd-150",), ("em",), ("falloff",)),
    ("inel=1.1", ("water-idd-150",), ("full",), ("peak_entrance", "budget", "idd_pointwise", "category")),
    ("inel=0.9", ("thin-water-100",), ("full",), ("exit_transmission",)),
    ("el=0", ("water-lateral-150",), ("full",), ("halo_80", "halo_140")),
)
"""變異測試：故意把 GPU 引擎的某一項物理改錯，驗證套件至少要有一個預期的判定不過。"""


def _mutations(args: argparse.Namespace, cache: Path, ref: Engine, ref_physics: Any) -> int:
    lines = ["# Mutation tests (sensitivity of the validation to physics errors)", "",
             "| Mutation | Cases | Expected failing checks | Actual failing checks | Result |",
             "|---|---|---|---|---|"]  # fmt: skip
    caught_all = True
    for knob, case_ids, modes, expected in MUTATIONS:
        test = _gpu(cache, knobs=[knob], events=args.events, factor=args.histories_factor * args.test_histories_factor)
        runs = run_suite(ref, test, case_ids=case_ids, modes=modes, reference_physics=ref_physics,
                         test_physics=lambda m: Physics(mode=m, neutrons="kill"), seed=args.seed,
                         test_seed=args.test_seed)  # fmt: skip
        failed = sorted({o.check.id for r in runs for o in r.outcomes if not o.passed})
        errors = [r.error for r in runs if r.error]
        caught = bool(set(failed) & set(expected)) and not errors
        caught_all &= caught
        lines.append(f"| {knob} | {', '.join(case_ids)} ({', '.join(modes)}) | {', '.join(expected)} | "
                     f"{', '.join(failed) or '—'}{'; errors ' + '; '.join(errors) if errors else ''} | "
                     f"{'✅ caught' if caught else '❌ missed'} |")  # fmt: skip
        print(f"[physval] mutation {knob}: {'caught' if caught else 'MISSED'} {failed}", file=sys.stderr, flush=True)
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    (out / "mutations.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"all_caught": caught_all, "report": str(out / "mutations.md")}, ensure_ascii=False))
    return 0


def main(args: argparse.Namespace) -> int:
    cache = Path(args.data_dir) / "physval"
    out = Path(args.output)
    ref = _g4ref(cache, threads=args.threads, factor=args.histories_factor)
    test = None
    if args.test == "g4ref":
        test = _g4ref(cache, cut=args.test_cut, threads=args.threads, factor=args.histories_factor)
    elif args.test == "gpu":
        test = _gpu(cache, knobs=args.knob, events=args.events,
                    factor=args.histories_factor * args.test_histories_factor)  # fmt: skip
    elif args.test is not None:
        print(f"Unknown test engine {args.test}", file=sys.stderr)
        return 2

    ref_neutrons = args.neutrons or ("kill" if args.test == "gpu" or args.mutations else "transport")
    test_neutrons = args.test_neutrons or ref_neutrons

    def ref_physics(mode: str) -> Physics:
        return Physics(mode=mode, neutrons=ref_neutrons)

    def test_physics(mode: str) -> Physics:
        return Physics(mode=args.test_mode or mode, model=args.test_model or "BIC", neutrons=test_neutrons)

    meta = {
        "reference": f"{ref.version} (BIC, seed {args.seed}, neutrons {ref_neutrons})",
        "test": None if test is None else
        f"{test.name} {test.version} ({args.test_model or 'BIC'}, seed {args.test_seed}"
        f"{', only ' + args.test_mode if args.test_mode else ''})",
        "histories_factor": args.histories_factor,
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
    }  # fmt: skip
    if args.mutations:
        return _mutations(args, cache, ref, ref_physics)
    runs = run_suite(
        ref, test, case_ids=args.cases, modes=args.modes, reference_physics=ref_physics, test_physics=test_physics,
        seed=args.seed,
        test_seed=args.test_seed, progress=lambda s: print(f"[physval] {s}", file=sys.stderr, flush=True),
    )  # fmt: skip
    meta["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    doc = write_report(runs, meta, out)
    print(
        json.dumps({"passed": doc["passed"], "runs": len(runs), "report": str(out / "report.md")}, ensure_ascii=False)
    )
    return 0
