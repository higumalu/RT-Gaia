"""在限制的 GPU 記憶體下跑一個劑量計算或逆向計畫的工作封包：記錄行程（含子行程）的 GPU 記憶體峰值、耗時、成敗與附註。
用來確認顯示卡記憶體比較小（例如 12 GB、8 GB）時照樣能用 GPU 算完，而不是記憶體不足失敗。

    uv run python scripts/check-gpu-memory.py <工作封包的 in 目錄> [...] --limit-gb 11 [--engine cccs]

`--limit-gb` 限制的是 CuPy 的記憶體池（CUDA context、NVRTC、cuFFT 另外約 0.5–1 GB）：模擬 12 GB 的卡用 11，8 GB 用 7。
逆向計畫只做一個候選、不做錨點（記憶體峰值一樣，時間短）。封包先複製到暫存目錄，原本的不動。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path


def _descendants(pid: int) -> set[int]:
    out = {pid}
    changed = True
    while changed:
        changed = False
        for p in Path("/proc").iterdir():
            if not p.name.isdigit() or int(p.name) in out:
                continue
            try:
                ppid = int((p / "stat").read_text().split(")")[-1].split()[1])
            except (OSError, IndexError, ValueError):
                continue
            if ppid in out:
                out.add(int(p.name))
                changed = True
    return out


def _gpu_mib(pids: set[int]) -> int:
    r = subprocess.run(["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
                       capture_output=True, text=True, check=False)  # fmt: skip
    total = 0
    for line in r.stdout.splitlines():
        parts = [x.strip() for x in line.split(",")]
        if len(parts) == 2 and parts[0].isdigit() and int(parts[0]) in pids:
            total += int(parts[1]) if parts[1].isdigit() else 0
    return total


def run_one(src: Path, limit_gb: float | None, engine: str | None, keep: bool) -> dict:
    work = Path(tempfile.mkdtemp(prefix="gpu-mem-"))
    inp = work / "in"
    shutil.copytree(src, inp)
    doc = json.loads((inp / "input.json").read_text())
    planning = "scenario" in doc
    if planning:
        opts = doc["scenario"].setdefault("options", {})
        opts.update({"candidates": 1, "anchors": False})
        (inp / "input.json").write_text(json.dumps(doc))
    out = work / "out"
    out.mkdir()
    sub = "plan" if planning else "run"
    cmd = [sys.executable, "-m", "rtgaia_dosecalc", sub, "--input", str(inp), "--output", str(out)]
    if engine and not planning:
        cmd += ["--engine", engine]
    env = dict(os.environ)
    if limit_gb:
        env["CUPY_GPU_MEMORY_LIMIT"] = str(int(limit_gb * 1024**3))
    t0 = time.time()
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    peak = [0]
    done = threading.Event()

    def sample() -> None:
        while not done.is_set():
            peak[0] = max(peak[0], _gpu_mib(_descendants(proc.pid)))
            done.wait(0.5)

    th = threading.Thread(target=sample, daemon=True)
    th.start()
    log, _ = proc.communicate()
    done.set()
    th.join()
    res: dict = {"input": str(src), "kind": "plan" if planning else (engine or doc.get("engine")), "limit_gb": limit_gb,
                 "exit": proc.returncode, "seconds": round(time.time() - t0, 1), "peak_gpu_mib": peak[0]}  # fmt: skip
    rj = out / "result.json"
    if rj.exists():
        r = json.loads(rj.read_text())
        res["notes"] = r.get("notes") or []
        if planning:
            res["candidates"] = [{"kind": c.get("kind"), "feasible": c.get("feasible"), "mu": c.get("total_mu")}
                                 for c in r.get("candidates", [])]  # fmt: skip
    ej = out / "error.json"
    if ej.exists():
        res["error"] = json.loads(ej.read_text())
    if proc.returncode != 0:
        res["log_tail"] = log.strip().splitlines()[-6:]
    if keep:
        res["work"] = str(work)
    else:
        shutil.rmtree(work, ignore_errors=True)
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", type=Path)
    ap.add_argument("--limit-gb", type=float, default=None, help="CuPy 記憶體池上限（GB）；不給 ＝ 不限制")
    ap.add_argument("--engine", default=None, help="劑量計算封包改用這個引擎（gpu、cccs）")
    ap.add_argument("--keep", action="store_true", help="留下暫存目錄（看輸出）")
    args = ap.parse_args()
    bad = 0
    for src in args.inputs:
        r = run_one(src, args.limit_gb, args.engine, args.keep)
        print(json.dumps(r, ensure_ascii=False), flush=True)
        bad += r["exit"] != 0
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
