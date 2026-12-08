/**
 * agent 動手的期間，這個分頁發出的 API 請求都帶 `X-RTGaia-Agent: <這次執行的金鑰>` —— 伺服器據此把請求算成
 * 「經 agent 的本人」：權限照 agent 的設定、稽核記 via、新結構標「AI」。
 *
 * 包在全域 `fetch` 上（啟動時裝一次，`TransportClient` 與 plugin 自己的 `fetch` 都經過它）；`/api/v1/agent/*`
 * （執行紀錄、模型轉送）不帶 —— 那是介面在管 agent，不是 agent 在動手。人接手或暫停時清掉。
 *
 * 伺服器已經結束這次執行（金鑰作廢）時回 409 `AGENT_TOKEN_INVALID`：清掉金鑰、通知 `onAgentTokenRejected` 的監聽者
 * （Agent 面板停下來說明原因）；本人的登入不受影響。
 */

let token: string | null = null;
let installed = false;
let rejected: (() => void) | null = null;

export function setAgentToken(value: string | null): void {
  token = value;
}

/** 金鑰被伺服器拒絕（這次執行已經結束）時要做的事；只留一個。 */
export function onAgentTokenRejected(cb: (() => void) | null): void {
  rejected = cb;
}

export function currentAgentToken(): string | null {
  return token;
}

/** 這個網址的請求要不要帶：同源（或相對路徑）的 `/api/v1/…`，`/api/v1/agent/` 除外。 */
export function needsAgentHeader(url: string, origin: string | null): boolean {
  let path = url;
  if (/^https?:\/\//i.test(url)) {
    try {
      const u = new URL(url);
      if (origin !== null && u.origin !== origin) return false;
      path = u.pathname;
    } catch {
      return false;
    }
  }
  return path.includes('/api/v1/') && !path.includes('/api/v1/agent/');
}

export function installAgentFetch(): void {
  if (installed || typeof globalThis.fetch !== 'function') return;
  installed = true;
  const base = globalThis.fetch.bind(globalThis);
  const origin = typeof location !== 'undefined' ? location.origin : null;
  globalThis.fetch = (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    if (token === null) return base(input, init);
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
    if (!needsAgentHeader(url, origin)) return base(input, init);
    const sent = token;
    const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined));
    headers.set('X-RTGaia-Agent', sent);
    return base(input, { ...init, headers }).then((response) => {
      if (response.status === 409) void checkRejected(response, sent);
      return response;
    });
  };
}

async function checkRejected(response: Response, sent: string): Promise<void> {
  const body = (await response.clone().json().catch(() => null)) as { code?: string } | null;
  if (body?.code !== 'AGENT_TOKEN_INVALID' || token !== sent) return;
  token = null;
  rejected?.();
}
