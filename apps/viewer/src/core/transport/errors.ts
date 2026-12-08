import { joinClauses } from '../i18n';

/**
 * 後端錯誤（`HTTP 422 /studies/…: {"detail":{"code":…,"message":…,"problems":[…]}}`）→ 給人看的那一句：
 * 有 problems 就列出每一條，沒有就用 message；不是這種格式的照原文。路徑、狀態碼、JSON 不給使用者看。
 */
export function backendMessage(error: unknown): string {
  const text = error instanceof Error ? error.message : String(error);
  const at = text.indexOf('{');
  if (at >= 0) {
    try {
      const body = JSON.parse(text.slice(at)) as { detail?: { message?: string; problems?: unknown } | string; message?: string };
      const detail = body.detail;
      if (typeof detail === 'object' && detail) {
        const problems = Array.isArray(detail.problems) ? detail.problems.filter((p): p is string => typeof p === 'string' && p !== '') : [];
        if (problems.length) return joinClauses(problems);
        if (detail.message) return detail.message;
      }
      if (typeof detail === 'string') return detail;
      if (body.message) return body.message;
    } catch {
      /* 不是 JSON → 原文 */
    }
  }
  return text;
}
