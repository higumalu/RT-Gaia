/**
 * 逆向計畫的「最佳化」區塊：情境（射束方向、等中心、計算網格、子射束、平滑、正常組織項）→ 送出（伺服器的 worker 用
 * GPU CCCS 算）→ 進度 → 候選計畫（評估、做不到的報告、載入劑量）。
 *
 * 這一版產出的是理想通量（還沒有葉片序列，不能照射）；劑量載回成暫存劑量，可以跟臨床計畫的劑量一起看 DVH、評估條件。
 */

import { useCallback, useEffect, useState } from 'react';

import { BeamPlacement } from './BeamPlacement';
import { ImptOptions } from './ImptOptions';
import { TradeOffs } from './TradeOffs';
import { joinClauses, msg, t } from '../../../core/i18n';
import type { ViewerApi } from '../../../core';
import {
  ARC_PRESETS,
  BEAMLET_CHOICES,
  CALC_SPACING_CHOICES,
  checkLines,
  DEFAULT_SCENARIO,
  deliverableLines,
  doseScaleLine,
  feasibilityLines,
  jobActive,
  jobStatusLine,
  machineLabel,
  robustnessLines,
  PLANNING_MODULE_ID,
  SMOOTHING_CHOICES,
  summaryText,
  techniqueKey,
  usesArcs,
  isConformal,
  isElectron,
  isImpt,
  CUTOUT_MARGIN_CHOICES,
  RX_ISODOSE_CHOICES,
  FIF_CHOICES,
  CONFORMAL_MARGIN_CHOICES,
  ARC_SECTOR_CHOICES,
  fifKey,
  withTechnique,
  type GoalSet,
  type PlanningContext,
  type PlanningJob,
  type PlanningModuleState,
  type Scenario,
  type ScenarioArc,
} from './model';
import { backendMessage } from '../../../core/transport/errors';
import { overrideNotes } from '../plan/dosecalcModel';

const POLL_MS = 2000;


