"""Agent 的金鑰與執行紀錄：記憶體實作；Postgres 實作在 `rtgaia_server.db.agent.DbAgentStore`（migration 0028）。

* **金鑰（委派 token）**：代表某個人讓 agent 用 RT-Gaia。`personal` 是使用者在帳號選單建的（給外部 agent 經 MCP 用），
  `run` 是開一次執行時宿主簽的（執行結束就撤銷）。DB 只存雜湊；明文只在建立時回一次。
* **執行**：一次「給概述 → 圈 ROI」或對話。每一步（模型看到的圖、它的回答、做了什麼、結果）是一筆 `AgentStep`，
  介面的進度、紀錄與「跟著看」都讀這裡。
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

TOKEN_PREFIX = "rta_"
RUN_STATUSES = ("running", "paused", "review", "done", "stopped", "failed")
ENDED = ("done", "stopped", "failed")


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def later(days: float = 0, hours: float = 0) -> str:
    return (datetime.now(UTC) + timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


def new_token() -> str:
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@dataclass
class AgentToken:
    token_id: str
    token_hash: str
    owner_user_id: str
    owner_username: str
    label: str
    kind: str  # personal | run
    role_cap: str = "contourer"
    read_only: bool = False
    run_id: str | None = None
    profile_id: str | None = None
    created_at: str = ""
    expires_at: str = ""
    revoked_at: str | None = None
    last_used_at: str | None = None

    def active(self, at: str | None = None) -> bool:
        return self.revoked_at is None and (at or now()) < self.expires_at

    def to_wire(self) -> dict[str, Any]:
        d = asdict(self)
        d.pop("token_hash")
        d["active"] = self.active()
        return d


@dataclass
class AgentRun:
    run_id: str
    owner: str
    case_id: str | None
    study_id: str | None
    profile_id: str
    profile_name: str
    model: str
    mode: str  # copilot | autopilot
    runner: str  # browser | server
    kind: str  # contour | chat
    summary: str = ""
    label: str = ""
    status: str = "running"
    created_at: str = ""
    updated_at: str = ""
    ended_at: str | None = None
    calls: int = 0
    token_id: str | None = None
    stats: dict[str, Any] = field(default_factory=dict)
    plan: list[dict[str, Any]] = field(default_factory=list)
    report: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AgentStep:
    run_id: str
    seq: int
    at: str
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    image: bytes | None = None
    image_type: str | None = None

    def to_wire(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "seq": self.seq,
            "at": self.at,
            "kind": self.kind,
            "payload": self.payload,
            "has_image": self.image is not None,
        }


def new_run_id() -> str:
    return "ar_" + uuid.uuid4().hex[:16]


def new_token_id() -> str:
    return "at_" + uuid.uuid4().hex[:16]


class MemoryAgentStore:
    def __init__(self) -> None:
        self.tokens_by_id: dict[str, AgentToken] = {}
        self.runs_by_id: dict[str, AgentRun] = {}
        self.steps_by_run: dict[str, list[AgentStep]] = {}

    # ── 金鑰 ────────────────────────────────────────────────
    async def put_token(self, tok: AgentToken) -> AgentToken:
        self.tokens_by_id[tok.token_id] = replace(tok)
        return tok

    async def token_by_hash(self, digest: str) -> AgentToken | None:
        return next((replace(t) for t in self.tokens_by_id.values() if t.token_hash == digest), None)

    async def get_token(self, token_id: str) -> AgentToken | None:
        t = self.tokens_by_id.get(token_id)
        return replace(t) if t else None

    async def tokens(self, owner_user_id: str | None = None) -> list[AgentToken]:
        out = [t for t in self.tokens_by_id.values() if owner_user_id is None or t.owner_user_id == owner_user_id]
        return [replace(t) for t in sorted(out, key=lambda t: t.created_at, reverse=True)]

    async def revoke(self, token_id: str, at: str) -> None:
        t = self.tokens_by_id.get(token_id)
        if t is not None and t.revoked_at is None:
            t.revoked_at = at

    async def touch(self, token_id: str, at: str) -> None:
        t = self.tokens_by_id.get(token_id)
        if t is not None:
            t.last_used_at = at

    # ── 執行 ────────────────────────────────────────────────
    async def put_run(self, run: AgentRun) -> AgentRun:
        run = replace(run, updated_at=now())
        self.runs_by_id[run.run_id] = run
        return replace(run)

    async def change_run(self, run_id: str, fn: Callable[[AgentRun], None]) -> AgentRun:
        """讀最新的一份、`fn` 就地改、寫回（中間不讓別的請求插進來；`fn` 丟例外就不寫）。"""
        r = self.runs_by_id.get(run_id)
        if r is None:
            raise KeyError(f"沒有這次執行：{run_id}")
        run = replace(r)
        fn(run)
        return await self.put_run(run)

    async def get_run(self, run_id: str) -> AgentRun:
        r = self.runs_by_id.get(run_id)
        if r is None:
            raise KeyError(f"沒有這次執行：{run_id}")
        return replace(r)

    async def runs(self, *, case_id: str | None = None, owner: str | None = None, limit: int = 50) -> list[AgentRun]:
        out = [
            r
            for r in self.runs_by_id.values()
            if (case_id is None or r.case_id == case_id) and (owner is None or r.owner == owner)
        ]
        return [replace(r) for r in sorted(out, key=lambda r: r.created_at, reverse=True)[:limit]]

    async def add_calls(self, run_id: str, n: int = 1) -> int:
        r = self.runs_by_id[run_id]
        r.calls += n
        return r.calls

    async def add_step(self, step: AgentStep) -> AgentStep:
        steps = self.steps_by_run.setdefault(step.run_id, [])
        step = replace(step, seq=len(steps) + 1)
        steps.append(step)
        return step

    async def steps(self, run_id: str, *, after: int = 0) -> list[AgentStep]:
        return [replace(s) for s in self.steps_by_run.get(run_id, []) if s.seq > after]

    async def step(self, run_id: str, seq: int) -> AgentStep:
        for s in self.steps_by_run.get(run_id, []):
            if s.seq == seq:
                return replace(s)
        raise KeyError(f"沒有這一步：{run_id}#{seq}")
