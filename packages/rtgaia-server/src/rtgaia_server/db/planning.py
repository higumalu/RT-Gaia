"""逆向計畫的病例資料（`planning_item`，migration 0026）。介面同 `rtgaia_core.planning_store.MemoryPlanning`。"""

from __future__ import annotations

from dataclasses import fields
from typing import Any

from rtgaia_core.planning_store import PlanningChanged, PlanningItem, now

_FIELDS = [f.name for f in fields(PlanningItem)]


class DbPlanning:
    def __init__(self, engine: Any) -> None:
        from sqlalchemy.ext.asyncio import async_sessionmaker

        self.sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def list(self, case_id: str, kind: str | None = None) -> list[PlanningItem]:
        from sqlalchemy import select

        from .models import PlanningItemRow

        q = select(PlanningItemRow).where(PlanningItemRow.case_id == case_id)
        if kind is not None:
            q = q.where(PlanningItemRow.kind == kind)
        async with self.sessions() as s:
            rows = (await s.execute(q.order_by(PlanningItemRow.created_at))).scalars().all()
            return [_item(r) for r in rows]

    async def get(self, item_id: str) -> PlanningItem:
        from .models import PlanningItemRow

        async with self.sessions() as s:
            row = await s.get(PlanningItemRow, item_id)
            if row is None:
                raise KeyError(f"沒有 {item_id}")
            return _item(row)

    async def put(self, item: PlanningItem) -> PlanningItem:
        from .models import PlanningItemRow

        async with self.sessions() as s:
            async with s.begin():
                row = await s.get(PlanningItemRow, item.item_id, with_for_update=True)
                values = {k: getattr(item, k) for k in _FIELDS}
                values["version"] = item.version + 1
                values["updated_at"] = now()
                if row is None:
                    s.add(PlanningItemRow(**values))
                else:
                    if row.version != item.version:
                        raise PlanningChanged(item.item_id)
                    for k, v in values.items():
                        setattr(row, k, v)
        return PlanningItem(**values)

    async def delete(self, item_id: str) -> None:
        from sqlalchemy import delete

        from .models import PlanningItemRow

        async with self.sessions() as s:
            async with s.begin():
                await s.execute(delete(PlanningItemRow).where(PlanningItemRow.item_id == item_id))


def _item(row: Any) -> PlanningItem:
    return PlanningItem(**{k: getattr(row, k) for k in _FIELDS})