const MU_LEVELS = [msg('MU 效率：關'), msg('MU 效率：標準'), msg('MU 效率：強')];
export function OptimizeSection({ api, ctx, draft }: { api: ViewerApi; ctx: PlanningContext | null; draft: GoalSet }): React.JSX.Element {
  const { http } = api;
  const { studyId } = api.state;
  const base = studyId ? `/studies/${encodeURIComponent(studyId)}/planning` : '';
  const st = (api.state.modules[PLANNING_MODULE_ID] as PlanningModuleState | undefined) ?? {};
  const scenario = st.scenario ?? { ...DEFAULT_SCENARIO, plan_sop_uid: ctx?.plans[0]?.plan_sop_uid ?? '' };
  const setScenario = (s: Scenario): void => api.commands.setModuleState(PLANNING_MODULE_ID, { scenario: s });
  const [jobs, setJobs] = useState<PlanningJob[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [name, setName] = useState('');

  const reload = useCallback(async () => {
    if (!base) return;
    try {
      setJobs((await http.getJson<{ jobs: PlanningJob[] }>(`${base}/jobs`)).jobs);
    } catch {
      /* 清單只是補充 */
    }
  }, [http, base]);
  useEffect(() => void reload(), [reload]);
  const active = jobs.some(jobActive);
  useEffect(() => {
    if (!active) return undefined;
    const id = window.setInterval(() => void reload(), POLL_MS);
    return () => window.clearInterval(id);
  }, [active, reload]);

  const arcs = scenario.arcs ?? [];
  const setArc = (i: number, patch: Partial<ScenarioArc>): void => setScenario({ ...scenario, arcs: arcs.map((a, k) => (k === i ? { ...a, ...patch } : a)) });
  const submit = async (): Promise<void> => {
    if (!base) return;
    setBusy('submit');
    try {
      // 送的是畫面上的條件組（含還沒存檔的修改）；工作會記下當時的條件組
      const goalset = { template_id: draft.template_id, fractions: draft.fractions, prescription: draft.prescription, goals: draft.goals };
      await http.postJson(`${base}/jobs`, { name, scenario, goalset });
      await reload();
    } catch (e) {
      api.commands.setError(t('最佳化沒有送出：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const load = async (j: PlanningJob, cid: string): Promise<void> => {
    setBusy(`${j.job_id}:${cid}`);
    try {
      await http.postJson(`${base}/jobs/${encodeURIComponent(j.job_id)}/candidates/${encodeURIComponent(cid)}/load`, {});
      await reload();
      api.commands.setNotice(t('建議計畫的劑量已載入左側「劑量」面板（暫存，只有你看得到）'));
    } catch (e) {
      api.commands.setError(t('載入失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const save = async (j: PlanningJob, cid: string, purpose: 'download' | 'library'): Promise<void> => {
    setBusy(`save:${j.job_id}:${cid}`);
    try {
      const r = await http.postJson<{ job_id: string; plan_label: string; structure_set_job_id?: string }>(`${base}/jobs/${encodeURIComponent(j.job_id)}/candidates/${encodeURIComponent(cid)}/save`, { purpose });
      const main = purpose === 'library' ? t('建議計畫 {label} 送去存入資料庫（實驗用、未核可）：完成後在資料頁看得到', { label: r.plan_label }) : t('建議計畫 {label} 的 RTPLAN 正在產生：完成後在「匯出紀錄」下載', { label: r.plan_label });
      // 計畫一定要參照 RTSTRUCT：條件用的結構不是同一套匯入的 → 伺服器另外匯出一份
      api.commands.setNotice(r.structure_set_job_id ? joinClauses([main, t('計畫參照的結構另外匯出成一份 RTSTRUCT')]) : main);
    } catch (e) {
      api.commands.setError(t('存成 RTPLAN 失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const cancel = async (j: PlanningJob): Promise<void> => {
    try {
      await http.deleteJson(`${base}/jobs/${encodeURIComponent(j.job_id)}`);
      await reload();
    } catch (e) {
      api.commands.setError(t('取消失敗：{msg}', { msg: backendMessage(e) }));
    }
  };
  const ready = draft.goals.some((g) => g.structure_id) && draft.prescription.some((p) => p.dose_gy);
  const opts = scenario.options;
  return (
    <section className="planning-optimize">
      <header className="slab-subheader">{t('最佳化')}</header>
      <div className="slab-row">
        <select value={techniqueKey(scenario)} onChange={(e) => setScenario(withTechnique(scenario, e.target.value))} aria-label={t('技術')} data-field="planning-technique">
          <option value="imrt">{t('IMRT（固定角度、step-and-shoot）')}</option>
          <option value="imrt-sw">{t('IMRT（固定角度、sliding window）')}</option>
          <option value="vmat">{t('VMAT（弧）')}</option>
          <option value="3dcrt">{t('3D 順形（固定角度、field-in-field）')}</option>
          <option value="dca">{t('順形弧（DCA）')}</option>
          <option value="electron">{t('電子（正向計畫）')}</option>
          <option value="impt">{t('IMPT（質子 PBS，研究用）')}</option>
        </select>
        {isElectron(scenario) && (
          <>
            <select value={opts.cutout_margin_mm ?? 10} onChange={(e) => setScenario({ ...scenario, options: { ...opts, cutout_margin_mm: Number(e.target.value) } })} aria-label={t('cutout 的邊距')} data-field="planning-cutout-margin" title={t('cutout 開到 target 投影（等中心平面）外面多少：電子的高劑量線在深處會往內縮，通常留 1–2 cm')}>
              {CUTOUT_MARGIN_CHOICES.map((v) => (
                <option key={v} value={v}>
                  {t('cutout 邊距 {mm} mm', { mm: v })}
                </option>
              ))}
            </select>
            <select value={opts.rx_isodose ?? 0.9} onChange={(e) => setScenario({ ...scenario, options: { ...opts, rx_isodose: Number(e.target.value) } })} aria-label={t('處方等劑量線')} data-field="planning-rx-isodose" title={t('MU 讓最大劑量 ＝ 處方 ÷ 這個比例')}>
              {RX_ISODOSE_CHOICES.map((v) => (
                <option key={v} value={v}>
                  {t('處方到 {p}% 等劑量線', { p: Math.round(v * 100) })}
                </option>
              ))}
            </select>
            <label className="small" title={t('機架每 5° 試一次，挑 target 最深處最淺的方向（盡量垂直皮膚）')}>
              <input type="checkbox" checked={opts.auto_gantry ?? true} onChange={(e) => setScenario({ ...scenario, options: { ...opts, auto_gantry: e.target.checked } })} data-field="planning-auto-gantry" /> {t('自動選機架角')}
            </label>
          </>
        )}
        {techniqueKey(scenario) === 'imrt-sw' && (
          <select value={opts.leaf_speed_mm_s ?? 25} onChange={(e) => setScenario({ ...scenario, options: { ...opts, leaf_speed_mm_s: Number(e.target.value) } })} aria-label={t('葉片最快的速度')} data-field="planning-leaf-speed-sw" title={t('葉片軌跡用的最快速度（最大劑量率時）：越慢 MU 越多')}>
            {[20, 25, 30].map((v) => (
              <option key={v} value={v}>
                {t('葉片 ≤ {v} mm/s', { v })}
              </option>
            ))}
          </select>
        )}
        {isConformal(scenario) && (
          <select value={opts.conformal_margin_mm ?? 7} onChange={(e) => setScenario({ ...scenario, options: { ...opts, conformal_margin_mm: Number(e.target.value) } })} aria-label={t('順形開口的邊距')} data-field="planning-conformal-margin" title={t('葉片開到 target 投影外面多少（含半影）')}>
            {CONFORMAL_MARGIN_CHOICES.map((v) => (
              <option key={v} value={v}>
                {t('開口邊距 {mm} mm', { mm: v })}
              </option>
            ))}
          </select>
        )}
        {scenario.technique === '3dcrt' && (
          <select value={fifKey(opts.fif_levels)} onChange={(e) => setScenario({ ...scenario, options: { ...opts, fif_levels: FIF_CHOICES.find((c) => c.key === e.target.value)?.levels ?? [] } })} aria-label={t('field-in-field')} data-field="planning-fif" title={t('劑量超過處方這個倍數的地方投影到每個射束，擋掉那一段當成子野，再一起最佳化 MU')}>
            {FIF_CHOICES.map((c) => (
              <option key={c.key} value={c.key}>
                {t(c.label)}
              </option>
            ))}
          </select>
        )}
      </div>
      {isConformal(scenario) && <p className="muted small">{t('3D 順形與順形弧：開口照 target 的投影（不調變），只最佳化每個開口或每條弧的 MU；劑量用 Monte Carlo 判定。')}</p>}
      {isElectron(scenario) && <p className="muted small">{t('電子：中心軸穿過 target 的中心、等中心放在皮膚（SSD 100）；能量挑 R90 涵蓋 target 最深處的最低能量、cutout 是 target 的投影加邊距、施源器挑裝得下的最小的；劑量用 Monte Carlo 算（示範電子模型）。要 bolus 的話先畫 BOLUS 結構並設密度覆寫。')}</p>}
      {isImpt(scenario) && <ImptOptions scenario={scenario} setScenario={setScenario} />}
      {!isConformal(scenario) && !isElectron(scenario) && !isImpt(scenario) && <p className="muted small">{t('產出理想通量（這組方向能做到多好）與可照射的建議計畫（IMRT 是 step-and-shoot 或 sliding window、VMAT 是弧；劑量用 Monte Carlo 算、最佳化時已修正 CCCS 的誤差）。')}</p>}
      {!isElectron(scenario) && (
      <div className="slab-row">
        <select value={scenario.plan_sop_uid} onChange={(e) => setScenario({ ...scenario, plan_sop_uid: e.target.value, isocenter: e.target.value ? scenario.isocenter : 'target' })} aria-label={t('射束方向的來源')} data-field="planning-plan">
          <option value="">{t('不參考臨床計畫')}</option>
          {(ctx?.plans ?? []).map((p) => (
            <option key={p.plan_sop_uid} value={p.plan_sop_uid}>
              {t('參考臨床計畫 {label}', { label: p.label })}
            </option>
          ))}
        </select>
        {!isImpt(scenario) && (
        <select value={scenario.machine?.beam_model_id ?? ''} onChange={(e) => setScenario({ ...scenario, machine: e.target.value ? { beam_model_id: e.target.value } : {} })} aria-label={t('機型（射束模型）')} data-field="planning-machine" title={t('建議計畫用哪個射束模型：能量、模式、MLC（單層或雙層）照模型的；臨床計畫只提供方向與等中心')}>
          <option value="">{scenario.plan_sop_uid ? t('機型：照臨床計畫') : t('機型：預設（6 MV）')}</option>
          {(ctx?.machines ?? []).map((m) => (
            <option key={m.model_id} value={m.model_id}>
              {machineLabel(m)}
            </option>
          ))}
        </select>
        )}
        <select value={scenario.isocenter} onChange={(e) => setScenario({ ...scenario, isocenter: e.target.value as Scenario['isocenter'] })} aria-label={t('等中心')} data-field="planning-isocenter">
          <option value="plan" disabled={!scenario.plan_sop_uid}>
            {t('等中心：臨床計畫的')}
          </option>
          <option value="target">{t('等中心：最高處方 target 的中心')}</option>
        </select>
      </div>
      )}
      {usesArcs(scenario) && (
        <>
          <div className="slab-row">
            <span className="muted small">{arcs.length ? t('{n} 條弧', { n: arcs.length }) : scenario.plan_sop_uid ? t('弧：照臨床計畫（沒有弧就用兩條全弧）') : t('弧：兩條全弧')}</span>
            {ARC_PRESETS.map((p) => (
              <button key={p.key} type="button" onClick={() => setScenario({ ...scenario, arcs: p.arcs })} data-action={`planning-arcs-${p.key}`}>
                {t(p.label)}
              </button>
            ))}
          </div>
          {arcs.length > 0 && (
            <table className="planning-beams">
              <thead>
                <tr>
                  <th>{t('名稱')}</th>
                  <th>{t('起')}</th>
                  <th>{t('止')}</th>
                  <th>{t('方向')}</th>
                  <th>{t('准直器')}</th>
                  <th>{t('床')}</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {arcs.map((a, i) => (
                  <tr key={i} data-arc={i}>
                    <td>
                      <input type="text" value={a.name} onChange={(e) => setArc(i, { name: e.target.value })} aria-label={t('弧的名稱')} />
                    </td>
                    {(['start_deg', 'stop_deg'] as const).map((k) => (
                      <td key={k}>
                        <input type="number" step={1} value={a[k]} onChange={(e) => setArc(i, { [k]: Number(e.target.value) })} aria-label={k} data-field={`planning-arc-${k}`} />
                      </td>
                    ))}
                    <td>
                      <select value={a.direction} onChange={(e) => setArc(i, { direction: e.target.value as ScenarioArc['direction'] })} aria-label={t('方向')}>
                        <option value="cw">{t('順時針')}</option>
                        <option value="ccw">{t('逆時針')}</option>
                      </select>
                    </td>
                    {(['collimator_deg', 'couch_deg'] as const).map((k) => (
                      <td key={k}>
                        <input type="number" step={1} value={a[k]} onChange={(e) => setArc(i, { [k]: Number(e.target.value) })} aria-label={k} />
                      </td>
                    ))}
                    <td>
                      <button type="button" onClick={() => setScenario({ ...scenario, arcs: arcs.filter((_, k) => k !== i) })} aria-label={t('刪除')}>
                        ×
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {scenario.technique === 'dca' && (
            <div className="slab-row">
              <select value={opts.cp_step_deg ?? 2} onChange={(e) => setScenario({ ...scenario, options: { ...opts, cp_step_deg: Number(e.target.value) } })} aria-label={t('控制點間隔')} data-field="planning-cp-step">
                {[2, 4].map((v) => (
                  <option key={v} value={v}>
                    {t('控制點每 {deg}°', { deg: v })}
                  </option>
                ))}
              </select>
              <select value={opts.arc_sector_deg ?? 0} onChange={(e) => setScenario({ ...scenario, options: { ...opts, arc_sector_deg: Number(e.target.value) } })} aria-label={t('順形弧的 MU')} data-field="planning-arc-sector" title={t('整條弧一個 MU（機架等速、劑量率固定），或切成扇區各自最佳化 MU（劑量率隨角度變）')}>
                {ARC_SECTOR_CHOICES.map((c) => (
                  <option key={c.value} value={c.value}>
                    {t(c.label)}
                  </option>
                ))}
              </select>
            </div>
          )}
          {scenario.technique === 'vmat' && (
          <div className="slab-row">
            <select value={opts.max_leaf_mm_per_deg ?? 5} onChange={(e) => setScenario({ ...scenario, options: { ...opts, max_leaf_mm_per_deg: Number(e.target.value) } })} aria-label={t('每度的葉片移動上限')} data-field="planning-leaf-speed" title={t('相鄰控制點之間葉片移動的上限：越大調變越多、照射越久')}>
              {[3, 5, 10].map((v) => (
                <option key={v} value={v}>
                  {t('葉片每度 ≤ {mm} mm', { mm: v })}
                </option>
              ))}
            </select>
            <label className="small" title={t('每個控制點的 jaw 跟著那一刻葉片開口的外框走：關著的葉片縫與穿透大多擋在 jaw 後面')}>
              <input type="checkbox" checked={opts.jaw_tracking ?? true} onChange={(e) => setScenario({ ...scenario, options: { ...opts, jaw_tracking: e.target.checked } })} data-field="planning-jaw-tracking" /> {t('jaw tracking')}
            </label>
            <label className="small" title={t('每段 MU 不超過機器每度 MU 的上限（最大劑量率 ÷ 最慢的機架）：MU 不會集中在少數幾個控制點，照射時機架不必放慢')}>
              <input type="checkbox" checked={opts.cap_mu_per_deg ?? true} onChange={(e) => setScenario({ ...scenario, options: { ...opts, cap_mu_per_deg: e.target.checked } })} data-field="planning-cap-mu" /> {t('限制每度 MU')}
            </label>
            <select value={opts.vmat_sequencing ?? 'sweep'} onChange={(e) => setScenario({ ...scenario, options: { ...opts, vmat_sequencing: e.target.value as 'sweep' | 'aperture' } })} aria-label={t('弧的葉片序列')} data-field="planning-vmat-sequencing" title={t('sweep：把理想通量切成階梯；照梯度長開口：每個控制點直接放最划算的開口，開口較大、MU 較少')}>
              <option value="sweep">{t('序列：sweep')}</option>
              <option value="aperture">{t('序列：照梯度長開口')}</option>
            </select>
            <select value={opts.dao_sector_deg ?? 20} onChange={(e) => setScenario({ ...scenario, options: { ...opts, dao_sector_deg: Number(e.target.value) } })} aria-label={t('開口最佳化的扇區')} data-field="planning-dao-sector" title={t('開口最佳化時每一段開口的劑量用多近角度的子射束算：越細越準、越久')}>
              {[10, 20, 40].map((v) => (
                <option key={v} value={v}>
                  {t('開口最佳化每 {deg}°', { deg: v })}
                </option>
              ))}
            </select>
            <select value={opts.cp_step_deg ?? 2} onChange={(e) => setScenario({ ...scenario, options: { ...opts, cp_step_deg: Number(e.target.value) } })} aria-label={t('控制點間隔')} data-field="planning-cp-step">
              {[2, 4].map((v) => (
                <option key={v} value={v}>
                  {t('控制點每 {deg}°', { deg: v })}
                </option>
              ))}
            </select>
          </div>
          )}
        </>
      )}
      <BeamPlacement api={api} scenario={scenario} setScenario={setScenario} draft={draft} />
      <div className="slab-row">
        <select value={opts.calc_spacing_mm} onChange={(e) => setScenario({ ...scenario, options: { ...opts, calc_spacing_mm: Number(e.target.value) } })} aria-label={t('計算網格')} data-field="planning-spacing">
          {CALC_SPACING_CHOICES.map((v) => (
            <option key={v} value={v}>
              {t('計算網格 {mm} mm', { mm: v })}
            </option>
          ))}
        </select>
        {!isConformal(scenario) && !isElectron(scenario) && !isImpt(scenario) && (
        <>
        <select value={opts.beamlet_mm ?? 5} onChange={(e) => setScenario({ ...scenario, options: { ...opts, beamlet_mm: Number(e.target.value) } })} aria-label={t('子射束寬度')} data-field="planning-beamlet">
          {BEAMLET_CHOICES.map((v) => (
            <option key={v} value={v}>
              {t('子射束 {mm} mm', { mm: v })}
            </option>
          ))}
        </select>
        <select value={opts.smoothing ?? 0} onChange={(e) => setScenario({ ...scenario, options: { ...opts, smoothing: Number(e.target.value) } })} aria-label={t('通量平滑')} data-field="planning-smoothing">
          {SMOOTHING_CHOICES.map((c) => (
            <option key={c.value} value={c.value}>
              {t(c.label)}
            </option>
          ))}
        </select>
        <select value={opts.mu_efficiency ?? 1} onChange={(e) => setScenario({ ...scenario, options: { ...opts, mu_efficiency: Number(e.target.value) } })} aria-label={t('MU 效率')} data-field="planning-mu-efficiency" title={t('IMRT：各優先序的目標做完之後，在不讓任何目標變差的前提下挑最平滑的通量；VMAT：開口最佳化加上 MU 的代價。劑量差不多好的計畫裡挑 MU 少的。')}>
          {[0, 1, 2].map((v) => (
            <option key={v} value={v}>
              {t(MU_LEVELS[v]!)}
            </option>
          ))}
        </select>
        </>
        )}
        {!isElectron(scenario) && (
        <>
        {!isImpt(scenario) && (
        <label className="small" title={t('建議計畫的等中心往左右、前後、頭腳各移 ±3 mm，看每條條件最差會變多少（CCCS 算變化、加在 Monte Carlo 劑量上）')}>
          <input type="checkbox" checked={(opts.robustness_mm ?? 0) > 0} onChange={(e) => setScenario({ ...scenario, options: { ...opts, robustness_mm: e.target.checked ? 3 : 0 } })} data-field="planning-robustness" /> {t('擺位誤差 ±3 mm')}
        </label>
        )}
        <label className="small" title={t('身體裡 target 外面的劑量上限隨距離下降（105% → 60%）')}>
          <input type="checkbox" checked={opts.nto?.enabled ?? true} onChange={(e) => setScenario({ ...scenario, options: { ...opts, nto: { enabled: e.target.checked } } })} data-field="planning-nto" /> {t('正常組織項')}
        </label>
        </>
        )}
      </div>
      <div className="slab-row">
        <input type="text" value={name} placeholder={t('這次的名稱（選填）')} onChange={(e) => setName(e.target.value)} aria-label={t('這次的名稱')} />
        <button type="button" className="primary" disabled={busy !== null || !ready} onClick={() => void submit()} data-action="planning-submit" title={ready ? undefined : t('條件組要有處方劑量與對到結構的條件')}>
          {busy === 'submit' ? t('準備中…') : isElectron(scenario) ? t('建立電子計畫') : t('開始最佳化')}
        </button>
      </div>
      {jobs.length > 0 && (
        <ul className="planning-jobs">
          {jobs.map((j) => (
            <li key={j.job_id} data-job={j.job_id} data-status={j.status}>
              <div className="dosecalc-job-head">
                <span>{j.summary.name || t('最佳化')}</span>
                <span className="muted small">{j.requested_at.slice(5, 16).replace('T', ' ')}</span>
                <span className="small">{jobStatusLine(j)}</span>
              </div>
              {jobActive(j) && <progress max={100} value={j.percent} />}
              {jobActive(j) && (
                <button type="button" className="small" onClick={() => void cancel(j)} data-action="planning-cancel">
                  {t('取消')}
                </button>
              )}
              {j.summary.beam_model?.demo && <p className="muted small">{t('示範射束模型：不代表任何實機')}</p>}
              {overrideNotes({ density_overrides: j.summary.density_overrides ?? [] }).map((line) => (
                <p key={line} className="muted small">{line}</p>
              ))}
              {(j.planning?.candidates ?? []).map((c) => (
                <div key={c.candidate_id} className="planning-candidate" data-candidate={c.candidate_id} data-feasible={c.feasible}>
                  <div className="slab-row">
                    <strong>{c.deliverable ? t('建議計畫 {id}', { id: c.candidate_id }) : t('理想通量 {id}', { id: c.candidate_id })}</strong>
                    {c.label && <span className="small">{c.label}</span>}
                    <span className={`badge ${c.feasible ? 'feasible' : c.noise_limited_only ? 'noise' : 'infeasible'}`}>{c.feasible ? t('硬限制全部達成') : c.noise_limited_only ? t('差距在統計不確定度內') : t('有硬限制做不到')}</span>
                    <span className="small">{summaryText(c.summary)}</span>
                  </div>
                  {doseScaleLine(c) && (
                    <p className="warning small" data-warning="dose-scale">
                      {doseScaleLine(c)}
                    </p>
                  )}
                  {deliverableLines(c).map((line) => (
                    <p key={line} className="muted small">
                      {line}
                    </p>
                  ))}
                  {robustnessLines(j, c).map((x) => (
                    <p key={x.text} className={x.bad ? 'warning small' : 'muted small'}>
                      {x.text}
                    </p>
                  ))}
                  {checkLines(c).length > 0 && (
                    <p className="small planning-checks">
                      {checkLines(c).map((x) => (
                        <span key={x.text} className={x.ok ? 'ok' : 'warning'}>
                          {x.ok ? '✓' : '✗'} {x.text}
                        </span>
                      ))}
                    </p>
                  )}
                  {feasibilityLines(j, c).map((line) => (
                    <p key={line} className="warning small planning-infeasible">
                      {line}
                    </p>
                  ))}
                  <div className="buttons small">
                    {j.loaded[c.candidate_id] ? (
                      <span className="muted">{t('已載入左側「劑量」面板')}</span>
                    ) : (
                      <button type="button" disabled={busy !== null} onClick={() => void load(j, c.candidate_id)} data-action="planning-load">
                        {busy === `${j.job_id}:${c.candidate_id}` ? t('載入中…') : t('載入劑量')}
                      </button>
                    )}
                    {c.deliverable && (
                      <>
                        <button type="button" disabled={busy !== null} onClick={() => void save(j, c.candidate_id, 'download')} data-action="planning-save-rtplan" title={t('實驗用、未核可的 RTPLAN：在臨床 TPS 匯入、重算、修改與核可')}>
                          {t('存成 RTPLAN')}
                        </button>
                        <button type="button" disabled={busy !== null} onClick={() => void save(j, c.candidate_id, 'library')} data-action="planning-save-library">
                          {t('存入資料庫')}
                        </button>
                      </>
                    )}
                  </div>
                </div>
              ))}
              {j.status === 'done' && <TradeOffs api={api} base={base} job={j} onSubmitted={() => void reload()} />}
              {(j.planning?.notes ?? []).map((n) => (
                <p key={n} className="muted small">
                  {n}
                </p>
              ))}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
