"""Agent：設定、委派金鑰、執行紀錄、模型轉送、結構檢查。

管理員（`/settings/agent`）：
* `GET  /settings/agent` → 設定（金鑰遮掉）＋功能群說明。`PUT` 整份存。
* `POST /settings/agent/test {profile}` → 打一次模型，回 `{ok, text, ms}`。

使用者（`/agent/*`；agent 的金鑰只能開執行與用工作台，見 `agent.policy`）：
* `GET  /agent/config` → 這個人能用的設定檔（不含位址與金鑰）、權限、預算。
* `GET  /agent/tokens`（`?all=1` 管理員看全部）、`POST /agent/tokens {label, role_cap, read_only, days}`
  → 明文只回這一次、`DELETE /agent/tokens/{token_id}` 撤銷。
* `POST /agent/runs {profile_id, kind, case_id, study_id, summary, label}` → `{run, token}`
  （這次執行的金鑰；副駕駛與對話）。
  外部 agent 用自己的金鑰打同一條 → Agent 專用通道的執行（`routes_agent_bench`）。
* `GET  /agent/runs?case_id=&mine=` 、`GET /agent/runs/{id}`（含步驟、不含圖）、
  `PATCH /agent/runs/{id}`（狀態、計畫、交代；結束就撤銷這次的金鑰）。
* `POST /agent/runs/{id}/steps {kind, payload, image?}`、`GET /agent/runs/{id}/steps?after=`、
  `GET /agent/runs/{id}/steps/{seq}/image`。
* `POST /agent/runs/{id}/chat {messages, max_tokens?}` → 轉給設定檔的模型；超過預算 429。
* `POST /agent/runs/{id}/revert` → 復原這次執行做的事（刪掉它建的結構、它改過的結構退回改之前那一版）。
* `GET  /agent/activity?case_id=` → 這個病例經 agent 的寫入（稽核；外部 agent 經 MCP 做的也在）。

結構檢查：`GET /studies/{study_id}/structure-checks?ids=a,b&expected=id:min:max,…` → 體積、常見範圍、重疊。
"""

from __future__ import annotations

import base64
import binascii
import time
from datetime import UTC, datetime
from typing import Any

import numpy as np
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from ..agent import aim as aiming
from ..agent import automodel, llm, sites, workbench
from ..agent import checks as agent_checks
from ..agent import config as agent_config
from ..agent.policy import DANGER_GROUPS, GROUP_LABELS, GROUPS
from ..agent.store import (
    ENDED,
    RUN_STATUSES,
    AgentRun,
    AgentStep,
    AgentToken,
    later,
    new_run_id,
    new_token,
    new_token_id,
    now,
    token_hash,
)
from ..auth import ROLE_RANK, ROLES
from ..i18n import localized_route_class, translate
from .deps import API, AppState, actor, is_admin, push_case, session_for_study, state

router = APIRouter(route_class=localized_route_class())

IMAGE_MAX_BYTES = 4 * 1024 * 1024
PAYLOAD_MAX_CHARS = 512 * 1024
SUMMARY_MAX_CHARS = 20000
#: 伺服器自己管的 stats 欄位（瀏覽器送來的不收）
SERVER_STATS = ("paused_at", "paused_s", "reverted", "nni")


def _principal(request: Request) -> Any:
    p = getattr(request.state, "principal", None)
    if p is None:
        raise HTTPException(status_code=401, detail={"code": "AUTH_REQUIRED", "message": "請先登入"})
    return p


def _role(request: Request) -> str:
    """請求者的角色（沒開帳號模式 → admin，跟 plugin 的路由一樣）。"""
    p = getattr(request.state, "principal", None)
    return str(p.role) if p is not None else "admin"


def _groups_meta() -> dict[str, Any]:
    return {
        "groups": [{"id": g, "label": GROUP_LABELS[g]} for g in GROUPS],
        "danger_groups": [{"id": g, "label": GROUP_LABELS[g]} for g in DANGER_GROUPS],
        "budget_limits": agent_config.BUDGET_LIMITS,
    }


# ── 管理員：設定 ────────────────────────────────────────────────────────


@router.get(API + "/settings/agent")
async def get_agent_settings(app: AppState = Depends(state)) -> dict[str, Any]:
    config = await app.agent_config(refresh=True)
    meta = await (await app.settings_store_async()).meta(agent_config.SETTING_KEY)
    return {"config": agent_config.masked(config), "meta": meta, **_groups_meta()}


@router.put(API + "/settings/agent")
async def put_agent_settings(request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    body = await request.json()
    current = await app.agent_config(refresh=True)
    try:
        value = agent_config.validate(body or {}, current)
    except agent_config.ConfigError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "BAD_AGENT_SETTINGS", "message": str(exc), "problems": exc.problems},
        ) from exc
    await (await app.settings_store_async()).put(agent_config.SETTING_KEY, value, updated_by=actor(request))
    config = await app.agent_config(refresh=True)
    return {"config": agent_config.masked(config), **_groups_meta()}


@router.post(API + "/settings/agent/test")
async def test_agent_profile(request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """用設定頁上（還沒存）的設定檔打一次模型；金鑰是遮罩就用存著的那一把。"""
    body = await request.json()
    current = await app.agent_config(refresh=True)
    try:
        profile = agent_config.validate({"profiles": [body.get("profile") or {}]}, current)["profiles"][0]
    except agent_config.ConfigError as exc:
        raise HTTPException(status_code=422, detail={"code": "BAD_AGENT_SETTINGS", "message": str(exc)}) from exc
    messages = [{"role": "user", "content": "Reply with the single word OK."}]
    try:
        reply = await llm.chat({**profile, "timeout_s": min(int(profile["timeout_s"]), 120)}, messages, max_tokens=2048)
    except llm.ModelError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "text": reply["text"][:200], "ms": reply["ms"], "reasoning_chars": len(reply["reasoning"])}


