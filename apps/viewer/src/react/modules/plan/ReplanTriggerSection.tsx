/**
 * 驗證 CT（當日影像）重算的「重新計畫觸發」：選範本（Mayo 頭頸、UF CBCT、Emory 虛擬 CT、通用）與原計畫的劑量
 * （自動 ＝ 同一份計畫算在計畫 CT 上的最近一次，沒有就用 TPS 劑量），結構的角色照名稱推、可以逐一改 → 每條條件的
 * 判定與結論（建議重新計畫／審查／不需要）。只是提示：門檻是各中心發表的做法，要科部審核。
 */

import { useEffect, useMemo, useState } from 'react';

import { t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import type { ViewerPanelProps } from '../../panels/types';
import type { DosecalcJob } from './dosecalcModel';
import {
  changedRoles,
  criterionApplies,
  criterionText,
  fmt,
  methodText,
  metricLabel,
  OVERALL_TEXT,
  sortedResults,
  STATUS_TEXT,
  triggerBody,
  type StructureRole,
  type TriggerEvaluation,
  type TriggerTemplates,
} from './protonModel';

export function ReplanTriggerSection({ api, base, job, others, initial }: ViewerPanelProps & { base: string; job: DosecalcJob; others: readonly DosecalcJob[]; initial: TriggerEvaluation | null }): React.JSX.Element {
  const [tpl, setTpl] = useState<TriggerTemplates | null>(null);
  const [templateId, setTemplateId] = useState('mayo-hn-2020');
  const [reference, setReference] = useState('auto');
  const [rx, setRx] = useState('');
  const [roles, setRoles] = useState<Record<string, StructureRole>>({});
  const [result, setResult] = useState<TriggerEvaluation | null>(initial);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  useEffect(() => {
    let cancelled = false;
    api.http.getJson<TriggerTemplates>(`${base}/replan-templates`).then(
      (r) => {
        if (cancelled) return;
        setTpl(r);
        setRoles({ ...r.roles });
      },
      (e) => !cancelled && setProblem(backendMessage(e)),
    );
    return () => {
      cancelled = true;
    };
  }, [api.http, base]);
  const template = tpl?.templates.find((x) => x.template_id === templateId) ?? null;
  const names = useMemo(() => new Map((tpl?.structures ?? []).map((s) => [s.structure_id, s.name])), [tpl]);
  const run = async (): Promise<void> => {
    if (!tpl) return;
    const body = triggerBody(templateId, reference, rx, changedRoles(tpl.roles, roles));
    if (body === null) {
      setProblem(t('處方要是 0–200 的數字（Gy），空白 ＝ 用計畫的'));
      return;
    }
    setBusy(true);
    setProblem(null);
    try {
      setResult(await api.http.postJson<TriggerEvaluation>(`${base}/${encodeURIComponent(job.job_id)}/triggers`, body));
    } catch (e) {
      setProblem(backendMessage(e));
    } finally {
      setBusy(false);
    }
  };
  const setRole = (sid: string, patch: Partial<StructureRole>): void => setRoles((cur) => ({ ...cur, [sid]: { ...(cur[sid] ?? { role: 'ignore' }), ...patch, source: 'user' } }));
  const relevant = Object.entries(roles).filter(([, r]) => r.role !== 'ignore');
  return (
    <section className="dosecalc-triggers" data-section="replan-triggers">
      <header className="slab-subheader">{t('重新計畫的觸發（驗證 CT）')}</header>
      {!job.summary.daily_image && <p className="muted small">{t('這個工作算在計畫 CT 上：觸發範本是給驗證 CT／當日影像上的重算用的（拿它當原計畫的劑量）。')}</p>}
      {tpl === null ? (
        <p className="muted small">{problem ?? t('讀取範本…')}</p>
      ) : (
        <>
          <div className="slab-row">
            <select value={templateId} onChange={(e) => setTemplateId(e.target.value)} aria-label={t('觸發範本')} data-field="trigger-template">
              {tpl.templates.map((x) => (
                <option key={x.template_id} value={x.template_id}>
                  {x.name}
                </option>
              ))}
            </select>
            <select value={reference} onChange={(e) => setReference(e.target.value)} aria-label={t('原計畫的劑量')} data-field="trigger-reference" title={t('跟哪一份劑量比：自動 ＝ 同一份計畫算在計畫 CT 上最近完成的一次（同一個引擎，差異只來自解剖），沒有就用 TPS 劑量')}>
              <option value="auto">{t('原計畫：自動（計畫 CT 上的重算，沒有就 TPS）')}</option>
              {job.summary.tps_dose_series_id && <option value="tps">{t('原計畫：TPS 劑量')}</option>}
              {others.map((o) => (
                <option key={o.job_id} value={o.job_id}>
                  {t('原計畫：{when} 的重算', { when: o.requested_at.slice(5, 16).replace('T', ' ') })}
                </option>
              ))}
            </select>
            <label className="small" title={t('處方（Gy，全部分次）：對處方的條件用它；空白 ＝ 計畫寫的處方（名稱有劑量的靶區用名稱的）')}>
              {t('處方')} <input type="text" inputMode="decimal" size={5} value={rx} onChange={(e) => setRx(e.target.value)} data-field="trigger-rx" /> Gy
            </label>
          </div>
          {template && (
            <>
              <ul className="muted small trigger-criteria">
                {template.criteria.map((c) => (
                  <li key={c.id}>
                    {c.role === 'target' ? t('靶區') : t('器官')}
                    {c.risk ? ` (${c.risk === 'high' ? t('高風險') : t('標準風險')})` : ''}
                    {c.priorities ? ` (${t('優先級 {p}', { p: c.priorities.join('/') })})` : ''}: {criterionText(c)}
                    <span className="muted"> · {relevant.filter(([, r]) => criterionApplies(c, r)).length}</span>
                  </li>
                ))}
              </ul>
              <p className="muted small">{template.reference}</p>
            </>
          )}
          <details className="trigger-roles">
            <summary className="small">{t('結構的角色（照名稱推，可以改）')}</summary>
            <table className="dvh-table">
              <tbody>
                {Object.entries(roles).map(([sid, r]) => (
                  <tr key={sid} data-structure={sid}>
                    <td>{names.get(sid) ?? sid}</td>
                    <td>
                      <select value={r.role} onChange={(e) => setRole(sid, { role: e.target.value as StructureRole['role'] })} aria-label={t('角色')}>
                        <option value="target">{t('靶區')}</option>
                        <option value="oar">{t('器官')}</option>
                        <option value="ignore">{t('不評估')}</option>
                      </select>
                    </td>
                    <td>
                      {r.role === 'oar' && (
                        <>
                          <select value={r.priority ?? 3} onChange={(e) => setRole(sid, { priority: Number(e.target.value) as 1 | 2 | 3 })} aria-label={t('優先級')}>
                            {[1, 2, 3].map((p) => (
                              <option key={p} value={p}>
                                {t('優先級 {p}', { p })}
                              </option>
                            ))}
                          </select>
                          <select value={r.metric ?? 'mean'} onChange={(e) => setRole(sid, { metric: e.target.value as 'max' | 'mean' })} aria-label={t('關鍵指標')}>
                            <option value="max">D0.03cc</option>
                            <option value="mean">Dmean</option>
                          </select>
                        </>
                      )}
                      {r.role === 'target' && (
                        <select value={r.risk ?? 'high'} onChange={(e) => setRole(sid, { risk: e.target.value as 'high' | 'standard' })} aria-label={t('風險')}>
                          <option value="high">{t('高風險')}</option>
                          <option value="standard">{t('標準風險')}</option>
                        </select>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </details>
          <div className="slab-row">
            <button type="button" className="primary" disabled={busy} onClick={() => void run()} data-action="trigger-evaluate">
              {busy ? t('評估中…') : t('評估觸發條件')}
            </button>
          </div>
        </>
      )}
      {problem && tpl !== null && <p className="warning small">{problem}</p>}
      {result && (
        <div className="trigger-result" data-overall={result.overall}>
          <p className={result.overall === 'none' ? 'small' : 'warning small'}>
            <strong>{t(OVERALL_TEXT[result.overall])}</strong> · {result.template.name}
          </p>
          <p className="muted small">
            {t('原計畫：{label}', { label: result.reference.label })} · {methodText(result.method)}
            {result.prescription_gy !== null ? ` · ${t('處方 {rx} Gy', { rx: result.prescription_gy })}` : ''}
          </p>
          <div className="plan-beams-wrap">
            <table className="dvh-table trigger-table">
              <thead>
                <tr>
                  <th>{t('結構')}</th>
                  <th>{t('指標')}</th>
                  <th>{t('原計畫')}</th>
                  <th>{t('驗證')}</th>
                  <th>Δ%</th>
                  <th>{t('判定')}</th>
                </tr>
              </thead>
              <tbody>
                {sortedResults(result.results).map((r, i) => (
                  <tr key={`${r.criterion}-${r.structure_id}-${i}`} data-status={r.status} className={r.status === 'trigger' ? 'warning' : undefined} title={criterionText(r, r.metric)}>
                    <td>{r.name}</td>
                    <td>{metricLabel(r.metric)}</td>
                    <td>{fmt(r.nominal)}</td>
                    <td>{fmt(r.verification)}</td>
                    <td>{fmt(r.change_pct, 1)}</td>
                    <td>
                      {t(STATUS_TEXT[r.status])}
                      {r.status === 'trigger' ? ` → ${r.action === 'replan' ? t('重新計畫') : t('審查')}` : ''}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {result.notes.map((n) => (
            <p key={n} className="muted small">
              {n}
            </p>
          ))}
          <p className="muted small">{t('只是提示，不是臨床決定：門檻是各中心發表的做法，科部要自己審核。')}</p>
        </div>
      )}
    </section>
  );
}
