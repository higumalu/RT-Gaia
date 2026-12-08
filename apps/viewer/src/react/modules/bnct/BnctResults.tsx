/**
 * BNCT（研究用）的計算工作與結果：進度、照射量（由哪一條決定）、每個結構的表（加權劑量、各分量、硼濃度、
 * 不確定度）、照射當天的血硼修正（修正表 ＋ 用量到的血硼只重算後處理）、敏感度、載入劑量、匯出 RTDOSE、報告。
 */

import { useCallback, useEffect, useState } from 'react';

import { joinList, t } from '../../../core/i18n';
import type { ViewerApi } from '../../../core';
import { backendMessage } from '../../../core/transport/errors';
import {
  correctionAt,
  exposureRowText,
  exposureText,
  fmt,
  jobActive,
  jobStatusLine,
  reportHtml,
  sortedStructures,
  tissueLabel,
  type BnctJob,
  type BnctResult,
  type ParameterSet,
} from './model';

const POLL_MS = 2000;

function printReport(html: string): void {
  const url = URL.createObjectURL(new Blob([html], { type: 'text/html;charset=utf-8' }));
  const w = window.open(url, '_blank');
  if (w) w.addEventListener('load', () => w.print(), { once: true });
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

function saveJson(doc: unknown, name: string): void {
  const url = URL.createObjectURL(new Blob([JSON.stringify(doc, null, 1)], { type: 'application/json' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

export function BnctResults({ api, base, reloadKey, parameterSets }: { api: ViewerApi; base: string; reloadKey: number; parameterSets: readonly ParameterSet[] }): React.JSX.Element | null {
  const { http } = api;
  const [jobs, setJobs] = useState<BnctJob[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const reload = useCallback(async () => {
    if (!base) return;
    try {
      setJobs((await http.getJson<{ jobs: BnctJob[] }>(`${base}/bnct/jobs`)).jobs);
    } catch {
      /* 清單只是補充 */
    }
  }, [http, base]);
  useEffect(() => void reload(), [reload, reloadKey]);
  const active = jobs.some(jobActive);
  useEffect(() => {
    if (!active) return undefined;
    const id = window.setInterval(() => void reload(), POLL_MS);
    return () => window.clearInterval(id);
  }, [active, reload]);
  if (!jobs.length) return null;

  const run = async (key: string, f: () => Promise<void>): Promise<void> => {
    setBusy(key);
    try {
      await f();
    } catch (e) {
      api.commands.setError(backendMessage(e));
    } finally {
      setBusy(null);
    }
  };
  const cancel = (j: BnctJob): Promise<void> => run(`cancel:${j.job_id}`, async () => {
    await http.deleteJson(`${base}/bnct/jobs/${encodeURIComponent(j.job_id)}`);
    await reload();
  });

  return (
    <section className="bnct-jobs">
      <header className="slab-subheader">{t('計算')}</header>
      <ul className="planning-jobs">
        {jobs.map((j) => (
          <li key={j.job_id} data-job={j.job_id}>
            <div className="slab-row">
              <strong>{j.summary.name || j.summary.target || j.job_id.slice(-6)}</strong>
              <span className="small">{jobStatusLine(j)}</span>
              {j.summary.demo && <span className="badge experimental">{t('示範射源')}</span>}
              {jobActive(j) && (
                <button type="button" onClick={() => void cancel(j)}>
                  {t('取消')}
                </button>
              )}
            </div>
            {j.status === 'done' && j.bnct && <JobResult api={api} base={base} job={j} result={j.bnct} busy={busy} run={run} reload={reload} parameterSets={parameterSets} />}
          </li>
        ))}
      </ul>
    </section>
  );
}

function JobResult({ api, base, job, result, busy, run, reload, parameterSets }: { api: ViewerApi; base: string; job: BnctJob; result: BnctResult; busy: string | null; run: (key: string, f: () => Promise<void>) => Promise<void>; reload: () => Promise<void>; parameterSets: readonly ParameterSet[] }): React.JSX.Element {
  const { http } = api;
  const url = `${base}/bnct/jobs/${encodeURIComponent(job.job_id)}`;
  const [measured, setMeasured] = useState('');
  const [day, setDay] = useState<BnctResult | null>(null);
  const [full, setFull] = useState<BnctResult | null>(null);
  const [setId, setSetId] = useState('');
  const shown = day ?? result;
  const table = full?.correction_table ?? [];
  const ppm = Number(measured);
  const fromTable = measured && ppm > 0 ? correctionAt(table, ppm) : null;
  const overrides = (): Record<string, unknown> => ({
    ...(measured && ppm > 0 ? { blood_ppm_override: ppm } : {}),
    ...(setId ? { parameter_set_id: setId } : {}),
  });
  const evaluate = (): Promise<void> => run(`eval:${job.job_id}`, async () => {
    const r = await http.postJson<BnctResult>(`${url}/evaluate`, overrides());
    setDay(r);
    setFull(r);
  });
  const loadDose = (): Promise<void> => run(`load:${job.job_id}`, async () => {
    await http.postJson(`${url}/load`, overrides());
    await reload();
    api.commands.setNotice(t('BNCT 的加權劑量與各分量已載入左側「劑量」面板（暫存，只有你看得到）'));
  });
  const exportDose = (component: string): Promise<void> => run(`export:${job.job_id}`, async () => {
    await http.postJson(`${url}/export`, { component, overrides: overrides() });
    api.commands.setNotice(t('RTDOSE 正在產生：完成後在「匯出紀錄」下載'));
  });
  const report = (kind: 'print' | 'json'): Promise<void> => run(`report:${job.job_id}`, async () => {
    const doc = await http.getJson<Parameters<typeof reportHtml>[0]>(`${url}/report`);
    if (kind === 'json') saveJson(doc, `bnct-report-${job.job_id.slice(-6)}.json`);
    else printReport(reportHtml(doc));
  });
  useEffect(() => {
    // 修正表與敏感度不在工作列裡：讀一次完整的後處理（只重算，不重跑輸運）
    let cancelled = false;
    void http.postJson<BnctResult>(`${url}/evaluate`, {}).then((r) => !cancelled && setFull(r), () => undefined);
    return () => {
      cancelled = true;
    };
  }, [http, url]);
  const e = shown.exposure;
  return (
    <div className="planning-candidate bnct-result">
      <p className="small">
        <strong>{exposureText(e)}</strong> · {t('血硼 {ppm} ppm', { ppm: fmt(shown.blood_ppm, 2) })}
        {day && <span className="badge experimental">{t('重算')}</span>}
      </p>
      <p className="muted small">{shown.parameter_label}</p>
      <ul className="small">
        {e.rows.map((r, i) => (
          <li key={i} className={r.met ? 'pass' : 'fail'}>
            {exposureRowText(r)} {r.met ? '✓' : '✗'}
            {r.limiting ? ` (${t('決定照射量')})` : ''}
          </li>
        ))}
      </ul>
      <table className="planning-beams bnct-structure-table">
        <thead>
          <tr>
            <th>{t('結構')}</th>
            <th>{t('組織')}</th>
            <th title="CBE · T/B">CBE·T/B</th>
            <th>Dmax</th>
            <th>Dmean</th>
            <th>D80</th>
            <th title={t('平均加權劑量裡硼的比例')}>{t('硼 %')}</th>
            <th title={t('最大點的相對不確定度（物理 ＋ 硼；括號含 CBE／RBE）')}>u</th>
          </tr>
        </thead>
        <tbody>
          {sortedStructures(shown.structures).map((s) => (
            <tr key={s.structure_id} title={t('最大點 ＝ {cbe}；組織硼 {ppm} ppm', { cbe: s.cbe_fallback ? t('CBE 用一般組織的值') : `CBE ${s.cbe}`, ppm: fmt(s.tissue_ppm, 1) })}>
              <td>{s.name}</td>
              <td>{tissueLabel(s.tissue)}</td>
              <td>
                {fmt(s.cbe, 2)}·{fmt(s.ratio, 2)}
              </td>
              <td>{fmt(s.max_gy_eq, 2)}</td>
              <td>{fmt(s.mean_gy_eq, 2)}</td>
              <td>{fmt(s.d80_gy_eq, 2)}</td>
              <td>{s.boron_share === null ? '–' : fmt(100 * s.boron_share, 0)}</td>
              <td>
                {fmt(100 * s.uncertainty_max, 0)}% ({fmt(100 * s.uncertainty_max_with_biology, 0)}%)
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <p className="muted small">{t('Gy-Eq；CBE·T/B 是硼的加權（組織／血比 × CBE）。')}</p>
      {shown.notes.length > 0 && <p className="small warn">{joinList(shown.notes)}</p>}
      <div className="bnct-sameday">
        <header className="slab-subheader">{t('照射當天的修正')}</header>
        <div className="slab-row">
          <label className="small">
            {t('量到的血硼')} <input type="number" step={0.1} value={measured} onChange={(ev) => setMeasured(ev.target.value)} data-field="bnct-measured-ppm" /> ppm
          </label>
          <select value={setId} onChange={(ev) => setSetId(ev.target.value)} aria-label={t('參數組')}>
            <option value="">{t('參數組：照計畫')}</option>
            {parameterSets.map((p) => (
              <option key={p.set_id} value={p.set_id}>
                {p.name}
              </option>
            ))}
          </select>
          <button type="button" disabled={busy !== null} onClick={() => void evaluate()} data-action="bnct-evaluate" title={t('只重算後處理（不重跑輸運），在整個器官上重找最大值')}>
            {t('重算')}
          </button>
        </div>
        {fromTable && (
          <p className="small">
            {t('修正表：{mu} MU（約 {min} 分鐘）', { mu: fmt(fromTable.monitor, 0), min: fmt(fromTable.minutes, 1) })}
          </p>
        )}
        {table.length > 0 && (
          <details className="small">
            <summary>{t('修正表（血硼每 1 ppm）')}</summary>
            <table className="planning-beams">
              <thead>
                <tr>
                  <th>ppm</th>
                  <th>MU</th>
                  <th>min</th>
                  <th>{t('與計畫比')}</th>
                  <th>{t('決定的結構')}</th>
                </tr>
              </thead>
              <tbody>
                {table.map((r) => (
                  <tr key={r.blood_ppm}>
                    <td>{fmt(r.blood_ppm, 0)}</td>
                    <td>{fmt(r.monitor, 0)}</td>
                    <td>{fmt(r.minutes, 1)}</td>
                    <td>{fmt(r.ratio_to_plan, 3)}</td>
                    <td>{r.limiting ?? '–'}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </details>
        )}
        {full?.sensitivity && (
          <details className="small">
            <summary>{t('敏感度（同一個照射量）')}</summary>
            <ul>
              {full.sensitivity.map((c) => (
                <li key={c.case}>
                  {c.label}: {c.rows.map((r) => `${r.name} ${fmt(r.value_gy_eq, 2)}`).join(', ')}
                </li>
              ))}
            </ul>
          </details>
        )}
      </div>
      <div className="slab-row">
        <button type="button" disabled={busy !== null} onClick={() => void loadDose()} data-action="bnct-load">
          {t('載入劑量')}
        </button>
        <button type="button" disabled={busy !== null} onClick={() => void exportDose('total')} title={t('DoseType EFFECTIVE；模型與參數寫在 DerivationDescription')} data-action="bnct-export">
          {t('匯出 RTDOSE')}
        </button>
        <button type="button" disabled={busy !== null} onClick={() => void report('print')}>
          {t('列印報告')}
        </button>
        <button type="button" disabled={busy !== null} onClick={() => void report('json')}>
          {t('下載報告（JSON）')}
        </button>
        {job.loaded.length > 0 && <span className="muted small">{t('已載入 {n} 份', { n: job.loaded.length })}</span>}
      </div>
    </div>
  );
}
