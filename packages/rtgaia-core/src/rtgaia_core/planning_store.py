"""逆向計畫的病例資料（條件組、情境）：記憶體實作；Postgres 實作在 `rtgaia_server.db.planning.DbPlanning`。

每一筆是一個 JSON 物件（`body`）＋ 誰的、哪一種、名稱。大家都看得到、只有擁有者能改（別人的可以複製一份成自己的）。
寫入帶版本：存回時版本不同 → `PlanningChanged`（別的分頁或別人改過，重讀再改）。
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from typing import Any

KINDS = ("goalset", "scenario", "bnct")


class PlanningChanged(RuntimeError):
    """存回時版本跟資料庫裡的不同。"""


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class PlanningItem:
    item_id: str
    case_id: str
    kind: str
    owner: str
    name: str
    body: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    version: int = 0

    def to_wire(self) -> dict[str, Any]:
        return asdict(self)


def new_item(case_id: str, kind: str, owner: str, name: str, body: dict[str, Any]) -> PlanningItem:
    t = now()
    return PlanningItem(
        item_id=uuid.uuid4().hex[:16], case_id=case_id, kind=kind, owner=owner, name=name, body=body,
        created_at=t, updated_at=t, version=0,
    )  # fmt: skip


class MemoryPlanning:
    def __init__(self) -> None:
        self.rows: dict[str, PlanningItem] = {}

    async def list(self, case_id: str, kind: str | None = None) -> list[PlanningItem]:
        rows = [r for r in self.rows.values() if r.case_id == case_id and (kind is None or r.kind == kind)]
        return [replace(r, body=dict(r.body)) for r in sorted(rows, key=lambda r: r.created_at)]

    async def get(self, item_id: str) -> PlanningItem:
        r = self.rows.get(item_id)
        if r is None:
            raise KeyError(f"沒有 {item_id}")
        return replace(r, body=dict(r.body))

    async def put(self, item: PlanningItem) -> PlanningItem:
        cur = self.rows.get(item.item_id)
        if cur is not None and cur.version != item.version:
            raise PlanningChanged(item.item_id)
        saved = replace(item, body=dict(item.body), version=item.version + 1, updated_at=now())
        self.rows[item.item_id] = saved
        return replace(saved, body=dict(saved.body))

    async def delete(self, item_id: str) -> None:
        self.rows.pop(item_id, None)
