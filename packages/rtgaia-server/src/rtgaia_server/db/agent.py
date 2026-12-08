"""Agent 的金鑰與執行紀錄（migration 0028）。介面同 `rtgaia_core.agent.store.MemoryAgentStore`。"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import fields
from typing import Any

from rtgaia_core.agent.store import AgentRun, AgentStep, AgentToken, now

_TOKEN = [f.name for f in fields(AgentToken)]
_RUN = [f.name for f in fields(AgentRun)]


class DbAgentStore:
    def __init__(self, engine: Any) -> None:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

    # ── 金鑰 ────────────────────────────────────────────────
    async def put_token(self, tok: AgentToken) -> AgentToken:
        from .models import AgentTokenRow

        async with self.sessions() as s:
            async with s.begin():
                row = await s.get(AgentTokenRow, tok.token_id)
                values = {k: getattr(tok, k) for k in _TOKEN}
                if row is None:
                    s.add(AgentTokenRow(**values))
                else:
                    for k, v in values.items():
                        setattr(row, k, v)
        return tok

    async def token_by_hash(self, digest: str) -> AgentToken | None:
        from sqlalchemy import select

        from .models import AgentTokenRow

        async with self.sessions() as s:
            row = (
                await s.execute(select(AgentTokenRow).where(AgentTokenRow.token_hash == digest))
            ).scalar_one_or_none()
            return _token(row) if row is not None else None

    async def get_token(self, token_id: str) -> AgentToken | None:
        from .models import AgentTokenRow

        async with self.sessions() as s:
            row = await s.get(AgentTokenRow, token_id)
            return _token(row) if row is not None else None

    async def tokens(self, owner_user_id: str | None = None) -> list[AgentToken]:
        from sqlalchemy import select

        from .models import AgentTokenRow

        q = select(AgentTokenRow)
        if owner_user_id is not None:
            q = q.where(AgentTokenRow.owner_user_id == owner_user_id)
        async with self.sessions() as s:
            rows = (await s.execute(q.order_by(AgentTokenRow.created_at.desc()))).scalars().all()
            return [_token(r) for r in rows]

    async def revoke(self, token_id: str, at: str) -> None:
        from sqlalchemy import update

        from .models import AgentTokenRow

        async with self.sessions() as s:
            async with s.begin():
                await s.execute(
                    update(AgentTokenRow)
                    .where(AgentTokenRow.token_id == token_id, AgentTokenRow.revoked_at.is_(None))
                    .values(revoked_at=at)
                )

    async def touch(self, token_id: str, at: str) -> None:
        from sqlalchemy import update

        from .models import AgentTokenRow

        async with self.sessions() as s:
            async with s.begin():
                await s.execute(update(AgentTokenRow).where(AgentTokenRow.token_id == token_id).values(last_used_at=at))

    # ── 執行 ────────────────────────────────────────────────
    async def put_run(self, run: AgentRun) -> AgentRun:
        from .models import AgentRunRow

        values = {k: getattr(run, k) for k in _RUN}
        values["updated_at"] = now()
        async with self.sessions() as s:
            async with s.begin():
                row = await s.get(AgentRunRow, run.run_id, with_for_update=True)
                if row is None:
                    s.add(AgentRunRow(**values))
                else:
                    values.pop("calls")  # 呼叫次數只由 add_calls 加（瀏覽器送回來的那份可能是舊的）
                    for k, v in values.items():
                        setattr(row, k, v)
                    values["calls"] = row.calls
        return AgentRun(**values)

    async def change_run(self, run_id: str, fn: Callable[[AgentRun], None]) -> AgentRun:
        """鎖住那一列、讀最新的一份、`fn` 就地改、寫回（同時來的兩個更新不會互相蓋掉；`fn` 丟例外就不寫）。"""
        from .models import AgentRunRow

        async with self.sessions() as s:
            async with s.begin():
                row = await s.get(AgentRunRow, run_id, with_for_update=True)
                if row is None:
                    raise KeyError(f"沒有這次執行：{run_id}")
                # 深拷貝：`_run` 的 stats／plan 跟資料列是同一個物件，就地改了 SQLAlchemy 看不出有變、不會寫
                run = copy.deepcopy(_run(row))
                fn(run)
                run.updated_at = now()
                for k in _RUN:
                    if k != "calls":  # 呼叫次數只由 add_calls 加
                        setattr(row, k, getattr(run, k))
                return run

    async def get_run(self, run_id: str) -> AgentRun:
        from .models import AgentRunRow

        async with self.sessions() as s:
            row = await s.get(AgentRunRow, run_id)
            if row is None:
                raise KeyError(f"沒有這次執行：{run_id}")
            return _run(row)

    async def runs(self, *, case_id: str | None = None, owner: str | None = None, limit: int = 50) -> list[AgentRun]:
        from sqlalchemy import select

        from .models import AgentRunRow

        q = select(AgentRunRow)
        if case_id is not None:
            q = q.where(AgentRunRow.case_id == case_id)
        if owner is not None:
            q = q.where(AgentRunRow.owner == owner)
        async with self.sessions() as s:
            rows = (await s.execute(q.order_by(AgentRunRow.created_at.desc()).limit(limit))).scalars().all()
            return [_run(r) for r in rows]

    async def add_calls(self, run_id: str, n: int = 1) -> int:
        from sqlalchemy import update

        from .models import AgentRunRow

        async with self.sessions() as s:
            async with s.begin():
                r = await s.execute(
                    update(AgentRunRow)
                    .where(AgentRunRow.run_id == run_id)
                    .values(calls=AgentRunRow.calls + n)
                    .returning(AgentRunRow.calls)
                )
                return int(r.scalar_one())

    async def add_step(self, step: AgentStep) -> AgentStep:
        from sqlalchemy import func, select

        from .models import AgentRunRow, AgentStepRow

        async with self.sessions() as s:
            async with s.begin():
                # 同一次執行的步驟依序編號：鎖住執行那一列
                await s.get(AgentRunRow, step.run_id, with_for_update=True)
                last = (
                    await s.execute(select(func.max(AgentStepRow.seq)).where(AgentStepRow.run_id == step.run_id))
                ).scalar()
                seq = int(last or 0) + 1
                s.add(
                    AgentStepRow(
                        run_id=step.run_id,
                        seq=seq,
                        at=step.at,
                        kind=step.kind,
                        payload=step.payload,
                        image=step.image,
                        image_type=step.image_type,
                    )
                )
        return AgentStep(**{**step.__dict__, "seq": seq})

    async def steps(self, run_id: str, *, after: int = 0) -> list[AgentStep]:
        from sqlalchemy import select
        from sqlalchemy.orm import defer

        from .models import AgentStepRow

        q = (
            select(AgentStepRow)
            .options(defer(AgentStepRow.image))
            .where(AgentStepRow.run_id == run_id, AgentStepRow.seq > after)
            .order_by(AgentStepRow.seq)
        )
        async with self.sessions() as s:
            rows = (await s.execute(q)).scalars().all()
            # 圖不載入；`has_image` 看類型欄
            return [
                AgentStep(
                    run_id=r.run_id,
                    seq=r.seq,
                    at=r.at,
                    kind=r.kind,
                    payload=r.payload,
                    image=b"" if r.image_type else None,
                    image_type=r.image_type,
                )
                for r in rows
            ]

    async def step(self, run_id: str, seq: int) -> AgentStep:
        from .models import AgentStepRow

        async with self.sessions() as s:
            r = await s.get(AgentStepRow, (run_id, seq))
            if r is None:
                raise KeyError(f"沒有這一步：{run_id}#{seq}")
            return AgentStep(
                run_id=r.run_id,
                seq=r.seq,
                at=r.at,
                kind=r.kind,
                payload=r.payload,
                image=r.image,
                image_type=r.image_type,
            )


def _token(row: Any) -> AgentToken:
    return AgentToken(**{k: getattr(row, k) for k in _TOKEN})


def _run(row: Any) -> AgentRun:
    return AgentRun(**{k: getattr(row, k) for k in _RUN})
