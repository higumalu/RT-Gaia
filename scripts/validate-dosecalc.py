"""劑量計算與逆向計畫的驗證測試：每一項有標準、量到的值、判定與證據 → `results.json`、`report.md`、`log.jsonl`。

模擬使用者的使用情境（全部走 API，跟介面送的一樣）：

* engine：引擎物理的自動測試（ICCR 2000、GPU 對 OpenTOPAS、γ 演算法、TECDOC-1540 讀取）
* beam-model：示範射束模型對公開量測資料（`check-model`）
* recalc：臨床計畫重算（PROTEAS P21：GPU Monte Carlo → γ 與 DVH 對 TPS）
* planning：由 RS 的輪廓做多種計畫（IMRT step-and-shoot、sliding window、VMAT 兩種弧的序列、取捨候選），
  每個計畫檢查條件、可照射性、MC／CCCS、RTPLAN 匯出讀回，再存入資料庫 → 重新開啟 → 劑量計算模組獨立重算 → γ
* negative：錯誤處理（沒有 CT、沒有計畫、不合法的選項）
* repeat：同一個工作跑兩次的再現性

病例來自 `data/demo/`（CC BY 公開資料，見 scripts/demo/README.md），先複製到 `<out>/library/` 再用，原資料不動。
要 NVIDIA GPU、OpenTOPAS 映像（engine 那組）與物理表的快取（`--data-dir`，預設跟 bench-planning-case 共用）。

    uv run python scripts/validate-dosecalc.py --out .rtgaia/validation-runs/<日期>
    uv run python scripts/validate-dosecalc.py --out <dir> --suites recalc,planning --cases proteas
"""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import subprocess
import sys
import time
import traceback
import uuid
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SUITES = ("engine", "beam-model", "recalc", "negative", "planning", "repeat")
CASES = ("proteas", "pancreatic", "lung4d")
VARIANTS = ("ss", "sw", "vs", "va", "to")
VERDICT_TEXT = {"pass": "通過", "fail": "不通過", "info": "記錄", "demo": "示範級", "error": "沒跑成"}

# 判定門檻（測試計畫書的 C、D、F）
GAMMA_TOLERANCE = 0.95
GAMMA_ACTION = 0.90
UNCERTAINTY_MAX = 0.02
DVH_TARGET_PCT = 3.0
DVH_OAR_PCT, DVH_OAR_GY = 3.0, 0.5
MEAN_RATIO = (0.97, 1.03)
COVERAGE_MIN = 0.95
HOTSPOT_CONVENTIONAL, HOTSPOT_SRS = 1.10, 1.40
MC_CCCS = (0.97, 1.03)
RECALC_D95_PCT = 2.0
REPEAT_GOAL_PCT_RX, REPEAT_MU_PCT = 1.0, 2.0
BEAM_MODEL_WITHIN, BEAM_MODEL_MAX = 0.90, 2.0

viewer_means: dict[str, dict[str, float | None]] = {}
"""每個候選：靶區名稱 → 計畫劑量在檢視器上的平均（獨立重算拿來比）。"""

BEAM_MODEL_PAIRS = [
    ("B1", "demo-6x", "pub-beyer2013-6x"),
    ("B2", "demo-6xfff", "pub-tanaka2020-6fff"),
    ("B3", "demo-6xfff", "pub-akino2020-6fff"),
    ("B4", "demo-6xfff-hd120", "pub-isono2020-hd120-6fff"),
]
ENGINE_TESTS = [
    ("A1", "ICCR 2000（光子、電子的中心軸深度劑量）", "test_benchmarks_iccr2000.py",
     "每一點 |Δ| ≤ 1% Dmax ＋ 3σ；深水區平均 |Δ| < 0.6%"),
    ("A2", "GPU Monte Carlo 對 OpenTOPAS", "test_gpumc.py",
     "PDD ≤ 1.5%、總能量 ≤ 0.5%、R50 ≤ 0.2 mm、肺 ±3%、MU 校正 ±3%"),
    ("A3", "γ 演算法（解析解、API）", "test_gamma.py test_gamma_api.py", "解析解 ±0.002；全部測試通過"),
    ("A4", "TECDOC-1540 資料讀取", "test_benchmarks.py", "9 條 PDD、≥ 40 條側向分佈、PDD10 最大值 100 ± 0.5"),
]  # fmt: skip


class Recorder:
    """每一項一筆（編號、標題、標準、值、判定、證據）；每一個步驟一行 log。隨時寫檔（中途失敗也留得下來）。"""

    def __init__(self, out: Path, meta: dict[str, Any]) -> None:
        self.out = out
        self.meta = meta
        self.checks: list[dict[str, Any]] = []
        prev = out / "results.json"
        if prev.exists():
            self.checks = json.loads(prev.read_text(encoding="utf-8")).get("checks", [])
        self._log = (out / "log.jsonl").open("a", encoding="utf-8")

    def event(self, step: str, **kw: Any) -> None:
        row = {"t": time.strftime("%Y-%m-%dT%H:%M:%S"), "step": step, **kw}
        self._log.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")
        self._log.flush()
        print(f"[{row['t']}] {step} {json.dumps(kw, ensure_ascii=False, default=str)[:300]}", flush=True)

    def check(self, cid: str, title: str, criterion: str, value: Any, verdict: str, *, group: str = "",
              evidence: Any = None, note: str = "") -> None:  # fmt: skip
        self.checks = [c for c in self.checks if c["id"] != cid]
        self.checks.append({"id": cid, "group": group, "title": title, "criterion": criterion, "value": value,
                            "verdict": verdict, "evidence": evidence, "note": note})  # fmt: skip
        self.event("check", id=cid, verdict=verdict, value=value)
        self.write()

    def write(self) -> None:
        doc = {"meta": self.meta, "checks": self.checks}
        (self.out / "results.json").write_text(json.dumps(doc, ensure_ascii=False, indent=1, default=str), "utf-8")
        (self.out / "report.md").write_text(report_md(doc), encoding="utf-8")


def fmt(v: Any) -> str:
    if isinstance(v, float):
        return f"{v:.4g}"
    if isinstance(v, dict):
        return "；".join(f"{k} {fmt(x)}" for k, x in v.items())
    if isinstance(v, list):
        return "、".join(fmt(x) for x in v)
    return "–" if v is None else str(v)


def report_md(doc: dict[str, Any]) -> str:
    m = doc["meta"]
    counts: dict[str, int] = {}
    for c in doc["checks"]:
        counts[c["verdict"]] = counts.get(c["verdict"], 0) + 1
    lines = [
        "# 劑量計算與逆向計畫的驗證結果", "",
        f"- 產生：{time.strftime('%Y-%m-%d %H:%M')}；commit `{m.get('commit')}`；{m.get('gpu')}",
        f"- 引擎：{m.get('engines')}",
        "- 判定：" + "、".join(f"{VERDICT_TEXT.get(k, k)} {n}" for k, n in sorted(counts.items())), "",
        "| 編號 | 項目 | 標準 | 量到的值 | 判定 |", "|---|---|---|---|---|",
    ]  # fmt: skip
    for c in sorted(doc["checks"], key=lambda c: _sort_key(c["id"])):
        note = f"（{c['note']}）" if c.get("note") else ""
        lines.append(f"| {c['id']} | {c['title']}{note} | {c['criterion']} | {fmt(c['value'])} | "
                     f"{VERDICT_TEXT.get(c['verdict'], c['verdict'])} |")  # fmt: skip
    lines += ["", "證據（工作目錄、報告檔）在 results.json 每一項的 `evidence`。", ""]
    return "\n".join(lines)


