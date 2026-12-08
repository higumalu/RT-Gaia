/**
 * 劑量驗算報告（劑量計算的工作底下）：門檻（可改）→ 產生 → 結論、各項判定、DVH 表、點劑量、說明 → 列印／存 PDF、簽核。
 */

import { useState } from 'react';

import { t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import type { ViewerApi } from '../../../core';
import {
  DEFAULT_REPORT_CRITERIA,
  itemLine,
  metricText,
  reportHtml,
  roleText,
  verdictText,
  type DosecalcReport,
  type ReportCriteria,
} from './dosecalcReport';

function printReport(html: string): void {
  // 新分頁、Blob URL（不用 document.write）；載入完才列印
  const url = URL.createObjectURL(new Blob([html], { type: 'text/html;charset=utf-8' }));
  const w = window.open(url, '_blank');
  if (w) w.addEventListener('load', () => w.print(), { once: true });
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

function NumField({ label, value, onChange, step = 0.1 }: { readonly label: string; readonly value: number; readonly onChange: (v: number) => void; readonly step?: number }): React.JSX.Element {
  return (
    <label className="small">
      {label}
      <input type="number" step={step} value={value} onChange={(e) => onChange(Number(e.target.value))} style={{ width: '5em' }} />
    </label>
  );
}

export function DoseCalcReport({ api, base, jobId, initial }: { readonly api: ViewerApi; readonly base: string; readonly jobId: string; readonly initial: DosecalcReport | null }): React.JSX.Element {
  const [report, setReport] = useState<DosecalcReport | null>(initial);
  const [criteria, setCriteria] = useState<ReportCriteria>(initial?.criteria ?? DEFAULT_REPORT_CRITERIA);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [comment, setComment] = useState('');
  const url = `${base}/${encodeURIComponent(jobId)}/report`;

  const generate = async (): Promise<void> => {
    setBusy('generate');
    try {
      setReport(await api.http.postJson<DosecalcReport>(url, { criteria }));
    } catch (e) {
      api.commands.setError(t('驗算報告沒有產生：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const review = async (decision: 'approved' | 'rejected'): Promise<void> => {
    setBusy(decision);
    try {
      const rv = await api.http.postJson<DosecalcReport['review']>(`${url}/review`, { decision, comment });
      setReport((r) => (r && rv ? { ...r, review: rv } : r));
      setComment('');
    } catch (e) {
      api.commands.setError(t('簽核失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const g = criteria.gamma;
  const set = (patch: Partial<ReportCriteria>): void => setCriteria((c) => ({ ...c, ...patch }));
  return (
    <div className="dosecalc-report" data-job={jobId} data-overall={report?.overall ?? ''}>
      <div className="buttons small">
        <button type="button" className="primary" disabled={busy !== null} onClick={() => void generate()} data-action="dosecalc-report-generate">
          {busy === 'generate' ? t('計算中…') : report ? t('重新產生報告') : t('產生驗算報告')}
        </button>
        <button type="button" aria-pressed={editing} onClick={() => setEditing((v) => !v)} data-action="dosecalc-report-criteria">
          {t('門檻')}
        </button>
        {report && (
          <button type="button" onClick={() => printReport(reportHtml(report, new Date().toISOString().slice(0, 16).replace('T', ' ')))} data-action="dosecalc-report-print">
            {t('列印／存 PDF')}
          </button>
        )}
      </div>
      {editing && (
        <div className="slab-row dosecalc-report-criteria">
          <NumField label={t('γ 劑量差 %')} value={g.dose_pct} onChange={(v) => set({ gamma: { ...g, dose_pct: v } })} />
          <NumField label={t('γ 距離 mm')} value={g.dta_mm} onChange={(v) => set({ gamma: { ...g, dta_mm: v } })} />
          <NumField label={t('低劑量門檻 %')} value={g.threshold_pct} step={1} onChange={(v) => set({ gamma: { ...g, threshold_pct: v } })} />
          <NumField label={t('通過 ≥ %')} value={g.pass_min_pct} step={1} onChange={(v) => set({ gamma: { ...g, pass_min_pct: v } })} />
          <NumField label={t('警告 ≥ %')} value={g.action_pct} step={1} onChange={(v) => set({ gamma: { ...g, action_pct: v } })} />
          <NumField label={t('靶區 DVH ≤ %')} value={criteria.dvh.target_pct} onChange={(v) => set({ dvh: { ...criteria.dvh, target_pct: v } })} />
          <NumField label={t('器官 ≤ %')} value={criteria.dvh.oar_pct} onChange={(v) => set({ dvh: { ...criteria.dvh, oar_pct: v } })} />
          <NumField label={t('或 ≤ Gy')} value={criteria.dvh.oar_gy} onChange={(v) => set({ dvh: { ...criteria.dvh, oar_gy: v } })} />
          <NumField label={t('MC／TPS 下限')} value={criteria.mean_ratio.low} step={0.01} onChange={(v) => set({ mean_ratio: { ...criteria.mean_ratio, low: v } })} />
          <NumField label={t('上限')} value={criteria.mean_ratio.high} step={0.01} onChange={(v) => set({ mean_ratio: { ...criteria.mean_ratio, high: v } })} />
          <button type="button" className="mini" onClick={() => setCriteria(DEFAULT_REPORT_CRITERIA)}>{t('預設')}</button>
        </div>
      )}
      {report && (
        <>
          <p className={`dosecalc-report-overall verdict-${report.overall}`}>
            <strong>{t('結論：{v}', { v: verdictText(report.overall) })}</strong>
            {report.overall_reasons.map((x) => (
              <span key={x} className="muted small"> · {x}</span>
            ))}
          </p>
          <ul className="small dosecalc-report-items">
            {report.items.map((i) => (
              <li key={i.item} className={`verdict-${i.verdict}`}>
                {itemLine(i)} — {verdictText(i.verdict)}
              </li>
            ))}
          </ul>
          {report.dvh.length > 0 && (
            <table className="small dosecalc-report-dvh">
              <thead>
                <tr>
                  <th>{t('結構')}</th>
                  <th>{t('指標')}</th>
                  <th>TPS</th>
                  <th>{t('重算')}</th>
                  <th>{t('差')}</th>
                </tr>
              </thead>
              <tbody>
                {report.dvh.flatMap((row) =>
                  row.metrics.map((m, k) => (
                    <tr key={`${row.structure_id}:${m.metric}`} className={m.ok ? '' : 'verdict-fail'}>
                      <td>{k === 0 ? `${row.name} · ${roleText(row.role)}` : ''}</td>
                      <td>{metricText(m.metric)}</td>
                      <td>{m.tps_gy.toFixed(2)}</td>
                      <td>{m.calc_gy.toFixed(2)}</td>
                      <td>{m.diff_pct !== null ? `${m.diff_pct >= 0 ? '+' : ''}${m.diff_pct.toFixed(1)}%` : `${m.diff_gy.toFixed(2)} Gy`}</td>
                    </tr>
                  )),
                )}
              </tbody>
            </table>
          )}
          {report.points.map((p) => (
            <p key={p.name} className={`small verdict-${p.verdict}`}>
              {t('點劑量 {name}：TPS {a} Gy、重算 {b} Gy（{d}%）{g}', { name: p.name, a: p.tps_gy.toFixed(3), b: p.calc_gy.toFixed(3), d: p.diff_pct ?? '–', g: p.gradient ? t('，在梯度裡') : '' })}
            </p>
          ))}
          {report.explanations.length > 0 && (
            <ul className="muted small dosecalc-report-explanations">
              {report.explanations.map((x) => (
                <li key={x}>{x}</li>
              ))}
            </ul>
          )}
          <div className="slab-row dosecalc-report-review">
            {report.review ? (
              <span className="small" data-review={report.review.decision}>
                {report.review.decision === 'approved' ? t('已同意') : t('已退回')} · {report.review.by} · {report.review.at}
                {report.review.comment ? ` — ${report.review.comment}` : ''}
              </span>
            ) : (
              <>
                <input className="small" placeholder={t('簽核意見（選填）')} value={comment} maxLength={1000} onChange={(e) => setComment(e.target.value)} />
                <button type="button" className="mini" disabled={busy !== null} onClick={() => void review('approved')} data-action="dosecalc-report-approve">
                  {t('同意')}
                </button>
                <button type="button" className="mini danger" disabled={busy !== null} onClick={() => void review('rejected')} data-action="dosecalc-report-reject">
                  {t('退回')}
                </button>
              </>
            )}
          </div>
        </>
      )}
    </div>
  );
}
