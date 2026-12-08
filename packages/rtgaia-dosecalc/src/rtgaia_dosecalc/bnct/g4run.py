"""BNCT 的參考引擎：`g4bnct/g4bnct.cc`（Geant4 中子＋光子、S(α,β)、體素假體、圓盤射源）在 OpenTOPAS 映像裡編譯與執行。

跟 `proton/g4ref.py` 同一個做法：同一個映像（Geant4 11.4.2、G4NDL 4.7.1），程式依原始碼雜湊編譯一次、結果依輸入雜湊
快取。輸出是**每個射源粒子**的量（`BnctSim`）；換成每個監測量（MU）的分量圖在 `engine.py`。

* kerma 法（日常輸出）：中子 track-length × 由 G4NDL 算的 kerma 係數（`kerma.py`）→ 硼（每 ppm）、氮、快中子。
* 光子：照常輸運，直接計分沉積能量（¹H(n,γ) 2.2 MeV、射束 γ、¹⁰B 的 478 keV、Cl 的捕獲 γ 都在內）。
* 直接沉積法（驗證）：依來源標記分的沉積能量（硼、氮、其他中子反應），跟 kerma 法互驗。

**熱散射資料**：病人計算用 ENDF/B-VIII.0 的 S(α,β)（CERN 發佈的
`ThermalScattering_XS_JEFF33_TSL_ENDFB80_HighPrecision`；跟 OpenMC 的交叉驗證在 1 % 內）。依序找：`RTGAIA_G4BNCT_TSL`
（目錄；`builtin` ＝ 強制用 G4NDL 4.7.1 自帶的，水的 H 是 JEFF-3.3）→ `RTGAIA_DATA_DIR/bnct-tsl/` 裡
`scripts/install-bnct-tsl.py` 裝好的那份 → 都沒有才用自帶的（`status()` 會提醒）。替代的目錄執行時掛在 G4NDL 的
ThermalScattering 上（唯讀，不改共用的資料）。熱中子通量與硼劑量對這份資料敏感：JEFF-3.3 對 ENDF/B-VIII.0 在水中
差 2–3%（見 `validate.py`）。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from ..engines import topas
from ..gpumc.tables import G4_DATA_ENV
from . import kerma
from .materials import Material
from .source import BeamSource

SOURCE_DIR = Path(__file__).parent / "g4bnct"
VERSION = 1
"""輸出的意義改了就加一（快取鍵的一部分）。"""
ENGINE = "g4bnct"
DEFAULT_CUT_MM = 0.5
MEV_TO_J = 1.602176634e-13
_BATCH = re.compile(r"batch (\d+)/(\d+)")
QUANTITIES = ("boron", "nitrogen", "fast", "photon", "thermal_flux", "epithermal_flux", "fast_flux")
"""g4bnct 的 q0…q6。"""


TSL_ENV = "RTGAIA_G4BNCT_TSL"
TSL_PROBE = Path("Inelastic") / "CrossSection" / "h_water.z"
"""熱散射目錄要有水的 H（只檢查這個；其他材質的檔案缺了，用到時 Geant4 自己會報錯）。"""


RECOMMENDED_TSL = "ThermalScattering_XS_JEFF33_TSL_ENDFB80_HighPrecision"
"""病人計算用的熱散射資料（ENDF/B-VIII.0 的 S(α,β)；`scripts/install-bnct-tsl.py` 從 CERN 下載）。"""
TSL_SUBDIR = "bnct-tsl"
"""`RTGAIA_DATA_DIR` 底下放安裝好的熱散射資料的子目錄。"""


def installed_tsl_dir() -> Path | None:
    """`RTGAIA_DATA_DIR/bnct-tsl/` 裡安裝好的建議資料（沒有 → None）。"""
    data_dir = os.environ.get("RTGAIA_DATA_DIR", "").strip()
    if not data_dir:
        return None
    cand = Path(data_dir).expanduser() / TSL_SUBDIR / RECOMMENDED_TSL
    return cand if (cand / TSL_PROBE).is_file() else None


def tsl_dir() -> Path | None:
    """病人計算的熱散射資料：`RTGAIA_G4BNCT_TSL`（`builtin` ＝ G4NDL 自帶的）→ 安裝好的建議資料 → 自帶的（None）。"""
    v = os.environ.get(TSL_ENV, "").strip()
    if v.lower() == "builtin":
        return None
    if v:
        return Path(v).expanduser()
    return installed_tsl_dir()


def tsl_id(path: Path | None) -> str:
    """熱散射資料的識別（快取鍵與報告用）：自帶的是 G4NDL 的名稱；替代的是目錄名 ＋ 水的截面檔雜湊。"""
    if path is None:
        return f"{kerma.G4NDL} built-in"
    probe = Path(path) / TSL_PROBE
    if not probe.is_file():
        raise FileNotFoundError(f"Not a Geant4 ThermalScattering directory (no {TSL_PROBE}): {path}")
    return f"{Path(path).resolve().name} {hashlib.sha256(probe.read_bytes()).hexdigest()[:12]}"


def source_digest() -> str:
    h = hashlib.sha256()
    for name in ("g4bnct.cc", "CMakeLists.txt"):
        h.update((SOURCE_DIR / name).read_bytes())
    return h.hexdigest()[:16]


def engine_version() -> str:
    return f"{ENGINE} {VERSION} ({topas.IMAGE.rsplit(':', 1)[-1]}, {kerma.G4NDL}, src {source_digest()})"


def status() -> dict[str, Any]:
    st = topas.status()
    if st["ready"] and not kerma.available():
        return {"ready": False, "reason": f"No Geant4 neutron data ({kerma.G4NDL}) in {kerma.g4ndl_dir().parent}"}
    tsl = tsl_dir()
    if st["ready"] and tsl is not None and not (tsl / TSL_PROBE).is_file():
        return {"ready": False, "reason": f"{TSL_ENV} is not a Geant4 ThermalScattering directory: {tsl}"}
    if st["ready"] and tsl is None and os.environ.get(TSL_ENV, "").strip().lower() != "builtin":
        st = {**st, "warning": f"Using the thermal scattering data built into {kerma.G4NDL} (JEFF-3.3); the recommended"
                               f" ENDF/B-VIII.0 set is not installed (scripts/install-bnct-tsl.py)"}
    return st


def threads() -> int:
    """預設 8 個執行緒：BNCT 的中子歷史很長，機器是大家共用的。"""
    return int(os.environ.get("RTGAIA_G4BNCT_THREADS", "8"))


def _docker(mounts: list[tuple[Path, str, str]], script: str, stdin: str | None, timeout: float,
            label: str | None = None, on_batch: Any = None, tsl: Path | None = None) -> str:  # fmt: skip
    """在映像裡跑；回 stderr。`on_batch(完成批數, 總批數)`：g4bnct 每跑完一批印一行，邊跑邊回報。
    `tsl`：替代的熱散射目錄，掛在 G4NDL 的 ThermalScattering 上。"""
    cmd = ["docker", "run", "--rm", "-i", "--user", f"{os.getuid()}:{os.getgid()}", "--entrypoint", "sh"]
    if label:
        cmd += ["--label", f"{topas.LABEL}={label}"]
    cmd += ["-v", f"{topas.g4data()}:/Applications/G4Data:ro"]
    if tsl is not None:
        ndl = G4_DATA_ENV["G4NEUTRONHPDATA"]
        cmd += ["-v", f"{Path(tsl).resolve()}:/Applications/G4Data/{ndl}/ThermalScattering:ro"]
    for host, ctr, mode in mounts:
        cmd += ["-v", f"{host}:{ctr}:{mode}"]
    for k, v in G4_DATA_ENV.items():
        cmd += ["-e", f"{k}=/Applications/G4Data/{v}"]
    cmd += [topas.IMAGE, "-c", script]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                            bufsize=1)  # fmt: skip
    assert proc.stdin is not None and proc.stderr is not None
    proc.stdin.write(stdin or "")
    proc.stdin.close()
    lines: list[str] = []
    for line in proc.stderr:
        lines.append(line)
        if len(lines) > 4000:
            del lines[:2000]
        m = _BATCH.match(line)
        if m and on_batch is not None:
            on_batch(int(m.group(1)), int(m.group(2)))
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise
    err = "".join(lines)
    if rc != 0:
        raise RuntimeError(f"g4bnct failed (exit {rc}): {err[-2000:]}")
    return err


def build(cache_dir: Path) -> Path:
    """編譯（依原始碼雜湊快取）→ 放執行檔的目錄。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    bdir = cache_dir / f"g4bnct-build-{source_digest()}"
    if (bdir / "g4bnct").exists():
        return bdir
    with open(cache_dir / "g4bnct-build.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (bdir / "g4bnct").exists():
            return bdir
        tmp = Path(tempfile.mkdtemp(prefix="g4bnct-build-", dir=cache_dir))
        script = (
            "set -e; cd /work && cmake -DGeant4_DIR=/Applications/GEANT4/geant4-install/lib/cmake/Geant4 /src "
            "> cmake.log 2>&1 && make -j8 > make.log 2>&1"
        )
        _docker([(SOURCE_DIR, "/src", "ro"), (tmp, "/work", "rw")], script, None, timeout=1800)
        if bdir.exists():
            shutil.rmtree(bdir)
        tmp.rename(bdir)
    return bdir


# ── 假體 ──────────────────────────────────────────────────────────────────────


@dataclass
class VoxelPhantom:
    """體素假體：角在原點，體素 (i,j,k) 的中心在 ((i+½)dx, (j+½)dy, (k+½)dz) mm。"""

    shape: tuple[int, int, int]
    """(nz, ny, nx)。"""
    spacing: tuple[float, float, float]
    """(dz, dy, dx) mm。"""
    materials: list[Material]
    index: np.ndarray
    """(nz, ny, nx) uint16。"""

    def __post_init__(self) -> None:
        self.index = np.ascontiguousarray(self.index, dtype=np.uint16)
        if self.index.shape != tuple(self.shape):
            raise ValueError(f"index shape {self.index.shape} ≠ {self.shape}")
        if self.index.size and int(self.index.max()) >= len(self.materials):
            raise ValueError("index has a material number beyond materials")

    @property
    def voxel_volume_cm3(self) -> float:
        dz, dy, dx = self.spacing
        return dz * dy * dx / 1000.0

    def density(self) -> np.ndarray:
        return np.array([m.density for m in self.materials], dtype=np.float64)[self.index]

    def nitrogen_fraction(self) -> np.ndarray:
        return np.array([m.nitrogen_fraction for m in self.materials], dtype=np.float64)[self.index]

    def centers(self, axis: int) -> np.ndarray:
        """axis 0 ＝ z、1 ＝ y、2 ＝ x 的體素中心（mm）。"""
        return (np.arange(self.shape[axis]) + 0.5) * self.spacing[axis]

    def extent_mm(self) -> tuple[float, float, float]:
        """(x, y, z) 的長度。"""
        return (self.shape[2] * self.spacing[2], self.shape[1] * self.spacing[1], self.shape[0] * self.spacing[0])

    def digest(self) -> str:
        h = hashlib.sha256()
        h.update(json.dumps([self.shape, self.spacing, [m.line(0) for m in self.materials]]).encode())
        h.update(self.index.tobytes())
        return h.hexdigest()[:16]


def kerma_sets(materials: list[Material]) -> tuple[np.ndarray, list[int]]:
    """材質 → 依組成去重的 kerma 表（(3 × 組數, 能量點數) float64）與每個材質的組號。真空的組全是 0。"""
    keys: dict[tuple[tuple[str, float], ...], int] = {}
    rows: list[np.ndarray] = []
    krow: list[int] = []
    n_e = len(kerma.energies())
    for m in materials:
        key = m.composition_key()
        if key not in keys:
            keys[key] = len(rows)
            rows.append(kerma.material_kerma(dict(key)) if key else np.zeros((3, n_e)))
        krow.append(keys[key])
    return np.concatenate(rows, axis=0), krow


# ── 結果 ──────────────────────────────────────────────────────────────────────


@dataclass
class BnctSim:
    """每個射源粒子的平均（÷ 歷史數）。劑量 Gy、通量 cm⁻²；`*_sd` 是相對不確定度（1σ，批次法；沒有值的 NaN）。"""

    boron_gy_per_ppm: np.ndarray
    nitrogen_gy: np.ndarray
    fast_gy: np.ndarray
    photon_gy: np.ndarray
    thermal_flux: np.ndarray
    epithermal_flux: np.ndarray
    fast_flux: np.ndarray
    sd: dict[str, np.ndarray]
    direct: dict[str, np.ndarray]
    """直接沉積法的劑量（Gy／射源粒子）：boron（輸運時放了 ¹⁰B 才有，按輸運的濃度，**不是**每 ppm）、nitrogen、fast；
    以及 count_boron、count_nitrogen（每個體素的反應次數／射源粒子）。"""
    budget: dict[str, float]
    histories: int
    seconds: float
    meta: dict[str, Any] = field(default_factory=dict)

    ARRAYS = ("boron_gy_per_ppm", "nitrogen_gy", "fast_gy", "photon_gy", "thermal_flux", "epithermal_flux",
              "fast_flux")  # fmt: skip

    def to_npz(self, path: Any) -> None:
        arrays = {k: getattr(self, k) for k in self.ARRAYS}
        arrays.update({f"sd_{k}": v for k, v in self.sd.items()})
        arrays.update({f"direct_{k}": v for k, v in self.direct.items()})
        meta = {"budget": self.budget, "histories": self.histories, "seconds": self.seconds, "meta": self.meta}
        np.savez_compressed(path, __meta__=np.frombuffer(json.dumps(meta).encode(), dtype=np.uint8), **arrays)

    @classmethod
    def from_npz(cls, path: Any) -> BnctSim:
        with np.load(path) as z:
            meta = json.loads(bytes(z["__meta__"]).decode())
            return cls(
                **{k: z[k] for k in cls.ARRAYS},
                sd={k[3:]: z[k] for k in z.files if k.startswith("sd_")},
                direct={k[7:]: z[k] for k in z.files if k.startswith("direct_")},
                budget=meta["budget"], histories=meta["histories"], seconds=meta["seconds"], meta=meta["meta"],
            )  # fmt: skip


# ── 執行 ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Placement:
    """射源圓盤在假體座標（mm）的中心與射束方向。"""

    centre_mm: tuple[float, float, float]
    axis: tuple[float, float, float] = (0.0, 0.0, 1.0)


def world_half_mm(phantom: VoxelPhantom, place: Placement, source: BeamSource, margin_mm: float = 50.0) -> float:
    ex = phantom.extent_mm()
    pts = [abs(v) for v in ex] + [abs(c) + source.radius_mm for c in place.centre_mm]
    return max(pts) + margin_mm


def simulate(
    phantom: VoxelPhantom,
    source: BeamSource,
    place: Placement,
    histories: int,
    seed: int,
    *,
    cache_dir: Path,
    batches: int = 10,
    thermal: bool = True,
    world: str = "air",
    cut_mm: float = DEFAULT_CUT_MM,
    nthreads: int | None = None,
    label: str | None = None,
    on_batch: Any = None,
    keep: bool = True,
    tsl: Path | None | str = "env",
) -> BnctSim:
    """跑參考引擎（有快取就讀快取）。`histories` 會取到 `batches` 的倍數。`keep=False`：結果不留在快取（病人的計算，
    每個都不一樣；驗證題才留）。`tsl`：熱散射資料目錄；"env" ＝ 照 `RTGAIA_G4BNCT_TSL`，None ＝ G4NDL 自帶的。"""
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    tsl_path = tsl_dir() if tsl == "env" else (Path(tsl) if tsl is not None else None)
    tsl_name = tsl_id(tsl_path)
    per = max(1, histories // batches)
    doc = {
        "v": VERSION, "src": source_digest(), "image": topas.IMAGE, "kerma": kerma.table_digest(),
        "phantom": phantom.digest(), "source": source.digest_doc(), "place": [place.centre_mm, place.axis],
        "n": per * batches, "batches": batches, "seed": seed, "thermal": thermal, "world": world, "cut": cut_mm,
    }  # fmt: skip
    if tsl_path is not None:
        doc["tsl"] = tsl_name
    key = hashlib.sha256(json.dumps(doc, sort_keys=True, default=str).encode()).hexdigest()[:16]
    path = cache_dir / f"bnct-{key}.npz"
    if path.exists():
        return BnctSim.from_npz(path)
    with open(cache_dir / f"bnct-{key}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists():
            return BnctSim.from_npz(path)
        bdir = build(cache_dir)
        with tempfile.TemporaryDirectory(prefix="g4bnct-run-", dir=cache_dir) as td:
            work = Path(td)
            phantom.index.tofile(work / "vox.u16")
            table, krow = kerma_sets(phantom.materials)
            np.ascontiguousarray(table, dtype=np.float64).tofile(work / "kerma.f64")
            (work / "source.txt").write_text(source.g4_text(place.centre_mm, place.axis), encoding="utf-8")
            (work / "out").mkdir()
            nz, ny, nx = phantom.shape
            dz, dy, dx = phantom.spacing
            e = kerma.energies()
            lines = [
                f"grid {nx} {ny} {nz} {dx:.9g} {dy:.9g} {dz:.9g}",
                *[m.line(krow[i]) for i, m in enumerate(phantom.materials)],
                "voxels /t/vox.u16",
                f"kerma /t/kerma.f64 {table.shape[0] // 3} {len(e)} {e[0]:.12g} {e[-1]:.12g}",
                "source /t/source.txt",
                f"thermal {'on' if thermal else 'off'}",
                f"world {world} {world_half_mm(phantom, place, source):.6g}",
                f"cut {cut_mm:.9g}",
                f"run {per} {batches} {nthreads or threads()} {seed}",
                "output /t/out",
            ]
            stderr = _docker([(bdir, "/work", "ro"), (work, "/t", "rw")], "/work/g4bnct", "\n".join(lines) + "\n",
                             timeout=48 * 3600, label=label, on_batch=on_batch, tsl=tsl_path)  # fmt: skip
            result = read_output(work / "out", phantom)
            result.meta["thermal_data"] = tsl_name
            result.meta["stuck_tracks"] = stderr.count("GeomNav1002")
            result.meta["engine_version"] = engine_version()
            result.meta["source_id"] = source.id
            result.meta["thermal_scattering"] = thermal
            if keep:
                result.to_npz(path)
    return result


def read_output(out: Path, phantom: VoxelPhantom) -> BnctSim:
    summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    n = int(summary["histories"])
    b = int(summary["batches"])
    shape = phantom.shape
    vol = phantom.voxel_volume_cm3
    mass_kg = phantom.density() * vol / 1000.0

    def arr(name: str) -> np.ndarray:
        return np.fromfile(out / name, dtype=np.float64).reshape(shape)

    means: dict[str, np.ndarray] = {}
    sds: dict[str, np.ndarray] = {}
    for k, name in enumerate(QUANTITIES):
        s, s2 = arr(f"q{k}_s.f64"), arr(f"q{k}_s2.f64")
        # 每批總和 x_b：平均 ＝ Σx_b／n；相對不確定度 ＝ √(var(x_b)／B)／平均（B 批、每批同樣多歷史）
        var_xb = np.maximum(s2 - s * s / b, 0.0) / max(b - 1, 1)
        with np.errstate(invalid="ignore", divide="ignore"):
            rel = np.where(s > 0, np.sqrt(var_xb * b) / s, np.nan)
        means[name] = s / n
        sds[name] = rel
    with np.errstate(invalid="ignore", divide="ignore"):
        # kerma 法：Σ 步長[mm] × k[Gy·cm²] ÷ 10 ÷ 體積[cm³]；通量：Σ 步長 ÷ 10 ÷ 體積
        to_fluence = 1.0 / (10.0 * vol)
        photon = np.where(mass_kg > 0, means["photon"] * MEV_TO_J / mass_kg, 0.0)

        def dose(edep: np.ndarray) -> np.ndarray:
            return np.where(mass_kg > 0, edep / n * MEV_TO_J / mass_kg, 0.0)

        direct = {
            "boron": dose(arr("dir_b.f64")), "nitrogen": dose(arr("dir_n.f64")), "fast": dose(arr("dir_f.f64")),
            "count_boron": arr("cnt_b.f64") / n, "count_nitrogen": arr("cnt_n.f64") / n,
        }  # fmt: skip
    rows = np.asarray(summary["budget_batches"], dtype=np.float64)
    budget = dict(zip(summary["budget_fields"], map(float, rows.sum(axis=0) / n), strict=True))
    meta = {k: summary[k] for k in ("geant4", "physics_list", "cut_mm", "batches", "threads", "materials",
                                     "thermal_scattering")}  # fmt: skip
    meta["reactions_per_history"] = {k: v / n for k, v in summary["reactions"].items()}
    return BnctSim(
        boron_gy_per_ppm=means["boron"] * to_fluence, nitrogen_gy=means["nitrogen"] * to_fluence,
        fast_gy=means["fast"] * to_fluence, photon_gy=photon, thermal_flux=means["thermal_flux"] * to_fluence,
        epithermal_flux=means["epithermal_flux"] * to_fluence, fast_flux=means["fast_flux"] * to_fluence,
        sd=sds, direct=direct, budget=budget, histories=n, seconds=float(summary["seconds"]), meta=meta,
    )  # fmt: skip
