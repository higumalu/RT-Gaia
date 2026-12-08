"""用某個射束模型重算病例裡的臨床計畫，對 TPS 劑量出驗算報告（γ、高劑量區 MC／TPS、DVH 差）：擬合出來的模型
（`fit-model` 的輸出目錄）或內建的示範模型。重擬模型之後用它比對「重擬前後」對臨床計畫的影響。

用法（要 NVIDIA GPU；病例只用公開資料或本機的資料夾）：

    uv run python scripts/recalc-with-model.py data/demo/proteas --fit-dir .rtgaia/beam-fits/2026-10-21/6fff
    uv run python scripts/recalc-with-model.py data/demo/proteas --model demo-6xfff
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("library")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--fit-dir", help="fit-model 的輸出目錄（model.json、fit.json、checks.json）")
    src.add_argument("--model", help="內建模型 id")
    ap.add_argument("--engine", default="gpu")
    ap.add_argument("--histories", type=float, default=1e9)
    ap.add_argument("--spacing", type=float, default=2.0, help="計分網格 mm")
    ap.add_argument("--grid", default="tps", choices=("tps", "ct"))
    ap.add_argument("--timeout", type=float, default=3600)
    ap.add_argument("--no-overrides", action="store_true", help="不套用 RTSTRUCT 的密度覆寫")
    args = ap.parse_args()

    data = Path(__file__).resolve().parent.parent / ".rtgaia" / "tmp" / "bench-case-data"
    data.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("RTGAIA_DATA_DIR", str(data))  # 點核與 MU 校正的快取留著
    from rtgaia_core import beam_model_jobs
    from rtgaia_core.library import LibraryIndex
    from rtgaia_core.loaders.case import select_all
    from rtgaia_testbe import Session

    idx = LibraryIndex.scan(args.library)
    sel = select_all(idx)
    cts = [x for x in idx.image_series() if x.modality == "CT"]
    if not cts or not sel.plan_uids:
        print("病例裡要有 CT 與 RTPLAN")
        return 1
    ct = max(cts, key=lambda e: e.instance_count)
    with Session(library_root=args.library, user="bench") as s:
        s.load_case({"image_series_uids": [ct.series_instance_uid], "structure_set_uids": sel.structure_set_uids,
                     "dose_uids": sel.dose_uids, "plan_uids": sel.plan_uids}, webgl2=False, tier="C")  # fmt: skip
        model_id = args.model
        if args.fit_dir:
            d = Path(args.fit_dir)
            model = json.loads((d / "model.json").read_text(encoding="utf-8"))
            def doc(name: str) -> object:
                f = d / name
                return json.loads(f.read_text(encoding="utf-8")) if f.is_file() else None

            rec = {"model": model, "status": "active", "machines": [], "created_by": "bench",
                   "fit": doc("fit.json"), "checks": doc("checks.json")}  # fmt: skip
            asyncio.run(beam_model_jobs.save(s._app.state.rtgaia, [rec], "bench"))
            model_id = model["model_id"]
        base = f"/api/v1/studies/{s.study_id}/dosecalc"
        plans = s._get(f"/api/v1/studies/{s.study_id}/planning/context")["plans"]
        plan_sop = plans[0]["plan_sop_uid"]
        t0 = time.time()
        job = s._post(base, {"plan_sop_uid": plan_sop, "engine": args.engine, "grid": args.grid,
                             "histories": int(args.histories), "calc_spacing_mm": args.spacing,
                             "beam_model_id": model_id, "density_overrides": not args.no_overrides})  # fmt: skip
        print(f"模型 {job['summary']['beam_model']['name']}（{model_id}），{len(job['summary']['beams'])} 個射束、"
              f"{job['summary']['total_mu']:.0f} MU")  # fmt: skip
        while True:
            row = next(j for j in s._get(base)["jobs"] if j["job_id"] == job["job_id"])
            if row["status"] in ("done", "failed"):
                break
            if time.time() - t0 > args.timeout:
                print("逾時")
                return 1
            time.sleep(2)
        if row["status"] != "done":
            print("失敗：", row.get("error"))
            return 1
        print(f"計算 {time.time() - t0:.0f} 秒")
        for dose_pct, dta in ((3.0, 3.0), (3.0, 2.0), (2.0, 2.0)):
            crit = {"gamma": {"dose_pct": dose_pct, "dta_mm": dta, "threshold_pct": 10, "normalization": "global",
                              "pass_min_pct": 95, "action_pct": 90}}  # fmt: skip
            rep = s._post(f"{base}/{job['job_id']}/report", {"criteria": crit})
            items = {i["item"]: i for i in rep["items"]}
            g = items.get("gamma") or {}
            m = items.get("mean_ratio") or {}
            print(f"γ {dose_pct:g}%/{dta:g} mm {g.get('value')}%　高劑量區 MC/TPS {m.get('value')}"
                  f"　結論 {rep['overall']}")  # fmt: skip
        for r in rep["dvh"]:
            worst = max(r["metrics"], key=lambda x: abs(x["diff_pct"] or 0)) if r["metrics"] else None
            if worst:
                print(f"   {r['name']:24s} {r['role']:6s} 最大差 {worst['metric']} {worst['diff_pct']}%")
    return 0


if __name__ == "__main__":
    sys.exit(main())
