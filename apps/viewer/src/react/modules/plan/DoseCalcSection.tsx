/**
 * 計畫面板的「重算劑量」：選引擎與劑量網格 → 送出（伺服器的 worker 在背景算）→ 進度 → 載入結果。
 * 結果是暫存劑量（只有自己看得到），出現在左側「劑量」面板，可以跟 TPS 劑量做 γ、看 DVH、存成 RTDOSE。
 *
 * 質子計畫（RT Ion Plan）：引擎固定質子 GPU Monte Carlo；選項是統計量、計算網格、劑量的量（水／介質）、RBE（1.1 或
 * 物理劑量），當日影像（驗證 CT、CBCT）跟光子一樣。完成的工作多兩個評估：LET 統計、重新計畫的觸發（驗證 CT）。
 */

import { useCallback, useEffect, useState } from 'react';

import { t } from '../../../core/i18n';
import type { ViewerPanelProps } from '../../panels/types';
import type { PlanInfo } from './model';
import { gammaSummaryText, gammaVerdict, type GammaStats } from '../doseops/gammaModel';
import type { DoseOpResult } from '../doseops/model';
import { DVH_MODE } from '../dvh/mode';
import { DOSE_REVIEW_LAYOUT_ID } from '../dvh';
import { DVH_MODULE_ID, type DvhModuleState } from '../dvh/model';
import { CALC_SPACINGS, engineLabel, historyPresets, HISTORY_PRESETS, isActive, isElectronPlan, jobsForPlan, jobStatusText, layoutShowsDvh, sensitivityNotes, summaryNotes, tpsDvhDoseIds, tpsGammaBody, uncertaintyNotes, type DosecalcEngine, type DosecalcJob } from './dosecalcModel';
import { backendMessage } from '../../../core/transport/errors';
import { DoseCalcReport } from './DoseCalcReport';
import { DailyRegistrationPicker } from '../registration/DailyRegistrationPicker';
import { LetStatsSection } from './LetStatsSection';
import { DOSE_QUANTITIES, isProtonPlan, PROTON_CALC_SPACINGS, PROTON_HISTORY_PRESETS, protonSubmitBody, protonSummaryNotes, RBE_CHOICES, type DoseQuantity } from './protonModel';
import { ReplanTriggerSection } from './ReplanTriggerSection';
import { BrachyCalcOptions } from './BrachyCalcOptions';
import { brachySubmitBody, brachySummaryNotes, defaultBrachyChoice, isBrachyPlan, type BrachyChoice } from './brachyModel';
import { MagneticFieldOption } from './MagneticFieldOption';
import { magneticFieldBody, magneticSummaryNotes, type MagneticChoice } from './magneticModel';

const POLL_MS = 2000;

