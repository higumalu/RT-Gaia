/**
 * 暫存區保留天數（後端 `RTGAIA_TRASH_DAYS`）。介面句子用這個值，不寫死 14：
 * 開機時從 `GET /auth/status` 拿、暫存區頁每次載入再更新；拿到之前是預設 14。
 */

const DEFAULT_TRASH_DAYS = 14;
let days = DEFAULT_TRASH_DAYS;

export function trashDays(): number {
  return days;
}

export function setTrashDays(value: unknown): void {
  if (typeof value === 'number' && Number.isFinite(value) && value >= 1) days = Math.round(value);
}
