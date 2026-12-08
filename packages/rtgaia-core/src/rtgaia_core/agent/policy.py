"""Agent 能打哪些 API：每條路由歸到一個「功能群」，管理員在設定頁依群決定允許／要人確認／不允許。

* 一般群（`case`、`structures`、`plugins`…）：讀取一律可以；寫入照設定。
* 危險群（`review`、`delete`、`export`、`admin`）：預設關，管理員可以逐群打開。
* `never`：帳號、密碼、登入、plugin 回呼、agent 自己的設定與金鑰 —— 不論設定都不行。

規則照順序比對，第一條符合的算數；**非 GET 的路由沒有任何一條符合就是錯**
（`test_agent_policy.py` 列出整個 app 的路由檢查），新加的寫入路由要先想過 agent 能不能用。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

READ = ("GET", "HEAD", "OPTIONS")
ANY = ("GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE")
WRITE = ("POST", "PUT", "PATCH", "DELETE")

#: 一般功能群（介面上的順序）
GROUPS: tuple[str, ...] = ("case", "structures", "plugins", "dose", "planning", "registration", "library")
#: 危險功能群：預設關
DANGER_GROUPS: tuple[str, ...] = ("review", "delete", "export", "admin")
NEVER = "never"

GROUP_LABELS: dict[str, str] = {
    "case": "病例與檢視",
    "structures": "結構",
    "plugins": "Plugins",
    "dose": "劑量",
    "planning": "計畫",
    "registration": "配準",
    "library": "資料庫與匯入",
    "review": "簽核",
    "delete": "刪除",
    "export": "匯出與傳送",
    "admin": "系統設定",
}


@dataclass(frozen=True)
class Rule:
    methods: tuple[str, ...]
    pattern: re.Pattern[str]
    group: str


def _r(methods: tuple[str, ...], pattern: str, group: str) -> Rule:
    return Rule(methods, re.compile("^/api/v1" + pattern + "$"), group)


S = r"/studies/\{study_id\}"
RULES: tuple[Rule, ...] = (
    _r(READ, r"/auth/(me|status)", "case"),  # agent 可以問自己代表誰
    _r(READ, r"/agent/routes", "case"),  # 也可以問自己能打哪些路由
    # Agent 專用通道：用金鑰開一次執行，再用那次的金鑰看圖、下提示、交代（路由自己核對是不是這次執行的金鑰）
    _r(("POST",), r"/agent/runs", "structures"),
    _r(READ, r"/agent/runs/\{run_id\}(/(overview|view|inspect))?", "case"),
    _r(("POST",), r"/agent/runs/\{run_id\}/(aim|prompt|auto_contour)", "plugins"),
    _r(("POST",), r"/agent/runs/\{run_id\}/(undo|op)", "structures"),
    _r(("POST",), r"/agent/runs/\{run_id\}/finish", "case"),
    # ── 不論設定都不行 ─────────────────────────────────────────────
    _r(ANY, r"/auth/.*", NEVER),
    _r(ANY, r"/agent/.*", NEVER),  # agent 自己的設定、金鑰、執行紀錄：由人在介面上管
    _r(ANY, r"/settings/.*", NEVER),
    _r(WRITE, r"/plugins/register", NEVER),
    _r(WRITE, r"/plugins/\{plugin_id\}/jobs/\{job_id\}/(progress|results|done|audit|kv/.*)", NEVER),  # plugin 回呼
    _r(ANY, r"/archive.*", NEVER),  # 封存區：只有管理者在介面上
    # ── 危險：簽核 ────────────────────────────────────────────────
    _r(WRITE, S + r"/review", "review"),
    _r(WRITE, S + r"/dosecalc/\{job_id\}/report/review", "review"),
    # ── 危險：匯出、存進資料庫、送到節點 ──────────────────────────────
    _r(WRITE, S + r"/export", "export"),
    _r(WRITE, r"/dose/\{series_id\}/save", "export"),
    _r(WRITE, r"/dimse/nodes/\{node_id\}/send", "export"),
    _r(WRITE, r"/export-records/\{export_id\}/resend", "export"),
    _r(WRITE, S + r"/registrations/\{reg_id\}/export", "export"),
    _r(WRITE, S + r"/bnct/jobs/\{job_id\}/export", "export"),
    _r(WRITE, S + r"/planning/jobs/\{job_id\}/candidates/\{candidate_id\}/save", "export"),
    # ── 危險：系統設定 ────────────────────────────────────────────
    _r(WRITE, r"/(ct-calibrations|beam-data|support-devices|planning/templates|planning/kbp/models)(/.*)?", "admin"),
    _r(WRITE, r"/dosecalc/beam-models/.*", "admin"),
    _r(WRITE, r"/plugins(/\{plugin_id\}(/refresh)?)?", "admin"),
    _r(WRITE, r"/dimse/nodes(/\{node_id\})?", "admin"),
    _r(WRITE, r"/dimse/scp/.*", "admin"),
    _r(WRITE, r"/storage/.*", "admin"),
    _r(WRITE, r"/library/rescan", "admin"),
    # ── 危險：刪除（資料、結構、結構集、配準；工作取消不算） ─────────────────
    _r(("DELETE",), r"/structures/\{structure_id\}", "delete"),
    _r(("DELETE",), r"/cases/\{case_id\}/structure-sets/\{set_id\}", "delete"),
    _r(("DELETE",), r"/catalog/.*", "delete"),
    _r(WRITE, r"/trash/.*", "delete"),
    _r(("DELETE",), r"/import/batches/\{batch_id\}", "delete"),
    _r(("DELETE",), S + r"/registrations/\{reg_id\}", "delete"),
    _r(("DELETE",), S + r"/temporal-groups/\{group_id\}", "delete"),
    _r(("DELETE",), S + r"/planning/items/\{item_id\}", "delete"),
    # ── 一般 ──────────────────────────────────────────────────────
    _r(ANY, r"/sessions.*", "case"),
    _r(ANY, S + r"/(grids|reslice|render3d.*)", "case"),
    _r(ANY, r"/measurements.*", "case"),
    _r(ANY, S + r"/temporal-groups.*", "case"),
    _r(
        ANY,
        r"/(structures|studies/\{study_id\}/structures|cases/\{case_id\}/(structure-sets|transient)).*",
        "structures",
    ),
    _r(ANY, S + r"/(structure-checks|agent-aim|agent-inspect|support-devices/insert)", "structures"),
    _r(("POST",), S + r"/agent-auto-contour", "plugins"),  # 跑自動圈選模型（plugin）
    _r(ANY, r"/(ops|tg263.*)", "structures"),
    _r(ANY, r"/(plugins|modules|jobs).*", "plugins"),
    _r(ANY, r"/dose/.*", "dose"),
    _r(ANY, S + r"/(dose-ops|dosecalc).*", "dose"),
    _r(ANY, r"/dosecalc.*", "dose"),
    _r(ANY, S + r"/(planning|bnct).*", "planning"),
    _r(ANY, r"/planning.*", "planning"),
    _r(ANY, S + r"/(registration|registrations).*", "registration"),
    _r(ANY, r"/transforms.*", "registration"),
    _r(ANY, r"/(import|library|catalog|dimse|worklist|series|trash|export-records|storage).*", "library"),
)


def group_of(method: str, template: str) -> str | None:
    """路由（方法 ＋ 路徑樣板）→ 功能群；讀取沒有規則符合時算 `case`，寫入沒有規則符合回 None（測試會抓）。"""
    m = method.upper()
    for rule in RULES:
        if m in rule.methods and rule.pattern.match(template):
            return rule.group
    if m in READ and template.startswith("/api/v1/"):
        return "case"
    return None


def is_write(method: str) -> bool:
    return method.upper() not in READ


def decide(
    method: str, template: str, *, permissions: dict[str, str], danger: dict[str, bool], read_only: bool
) -> tuple[bool, str | None, str | None]:
    """agent 的請求能不能過：回 (可以, 群, 不行的原因代碼)。

    `permissions`：一般群 → `allow`／`confirm`／`deny`（`confirm` 在伺服器端算允許：確認是介面那一端的事）；
    `danger`：危險群 → 打開與否（預設關）。
    """
    group = group_of(method, template)
    if group is None or group == NEVER:
        return False, group, "AGENT_NEVER"
    if not is_write(method):
        return True, group, None
    if read_only:
        return False, group, "AGENT_READ_ONLY"
    if group in DANGER_GROUPS:
        return (True, group, None) if danger.get(group, False) else (False, group, "AGENT_DANGER_OFF")
    if permissions.get(group, "allow") == "deny":
        return False, group, "AGENT_GROUP_DENIED"
    return True, group, None
