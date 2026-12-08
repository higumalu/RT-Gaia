"""委派金鑰 → 「經 agent 的本人」：角色取本人與金鑰上限較低的那個，帶上 `via` 與 `AgentGrant`。

兩種帶法：
* `Authorization: Bearer rta_…` —— 外部 agent（MCP、腳本）只拿金鑰。
* `X-RTGaia-Agent: rta_…` ＋ 本人的登入 —— 介面裡的 agent（副駕駛在使用者的分頁裡跑）：金鑰必須是**同一個人**的，
  這段期間分頁發出的請求都算 agent 做的（稽核、結構的 agent 標記、權限都照 agent）。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from ..auth import ROLE_RANK, Principal


@dataclass(frozen=True)
class AgentGrant:
    token_id: str
    label: str
    kind: str
    run_id: str | None
    profile_id: str | None
    read_only: bool


def capped_role(role: str, cap: str) -> str:
    return role if ROLE_RANK.get(role, -1) <= ROLE_RANK.get(cap, -1) else cap


def as_agent(principal: Principal, tok: Any) -> Principal:
    grant = AgentGrant(
        token_id=tok.token_id,
        label=tok.label,
        kind=tok.kind,
        run_id=tok.run_id,
        profile_id=tok.profile_id,
        read_only=bool(tok.read_only),
    )
    return replace(principal, role=capped_role(principal.role, tok.role_cap), via=f"agent:{tok.label}", agent=grant)


def flat_routes(routes: Any) -> list[Any]:
    """新版 FastAPI 把 `include_router` 包成 `_IncludedRouter` —— 遞迴攤平成有 `path_regex` 的路由。"""
    out: list[Any] = []
    for r in routes:
        if getattr(r, "path_regex", None) is not None and getattr(r, "methods", None):
            out.append(r)
        sub = getattr(getattr(r, "original_router", None), "routes", None) or (
            getattr(r, "routes", None) if getattr(r, "path_regex", None) is None else None
        )
        if sub:
            out.extend(flat_routes(sub))
    return out


def route_template(routes: list[Any], method: str, path: str) -> str | None:
    for r in routes:
        if method in r.methods and r.path_regex.match(path):
            return str(r.path)
    return None
