/**
 * 計畫面板的近接治療內容（取代射束表、ISO、BEV）：種類與技術、射源（強度與參考日期）、通道表（施源器、停留點數、
 * 時間），展開一個通道看每個停留點的位置與時間（「到這裡」移十字線）；影像上畫停留點的開關。
 */

import { useState } from 'react';

import { t } from '../../../core/i18n';
import type { ViewerPanelProps } from '../../panels/types';
import { formatSeconds, sourceText, type BrachyInfo } from './brachyModel';
import { PLAN_MODULE_ID, type PlanInfo, type PlanModuleState } from './model';

function fmtMm(v: readonly number[]): string {
  return v.map((x) => x.toFixed(1)).join(', ');
}

export function BrachySection({ api, plan }: ViewerPanelProps & { plan: PlanInfo }): React.JSX.Element {
  const b: BrachyInfo = plan.brachy ?? { supported: false, problems: [], sources: [], channels: [] };
  const st = api.state.modules[PLAN_MODULE_ID] as PlanModuleState | undefined;
  const showDwells = st?.showDwells !== false;
  const [open, setOpen] = useState<number | null>(null);
  return (
    <section className="plan-brachy" data-plan={plan.plan_id}>
      <header className="slab-header">{t('近接治療')}</header>
      {!b.supported && (
        <p className="warning small" data-field="brachy-problems">
          {t('這份近接治療計畫讀不進來：{why}', { why: b.problems.join(' · ') })}
        </p>
      )}
      {b.supported && (
        <>
          <dl className="plan-summary">
            <dt>{t('種類')}</dt>
            <dd>
              {b.treatment_type ?? '–'}
              {b.technique ? <span className="muted"> · {b.technique}</span> : null}
            </dd>
            <dt>{t('射源')}</dt>
            <dd>
              {b.sources.map((s) => (
                <div key={s.number} className="small">
                  {sourceText(s, b.plan_datetime)}
                </div>
              ))}
            </dd>
            <dt>{t('時間')}</dt>
            <dd>
              {t('每次 {time}', { time: formatSeconds(b.total_time_s ?? 0) })}
              {b.plan_datetime ? <span className="muted"> · {t('計畫日期 {d}', { d: b.plan_datetime.slice(0, 16).replace('T', ' ') })}</span> : null}
            </dd>
          </dl>
          <label title={t('在每個 2D 格畫停留點（離切面 2.5 mm 內；點的大小 ∝ 停留時間）與通道路徑（投影）')}>
            <input type="checkbox" checked={showDwells} onChange={(e) => api.commands.setModuleState(PLAN_MODULE_ID, { showDwells: e.target.checked })} data-field="brachy-show-dwells" /> {t('影像上顯示停留點')}
          </label>
          <div className="plan-beams-wrap">
            <table className="dvh-table plan-beams plan-channels">
              <thead>
                <tr>
                  <th>{t('通道')}</th>
                  <th>{t('施源器')}</th>
                  <th title={t('有停留時間的位置數')}>{t('停留點')}</th>
                  <th title={t('一個分次的總時間')}>{t('時間')}</th>
                  <th title={t('步進（mm）')}>{t('步進')}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {b.channels.map((c) => (
                  <tr key={c.number} data-channel={c.number}>
                    <td>{c.number}</td>
                    <td>{c.applicator || c.applicator_type || '–'}</td>
                    <td>{c.dwells.length}</td>
                    <td>{formatSeconds(c.time_s)}</td>
                    <td>{c.step_mm === null ? '–' : +c.step_mm.toFixed(1)}</td>
                    <td>
                      <button type="button" className="mini" aria-pressed={open === c.number} onClick={() => setOpen((cur) => (cur === c.number ? null : c.number))} data-action="brachy-channel-open">
                        {open === c.number ? t('收起') : t('停留點')}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {open !== null && <DwellTable api={api} info={b} channel={open} />}
          {(b.warnings?.length ?? 0) + (b.conventions?.length ?? 0) > 0 && (
            <ul className="muted small brachy-notes">
              {[...(b.warnings ?? []), ...(b.conventions ?? [])].map((n) => (
                <li key={n}>{n}</li>
              ))}
            </ul>
          )}
        </>
      )}
    </section>
  );
}

function DwellTable({ api, info, channel }: { api: ViewerPanelProps['api']; info: BrachyInfo; channel: number }): React.JSX.Element | null {
  const c = info.channels.find((x) => x.number === channel);
  if (!c) return null;
  return (
    <div className="plan-beams-wrap">
      <table className="dvh-table plan-beams plan-dwells" data-channel={channel}>
        <thead>
          <tr>
            <th>#</th>
            <th title={t('RTPLAN 的病人座標（mm）')}>{t('位置')}</th>
            <th>{t('時間')}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {c.dwells.map((d, i) => (
            <tr key={i}>
              <td>{i + 1}</td>
              <td className="muted small">({fmtMm(d.position_mm)})</td>
              <td>{d.time_s.toFixed(1)} s</td>
              <td>
                <button
                  type="button"
                  className="mini"
                  disabled={d.position_primary_mm === null}
                  title={d.position_primary_mm === null ? t('病例裡沒有這個計畫的 Frame of Reference 的影像，無法定位') : t('十字線移到這個停留點')}
                  onClick={() => d.position_primary_mm && api.commands.moveCrosshair(d.position_primary_mm)}
                  data-action="brachy-goto-dwell"
                >
                  {t('到這裡')}
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
