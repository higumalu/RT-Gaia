/**
 * 計畫面板的「穩健性評估」：擺位誤差 × 射程不確定度的情境在同一個劑量計算工作裡各算一次 → 評估（每個情境的條件、
 * 情境通過率、DVH 帶、EPTN 報告表）→ 逐體素最小／最大、最差情境的劑量可以載入成暫存劑量。
 * 質子有射程情境；光子只有擺位。
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import { t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import type { ViewerPanelProps } from '../../panels/types';
import { plotBox, rgbCss, ticks } from '../dvh/model';
import { engineLabel, historyPresets, isActive, isElectronPlan, jobStatusText, type DosecalcEngine, type DosecalcJob } from './dosecalcModel';
import type { PlanInfo } from './model';
import {
  bandPolygon,
  DEFAULT_SETTINGS,
  goalsSourceText,
  gy,
  HISTORY_FRACTIONS,
  kindLabel,
  METRIC_LABEL,
  passRateText,
  pct,
  PROTON_HISTORY_PRESETS,
  photonEngines,
  reportedValue,
  robustnessBody,
  robustnessJobs,
  SCENARIO_SETS,
  scenarioCount,
  scenarioNoiseText,
  settingsProblem,
  specOf,
  specText,
  worstText,
  type RobustnessReport,
  type RobustnessSettings,
  type ScenarioSet,
} from './robustnessModel';

const POLL_MS = 3000;

export function RobustnessSection({ api, plan }: ViewerPanelProps & { plan: PlanInfo }): React.JSX.Element | null {
  const { studyId } = api.state;
  const { http } = api;
  const proton = plan.technique === 'proton_pbs';
  const electron = isElectronPlan(plan);
  const [open, setOpen] = useState(false);
  const [settings, setSettings] = useState<RobustnessSettings>(DEFAULT_SETTINGS);
  const [engines, setEngines] = useState<DosecalcEngine[] | null>(null);
  const [engine, setEngine] = useState(proton ? 'proton' : '');
  const [histories, setHistories] = useState<number>(proton ? PROTON_HISTORY_PRESETS[1]!.value : 0);
  const [jobs, setJobs] = useState<DosecalcJob[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [reports, setReports] = useState<Record<string, RobustnessReport>>({});
  const base = studyId ? `/studies/${encodeURIComponent(studyId)}/dosecalc` : '';
  const planSop = plan.sop_instance_uid;

  useEffect(() => {
    if (!open || proton || engines) return undefined;
    let cancelled = false;
    http.getJson<{ engines: DosecalcEngine[] }>('/dosecalc/engines').then(
      (r) => {
        if (cancelled) return;
        setEngines(r.engines);
        const pick = photonEngines(r.engines)[0]?.name ?? '';
        setEngine((cur) => cur || pick);
        setHistories((h) => h || historyPresets(pick, electron)[0]!.value);
      },
      () => !cancelled && setEngines([]),
    );
    return () => {
      cancelled = true;
    };
  }, [open, proton, engines, http, electron]);
  const reload = useCallback(async (): Promise<void> => {
    if (!base) return;
    try {
      setJobs((await http.getJson<{ jobs: DosecalcJob[] }>(base)).jobs);
    } catch {
      /* 清單只是補充 */
    }
  }, [http, base]);
  useEffect(() => {
    if (open) void reload();
  }, [open, reload]);
  const mine = robustnessJobs(jobs, planSop);
  const active = mine.some(isActive);
  useEffect(() => {
    if (!open || !active) return undefined;
    const id = window.setInterval(() => void reload(), POLL_MS);
    return () => window.clearInterval(id);
  }, [open, active, reload]);

  if (!planSop || !studyId || electron) return null;
  const chosen = proton ? null : engines?.find((e) => e.name === engine);
  const deterministic = Boolean(chosen?.deterministic || chosen?.test_only);
  const count = scenarioCount(settings, proton);
  const invalid = settingsProblem(settings, proton);
  const set = (patch: Partial<RobustnessSettings>): void => setSettings((s) => ({ ...s, ...patch }));
  const submit = async (): Promise<void> => {
    setBusy('submit');
    setProblem(null);
    try {
      await http.postJson(base, {
        plan_sop_uid: planSop,
        ...(engine ? { engine } : {}),
        grid: 'tps',
        ...(deterministic ? {} : { histories }),
        robustness: robustnessBody(settings, proton, deterministic ? null : histories),
      });
      await reload();
    } catch (e) {
      const message = backendMessage(e);
      setProblem(message);
      api.commands.setError(t('穩健性評估沒有送出：{msg}', { msg: message }));
    } finally {
      setBusy(null);
    }
  };
  const evaluate = async (j: DosecalcJob): Promise<void> => {
    setBusy(`eval:${j.job_id}`);
    try {
      const r = await http.postJson<RobustnessReport>(`${base}/${encodeURIComponent(j.job_id)}/robustness`, {});
      setReports((cur) => ({ ...cur, [j.job_id]: r }));
    } catch (e) {
      api.commands.setError(t('穩健性評估失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const load = async (j: DosecalcJob, kind: 'voxel_min' | 'voxel_max' | 'worst' | 'nominal'): Promise<void> => {
    setBusy(`${kind}:${j.job_id}`);
    try {
      const path = kind === 'nominal' ? `${base}/${encodeURIComponent(j.job_id)}/load` : `${base}/${encodeURIComponent(j.job_id)}/robustness/load`;
      await http.postJson(path, kind === 'nominal' ? {} : { kind });
      api.commands.setNotice(t('已載入左側「劑量」面板（暫存，只有你看得到）'));
      if (kind === 'nominal') await reload();
    } catch (e) {
      api.commands.setError(t('載入失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const histOptions = proton ? PROTON_HISTORY_PRESETS : historyPresets(engine, electron);
  return (
    <section className="plan-robustness" data-section="robustness">
      <header className="slab-subheader">
        <button type="button" className="link" aria-expanded={open} onClick={() => setOpen((o) => !o)} data-action="robustness-toggle">
          {open ? '▾' : '▸'} {t('穩健性評估')}
        </button>
      </header>
      {open && (
        <>
          <p className="muted small">
            {proton
              ? t('擺位誤差（等中心在病人 LPS 移動）與射程不確定度（CT 換出來的密度 ±%）的情境各算一次劑量；報告照 EPTN 共識：靶區看標稱劑量、穩健性看情境通過率、串聯器官看最差情境。')
              : t('擺位誤差（等中心在病人 LPS 移動）的情境各算一次劑量；光子沒有射程情境。報告照 EPTN 共識：靶區看標稱劑量、穩健性看情境通過率、串聯器官看最差情境。')}
          </p>
          <div className="slab-row plan-robustness-form">
            <label className="small" title={t('等中心往六個軸向（可加八個對角）各移這麼多')}>
              {t('擺位 ±')}
              <input type="number" min={0} max={20} step={0.5} value={settings.setupMm} onChange={(e) => set({ setupMm: Number(e.target.value) })} data-field="robustness-setup" style={{ width: '4em' }} /> mm
            </label>
            {proton && (
              <label className="small" title={t('CT 換出來的密度（阻擋本領）×(1 ± 這個比例)：所有射束一起；材料覆寫與 range shifter 不變')}>
                {t('射程 ±')}
                <input type="number" min={0} max={10} step={0.1} value={settings.rangePct} onChange={(e) => set({ rangePct: Number(e.target.value) })} data-field="robustness-range" style={{ width: '4em' }} /> %
              </label>
            )}
            <select value={settings.scenarios} onChange={(e) => set({ scenarios: e.target.value as ScenarioSet })} aria-label={t('情境組合')} data-field="robustness-scenarios">
              {SCENARIO_SETS.map((s) => (
                <option key={s.value} value={s.value} title={t(s.title)}>
                  {t(s.label)}
                </option>
              ))}
            </select>
            <label className="small" title={t('再加八個對角方向（長度一樣），像荷蘭協定的 14 個方向')}>
              <input type="checkbox" checked={settings.diagonals} onChange={(e) => set({ diagonals: e.target.checked })} data-field="robustness-diagonals" /> {t('含對角')}
            </label>
            {!proton && engines && (
              <select value={engine} onChange={(e) => setEngine(e.target.value)} aria-label={t('引擎')} data-field="robustness-engine">
                {photonEngines(engines).map((e) => (
                  <option key={e.name} value={e.name}>
                    {engineLabel(e.name)}
                  </option>
                ))}
              </select>
            )}
            {!deterministic && (
              <>
                <select value={histories} onChange={(e) => setHistories(Number(e.target.value))} aria-label={t('標稱的統計量')} data-field="robustness-histories">
                  {histOptions.map((h) => (
                    <option key={h.value} value={h.value}>
                      {t(h.label)}
                    </option>
                  ))}
                </select>
                <select value={settings.historyFraction} onChange={(e) => set({ historyFraction: Number(e.target.value) })} aria-label={t('情境的統計量')} data-field="robustness-fraction" title={t('情境用較少的歷史數；用同一串亂數對標稱做差，雜訊比單獨一份小')}>
                  {HISTORY_FRACTIONS.map((h) => (
                    <option key={h.value} value={h.value}>
                      {t(h.label)}
                    </option>
                  ))}
                </select>
              </>
            )}
            <button type="button" className="primary" disabled={busy !== null || invalid !== null || (!proton && !engine)} onClick={() => void submit()} data-action="robustness-submit" title={invalid ?? undefined}>
              {busy === 'submit' ? t('準備中…') : t('算 {n} 個情境', { n: count })}
            </button>
          </div>
          {(invalid || problem) && <p className="warning small">{invalid ?? problem}</p>}
          {mine.length > 0 && (
            <ul className="plan-robustness-jobs">
              {mine.map((j) => {
                const spec = specOf(j);
                const rep = reports[j.job_id];
                return (
                  <li key={j.job_id} data-job={j.job_id} data-status={j.status}>
                    <div className="dosecalc-job-head">
                      <span>{engineLabel(j.summary.engine)}</span>
                      <span className="muted small">{j.requested_at.slice(5, 16).replace('T', ' ')}</span>
                      <span className="small dosecalc-status">{jobStatusText(j)}</span>
                    </div>
                    {spec && <p className="muted small">{specText(spec)}</p>}
                    {isActive(j) && <progress max={100} value={j.percent} />}
                    {j.status === 'done' && (
                      <div className="buttons small">
                        <button type="button" className="primary" disabled={busy !== null} onClick={() => void evaluate(j)} data-action="robustness-evaluate" title={t('條件：病例裡最近的條件組；沒有就用預設（靶區 D98 ≥ 95%、D2 ≤ 107% 處方）')}>
                          {busy === `eval:${j.job_id}` ? t('計算中…') : rep ? t('重新評估') : t('評估')}
                        </button>
                        {j.loaded.length === 0 && (
                          <button type="button" disabled={busy !== null} onClick={() => void load(j, 'nominal')} data-action="robustness-load-nominal">
                            {t('載入標稱劑量')}
                          </button>
                        )}
                        <button type="button" disabled={busy !== null} onClick={() => void load(j, 'voxel_min')} data-action="robustness-load-min" title={t('每個體素取所有情境裡最低的劑量（看 CTV 覆蓋）')}>
                          {t('逐體素最小')}
                        </button>
                        <button type="button" disabled={busy !== null} onClick={() => void load(j, 'voxel_max')} data-action="robustness-load-max" title={t('每個體素取所有情境裡最高的劑量（看熱點與串聯器官）')}>
                          {t('逐體素最大')}
                        </button>
                        {rep?.worst_scenario && (
                          <button type="button" disabled={busy !== null} onClick={() => void load(j, 'worst')} data-action="robustness-load-worst">
                            {t('最差情境')}
                          </button>
                        )}
                      </div>
                    )}
                    {rep && <RobustnessReportView report={rep} />}
                  </li>
                );
              })}
            </ul>
          )}
        </>
      )}
    </section>
  );
}

function RobustnessReportView({ report }: { report: RobustnessReport }): React.JSX.Element {
  const noise = scenarioNoiseText(report);
  return (
    <div className="plan-robustness-report" data-pass-rate={report.pass_rate.rate ?? ''}>
      <p className="small" data-field="robustness-pass-rate">
        <strong>{passRateText(report.pass_rate)}</strong> · {goalsSourceText(report.goals_source)}
      </p>
      <p className="small">{worstText(report)}</p>
      {noise && <p className="muted small">{noise}</p>}
      {report.goals.length > 0 && (
        <div className="plan-beams-wrap">
          <table className="dvh-table robustness-goals">
            <thead>
              <tr>
                <th>{t('條件')}</th>
                <th title={t('靶區與一般器官看標稱劑量；串聯器官看最差情境（EPTN）')}>{t('報告值')}</th>
                <th title={t('≥ 的條件用逐體素最小、≤ 的用逐體素最大')}>{t('逐體素')}</th>
                <th>{t('通過率')}</th>
              </tr>
            </thead>
            <tbody>
              {report.goals.map((g) => {
                const shown = g.report_on === 'worst' ? g.worst : g.nominal;
                return (
                  <tr key={g.goal_id} data-goal={g.goal_id} className={shown?.status === 'fail' ? 'warning' : undefined}>
                    <td title={g.role === 'constraint' ? t('硬限制') : t('目標')}>{g.label}</td>
                    <td>
                      {gy(shown?.value ?? null)} {g.report_on === 'worst' ? <span className="muted">{t('（最差 #{i}）', { i: g.worst?.scenario ?? '–' })}</span> : null}
                    </td>
                    <td className={g.voxel_wise.status === 'fail' ? 'warning' : undefined} title={g.voxel_wise.noise_limited ? t('沒達成、但差距在 Monte Carlo 雜訊造成的偏差（約 {b} Gy）以內：多算一些歷史數再看', { b: (g.voxel_wise.bias_gy ?? 0).toFixed(2) }) : undefined}>{gy(g.voxel_wise.value)}{g.voxel_wise.noise_limited ? ' ≈' : ''}</td>
                    <td>
                      {g.passed}/{g.evaluated} ({pct(g.rate)})
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      <div className="plan-beams-wrap">
        <table className="dvh-table robustness-table">
          <thead>
            <tr>
              <th>{t('結構')}</th>
              <th>{t('指標')}</th>
              <th title={t('靶區與一般器官：標稱；串聯器官：最差情境')}>{t('報告值')}</th>
              <th>{t('情境範圍')}</th>
              <th>{t('逐體素')}</th>
            </tr>
          </thead>
          <tbody>
            {report.table.flatMap((row) =>
              row.metrics.map((m, i) => (
                <tr key={`${row.structure_id}-${m.metric}`} data-structure={row.structure_id}>
                  {i === 0 && (
                    <td rowSpan={row.metrics.length} title={kindLabel(row.kind)}>
                      {row.name}
                      <div className="muted small">
                        {kindLabel(row.kind)}
                        {row.pass_rate ? ` · ${pct(row.pass_rate.rate)}` : ''}
                      </div>
                    </td>
                  )}
                  <td>{METRIC_LABEL[m.metric]}</td>
                  <td>{gy(reportedValue(row, m))}</td>
                  <td>
                    {m.worst !== null && m.nominal !== null ? `${gy(Math.min(m.worst, m.nominal))}–${gy(Math.max(m.worst, m.nominal))}` : '–'}
                  </td>
                  <td title={m.voxel_dose === 'min' ? t('逐體素最小') : t('逐體素最大')}>
                    {gy(m.voxel_wise)} {m.voxel_dose === 'min' ? '↓' : '↑'}
                  </td>
                </tr>
              )),
            )}
          </tbody>
        </table>
      </div>
      <BandChart report={report} />
    </div>
  );
}

function BandChart({ report }: { report: RobustnessReport }): React.JSX.Element {
  const ref = useRef<HTMLCanvasElement | null>(null);
  const edges = report.dvh.edges_gy;
  const xMax = edges.length ? edges[edges.length - 1]! : 0;
  useEffect(() => {
    const canvas = ref.current;
    const ctx = canvas?.getContext('2d');
    if (!canvas || !ctx) return;
    const dpr = window.devicePixelRatio || 1;
    const w = canvas.clientWidth || 300;
    const h = canvas.clientHeight || 200;
    canvas.width = Math.round(w * dpr);
    canvas.height = Math.round(h * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);
    const box = plotBox(w, h);
    ctx.strokeStyle = '#3a3f47';
    ctx.fillStyle = '#9aa0a6';
    ctx.font = '10px system-ui, sans-serif';
    ctx.lineWidth = 1;
    for (const v of ticks(xMax)) {
      const x = box.left + (xMax > 0 ? v / xMax : 0) * box.width;
      ctx.beginPath();
      ctx.moveTo(x, box.top);
      ctx.lineTo(x, box.top + box.height);
      ctx.stroke();
      ctx.fillText(String(v), x - 6, box.top + box.height + 12);
    }
    for (const v of [0, 50, 100]) {
      const y = box.top + (1 - v / 100) * box.height;
      ctx.beginPath();
      ctx.moveTo(box.left, y);
      ctx.lineTo(box.left + box.width, y);
      ctx.stroke();
      ctx.fillText(`${v}%`, 4, y + 3);
    }
    for (const s of report.dvh.structures) {
      const color = rgbCss(s.color_rgb ?? [200, 200, 200]);
      const poly = bandPolygon(edges, s.min, s.max, xMax, box);
      ctx.globalAlpha = 0.25;
      ctx.fillStyle = color;
      ctx.beginPath();
      poly.forEach(([x, y], i) => (i === 0 ? ctx.moveTo(x, y) : ctx.lineTo(x, y)));
      ctx.closePath();
      ctx.fill();
      ctx.globalAlpha = 1;
      ctx.strokeStyle = color;
      ctx.lineWidth = 1.5;
      const line = (vals: readonly number[], dash: number[]): void => {
        ctx.setLineDash(dash);
        ctx.beginPath();
        vals.forEach((v, i) => {
          const x = box.left + (xMax > 0 ? edges[i]! / xMax : 0) * box.width;
          const y = box.top + (1 - v / 100) * box.height;
          if (i === 0) ctx.moveTo(x, y);
          else ctx.lineTo(x, y);
        });
        ctx.stroke();
      };
      line(s.nominal, []);
      if (s.worst) line(s.worst, [4, 3]);
      ctx.setLineDash([]);
    }
  }, [report, edges, xMax]);
  return (
    <figure className="robustness-band">
      <canvas ref={ref} style={{ width: '100%', height: 200 }} aria-label={t('DVH 帶：每個結構在所有情境裡的範圍（實線 ＝ 標稱、虛線 ＝ 最差情境）')} />
      <figcaption className="muted small">
        {t('DVH 帶：每個結構在所有情境裡的範圍（實線 ＝ 標稱、虛線 ＝ 最差情境）')}{' '}
        {report.dvh.structures.map((s) => (
          <span key={s.structure_id} style={{ color: rgbCss(s.color_rgb ?? [200, 200, 200]), marginRight: 6 }}>
            ■ {s.name}
          </span>
        ))}
      </figcaption>
    </figure>
  );
}