def _sort_key(cid: str) -> tuple[str, ...]:
    return tuple(p.zfill(4) if p.isdigit() else p for p in cid.replace("-", ".").split("."))


# ── 病例 ──────────────────────────────────────────────────────────────────────


def prepare_library(demo: Path, out: Path, case: str) -> Path:
    """病例複製到 `<out>/library/<case>`（存入資料庫的測試會寫進去；原資料不動）。"""
    src = {"proteas": "proteas", "pancreatic": "pancreatic", "lung4d": "4dlung", "vs": "vs"}[case]
    dst = out / "library" / case
    if not dst.exists():
        shutil.copytree(demo / src, dst)
    return dst


def selection(lib: Path, case: str, extra_plan_sop: str | None = None) -> tuple[dict[str, Any], Any]:
    """這個病例要開的影像、RS、劑量、計畫（照使用者在資料頁會選的）。"""
    from rtgaia_core.library import LibraryIndex

    idx = LibraryIndex.scan(lib, use_cache=False)
    idx.resolve_links()
    imgs = idx.image_series()
    if case == "pancreatic":
        img = next(x for x in imgs if x.series_description == "DI")
    elif case == "lung4d":
        img = min((x for x in imgs if "50.0%" in x.series_description and x.links["bundle"]["structure_sets"]),
                  key=lambda x: x.series_date or x.study_date)  # fmt: skip
    elif case == "vs":
        img = max(imgs, key=lambda x: x.instance_count)
    else:
        img = max((x for x in imgs if x.modality == "CT"), key=lambda x: x.instance_count)
    b = img.links["bundle"]
    doses = [d.series_instance_uid for d in idx.by_modality("RTDOSE")
             if d.frame_of_reference_uid == img.frame_of_reference_uid and not d.refs.get("derived")]  # fmt: skip
    plans = list(b["plans"])
    if extra_plan_sop:
        p = idx.series_of_sop(extra_plan_sop)
        if p is None:
            raise RuntimeError(f"資料庫裡找不到剛存的計畫 {extra_plan_sop}")
        plans = [p.series_instance_uid]
        doses = []
    sel = {"image_series_uids": [img.series_instance_uid], "structure_set_uids": list(b["structure_sets"]),
           "dose_uids": doses, "plan_uids": plans}  # fmt: skip
    return sel, idx


def open_case(lib: Path, case: str, user: str = "validator", extra_plan_sop: str | None = None) -> Any:
    from rtgaia_testbe import Session

    sel, _idx = selection(lib, case, extra_plan_sop)
    s = Session(library_root=str(lib), user=user)
    s.__enter__()
    s.load_case(sel, webgl2=False, tier="C")
    return s


def wait(s: Any, url: str, job_id: str, rec: Recorder, timeout: float) -> dict[str, Any]:
    t0 = time.time()
    last = ""
    while True:
        row = next(j for j in s._get(url)["jobs"] if j["job_id"] == job_id)
        if row["status"] in ("done", "failed"):
            rec.event("job-finished", job=job_id, status=row["status"], seconds=round(time.time() - t0, 1),
                      error=row.get("error"))  # fmt: skip
            return row
        if row.get("progress") != last and row.get("progress"):
            last = row["progress"]
        if time.time() - t0 > timeout:
            raise TimeoutError(f"{job_id} 超過 {timeout:.0f} 秒：{last}")
        time.sleep(3)


def wait_export(s: Any, job_id: str, timeout: float = 300) -> dict[str, Any]:
    t0 = time.time()
    while (j := s._get(f"/api/v1/jobs/{job_id}"))["status"] not in ("done", "failed"):
        if time.time() - t0 > timeout:
            raise TimeoutError(job_id)
        time.sleep(0.5)
    return j


def raw(s: Any, method: str, path: str, body: Any = None, lang: str = "zh-TW") -> tuple[int, Any]:
    """不丟例外的請求（錯誤處理的測試要看狀態碼與訊息）。"""
    headers = {**s._headers, "Accept-Language": lang}
    r = s._client.request(method, path, json=body, headers=headers)
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, r.text


def structures_of(s: Any) -> dict[str, dict[str, Any]]:
    ctx = s._get(f"/api/v1/studies/{s.study_id}/planning/context")
    return {x["name"]: x for x in ctx["structures"]}


def goal(st: dict[str, Any], metric: str, op: str, value: float, unit: str = "Gy", role: str = "objective",
         source: str = "", **params: Any) -> dict[str, Any]:  # fmt: skip
    return {"goal_id": uuid.uuid4().hex[:12], "structure_id": st["structure_id"], "structure": st["name"],
            "metric": metric, "op": op, "value": value, "unit": unit, "role": role, "priority": 1, "weight": 1.0,
            "params": params, "source": source}  # fmt: skip


def evaluate(s: Any, goals: list[dict[str, Any]], dose_ids: list[str]) -> list[dict[str, float | None]]:
    """每個劑量：goal_id → 值。"""
    ev = s._post(f"/api/v1/studies/{s.study_id}/planning/evaluate", {"goals": goals, "dose_series_ids": dose_ids})
    return [{e["goal_id"]: e["value"] for e in d.get("results") or []} for d in ev["doses"]]


# ── A：引擎物理 ───────────────────────────────────────────────────────────────


def suite_engine(rec: Recorder, args: argparse.Namespace) -> None:
    tests = ROOT / "packages" / "rtgaia-testbe" / "tests"
    for cid, title, files, crit in ENGINE_TESTS:
        xml = rec.out / "engine" / f"{cid}.xml"
        xml.parent.mkdir(parents=True, exist_ok=True)
        cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={xml}",
               *[str(tests / f) for f in files.split()]]  # fmt: skip
        rec.event("engine-start", id=cid, cmd=" ".join(cmd))
        t0 = time.time()
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
        (rec.out / "engine" / f"{cid}.log").write_text(p.stdout + p.stderr, encoding="utf-8")
        counts = _junit_counts(xml)
        verdict = "pass" if p.returncode == 0 and counts["passed"] and not counts["skipped"] else (
            "error" if counts["skipped"] and not counts["failed"] else "fail")  # fmt: skip
        rec.check(cid, title, crit, {**counts, "秒": round(time.time() - t0)}, verdict, group="A",
                  evidence=[str(xml), str(xml.with_suffix(".log"))],
                  note="有測試被跳過（缺 GPU、OpenTOPAS 或資料）" if counts["skipped"] else "")  # fmt: skip
    cmd = ["uv", "run", "--with", "pymedphys==0.41.0", "--with", "numba==0.68.0", "python",
           "scripts/crosscheck-gamma-pymedphys.py"]  # fmt: skip
    p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
    log = rec.out / "engine" / "A3b.log"
    log.write_text(p.stdout + p.stderr, encoding="utf-8")
    rec.check("A3b", "γ 對 pymedphys 0.41（五個合成案例）", "通過率差 ≤ 0.5%；對解析解 ≤ 0.002",
              "exit 0" if p.returncode == 0 else f"exit {p.returncode}", "pass" if p.returncode == 0 else "fail",
              group="A", evidence=str(log))  # fmt: skip


