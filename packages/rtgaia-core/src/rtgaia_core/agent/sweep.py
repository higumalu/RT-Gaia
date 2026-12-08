"""執行的定期收拾：太久沒消息的執行（副駕駛的分頁關了或斷線、外部 agent 不再呼叫）記成停止、金鑰作廢。

多久算太久：管理頁的預算 `stale_minutes`。伺服器啟動時開 `sweep_ticks`，每 `SWEEP_SECONDS` 秒查一次；讀執行紀錄時
也查（`routes_agent.settle_stale`）—— 結果不看「那段時間有沒有人剛好打開來看」。

舊版的伺服器端執行（無頭 Chrome，已移除）若還記著「執行中」，記成失敗。
"""

from __future__ import annotations

import asyncio
from typing import Any

SWEEP_SECONDS = 30.0


async def settle_stale_runs(app: Any) -> list[str]:
    """回這次停掉的執行 id。"""
    from ..api.routes_agent import settle_stale
    from .store import AgentRun, now

    store = await app.agent_store_async()
    done: list[str] = []
    for run in await store.runs(limit=500):
        if run.status not in ("running", "paused"):
            continue
        if run.runner == "server":

            def interrupted(r: AgentRun) -> None:
                if r.status in ("running", "paused"):
                    r.status, r.error, r.ended_at = "failed", "後端重啟，伺服器端執行中斷", now()

            run = await store.change_run(run.run_id, interrupted)
            if run.token_id:
                await store.revoke(run.token_id, now())
            done.append(run.run_id)
        elif (await settle_stale(app, run)).status == "stopped":
            done.append(run.run_id)
    return done


async def sweep_ticks(app: Any) -> None:
    while True:
        try:
            await settle_stale_runs(app)
        except Exception:  # noqa: BLE001 - 收拾不到下次再試
            pass
        await asyncio.sleep(SWEEP_SECONDS)
