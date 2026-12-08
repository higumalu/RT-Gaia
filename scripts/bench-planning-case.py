"""逆向計畫在真實病例上跑一次（資料庫目錄裡的 CT ＋ RTSTRUCT ＋ RTPLAN）：套模板 → 最佳化工作 → 印每個建議計畫的
條件值、MU、耗時與 GPU 記憶體。用來看真實解剖、真實結構名稱下會不會出問題（合成假體抓不到的）。

用法（要 NVIDIA GPU 與 OpenTOPAS 的物理表；病例只用 CC BY 的公開資料，見 data/demo）：

    uv run python scripts/bench-planning-case.py data/demo/proteas --template builtin:brain
    uv run python scripts/bench-planning-case.py data/demo/proteas --technique vmat --set calc_spacing_mm=3
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("library")
    ap.add_argument("--template", default="builtin:generic")
    ap.add_argument("--technique", default="imrt")
    ap.add_argument("--candidates", type=int, default=1)
    ap.add_argument("--set", action="append", default=[], help="情境選項 key=value（JSON 值），可重複")
    ap.add_argument("--timeout", type=float, default=3600)
    args = ap.parse_args()

    data = Path(__file__).resolve().parent.parent / ".rtgaia" / "tmp" / "bench-case-data"
    data.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("RTGAIA_DATA_DIR", str(data))  # 點核與 MU 校正的快取留著，下次不必重算
    from rtgaia_core.library import LibraryIndex
    from rtgaia_core.loaders.case import select_all
    from rtgaia_testbe import Session

    idx = LibraryIndex.scan(args.library)
    sel = select_all(idx)
    cts = [x for x in idx.image_series() if x.modality == "CT"]
    if not cts:
        print("病例裡沒有 CT（劑量要在 CT 上算）")
        return 1
    ct = max(cts, key=lambda e: e.instance_count)
    with Session(library_root=args.library, user="bench") as s:
        s.load_case({"image_series_uids": [ct.series_instance_uid], "structure_set_uids": sel.structure_set_uids,
                     "dose_uids": sel.dose_uids, "plan_uids": sel.plan_uids}, webgl2=False, tier="C")  # fmt: skip
        base = f"/api/v1/studies/{s.study_id}/planning"
        ctx = s._get(f"{base}/context")
        plan = ctx["plans"][0] if ctx["plans"] else None
        gs = s._post(f"{base}/suggest", {"template_id": args.template, **({"plan_sop_uid": plan["plan_sop_uid"]}
                                                                        if plan else {})})  # fmt: skip
        goals = [g for g in gs["goals"] if g.get("structure_id")]
        print(f"處方 {[(p['name'], p['dose_gy']) for p in gs['prescription']]}，{gs['fractions']} 次；"
              f"條件 {len(goals)} 條（沒對到 {len(gs['goals']) - len(goals)} 條）")  # fmt: skip
        opts = {"candidates": args.candidates, "anchors": args.candidates > 1,
                **{k: json.loads(v) for k, v in (x.split("=", 1) for x in args.set)}}  # fmt: skip
        scenario = {"technique": args.technique, "plan_sop_uid": plan["plan_sop_uid"] if plan else "", "options": opts}
        t0 = time.time()
        job = s._post(f"{base}/jobs", {"goalset": {**gs, "goals": goals}, "scenario": scenario})
        summ = job["summary"]
        print(f"網格 {summ['calc_grid']}，射束 {len(summ['beams'])}、弧 {len(summ['arcs'])}，"
              f"模型 {summ['beam_model']['name']}")  # fmt: skip
        peak = 0
        while True:
            row = next(j for j in s._get(f"{base}/jobs")["jobs"] if j["job_id"] == job["job_id"])
            try:
                import subprocess

                used = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                                      capture_output=True, text=True, check=False).stdout.split()  # fmt: skip
                peak = max(peak, int(used[0]) if used else 0)
            except (OSError, ValueError):
                pass
            if row["status"] in ("done", "failed"):
                break
            if time.time() - t0 > args.timeout:
                print("逾時")
                return 1
            time.sleep(2)
        print(f"狀態 {row['status']}，{time.time() - t0:.0f} 秒，GPU 記憶體最高 {peak} MiB")
        if row["status"] != "done":
            print(row["error"])
            return 1
        names = {g["goal_id"]: f"{g['structure']} {g['metric']} {g['op']} {g['value']} ({g['role'][0]})" for g in goals}
        res = row["planning"]
        # 同一組條件評估病例裡的劑量（臨床 TPS 的）：並排比較
        doses = [x for x in s.state.get("layers") or [] if x.get("kind") == "dose"]
        if doses:
            ev = s._post(f"{base}/evaluate", {"goals": goals, "dose_series_ids": [d["contentRef"] for d in doses[:2]]})
            for d in ev["doses"]:
                print(f"\n病例的劑量 {d.get('label') or d.get('series_id') or ''}")
                for e in d["results"]:
                    v = e["value"]
                    print(f"   {'✓' if e['status'] == 'pass' else '✗' if e['status'] == 'fail' else '?'} "
                          f"{names.get(e['goal_id'], e['goal_id']):55s} {v if v is None else round(v, 2)}")  # fmt: skip
            if plan:
                print(f"臨床計畫 {plan['label']}")
        for c in res["candidates"]:
            print(f"\n{c['candidate_id']} {c['kind']} 硬限制{'達成' if c['feasible'] else '沒全達成'} "
                  f"MU {c.get('total_mu')} {c.get('timings') or ''}")  # fmt: skip
            if c.get("checks"):
                lines = [f"{x['check']} {x['detail']}{'' if x['ok'] else ' ✗'}" for x in c["checks"]]
                print("   可照射性", ", ".join(lines))
            for e in c["evaluation"]:
                v = e["value"]
                print(f"   {'✓' if e['status'] == 'pass' else '✗' if e['status'] == 'fail' else '?'} "
                      f"{names.get(e['goal_id'], e['goal_id']):55s} {v if v is None else round(v, 2)}")  # fmt: skip
        print("\n附註", res["notes"], "\n時間", res["timings"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
