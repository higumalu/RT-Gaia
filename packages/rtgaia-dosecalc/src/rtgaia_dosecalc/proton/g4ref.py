"""質子的參考引擎：`g4proton/g4proton.cc`（Geant4 全物理、體素假體、鉛筆束）在 OpenTOPAS 映像裡編譯與執行。

跟 OpenTOPAS 引擎用同一個映像（同一版 Geant4 與資料），但不經 TOPAS：驗證要的計分（依粒子分解、能量去向、
後表面的相空間、可逐項關閉的物理）用自己的程式最直接。結果依輸入的雜湊快取（`SimResult` 的 npz）。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

from ..engines import topas
from ..gpumc.tables import G4_DATA_ENV
from ..physval.model import BUDGET_FIELDS, CATEGORIES, ExitBins, PencilBeam, Phantom, Physics, SimResult, spec_key

SOURCE_DIR = Path(__file__).parent / "g4proton"
VERSION = 4
"""輸出的意義改了就加一（快取鍵的一部分）。"""
DEFAULT_CUT_MM = 0.05
"""產生門檻（range cut）：水裡電子約 60 keV。"""
ENGINE = "g4proton"


def source_digest() -> str:
    h = hashlib.sha256()
    for name in ("g4proton.cc", "CMakeLists.txt"):
        h.update((SOURCE_DIR / name).read_bytes())
    return h.hexdigest()[:16]


def engine_version() -> str:
    return f"{ENGINE} {VERSION} ({topas.IMAGE.rsplit(':', 1)[-1]}, src {source_digest()})"


def status() -> dict[str, Any]:
    return topas.status()


def threads() -> int:
    return int(os.environ.get("RTGAIA_G4PROTON_THREADS", str(max(1, (os.cpu_count() or 2) - 2))))


def _docker(mounts: list[tuple[Path, str, str]], script: str, stdin: str | None, timeout: float) -> str:
    cmd = ["docker", "run", "--rm", "-i", "--user", f"{os.getuid()}:{os.getgid()}", "--entrypoint", "sh"]
    cmd += ["-v", f"{topas.g4data()}:/Applications/G4Data:ro"]
    for host, ctr, mode in mounts:
        cmd += ["-v", f"{host}:{ctr}:{mode}"]
    for k, v in G4_DATA_ENV.items():
        cmd += ["-e", f"{k}=/Applications/G4Data/{v}"]
    cmd += [topas.IMAGE, "-c", script]
    proc = subprocess.run(cmd, input=stdin, capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"g4proton failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-2000:]}")
    return proc.stderr


def build(cache_dir: Path) -> Path:
    """編譯（依原始碼雜湊快取）→ 放執行檔的目錄。"""
    bdir = cache_dir / f"g4proton-build-{source_digest()}"
    if (bdir / "g4proton").exists():
        return bdir
    tmp = Path(tempfile.mkdtemp(prefix="g4proton-build-", dir=cache_dir))
    script = (
        "set -e; cd /work && cmake -DGeant4_DIR=/Applications/GEANT4/geant4-install/lib/cmake/Geant4 /src "
        "> cmake.log 2>&1 && make -j8 > make.log 2>&1"
    )
    _docker([(SOURCE_DIR, "/src", "ro"), (tmp, "/work", "rw")], script, None, timeout=1800)
    if bdir.exists():
        shutil.rmtree(bdir)
    tmp.rename(bdir)
    return bdir


def simulate(
    phantom: Phantom,
    beam: PencilBeam,
    physics: Physics,
    histories: int,
    seed: int,
    *,
    cache_dir: Path,
    batches: int = 20,
    exit_bins: ExitBins | None = None,
    cut_mm: float = DEFAULT_CUT_MM,
    nthreads: int | None = None,
) -> SimResult:
    """跑參考引擎（有快取就讀快取）。`histories` 會取到 `batches` 的倍數。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    per = max(1, histories // batches)
    extra = {"version": VERSION, "src": source_digest(), "image": topas.IMAGE, "batches": batches, "cut": cut_mm,
             "exit": None if exit_bins is None else exit_bins.line()}  # fmt: skip
    key = spec_key(phantom, beam, physics, per * batches, seed, extra)
    path = cache_dir / f"ref-{key}.npz"
    if path.exists():
        return SimResult.from_npz(path)
    # 同一個鍵同時只算一次：另一個行程在算就等它，算完讀快取
    with open(cache_dir / f"ref-{key}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            return SimResult.from_npz(path)
        return _simulate(phantom, beam, physics, per, batches, seed, cache_dir, exit_bins, cut_mm, nthreads, path)


def _simulate(phantom: Phantom, beam: PencilBeam, physics: Physics, per: int, batches: int, seed: int, cache_dir: Path,
              exit_bins: ExitBins | None, cut_mm: float, nthreads: int | None, path: Path) -> SimResult:  # fmt: skip
    if any(m.mean_ev for m in phantom.media):
        raise ValueError("The reference engine does not take a mean excitation energy override yet")
    if phantom.rho is not None:
        # 參考引擎每個材質一個密度：逐體素的密度（病人 CT）要先分成密度段的材質才能比
        raise ValueError("The reference engine takes one density per medium, not a per-voxel density")
    bdir = build(cache_dir)
    with tempfile.TemporaryDirectory(prefix="g4proton-run-", dir=cache_dir) as td:
        work = Path(td)
        phantom.index.tofile(work / "vox.u16")
        (work / "out").mkdir()
        nz, ny, nx = phantom.shape
        dz, dy, dx = phantom.spacing
        lines = [f"grid {nx} {ny} {nz} {dx:.9g} {dy:.9g} {dz:.9g}", *[m.line() for m in phantom.media],
                 "voxels /t/vox.u16", beam.line(), f"physics {physics.mode} {physics.model}", f"cut {cut_mm:.9g}",
                 f"neutrons {physics.neutrons}", f"decay {physics.decay}",
                 f"run {per} {batches} {nthreads or threads()} {seed}", "output /t/out"]  # fmt: skip
        if exit_bins is not None:
            lines.append(exit_bins.line())
        stderr = _docker([(bdir, "/work", "ro"), (work, "/t", "rw")], "/work/g4proton", "\n".join(lines) + "\n",
                         timeout=24 * 3600)  # fmt: skip
        result = read_output(work / "out", phantom, exit_bins)
        result.meta["stuck_tracks"] = stderr.count("GeomNav1002")
        result.meta["engine_version"] = engine_version()
        result.to_npz(path)
    return result


def read_output(out: Path, phantom: Phantom, exit_bins: ExitBins | None) -> SimResult:
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    n = int(summary["histories"])
    b = int(summary["batches"])
    per = n / b
    shape = phantom.shape

    def arr(name: str) -> np.ndarray:
        return np.fromfile(out / name, dtype=np.float64).reshape(shape)

    s, s2 = arr("edep.f64"), arr("edep_b2.f64")
    # 每批總和 x_b：平均 m ＝ Σx_b ／ (B·n)；var(m) ＝ var(x_b) ／ (B·n²)
    var_xb = np.maximum(s2 - s * s / b, 0.0) / max(b - 1, 1)
    sd = np.sqrt(var_xb / b) / per
    cats = {name: arr(f"cat{k}.f64") / n for k, name in enumerate(CATEGORIES)}
    letn, letd = arr("letn.f64"), arr("letd.f64")
    with np.errstate(invalid="ignore", divide="ignore"):
        let = np.where(letd > 0, letn / letd, np.nan)
        # 比值的批次不確定度（delta method）：var(R) ≈ [var N − 2R cov(N,D) + R² var D] ／ (B·d̄²)
        n2, d2, nd = arr("letn_b2.f64"), arr("letd_b2.f64"), arr("letnd_b.f64")
        dof = max(b - 1, 1)
        var_n, var_d = (n2 - letn * letn / b) / dof, (d2 - letd * letd / b) / dof
        cov = (nd - letn * letd / b) / dof
        r = np.nan_to_num(let)
        var_r = np.maximum(var_n - 2 * r * cov + r * r * var_d, 0.0) / (b * (letd / b) ** 2)
        let_sd = np.where(letd > 0, np.sqrt(var_r), np.nan)
    rows = np.asarray(summary["budget_batches"], dtype=np.float64)  # (B, 欄)
    if list(summary["budget_fields"]) != list(BUDGET_FIELDS):
        raise RuntimeError(f"g4proton energy budget fields do not match: {summary['budget_fields']}")
    mean = rows.sum(axis=0) / n
    bsd = rows.std(axis=0, ddof=1) / per / np.sqrt(b) if b > 1 else np.zeros_like(mean)
    ex: dict[str, np.ndarray] = {}
    if exit_bins is not None:
        for name, f in (("energy", "exit_e.f64"), ("theta_x", "exit_t.f64"), ("x", "exit_x.f64")):
            ex[name] = np.fromfile(out / f, dtype=np.float64).reshape(b, -1) / per
    meta = {k: summary[k] for k in ("geant4", "physics_list", "cut_mm", "batches", "threads", "materials")}
    return SimResult(
        engine=ENGINE, edep=s / n, edep_sd=sd, categories=cats, dose_to_water_edep=arr("dw.f64") / n, letd=let,
        budget=dict(zip(BUDGET_FIELDS, map(float, mean), strict=True)),
        budget_sd=dict(zip(BUDGET_FIELDS, map(float, bsd), strict=True)), letd_sd=let_sd, exit=ex, histories=n,
        seconds=float(summary["seconds"]), batches=b, meta=meta,
    )  # fmt: skip