export function DoseCalcSection({ api, plan }: ViewerPanelProps & { plan: PlanInfo }): React.JSX.Element | null {
  const { studyId } = api.state;
  const { http } = api;
  const [engines, setEngines] = useState<DosecalcEngine[] | null>(null);
  const [engine, setEngine] = useState('');
  const [grid, setGrid] = useState<'tps' | 'ct'>('tps');
  const [histories, setHistories] = useState<number>(HISTORY_PRESETS[1]!.value);
  const [spacing, setSpacing] = useState<number | null>(CALC_SPACINGS[0]!.value);
  const [sensitivity, setSensitivity] = useState(false);
  const [useOverrides, setUseOverrides] = useState(true);
  const [decompose, setDecompose] = useState(false);
  const [magnetic, setMagnetic] = useState<MagneticChoice>(null); // MR-Linac（研究用）的靜磁場
  // 當日影像（CBCT、重新模擬的 CT）：照對位重取樣到計畫 CT 的網格再算；'' ＝ 計畫 CT
  const [imageId, setImageId] = useState('');
  const [huMethod, setHuMethod] = useState('');
  const [deformable, setDeformable] = useState(false);
  const [registrationId, setRegistrationId] = useState(''); // 形變：病例裡存的配準（'' ＝ 重新算）
  const planCtId = api.state.layers.find((l) => l.kind === 'image' && l.modality === 'CT' && l.frameOfReferenceUid === plan.frame_of_reference_uid && l.frameIndex === undefined)?.contentRef;
  const dailyImages = api.state.layers.filter((l) => l.kind === 'image' && (l.modality === 'CT' || l.modality === 'CBCT') && l.frameIndex === undefined && l.contentRef !== planCtId);
  const overrideCount = api.state.structures.filter((s) => s.densityOverride).length;
  const electron = isElectronPlan(plan);
  const proton = isProtonPlan(plan);
  const brachy = isBrachyPlan(plan);
  const [brachyChoice, setBrachyChoice] = useState<BrachyChoice>(defaultBrachyChoice);
  const [protonHistories, setProtonHistories] = useState<number>(PROTON_HISTORY_PRESETS[1]!.value);
  const [protonSpacing, setProtonSpacing] = useState<number>(PROTON_CALC_SPACINGS[0]!.value);
  const [doseQuantity, setDoseQuantity] = useState<DoseQuantity>('to water');
  const [rbe, setRbe] = useState<number>(1.1);
  const [review, setReview] = useState<{ job: string; what: 'let' | 'triggers' } | null>(null);
  const [jobs, setJobs] = useState<DosecalcJob[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [compared, setCompared] = useState<Record<string, GammaStats>>({});
  const [reportOpen, setReportOpen] = useState<string | null>(null);
  const planSop = plan.sop_instance_uid;
  const base = studyId ? `/studies/${encodeURIComponent(studyId)}/dosecalc` : '';

  useEffect(() => {
    let cancelled = false;
    http.getJson<{ engines: DosecalcEngine[] }>('/dosecalc/engines').then(
      (r) => {
        if (cancelled) return;
        setEngines(r.engines);
        const pick = r.engines.find((e) => e.ready && !e.test_only && !e.brachy_only)?.name || r.engines.find((e) => e.ready)?.name || '';
        setEngine((cur) => cur || pick);
        // 統計量跟著預設的引擎（GPU 的選項大一百倍）：以前初始值是 OpenTOPAS 的「標準 2 千萬」，GPU 的選單顯示
        // 「快速 2 億」、送出的卻是 2 千萬
        setHistories((h) => (historyPresets(pick, electron).some((p) => p.value === h) ? h : historyPresets(pick, electron)[1]!.value));
      },
      () => !cancelled && setEngines([]),
    );
    return () => {
      cancelled = true;
    };
  }, [http, electron]);
  const propagate = async (j: DosecalcJob): Promise<void> => {
    // 看得見的計畫結構（同一個空間、不是已經傳過的）
    const visible = new Set(api.state.layers.filter((l) => l.kind === 'mask' && l.visible).map((l) => l.contentRef));
    const ids = api.state.structures
      .filter((s) => visible.has(s.structureId) && s.frameOfReferenceUid === plan.frame_of_reference_uid && !(s.name ?? '').endsWith('(DIR)'))
      .map((s) => s.structureId)
      .slice(0, 40);
    if (ids.length === 0) {
      api.commands.setError(t('沒有看得見的計畫結構可以傳'));
      return;
    }
    setBusy(`dir:${j.job_id}`);
    try {
      const r = await http.postJson<{ created: { name: string }[]; empty: string[] }>(`${base}/${encodeURIComponent(j.job_id)}/propagate`, { structure_ids: ids });
      api.commands.setNotice(t('{n} 個結構傳到當天（名稱加「(DIR)」、待審）{empty}', { n: r.created.length, empty: r.empty.length ? t('；變成空的：{list}', { list: r.empty.join(', ') }) : '' }));
    } catch (e) {
      api.commands.setError(t('結構傳到當天失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const reload = useCallback(async (): Promise<void> => {
    if (!base) return;
    try {
      setJobs((await http.getJson<{ jobs: DosecalcJob[] }>(base)).jobs);
    } catch {
      /* 清單只是補充 */
    }
  }, [http, base]);
  useEffect(() => void reload(), [reload]);
  const mine = jobsForPlan(jobs, planSop);
  const active = mine.some(isActive);
  useEffect(() => {
    if (!active) return undefined;
    const id = window.setInterval(() => void reload(), POLL_MS);
    return () => window.clearInterval(id);
  }, [active, reload]);

  if (!planSop) return null;
  const submit = async (): Promise<void> => {
    setBusy('submit');
    setProblem(null);
    try {
      const body = proton
        ? protonSubmitBody({ planSop, grid, histories: protonHistories, spacing: protonSpacing, doseQuantity, rbe, useOverrides, imageId, deformable, registrationId, huMethod })
        : brachy
          ? brachySubmitBody(planSop, grid, brachyChoice, useOverrides)
          : null;
      await http.postJson(base, body ?? {
        plan_sop_uid: planSop,
        engine,
        grid,
        ...(chosen?.test_only ? {} : chosen?.deterministic ? { calc_spacing_mm: spacing } : electron ? { histories } : { histories, calc_spacing_mm: spacing }),
        ...(engine === 'gpu' && sensitivity && !electron ? { model_sensitivity: true } : {}),
        density_overrides: useOverrides,
        ...(engine === 'gpu' && decompose ? { decompose: true } : {}),
        ...magneticFieldBody(magnetic, engine, !electron),
        ...(imageId ? { image_series_id: imageId, ...(deformable ? { deformable: true, ...(registrationId ? { registration_id: registrationId } : {}) } : huMethod ? { hu_method: huMethod } : {}) } : {}),
      });
      await reload();
    } catch (e) {
      // 錯誤要看得到：面板下方的文字可能在捲動範圍外（「跟 TPS 同網格」太大被拒時，看起來像卡住）
      const message = backendMessage(e);
      setProblem(message);
      api.commands.setError(t('重算劑量沒有送出：{msg}', { msg: message }));
    } finally {
      setBusy(null);
    }
  };
  const load = async (j: DosecalcJob): Promise<void> => {
    setBusy(j.job_id);
    try {
      await http.postJson(`${base}/${encodeURIComponent(j.job_id)}/load`, {});
      await reload();
      api.commands.setNotice(t('結果已載入左側「劑量」面板（暫存，只有你看得到）'));
    } catch (e) {
      api.commands.setError(t('載入結果失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const compareGamma = async (j: DosecalcJob): Promise<void> => {
    const body = tpsGammaBody(j);
    if (!body || !studyId) return;
    setBusy(`gamma:${j.job_id}`);
    try {
      const r = await http.postJson<DoseOpResult>(`/studies/${encodeURIComponent(studyId)}/dose-ops/gamma`, body);
      if (r.gamma) setCompared((cur) => ({ ...cur, [j.job_id]: r.gamma! }));
      api.commands.setNotice(t('γ 圖已加到左側「劑量」面板'));
    } catch (e) {
      api.commands.setError(t('γ 比較失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const compareDvh = (j: DosecalcJob): void => {
    const cur = (api.state.modules[DVH_MODULE_ID] as DvhModuleState | undefined)?.doseIds ?? [];
    api.commands.setModuleState(DVH_MODULE_ID, { doseIds: tpsDvhDoseIds(j, cur) });
    api.commands.setMode(DVH_MODE, true);
    // 版面裡沒有 DVH 格（例如 1 × 1）→ 換到劑量評估版面，不然按了看不到東西
    if (!layoutShowsDvh(api.state.layout)) {
      api.commands.setLayout(DOSE_REVIEW_LAYOUT_ID);
      api.commands.setNotice(t('已換到「劑量評估」版面（有 DVH 格）'));
    }
  };
  const cancel = async (j: DosecalcJob): Promise<void> => {
    try {
      await http.deleteJson(`${base}/${encodeURIComponent(j.job_id)}`);
      await reload();
    } catch (e) {
      api.commands.setError(t('取消失敗：{msg}', { msg: backendMessage(e) }));
    }
  };
  const chosen = engines?.find((e) => e.name === (proton ? 'proton' : brachy ? 'brachy' : engine));
  return (
    <section className="plan-dosecalc" data-plan={planSop}>
      <header className="slab-header">{t('重算劑量')}</header>
      <p className="muted small">
        {brachy
          ? t('用 TG-43（或研究用的 Monte Carlo）重算這份近接治療計畫：停留點與時間照 RTPLAN、射源強度衰變到治療日期，跟 TPS 劑量比對（γ、DVH）。結果先暫存，只有你看得到。')
          : proton
          ? t('用獨立的質子 Monte Carlo 在計畫 CT（或驗證 CT）上重算這份 PBS 計畫：劑量（Gy(RBE)）、LETd，跟 TPS 劑量比對（γ、DVH），驗證 CT 上評估要不要重新計畫。結果先暫存，只有你看得到。')
          : t('用獨立的引擎在計畫 CT 上重算這份計畫，跟 TPS 劑量比對（γ、DVH）。結果先暫存，只有你看得到。')}
      </p>
      {engines === null ? (
        <p className="muted small">{t('讀取引擎…')}</p>
      ) : (
        <div className="slab-row plan-dosecalc-form">
          {brachy ? (
            <BrachyCalcOptions engine={chosen} value={brachyChoice} onChange={setBrachyChoice} />
          ) : proton ? (
            <span className="small dosecalc-engine-fixed" data-field="dosecalc-engine-proton" title={chosen && !chosen.ready ? chosen.reason : undefined}>
              {engineLabel('proton')}
            </span>
          ) : (
            <select
              value={engine}
              onChange={(e) => {
                setEngine(e.target.value);
                setHistories(historyPresets(e.target.value, electron)[1]!.value);
              }}
              aria-label={t('引擎')}
              data-field="dosecalc-engine"
            >
              {engines.filter((e) => !e.brachy_only).map((e) => (
                <option key={e.name} value={e.name} disabled={!e.ready} title={e.reason || undefined}>
                  {engineLabel(e.name)}
                  {e.ready ? '' : ` — ${e.reason}`}
                </option>
              ))}
            </select>
          )}
          <select value={grid} onChange={(e) => setGrid(e.target.value as 'tps' | 'ct')} aria-label={t('劑量網格')} data-field="dosecalc-grid">
            <option value="tps">{t('跟 TPS 劑量同網格')}</option>
            <option value="ct">{t('CT 範圍（2.5 mm 或計分網格）')}</option>
          </select>
          {proton && (
            <>
              <select value={protonHistories} onChange={(e) => setProtonHistories(Number(e.target.value))} aria-label={t('統計量')} data-field="dosecalc-proton-histories" title={t('入射質子數：越多統計不確定度越小、計算越久（約跟質子數成正比）')}>
                {PROTON_HISTORY_PRESETS.map((h) => (
                  <option key={h.value} value={h.value}>
                    {t(h.label)}
                  </option>
                ))}
              </select>
              <select value={protonSpacing} onChange={(e) => setProtonSpacing(Number(e.target.value))} aria-label={t('計算網格')} data-field="dosecalc-proton-spacing" title={t('射束網格的體素：Bragg 峰與遠端跌落陡，3 mm 是雜訊與解析度的折衷')}>
                {PROTON_CALC_SPACINGS.map((c) => (
                  <option key={c.value} value={c.value}>
                    {t(c.label)}
                  </option>
                ))}
              </select>
              <select value={doseQuantity} onChange={(e) => setDoseQuantity(e.target.value as DoseQuantity)} aria-label={t('劑量的量')} data-field="dosecalc-dose-quantity" title={t('臨床質子 TPS 多半報水中的劑量（dose-to-water）；介質中的劑量在骨裡差幾 %')}>
                {DOSE_QUANTITIES.map((q) => (
                  <option key={q.value} value={q.value}>
                    {t(q.label)}
                  </option>
                ))}
              </select>
              <select value={rbe} onChange={(e) => setRbe(Number(e.target.value))} aria-label={t('RBE')} data-field="dosecalc-rbe" title={t('處方與報告用固定 RBE 1.1（ICRU 78），單位 Gy(RBE)，RTDOSE 的 DoseType 是 EFFECTIVE；物理劑量是 PHYSICAL')}>
                {RBE_CHOICES.map((r) => (
                  <option key={r.value} value={r.value}>
                    {t(r.label)}
                  </option>
                ))}
              </select>
            </>
          )}
          {!proton && !brachy && !chosen?.test_only && !chosen?.deterministic && (
            <select value={histories} onChange={(e) => setHistories(Number(e.target.value))} aria-label={t('統計量')} data-field="dosecalc-histories" title={t('歷史數越多，統計不確定度越小、計算越久')}>
              {historyPresets(engine, electron).map((h) => (
                <option key={h.value} value={h.value}>
                  {t(h.label)}
                </option>
              ))}
            </select>
          )}
          {!proton && !brachy && !chosen?.test_only && !electron && (
            <select value={spacing ?? ''} onChange={(e) => setSpacing(e.target.value === '' ? null : Number(e.target.value))} aria-label={t('計算網格')} data-field="dosecalc-calc-spacing" title={t('Monte Carlo 計分的網格：粗一點雜訊少、跑得快，半影會被平均掉一點')}>
              {CALC_SPACINGS.map((c) => (
                <option key={String(c.value)} value={c.value ?? ''}>
                  {t(c.label)}
                </option>
              ))}
            </select>
          )}
          {!proton && engine === 'gpu' && !electron && (
            <label className="small" title={t('擬合出來的射束模型裡，跟量測一樣吻合的其他參數各重算一次，看這份計畫的劑量會差多少（每組多算一次）')}>
              <input type="checkbox" checked={sensitivity} onChange={(e) => setSensitivity(e.target.checked)} data-field="dosecalc-sensitivity" /> {t('模型敏感度')}
            </label>
          )}
          {!proton && engine === 'gpu' && (
            <label className="small" title={electron ? t('劑量另外分成射源的電子與光子污染兩份（加起來 ＝ 總劑量），載入時各成一份暫存劑量') : t('劑量另外分成原射束、機頭散射、電子污染、準直器穿透四份（同一次模擬，加起來 ＝ 總劑量），載入時各成一份暫存劑量')}>
              <input type="checkbox" checked={decompose} onChange={(e) => setDecompose(e.target.checked)} data-field="dosecalc-decompose" /> {t('依來源分解')}
            </label>
          )}
          {!proton && !brachy && engine === 'gpu' && !electron && <MagneticFieldOption api={api} value={magnetic} onChange={setMagnetic} />}
          {dailyImages.length > 0 && !brachy && (
            <select value={imageId} onChange={(e) => setImageId(e.target.value)} aria-label={t('算在哪組影像')} data-field="dosecalc-image" title={t('當日影像（CBCT 等）：照目前提交的對位重取樣到計畫 CT 的網格（視野外用計畫 CT 補）再算 —— 那一天的解剖在原本的等中心下的劑量')}>
              <option value="">{t('算在計畫 CT')}</option>
              {dailyImages.map((l) => (
                <option key={l.contentRef} value={l.contentRef}>
                  {t('算在 {name}', { name: `${l.modality ?? ''} ${l.label ?? l.contentRef}`.trim() })}
                </option>
              ))}
            </select>
          )}
          {imageId && (
            <label className="small" title={t('計畫 CT 照形變配準（demons）變形成當天的解剖再算（HU 用計畫 CT 的真值）；載入時多一份映回計畫解剖的劑量')}>
              <input type="checkbox" checked={deformable} onChange={(e) => setDeformable(e.target.checked)} data-field="dosecalc-deformable" /> {t('形變配準')}
            </label>
          )}
          {imageId && deformable && <DailyRegistrationPicker api={api} planFor={plan.frame_of_reference_uid} imageSeriesId={imageId} value={registrationId} onChange={setRegistrationId} />}
          {imageId && !deformable && (
            <select value={huMethod} onChange={(e) => setHuMethod(e.target.value)} aria-label={t('HU 的處理')} data-field="dosecalc-hu-method" title={t('CBCT 的 HU 不準：直方圖對齊到計畫 CT（預設）、用這台掃描儀的校正曲線、或分成空氣／肺／軟組織／骨四類')}>
              <option value="">{t('HU：預設（CBCT 直方圖對齊、CT 校正曲線）')}</option>
              <option value="histogram">{t('HU：直方圖對齊到計畫 CT')}</option>
              <option value="calibration">{t('HU：這台掃描儀的校正曲線')}</option>
              <option value="override">{t('HU：分區覆寫（空氣／肺／軟組織／骨）')}</option>
            </select>
          )}
          {overrideCount > 0 && (
            <label className="small" title={t('TPS 在 RTSTRUCT 指定（或在 ROI 編輯設定）的密度：床板、支撐裝置、bolus、假牙偽影…。TPS 算劑量時用了，比對時通常要一起套')}>
              <input type="checkbox" checked={useOverrides} onChange={(e) => setUseOverrides(e.target.checked)} data-field="dosecalc-overrides" /> {t('套用密度覆寫（{n} 個結構）', { n: overrideCount })}
            </label>
          )}
          <button type="button" className="primary" disabled={busy !== null || !chosen?.ready} onClick={() => void submit()} data-action="dosecalc-submit" title={chosen && !chosen.ready ? chosen.reason : undefined}>
            {busy === 'submit' ? t('準備中…') : t('重算劑量')}
          </button>
        </div>
      )}
      {problem && <p className="warning small dosecalc-problem">{problem}</p>}
      {mine.length > 0 && (
        <ul className="plan-dosecalc-jobs">
          {mine.map((j) => (
            <li key={j.job_id} data-job={j.job_id} data-status={j.status}>
              <div className="dosecalc-job-head">
                <span>{engineLabel(j.summary.engine)}</span>
                <span className="muted small">{j.requested_at.slice(5, 16).replace('T', ' ')}</span>
                <span className="small dosecalc-status">{jobStatusText(j)}</span>
              </div>
              {isActive(j) && <progress max={100} value={j.percent} />}
              <ul className="muted small dosecalc-notes">
                {[...(j.summary.brachy ? brachySummaryNotes(j.summary) : summaryNotes(j.summary)), ...protonSummaryNotes(j.summary), ...magneticSummaryNotes(j.summary)].map((n) => (
                  <li key={n}>{n}</li>
                ))}
              </ul>
              {uncertaintyNotes(j).map((n) => (
                <p key={n.text} className={n.noisy ? 'warning small dosecalc-noise' : 'small dosecalc-uncertainty'}>
                  {n.text}
                </p>
              ))}
              {sensitivityNotes(j).map((n) => (
                <p key={n} className="small dosecalc-sensitivity">
                  {n}
                </p>
              ))}
              <div className="buttons small">
                {isActive(j) && (
                  <button type="button" onClick={() => void cancel(j)} data-action="dosecalc-cancel">
                    {t('取消')}
                  </button>
                )}
                {j.status === 'done' && j.loaded.length === 0 && (
                  <button type="button" className="primary" disabled={busy !== null} onClick={() => void load(j)} data-action="dosecalc-load">
                    {busy === j.job_id ? t('載入中…') : t('載入結果')}
                  </button>
                )}
                {j.loaded.length > 0 && <span className="muted">{t('已載入左側「劑量」面板')}</span>}
                {j.status === 'done' && j.summary.daily_image?.deformable && (
                  <button type="button" disabled={busy !== null} onClick={() => void propagate(j)} data-action="dosecalc-propagate" title={t('看得見的計畫結構照形變配準拉到當天的解剖（新的結構，名稱加「(DIR)」、待審）：當天的劑量配當天的結構看 DVH')}>
                    {busy === `dir:${j.job_id}` ? t('處理中…') : t('結構傳到當天')}
                  </button>
                )}
                {tpsGammaBody(j) && (
                  <>
                    <button type="button" disabled={busy !== null} onClick={() => void compareGamma(j)} data-action="dosecalc-tps-gamma" title={t('參考 ＝ TPS 劑量、被評估 ＝ 重算的總劑量；3%/2 mm、全域、10% 門檻（TG-218）')}>
                      {busy === `gamma:${j.job_id}` ? t('計算中…') : t('γ 比對 TPS（3%/2 mm）')}
                    </button>
                    <button type="button" onClick={() => compareDvh(j)} data-action="dosecalc-tps-dvh" title={t('TPS 劑量與重算的總劑量一起放進 DVH')}>
                      {t('DVH 對照')}
                    </button>
                  </>
                )}
                {j.status === 'done' && j.summary.tps_dose_series_id && (
                  <button type="button" aria-pressed={reportOpen === j.job_id} onClick={() => setReportOpen((cur) => (cur === j.job_id ? null : j.job_id))} data-action="dosecalc-report" title={t('γ、DVH 指標差、高劑量區比值、點劑量、不確定度與條件 → 判定 → 列印與簽核')}>
                    {t('驗算報告')}
                    {j.report ? ` · ${j.report.overall === 'pass' ? '✓' : j.report.overall === 'warn' ? '!' : '✗'}` : ''}
                  </button>
                )}
              </div>
              {j.status === 'done' && j.summary.particle === 'proton' && (
                <div className="buttons small">
                  <button type="button" aria-pressed={review?.job === j.job_id && review.what === 'let'} onClick={() => setReview((cur) => (cur?.job === j.job_id && cur.what === 'let' ? null : { job: j.job_id, what: 'let' }))} data-action="dosecalc-let-stats" title={t('每個結構的 LETd 統計（平均、L2%、最大、D·LETd、V(LETd ≥ 2／4 keV/µm)）與 LVH')}>
                    {t('LET 統計')}
                  </button>
                  <button type="button" aria-pressed={review?.job === j.job_id && review.what === 'triggers'} onClick={() => setReview((cur) => (cur?.job === j.job_id && cur.what === 'triggers' ? null : { job: j.job_id, what: 'triggers' }))} data-action="dosecalc-triggers" title={t('驗證 CT 上重算的劑量跟原計畫比，照範本（Mayo、UF、Emory、通用）判斷要不要重新計畫')}>
                    {t('重新計畫觸發')}
                    {j.triggers ? ` · ${j.triggers.overall === 'replan' ? '✗' : j.triggers.overall === 'review' ? '!' : '✓'}` : ''}
                  </button>
                </div>
              )}
              {review?.job === j.job_id && review.what === 'let' && <LetStatsSection api={api} base={base} jobId={j.job_id} initial={j.let_stats ?? null} />}
              {review?.job === j.job_id && review.what === 'triggers' && (
                <ReplanTriggerSection api={api} base={base} job={j} others={mine.filter((o) => o.job_id !== j.job_id && o.status === 'done' && !o.summary.daily_image)} initial={j.triggers ?? null} />
              )}
              {reportOpen === j.job_id && <DoseCalcReport api={api} base={base} jobId={j.job_id} initial={j.report ?? null} />}
              {compared[j.job_id] && (
                <p className={`small dosecalc-gamma gamma-rate ${gammaVerdict(compared[j.job_id]!) ?? ''}`} data-pass-rate={compared[j.job_id]!.pass_rate ?? ''}>
                  {gammaSummaryText(compared[j.job_id]!)}
                </p>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
