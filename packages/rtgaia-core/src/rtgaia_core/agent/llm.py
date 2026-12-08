"""轉送模型呼叫：OpenAI 相容的 `/chat/completions`。

瀏覽器（副駕駛）與伺服器端的無頭瀏覽器（自動駕駛）都經這裡打模型 —— 金鑰不出伺服器、每次呼叫算進預算。
回應整理成 `{text, reasoning, usage, ms, finish_reason}`；思考內容（`reasoning_content`，llama-server、DeepSeek
等）另外放，介面收起來顯示。
"""

from __future__ import annotations

import time
from typing import Any

import httpx


class ModelError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def request_body(profile: dict[str, Any], messages: list[dict[str, Any]], *, max_tokens: int) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": profile["model"],
        "messages": messages,
        "temperature": float(profile.get("temperature", 0.0)),
        "max_tokens": int(max_tokens),
        "stream": False,
    }
    for k, v in (profile.get("extra") or {}).items():
        if k not in ("model", "messages", "stream"):
            body[k] = v
    return body


def parse_reply(data: dict[str, Any]) -> dict[str, Any]:
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):  # 有些供應商回分段
        content = "".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return {
        "text": content or "",
        "reasoning": msg.get("reasoning_content") or msg.get("reasoning") or "",
        "usage": data.get("usage") or {},
        "finish_reason": choice.get("finish_reason"),
    }


async def chat(
    profile: dict[str, Any],
    messages: list[dict[str, Any]],
    *,
    max_tokens: int,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    url = profile["base_url"].rstrip("/") + "/chat/completions"
    headers = {"content-type": "application/json"}
    if profile.get("api_key"):
        headers["authorization"] = f"Bearer {profile['api_key']}"
    body = request_body(profile, messages, max_tokens=max_tokens)
    t0 = time.monotonic()
    own = client is None
    c = client or httpx.AsyncClient(timeout=float(profile.get("timeout_s", 300)))
    try:
        r = await c.post(url, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise ModelError(
            f"連不到模型（{profile.get('name') or profile.get('id')}）：{type(exc).__name__} {exc}"
        ) from exc
    finally:
        if own:
            await c.aclose()
    if r.status_code >= 400:
        raise ModelError(f"模型回 HTTP {r.status_code}：{r.text[:300]}", status=r.status_code)
    try:
        data = r.json()
    except ValueError as exc:
        raise ModelError(f"模型回的不是 JSON：{r.text[:200]}") from exc
    out = parse_reply(data)
    out["ms"] = round((time.monotonic() - t0) * 1000)
    return out
