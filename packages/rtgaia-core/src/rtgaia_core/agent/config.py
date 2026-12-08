"""Agent 設定（`app_setting` 的 `agent` 鍵）：連接哪些模型、能用哪些功能、預算。

* **設定檔（profile）**：一個模型連線 —— OpenAI 相容的 `/chat/completions`（llama-server、vLLM、Ollama、
  雲端供應商的相容端點都是這一種）。金鑰只存在伺服器，回給瀏覽器時遮掉（`masked`）。
* **權限**：一般功能群 `allow`／`confirm`（每次要人按允許）／`deny`；危險功能群預設關（`policy.DANGER_GROUPS`）。
* **預算**：每個 ROI 幾步、整次執行幾次模型呼叫、幾分鐘、思考內容多長就當成失控。超過就停下來交還給人。
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from .policy import DANGER_GROUPS, GROUPS

SETTING_KEY = "agent"
MASK = "••••••"
ROLES = ("viewer", "contourer", "approver", "admin")

DEFAULT_PERMISSIONS: dict[str, str] = {g: "allow" for g in GROUPS}
DEFAULT_BUDGETS: dict[str, int] = {
    "steps_per_roi": 12,  # 每個 ROI 最多幾個提示（點、框、套索、塗抹；做錯了退回再來要有餘裕）
    "max_rois": 15,
    "max_calls": 600,  # 整次執行最多幾次模型呼叫（副駕駛每一下兩次：決定動作、確認瞄準）
    "max_minutes": 45,
    "max_reasoning_chars": 40000,  # 思考超過這麼長 ＝ 失控（11-23：5.8 萬字還沒回答）
    "max_tokens": 8192,  # 每次呼叫的輸出上限
    "stale_minutes": 5,  # 瀏覽器裡的執行多久沒回報（心跳每分鐘一次）就記成停止
}
BUDGET_LIMITS: dict[str, tuple[int, int]] = {
    "steps_per_roi": (1, 30),
    "max_rois": (1, 60),
    "max_calls": (1, 2000),
    "max_minutes": (1, 600),
    "max_reasoning_chars": (1000, 1_000_000),
    "max_tokens": (256, 131072),
    "stale_minutes": (2, 240),
}


def default_config() -> dict[str, Any]:
    return {
        "enabled": True,
        "profiles": [],
        "permissions": dict(DEFAULT_PERMISSIONS),
        "danger": {g: False for g in DANGER_GROUPS},
        "budgets": dict(DEFAULT_BUDGETS),
    }


def merged(stored: dict[str, Any] | None) -> dict[str, Any]:
    """存的設定 ＋ 預設（新加的欄位、群）。"""
    out = default_config()
    if not stored:
        return out
    out["enabled"] = bool(stored.get("enabled", True))
    out["profiles"] = [dict(p) for p in stored.get("profiles") or []]
    out["permissions"].update({k: v for k, v in (stored.get("permissions") or {}).items() if k in GROUPS})
    out["danger"].update({k: bool(v) for k, v in (stored.get("danger") or {}).items() if k in DANGER_GROUPS})
    out["budgets"].update({k: int(v) for k, v in (stored.get("budgets") or {}).items() if k in DEFAULT_BUDGETS})
    return out


class ConfigError(ValueError):
    def __init__(self, problems: list[str]) -> None:
        super().__init__("；".join(problems))
        self.problems = problems


_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")


def validate(incoming: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """管理頁送來的設定 → 存的設定。金鑰是 `MASK`（沒改）就沿用目前那一個。"""
    problems: list[str] = []
    cur_keys = {p.get("id"): p.get("api_key", "") for p in current.get("profiles") or []}
    profiles: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in incoming.get("profiles") or []:
        pid = str(raw.get("id") or "").strip() or uuid.uuid4().hex[:8]
        name = str(raw.get("name") or "").strip()
        if not _ID_RE.match(pid) or pid in seen:
            problems.append(f"設定檔 id 不合法或重複：{pid}")
            continue
        seen.add(pid)
        if not name:
            problems.append(f"設定檔 {pid} 要有名稱")
        base_url = str(raw.get("base_url") or "").strip().rstrip("/")
        if not re.match(r"^https?://[^\s/]+", base_url):
            problems.append(f"{name or pid}：base_url 要是 http(s):// 開頭的位址")
        model = str(raw.get("model") or "").strip()
        if not model:
            problems.append(f"{name or pid}：要填模型名稱")
        key = raw.get("api_key")
        api_key = cur_keys.get(pid, "") if key in (None, MASK) else str(key)
        min_role = str(raw.get("min_role") or "contourer")
        if min_role not in ROLES:
            problems.append(f"{name or pid}：min_role 要是 {'、'.join(ROLES)}")
        extra = raw.get("extra") or {}
        if not isinstance(extra, dict):
            problems.append(f"{name or pid}：extra 要是 JSON 物件")
            extra = {}
        try:
            temperature = float(raw.get("temperature", 0.0))
            timeout_s = int(raw.get("timeout_s", 300))
        except (TypeError, ValueError):
            problems.append(f"{name or pid}：temperature／timeout_s 要是數字")
            temperature, timeout_s = 0.0, 300
        profiles.append(
            {
                "id": pid,
                "name": name,
                "kind": "openai",
                "base_url": base_url,
                "model": model,
                "api_key": api_key,
                "vision": bool(raw.get("vision", True)),
                "local": bool(raw.get("local", False)),  # 管理員宣告：資料不出這個網路
                "enabled": bool(raw.get("enabled", True)),
                "min_role": min_role,
                "temperature": max(0.0, min(2.0, temperature)),
                "timeout_s": max(10, min(1800, timeout_s)),
                "extra": extra,  # 原樣併進請求（例：reasoning_effort、chat_template_kwargs）
            }
        )
    permissions = dict(DEFAULT_PERMISSIONS)
    for g, v in (incoming.get("permissions") or {}).items():
        if g not in GROUPS:
            problems.append(f"沒有這個功能群：{g}")
        elif v not in ("allow", "confirm", "deny"):
            problems.append(f"{g}：要是 allow、confirm 或 deny")
        else:
            permissions[g] = v
    danger = {g: bool((incoming.get("danger") or {}).get(g, False)) for g in DANGER_GROUPS}
    budgets = dict(DEFAULT_BUDGETS)
    for k, v in (incoming.get("budgets") or {}).items():
        if k not in DEFAULT_BUDGETS:
            continue
        lo, hi = BUDGET_LIMITS[k]
        try:
            n = int(v)
        except (TypeError, ValueError):
            problems.append(f"預算 {k} 要是整數")
            continue
        if not lo <= n <= hi:
            problems.append(f"預算 {k} 要在 {lo}–{hi}")
            continue
        budgets[k] = n
    if problems:
        raise ConfigError(problems)
    return {
        "enabled": bool(incoming.get("enabled", True)),
        "profiles": profiles,
        "permissions": permissions,
        "danger": danger,
        "budgets": budgets,
    }


def masked(config: dict[str, Any]) -> dict[str, Any]:
    """給管理頁：金鑰換成 `MASK`（有設）或空字串。"""
    out = dict(config)
    out["profiles"] = [{**p, "api_key": MASK if p.get("api_key") else ""} for p in config.get("profiles") or []]
    return out


def public_profile(p: dict[str, Any]) -> dict[str, Any]:
    """給一般使用者：不含位址與金鑰。"""
    return {k: p.get(k) for k in ("id", "name", "model", "vision", "local", "min_role")}


def profile_by_id(config: dict[str, Any], profile_id: str) -> dict[str, Any] | None:
    return next((p for p in config.get("profiles") or [] if p.get("id") == profile_id), None)
