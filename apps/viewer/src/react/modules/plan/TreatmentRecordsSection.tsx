/**
 * 計畫面板的「照射記錄」（質子 PBS）：參照這份計畫的 RT Ion Beams Treatment Record（機器 log）。
 *
 * 選一份 → 逐 spot 對計畫的分析（位置差、meterset 差、門檻內比例、每個射束與每層的總量、結束狀態、直方圖、超標的 spot；
 * 超標的 spot 可以畫在 BEV 上）→ 用記錄實際照的 spot 重建劑量（質子 GPU Monte Carlo）→ 跟計畫重算比較（γ、DVH）。
 */

import { useCallback, useEffect, useState } from 'react';

import { joinList, t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import type { ViewerPanelProps } from '../../panels/types';
import { isActive, jobStatusText } from './dosecalcModel';
import type { PlanInfo } from './model';
import {
  DEFAULT_METERSET_PCT,
  DEFAULT_POSITION_MM,
  fmtNum,
  fmtSigned,
  highlightOf,
  histogramBars,
  interrupted,
  plannedJobs,
  reasonText,
  reconJobsFor,
  recordLabel,
  setRecordHighlight,
  useRecordHighlight,
  type DeliveryComparison,
  referenceBeamsText,
  type Histogram,
  type RecordAnalysis,
  type RecordJob,
  type RecordsResponse,
  type Stats,
  type TreatmentRecordRow,
} from './treatmentRecordModel';

const POLL_MS = 2000;
const RECON_HISTORIES = 4_000_000;
const SHOWN_FLAGGED = 30;

export function TreatmentRecordsSection({ api, plan }: ViewerPanelProps & { plan: PlanInfo }): React.JSX.Element | null {
  const { studyId } = api.state;
  const { http } = api;
  const [records, setRecords] = useState<readonly TreatmentRecordRow[] | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [positionMm, setPositionMm] = useState(DEFAULT_POSITION_MM);
  const [metersetPct, setMetersetPct] = useState(DEFAULT_METERSET_PCT);
  const [analysis, setAnalysis] = useState<RecordAnalysis | null>(null);
  const [jobs, setJobs] = useState<RecordJob[]>([]);
  const [comparison, setComparison] = useState<Record<string, DeliveryComparison>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const highlight = useRecordHighlight();
  const study = studyId ? encodeURIComponent(studyId) : '';
  const recordsBase = `/studies/${study}/plans/${encodeURIComponent(plan.plan_id)}/records`;
  const dosecalcBase = `/studies/${study}/dosecalc`;

  useEffect(() => {
    if (!studyId) return undefined;
    let cancelled = false;
    http.getJson<RecordsResponse>(recordsBase).then(
      (r) => !cancelled && setRecords(r.records),
      (e) => !cancelled && (setRecords([]), setProblem(backendMessage(e))),
    );
    return () => {
      cancelled = true;
    };
  }, [http, studyId, recordsBase]);
  const reloadJobs = useCallback(async (): Promise<void> => {
    if (!studyId) return;
    try {
      setJobs((await http.getJson<{ jobs: RecordJob[] }>(dosecalcBase)).jobs);
    } catch {
      /* 工作清單讀不到不擋分析 */
    }
  }, [http, studyId, dosecalcBase]);
  useEffect(() => void reloadJobs(), [reloadJobs]);
  const active = jobs.some(isActive);
  useEffect(() => {
    if (!active) return undefined;
    const id = window.setInterval(() => void reloadJobs(), POLL_MS);
    return () => window.clearInterval(id);
  }, [active, reloadJobs]);
  // 換計畫或離開時拿掉 BEV 上的標記
  useEffect(() => () => setRecordHighlight(null), [plan.plan_id]);

  if (!studyId || records === null) return null;
  const analyze = async (id: string): Promise<void> => {
    setSelected(id);
    setBusy('analysis');
    setProblem(null);
    try {
      const a = await http.getJson<RecordAnalysis>(`${recordsBase}/${encodeURIComponent(id)}/analysis?position_mm=${positionMm}&meterset_pct=${metersetPct}`);
      setAnalysis(a);
      if (highlight?.planId === plan.plan_id) setRecordHighlight(highlightOf(plan.plan_id, id, a));
    } catch (e) {
      setAnalysis(null);
      setProblem(backendMessage(e));
    } finally {
      setBusy(null);
    }
  };
  const submit = async (recordId: string | null): Promise<void> => {
    setBusy(recordId ? `recon:${recordId}` : 'planned');
    try {
      await http.postJson(dosecalcBase, {
        plan_sop_uid: plan.sop_instance_uid,
        engine: 'gpu',
        histories: RECON_HISTORIES,
        ...(recordId ? { treatment_record_sop: recordId } : {}),
      });
      await reloadJobs();
    } catch (e) {
      api.commands.setError(t('送出失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const load = async (j: RecordJob): Promise<void> => {
    setBusy(`load:${j.job_id}`);
    try {
      await http.postJson(`${dosecalcBase}/${encodeURIComponent(j.job_id)}/load`, {});
      await reloadJobs();
      api.commands.setNotice(t('結果已載入左側「劑量」面板（暫存，只有你看得到）'));
    } catch (e) {
      api.commands.setError(t('載入結果失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const compare = async (j: RecordJob): Promise<void> => {
    setBusy(`cmp:${j.job_id}`);
    try {
      const r = await http.postJson<DeliveryComparison>(`${dosecalcBase}/${encodeURIComponent(j.job_id)}/delivery-comparison`, {});
      setComparison((cur) => ({ ...cur, [j.job_id]: r }));
    } catch (e) {
      api.commands.setError(t('比較失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const shown = highlight !== null && highlight.planId === plan.plan_id && highlight.recordId === selected;
  const recon = selected ? reconJobsFor(jobs, selected) : [];
  const planned = plannedJobs(jobs, plan.sop_instance_uid);
  const o = analysis?.overall;
  return (
    <section className="plan-records" data-section="treatment-records">
      <header className="slab-subheader">{t('照射記錄（機器 log）')}</header>
      {records.length === 0 ? (
        <p className="muted hint">{t('沒有參照這份計畫的照射記錄（RT Ion Beams Treatment Record）。')}</p>
      ) : (
        <>
          <ul className="plan-record-list">
            {records.map((r) => (
              <li key={r.record_id} data-record={r.record_id} className={r.record_id === selected ? 'selected' : undefined}>
                <label>
                  <input type="radio" name={`record-${plan.plan_id}`} checked={r.record_id === selected} onChange={() => void analyze(r.record_id)} /> {recordLabel(r)}
                </label>{' '}
                <span className="muted small">{t('射束 {list}', { list: r.beam_numbers.join(', ') })}</span>
                {interrupted(r) && <span className="badge warn" title={joinList([...r.termination])}>{t('中斷')}</span>}
                {!r.ion && <span className="badge warn">{t('不是質子記錄')}</span>}
              </li>
            ))}
          </ul>
          <div className="slab-row small">
            <label title={t('spot 位置差的門檻（等中心平面；文獻常用 ±1 mm）')}>
              {t('位置')} ±<input type="number" min={0.1} max={10} step={0.1} value={positionMm} onChange={(e) => setPositionMm(Number(e.target.value) || DEFAULT_POSITION_MM)} style={{ width: '4em' }} /> mm
            </label>{' '}
            <label title={t('每個 spot 的 meterset 差的門檻（文獻常用 ±10 %）')}>
              meterset ±<input type="number" min={0.5} max={100} step={0.5} value={metersetPct} onChange={(e) => setMetersetPct(Number(e.target.value) || DEFAULT_METERSET_PCT)} style={{ width: '4em' }} /> %
            </label>{' '}
            <button type="button" disabled={selected === null || busy !== null} onClick={() => selected && void analyze(selected)} data-action="record-analyze">
              {busy === 'analysis' ? t('分析中…') : t('重新分析')}
            </button>
          </div>
        </>
      )}
      {problem && <p className="warning small">{problem}</p>}
      {analysis && o && selected && (
        <div className="plan-record-analysis" data-verdict={o.verdict}>
          <p className={o.verdict === 'pass' ? 'small' : 'warning small'} data-field="record-summary">
            {o.verdict === 'pass' ? '✓ ' : '⚠ '}
            {t('{matched}／{planned} 個 spot 照到；位置在門檻內 {pos}%、meterset 在門檻內 {mu}%、兩者都在 {both}%；超標 {flagged} 個', {
              matched: o.spots_matched,
              planned: o.spots_planned,
              pos: fmtNum(o.within_position_pct, 1),
              mu: fmtNum(o.within_meterset_pct, 1),
              both: fmtNum(o.within_both_pct, 1),
              flagged: o.flagged,
            })}
            {' · '}
            {t('照出的 meterset 對計畫 {pct}%', { pct: fmtSigned(o.delivered_vs_planned_pct, 2) })}
          </p>
          {analysis.beams_not_recorded.length > 0 && (
            <p className="muted small">{t('這份記錄沒有射束 {list}（不算漏照）', { list: analysis.beams_not_recorded.map((b) => b.name).join(', ') })}</p>
          )}
          <table className="dvh-table plan-record-beams">
            <thead>
              <tr>
                <th>{t('射束')}</th>
                <th title={t('計畫的每次 meterset')}>{t('計畫')}</th>
                <th title={t('記錄的 SpecifiedPrimaryMeterset')}>{t('指定')}</th>
                <th title={t('記錄的 DeliveredPrimaryMeterset')}>{t('照出')}</th>
                <th title={t('照出對計畫')}>Δ%</th>
                <th>{t('層')}</th>
                <th>{t('超標')}</th>
                <th>{t('結束')}</th>
              </tr>
            </thead>
            <tbody>
              {analysis.beams.map((b) => (
                <tr key={b.number} data-beam={b.number}>
                  <td>{b.name}</td>
                  <td>{fmtNum(b.planned_meterset, 1)} {b.unit}</td>
                  <td>{fmtNum(b.specified_meterset, 1)}</td>
                  <td>{fmtNum(b.delivered_meterset ?? b.spot_sum, 1)}</td>
                  <td>{fmtSigned(b.delivered_vs_planned_pct, 2)}</td>
                  <td>{b.layers_delivered}/{b.layers_planned}</td>
                  <td>{b.flagged}</td>
                  <td className={b.termination.some((x) => x.status !== 'NORMAL') ? 'warning' : undefined}>{joinList(b.termination.map((x) => x.status))}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <table className="dvh-table plan-record-stats">
            <thead>
              <tr>
                <th />
                <th>{t('平均')}</th>
                <th>SD</th>
                <th title={t('絕對值的第 95 百分位')}>P95</th>
                <th title={t('絕對值的最大')}>{t('最大')}</th>
              </tr>
            </thead>
            <tbody>
              <StatRow label="dx (mm)" s={o.position.dx} />
              <StatRow label="dy (mm)" s={o.position.dy} />
              <StatRow label="dr (mm)" s={o.position.dr} />
              <StatRow label="meterset (%)" s={o.meterset} />
            </tbody>
          </table>
          <div className="plan-record-hists">
            <Bars title={t('位置差 dr（mm）')} h={analysis.histograms.dr_mm} limit={analysis.criteria.position_mm} />
            <Bars title={t('meterset 差（%）')} h={analysis.histograms.meterset_pct} limit={analysis.criteria.meterset_pct} symmetric />
          </div>
          {analysis.notes.length > 0 && (
            <ul className="muted small">
              {analysis.notes.map((n, i) => (
                <li key={i}>{n}</li>
              ))}
            </ul>
          )}
          {analysis.flagged.length > 0 && (
            <>
              <label className="small" title={t('BEV 上把超標的 spot 圈起來（紅圈是計畫位置、紅點是實際位置；虛線圈是漏照）')}>
                <input type="checkbox" checked={shown} onChange={(e) => setRecordHighlight(e.target.checked ? highlightOf(plan.plan_id, selected, analysis) : null)} data-action="record-bev" /> {t('在 BEV 上標出超標的 spot')}
              </label>
              <table className="dvh-table plan-record-flagged">
                <thead>
                  <tr>
                    <th>{t('射束')}</th>
                    <th>{t('層')}</th>
                    <th>spot</th>
                    <th>dr</th>
                    <th>Δ%</th>
                    <th>{t('原因')}</th>
                  </tr>
                </thead>
                <tbody>
                  {analysis.flagged.slice(0, SHOWN_FLAGGED).map((f, i) => (
                    <tr key={i}>
                      <td>{f.beam}</td>
                      <td>{f.layer + 1}</td>
                      <td>{f.spot === null ? '–' : f.spot + 1}</td>
                      <td>{fmtNum(f.dr, 2)}</td>
                      <td>{fmtSigned(f.diff_pct, 1)}</td>
                      <td>{joinList(f.reasons.map(reasonText))}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {o.flagged > SHOWN_FLAGGED && <p className="muted small">{t('只列前 {n} 個（共 {total} 個）', { n: SHOWN_FLAGGED, total: o.flagged })}</p>}
            </>
          )}
          <div className="slab-row">
            <button type="button" disabled={busy !== null || !plan.sop_instance_uid} onClick={() => void submit(selected)} data-action="record-reconstruct" title={t('用記錄實際照的 spot（位置、meterset、能量）在計畫 CT 上重算劑量（質子 GPU Monte Carlo；分次數照計畫）')}>
              {t('用記錄重建劑量')}
            </button>
            {planned.length === 0 && (
              <button type="button" disabled={busy !== null || !plan.sop_instance_uid} onClick={() => void submit(null)} data-action="record-planned" title={t('同一個引擎與射束模型算計畫本身，比較時當參考')}>
                {t('也算計畫重算')}
              </button>
            )}
          </div>
          {recon.map((j) => {
            const c = comparison[j.job_id] ?? j.delivery_comparison ?? null;
            const g = c?.items.find((i) => i.item === 'gamma');
            return (
              <div key={j.job_id} className="slab-row small" data-job={j.job_id}>
                <span>{jobStatusText(j)}</span>
                {j.status === 'done' && (
                  <>
                    <button type="button" disabled={busy !== null} onClick={() => void load(j)}>
                      {j.loaded.length ? t('再載入一次') : t('載入')}
                    </button>
                    <button type="button" disabled={busy !== null || planned.length === 0} onClick={() => void compare(j)} title={planned.length === 0 ? t('要先有算完的計畫重算') : t('跟最近一個計畫重算比（γ 2%／2 mm、DVH）')}>
                      {t('跟計畫重算比較')}
                    </button>
                  </>
                )}
                {c && (
                  <span className={c.overall === 'pass' ? undefined : 'warning'} data-field="record-comparison">
                    {g?.value != null ? t('γ {label}：{rate}%', { label: g.label ?? '', rate: g.value.toFixed(1) }) : t('γ：沒有可以評估的點')}
                    {referenceBeamsText(c) && ` · ${referenceBeamsText(c)}`}
                  </span>
                )}
              </div>
            );
          })}
        </div>
      )}
    </section>
  );
}

function StatRow({ label, s }: { label: string; s: Stats }): React.JSX.Element {
  return (
    <tr>
      <td>{label}</td>
      <td>{fmtSigned(s.mean, 2)}</td>
      <td>{fmtNum(s.sd, 2)}</td>
      <td>{fmtNum(s.p95_abs, 2)}</td>
      <td>{fmtNum(s.max_abs, 2)}</td>
    </tr>
  );
}

/** 小直方圖（SVG）：門檻畫虛線，超出範圍的放在兩端的格子。 */
function Bars({ title, h, limit, symmetric = false }: { title: string; h: Histogram; limit: number; symmetric?: boolean }): React.JSX.Element {
  const W = 200;
  const H = 60;
  const lo = h.edges[0] ?? 0;
  const hi = h.edges[h.edges.length - 1] ?? 1;
  const xOf = (v: number): number => ((v - lo) / (hi - lo || 1)) * W;
  const lines = (symmetric ? [-limit, limit] : [limit]).filter((v) => v >= lo && v <= hi);
  return (
    <figure className="plan-record-hist">
      <figcaption className="small muted">{title}</figcaption>
      <svg viewBox={`0 0 ${W} ${H + 12}`} width="100%" role="img" aria-label={title}>
        {histogramBars(h).map((b, i) => (
          <rect key={i} x={b.x * W + 0.5} y={H - b.h * H} width={Math.max(0.5, b.w * W - 1)} height={b.h * H} fill="currentColor" opacity={0.6}>
            <title>{`${b.from}–${b.to}: ${b.count}`}</title>
          </rect>
        ))}
        {lines.map((v) => (
          <line key={v} x1={xOf(v)} x2={xOf(v)} y1={0} y2={H} stroke="#ff4d4f" strokeDasharray="3 2" />
        ))}
        <text x={0} y={H + 10} fontSize={8} fill="currentColor">{lo}</text>
        <text x={W} y={H + 10} fontSize={8} fill="currentColor" textAnchor="end">{hi}</text>
      </svg>
      {h.clipped > 0 && <span className="small muted">{t('{n} 個超出範圍（放在兩端）', { n: h.clipped })}</span>}
    </figure>
  );
}
