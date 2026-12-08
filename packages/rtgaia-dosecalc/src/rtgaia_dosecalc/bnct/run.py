"""BNCT 計算工作（worker 的子行程）：`python -m rtgaia_dosecalc.bnct.run --input <in> --output <out>`。

輸入目錄（API 行程準備，`rtgaia_core.bnct_jobs.prepare`）：

* `input.json`：計畫（射束、射源、硼、參數組、處方與限制）、結構（id、名稱、組織類別、角色、組織比）、網格。
* `ct_hu.npy`：計算網格上的 CT（`(k, j, i)`，HU，已套密度覆寫）。
* `masks.npz`：每個結構在計算網格上的遮罩（鍵 ＝ 結構 id）與 `__body__`。

輸出目錄：`transport/`（分量圖，`component_maps` 的格式）、`result.json`（後處理）、`maps.npz`（加權劑量與各分量）、
`progress.json`、失敗時 `error.json`。

輸運：`synthetic`（示範分量圖，秒級）或 `g4bnct`（引擎；`rtgaia_dosecalc.bnct.engine.run_transport(input_dir,
out_dir, progress)` 寫出同格式的分量圖 —— 引擎完成之前不能選）。
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import numpy as np
from rtgaia_geom import Grid

from . import component_maps as cm
from . import postprocess as pp
from .boron import BloodSample, BoronSettings, effective_blood_ppm

ENGINES = ("synthetic", "g4bnct")


def engine_status() -> list[dict[str, Any]]:
    """可以選的輸運引擎。`g4bnct` 要引擎模組在（另一邊在做）。"""
    rows: list[dict[str, Any]] = [{"name": "synthetic", "ready": True, "demo": True,
                                   "reason": "合成的示範分量圖：解析的深度曲線，不是輸運"}]  # fmt: skip
    try:
        from . import engine  # type: ignore[attr-defined]

        st = engine.status() if hasattr(engine, "status") else {"ready": True}
        rows.append({"name": "g4bnct", "ready": bool(st.get("ready")), "demo": False, "reason": st.get("reason")})
    except ImportError:
        rows.append({"name": "g4bnct", "ready": False, "demo": False, "reason": "BNCT 輸運引擎還沒有安裝"})
    return rows


def _progress(out: Path, phase: str, percent: float, message: str = "") -> None:
    out.mkdir(parents=True, exist_ok=True)
    tmp = out / "progress.json.tmp"
    tmp.write_text(json.dumps({"phase": phase, "percent": percent, "message": message}), encoding="utf-8")
    tmp.replace(out / "progress.json")


def boron_from_wire(b: dict[str, Any]) -> BoronSettings:
    return BoronSettings(
        samples=[BloodSample(**s) for s in b.get("samples") or []],
        method=b.get("method") or "mean_pre_post",
        planning_ppm=float(b.get("planning_ppm") or 25.0),
        irradiation_start_min=b.get("irradiation_start_min"),
        irradiation_end_min=b.get("irradiation_end_min"),
        infusion=list(b.get("infusion") or []),
        model=dict(b.get("model") or {}) or BoronSettings().model,
        enrichment=float(b.get("enrichment") or 1.0),
    )


def specs_from(doc: dict[str, Any], masks: dict[str, np.ndarray]) -> list[pp.StructureSpec]:
    return [
        pp.StructureSpec(structure_id=s["structure_id"], name=s["name"], tissue=s["tissue"],
                         mask=masks[s["structure_id"]], ratio=s.get("ratio"), role=s.get("role", "oar"))
        for s in doc["structures"] if s["structure_id"] in masks
    ]  # fmt: skip


def read_masks(path: Path) -> dict[str, np.ndarray]:
    with np.load(path) as z:
        return {k: np.asarray(z[k], dtype=bool) for k in z.files}


def postprocess(
    doc: dict[str, Any], maps: cm.ComponentMaps, masks: dict[str, np.ndarray], overrides: dict[str, Any] | None = None,
    with_maps: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """計畫（`doc["plan"]`）＋ 可選的覆寫（當天的血硼、參數組、照射量…）→ 後處理。API 的重算也走這裡。"""
    plan = {**doc["plan"], **(overrides or {})}
    boron = boron_from_wire(plan.get("boron") or {})
    eff = effective_blood_ppm(boron)
    if plan.get("blood_ppm_override") is not None:
        eff.ppm, eff.method = float(plan["blood_ppm_override"]), "override"
        eff.notes = []
    tumour_ratio = (plan.get("tumour") or {}).get("ratio")
    specs = specs_from(doc, masks)
    result, arrays = pp.evaluate(
        maps, specs, blood_ppm=eff.ppm, parameter_set_id=plan.get("parameter_set_id"),
        prescription=plan.get("prescription"), constraints=list(plan.get("constraints") or []),
        tumour_ratio=tumour_ratio, exposure_mu=plan.get("exposure_mu"),
        respect_limits=bool(plan.get("respect_limits", True)), uncertainty=plan.get("uncertainty"),
        planned_ppm=boron.planning_ppm, body=masks.get("__body__"), with_maps=with_maps,
    )  # fmt: skip
    result["boron"] = eff.to_wire()
    result["transport"] = {k: maps.meta.get(k) for k in ("source_id", "engine", "engine_version", "histories", "demo",
                                                         "synthetic", "transport_boron_ppm", "monitor")}  # fmt: skip
    return result, arrays


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="rtgaia_dosecalc.bnct.run")
    ap.add_argument("--input", required=True)
    ap.add_argument("--output", required=True)
    args = ap.parse_args(argv)
    inp, out = Path(args.input), Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    try:
        t0 = time.time()
        doc = json.loads((inp / "input.json").read_text(encoding="utf-8"))
        grid = Grid.from_wire(doc["grid"])
        hu = np.load(inp / "ct_hu.npy")
        masks = read_masks(inp / "masks.npz")
        beam = doc["plan"]["beam"]
        engine_name = doc["plan"].get("engine") or "synthetic"
        _progress(out, "transport", 5, engine_name)
        if engine_name == "synthetic":
            ppm = float((doc["plan"].get("boron") or {}).get("planning_ppm") or 0)
            maps = cm.synthetic(hu, grid, entry_lps=beam["entry_lps"], direction_lps=beam["direction_lps"],
                                aperture_mm=float(beam["aperture_mm"]), gap_mm=float(beam.get("gap_mm") or 0.0),
                                source_id=doc["plan"].get("source_id") or cm.DEMO_SOURCE_ID,
                                transport_boron_ppm=ppm)  # fmt: skip
            maps.write(out / "transport")
        elif engine_name == "g4bnct":
            from . import engine  # type: ignore[attr-defined]

            engine.run_transport(inp, out / "transport", lambda p, m="": _progress(out, "transport", 5 + 0.85 * p, m))
            maps = cm.read(out / "transport")
        else:
            raise ValueError(f"沒有 BNCT 引擎 {engine_name}")
        problems = cm.check(maps)
        if problems:
            raise ValueError("；".join(problems))
        _progress(out, "postprocess", 92)
        result, arrays = postprocess(doc, maps, masks)
        result["seconds"] = time.time() - t0
        np.savez_compressed(out / "maps.npz", **{k: v for k, v in arrays.items()})
        (out / "result.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
        _progress(out, "done", 100)
        return 0
    except Exception as exc:  # noqa: BLE001 - 失敗要寫出來給 worker
        err = {"message": f"{type(exc).__name__}: {exc}", "trace": traceback.format_exc()[-4000:]}
        (out / "error.json").write_text(json.dumps(err), encoding="utf-8")
        return 1


if __name__ == "__main__":
    sys.exit(main())
