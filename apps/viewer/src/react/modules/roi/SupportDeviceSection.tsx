/**
 * ROI 面板「床板與固定裝置」：從模型庫選一個裝置放進 CT（上表面預設在身體的背、左右置中，可以改）→ 每一層一個結構
 * （SUPPORT、材料覆寫），選配把上表面以下、身體以外掃到的床設成空氣。放好的結構跟一般結構一樣可以改、刪。
 */

import { useEffect, useState } from 'react';

import { joinList, t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import type { ViewerPanelProps } from '../../panels/types';
import { deviceSummaryText, type InsertResult, type PlacementSuggestion, type SupportDevice } from '../../dosecalc/supportDeviceModel';

export function SupportDeviceSection({ api }: ViewerPanelProps): React.JSX.Element | null {
  const { studyId } = api.state;
  const [devices, setDevices] = useState<SupportDevice[] | null>(null);
  const [open, setOpen] = useState(false);
  const [deviceId, setDeviceId] = useState('');
  const [top, setTop] = useState('');
  const [center, setCenter] = useState('');
  const [remove, setRemove] = useState(true);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  useEffect(() => {
    if (!open || !studyId) return;
    let alive = true;
    api.http.getJson<SupportDevice[]>('/support-devices').then(
      (rows) => {
        if (!alive) return;
        setDevices(rows);
        setDeviceId((cur) => cur || (rows[0]?.device_id ?? ''));
      },
      (e: unknown) => alive && setProblem(backendMessage(e)),
    );
    api.http.getJson<PlacementSuggestion>(`/studies/${encodeURIComponent(studyId)}/support-devices/suggest`).then(
      (s) => {
        if (!alive) return;
        setTop(String(s.top_mm));
        setCenter(String(s.center_mm));
      },
      (e: unknown) => alive && setProblem(backendMessage(e)),
    );
    return () => {
      alive = false;
    };
  }, [open, studyId, api.http]);
  if (!studyId) return null;
  const device = devices?.find((d) => d.device_id === deviceId) ?? null;
  const insert = async (): Promise<void> => {
    setBusy(true);
    setProblem(null);
    setNote(null);
    try {
      const r = await api.http.postJson<InsertResult>(`/studies/${encodeURIComponent(studyId)}/support-devices/insert`, {
        device_id: deviceId,
        top_mm: top.trim() ? Number(top) : null,
        center_mm: center.trim() ? Number(center) : null,
        remove_below: remove,
      });
      const made = joinList(r.created.map((c) => c.name));
      setNote(r.empty.length ? t('新增了 {made}（CT 範圍外沒有體素的：{empty}）', { made, empty: joinList(r.empty) }) : t('新增了 {made}', { made }));
    } catch (e) {
      setProblem(backendMessage(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="slab-row roi-section roi-devices" data-section="support-devices">
      <button type="button" className="reset" aria-expanded={open} onClick={() => setOpen((v) => !v)} data-action="devices-toggle">
        {open ? '▾ ' : '▸ '}
        {t('床板與固定裝置')}
      </button>
      {open && (
        <>
          <select value={deviceId} onChange={(e) => setDeviceId(e.target.value)} aria-label={t('裝置')} data-field="device">
            {(devices ?? []).map((d) => (
              <option key={d.device_id} value={d.device_id}>{d.name}</option>
            ))}
          </select>
          {device && <span className="muted small">{deviceSummaryText(device)}</span>}
          <label className="small" title={t('病人躺的那一面在 LPS y 的位置（預設是身體的背）')}>
            {t('上表面 y（mm）')} <input type="number" step={0.5} value={top} onChange={(e) => setTop(e.target.value)} data-field="device-top" />
          </label>
          <label className="small">
            {t('左右中心 x（mm）')} <input type="number" step={0.5} value={center} onChange={(e) => setCenter(e.target.value)} />
          </label>
          <label className="small" title={t('上表面以下、裝置以外、身體以外的體素設成空氣')}>
            <input type="checkbox" checked={remove} onChange={(e) => setRemove(e.target.checked)} /> {t('移除 CT 上掃到的床')}
          </label>
          <button type="button" className="reset" disabled={busy || !deviceId} onClick={() => void insert()} data-action="device-insert">
            {busy ? t('放置中…') : t('放進 CT')}
          </button>
          {note && <span className="muted small" data-field="device-result">{note}</span>}
          {problem && <span className="warning small">{problem}</span>}
        </>
      )}
    </div>
  );
}