def _junit_counts(xml: Path) -> dict[str, int]:
    import xml.etree.ElementTree as ET

    out = {"passed": 0, "failed": 0, "skipped": 0}
    if not xml.exists():
        return out
    for tc in ET.parse(xml).getroot().iter("testcase"):
        if tc.find("failure") is not None or tc.find("error") is not None:
            out["failed"] += 1
        elif tc.find("skipped") is not None:
            out["skipped"] += 1
        else:
            out["passed"] += 1
    return out


# ── B：射束模型 ───────────────────────────────────────────────────────────────


def suite_beam_model(rec: Recorder, args: argparse.Namespace) -> None:
    for cid, model, dataset in BEAM_MODEL_PAIRS:
        out = rec.out / "beam-model" / f"{model}__{dataset}"
        cmd = [sys.executable, "-m", "rtgaia_dosecalc", "check-model", "--model", model, "--dataset", dataset,
               "--data-dir", str(Path(args.data_dir) / "dosecalc"), "--histories", str(int(args.model_histories)),
               "--output", str(out)]  # fmt: skip
        rec.event("beam-model-start", id=cid, cmd=" ".join(cmd))
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False)
        out.mkdir(parents=True, exist_ok=True)
        (out / "stdout.log").write_text(p.stdout + p.stderr, encoding="utf-8")
        crit = f"≥ {BEAM_MODEL_WITHIN:.0%} 的點在 1 倍容許內、沒有點超過 {BEAM_MODEL_MAX:g} 倍"
        try:
            rep = json.loads((out / "report.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec.check(cid, f"{model} × {dataset}", crit, f"exit {p.returncode}", "error", group="B",
                      evidence=str(out / "stdout.log"))  # fmt: skip
            continue
        sm = rep["summary"]
        frac = sm["pass"] / sm["compared"] if sm["compared"] else 0.0
        worst = sm.get("max_abs_in_tolerance")
        ok = frac >= BEAM_MODEL_WITHIN and worst is not None and worst <= BEAM_MODEL_MAX
        worst_rows = sorted((r for r in rep["checks"] if r.get("status") == "fail"),
                            key=lambda r: -abs(r.get("in_tolerance") or 0))[:3]  # fmt: skip
        rec.check(cid, f"{model} × {dataset}", crit,
                  {"容許內": f"{sm['pass']}/{sm['compared']}", "最大（倍容許）": worst,
                   "最差": [f"{r['label']} {r['in_tolerance']:.1f}×" for r in worst_rows]},
                  "pass" if ok else "demo", group="B", evidence=str(out / "report.json"))  # fmt: skip


# ── C：臨床計畫重算 ───────────────────────────────────────────────────────────


def submit_dosecalc(s: Any, rec: Recorder, plan_sop: str, args: argparse.Namespace, *,
                    beam_model_id: str | None = None, spacing: float | None = None) -> dict[str, Any]:  # fmt: skip
    base = f"/api/v1/studies/{s.study_id}/dosecalc"
    body = {"plan_sop_uid": plan_sop, "engine": "gpu", "grid": "ct", "histories": int(args.histories),
            "calc_spacing_mm": spacing or 2.5,
            **({"beam_model_id": beam_model_id} if beam_model_id else {})}  # fmt: skip
    job = s._post(base, body)
    rec.event("dosecalc-submit", job=job["job_id"], body=body, summary={k: job["summary"].get(k) for k in (
        "total_mu", "fractions", "beam_model", "dose_grid", "calibration_reason", "tps_dose_series_id")})  # fmt: skip
    row = wait(s, base, job["job_id"], rec, args.timeout)
    row["summary"] = job["summary"]
    return row


def load_dosecalc(s: Any, job_id: str) -> str:
    loaded = s._post(f"/api/v1/studies/{s.study_id}/dosecalc/{job_id}/load", {})["results"]
    return next(r["series_id"] for r in loaded if r.get("quantity") != "uncertainty")


def gamma_api(s: Any, ref: str, ev: str, dose_pct: float, dta_mm: float) -> dict[str, Any]:
    g = s._post(f"/api/v1/studies/{s.study_id}/dose-ops/gamma",
                {"reference": ref, "evaluated": ev, "dose_pct": dose_pct, "dta_mm": dta_mm,
                 "threshold_pct": 10})  # fmt: skip
    return g["gamma"]


def suite_recalc(rec: Recorder, args: argparse.Namespace) -> None:
    lib = prepare_library(Path(args.demo), rec.out, "proteas")
    s = open_case(lib, "proteas")
    try:
        ctx = s._get(f"/api/v1/studies/{s.study_id}/planning/context")
        plan = ctx["plans"][0]
        row = submit_dosecalc(s, rec, plan["plan_sop_uid"], args, spacing=args.recalc_spacing)
        dc = row.get("dosecalc") or {}
        notes = dc.get("notes") or []
        summ = row["summary"]
        ok1 = row["status"] == "done" and bool(summ.get("beam_model")) and bool(summ.get("calibration_reason"))
        rec.check("C1", f"臨床計畫重算（計分網格 {args.recalc_spacing:g} mm）的工作完成、寫明射束模型與 CT 曲線",
                  "完成；附註有模型（示範）、CT 曲線、分次",
                  {"狀態": row["status"], "模型": (summ.get("beam_model") or {}).get("name"),
                   "示範模型": (summ.get("beam_model") or {}).get("demo"), "CT 曲線": summ.get("calibration_reason"),
                   "分次": summ.get("fractions"), "MU": summ.get("total_mu"), "秒": dc.get("seconds")},
                  "pass" if ok1 else "fail", group="C", evidence={"job": row["job_id"], "notes": notes})  # fmt: skip
        if row["status"] != "done":
            return
        unc = (dc.get("uncertainty") or {}).get("median_rel_50")
        rec.check("C2", "統計不確定度（≥ 50% 最大劑量的體素，1σ 中位數）", f"≤ {UNCERTAINTY_MAX:.0%}",
                  unc, "pass" if unc is not None and unc <= UNCERTAINTY_MAX else "fail", group="C")  # fmt: skip
        if args.histories_high:
            hi = submit_dosecalc(s, rec, plan["plan_sop_uid"], argparse.Namespace(**{**vars(args),
                                 "histories": args.histories_high}), spacing=args.recalc_spacing)  # fmt: skip
            u_hi = ((hi.get("dosecalc") or {}).get("uncertainty") or {}).get("median_rel_50")
            rec.check("C2b", f"統計不確定度，{args.histories_high:.0e} 歷史", f"≤ {UNCERTAINTY_MAX:.0%}",
                      {"1σ 中位數": u_hi, "秒": (hi.get("dosecalc") or {}).get("seconds")},
                      "pass" if u_hi is not None and u_hi <= UNCERTAINTY_MAX else "fail", group="C",
                      evidence={"job": hi["job_id"]})  # fmt: skip
        mc = load_dosecalc(s, row["job_id"])
        tps = summ["tps_dose_series_id"]
        g3 = gamma_api(s, tps, mc, 3, 2)
        g2 = gamma_api(s, tps, mc, 2, 2)
        r3 = g3.get("pass_rate")
        v3 = "pass" if r3 is not None and r3 >= GAMMA_TOLERANCE else "fail"
        rec.check("C3", "γ 3%/2 mm（全域、10% 門檻）重算 vs TPS",
                  f"≥ {GAMMA_TOLERANCE:.0%}（< {GAMMA_ACTION:.0%} 行動）",
                  {"3%/2 mm": r3, "2%/2 mm": g2.get("pass_rate"), "評估點": g3.get("evaluated")}, v3, group="C",
                  note="TG-218" + ("；低於行動門檻" if r3 is not None and r3 < GAMMA_ACTION else ""))  # fmt: skip
        st = structures_of(s)
        ptvs = [n for n in st if n.upper().startswith("PTV")]
        oars = [n for n in ("BrainStem", "Chiasm", "OpticNerve_L", "OpticNerve_R") if n in st]
        goals, meta = [], []
        for n in ptvs:
            for k, v in (("D95", 95.0), ("D50", 50.0)):
                params = {"volume": v, "volume_unit": "%"}
                goals.append(goal(st[n], "dose_at_volume", ">=", 0, **params))
                meta.append((n, k, "target"))
            goals.append(goal(st[n], "mean", "<=", 999))
            meta.append((n, "mean", "mean"))
        for n in oars:
            goals.append(goal(st[n], "max", "<=", 999, near_max_cc=0.03))
            meta.append((n, "D0.03cc", "oar"))
            goals.append(goal(st[n], "max", "<=", 999))
            meta.append((n, "Dmax", "oar"))
        tps_v, mc_v = evaluate(s, goals, [tps, mc])
        dvh_rows, ok4, ratios = [], True, []
        for g, (n, k, kind) in zip(goals, meta, strict=True):
            a, b = tps_v.get(g["goal_id"]), mc_v.get(g["goal_id"])
            if a is None or b is None:
                continue
            if kind == "mean":
                ratios.append(b / a if a else float("nan"))
                continue
            d_pct = 100 * (b - a) / a if a else float("nan")
            lim_ok = abs(d_pct) <= DVH_TARGET_PCT if kind == "target" else (
                abs(d_pct) <= DVH_OAR_PCT or abs(b - a) <= DVH_OAR_GY)  # fmt: skip
            ok4 &= bool(lim_ok)
            dvh_rows.append(f"{n} {k} {a:.2f}→{b:.2f} Gy ({d_pct:+.1f}%)")
        rec.check("C4", "DVH：PTV 的 D95／D50、器官的 D0.03cc 與最大點（TPS → 重算）",
                  f"PTV ≤ {DVH_TARGET_PCT:g}%；器官 ≤ {DVH_OAR_PCT:g}% 或 ≤ {DVH_OAR_GY:g} Gy", dvh_rows,
                  "pass" if ok4 and dvh_rows else "fail", group="C")  # fmt: skip
        ok5 = bool(ratios) and all(MEAN_RATIO[0] <= r <= MEAN_RATIO[1] for r in ratios)
        rec.check("C5", "PTV 平均劑量比（重算／TPS）", f"{MEAN_RATIO[0]:g}–{MEAN_RATIO[1]:g}",
                  [round(r, 4) for r in ratios], "pass" if ok5 else "fail", group="C")  # fmt: skip
    finally:
        s.__exit__(None, None, None)


# ── D：由 RS 做多種計畫 ───────────────────────────────────────────────────────

CASE_SPEC: dict[str, dict[str, Any]] = {
    "proteas": {"title": "PROTEAS P21 腦轉移 SRS", "template": "builtin:brain-srs", "spacing": 2.5, "srs": True,
                "imrt_beams": [{"gantry_deg": g} for g in range(0, 360, 40)]},
    "pancreatic": {"title": "Pancreatic #014 胰臟", "template": "builtin:abdomen", "spacing": 3.0,
                   "rx": {"ROI": 50.0}, "fractions": 25},
    "lung4d": {"title": "4D-Lung #113 肺（50% 相位）", "template": "builtin:thorax", "spacing": 3.0,
               "rx": {"Tumor_c50": 60.0, "LN_c50": 60.0}, "fractions": 30},
}  # fmt: skip
VARIANT_SPEC: dict[str, dict[str, Any]] = {
    "ss": {"title": "IMRT step-and-shoot", "technique": "imrt", "options": {"imrt_delivery": "step_and_shoot"}},
    "sw": {"title": "IMRT sliding window", "technique": "imrt", "options": {"imrt_delivery": "sliding_window"}},
    "vs": {"title": "VMAT（sweep 序列）", "technique": "vmat", "options": {"vmat_sequencing": "sweep"}},
    "va": {"title": "VMAT（照梯度長開口）", "technique": "vmat", "options": {"vmat_sequencing": "aperture"}},
    "to": {"title": "IMRT 取捨候選（3 個）", "technique": "imrt",
           "options": {"imrt_delivery": "step_and_shoot", "candidates": 3, "anchors": True}},
}  # fmt: skip


def goalset_for(s: Any, case: str, rec: Recorder) -> tuple[dict[str, Any], str]:
    """照使用者的操作：（有臨床計畫的話選它）→ 套模板 → 名稱不是 PTV 的靶區自己加處方 → 手動加器官條件 →
    沒對到結構的條件拿掉。回 (條件組, 臨床計畫的 SOP UID 或空)。"""
    spec = CASE_SPEC[case]
    base = f"/api/v1/studies/{s.study_id}/planning"
    ctx = s._get(f"{base}/context")
    st = {x["name"]: x for x in ctx["structures"]}
    plan_sop = ctx["plans"][0]["plan_sop_uid"] if ctx["plans"] else ""
    body: dict[str, Any] = {"template_id": spec["template"]}
    if plan_sop:
        body["plan_sop_uid"] = plan_sop
    if spec.get("rx"):
        body["prescription"] = [{"structure_id": st[n]["structure_id"], "name": n, "dose_gy": d, "source": "user"}
                                for n, d in spec["rx"].items()]  # fmt: skip
        body["fractions"] = spec["fractions"]
    gs = s._post(f"{base}/suggest", body)
    # 跟介面一樣原樣送出（對不到結構的也送：例如沒有 BODY 時的身體熱點，工作用 CT 推出的身體）
    goals = list(gs["goals"])
    if case == "pancreatic":
        goals.append(goal(st["Stomach_duo_planCT"], "max", "<=", 55.0, role="constraint",
                          source="QUANTEC：十二指腸 D0.03cc < 55 Gy", near_max_cc=0.03))  # fmt: skip
        goals.append(goal(st["Bowel_sm_planCT"], "volume_at_dose", "<=", 195.0, unit="cc",
                          source="QUANTEC：小腸 V45 < 195 cc", dose_gy=45.0))  # fmt: skip
    gs = {**gs, "goals": goals}
    rec.event("goalset", case=case, prescription=[(p["name"], p["dose_gy"]) for p in gs["prescription"]],
              fractions=gs["fractions"], goals=len(goals),
              unmatched=[g["structure"] for g in goals if not g.get("structure_id")])  # fmt: skip
    return gs, plan_sop


def run_planning(s: Any, rec: Recorder, case: str, variant: str, gs: dict[str, Any], plan_sop: str,
                 args: argparse.Namespace) -> dict[str, Any]:  # fmt: skip
    spec, v = CASE_SPEC[case], VARIANT_SPEC[variant]
    base = f"/api/v1/studies/{s.study_id}/planning"
    opts = {"calc_spacing_mm": spec["spacing"], "candidates": 1, "anchors": False, **v["options"]}
    scenario: dict[str, Any] = {"technique": v["technique"], "plan_sop_uid": plan_sop, "options": opts}
    if v["technique"] == "imrt" and spec.get("imrt_beams"):
        scenario["beams"] = spec["imrt_beams"]
    if not plan_sop:
        scenario["isocenter"] = "target"
    job = s._post(f"{base}/jobs", {"name": f"{case}-{variant}", "goalset": gs, "scenario": scenario})
    rec.event("planning-submit", case=case, variant=variant, job=job["job_id"], scenario=scenario,
              summary={k: job["summary"].get(k) for k in ("beam_model", "calc_grid", "arcs", "beams")})  # fmt: skip
    t0 = time.time()
    row = wait(s, f"{base}/jobs", job["job_id"], rec, args.timeout)
    row["wall_seconds"] = round(time.time() - t0)
    row["summary"] = job["summary"]
    return row


def suite_planning(rec: Recorder, args: argparse.Namespace, cases: list[str], variants: list[str]) -> None:
    for case in cases:
        lib = prepare_library(Path(args.demo), rec.out, case)
        s = open_case(lib, case)
        try:
            gs, plan_sop = goalset_for(s, case, rec)
            rx = {p["structure_id"]: float(p["dose_gy"]) for p in gs["prescription"] if p.get("dose_gy")}
            (rec.out / "planning").mkdir(parents=True, exist_ok=True)
            (rec.out / "planning" / f"{case}-goalset.json").write_text(json.dumps(gs, ensure_ascii=False, indent=1),
                                                                      encoding="utf-8")  # fmt: skip
            for variant in variants:
                pid = f"D.{case}.{variant}"
                try:
                    row = run_planning(s, rec, case, variant, gs, plan_sop, args)
                except Exception as exc:  # noqa: BLE001 — 一個計畫失敗不擋其他的
                    rec.check(pid, f"{CASE_SPEC[case]['title']} · {VARIANT_SPEC[variant]['title']}", "工作完成",
                              repr(exc), "error", group="D")  # fmt: skip
                    continue
                judge_plan(s, rec, lib, case, variant, row, gs, rx, args)
        finally:
            s.__exit__(None, None, None)


def judge_plan(s: Any, rec: Recorder, lib: Path, case: str, variant: str, row: dict[str, Any], gs: dict[str, Any],
               rx: dict[str, float], args: argparse.Namespace) -> None:  # fmt: skip
    spec = CASE_SPEC[case]
    title = f"{spec['title']} · {VARIANT_SPEC[variant]['title']}"
    pid = f"D.{case}.{variant}"
    if row["status"] != "done":
        rec.check(pid, title, "工作完成", row.get("error"), "fail", group="D", evidence={"job": row["job_id"]})
        return
    res = row["planning"]
    cands = [c for c in res["candidates"] if c.get("deliverable")]
    goals = {g["goal_id"]: g for g in row["goalset"]["goals"]}
    work = Path(args.data_dir) / "dosecalc" / row["job_id"]
    rec.check(pid, title, "工作完成、有可照射的候選", {"候選": [c["candidate_id"] for c in cands],
              "耗時（秒）": row["wall_seconds"], "附註": res.get("notes")}, "pass" if cands else "fail", group="D",
              evidence={"job": row["job_id"], "work_dir": str(work)})  # fmt: skip
    top_rx = max(rx.values()) if rx else None
    for c in cands:
        cid = f"{pid}.{c['candidate_id']}"
        label = f"{title} {c['candidate_id']}" + (f"（{c.get('label')}）" if c.get("label") else "")
        ev = {e["goal_id"]: e for e in c["evaluation"]}
        # D1 硬限制
        bad = [f"{goals[k]['structure']} {goals[k]['metric']} {goals[k]['op']} {goals[k]['value']}：{fmt(e['value'])}"
               for k, e in ev.items() if goals.get(k, {}).get("role") == "constraint" and e["status"] == "fail"
               and not e.get("noise_limited")]  # fmt: skip
        noise = [k for k, e in ev.items() if e.get("noise_limited") and e["status"] == "fail"]
        rec.check(f"{cid}.D1", f"{label}：硬限制", "全部達成或在統計不確定度內",
                  {"沒達成": bad or "無", "雜訊內": len(noise)}, "fail" if bad else "pass", group="D")  # fmt: skip
        # D2 覆蓋
        cov, ok2 = [], True
        for k, e in ev.items():
            g = goals.get(k) or {}
            p = g.get("params") or {}
            is_d95 = g.get("metric") == "dose_at_volume" and float(p.get("volume", 0)) == 95.0
            if is_d95 and g.get("structure_id") in rx:
                d = rx[g["structure_id"]]
                frac = (e["value"] or 0) / d
                ok2 &= frac >= COVERAGE_MIN
                cov.append(f"{g['structure']} D95 {fmt(e['value'])} Gy（{frac:.1%}）")
        rec.check(f"{cid}.D2", f"{label}：靶區覆蓋", f"每個靶區 D95 ≥ {COVERAGE_MIN:.0%} 處方", cov,
                  "pass" if ok2 and cov else "fail", group="D")  # fmt: skip
        # D2b 計畫報告的條件值 vs 檢視器的 DVH（同一個劑量：載入候選 → 照使用者看到的評估）
        viewer = viewer_consistency(s, rec, row, c, cid, label, goals, rx)
        # D3 熱點（整個劑量的最大點：比 D0.03cc 保守）
        try:
            dmax = float(np.nanmax(np.load(work / "out" / c["candidate_id"] / "dose.npy")))
        except OSError:
            dmax = None
        lim = HOTSPOT_SRS if spec.get("srs") else HOTSPOT_CONVENTIONAL
        ok3 = dmax is not None and top_rx is not None and dmax <= lim * top_rx
        rec.check(f"{cid}.D3", f"{label}：熱點", f"最大劑量點 ≤ {lim:.0%} 處方",
                  None if dmax is None or not top_rx else f"{dmax:.2f} Gy（{dmax / top_rx:.1%}）",
                  "pass" if ok3 else "fail", group="D", note="用最大點，比 D0.03cc 保守")  # fmt: skip
        # D4 可照射性
        checks = c.get("checks") or []
        failed = [f"{k['check']} {fmt(k.get('detail'))}" for k in checks if not k.get("ok")]
        rec.check(f"{cid}.D4", f"{label}：可照射性", "最小 MU、每度葉片移動、每度 MU、照射時間全過",
                  {"沒過": failed or "無", "照射時間（秒）": next((k.get("detail") for k in checks
                                                                 if k["check"] == "delivery_time_s"), None)},
                  "fail" if failed else "pass", group="D")  # fmt: skip
        # D5 MC／CCCS
        ratio = (c.get("mc_vs_cccs") or {}).get("median")
        rec.check(f"{cid}.D5", f"{label}：Monte Carlo／CCCS", f"{MC_CCCS[0]:g}–{MC_CCCS[1]:g}", ratio,
                  "pass" if ratio is not None and MC_CCCS[0] <= ratio <= MC_CCCS[1] else "fail", group="D")  # fmt: skip
        # D6 RTPLAN 匯出讀回
        export_check(s, rec, row, c, cid, label, work)
        # D8 記錄
        rec.check(f"{cid}.D8", f"{label}：MU 與耗時", "記錄",
                  {"MU": c.get("total_mu"), "射束／弧": len(c.get("beams") or []), "耗時": c.get("timings")},
                  "info", group="D", note="PROTEAS 臨床計畫 6015 MU" if case == "proteas" else "")  # fmt: skip
        # D7 獨立重算（每個計畫的第一個候選）
        if c is cands[0] and not args.skip_recalc:
            try:
                independent_recalc(s, rec, lib, case, row, c, cid, label, work, rx, goals, viewer, args)
            except Exception as exc:  # noqa: BLE001
                rec.check(f"{cid}.D7", f"{label}：獨立重算", "γ 3%/2 mm ≥ 95%；靶區 D95 差 ≤ 2%",
                          repr(exc), "error", group="D", evidence=traceback.format_exc()[-2000:])  # fmt: skip


def viewer_consistency(s: Any, rec: Recorder, row: dict[str, Any], c: dict[str, Any], cid: str, label: str,
                       goals: dict[str, Any], rx: dict[str, float]) -> dict[str, float | None]:  # fmt: skip
    """候選的劑量載入病例 → 用檢視器的評估（CT 解析度的結構遮罩）算同一組條件 → 跟計畫模組自己報的比。
    回檢視器的值（goal_id → 值）。"""
    base = f"/api/v1/studies/{s.study_id}/planning"
    r = s._post(f"{base}/jobs/{row['job_id']}/candidates/{c['candidate_id']}/load", {})
    gl = [g for g in goals.values() if g.get("structure_id")]
    st = structures_of(s)
    tg = {g["structure"]: goal(st[g["structure"]], "mean", "<=", 999) for g in gl
          if g["structure_id"] in rx and g["structure"] in st}  # fmt: skip
    vals = evaluate(s, gl + list(tg.values()), [r["series_id"]])[0]
    viewer_means[cid] = {n: vals.get(m["goal_id"]) for n, m in tg.items()}
    own = {e["goal_id"]: e["value"] for e in c["evaluation"]}
    rows, worst = [], 0.0
    for g in gl:
        a, b = own.get(g["goal_id"]), vals.get(g["goal_id"])
        if a is None or b is None:
            continue
        ref = rx.get(g["structure_id"]) or max(rx.values(), default=0) or 1.0
        d = 100 * (b - a) / ref if g.get("unit") in ("Gy", "%Rx", None) or g["metric"] != "volume_at_dose" else 0.0
        if g["metric"] == "volume_at_dose":
            d = 100 * (b - a) / a if a else 0.0
        worst = max(worst, abs(d))
        if abs(d) > 1.0:
            rows.append(f"{g['structure']} {g['metric']} {fmt(g.get('params'))}：{a:.2f} → {b:.2f}")
    rec.check(f"{cid}.D2b", f"{label}：計畫報告的條件值 vs 檢視器的 DVH", "差 ≤ 2% 處方（體積類 ≤ 2%）",
              {"最大差（%）": round(worst, 2), "差超過 1% 的": rows or "無"}, "pass" if worst <= 2.0 else "fail",
              group="D", evidence={"series": r["series_id"]})  # fmt: skip
    return vals


def export_check(s: Any, rec: Recorder, row: dict[str, Any], c: dict[str, Any], cid: str, label: str,
                 work: Path) -> None:  # fmt: skip
    import pydicom
    from rtgaia_dosecalc.delivery import Delivery
    from rtgaia_dosecalc.from_rtplan import read_delivery

    base = f"/api/v1/studies/{s.study_id}/planning"
    exp = s._post(f"{base}/jobs/{row['job_id']}/candidates/{c['candidate_id']}/save", {"purpose": "download"})
    j = wait_export(s, exp["job_id"])
    raw_bytes = s._client.get(f"/api/v1/jobs/{exp['job_id']}/download", headers=s._headers).content
    path = rec.out / "planning" / f"{cid}.rtplan.dcm"
    path.write_bytes(raw_bytes)
    ds = pydicom.dcmread(io.BytesIO(raw_bytes))
    back, why = read_delivery(path)
    mine = Delivery.from_wire(json.loads((work / "out" / c["candidate_id"] / "delivery.json").read_text("utf-8")))
    problems = []
    if back is None:
        problems.append(f"讀不回來：{why}")
    else:
        if len(back.beams) != len(mine.beams):
            problems.append(f"射束數 {len(mine.beams)} → {len(back.beams)}")
        for a, b in zip(mine.beams, back.beams, strict=False):
            if abs(a.mu - b.mu) > 0.5:
                problems.append(f"{a.name} MU {a.mu:.1f} → {b.mu:.1f}")
            if len(a.control_points) != len(b.control_points):
                problems.append(f"{a.name} 控制點 {len(a.control_points)} → {len(b.control_points)}")
    rec.check(f"{cid}.D6", f"{label}：RTPLAN 匯出讀回", "射束數、每束 MU（±0.5）、控制點數一致",
              {"狀態": j["status"], "標籤": str(getattr(ds, "RTPlanLabel", "")), "問題": problems or "無"},
              "pass" if j["status"] == "done" and not problems else "fail", group="D", evidence=str(path))  # fmt: skip


def independent_recalc(s: Any, rec: Recorder, lib: Path, case: str, row: dict[str, Any], c: dict[str, Any], cid: str,
                       label: str, work: Path, rx: dict[str, float], goals: dict[str, Any],
                       viewer: dict[str, float | None], args: argparse.Namespace) -> None:  # fmt: skip
    """存入資料庫 → 重新開啟（帶剛存的 RTPLAN）→ 劑量計算模組 GPU MC（同一個射束模型）→ γ 對計畫劑量、靶區 D95。"""
    from rtgaia_core import gamma as gm
    from rtgaia_dosecalc.package import CalcResult
    from rtgaia_geom import Grid

    base = f"/api/v1/studies/{s.study_id}/planning"
    exp = s._post(f"{base}/jobs/{row['job_id']}/candidates/{c['candidate_id']}/save", {"purpose": "library"})
    j = wait_export(s, exp["job_id"])
    if j["status"] != "done":
        raise RuntimeError(f"存入資料庫失敗：{j.get('error')}")
    import pydicom

    raw_bytes = s._client.get(f"/api/v1/jobs/{exp['job_id']}/download", headers=s._headers).content
    plan_sop = str(pydicom.dcmread(io.BytesIO(raw_bytes)).SOPInstanceUID)
    rec.event("saved-to-library", candidate=cid, plan_sop=plan_sop)
    model_id = (row["summary"].get("beam_model") or {}).get("model_id")
    s2 = open_case(lib, case, extra_plan_sop=plan_sop)
    try:
        dc = submit_dosecalc(s2, rec, plan_sop, args, beam_model_id=model_id,
                             spacing=CASE_SPEC[case]["spacing"])  # fmt: skip
        if dc["status"] != "done":
            raise RuntimeError(f"重算失敗：{dc.get('error')}")
        dwork = Path(args.data_dir) / "dosecalc" / dc["job_id"]
        res = CalcResult.read(dwork / "out")
        ev_grid = Grid.from_wire(json.loads((dwork / "in" / "input.json").read_text("utf-8"))["dose_grid"])
        pres = json.loads((work / "out" / "result.json").read_text("utf-8"))
        ref = np.load(work / "out" / c["candidate_id"] / "dose.npy")
        ref_grid = Grid.from_wire(pres["calc_grid"])
        crit = gm.GammaCriteria(dose_pct=3.0, dta_mm=2.0, threshold_pct=10.0)
        g = gm.gamma_3d(ref, ref_grid, res.dose_gy, ev_grid, np.eye(4), crit)
        rate = g.stats["pass_rate"]
        # 靶區 D95：同一組條件在重算的劑量上評估（第二個病例的結構 ID 用名稱對）
        mc = load_dosecalc(s2, dc["job_id"])
        st2 = structures_of(s2)
        d95 = [gg for gg in goals.values() if gg["metric"] == "dose_at_volume" and gg.get("structure_id") in rx
               and float((gg.get("params") or {}).get("volume", 0)) == 95.0]  # fmt: skip
        remap = [{**gg, "structure_id": st2[gg["structure"]]["structure_id"]} for gg in d95 if gg["structure"] in st2]
        # 平均劑量（對網格在邊緣的取樣不敏感）：分辨「整體偏低」與「邊緣的取樣差」
        means = [goal(st2[gg["structure"]], "mean", "<=", 999) for gg in remap]
        vals = evaluate(s2, remap + means, [mc])[0] if remap else {}
        cev = viewer  # 同一把尺：候選的劑量也是用檢視器的評估
        diffs = []
        for gg in remap:
            a, b = cev.get(gg["goal_id"]), vals.get(gg["goal_id"])
            if a and b is not None:
                diffs.append((gg["structure"], a, b, 100 * (b - a) / a))
        ref_means = viewer_means.get(cid, {})
        mean_rows = []
        for gg, mg in zip(remap, means, strict=True):
            a, b = ref_means.get(gg["structure"]), vals.get(mg["goal_id"])
            if a and b is not None:
                mean_rows.append(f"{gg['structure']} {a:.2f}→{b:.2f} Gy（{100 * (b - a) / a:+.1f}%）")
        ok = rate is not None and rate >= GAMMA_TOLERANCE and all(abs(d[3]) <= RECALC_D95_PCT for d in diffs)
        rec.check(f"{cid}.D7", f"{label}：存入資料庫 → 重新開啟 → 獨立重算",
                  f"γ 3%/2 mm ≥ {GAMMA_TOLERANCE:.0%}；靶區 D95 差 ≤ {RECALC_D95_PCT:g}%",
                  {"γ 通過率": rate, "D95": [f"{n} {a:.2f}→{b:.2f} Gy（{d:+.1f}%）" for n, a, b, d in diffs],
                   "平均（記錄）": mean_rows,
                   "重算不確定度": ((dc.get("dosecalc") or {}).get("uncertainty") or {}).get("median_rel_50"),
                   "模型": model_id},
                  "pass" if ok else "fail", group="D",
                  evidence={"plan_sop": plan_sop, "dosecalc_job": dc["job_id"]})  # fmt: skip
    finally:
        s2.__exit__(None, None, None)


# ── E：錯誤處理 ───────────────────────────────────────────────────────────────


def suite_negative(rec: Recorder, args: argparse.Namespace) -> None:
    lib = prepare_library(Path(args.demo), rec.out, "vs")
    s = open_case(lib, "vs")
    try:
        ctx = s._get(f"/api/v1/studies/{s.study_id}/planning/context")
        plan = ctx["plans"][0]["plan_sop_uid"] if ctx["plans"] else ""
        out = {}
        for lang in ("zh-TW", "en"):
            code, body = raw(s, "POST", f"/api/v1/studies/{s.study_id}/dosecalc",
                             {"plan_sop_uid": plan, "engine": "gpu", "grid": "ct"}, lang)  # fmt: skip
            out[f"劑量計算 {lang}"] = (code, _detail(body))
            gs = s._post(f"/api/v1/studies/{s.study_id}/planning/suggest", {"template_id": "builtin:brain"})
            st = {x["name"]: x for x in ctx["structures"]}
            gl = [goal(st["TV"], "dose_at_volume", ">=", 12.0, volume=95.0, volume_unit="%")] if "TV" in st else []
            code2, body2 = raw(s, "POST", f"/api/v1/studies/{s.study_id}/planning/jobs",
                               {"goalset": {**gs, "goals": gl, "prescription": [], "fractions": 1},
                                "scenario": {"technique": "imrt"}}, lang)  # fmt: skip
            out[f"逆向計畫 {lang}"] = (code2, _detail(body2))
        ok = all(v[0] == 422 and "NO_CT" in json.dumps(v[1], ensure_ascii=False) for v in out.values())
        rec.check("E1", "只有 MR 的病例（VS）送劑量計算、逆向計畫", "422 NO_CT，中英文訊息清楚",
                  {k: f"{v[0]} {v[1]}" for k, v in out.items()}, "pass" if ok else "fail", group="E")  # fmt: skip
    finally:
        s.__exit__(None, None, None)
    lib = prepare_library(Path(args.demo), rec.out, "pancreatic")
    s = open_case(lib, "pancreatic")
    try:
        code, body = raw(s, "POST", f"/api/v1/studies/{s.study_id}/dosecalc",
                         {"plan_sop_uid": "1.2.3.4", "engine": "gpu", "grid": "ct"})  # fmt: skip
        rec.check("E2", "沒有計畫的病例（Pancreatic）送劑量計算", "拒絕、錯誤碼明確", f"{code} {_detail(body)}",
                  "pass" if 400 <= code < 500 else "fail", group="E")  # fmt: skip
        gs = s._post(f"/api/v1/studies/{s.study_id}/planning/suggest", {"template_id": "builtin:generic"})
        results = {}
        for name, opts in (("網格 7 mm", {"calc_spacing_mm": 7}), ("vmat_sequencing=x", {"vmat_sequencing": "x"}),
                           ("候選 9 個", {"candidates": 9})):  # fmt: skip
            code, body = raw(s, "POST", f"/api/v1/studies/{s.study_id}/planning/jobs",
                             {"goalset": gs, "scenario": {"technique": "vmat", "options": opts}})  # fmt: skip
            results[name] = f"{code} {_detail(body)}"
        ok = all(v.startswith("422") and "BAD_SCENARIO" in v for v in results.values())
        rec.check("E3", "不合法的選項", "422 BAD_SCENARIO、訊息說明範圍", results, "pass" if ok else "fail", group="E")
    finally:
        s.__exit__(None, None, None)


def _detail(body: Any) -> Any:
    if isinstance(body, dict):
        d = body.get("detail", body)
        if isinstance(d, dict):
            return {k: d[k] for k in ("code", "message", "problems") if k in d}
        return d
    return body


# ── F：再現性 ─────────────────────────────────────────────────────────────────


def suite_repeat(rec: Recorder, args: argparse.Namespace) -> None:
    case = "proteas"
    lib = prepare_library(Path(args.demo), rec.out, case)
    s = open_case(lib, case)
    try:
        gs, plan_sop = goalset_for(s, case, rec)
        rows = [run_planning(s, rec, case, "ss", gs, plan_sop, args) for _ in range(2)]
        if any(r["status"] != "done" for r in rows):
            rec.check("F1", "同一個工作跑兩次", "都完成", [r["status"] for r in rows], "fail", group="F")
            return
        c = [next(x for x in r["planning"]["candidates"] if x.get("deliverable")) for r in rows]
        rx = max(float(p["dose_gy"]) for p in gs["prescription"] if p.get("dose_gy"))
        e0 = {e["goal_id"]: e["value"] for e in c[0]["evaluation"]}
        e1 = {e["goal_id"]: e["value"] for e in c[1]["evaluation"]}
        diffs = {k: abs(e1[k] - e0[k]) for k in e0 if e0[k] is not None and e1.get(k) is not None}
        worst_k = max(diffs, key=lambda k: diffs[k]) if diffs else None
        worst = 100 * diffs[worst_k] / rx if worst_k else 0.0
        mu = [x.get("total_mu") or 0.0 for x in c]
        dmu = 100 * abs(mu[1] - mu[0]) / mu[0] if mu[0] else float("nan")
        names = {g["goal_id"]: f"{g['structure']} {g['metric']}" for g in rows[0]["goalset"]["goals"]}
        ok = worst <= REPEAT_GOAL_PCT_RX and dmu <= REPEAT_MU_PCT
        rec.check("F1", "同一個 PROTEAS IMRT 工作跑兩次",
                  f"條件值差 ≤ {REPEAT_GOAL_PCT_RX:g}% 處方；總 MU 差 ≤ {REPEAT_MU_PCT:g}%",
                  {"最大差（% 處方）": round(worst, 2), "在": names.get(worst_k, worst_k), "MU": mu,
                   "MU 差（%）": round(dmu, 2)}, "pass" if ok else "fail", group="F",
                  evidence=[r["job_id"] for r in rows])  # fmt: skip
    finally:
        s.__exit__(None, None, None)


# ── 主程式 ────────────────────────────────────────────────────────────────────


def environment() -> dict[str, Any]:
    def sh(*cmd: str) -> str:
        try:
            return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=False).stdout.strip()
        except OSError:
            return ""

    from rtgaia_dosecalc.cccs import engine as cccs
    from rtgaia_dosecalc.gpumc import engine as gpumc

    return {"commit": sh("git", "rev-parse", "--short", "HEAD"), "dirty": bool(sh("git", "status", "--porcelain")),
            "gpu": sh("nvidia-smi", "--query-gpu=name,driver_version,memory.total", "--format=csv,noheader"),
            "engines": f"{gpumc.ENGINE_VERSION}、{cccs.ENGINE_VERSION}", "python": sys.version.split()[0]}  # fmt: skip


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", required=True)
    ap.add_argument("--suites", default=",".join(SUITES))
    ap.add_argument("--cases", default=",".join(CASES))
    ap.add_argument("--variants", default=",".join(VARIANTS))
    ap.add_argument("--demo", default=str(ROOT / "data" / "demo"))
    ap.add_argument("--data-dir", default=str(ROOT / ".rtgaia" / "tmp" / "bench-case-data"),
                    help="RTGAIA_DATA_DIR：物理表、點核、MU 校正的快取與工作目錄")  # fmt: skip
    ap.add_argument("--histories", type=float, default=1e9, help="劑量計算模組重算的歷史數")
    ap.add_argument("--recalc-spacing", type=float, default=2.0, help="臨床計畫重算的計分網格（SRS：≤ 2 mm）")
    ap.add_argument("--histories-high", type=float, default=4e9, help="臨床計畫另跑一次的歷史數（0 不跑）")
    ap.add_argument("--model-histories", type=float, default=1e9, help="射束模型比對每個設定的歷史數")
    ap.add_argument("--timeout", type=float, default=5400)
    ap.add_argument("--skip-recalc", action="store_true", help="逆向計畫不做獨立重算（D7）")
    args = ap.parse_args()
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    os.environ["RTGAIA_DATA_DIR"] = str(Path(args.data_dir).resolve())
    rec = Recorder(out, environment())
    rec.event("start", args=vars(args), meta=rec.meta)
    suites = [x for x in args.suites.split(",") if x]
    unknown = [x for x in suites if x not in SUITES]
    if unknown:
        raise SystemExit(f"不認識的組：{unknown}（有：{SUITES}）")
    runners = {
        "engine": lambda: suite_engine(rec, args),
        "beam-model": lambda: suite_beam_model(rec, args),
        "recalc": lambda: suite_recalc(rec, args),
        "negative": lambda: suite_negative(rec, args),
        "planning": lambda: suite_planning(rec, args, args.cases.split(","), args.variants.split(",")),
        "repeat": lambda: suite_repeat(rec, args),
    }
    for name in suites:
        t0 = time.time()
        rec.event("suite-start", suite=name)
        try:
            runners[name]()
        except Exception as exc:  # noqa: BLE001 — 一組失敗照樣跑下一組，記下來
            rec.check(f"{name}.error", f"{name} 這一組中途失敗", "跑完", repr(exc), "error",
                      evidence=traceback.format_exc()[-4000:])  # fmt: skip
        rec.event("suite-end", suite=name, seconds=round(time.time() - t0))
    rec.write()
    bad = [c for c in rec.checks if c["verdict"] in ("fail", "error")]
    print(f"\n報告：{out / 'report.md'}；不通過／沒跑成 {len(bad)} 項")
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
