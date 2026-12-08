/**
 * 多個建議計畫的比較與導航：
 * * 比較表：每條條件 × 每個建議計畫（Monte Carlo 劑量）；同一列最好的那格標出來。
 * * 導航：每個錨點（平衡、各條軸偏重的理想通量）一個滑桿，即時算凸組合的條件值（CCCS 理想通量）；
 *   滿意的那一點「做成可照射計畫」（新的工作：葉片序列、Monte Carlo）。
 */

import { useEffect, useState } from 'react';

import { t } from '../../../core/i18n';
import type { ViewerApi } from '../../../core';
import { bestColumn, compareRows, goalText, marginText, reportCsv, reportHtml, valueText, type CompareColumn, type NavigateResult, type PlanningJob } from './model';
import { backendMessage } from '../../../core/transport/errors';

const NAV_DEBOUNCE_MS = 300;

function stamp(d: Date): string {
  const p = (n: number): string => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

function printReport(html: string): void {
  // 新分頁、Blob URL（不用 document.write）；載入完才列印
  const url = URL.createObjectURL(new Blob([html], { type: 'text/html;charset=utf-8' }));
  const w = window.open(url, '_blank');
  if (w) w.addEventListener('load', () => w.print(), { once: true });
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

function saveCsv(text: string, name: string): void {
  const url = URL.createObjectURL(new Blob(['\ufeff', text], { type: 'text/csv;charset=utf-8' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

export function TradeOffs({ api, base, job, onSubmitted }: { api: ViewerApi; base: string; job: PlanningJob; onSubmitted: () => void }): React.JSX.Element | null {
  const anchors = job.planning?.anchors ?? [];
  const [weights, setWeights] = useState<Record<string, number>>(() => Object.fromEntries(anchors.map((a) => [a.anchor_id, a.anchor_id === 'f0' ? 100 : 0])));
  const [nav, setNav] = useState<NavigateResult | null>(null);
  const [busy, setBusy] = useState(false);
  const key = JSON.stringify(weights);
  const { http } = api;
  useEffect(() => {
    if (anchors.length < 2 || !Object.values(weights).some((v) => v > 0)) return undefined;
    let cancelled = false;
    const timer = window.setTimeout(() => {
      http.postJson<NavigateResult>(`${base}/jobs/${encodeURIComponent(job.job_id)}/navigate`, { weights }).then(
        (r) => !cancelled && setNav(r),
        (e: unknown) => !cancelled && api.commands.setError(t('導航失敗：{msg}', { msg: backendMessage(e) })),
      );
    }, NAV_DEBOUNCE_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
    // key 代表 weights 的內容
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, base, http, job.job_id]);
  const deliverables = (job.planning?.candidates ?? []).filter((c) => c.deliverable);
  const cols: CompareColumn[] = [
    ...deliverables.map((c) => ({ key: c.candidate_id, title: c.label ? t('{id} {label}', { id: c.candidate_id, label: c.label }) : c.candidate_id, evaluation: c.evaluation })),
    ...(nav && anchors.length > 1 ? [{ key: 'nav', title: t('導航點（理想通量）'), evaluation: nav.evaluation }] : []),
  ];
  if (cols.length === 0) return null;
  const rows = compareRows(job.goalset.goals, cols);
  const submit = async (): Promise<void> => {
    setBusy(true);
    try {
      await http.postJson(`${base}/jobs/${encodeURIComponent(job.job_id)}/navigate/deliver`, { weights, name: t('導航點') });
      onSubmitted();
      api.commands.setNotice(t('導航點送去做成可照射計畫（葉片序列、Monte Carlo）'));
    } catch (e) {
      api.commands.setError(t('送出失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="planning-tradeoffs" data-job={job.job_id}>
      <table className="planning-compare">
        <thead>
          <tr>
            <th>{t('條件')}</th>
            {cols.map((c) => (
              <th key={c.key}>{c.title}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map(({ goal, cells }) => {
            const best = bestColumn(goal, cells);
            return (
              <tr key={goal.goal_id} data-role={goal.role}>
                <td title={goal.source || undefined}>
                  {goal.structure} {goalText(goal)}
                  {goal.role === 'constraint' ? ' *' : ''}
                </td>
                {cells.map((r, i) => (
                  <td key={cols[i]!.key} className={`${r?.status ?? ''} ${i === best ? 'best' : ''}`} title={r ? marginText(goal, r) : undefined}>
                    {valueText(goal, r)}
                  </td>
                ))}
              </tr>
            );
          })}
        </tbody>
      </table>
      <p className="muted small">{t('* 硬限制。建議計畫的值用 Monte Carlo 劑量算；導航點是理想通量的 CCCS 劑量（還沒有葉片序列）。')}</p>
      <button type="button" onClick={() => saveCsv(reportCsv(job, cols, stamp(new Date())), `rtgaia-planning-${job.job_id.slice(0, 8)}.csv`)} title={t('條件、每個建議計畫的值與射束 MU：在臨床 TPS 重建條件時對照用')} data-action="planning-report">
        {t('下載報告（CSV）')}
      </button>
      <button type="button" onClick={() => printReport(reportHtml(job, cols, stamp(new Date())))} title={t('開一頁可以列印的報告：用瀏覽器的「列印」存成 PDF')} data-action="planning-report-pdf">
        {t('列印／存成 PDF')}
      </button>
      {anchors.length > 1 && (
        <div className="planning-nav">
          <header className="slab-subheader">{t('在取捨之間調整')}</header>
          {anchors.map((a) => (
            <label key={a.anchor_id} className="slab-row small">
              <span className="planning-nav-label">{a.anchor_id === 'f0' ? t('平衡') : t('偏重 {label}', { label: a.label })}</span>
              <input type="range" min={0} max={100} value={weights[a.anchor_id] ?? 0} onChange={(e) => setWeights((w) => ({ ...w, [a.anchor_id]: Number(e.target.value) }))} data-field="planning-nav-weight" data-anchor={a.anchor_id} />
              <span>{weights[a.anchor_id] ?? 0}</span>
            </label>
          ))}
          <button type="button" className="primary" disabled={busy || !nav} onClick={() => void submit()} data-action="planning-nav-deliver">
            {busy ? t('送出中…') : t('把這一點做成可照射計畫')}
          </button>
        </div>
      )}
    </div>
  );
}
