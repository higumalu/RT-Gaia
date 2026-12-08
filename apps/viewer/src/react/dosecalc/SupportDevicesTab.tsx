/**
 * 管理頁「床板與固定裝置」分頁：模型庫（內建的示範裝置 ＋ 科部量過的）。每個裝置是幾層水平的板（厚度、材料、密度），
 * 放進病例的 CT 後變成帶材料覆寫的結構（ROI 面板），所有引擎都照它算。估算的 WET 是 Bethe 公式（100 MeV）；
 * 量到的 WET 記著比較 —— 差 > 1 mm 就要回頭看材料或密度。
 */

import { useCallback, useEffect, useState } from 'react';

import { joinClauses, t } from '../../core/i18n';
import { backendMessage } from '../../core/transport/errors';
import { IMPLANT_MATERIALS, implantLabel } from '../modules/roi/model';
import { DEVICE_KINDS, deviceSummaryText, kindLabel, parseLayers, type SupportDevice } from './supportDeviceModel';

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`/api/v1${path}`, init);
  if (!r.ok) {
    const text = await r.text();
    let message = text.slice(0, 300);
    try {
      const j = JSON.parse(text) as { detail?: { message?: string } | string };
      message = typeof j.detail === 'string' ? j.detail : (j.detail?.message ?? message);
    } catch {
      /* 不是 JSON */
    }
    throw new Error(message);
  }
  return (await r.json()) as T;
}

const MATERIAL_KEYS = IMPLANT_MATERIALS.map((m) => m.key);
const EXAMPLE = 'Skin top, 1.5, carbonfibre, 1.5\nCore, 40, pmifoam, 0.052\nSkin bottom, 1.5, carbonfibre, 1.5';

export function SupportDevicesTab(): React.JSX.Element {
  const [rows, setRows] = useState<SupportDevice[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const [name, setName] = useState('');
  const [kind, setKind] = useState('couch');
  const [width, setWidth] = useState('500');
  const [length, setLength] = useState('');
  const [wet, setWet] = useState('');
  const [layersText, setLayersText] = useState(EXAMPLE);
  const load = useCallback(async (): Promise<void> => {
    try {
      setRows(await api<SupportDevice[]>('/support-devices'));
    } catch (e) {
      setError(backendMessage(e));
    }
  }, []);
  useEffect(() => void load(), [load]);
  const parsed = parseLayers(layersText, MATERIAL_KEYS);
  const create = async (): Promise<void> => {
    setBusy(true);
    setError(null);
    try {
      await api('/support-devices', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ name, kind, width_mm: Number(width), length_mm: length.trim() ? Number(length) : null, wet_measured_mm: wet.trim() ? Number(wet) : null, layers: parsed.layers }),
      });
      setName('');
      await load();
    } catch (e) {
      setError(backendMessage(e));
    } finally {
      setBusy(false);
    }
  };
  const remove = async (id: string): Promise<void> => {
    setBusy(true);
    setError(null);
    try {
      await api(`/support-devices/${encodeURIComponent(id)}`, { method: 'DELETE' });
      await load();
    } catch (e) {
      setError(backendMessage(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <section className="ctcal-tab devices-tab">
      <h2>{t('床板與固定裝置')}</h2>
      <p className="muted">{t('裝置是幾層水平的板（厚度、材料、密度）。在 ROI 面板把裝置放進病例的 CT，會變成帶材料覆寫的結構，光子、電子、質子都照它算。內建的是示範用的通用裝置，不代表任何廠牌；科部量過 WET 的裝置在這裡新增，估算跟量到的差 > 1 mm 就要回頭看材料或密度。')}</p>
      {error && <p className="error">{error}</p>}
      <table className="admin-table devices-list">
        <thead>
          <tr>
            <th>{t('名稱')}</th>
            <th>{t('種類')}</th>
            <th>{t('寬 × 長（mm）')}</th>
            <th>{t('層與 WET')}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {(rows ?? []).map((d) => (
            <tr key={d.device_id} data-id={d.device_id} onClick={() => setOpen(open === d.device_id ? null : d.device_id)} className={open === d.device_id ? 'selected' : undefined}>
              <td>
                {d.name} {d.demo && <span className="badge badge-pending">{t('示範用')}</span>}
                {open === d.device_id && (
                  <ul className="small muted">
                    {d.layers.map((l, i) => (
                      <li key={i}>{t('{name}：{mm} mm {material} {rho} g/cm³', { name: l.name, mm: l.thickness_mm, material: implantLabel(l.material), rho: l.density })}</li>
                    ))}
                    {d.rails.map((r, i) => (
                      <li key={`r${i}`}>{t('rail：離中心 ±{off} mm、{w} × {h} mm {material}（WET ≈ {wet} mm）', { off: r.offset_mm, w: r.width_mm, h: r.height_mm, material: implantLabel(r.material), wet: (d.rail_wet_estimated_mm[i] ?? 0).toFixed(1) })}</li>
                    ))}
                    {d.note && <li>{d.note}</li>}
                  </ul>
                )}
              </td>
              <td>{kindLabel(d.kind)}</td>
              <td>{d.length_mm != null ? `${d.width_mm} × ${d.length_mm}` : t('{w} × 整個 CT', { w: d.width_mm })}</td>
              <td>{deviceSummaryText(d)}</td>
              <td>
                {!d.builtin && (
                  <button type="button" className="mini" disabled={busy} onClick={(e) => { e.stopPropagation(); void remove(d.device_id); }}>{t('刪除')}</button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <h3>{t('新增裝置')}</h3>
      <div className="slab-row">
        <label>{t('名稱')} <input value={name} onChange={(e) => setName(e.target.value)} data-field="device-name" /></label>
        <label>{t('種類')}{' '}
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            {DEVICE_KINDS.map((k) => (
              <option key={k.id} value={k.id}>{t(k.label)}</option>
            ))}
          </select>
        </label>
        <label>{t('寬（mm）')} <input type="number" value={width} onChange={(e) => setWidth(e.target.value)} /></label>
        <label title={t('空白 ＝ 整個 CT 的長度（床板）')}>{t('長（mm）')} <input type="number" value={length} onChange={(e) => setLength(e.target.value)} placeholder={t('整個 CT')} /></label>
        <label>{t('量到的 WET（mm）')} <input type="number" value={wet} onChange={(e) => setWet(e.target.value)} placeholder={t('選填')} /></label>
      </div>
      <label className="small muted">{t('層（從病人躺的那一面往下，一行一層：名稱, 厚度 mm, 材料, 密度）。材料：{list}', { list: MATERIAL_KEYS.join(', ') })}</label>
      <textarea rows={5} value={layersText} onChange={(e) => setLayersText(e.target.value)} data-field="device-layers" />
      {parsed.problems.length > 0 && <p className="warning small">{joinClauses(parsed.problems)}</p>}
      <button type="button" disabled={busy || !name.trim() || parsed.problems.length > 0} onClick={() => void create()} data-action="device-create">{t('新增')}</button>
    </section>
  );
}
