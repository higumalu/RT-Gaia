#!/usr/bin/env python3
"""RT-Gaia 的 MCP 服務（stdio）：讓外部 agent（Claude Code、Codex、agy、hermes、Gemini CLI…）用 RT-Gaia。

只用標準函式庫，任何 Python 3.10+ 都能跑；它只是 `/api/v1` 的客戶端，用使用者在帳號選單建的「Agent 金鑰」，
權限照伺服器上管理員的 Agent 設定（讀取一律可以，寫入照功能群；帳號、密碼、Agent 自己的設定與金鑰永遠不行）。

    RTGAIA_URL=http://rt-gaia.example:8081 RTGAIA_AGENT_KEY=rta_… python3 scripts/rtgaia-mcp.py

工具：
* `whoami`：這把金鑰代表誰、角色、經哪個 agent。
* `list_routes`：能打的 API（方法、路徑、功能群、說明、能不能用）。
* `call_api`：打一條 API（JSON 進 JSON 出；二進位回應只回大小與型別）。
* `list_structures`、`structure_checks`：開著的病例的結構、用數字檢查結構（體積範圍、重疊）。
* 自動駕駛（Agent 專用通道）：`list_cases` → `start_run`（開一次執行；之後的請求都用這次執行的金鑰，寫入標成這次
  執行的、可一鍵復原、面板看得到進度）→ `overview`／`view`（伺服器畫的圖，0–1000 刻度；軸向、冠狀、矢狀，可放大）
  → `create_structure` → `aim`（先瞄準：點、框、套索或塗抹，三個方向通過落點的圖與檢查）→ `prompt`（執行瞄準過的
  提示，nnInteractive；回結果的三面圖與警告）→ 不對就 `undo` → `inspect`／`structure_checks` → `finish`。
  外輪廓用 `operate`（op ＝ body，伺服器從影像找），不用一點一點圈。人在面板按暫停 → 工具回
  「暫停中」；按停止 → 這次執行結束。

各家 agent 的設定見 `docs/agent.md`。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

PROTOCOL = "2025-06-18"
MAX_TEXT = 20000

TOOLS: list[dict[str, Any]] = [
    {
        "name": "whoami",
        "description": "Who this RT-Gaia agent key acts for: user, role (capped by the key) and the agent label.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_routes",
        "description": (
            "RT-Gaia API routes this key may call: method, path, function group, one-line summary, "
            "and whether it is allowed. Use `filter` to narrow by a word in the path. With `detail` (use it with a "
            "filter), each route also lists its path and query parameters, whether it takes a JSON body (with the "
            "schema when the body is typed) and its full description, which says what the body holds. DELETE on a "
            "job route cancels a running job; a finished job answers 409 JOB_FINISHED and stays in the list."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "filter": {"type": "string"},
                "allowed_only": {"type": "boolean"},
                "detail": {"type": "boolean", "description": "add parameters, body and full description"},
            },
        },
    },
    {
        "name": "call_api",
        "description": (
            "Call an RT-Gaia API route (path relative to /api/v1, for example /catalog/patients or "
            "/studies/{study_id}/structures). JSON in, JSON out. Writes are limited by the administrator's agent "
            "settings; results of writes are recorded as done by this agent."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"]},
                "path": {"type": "string"},
                "query": {"type": "object"},
                "body": {"type": "object"},
                "session_id": {
                    "type": "string",
                    "description": "X-RTGaia-Session, when the route needs a specific open case",
                },
            },
            "required": ["method", "path"],
        },
    },
    {
        "name": "list_structures",
        "description": (
            "Structures of an open case (study_id from GET /sessions/current): name, volume in cc, status, "
            "and whether an agent drew it."
        ),
        "inputSchema": {"type": "object", "properties": {"study_id": {"type": "string"}}, "required": ["study_id"]},
    },
    {
        "name": "structure_checks",
        "description": (
            "Check structures with numbers: volume against the usual adult range, size (too wide for a tubular "
            "organ, too long for the others) and overlap with other structures of the same set."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "study_id": {"type": "string"},
                "structure_ids": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["study_id", "structure_ids"],
        },
    },
    {
        "name": "list_cases",
        "description": "Cases on the worklist: case_id, study_id, patient, date, description; `filter` matches any.",
        "inputSchema": {"type": "object", "properties": {"filter": {"type": "string"}}},
    },
    {
        "name": "start_run",
        "description": (
            "Start an agent run on a case (autopilot contouring). Everything you write until finish is marked as this "
            "run's, shows live in the person's Agent panel, and can be undone in one go. Only one run at a time."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "case_id": {"type": "string"},
                "summary": {"type": "string", "description": "Patient summary and what you were asked to do"},
                "model": {"type": "string", "description": "Your model name, shown in the panel"},
            },
            "required": ["case_id"],
        },
    },
    {
        "name": "overview",
        "description": (
            "One picture of every `every`-th axial slice of the run's case (default 5), each labelled with its slice "
            "number (the number the viewer shows). Use it to find the slice where an organ is."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "every": {"type": "integer", "minimum": 1},
                "window": {"type": "string", "enum": ["default", "soft", "lung", "bone", "brain"]},
            },
        },
    },
    {
        "name": "view",
        "description": (
            "One slice (axial, coronal or sagittal) with a 0–1000 ruler on all four sides, structure outlines (the "
            "given structure thick) and your earlier prompts on that slice (green circle include, red cross exclude, "
            "yellow box, grey = undone). Positions for aim are read off this ruler. Give x, y and fov_mm to zoom in "
            "around a point: the ruler of a zoomed view still shows the numbers of the whole slice, so you can use "
            "them as they are. Axial: patient's right on the image left, anterior at the top. Coronal: head at the "
            "top, patient's right on the left. Sagittal: head at the top, anterior on the left."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "plane": {"type": "string", "enum": ["axial", "coronal", "sagittal"]},
                "slice": {"type": "integer", "minimum": 1},
                "structure_id": {"type": "string"},
                "x": {"type": "number", "description": "zoom centre (0–1000)"},
                "y": {"type": "number", "description": "zoom centre (0–1000)"},
                "fov_mm": {"type": "number", "description": "zoomed field of view in mm, e.g. 120"},
                "window": {"type": "string", "enum": ["default", "soft", "lung", "bone", "brain"]},
            },
            "required": ["slice"],
        },
    },
    {
        "name": "create_structure",
        "description": "Create an empty structure in the run's case (TG-263 name; add the suffix _AI). Returns its id.",
        "inputSchema": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "color": {"type": "array", "items": {"type": "integer"}}},
            "required": ["name"],
        },
    },
    {
        "name": "aim",
        "description": (
            "Aim before you prompt, on a slice of any plane, positions read off the ruler of view. Shapes: a point "
            "(x, y); a box (x, y to x2, y2), good for a tumour, a node or a compact organ; a lasso (shape=lasso, "
            "points=[[x, y], ...] around the organ on that slice, closed automatically), good for a large or "
            "irregular organ; a scribble (shape=scribble, points along a line through the organ), good for a long "
            "thin one (cord, oesophagus) or to exclude along a boundary. Every shape can include (positive=true) or "
            "exclude (positive=false). Nothing is drawn yet. You get one picture with the axial, coronal and "
            "sagittal planes through the centre of the shape, zoomed around it, the centre marked by a cross and "
            "the shape in yellow (red = exclude), plus the HU there, whether it is inside the body and inside other "
            "structures; for a lasso or scribble also how much of it lies outside the body or in another "
            "structure. Check all three planes: is the cross on the organ you mean? If not, aim again (any plane). "
            "Aims outside the body or inside a structure it must not overlap are refused (blocks) and get no "
            "aim_id. Give expect_slices, the axial slices you expect the whole structure to span (read off the "
            "coronal or sagittal panel); a result longer than that is only pointed out, since the guess may be off."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "structure_id": {"type": "string"},
                "plane": {"type": "string", "enum": ["axial", "coronal", "sagittal"]},
                "slice": {"type": "integer", "minimum": 1},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "x2": {"type": "number", "description": "box only"},
                "y2": {"type": "number", "description": "box only"},
                "shape": {"type": "string", "enum": ["point", "box", "lasso", "scribble"]},
                "points": {
                    "type": "array",
                    "items": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
                    "description": "lasso or scribble: [[x, y], ...] on the slice (x, y may be left out then)",
                },
                "positive": {"type": "boolean", "description": "false = exclude"},
                "expect_slices": {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2},
                "fov_mm": {"type": "number", "description": "field of view of each panel in mm (default 160)"},
                "why": {"type": "string"},
            },
            "required": ["structure_id", "slice"],
        },
    },
    {
        "name": "prompt",
        "description": (
            "Run an aim with nnInteractive (interactive 3D segmentation): an include point outlines the whole object "
            "at that point in 3D, an exclude point removes it; a box, lasso or scribble outlines what it covers "
            "(or removes it when positive was false). Only an aim_id from "
            "aim works, and only while the structure has not changed since. In see, say what you saw at the cross "
            "in each of the three planes. The result is written into the structure. You get the volume, the three "
            "planes through the point with the new outline, its extent (slices, mm, pieces) and warnings: when a "
            "warning says it probably leaked, look and undo rather than patching it with excludes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "aim_id": {"type": "string"},
                "see": {
                    "type": "object",
                    "properties": {
                        "axial": {"type": "string"},
                        "coronal": {"type": "string"},
                        "sagittal": {"type": "string"},
                    },
                    "required": ["axial", "coronal", "sagittal"],
                },
                "why": {"type": "string"},
            },
            "required": ["aim_id", "see"],
        },
    },
    {
        "name": "undo",
        "description": (
            "Take back your last prompt on a structure, or with to_step go back to how it was after that step "
            "(0 = empty again). Undone prompts stay on the pictures in grey so you do not repeat them. Refused when "
            "someone else changed the structure since. When the structure has no warnings, why must say what is "
            "wrong (which plane, what is extra or missing): do not undo a good result."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "structure_id": {"type": "string"},
                "to_step": {"type": "integer", "minimum": 0},
                "why": {"type": "string"},
            },
            "required": ["structure_id"],
        },
    },
    {
        "name": "auto_contour",
        "description": (
            "Contour organs at risk with the automatic segmentation model (nnU-Net, TotalSegmentator by default) in "
            "one go, instead of prompting them one by one. Give the TG-263 names (start_run lists the ones the model "
            "covers in model_rois); a structure <name>_AI is created for each and the model's result written into it, "
            "one step each that you can undo. Names the model does not cover come back in missing: draw those with "
            "aim and prompt. Takes about a minute. Returns each structure's volume, extent and warnings: inspect the "
            "ones with warnings and fix or flag them in finish."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "rois": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 40},
                "why": {"type": "string"},
            },
            "required": ["rois"],
        },
    },
    {
        "name": "operate",
        "description": (
            "Run a structure operation on a structure, counted as a step you can undo (it does not use the prompt "
            "budget). op=body outlines the patient's body (External) from the image: use it for External/Body "
            "instead of prompting. Derived structures are built from others on a new structure: op=boolean with "
            "params {other_structure_ids: [...], mode: union|intersect|subtract} (union of Lung_L and Lung_R into an "
            "empty Lungs; subtract removes the union of the others), then op=margin with params {mode: "
            "expand|shrink, margin_mm, and optionally right_mm, left_mm, anterior_mm, posterior_mm, superior_mm, "
            "inferior_mm} (CTV to PTV, a PRV). open and close take a ball {radius_mm, and optionally the six "
            "direction lengths}; fill_holes, remove_islands and smooth tidy up. Returns the volume, the three planes "
            "and warnings."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "structure_id": {"type": "string"},
                "op": {
                    "type": "string",
                    "enum": ["body", "boolean", "margin", "open", "close", "fill_holes", "remove_islands", "smooth"],
                },
                "params": {"type": "object"},
                "why": {"type": "string"},
            },
            "required": ["structure_id", "op"],
        },
    },
    {
        "name": "inspect",
        "description": (
            "How a structure looks now: the axial, coronal and sagittal planes through its centre with its outline, "
            "plus its extent (slices, mm, pieces), volume and warnings (reaches the image edge, air inside, too wide "
            "or too long for the organ, unusual volume, overlaps; longer than the slices you expected is only a note)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"structure_id": {"type": "string"}, "fov_mm": {"type": "number"}},
            "required": ["structure_id"],
        },
    },
    {
        "name": "run_status",
        "description": "Status of the current run (running, paused by a person, stopped, done) and its budgets.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "finish",
        "description": (
            "End the run with a hand-over: which structures look reliable, which a person should check (with a "
            "reason) and what you did not do. status=failed if you could not do the job."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["done", "failed"]},
                "reliable": {"type": "array", "items": {"type": "string"}},
                "check": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"name": {"type": "string"}, "reason": {"type": "string"}},
                    },
                },
                "todo": {"type": "array", "items": {"type": "string"}},
                "note": {"type": "string"},
            },
        },
    },
]


class Api:
    def __init__(self, base: str, key: str) -> None:
        self.base = base.rstrip("/") + "/api/v1"
        self.key = key
        self.run: dict[str, Any] | None = None
        """開著的執行：`{run_id, token, case_id, study_id, budgets}`；開著時所有請求用這次執行的金鑰。"""

    def call(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: Any = None,
        session_id: str | None = None,
        own_key: bool = False,
    ) -> tuple[int, Any]:
        if not path.startswith("/"):
            path = "/" + path
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None}, doseq=True)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, method=method.upper())
        token = self.run["token"] if self.run is not None and not own_key else self.key
        req.add_header("Authorization", f"Bearer {token}")
        req.add_header("Accept-Language", os.environ.get("RTGAIA_LANG", "en"))
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if session_id:
            req.add_header("X-RTGaia-Session", session_id)
        try:
            with urllib.request.urlopen(req, timeout=float(os.environ.get("RTGAIA_TIMEOUT", "120"))) as r:
                return r.status, _decode(r.headers.get("content-type", ""), r.read())
        except urllib.error.HTTPError as e:
            return e.code, _decode(e.headers.get("content-type", ""), e.read())


def _decode(content_type: str, raw: bytes) -> Any:
    if "json" in content_type:
        try:
            return json.loads(raw.decode("utf-8"))
        except ValueError:
            pass
    if content_type.startswith("text/"):
        return raw.decode("utf-8", "replace")
    return {"binary": True, "content_type": content_type, "bytes": len(raw)}


RUN_TOOLS = (
    "overview",
    "view",
    "create_structure",
    "aim",
    "prompt",
    "undo",
    "operate",
    "auto_contour",
    "inspect",
    "finish",
)


def _run_path(api: Api, tail: str = "") -> str:
    return f"/agent/runs/{urllib.parse.quote(api.run['run_id'])}{tail}"  # type: ignore[index]


def _ended(api: Api) -> tuple[bool, Any]:
    """這次執行的金鑰被拒（人按了停止、太久沒消息）→ 用自己的金鑰查原因、收掉。"""
    run_id = api.run["run_id"]  # type: ignore[index]
    status, out = api.call("GET", f"/agent/runs/{urllib.parse.quote(run_id)}", own_key=True)
    api.run = None
    run = out.get("run", {}) if isinstance(out, dict) else {}
    return False, {
        "run_ended": True,
        "status": run.get("status"),
        "reason": run.get("error") or "the run was ended in RT-Gaia (for example a person pressed Stop)",
        "hint": "Do not carry on with this run. Tell the person what you did; start a new run only if asked.",
    }


def _paused(out: Any) -> tuple[bool, Any]:
    return False, {
        "paused": True,
        "message": (out or {}).get("message") if isinstance(out, dict) else None,
        "hint": "A person paused this run in the Agent panel. Wait, then call run_status; continue when it is running.",
    }


def _with_image(out: dict[str, Any]) -> dict[str, Any]:
    """伺服器回的圖（base64 PNG）→ MCP 的圖片內容；其餘照樣當文字。"""
    image = out.pop("image", None)
    out.pop("media_type", None)
    return {"_image": image, **out} if image else out


def run_tool(api: Api, name: str, args: dict[str, Any]) -> tuple[bool, Any]:
    if name in RUN_TOOLS and api.run is None:
        return False, {"error": "no run: call start_run first"}
    if name == "list_cases":
        status, out = api.call("GET", "/cases/worklist")
        if status < 400 and isinstance(out, list):
            word = str(args.get("filter") or "").lower()
            rows = [
                {
                    "case_id": c.get("case_id"),
                    "study_id": c.get("study_id"),
                    "patient_id": c.get("patient_id"),
                    "study_date": c.get("study_date"),
                    "description": c.get("study_description") or c.get("description"),
                    "status": c.get("status"),
                }
                for c in out
            ]
            out = [r for r in rows if not word or word in json.dumps(r, ensure_ascii=False).lower()]
    elif name == "start_run":
        if api.run is not None:
            return False, {"error": f"run {api.run['run_id']} is still open: finish it first"}
        status, out = api.call(
            "POST",
            "/agent/runs",
            body={k: args.get(k) for k in ("case_id", "summary", "model") if args.get(k) is not None},
        )
        if status < 400 and isinstance(out, dict):
            run = out["run"]
            api.run = {
                "run_id": run["run_id"],
                "token": out["token"],
                "case_id": run["case_id"],
                "study_id": run["study_id"],
            }
            out = {
                "run_id": run["run_id"],
                "case_id": run["case_id"],
                "study_id": run["study_id"],
                "budgets": out.get("budgets"),
                "standard_rois": out.get("standard_rois"),
                "model_rois": out.get("model_rois"),
                "next": (
                    "overview, create_structure, view, aim, prompt, undo if needed, inspect, finish. standard_rois "
                    "lists the organs at risk usually needed for this site: include them in your plan; draw each "
                    "lung separately; External is drawn with operate op=body; organs at risk listed in model_rois "
                    "are contoured in one go with auto_contour; derived structures (Lungs, PTV, PRV) are built on a "
                    "new structure with operate op=boolean and op=margin from the drawn ones."
                ),
            }
    elif name == "run_status":
        if api.run is None:
            return True, {"run": None}
        status, out = api.call("GET", _run_path(api))
        if status == 401 or (isinstance(out, dict) and out.get("code") == "AGENT_TOKEN_INVALID"):
            return _ended(api)
        if status < 400 and isinstance(out, dict):
            r = out["run"]
            out = {k: r.get(k) for k in ("run_id", "status", "error", "created_at")}
    elif name in ("overview", "view", "inspect"):
        keys = ("every", "plane", "slice", "structure_id", "x", "y", "fov_mm", "window")
        query = {k: args.get(k) for k in keys if args.get(k) is not None}
        status, out = api.call("GET", _run_path(api, f"/{name}"), query=query)
        if status < 400 and isinstance(out, dict):
            return True, _with_image(out)
    elif name == "create_structure":
        body = {"name": str(args.get("name") or "")}
        if args.get("color"):
            body["color_rgb"] = args["color"]
        status, out = api.call("POST", f"/studies/{urllib.parse.quote(api.run['study_id'])}/structures", body=body)  # type: ignore[index]
        if status < 400 and isinstance(out, dict):
            out = {"structure_id": out.get("structure_id"), "name": out.get("name") or body["name"]}
    elif name == "auto_contour":
        # 先建 <name>_AI（跟 create_structure 一樣、帶 agent 標記），再請伺服器跑模型寫進去
        made = []
        for roi in [str(x) for x in args.get("rois") or [] if str(x).strip()][:40]:
            st, created = api.call(
                "POST",
                f"/studies/{urllib.parse.quote(api.run['study_id'])}/structures",  # type: ignore[index]
                body={"name": f"{roi}_AI"},
            )
            if st >= 400 or not isinstance(created, dict):
                return False, created
            made.append({"structure_id": created.get("structure_id"), "name": roi})
        status, out = api.call(
            "POST", _run_path(api, "/auto_contour"), body={"structures": made, "why": args.get("why")}
        )
    elif name in ("aim", "prompt", "undo", "operate"):
        path = "/op" if name == "operate" else f"/{name}"
        status, out = api.call("POST", _run_path(api, path), body={k: v for k, v in args.items() if v is not None})
        if status < 400 and isinstance(out, dict):
            return True, _with_image(out)
    elif name == "finish":
        report = {k: args.get(k) for k in ("reliable", "check", "todo") if args.get(k) is not None}
        body = {"status": args.get("status") or "done", "report": report, "note": args.get("note") or ""}
        status, out = api.call("POST", _run_path(api, "/finish"), body=body)
        if status < 400:
            api.run = None
            out = {"status": (out.get("run") or {}).get("status") if isinstance(out, dict) else None}
    elif name == "whoami":
        status, out = api.call("GET", "/auth/me")
    elif name == "list_routes":
        query = {"path": args["filter"]} if args.get("filter") else {}
        if args.get("detail"):
            query["detail"] = "true"
        status, out = api.call("GET", "/agent/routes", query=query)
        if status < 400 and isinstance(out, dict):
            routes = out.get("routes", [])
            word = str(args.get("filter") or "").lower()
            routes = [r for r in routes if word in r["path"].lower() and (r["allowed"] or not args.get("allowed_only"))]
            out = {"routes": routes, "via": out.get("via")}
    elif name == "call_api":
        status, out = api.call(
            str(args.get("method", "GET")),
            str(args.get("path", "")),
            query=args.get("query"),
            body=args.get("body"),
            session_id=args.get("session_id"),
        )
    elif name == "list_structures":
        status, out = api.call("GET", f"/studies/{urllib.parse.quote(str(args['study_id']))}/structures")
        if status < 400 and isinstance(out, list):
            out = [
                {
                    "id": s.get("structure_id"),
                    "name": s.get("name"),
                    "volume_cc": s.get("volume_cc"),
                    "status": s.get("status"),
                    "agent": s.get("agent"),
                }
                for s in out
            ]
    elif name == "structure_checks":
        status, out = api.call(
            "GET",
            f"/studies/{urllib.parse.quote(str(args['study_id']))}/structure-checks",
            query={"ids": ",".join(args.get("structure_ids") or [])},
        )
    else:
        return False, {"error": f"unknown tool {name}"}
    code = out.get("code") or (out.get("detail") or {}).get("code") if isinstance(out, dict) else None
    if api.run is not None and (status == 401 or code in ("AGENT_TOKEN_INVALID", "RUN_ENDED")):
        return _ended(api)
    if status == 409 and isinstance(out, dict) and out.get("code") == "AGENT_RUN_PAUSED":
        return _paused(out)
    return status < 400, {"status": status, "result": out}


def respond(msg_id: Any, result: Any = None, error: dict[str, Any] | None = None) -> None:
    out: dict[str, Any] = {"jsonrpc": "2.0", "id": msg_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def handle(api: Api, msg: dict[str, Any]) -> None:
    method = msg.get("method")
    msg_id = msg.get("id")
    if msg_id is None:
        return  # 通知（notifications/initialized 等）不回
    if method == "initialize":
        requested = (msg.get("params") or {}).get("protocolVersion") or PROTOCOL
        respond(
            msg_id,
            {
                "protocolVersion": requested,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "rt-gaia", "version": "0.1.0"},
                "instructions": (
                    "RT-Gaia is research software for radiotherapy images, not a medical device. "
                    "Start with whoami and list_routes. Structures you create are marked as drawn by an agent "
                    "and must be reviewed by a person. To contour a case: list_cases, start_run, overview to find "
                    "slices, create_structure, view a slice (any plane, zoom in), then for every prompt: aim with "
                    "positions read off the 0–1000 ruler (a point, a box, a lasso or a scribble), check the three "
                    "planes it returns, and only then prompt with its aim_id. Contour the organs at risk the "
                    "automatic model covers (start_run's model_rois) with auto_contour, and check its results. "
                    "Draw External with operate op=body; "
                    "build derived structures (Lungs = Lung_L + Lung_R, PTV = CTV + margin) on a new structure with "
                    "operate op=boolean, then op=margin. "
                    "Read the result's warnings; undo a prompt that went wrong instead of piling corrections on it, "
                    "but do not undo a result without warnings unless you can say what is wrong. inspect and "
                    "structure_checks before finish with a hand-over. If a tool says "
                    "the run is paused, wait and call run_status; if it says the run ended, stop."
                ),
            },
        )
    elif method == "ping":
        respond(msg_id, {})
    elif method == "tools/list":
        respond(msg_id, {"tools": TOOLS})
    elif method == "tools/call":
        params = msg.get("params") or {}
        try:
            ok, out = run_tool(api, str(params.get("name")), dict(params.get("arguments") or {}))
        except Exception as exc:  # noqa: BLE001 - 回給 agent 看，不讓服務掛掉
            ok, out = False, {"error": f"{type(exc).__name__}: {exc}"}
        image = out.pop("_image", None) if isinstance(out, dict) else None
        text = json.dumps(out, ensure_ascii=False)
        if len(text) > MAX_TEXT:
            text = text[:MAX_TEXT] + f"… (truncated, {len(text)} characters)"
        content: list[dict[str, Any]] = [{"type": "text", "text": text}]
        if image:
            content.insert(0, {"type": "image", "data": image, "mimeType": "image/png"})
        respond(msg_id, {"content": content, "isError": not ok})
    else:
        respond(msg_id, error={"code": -32601, "message": f"method not found: {method}"})


def main() -> int:
    base = os.environ.get("RTGAIA_URL", "").strip()
    key = os.environ.get("RTGAIA_AGENT_KEY", "").strip()
    if not base or not key:
        sys.stderr.write(
            "RTGAIA_URL and RTGAIA_AGENT_KEY are required (create a key in RT-Gaia: account menu → Agent keys)\n"
        )
        return 2
    api = Api(base, key)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            respond(None, error={"code": -32700, "message": "parse error"})
            continue
        handle(api, msg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
