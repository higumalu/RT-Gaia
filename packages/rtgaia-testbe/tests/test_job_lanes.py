"""worker 分兩條線：長工作（劑量計算、逆向計畫、擬合）一條，其他一條。Memory 與 Postgres 兩種佇列跑同一組情境。

以前只有一條線，逆向計畫跑幾十分鐘的時候，「存入資料庫」排在後面的匯出也要等它跑完。
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from rtgaia_core import jobs
from rtgaia_core.jobs import new_job, worker_loops
from test_job_leases import _App, _db_schema, _queues, _short_lease, _with_queue  # noqa: F401 — 夾具跟著用


def test_lane_kinds() -> None:
    assert jobs.lane_accepts("long", "planning") and not jobs.lane_accepts("short", "planning")
    assert jobs.lane_accepts("short", "export") and not jobs.lane_accepts("long", "export")
    assert jobs.lane_accepts("short", "plugin:nnunet") and jobs.lane_accepts(None, "planning")


@pytest.mark.parametrize("kind", _queues())
def test_short_job_finishes_while_a_long_job_runs(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    release = asyncio.Event()
    started = asyncio.Event()

    async def long_job(app: Any, job: Any) -> None:
        started.set()
        await release.wait()

    async def short_job(app: Any, job: Any) -> None:
        return None

    monkeypatch.setitem(jobs.HANDLERS, "planning", long_job)
    monkeypatch.setitem(jobs.HANDLERS, "export", short_job)

    async def body(queue: Any) -> None:
        app = _App(queue)
        long = await queue.enqueue(new_job("case_lanes", "planning", {}, requested_by="u"))
        await asyncio.sleep(0.01)
        short = await queue.enqueue(new_job("case_lanes", "export", {}, requested_by="u"))
        task = asyncio.create_task(worker_loops(app, poll_seconds=0.02))
        try:
            await asyncio.wait_for(started.wait(), 5)
            for _ in range(250):
                if (await queue.get(short.job_id)).status == "done":
                    break
                await asyncio.sleep(0.02)
            assert (await queue.get(short.job_id)).status == "done", "短工作不用等長工作"
            assert (await queue.get(long.job_id)).status == "running"
            assert app.worker_health["long"]["busy_job"] == long.job_id
            release.set()
            for _ in range(250):
                if (await queue.get(long.job_id)).status == "done":
                    break
                await asyncio.sleep(0.02)
            assert (await queue.get(long.job_id)).status == "done"
        finally:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

    asyncio.run(_with_queue(kind, body))


def test_one_lane_crashing_ends_the_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    """任何一條線意外結束 → 整個 worker 結束（獨立 worker 行程以非零碼退出、被重啟），不會剩半個 worker。"""
    calls = {"n": 0}

    async def boom(app: Any, *, poll_seconds: float = 0.3, lane: str | None = None) -> None:
        calls["n"] += 1
        if lane == "long":
            raise RuntimeError("迴圈壞了")
        await asyncio.sleep(10)

    monkeypatch.setattr(jobs, "worker_loop", boom)

    async def scenario() -> None:
        with pytest.raises(RuntimeError, match="迴圈壞了"):
            await asyncio.wait_for(worker_loops(object()), 5)

    asyncio.run(scenario())
    assert calls["n"] == 2
