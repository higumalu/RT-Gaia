"""MR → CT 配準的公開基準（腦）：剛性對 fiducial 真值、擾動起點、多序列的循環一致性；形變的「沒動的地方被拉多少」與
「找回已知形變」。

資料（RIRE，Vanderbilt；CC BY 3.0 US；不在 repo 裡；`--data`，預設 `.rtgaia/validation-data/registration/rire/`）：
* `training_001/`：CT ＋ MR（T1、T2、PD 與各自的 rectified）＋ `transformations/ct_<seq>.standard`（fiducial 的真值：
  CT 八個角落在 MR 的位置）。
* `patient_<nnn>/`：CT ＋ 兩個以上的 MR 序列，沒有公開的真值（只做循環一致性與形變）。
MetaImage，原點 0、方向單位矩陣：世界座標 ＝ 索引 × 間距（RIRE 的座標慣例，體素中心）。

測試（`--tests`）：
* `gold`：training_001 每個 MR 序列剛性配到 CT，誤差 ＝ CT 八個角落經配準到 MR 的位置跟真值的距離（mm；RIRE 給的
  點），以及 CT 頭部（HU > −500）的平均誤差（`head_mm`）。
* `starts`：training_001 的 T1 的座標先轉 ±`--rot` 度、移 ±`--shift` mm（`--starts` 組，固定種子），再配一次，誤差同上。
* `cycle`：每個病人 MR_a → CT、MR_b → CT、MR_b → MR_a：T_a ∘ T_ba 跟 T_b 在 CT 頭部的平均差（mm）。沒有真值，量的是
  自洽：差很大 ＝ 至少一個錯。
* `pipeline`：跟配準工作一樣從病例的對位開始（沒有 REG ＝ 單位矩陣）：training_001 的 T1 只留頭頂那一端的
  `--keep` 比例的層、座標轉 ±`--rot` 度、移 ±`--far` mm，剛性 → MIND，在 MR 拍到的腦裡跟真值比（剛性、剛性 ＋ 形變）。
* `deform`：MR 照剛性（training_001 用真值）放到 CT 的工作網格，① 原樣跑形變：腦裡的位移幾乎都是假的（MR 的扭曲
  與姿勢差只有一點）；② CT 套一個已知的平滑形變（腦裡平均 `--known-mm`）當 fixed：腦裡跟已知形變的差。
  `--methods`：`mind`、`bspline:<mi|lncc|mse>`、`demons`；`--params` 給每個方法的參數（JSON）。

    uv run python scripts/validate-registration-mr-ct.py
    uv run python scripts/validate-registration-mr-ct.py --tests gold,starts --device cpu
    uv run python scripts/validate-registration-mr-ct.py --tests deform --methods bspline:mi --json out.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA = ROOT / ".rtgaia" / "validation-data" / "registration" / "rire"
SEQUENCES = ("T1", "T2", "PD", "T1_rectified", "T2_rectified", "PD_rectified", "MP-RAGE")
DEFAULT_TESTS = "gold,starts,cycle,pipeline,deform"
DEFAULT_METHODS = "mind,bspline:mi,bspline:lncc,demons"
FAIL_MM = 5.0


def _grid(size: Any, spacing: Any, origin: Any = (0.0, 0.0, 0.0),
          direction: Any = (1, 0, 0, 0, 1, 0, 0, 0, 1), frame: str = "RIRE") -> Any:  # fmt: skip
    from rtgaia_geom import Grid

    return Grid(size=tuple(int(v) for v in size), spacing=tuple(float(v) for v in spacing),
                origin=tuple(float(v) for v in origin), direction=tuple(float(v) for v in direction),
                frame_of_reference_uid=frame)  # fmt: skip


AXES = {"L": (1, 0, 0), "R": (-1, 0, 0), "P": (0, 1, 0), "A": (0, -1, 0), "H": (0, 0, 1), "F": (0, 0, -1)}


def orientation(folder: Path) -> tuple[float, ...]:
    """`header.ascii` 的「Patient orientation := P : F : R」（索引 i、j、k 增加的方向）→ 方向矩陣（row-major，第 c 欄 ＝
    索引軸 c）。mhd 一律寫 LPH，矢狀的 MP-RAGE 也是 —— 照 mhd 讀會把它當軸向。"""
    header = folder / "header.ascii"
    text = header.read_text(errors="replace") if header.is_file() else ""
    m = re.search(r"Patient orientation\s*:=\s*([A-Z])\s*:\s*([A-Z])\s*:\s*([A-Z])", text)
    cols = [AXES[c] for c in m.groups()] if m else [AXES["L"], AXES["P"], AXES["H"]]
    return tuple(float(v) for v in np.asarray(cols, dtype=np.float64).T.ravel())


def read_volume(folder: Path) -> tuple[np.ndarray, Any] | None:
    """`<folder>/*.mhd` → (陣列 (z, y, x) float32, 網格)：原點 0、方向照 `header.ascii`。"""
    import SimpleITK as sitk

    mhd = next(iter(sorted(folder.glob("*.mhd"))), None)
    if mhd is None:
        return None
    img = sitk.ReadImage(str(mhd))
    return sitk.GetArrayFromImage(img).astype(np.float32), _grid(img.GetSize(), img.GetSpacing(),
                                                                 direction=orientation(folder))  # fmt: skip


def read_standard(path: Path) -> tuple[np.ndarray, np.ndarray]:
    """`.standard`：八列「編號 x y z new_x new_y new_z」→ (CT 的點, MR 的點)。"""
    rows = [ln.split() for ln in path.read_text().splitlines() if re.match(r"\s*[1-8]\s+-?\d", ln)]
    a = np.asarray([[float(v) for v in r[1:7]] for r in rows], dtype=np.float64)
    return a[:, :3], a[:, 3:]


def apply(m: np.ndarray, pts: np.ndarray) -> np.ndarray:
    return pts @ m[:3, :3].T + m[:3, 3]


def rotation(rx: float, ry: float, rz: float) -> np.ndarray:
    cx, sx, cy, sy, cz, sz = np.cos(rx), np.sin(rx), np.cos(ry), np.sin(ry), np.cos(rz), np.sin(rz)
    x = np.array([[1, 0, 0], [0, cx, -sx], [0, sx, cx]])
    y = np.array([[cy, 0, sy], [0, 1, 0], [-sy, 0, cy]])
    z = np.array([[cz, -sz, 0], [sz, cz, 0], [0, 0, 1]])
    return z @ y @ x


def moved_grid(grid: Any, p: np.ndarray) -> Any:
    """同一份影像、座標整個套上剛性 p（新世界 ＝ p · 舊世界）：方向 ＝ R·D、原點 ＝ R·o ＋ t。"""
    d = np.asarray(grid.direction, dtype=np.float64).reshape(3, 3)
    return _grid(grid.size, grid.spacing, apply(p, np.asarray(grid.origin, dtype=np.float64)[None])[0],
                 (p[:3, :3] @ d).ravel(), grid.frame_of_reference_uid)  # fmt: skip


def rigid(engine: Any, ar: Any, f: tuple[np.ndarray, Any], m: tuple[np.ndarray, Any], device: str) -> Any:
    """跟配準工作一樣的呼叫（兩邊都用身體遮罩、互資訊、強度質心起點）。"""
    return engine.register_rigid(f[0], f[1], m[0], m[1], fixed_mask=ar.body_mask(f[0], f[1]),
                                 moving_mask=ar.body_mask(m[0], m[1]), device=device)  # fmt: skip


def corner_error(m2f: np.ndarray, ct_pts: np.ndarray, mr_pts: np.ndarray) -> np.ndarray:
    """配準（MR → CT）把 CT 的點送到 MR 的 M⁻¹·p，跟真值 MR 的點比。"""
    return np.linalg.norm(apply(np.linalg.inv(m2f), ct_pts) - mr_pts, axis=1)


def gold_matrix(ct_pts: np.ndarray, mr_pts: np.ndarray) -> np.ndarray:
    """真值的八組點 → CT → MR 的 4×4（最小平方）。"""
    g, *_ = np.linalg.lstsq(np.c_[ct_pts, np.ones(len(ct_pts))], mr_pts, rcond=None)
    m = np.eye(4)
    m[:3, :] = g.T
    return m


def head_points(ct: tuple[np.ndarray, Any], n: int = 20000) -> np.ndarray:
    """CT 頭部（HU > −500）的體素中心，固定種子取 `n` 個（世界 mm）。角落離頭很遠、旋轉誤差被放大；頭裡的誤差才是
    臨床在意的。"""
    k, j, i = np.nonzero(ct[0] > -500.0)
    sel = np.random.default_rng(0).choice(len(i), size=min(n, len(i)), replace=False)
    return np.asarray(ct[1].index_to_world(np.stack([i[sel], j[sel], k[sel]], axis=1).astype(np.float64)))


def head_error(m2f: np.ndarray, to_mr: np.ndarray, pts: np.ndarray) -> float:
    return float(np.linalg.norm(apply(np.linalg.inv(m2f), pts) - apply(to_mr, pts), axis=1).mean())


def patients(data: Path) -> list[Path]:
    return sorted(p for p in data.iterdir() if p.is_dir() and (p / "ct").is_dir())


def mr_folders(case: Path) -> dict[str, Path]:
    return {s: case / f"mr_{s}" for s in SEQUENCES if (case / f"mr_{s}").is_dir()}


def test_gold(data: Path, engine: Any, ar: Any, device: str) -> list[dict[str, Any]]:
    case = data / "training_001"
    ct = read_volume(case / "ct")
    out = []
    for seq, folder in mr_folders(case).items():
        std = case / "transformations" / f"ct_{seq}.standard"
        mr = read_volume(folder)
        if ct is None or mr is None or not std.is_file():
            continue
        p, q = read_standard(std)
        t0 = time.time()
        r = rigid(engine, ar, ct, mr, device)
        err = corner_error(np.asarray(r.matrix), p, q)
        head = head_error(np.asarray(r.matrix), gold_matrix(p, q), head_points(ct))
        out.append({"test": "gold", "case": f"training_001/{seq}", "mean_mm": round(float(err.mean()), 3),
                    "max_mm": round(float(err.max()), 3), "head_mm": round(head, 3),
                    "seconds": round(time.time() - t0, 1), "device": r.device})  # fmt: skip
    return out


def test_starts(data: Path, engine: Any, ar: Any, device: str, n: int, rot: float, shift: float,
                seed: int) -> list[dict[str, Any]]:  # fmt: skip
    case = data / "training_001"
    ct, mr = read_volume(case / "ct"), read_volume(case / "mr_T1")
    if ct is None or mr is None:
        return []
    p, q = read_standard(case / "transformations" / "ct_T1.standard")
    pts = head_points(ct)
    rng = np.random.default_rng(seed)
    out = []
    for k in range(n):
        pm = np.eye(4)
        pm[:3, :3] = rotation(*np.radians(rng.uniform(-rot, rot, 3)))
        pm[:3, 3] = rng.uniform(-shift, shift, 3)
        t0 = time.time()
        r = rigid(engine, ar, ct, (mr[0], moved_grid(mr[1], pm)), device)
        err = corner_error(np.asarray(r.matrix), p, apply(pm, q))
        head = head_error(np.asarray(r.matrix), pm @ gold_matrix(p, q), pts)
        out.append({"test": "starts", "case": f"training_001/T1 start {k}", "mean_mm": round(float(err.mean()), 3),
                    "max_mm": round(float(err.max()), 3), "head_mm": round(head, 3),
                    "seconds": round(time.time() - t0, 1), "device": r.device})  # fmt: skip
    return out


def top_slab(vol: tuple[np.ndarray, Any], keep: float) -> tuple[np.ndarray, Any]:
    """只留頭頂那一端 `keep` 比例的層（網格原點跟著移，世界座標不變）。"""
    a, g = vol
    n = max(4, int(round(a.shape[0] * keep)))
    up = float(np.asarray(g.direction, dtype=np.float64).reshape(3, 3)[2, 2]) > 0
    k0 = a.shape[0] - n if up else 0
    origin = np.asarray(g.index_to_world([0, 0, k0]), dtype=np.float64)
    return np.ascontiguousarray(a[k0 : k0 + n]), _grid((g.size[0], g.size[1], n), g.spacing, origin, g.direction)


def test_pipeline(data: Path, engine: Any, ar: Any, device: str, keeps: list[float], n: int, rot: float, far: float,
                  grid_mm: float, seed: int) -> list[dict[str, Any]]:  # fmt: skip
    from rtgaia_core.dose_ops import resample_onto
    from rtgaia_core.registration_jobs import moving_coverage, work_grid

    case = data / "training_001"
    ct, mr = read_volume(case / "ct"), read_volume(case / "mr_T1")
    if ct is None or mr is None:
        return []
    gold = gold_matrix(*read_standard(case / "transformations" / "ct_T1.standard"))
    eye = np.eye(4)
    work = work_grid(ct[1], grid_mm, ar.body_mask(*ct))
    f_w = np.nan_to_num(resample_onto(ct[0], ct[1], eye, work, eye), nan=-1000.0).astype(np.float32)
    region = ar.body_mask(f_w, work)
    brain = brain_mask(f_w, work)
    k, j, i = np.nonzero(brain)
    pts = np.asarray(work.index_to_world(np.stack([i, j, k], axis=1).astype(np.float64)))
    rng = np.random.default_rng(seed)
    out = []
    for keep in keeps:
        for t in range(n):
            pm = np.eye(4)
            pm[:3, :3] = rotation(*np.radians(rng.uniform(-rot, rot, 3)))
            pm[:3, 3] = rng.uniform(-far, far, 3)
            a, g = top_slab(mr, keep)
            g = moved_grid(g, pm)
            row: dict[str, Any] = {"test": "pipeline", "case": f"training_001/T1 {keep:.0%} start {t}"}
            t0 = time.time()
            try:
                r = engine.register_rigid(ct[0], ct[1], a, g, initial=eye, fixed_mask=ar.body_mask(*ct),
                                          moving_mask=ar.body_mask(a, g), device=device)  # fmt: skip
            except engine.RegistrationError as exc:
                out.append(row | {"mean_mm": float("inf"), "max_mm": float("inf"), "error": str(exc),
                                  "seconds": round(time.time() - t0, 1)})  # fmt: skip
                continue
            m2f = np.asarray(r.matrix)
            m_w = resample_onto(a, g, m2f, work, eye)
            seen = np.isfinite(m_w)[brain]
            cover = moving_coverage(m_w, work)  # 跟配準工作一樣：只比對 MR 有拍到的地方
            m_w = np.nan_to_num(m_w, nan=0.0).astype(np.float32)
            reg = region if cover is None else region & cover
            d = engine.register_deformable(f_w, m_w, work, method="mind", region=reg, device=device)
            true = apply(pm @ gold, pts[seen])
            back = np.linalg.inv(m2f)
            e_rigid = np.linalg.norm(apply(back, pts[seen]) - true, axis=1)
            e_def = np.linalg.norm(apply(back, pts[seen] + d.dvf[brain][seen]) - true, axis=1)
            out.append(row | {"start": r.initial, "brain_seen": round(float(seen.mean()), 3),
                              "rigid_mm": round(float(e_rigid.mean()), 3), "mean_mm": round(float(e_def.mean()), 3),
                              "max_mm": round(float(e_def.max()), 3),
                              "p95_mm": round(float(np.percentile(e_def, 95)), 3),
                              "seconds": round(time.time() - t0, 1)})  # fmt: skip
    return out


def test_cycle(data: Path, engine: Any, ar: Any, device: str) -> list[dict[str, Any]]:
    out = []
    for case in patients(data):
        ct = read_volume(case / "ct")
        seqs = {s: read_volume(f) for s, f in mr_folders(case).items() if not s.endswith("_rectified")}
        seqs = {s: v for s, v in seqs.items() if v is not None}
        if ct is None or len(seqs) < 2:
            continue
        pts = head_points(ct)
        t0 = time.time()
        try:
            to_ct = {s: np.asarray(rigid(engine, ar, ct, v, device).matrix) for s, v in seqs.items()}
            names = sorted(seqs)
            errs = []
            for i, a in enumerate(names):
                for b in names[i + 1:]:
                    ba = np.asarray(rigid(engine, ar, seqs[a], seqs[b], device).matrix)  # MR_b → MR_a
                    errs.append(float(np.linalg.norm(apply(to_ct[a] @ ba, apply(np.linalg.inv(to_ct[b]), pts)) - pts,
                                                     axis=1).mean()))  # fmt: skip
        except engine.RegistrationError as exc:
            out.append({"test": "cycle", "case": case.name, "sequences": sorted(seqs), "mean_mm": float("inf"),
                        "max_mm": float("inf"), "seconds": round(time.time() - t0, 1), "error": str(exc)})  # fmt: skip
            continue
        out.append({"test": "cycle", "case": case.name, "sequences": names, "mean_mm": round(float(np.mean(errs)), 3),
                    "max_mm": round(float(np.max(errs)), 3), "seconds": round(time.time() - t0, 1)})  # fmt: skip
    return out


def brain_mask(ct: np.ndarray, grid: Any) -> np.ndarray:
    """顱骨圍起來的軟組織：每一層把骨頭（> 250 HU）圍住的洞補起來，扣掉骨頭、只留 −100～150 HU，往內縮 4 mm。"""
    from scipy import ndimage

    bone = ct > 250.0
    inside = np.zeros_like(bone)
    for k in range(ct.shape[0]):
        inside[k] = ndimage.binary_fill_holes(ndimage.binary_closing(bone[k], iterations=2))
    soft = inside & ~bone & (ct > -100.0) & (ct < 150.0)
    lab, n = ndimage.label(soft)
    if n > 1:
        sizes = ndimage.sum(soft, lab, range(1, n + 1))
        soft = lab == (int(np.argmax(sizes)) + 1)
    r = max(1, int(round(4.0 / float(min(grid.spacing)))))
    return ndimage.binary_erosion(soft, iterations=r)


def known_field(grid: Any, region: np.ndarray, mean_mm: float, seed: int) -> np.ndarray:
    """平滑的隨機位移場（世界座標 (x, y, z) mm，(z, y, x, 3)）：白雜訊高斯平滑 20 mm，縮放到 `region` 裡平均
    `mean_mm`。"""
    from scipy import ndimage

    rng = np.random.default_rng(seed)
    sig = [20.0 / s for s in grid.spacing[::-1]]
    u = np.stack([ndimage.gaussian_filter(rng.standard_normal(region.shape), sig, mode="nearest")
                  for _ in range(3)], axis=-1)  # fmt: skip
    return (u * (mean_mm / max(float(np.linalg.norm(u, axis=-1)[region].mean()), 1e-9))).astype(np.float32)


def test_deform(data: Path, engine: Any, ar: Any, device: str, methods: list[str], grid_mm: float,
                known_mm: float, seed: int, cases: set[str] | None,
                extra: dict[str, Any] | None = None) -> list[dict[str, Any]]:  # fmt: skip
    from rtgaia_core.dose_ops import resample_onto
    from rtgaia_core.registration_jobs import moving_coverage, work_grid

    out = []
    eye = np.eye(4)
    for case in patients(data):
        if cases and case.name not in cases:
            continue
        ct = read_volume(case / "ct")
        seqs = mr_folders(case)
        seq = next((s for s in ("MP-RAGE", "T1") if s in seqs), None)
        if ct is None or seq is None:
            continue
        mr = read_volume(seqs[seq])
        assert mr is not None
        std = case / "transformations" / f"ct_{seq}.standard"
        if std.is_file():  # 真值 → MR → CT 的矩陣：CT 的點 p 對到 MR 的 q，解 q ＝ G·p 的最小平方
            m2f = np.linalg.inv(gold_matrix(*read_standard(std)))
            how = "gold"
        else:
            m2f = np.asarray(rigid(engine, ar, ct, mr, device).matrix)
            how = "rigid"
        body = ar.body_mask(ct[0], ct[1])
        work = work_grid(ct[1], grid_mm, body)
        f_w = np.nan_to_num(resample_onto(ct[0], ct[1], eye, work, eye), nan=-1000.0).astype(np.float32)
        m_w = resample_onto(mr[0], mr[1], m2f, work, eye)
        cover = moving_coverage(m_w, work)  # 跟配準工作一樣：只比對 MR 有拍到的地方
        m_w = np.nan_to_num(m_w, nan=0.0).astype(np.float32)
        region = ar.body_mask(f_w, work)
        region = region if cover is None else region & cover
        brain = brain_mask(f_w, work)
        u = known_field(work, brain, known_mm, seed)
        f_def = engine.warp(f_w, work, u, outside=-1000.0, device=device)
        print(f"  {case.name} ({seq}, {how}): grid {tuple(work.size)}, brain {int(brain.sum())} voxels")
        for spec in methods:
            method, _, metric = spec.partition(":")
            params = dict(extra or {}) | ({"metric": metric} if metric else {})
            row: dict[str, Any] = {"test": "deform", "case": f"{case.name}/{seq}", "method": spec, "start": how}
            t0 = time.time()
            r0 = engine.register_deformable(f_w, m_w, work, method=method, region=region, params=params, device=device)
            mag = np.linalg.norm(r0.dvf, axis=-1)[brain]
            row["invented_mean_mm"] = round(float(mag.mean()), 3)
            row["invented_p95_mm"] = round(float(np.percentile(mag, 95)), 3)
            r1 = engine.register_deformable(f_def, m_w, work, method=method, region=region, params=params,
                                            device=device)  # fmt: skip
            err = np.linalg.norm(r1.dvf - u, axis=-1)[brain]
            row["known_mm"] = known_mm
            row["known_error_mean_mm"] = round(float(err.mean()), 3)
            row["known_error_p95_mm"] = round(float(np.percentile(err, 95)), 3)
            row["jacobian_min"] = min(r0.jacobian_min, r1.jacobian_min)
            row["seconds"] = round(time.time() - t0, 1)
            row["device"] = r0.device
            out.append(row)
            print(f"    {spec:14s} no motion: {row['invented_mean_mm']:.2f} mm (p95 {row['invented_p95_mm']:.2f})"
                  f"  known {known_mm:.1f} mm: error {row['known_error_mean_mm']:.2f}"
                  f" (p95 {row['known_error_p95_mm']:.2f})  J min {row['jacobian_min']:.2f}"
                  f"  {row['seconds']:.0f} s")  # fmt: skip
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="MR to CT registration against the RIRE brain data")
    ap.add_argument("--data", type=Path, default=DEFAULT_DATA, help="RIRE folder (training_001, patient_*)")
    ap.add_argument("--tests", default=DEFAULT_TESTS, help=f"comma-separated subset of {DEFAULT_TESTS}")
    ap.add_argument("--methods", default=DEFAULT_METHODS, help="deformable methods: bspline:<metric>, demons")
    ap.add_argument("--cases", default="", help="deform test: comma-separated case folders (default: all)")
    ap.add_argument("--device", default="auto", choices=("auto", "gpu", "cpu"))
    ap.add_argument("--starts", type=int, default=10, help="perturbed starts")
    ap.add_argument("--rot", type=float, default=10.0, help="perturbation: rotation per axis up to this (deg)")
    ap.add_argument("--shift", type=float, default=20.0, help="perturbation: shift per axis up to this (mm)")
    ap.add_argument("--keep", default="1,0.5,0.3", help="pipeline test: fractions of the MR slices kept (top end)")
    ap.add_argument("--far", type=float, default=300.0, help="pipeline test: shift per axis up to this (mm)")
    ap.add_argument("--pipeline-rot", type=float, default=15.0, help="pipeline test: rotation per axis up to (deg)")
    ap.add_argument("--grid-mm", type=float, default=1.5, help="deform test: working grid spacing (mm)")
    ap.add_argument("--known-mm", type=float, default=2.7, help="deform test: mean known deformation in the brain")
    ap.add_argument("--params", default="{}", help='deform test: JSON params for every method, e.g. {"sigma_mm": 2}')
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--json", type=Path, help="write all results to this JSON file")
    args = ap.parse_args()

    sys.path[:0] = [str(p) for p in sorted((ROOT / "packages").glob("*/src"))]
    from rtgaia_core import auto_registration as ar
    from rtgaia_core.registration import engine

    if not (args.data / "training_001").is_dir() and not args.data.is_dir():
        print(f"no RIRE data under {args.data} (see the docstring of this script)")
        return 1
    tests = {s.strip() for s in args.tests.split(",") if s.strip()}
    print(f"device: {engine.devices()}")
    results: list[dict[str, Any]] = []

    def report(rows: list[dict[str, Any]], name: str) -> None:
        results.extend(rows)
        for r in rows:
            head = f"  head {r['head_mm']:.2f}" if "head_mm" in r else ""
            head += f"  rigid only {r['rigid_mm']:.2f}, start {r['start']}" if "rigid_mm" in r else ""
            print(f"  {r['case']:28s} mean {r['mean_mm']:.2f} mm  max {r['max_mm']:.2f}{head}  {r['seconds']:.1f} s")
        if rows:
            v = np.asarray([r["mean_mm"] for r in rows])
            head = np.asarray([r["head_mm"] for r in rows if "head_mm" in r])
            extra = f", head mean {head.mean():.2f}" if head.size else ""
            print(f"  → {name}: mean {v.mean():.2f} mm, median {np.median(v):.2f}{extra}, "
                  f"fail (> {FAIL_MM:.0f} mm) {int((v > FAIL_MM).sum())}/{len(v)}")  # fmt: skip

    if "gold" in tests:
        print("\ngold: training_001, error at the CT corners against the fiducial standard")
        report(test_gold(args.data, engine, ar, args.device), "gold")
    if "starts" in tests:
        print(f"\nstarts: training_001 T1 moved by up to ±{args.rot:g}°, ±{args.shift:g} mm")
        report(test_starts(args.data, engine, ar, args.device, args.starts, args.rot, args.shift, args.seed), "starts")
    if "cycle" in tests:
        print("\ncycle: MR_a → CT vs MR_b → MR_a → CT, at the CT corners")
        report(test_cycle(args.data, engine, ar, args.device), "cycle")
    if "pipeline" in tests:
        print(f"\npipeline: untouched alignment (identity), T1 cut to {args.keep} of its slices, moved by up to"
              f" ±{args.pipeline_rot:g}°, ±{args.far:g} mm; rigid → MIND; error in the brain the MR covers")
        keeps = [float(x) for x in args.keep.split(",") if x.strip()]
        report(test_pipeline(args.data, engine, ar, args.device, keeps, 3, args.pipeline_rot, args.far, args.grid_mm,
                             args.seed), "pipeline")  # fmt: skip
    if "deform" in tests:
        print(f"\ndeform: brain displacement with nothing to find, and error against a known {args.known_mm:g} mm"
              " field")  # fmt: skip
        methods = [s.strip() for s in args.methods.split(",") if s.strip()]
        wanted = {s.strip() for s in args.cases.split(",") if s.strip()} or None
        results.extend(test_deform(args.data, engine, ar, args.device, methods, args.grid_mm, args.known_mm,
                                   args.seed, wanted, json.loads(args.params)))  # fmt: skip
    if args.json:
        args.json.write_text(json.dumps({"args": {k: str(v) for k, v in vars(args).items()}, "results": results},
                                        indent=1))  # fmt: skip
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