# ── 使用者：設定 ────────────────────────────────────────────────────────


def _usable(profile: dict[str, Any], principal: Any) -> bool:
    return bool(profile.get("enabled", True)) and principal.at_least(profile.get("min_role") or "contourer")


@router.get(API + "/agent/config")
async def agent_config_for_user(request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    principal = _principal(request)
    config = await app.agent_config()
    return {
        "enabled": config["enabled"],
        "profiles": [agent_config.public_profile(p) for p in config["profiles"] if _usable(p, principal)],
        "permissions": config["permissions"],
        "danger": config["danger"],
        "budgets": config["budgets"],
        **_groups_meta(),
    }


# ── 委派金鑰 ───────────────────────────────────────────────────────────


@router.get(API + "/agent/tokens")
async def list_tokens(request: Request, all: bool = Query(False), app: AppState = Depends(state)) -> dict[str, Any]:  # noqa: A002
    principal = _principal(request)
    store = await app.agent_store_async()
    owner = None if (all and is_admin(request)) else principal.user_id
    return {"items": [t.to_wire() for t in await store.tokens(owner) if all or t.kind == "personal"]}


@router.post(API + "/agent/tokens", status_code=201)
async def create_token(request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    principal = _principal(request)
    body = await request.json()
    label = str(body.get("label") or "").strip()[:64]
    if not label:
        raise HTTPException(
            status_code=422, detail={"code": "BAD_LABEL", "message": "要給金鑰一個名稱（哪個 agent 用）"}
        )
    role_cap = str(body.get("role_cap") or principal.role)
    if role_cap not in ROLES or ROLE_RANK[role_cap] > ROLE_RANK.get(principal.role, -1):
        raise HTTPException(status_code=422, detail={"code": "BAD_ROLE_CAP", "message": "角色上限不能高過自己"})
    try:
        days = max(1, min(365, int(body.get("days") or 30)))
    except (TypeError, ValueError):
        days = 30
    plain = new_token()
    tok = AgentToken(
        token_id=new_token_id(),
        token_hash=token_hash(plain),
        owner_user_id=principal.user_id,
        owner_username=principal.username,
        label=label,
        kind="personal",
        role_cap=role_cap,
        read_only=bool(body.get("read_only", False)),
        created_at=now(),
        expires_at=later(days=days),
    )
    await (await app.agent_store_async()).put_token(tok)
    return {"token": plain, "item": tok.to_wire()}


@router.delete(API + "/agent/tokens/{token_id}", status_code=204)
async def revoke_token(token_id: str, request: Request, app: AppState = Depends(state)) -> Response:
    principal = _principal(request)
    store = await app.agent_store_async()
    tok = await store.get_token(token_id)
    if tok is None or (tok.owner_user_id != principal.user_id and not is_admin(request)):
        raise HTTPException(status_code=404, detail={"code": "NO_TOKEN", "message": "沒有這把金鑰"})
    await store.revoke(token_id, now())
    app.forget_agent_token(tok.token_hash)
    return Response(status_code=204)


# ── 執行 ──────────────────────────────────────────────────────────────


async def _run_of(app: AppState, run_id: str, request: Request, *, own: bool) -> AgentRun:
    try:
        run = await (await app.agent_store_async()).get_run(run_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_RUN", "message": "沒有這次執行"}) from exc
    if own and run.owner != actor(request):
        raise HTTPException(status_code=403, detail={"code": "NOT_YOUR_RUN", "message": "這次執行是別人的"})
    return run


@router.post(API + "/agent/runs", status_code=201)
async def create_run(request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    principal = _principal(request)
    body = await request.json()
    config = await app.agent_config()
    if not config["enabled"]:
        raise HTTPException(status_code=403, detail={"code": "AGENT_DISABLED", "message": "管理員關閉了 Agent"})
    if getattr(principal, "agent", None) is not None:
        return await _create_channel_run(app, principal, body, config)
    profile = agent_config.profile_by_id(config, str(body.get("profile_id") or ""))
    if profile is None or not _usable(profile, principal):
        raise HTTPException(
            status_code=422, detail={"code": "BAD_PROFILE", "message": "沒有這個 Agent，或你的角色不能用"}
        )
    mode = str(body.get("mode") or "copilot")
    runner = str(body.get("runner") or "browser")
    kind = str(body.get("kind") or "contour")
    if mode != "copilot" or runner != "browser":
        # 介面裡只有副駕駛與對話；自動駕駛走 Agent 專用通道（外部 agent 用自己的金鑰開執行）
        raise HTTPException(
            status_code=422,
            detail={"code": "USE_CHANNEL", "message": "自動駕駛改由外部 Agent 經 MCP 做（用 Agent 金鑰開執行）"},
        )
    if kind not in ("contour", "chat"):
        raise HTTPException(status_code=422, detail={"code": "BAD_RUN", "message": "mode／runner／kind 不合法"})
    summary = str(body.get("summary") or "")
    if len(summary) > SUMMARY_MAX_CHARS:
        raise HTTPException(status_code=422, detail={"code": "SUMMARY_TOO_LONG", "max": SUMMARY_MAX_CHARS})
    run_id = new_run_id()
    plain = new_token()
    tok = AgentToken(
        token_id=new_token_id(),
        token_hash=token_hash(plain),
        owner_user_id=principal.user_id,
        owner_username=principal.username,
        label=profile["name"],
        kind="run",
        role_cap=principal.role,
        read_only=False,
        run_id=run_id,
        profile_id=profile["id"],
        created_at=now(),
        expires_at=later(hours=max(1, config["budgets"]["max_minutes"] / 60 + 1)),
    )
    store = await app.agent_store_async()
    await store.put_token(tok)
    run = await store.put_run(
        AgentRun(
            run_id=run_id,
            owner=principal.username,
            case_id=body.get("case_id"),
            study_id=body.get("study_id"),
            profile_id=profile["id"],
            profile_name=profile["name"],
            model=profile["model"],
            mode=mode,
            runner=runner,
            kind=kind,
            summary=summary,
            label=str(body.get("label") or "")[:200],
            status="running",
            created_at=now(),
            token_id=tok.token_id,
        )
    )
    return {
        "run": run.to_wire(),
        "token": plain,
        "budgets": config["budgets"],
        # 依概述看出的部位與它的標準 OAR（概述太簡短時，計畫至少要有這些）
        "standard_rois": sites.standard_rois(summary),
        # 自動圈選模型涵蓋的 OAR（TG-263 名稱；模型沒啟用 → 空的，全部照舊用 nnInteractive 畫）
        "model_rois": sorted(await automodel.available(app, user=principal.username, role=str(principal.role))),
    }


async def _create_channel_run(
    app: AppState, principal: Any, body: dict[str, Any], config: dict[str, Any]
) -> dict[str, Any]:
    """外部 agent 用使用者建的金鑰開一次執行（Agent 專用通道）→ 回這次執行專用的金鑰。"""
    grant = principal.agent
    if grant.kind == "run":
        raise HTTPException(
            status_code=403, detail={"code": "RUN_TOKEN", "message": "要用你建的 Agent 金鑰開執行，不是某次執行的金鑰"}
        )
    if grant.read_only:
        raise HTTPException(status_code=403, detail={"code": "AGENT_READ_ONLY", "message": "唯讀的金鑰不能開執行"})
    case_id = str(body.get("case_id") or "")
    try:
        case = await app.case_async(case_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_CASE", "message": "沒有這個病例"}) from exc
    summary = str(body.get("summary") or "")
    if len(summary) > SUMMARY_MAX_CHARS:
        raise HTTPException(status_code=422, detail={"code": "SUMMARY_TOO_LONG", "max": SUMMARY_MAX_CHARS})
    run_id = new_run_id()
    plain = new_token()
    tok = AgentToken(
        token_id=new_token_id(),
        token_hash=token_hash(plain),
        owner_user_id=principal.user_id,
        owner_username=principal.username,
        label=grant.label,
        kind="run",
        role_cap=principal.role,
        read_only=False,
        run_id=run_id,
        profile_id=None,
        created_at=now(),
        expires_at=later(hours=max(1, config["budgets"]["max_minutes"] / 60 + 1)),
    )
    store = await app.agent_store_async()
    await store.put_token(tok)
    run = await store.put_run(
        AgentRun(
            run_id=run_id,
            owner=principal.username,
            case_id=case_id,
            study_id=case.dataset.study_id,
            profile_id="",
            profile_name=grant.label,
            model=str(body.get("model") or grant.label)[:120],
            mode="autopilot",
            runner="mcp",
            kind="contour",
            summary=summary,
            label=str(body.get("label") or "")[:200],
            status="running",
            created_at=now(),
            token_id=tok.token_id,
        )
    )
    return {
        "run": run.to_wire(),
        "token": plain,
        "budgets": config["budgets"],
        # 依概述看出的部位與它的標準 OAR（概述太簡短時，計畫至少要有這些）
        "standard_rois": sites.standard_rois(summary),
        # 自動圈選模型涵蓋的 OAR（TG-263 名稱；模型沒啟用 → 空的，全部照舊用 nnInteractive 畫）
        "model_rois": sorted(await automodel.available(app, user=principal.username, role=str(principal.role))),
    }


@router.get(API + "/agent/runs")
async def list_runs(
    request: Request,
    case_id: str | None = Query(None),
    mine: bool = Query(False),
    limit: int = Query(50, ge=1, le=500),
    app: AppState = Depends(state),
) -> dict[str, Any]:
    _principal(request)
    runs = await (await app.agent_store_async()).runs(
        case_id=case_id, owner=actor(request) if mine else None, limit=limit
    )
    return {"items": [(await settle_stale(app, r)).to_wire() for r in runs]}


@router.get(API + "/agent/runs/{run_id}")
async def get_run(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    run = await settle_stale(app, await _run_of(app, run_id, request, own=False))
    steps = await (await app.agent_store_async()).steps(run_id)
    return {"run": run.to_wire(), "steps": [s.to_wire() for s in steps]}


@router.patch(API + "/agent/runs/{run_id}")
async def update_run(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    await _run_of(app, run_id, request, own=True)
    body = await request.json()
    status = body.get("status")
    if status is not None and status not in RUN_STATUSES:
        raise HTTPException(status_code=422, detail={"code": "BAD_STATUS", "statuses": list(RUN_STATUSES)})
    for key in ("plan", "stats", "report"):
        if key in body and len(str(body[key])) > PAYLOAD_MAX_CHARS:
            raise HTTPException(status_code=422, detail={"code": "TOO_LARGE", "field": key})

    def change(run: AgentRun) -> None:
        # 在鎖住的最新一份上改：瀏覽器同時送來的進度同步（較早讀到「執行中」）不會把「待審閱」蓋回去
        settled = run.status in ENDED + ("review",)
        before = run.status
        if status is not None and status != run.status:
            if run.status in ENDED:
                raise HTTPException(status_code=409, detail={"code": "RUN_ENDED", "message": "這次執行已經結束"})
            if run.status == "review" and status not in ENDED:
                raise HTTPException(
                    status_code=409, detail={"code": "RUN_IN_REVIEW", "message": "這次執行已經交給人審閱"}
                )
            run.status = status
        if settled and status is None:
            # 結束後只收審閱的決定（併進 stats）；晚到的進度同步不改清單與交代
            if isinstance(body.get("stats"), dict):
                keep = ("phase",) + SERVER_STATS
                run.stats = {**(run.stats or {}), **{k: v for k, v in body["stats"].items() if k not in keep}}
            return
        for key in ("plan", "report"):
            if key in body:
                setattr(run, key, body[key])
        if isinstance(body.get("stats"), dict):
            run.stats = {**(run.stats or {}), **{k: v for k, v in body["stats"].items() if k not in SERVER_STATS}}
        _count_pause(run, before)
        if "error" in body:
            run.error = None if body["error"] is None else str(body["error"])[:2000]
        if run.status in ENDED + ("review",) and run.ended_at is None:
            run.ended_at = now()

    store = await app.agent_store_async()
    try:
        run = await store.change_run(run_id, change)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_RUN", "message": "沒有這次執行"}) from exc
    if run.status in ENDED + ("review",) and run.token_id:
        # 執行結束（或交給人審閱）：這次的金鑰作廢；通道執行的工作台收掉
        tok = await store.get_token(run.token_id)
        await store.revoke(run.token_id, now())
        if tok is not None:
            app.forget_agent_token(tok.token_hash)
    if run.status in ENDED + ("review",):
        await workbench.close(app, run_id)
    return {"run": run.to_wire()}


def _decode_image(raw: Any) -> tuple[bytes, str]:
    text = str(raw)
    image_type = "image/png"
    if text.startswith("data:"):
        head, _, text = text.partition(",")
        image_type = head[5:].split(";")[0] or image_type
    if image_type not in ("image/png", "image/jpeg", "image/webp"):
        raise HTTPException(status_code=422, detail={"code": "BAD_IMAGE", "message": "圖要是 PNG、JPEG 或 WebP"})
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=422, detail={"code": "BAD_IMAGE", "message": "圖要是 base64"}) from exc
    if len(data) > IMAGE_MAX_BYTES:
        raise HTTPException(status_code=413, detail={"code": "IMAGE_TOO_LARGE", "max_bytes": IMAGE_MAX_BYTES})
    return data, image_type


@router.post(API + "/agent/runs/{run_id}/steps", status_code=201)
async def add_step(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    await _run_of(app, run_id, request, own=True)
    body = await request.json()
    kind = str(body.get("kind") or "")[:16]
    if not kind:
        raise HTTPException(status_code=422, detail={"code": "BAD_STEP", "message": "要有 kind"})
    payload = body.get("payload") or {}
    if not isinstance(payload, dict) or len(str(payload)) > PAYLOAD_MAX_CHARS:
        raise HTTPException(status_code=422, detail={"code": "BAD_STEP", "message": "payload 要是不超過 512 KB 的物件"})
    image, image_type = (None, None)
    if body.get("image"):
        image, image_type = _decode_image(body["image"])
    step = await (await app.agent_store_async()).add_step(
        AgentStep(run_id=run_id, seq=0, at=now(), kind=kind, payload=payload, image=image, image_type=image_type)
    )
    return step.to_wire()


@router.get(API + "/agent/runs/{run_id}/steps")
async def list_steps(
    run_id: str, request: Request, after: int = Query(0, ge=0), app: AppState = Depends(state)
) -> dict[str, Any]:
    run = await settle_stale(app, await _run_of(app, run_id, request, own=False))
    steps = await (await app.agent_store_async()).steps(run_id, after=after)
    return {"run": run.to_wire(), "items": [s.to_wire() for s in steps]}


@router.get(API + "/agent/runs/{run_id}/steps/{seq}/image")
async def step_image(run_id: str, seq: int, request: Request, app: AppState = Depends(state)) -> Response:
    await _run_of(app, run_id, request, own=False)
    try:
        step = await (await app.agent_store_async()).step(run_id, seq)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STEP", "message": str(exc)}) from exc
    if not step.image:
        raise HTTPException(status_code=404, detail={"code": "NO_IMAGE", "message": "這一步沒有圖"})
    return Response(
        content=step.image,
        media_type=step.image_type or "image/png",
        headers={"cache-control": "private, max-age=86400"},
    )


def _minutes_since(iso: str) -> float:
    try:
        return (datetime.now(UTC) - datetime.fromisoformat(iso)).total_seconds() / 60.0
    except ValueError:
        return 0.0


def _count_pause(run: AgentRun, before: str) -> None:
    """暫停（人接手）的時間記下來，不算進時間預算。"""
    stats = run.stats if isinstance(run.stats, dict) else {}
    if run.status == "paused" and before != "paused":
        stats["paused_at"] = now()
    elif before == "paused" and run.status != "paused" and stats.get("paused_at"):
        stats["paused_s"] = round(float(stats.get("paused_s") or 0) + _minutes_since(stats.pop("paused_at")) * 60, 1)
    run.stats = stats


def active_minutes(run: AgentRun) -> float:
    """這次執行 agent 自己在動的時間（分鐘）：從開始算、扣掉暫停的時間。"""
    stats = run.stats or {}
    paused = float(stats.get("paused_s") or 0) / 60.0
    if stats.get("paused_at"):
        paused += _minutes_since(str(stats["paused_at"]))
    return max(0.0, _minutes_since(run.created_at) - paused)


async def settle_stale(app: AppState, run: AgentRun) -> AgentRun:
    """執行太久沒消息（副駕駛的分頁關了、當掉、斷線；外部 agent 不再呼叫）→ 記成停止、金鑰作廢。

    多久算太久：管理頁的預算 `stale_minutes`。伺服器每 `SWEEP_SECONDS` 秒主動檢查一次（`agent.sweep.sweep_ticks`），
    讀紀錄時也檢查 —— 結果不看「那段時間有沒有人剛好打開來看」：分頁晚回來也接不下去。
    """
    if run.runner not in ("browser", "mcp") or run.status not in ("running", "paused"):
        return run
    stale_minutes = (await app.agent_config())["budgets"]["stale_minutes"]
    if _minutes_since(run.updated_at or run.created_at) < stale_minutes:
        return run

    def stale(r: AgentRun) -> None:
        if r.status in ("running", "paused"):
            r.status, r.ended_at = "stopped", now()
            r.error = "外部 Agent 沒有再回報" if r.runner == "mcp" else "分頁關了或斷線，Agent 沒有再回報"

    store = await app.agent_store_async()
    run = await store.change_run(run.run_id, stale)
    if run.token_id:
        tok = await store.get_token(run.token_id)
        await store.revoke(run.token_id, now())
        if tok is not None:
            app.forget_agent_token(tok.token_hash)
    await workbench.close(app, run.run_id)
    return run


@router.post(API + "/agent/runs/{run_id}/chat")
async def chat(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """轉給這次執行的模型；呼叫次數與時間算進預算，超過 429（執行端停下來交還給人）。"""
    run = await _run_of(app, run_id, request, own=True)
    if run.status not in ("running", "paused"):
        raise HTTPException(status_code=409, detail={"code": "RUN_NOT_RUNNING", "message": "這次執行已經停了"})
    body = await request.json()
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise HTTPException(status_code=422, detail={"code": "BAD_MESSAGES", "message": "messages 要是非空的陣列"})
    config = await app.agent_config()
    budgets = config["budgets"]
    profile = agent_config.profile_by_id(config, run.profile_id)
    if profile is None or not profile.get("enabled", True):
        raise HTTPException(
            status_code=409, detail={"code": "BAD_PROFILE", "message": "這個 Agent 已經被管理員停用或移除"}
        )
    if run.calls >= budgets["max_calls"] or active_minutes(run) > budgets["max_minutes"]:
        raise HTTPException(
            status_code=429,
            detail={
                "code": "AGENT_BUDGET",
                "message": "超過這次執行的預算（模型呼叫次數或時間）",
                "calls": run.calls,
                "max_calls": budgets["max_calls"],
                "max_minutes": budgets["max_minutes"],
            },
        )
    try:
        max_tokens = min(int(body.get("max_tokens") or budgets["max_tokens"]), budgets["max_tokens"])
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=422, detail={"code": "BAD_MAX_TOKENS", "message": "max_tokens 要是整數"}
        ) from exc
    store = await app.agent_store_async()
    calls = await store.add_calls(run_id)
    t0 = time.monotonic()
    try:
        reply = await llm.chat(profile, messages, max_tokens=max_tokens)
    except llm.ModelError as exc:
        raise HTTPException(
            status_code=502, detail={"code": "MODEL_ERROR", "message": str(exc), "status": exc.status}
        ) from exc
    reply["calls"] = calls
    reply["runaway"] = len(reply["reasoning"]) > budgets["max_reasoning_chars"]
    reply["wall_ms"] = round((time.monotonic() - t0) * 1000)
    return reply


# ── 復原、活動 ─────────────────────────────────────────────────────────


@router.post(API + "/agent/runs/{run_id}/revert")
async def revert_run(run_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """復原這次執行做的事：它建的結構刪掉（進暫存區，救得回）、它改過的結構退回它動手之前那一版（新的一版，歷史不刪）。

    碰不得的不動、列在 `skipped`：已簽核的、agent 之後人又改過的（人的修改不替他丟掉）。執行中的要先停。
    """
    from .routes_structures import _require_editable, agent_version_tag, delete_structure_keys

    run = await settle_stale(app, await _run_of(app, run_id, request, own=False))
    if run.status in ("running", "paused"):
        raise HTTPException(status_code=409, detail={"code": "RUN_ACTIVE", "message": "先停下這次執行再復原"})
    if not run.study_id:
        raise HTTPException(status_code=422, detail={"code": "NO_STUDY", "message": "這次執行沒有對應的影像"})
    session = session_for_study(app, request, run.study_id)
    tag = agent_version_tag(run.run_id)
    user = actor(request)
    deleted: list[str] = []
    reverted: list[str] = []
    skipped: list[dict[str, str]] = []

    def editable(st: Any) -> bool:
        try:
            _require_editable(session, st, request)
        except HTTPException:
            return False
        return True

    created = {
        sid
        for (sid, _), st in session.structures.items()
        if st.agent and st.agent.get("run_id") == run.run_id and not st.agent.get("agent_edited")
    }
    for sid in sorted(created):
        states = [st for (k, _), st in session.structures.items() if k == sid]
        if any(st.status == "approved" for st in states):
            skipped.append({"structure_id": sid, "name": states[0].name, "reason": "approved"})
        elif not editable(states[0]):
            skipped.append({"structure_id": sid, "name": states[0].name, "reason": "not_editable"})
        elif any((st.agent or {}).get("human_edited") for st in states):
            skipped.append({"structure_id": sid, "name": states[0].name, "reason": "human_edited"})
        else:
            await delete_structure_keys(app, session, sid, user=user, note=f"復原 Agent 執行 {run.run_id}")
            deleted.append(states[0].name)
    for (sid, _), st in list(session.structures.items()):
        if sid in created:
            continue
        mine = [i for i, v in enumerate(st.versions) if v.note.startswith(tag)]
        if not mine:
            continue
        if st.status == "approved":
            skipped.append({"structure_id": sid, "name": st.name, "reason": "approved"})
            continue
        if not editable(st):
            skipped.append({"structure_id": sid, "name": st.name, "reason": "not_editable"})
            continue
        if any(not v.note.startswith(tag) for v in st.versions[mine[0] :]):
            skipped.append({"structure_id": sid, "name": st.name, "reason": "human_edited"})
            continue
        if mine[0] == 0:
            skipped.append({"structure_id": sid, "name": st.name, "reason": "no_earlier_version"})
            continue
        before = st.versions[mine[0] - 1]
        st.revert_to(before.version_id, user=user, note=f"復原 Agent 執行 {run.run_id}")
        if (st.agent or {}).get("agent_edited") and st.agent.get("run_id") == run.run_id:
            st.agent = None  # 內容回到人畫的那一版；agent 改過的痕跡留在版本鏈
        session.case.touch()
        await push_case(
            app,
            session,
            "mask.updated",
            {"structureId": sid, "frameIndex": st.frame_index, "contentHash": st.content_hash},
        )
        reverted.append(st.name)
    deleted += await _revert_planning(app, session, run, skipped)
    record = {"at": now(), "by": user, "deleted": deleted, "reverted": reverted, "skipped": skipped}

    def note(r: AgentRun) -> None:
        r.stats = {**(r.stats or {}), "reverted": record}

    run = await (await app.agent_store_async()).change_run(run.run_id, note)
    return {"run": run.to_wire(), **record}


async def _revert_planning(app: AppState, session: Any, run: AgentRun, skipped: list[dict[str, str]]) -> list[str]:
    """這次執行的計畫物件：它建的條件組刪掉（人改過的留著）、還在跑的最佳化與劑量計算取消、它載入的劑量丟掉。
    回刪掉的名字。"""
    from ..jobs import TERMINAL

    def ours(marker: Any) -> bool:
        return isinstance(marker, dict) and marker.get("run_id") == run.run_id

    gone: list[str] = []
    store = await app.planning_store_async()
    for item in await store.list(session.case.case_id):
        marker = item.body.get("agent")
        if not ours(marker):
            continue
        if marker.get("human_edited"):
            skipped.append({"structure_id": "", "name": item.name, "reason": "human_edited"})
            continue
        await store.delete(item.item_id)
        gone.append(item.name)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")

    def cancel(fresh: Any) -> bool:
        if fresh.status in TERMINAL:
            return False
        fresh.status, fresh.phase, fresh.error, fresh.finished_at = "failed", "failed", "cancelled", stamp
        return True

    for job in await (await app.job_queue_async()).list(session.case.case_id, limit=200):
        mine = ours((job.request.get("summary") or {}).get("agent"))
        if job.kind in ("planning", "dosecalc") and job.status not in TERMINAL and mine:
            await app.mutate_job(job.job_id, cancel)
            gone.append(job.job_id)
    def loaded(s: Any) -> bool:
        derived = s.params.get("derived") or {}
        return ours(derived.get("agent")) or ours((derived.get("dosecalc") or {}).get("agent"))

    doses = [s for s in session.case.derived_doses(run.owner) if loaded(s)]
    if doses:
        ids = [s.series_id for s in doses]
        ids += [str(s.params.get("air_ref")) for s in doses if s.params.get("air_ref")]  # 空氣裡的劑量跟著走
        dropped = session.case.drop_derived_doses(run.owner, ids)
        for s in app.store.sessions_of(session.case.case_id):
            if s.user == run.owner:
                for sid in dropped:
                    await app.publish(s.session_id, "layer.remove", {"layerId": f"dose:{sid}"})
        gone += [str((s.params.get("derived") or {}).get("text") or s.series_id) for s in doses]
    return gone


@router.get(API + "/agent/activity")
async def agent_activity(
    request: Request, case_id: str = Query(...), limit: int = Query(200, ge=1, le=1000), app: AppState = Depends(state)
) -> dict[str, Any]:
    """這個病例經 agent 的寫入（稽核裡 `via` 是 agent 的）：介面裡的執行與外部 agent（MCP 金鑰）都在。"""
    _principal(request)
    if app.db_url:
        events = await (await app.audit_store_async()).list(case_id=case_id, limit=1000)
    else:
        events = [e for e in reversed(app.audit_tail) if e.get("case_id") == case_id]
    items = [e for e in events if str((e.get("detail") or {}).get("via") or "").startswith("agent:")]
    return {"items": items[:limit]}


# ── 結構檢查 ───────────────────────────────────────────────────────────


def _expected(raw: str | None) -> dict[str, tuple[float, float]]:
    out: dict[str, tuple[float, float]] = {}
    for item in filter(None, (raw or "").split(",")):
        try:
            sid, lo, hi = item.rsplit(":", 2)
            out[sid] = (float(lo), float(hi))
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail={"code": "BAD_EXPECTED", "message": "expected 的格式是 id:最小:最大，逗號分隔"}
            ) from exc
    return out


@router.get(API + "/studies/{study_id}/structure-checks")
async def structure_checks(
    study_id: str,
    request: Request,
    ids: str = Query(..., description="逗號分隔的 structure_id"),
    expected: str | None = Query(None, description="id:最小cc:最大cc，逗號分隔（目標用概述裡的大小換算）"),
    app: AppState = Depends(state),
) -> dict[str, Any]:
    """體積在不在常見範圍、跟**同一套結構集**裡的其他結構重疊多少（只看靜態結構）。"""
    session = session_for_study(app, request, study_id)
    case = session.case
    user = actor(request)
    visible = [
        st
        for st in case.structures.values()
        if st.frame_index is None and not case.is_transient_of_other(st.structure_set_id, user)
    ]
    by_id = {st.structure_id: st for st in visible}
    wanted = [s for s in ids.split(",") if s]
    missing = [s for s in wanted if s not in by_id]
    if missing:
        raise HTTPException(
            status_code=404, detail={"code": "NO_STRUCTURE", "message": translate("沒有這些結構"), "ids": missing}
        )
    exp = _expected(expected)
    items: list[dict[str, Any]] = []
    for sid in wanted:
        st = by_id[sid]
        grid = session.grid_for_frame(st.frame_of_reference_uid)
        sx, sy, sz = (float(v) for v in grid.spacing)
        neighbours = [o for o in visible if o.structure_set_id == st.structure_set_id]
        items.extend(
            agent_checks.check_structures(
                [st], neighbours, voxel_cc=sx * sy * sz / 1000.0, expected=exp, spacing=(sx, sy, sz)
            )
        )
    return {"items": items}


def _triple(raw: str | None, what: str) -> tuple[float, float, float] | None:
    if raw is None:
        return None
    try:
        a, b, c = (float(v) for v in raw.split(","))
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail={"code": "BAD_POINT", "message": f"{what} 的格式是 x,y,z（病人座標 mm）"}
        ) from exc
    return a, b, c


def _slice_range(raw: str | None) -> tuple[int, int] | None:
    if not raw:
        return None
    try:
        a, b = (int(v) for v in raw.split(","))
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail={"code": "BAD_EXPECT", "message": "expect 的格式是 從,到（軸向切片號碼）"}
        ) from exc
    return a, b


def _aim_target(app: AppState, request: Request, study_id: str, structure_id: str) -> tuple[Any, Any, Any, Any]:
    session = session_for_study(app, request, study_id)
    try:
        st = session.structure(structure_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail={"code": "NO_STRUCTURE", "message": str(exc)}) from exc
    series = workbench._primary_image(session, st.frame_of_reference_uid)
    return session, st, series, workbench._volume(session, series)


def _data_url(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode()


@router.get(API + "/studies/{study_id}/agent-aim")
async def agent_aim(
    study_id: str,
    request: Request,
    structure_id: str = Query(...),
    world: str = Query(..., description="落點（病人座標 x,y,z mm）"),
    world2: str | None = Query(None, description="框的另一個角（同一片上）"),
    shape: str | None = Query(None, description="lasso｜scribble（給 path）"),
    path: str | None = Query(None, description="套索、塗抹的路徑：x,y,z;x,y,z;…（同一片軸向切片上）"),
    positive: bool = Query(True),
    fov_mm: float | None = Query(None, ge=20, le=600),
    app: AppState = Depends(state),
) -> dict[str, Any]:
    """副駕駛先瞄準：落點（點、框、套索、塗抹）→ 三個方向通過它的圖、HU、在不在身體裡、落在哪些結構裡、
    `blocks`／`warnings`。不寫入。"""
    session, st, series, vol = _aim_target(app, request, study_id, structure_id)
    grid = series.grid
    try:
        if shape in ("lasso", "scribble"):
            raw = [p for p in (path or "").split(";") if p.strip()]
            if len(raw) > 200:
                raise aiming.BenchError("BAD_PROMPT", "path 最多 200 個點")
            pts = [aiming.from_world(grid, _triple(p, "path") or (0.0, 0.0, 0.0)) for p in raw]
            kind = shape
        elif shape not in (None, "point", "box"):
            raise aiming.BenchError("BAD_PROMPT", "shape 要是 point、box、lasso 或 scribble")
        else:
            pts = [aiming.from_world(grid, _triple(world, "world") or (0.0, 0.0, 0.0))]
            if (w2 := _triple(world2, "world2")) is not None:
                pts.append(aiming.from_world(grid, w2))
            kind = "box" if len(pts) == 2 else "point"
        # 副駕駛只在軸向格上下提示
        prompt = aiming.shape_of(grid, kind, pts, positive=positive, axis=2 if kind != "point" else None)
    except aiming.BenchError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message}) from exc
    others = aiming.structures_on(session, grid.frame_of_reference_uid)
    facts = aiming.check_prompt(vol, grid, st, others, prompt)
    image, meta = aiming.triptych(
        vol,
        grid,
        prompt.center,
        window=tuple(series.default_window),  # type: ignore[arg-type]
        structures=others,
        target_id=structure_id,
        shots=[aiming.shot_of(0, prompt)],
        fov_mm=fov_mm or aiming.FOV_MM,
    )
    center = [round(float(v), 2) for v in np.asarray(grid.index_to_world(list(prompt.center))).reshape(-1)[:3]]
    return {"image": _data_url(image), "center": center, **facts, **meta}


@router.get(API + "/studies/{study_id}/agent-inspect")
async def agent_inspect(
    study_id: str,
    request: Request,
    structure_id: str = Query(...),
    world: str | None = Query(None, description="三面圖通過的點（沒給 → 結構的中心）"),
    expect: str | None = Query(None, description="預期的軸向切片範圍 從,到"),
    fov_mm: float | None = Query(None, ge=20, le=600),
    app: AppState = Depends(state),
) -> dict[str, Any]:
    """副駕駛看結果：結構的 3D 摘要（範圍、幾塊、碰到邊、空氣、超出預期、體積、重疊）與警告＋三個方向的圖。"""
    session, st, series, vol = _aim_target(app, request, study_id, structure_id)
    grid = series.grid
    others = aiming.structures_on(session, grid.frame_of_reference_uid)
    neighbours = [o for o in others if o.structure_set_id == st.structure_set_id]
    info = aiming.summary(vol, grid, st, neighbours, expect_slices=_slice_range(expect))
    try:
        at = aiming.from_world(grid, w) if (w := _triple(world, "world")) is not None else None
    except aiming.BenchError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message}) from exc
    at = at or aiming.center_of(st)
    if at is None:
        return info
    image, meta = aiming.triptych(
        vol,
        grid,
        at,
        window=tuple(series.default_window),  # type: ignore[arg-type]
        structures=others,
        target_id=structure_id,
        fov_mm=fov_mm or aiming.FOV_MM,
    )
    return {"image": _data_url(image), **info, **meta}


def _wanted(body: dict[str, Any]) -> list[tuple[str, str]]:
    """body `{structures: [{structure_id, name}]}` → [(structure_id, name)]（最多 40 個）。"""
    raw = body.get("structures")
    if not isinstance(raw, list) or not raw or len(raw) > 40:
        raise HTTPException(
            status_code=422,
            detail={"code": "BAD_STRUCTURES", "message": "structures 要是 1–40 個 {structure_id, name}"},
        )
    out = []
    for x in raw:
        if not isinstance(x, dict) or not x.get("structure_id") or not x.get("name"):
            raise HTTPException(
                status_code=422, detail={"code": "BAD_STRUCTURES", "message": "每一個都要有 structure_id 與 name"}
            )
        out.append((str(x["structure_id"]), str(x["name"])))
    return out


@router.post(API + "/studies/{study_id}/agent-auto-contour")
async def agent_auto_contour(study_id: str, request: Request, app: AppState = Depends(state)) -> dict[str, Any]:
    """副駕駛用自動圈選模型畫 OAR：給已經建好的結構（`<name>_AI`）與它的 ROI 名稱 → 模型跑一次 → 寫進去
    （一個新版本，跟後處理一樣）。模型沒涵蓋的名稱放在 `missing`，結構不動。"""
    from rtgaia_geom import Provenance

    from ..state import MODULE_VERSION
    from .routes_structures import _note_human_edit, _require_editable

    body = await request.json()
    pairs = _wanted(body)
    session = session_for_study(app, request, study_id)
    user, role = actor(request), _role(request)
    sts = {}
    for sid, _name in pairs:
        try:
            st = session.structure(sid)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail={"code": "NO_STRUCTURE", "structure_id": sid}) from exc
        _require_editable(session, st, request)
        sts[sid] = st
    avail = await automodel.available(app, user=user, role=role)
    matched = {sid: tg for sid, name in pairs if (tg := automodel.match(name, avail))}
    missing = [name for sid, name in pairs if sid not in matched]
    if not matched:
        return {"items": [], "missing": missing}
    try:
        masks, meta = await automodel.segment(
            app, session, user=user, role=role, wanted={tg: avail[tg] for tg in set(matched.values())}
        )
    except automodel.AutoModelError as exc:
        raise HTTPException(status_code=503, detail={"code": exc.code, "message": translate(str(exc))}) from exc
    items = []
    for sid, tg in matched.items():
        st = sts[sid]
        grid = session.grid_for_frame(st.frame_of_reference_uid)
        st.replace_dense(
            masks[tg].astype(np.uint8),
            Provenance(
                source="model", module_version=f"{MODULE_VERSION}+{automodel.PLUGIN_ID}", parent_hash=st.content_hash
            ),
            kind="post-process",
            user=user,
            note=f"model {tg}",
        )
        _note_human_edit(st, request)
        await push_case(
            app,
            session,
            "mask.updated",
            {"structureId": sid, "frameIndex": st.frame_index, "contentHash": st.content_hash},
        )
        items.append({"structure_id": sid, "model_roi": tg, "volume_cc": round(float(st.volume_cc(grid)), 2)})
    return {"items": items, "missing": missing, **meta}


def _route_detail(r: Any) -> dict[str, Any]:
    """路由的參數（路徑、查詢）、有沒有 JSON body（有型別就附 schema）、完整說明。外部 Agent 照這個組請求。"""
    from pydantic import BaseModel

    dep = getattr(r, "dependant", None)
    params: list[dict[str, Any]] = []
    body: Any = None
    for where, fields in (("path", dep.path_params if dep else []), ("query", dep.query_params if dep else [])):
        for f in fields:
            fi = f.field_info
            ann = fi.annotation
            kind = ann.__name__ if isinstance(ann, type) else str(ann).replace("typing.", "")
            row = {"name": f.alias, "in": where, "type": kind, "required": fi.is_required()}
            if not fi.is_required() and fi.default is not None:
                row["default"] = fi.default
            params.append(row)
    for f in dep.body_params if dep else []:
        ann = f.field_info.annotation
        body = ann.model_json_schema() if isinstance(ann, type) and issubclass(ann, BaseModel) else "JSON object"
    doc = (r.endpoint.__doc__ or "").strip() if getattr(r, "endpoint", None) else ""
    return {"params": params, "body": body, "doc": doc[:2000]}


@router.get(API + "/agent/routes")
async def agent_routes(
    request: Request, detail: bool = False, path: str | None = None, app: AppState = Depends(state)
) -> dict[str, Any]:
    """這個 agent（或這個人，沒經 agent 時）能打哪些 API：方法、路徑、功能群、說明、能不能用。
    MCP 的工具清單從這裡來。`path`：只列路徑含這段字的；`detail=true`：加上參數、body、完整說明。"""
    from ..agent.grant import flat_routes
    from ..agent.policy import NEVER, decide, group_of

    principal = _principal(request)
    grant = getattr(principal, "agent", None)
    config = await app.agent_config()
    out = []
    for r in flat_routes(request.app.routes):
        if not r.path.startswith("/api/v1/") or r.path.startswith("/api/v1/_test"):
            continue
        if path and path.lower() not in r.path.lower():
            continue
        for m in sorted(r.methods - {"HEAD", "OPTIONS"}):
            group = group_of(m, r.path)
            if group is None or group == NEVER:
                continue
            ok, _, code = decide(
                m,
                r.path,
                permissions=config["permissions"],
                danger=config["danger"],
                read_only=bool(grant.read_only) if grant else False,
            )
            doc = (r.endpoint.__doc__ or "").strip().split("\n")[0][:200] if getattr(r, "endpoint", None) else ""
            row = {"method": m, "path": r.path, "group": group, "allowed": ok, "reason": code, "summary": doc}
            out.append({**row, **_route_detail(r)} if detail else row)
    return {"routes": out, "via": principal.via}
