"""電子輸運的參考程式：`g4electron/g4electron.cc`（Geant4 opt4／opt0、平板、電子筆形束）在 OpenTOPAS 映像裡編譯與執行。

跟 OpenTOPAS 用同一個映像（同一版 Geant4 與資料），但不經 TOPAS：驗證電子要的東西（可以關掉多重散射或能量損失
漲落、後表面一次電子的能量與角度、多重散射截面與修正因子）TOPAS 的參數做不到。結果依輸入的雜湊快取。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ..engines import topas
from .tables import G4_DATA_ENV

SOURCE_DIR = Path(__file__).parent / "g4electron"
VERSION = 1
"""輸出的意義改了就加一（快取鍵的一部分）。"""


def source_digest() -> str:
    h = hashlib.sha256()
    for name in ("g4electron.cc", "CMakeLists.txt"):
        h.update((SOURCE_DIR / name).read_bytes())
    return h.hexdigest()[:16]


def status() -> dict[str, Any]:
    return topas.status()


def threads() -> int:
    return int(os.environ.get("RTGAIA_G4ELECTRON_THREADS", str(max(1, (os.cpu_count() or 2) - 2))))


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
        raise RuntimeError(f"g4electron failed (exit {proc.returncode}): {(proc.stderr or proc.stdout)[-2000:]}")
    return proc.stderr


def build(cache_dir: Path) -> Path:
    """編譯（依原始碼雜湊快取）→ 放執行檔的目錄。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    bdir = cache_dir / f"g4electron-build-{source_digest()}"
    if (bdir / "g4electron").exists():
        return bdir
    tmp = Path(tempfile.mkdtemp(prefix="g4electron-build-", dir=cache_dir))
    script = (
        "set -e; cd /work && cmake -DGeant4_DIR=/Applications/GEANT4/geant4-install/lib/cmake/Geant4 /src "
        "> cmake.log 2>&1 && make -j8 > make.log 2>&1"
    )
    _docker([(SOURCE_DIR, "/src", "ro"), (tmp, "/work", "rw")], script, None, timeout=1800)
    if bdir.exists():
        shutil.rmtree(bdir)
    tmp.rename(bdir)
    return bdir


@dataclass
class Slab:
    """平板與射束：`thickness_mm` 切成 `layers` 層，電子 `energy_mev` 從上游面沿 +z 射入。"""

    energy_mev: float
    thickness_mm: float
    layers: int
    material: str = "G4_WATER"
    physics: str = "opt4"
    msc: bool = True
    fluctuations: bool = True
    cut_mm: float = 0.5
    half_width_mm: float = 500.0
    exit_bins: tuple[int, float, int, float] | None = None
    """(動能格數, 最大動能 MeV, 夾角格數, 最大夾角 rad)：記穿出下游面的一次電子。"""

    def lines(self) -> list[str]:
        opts = ("" if self.msc else " nomsc") + ("" if self.fluctuations else " nofluct")
        out = [f"material {self.material}", f"slab {self.thickness_mm:.9g} {self.layers} {self.half_width_mm:.9g}",
               f"beam {self.energy_mev:.9g}", f"physics {self.physics}{opts}", f"cut {self.cut_mm:.9g}"]  # fmt: skip
        if self.exit_bins is not None:
            ne, emax, nt, tmax = self.exit_bins
            out.append(f"exit {int(ne)} {emax:.9g} {int(nt)} {tmax:.9g}")
        return out


@dataclass
class SlabResult:
    depth_mev: np.ndarray
    """每一層每個歷史平均沉積的能量（MeV）。"""
    exit_e: np.ndarray | None
    exit_t: np.ndarray | None
    summary: dict[str, Any] = field(default_factory=dict)


def _key(slab: Slab, histories: int, seed: int) -> str:
    doc = {"v": VERSION, "src": source_digest(), "image": topas.IMAGE, "lines": slab.lines(), "n": histories,
           "seed": seed}  # fmt: skip
    return hashlib.sha256(json.dumps(doc, sort_keys=True).encode()).hexdigest()[:20]


def simulate(slab: Slab, histories: int, *, seed: int = 1, cache_dir: Path, nthreads: int | None = None) -> SlabResult:
    """跑參考程式（有快取就讀快取）。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = cache_dir / f"g4e-{_key(slab, histories, seed)}.npz"
    with open(cache_dir / f"g4e-{_key(slab, histories, seed)}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not path.exists():
            bdir = build(cache_dir)
            with tempfile.TemporaryDirectory(prefix="g4e-run-", dir=cache_dir) as td:
                work = Path(td)
                (work / "out").mkdir()
                lines = [*slab.lines(), f"run {histories} {nthreads or threads()} {seed}", "output /t/out"]
                _docker([(bdir, "/work", "ro"), (work, "/t", "rw")], "/work/g4electron", "\n".join(lines) + "\n",
                        timeout=24 * 3600)  # fmt: skip
                out = work / "out"
                np.savez(path, depth=np.fromfile(out / "depth.f64"), exit_e=np.fromfile(out / "exit_e.f64"),
                         exit_t=np.fromfile(out / "exit_t.f64"),
                         summary=np.array(json.dumps(json.loads((out / "summary.json").read_text()))))  # fmt: skip
    z = np.load(path, allow_pickle=False)
    has_exit = slab.exit_bins is not None
    return SlabResult(depth_mev=z["depth"], exit_e=z["exit_e"] if has_exit else None,
                      exit_t=z["exit_t"] if has_exit else None, summary=json.loads(str(z["summary"])))  # fmt: skip


def scattering_factors(material: str, cut_mm: float, *, cache_dir: Path) -> list[dict[str, float]]:
    """多重散射截面（1/mm：表上的、即時算的、GS 模型的）、GS 的散射強度修正、Mott 修正因子，0.1–20 MeV 幾個能量。"""
    bdir = build(Path(cache_dir))
    with tempfile.TemporaryDirectory(prefix="g4e-lambda-", dir=cache_dir) as td:
        work = Path(td)
        (work / "out").mkdir()
        lines = [f"material {material}", "slab 10 1 500", "beam 1", "physics opt4", f"cut {cut_mm:.9g}",
                 "run 1 1 1", "lambda", "output /t/out"]  # fmt: skip
        _docker([(bdir, "/work", "ro"), (work, "/t", "rw")], "/work/g4electron", "\n".join(lines) + "\n", timeout=1800)
        rows = []
        for line in (work / "out" / "lambda.txt").read_text().splitlines():
            parts = line.split()
            row = {"energy_mev": float(parts[0])}
            row.update({parts[i]: float(parts[i + 1]) for i in range(1, len(parts) - 1, 2)})
            rows.append(row)
    return rows
