/**
 * BNCT（研究用）右側欄：計畫（target 與器官、射束、血硼、腫瘤比、參數組、處方與限制）→ 計算；結果在
 * `BnctResults`（加權劑量與各分量、每個結構的表、照射量、照射當天的修正、匯出與報告）。
 *
 * 草稿放在模組狀態（換面板不丟、換病例清掉）；存檔在伺服器（病例的 `planning_item`，種類 bnct）。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { joinList, t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import type { ViewerPanelProps } from '../../panels/types';
import { BnctResults } from './BnctResults';
import {
  addSample,
  anglesFromDirection,
  BNCT_MODULE_ID,
  BORON_METHODS,
  CALC_SPACINGS,
  defaultPlan,
  directionFromAngles,
  fmt,
  isBody,
  METRICS,
  metricLabel,
  parameterSetText,
  planProblems,
  previewMeanPrePost,
  tissueLabel,
  TISSUES,
  withSample,
  withTissue,
  type BnctModuleState,
  type BnctPlan,
  type BnctStructure,
  type BoronMethod,
  type ParameterSet,
  type Tissue,
} from './model';

interface PlanItem {
  readonly item_id: string;
  readonly name: string;
  readonly body: BnctPlan;
  readonly version: number;
  readonly mine: boolean;
}

interface Candidate {
  readonly kind: string;
  readonly direction_lps: number[];
  readonly entry_lps: number[];
  readonly isocentre_lps: number[];
  readonly wet_deepest_mm: number;
  readonly target_thermal_min: number;
  readonly oar_thermal_max: number;
  readonly covered: boolean;
  readonly collision: boolean;
  readonly collimator_clearance_mm: number;
}

interface EngineInfo {
  readonly engines: readonly { name: string; ready: boolean; demo: boolean; reason: string | null }[];
}

export function BnctPanel({ api }: ViewerPanelProps): React.JSX.Element {
  const { studyId } = api.state;
  const { http } = api;
  const st = (api.state.modules[BNCT_MODULE_ID] as BnctModuleState | undefined) ?? {};
  const set = useCallback((patch: Partial<BnctModuleState>) => api.commands.setModuleState(BNCT_MODULE_ID, patch), [api.commands]);
  // 讀資料的 effect 不依賴 api.commands（它常重建；見逆向計畫面板）
  const commandsRef = useRef(api.commands);
  commandsRef.current = api.commands;
  const base = studyId ? `/studies/${encodeURIComponent(studyId)}` : '';
  const [structures, setStructures] = useState<BnctStructure[]>([]);
  const [sets, setSets] = useState<ParameterSet[]>([]);
  const [engines, setEngines] = useState<EngineInfo['engines']>([]);
  const [items, setItems] = useState<PlanItem[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [candidates, setCandidates] = useState<Candidate[]>([]);
  const [boronPreview, setBoronPreview] = useState<{ ppm: number; method: string; notes: string[] } | null>(null);
  const [jobsKey, setJobsKey] = useState(0);
  const plan: BnctPlan | null = st.draft ?? (structures.length ? defaultPlan(structures) : null);
  const setPlan = (p: BnctPlan): void => set({ draft: p });

  const reloadItems = useCallback(async () => {
    if (!base) return;
    try {
      setItems((await http.getJson<{ items: PlanItem[] }>(`${base}/planning/items?kind=bnct`)).items);
    } catch {
      /* 清單只是補充 */
    }
  }, [http, base]);
  useEffect(() => {
    if (!base) return undefined;
    let cancelled = false;
    void http.getJson<{ structures: BnctStructure[] }>(`${base}/bnct/context`).then(
      (c) => !cancelled && setStructures(c.structures),
      (e: unknown) => !cancelled && commandsRef.current.setError(t('讀不到病例的結構：{msg}', { msg: backendMessage(e) })),
    );
    void http.getJson<{ sets: ParameterSet[] }>('/bnct/parameter-sets').then((r) => !cancelled && setSets(r.sets), () => undefined);
    void http.getJson<EngineInfo>('/bnct/engines').then((r) => !cancelled && setEngines(r.engines), () => undefined);
    void reloadItems();
    return () => {
      cancelled = true;
    };
  }, [http, base, reloadItems]);

  const byId = useMemo(() => new Map(structures.map((s) => [s.structure_id, s])), [structures]);
  const pset = sets.find((s) => s.set_id === plan?.parameter_set_id);
  const problems = plan ? planProblems(plan) : [t('病例沒有結構')];

  if (!plan) {
    return (
      <div className="slab-panel planning-panel bnct-panel">
        <header className="slab-header">BNCT</header>
        <p className="muted small">{t('病例沒有結構')}</p>
      </div>
    );
  }
  const beam = plan.beam;
  const setBeam = (patch: Partial<BnctPlan['beam']>): void => setPlan({ ...plan, beam: { ...beam, ...patch } });
  const name = (id: string): string => byId.get(id)?.name ?? id;
  const listed = new Set(plan.structures.map((s) => s.structure_id));
  const addable = structures.filter((s) => s.structure_id !== plan.target_structure_id && !listed.has(s.structure_id) && !isBody(s));
  const pmp = previewMeanPrePost(plan.boron.samples);

  const save = async (asNew: boolean): Promise<void> => {
    setBusy('save');
    try {
      const nm = st.name || t('BNCT 計畫');
      const mine = items.find((i) => i.item_id === st.itemId && i.mine);
      const saved = mine && !asNew
        ? await http.patchJson<PlanItem>(`${base}/planning/items/${encodeURIComponent(mine.item_id)}`, { name: nm, body: plan, version: st.itemVersion })
        : await http.postJson<PlanItem>(`${base}/planning/items`, { kind: 'bnct', name: asNew && mine ? t('{name}（複本）', { name: nm }) : nm, body: plan });
      set({ itemId: saved.item_id, itemVersion: saved.version, name: saved.name, draft: saved.body });
      await reloadItems();
      api.commands.setNotice(t('BNCT 計畫已存檔'));
    } catch (e) {
      api.commands.setError(t('存檔失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const open = (itemId: string): void => {
    const it = items.find((i) => i.item_id === itemId);
    if (!it) set({ draft: null, itemId: null, itemVersion: null, name: '' });
    else set({ draft: it.body, itemId: it.item_id, itemVersion: it.version, name: it.name });
  };
  const pickEntry = (): void => {
    const w = api.commands.crosshairWorld();
    if (w === null) return;
    setBeam({ mode: 'entry', entry_lps: w.map((v) => Math.round(v * 10) / 10) });
  };
  const pickIso = (): void => {
    const w = api.commands.crosshairWorld();
    if (w === null) return;
    setBeam({ isocentre_lps: w.map((v) => Math.round(v * 10) / 10) });
  };
  const suggest = async (): Promise<void> => {
    setBusy('directions');
    try {
      setCandidates((await http.postJson<{ candidates: Candidate[] }>(`${base}/bnct/directions`, { plan })).candidates);
    } catch (e) {
      api.commands.setError(t('方向建議失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const applyCandidate = (c: Candidate): void => {
    setBeam({ mode: 'angles', isocentre_lps: c.isocentre_lps.map((v) => Math.round(v * 10) / 10), ...anglesFromDirection(c.direction_lps) });
  };
  const previewBoron = async (): Promise<void> => {
    try {
      setBoronPreview(await http.postJson<{ ppm: number; method: string; notes: string[] }>(`${base}/bnct/boron`, { boron: plan.boron }));
    } catch (e) {
      api.commands.setError(t('血硼的計算失敗：{msg}', { msg: backendMessage(e) }));
    }
  };
  const submit = async (): Promise<void> => {
    setBusy('submit');
    try {
      await http.postJson(`${base}/bnct/jobs`, { name: st.name || '', plan });
      setJobsKey((k) => k + 1);
    } catch (e) {
      api.commands.setError(t('BNCT 計算沒有送出：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const dir = beam.mode === 'angles' ? directionFromAngles(beam.gantry_deg, beam.couch_deg) : null;
  const num = (v: string): number => Number(v);
  const optNum = (v: string): number | null => (v === '' ? null : Number(v));

  return (
    <div className="slab-panel planning-panel bnct-panel" data-panel="bnct">
      <header className="slab-header">
        BNCT <span className="badge experimental">{t('研究用')}</span>
      </header>
      <p className="muted small">{t('輸運與後處理分開：引擎算每單位照射量的分量圖，血硼、組織比、參數組與照射量在後處理套。結果未經核可，不可直接用於治療。')}</p>

      <section className="bnct-plans">
        <div className="slab-row">
          <select value={st.itemId ?? ''} onChange={(e) => open(e.target.value)} aria-label={t('BNCT 計畫')} data-field="bnct-item">
            <option value="">{st.draft ? t('（未存檔的草稿）') : t('（新的 BNCT 計畫）')}</option>
            {items.map((i) => (
              <option key={i.item_id} value={i.item_id}>
                {i.name}
                {i.mine ? '' : ` (${t('別人的')})`}
              </option>
            ))}
          </select>
          <input type="text" value={st.name ?? ''} onChange={(e) => set({ name: e.target.value })} placeholder={t('名稱')} aria-label={t('名稱')} />
          <button type="button" disabled={busy !== null} onClick={() => void save(false)} data-action="bnct-save">
            {t('存檔')}
          </button>
          <button type="button" disabled={busy !== null || !st.itemId} onClick={() => void save(true)}>
            {t('另存')}
          </button>
          <button type="button" onClick={() => set({ draft: null, itemId: null, itemVersion: null, name: '' })}>
            {t('重設')}
          </button>
        </div>
      </section>

      <section className="bnct-structures">
        <header className="slab-subheader">{t('Target 與器官')}</header>
        <div className="slab-row">
          <label className="small">
            {t('Target')}{' '}
            <select value={plan.target_structure_id} onChange={(e) => setPlan({ ...plan, target_structure_id: e.target.value, prescription: plan.prescription ? { ...plan.prescription, structure_id: e.target.value } : null })} data-field="bnct-target">
              {structures.map((s) => (
                <option key={s.structure_id} value={s.structure_id}>
                  {s.name}
                </option>
              ))}
            </select>
          </label>
        </div>
        <table className="planning-beams bnct-tissues">
          <thead>
            <tr>
              <th>{t('結構')}</th>
              <th>{t('組織')}</th>
              <th title={t('空白 ＝ 參數組的預設')}>{t('組織／血比')}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {plan.structures.map((s) => (
              <tr key={s.structure_id}>
                <td>{name(s.structure_id)}</td>
                <td>
                  <select value={s.tissue} onChange={(e) => setPlan(withTissue(plan, s.structure_id, { tissue: e.target.value as Tissue }))} aria-label={t('組織')}>
                    {TISSUES.map((k) => (
                      <option key={k} value={k}>
                        {tissueLabel(k)}
                      </option>
                    ))}
                  </select>
                </td>
                <td>
                  <input type="number" step={0.1} min={0} value={s.ratio ?? ''} placeholder={pset ? String(pset.ratios[s.tissue] ?? '') : ''} onChange={(e) => setPlan(withTissue(plan, s.structure_id, { ratio: optNum(e.target.value) }))} aria-label={t('組織／血比')} />
                </td>
                <td>
                  <button type="button" onClick={() => setPlan(withTissue(plan, s.structure_id, null))} aria-label={t('刪除')}>
                    ×
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {addable.length > 0 && (
          <select value="" onChange={(e) => e.target.value && setPlan(withTissue(plan, e.target.value, { tissue: byId.get(e.target.value)?.tissue ?? 'normal' }))} aria-label={t('加入器官')} data-field="bnct-add-structure">
            <option value="">{t('加入器官…')}</option>
            {addable.map((s) => (
              <option key={s.structure_id} value={s.structure_id}>
                {s.name}
              </option>
            ))}
          </select>
        )}
      </section>

      <section className="bnct-beam">
        <header className="slab-subheader">{t('射束')}</header>
        <div className="slab-row">
          <select value={beam.mode} onChange={(e) => setBeam({ mode: e.target.value as 'entry' | 'angles' })} aria-label={t('方向的定法')} data-field="bnct-beam-mode">
            <option value="angles">{t('方向：機架與床角')}</option>
            <option value="entry">{t('方向：進皮膚的點 → 等中心')}</option>
          </select>
          {beam.mode === 'angles' ? (
            <>
              <label className="small">
                {t('機架')} <input type="number" step={1} value={beam.gantry_deg} onChange={(e) => setBeam({ gantry_deg: num(e.target.value) })} data-field="bnct-gantry" />°
              </label>
              <label className="small">
                {t('床')} <input type="number" step={1} value={beam.couch_deg} onChange={(e) => setBeam({ couch_deg: num(e.target.value) })} data-field="bnct-couch" />°
              </label>
            </>
          ) : (
            <button type="button" onClick={pickEntry} title={t('把十字線放在皮膚上射束要進去的點，再按這裡')} data-action="bnct-pick-entry">
              {beam.entry_lps ? t('進皮膚的點：{p}', { p: beam.entry_lps.map((v) => fmt(v, 0)).join(', ') }) : t('取十字線當進皮膚的點')}
            </button>
          )}
        </div>
        <div className="slab-row">
          <button type="button" onClick={pickIso} title={t('預設是 target 的中心')}>
            {beam.isocentre_lps ? t('等中心：{p}', { p: beam.isocentre_lps.map((v) => fmt(v, 0)).join(', ') }) : t('等中心：target 的中心（取十字線）')}
          </button>
          {beam.isocentre_lps && (
            <button type="button" onClick={() => setBeam({ isocentre_lps: null })} aria-label={t('用 target 的中心')}>
              ×
            </button>
          )}
        </div>
        {dir && <p className="muted small">{t('射束方向（LPS）：{d}', { d: dir.map((v) => fmt(v, 2)).join(', ') })}</p>}
        <div className="slab-row">
          <label className="small">
            {t('開口')} <input type="number" step={10} value={beam.aperture_mm} onChange={(e) => setBeam({ aperture_mm: num(e.target.value) })} data-field="bnct-aperture" /> mm
          </label>
          <label className="small" title={t('準直器出口到皮膚（射束中心軸）的距離')}>
            {t('準直器到皮膚')} <input type="number" step={5} value={beam.gap_mm} onChange={(e) => setBeam({ gap_mm: num(e.target.value) })} data-field="bnct-gap" /> mm
          </label>
          <select value={plan.calc_spacing_mm} onChange={(e) => setPlan({ ...plan, calc_spacing_mm: num(e.target.value) })} aria-label={t('計算網格')}>
            {CALC_SPACINGS.map((v) => (
              <option key={v} value={v}>
                {t('網格 {mm} mm', { mm: v })}
              </option>
            ))}
          </select>
        </div>
        <div className="slab-row">
          <select value={plan.engine} onChange={(e) => setPlan({ ...plan, engine: e.target.value as BnctPlan['engine'] })} aria-label={t('輸運引擎')} data-field="bnct-engine">
            {engines.map((e) => (
              <option key={e.name} value={e.name} disabled={!e.ready} title={e.reason ?? ''}>
                {e.name === 'synthetic' ? t('合成的示範分量圖（不是輸運）') : e.ready ? e.name : t('{name}（還不能用）', { name: e.name })}
              </option>
            ))}
          </select>
          <span className="muted small">{t('射源：{id}（示範用）', { id: plan.source_id })}</span>
        </div>
        <div className="slab-row">
          <button type="button" disabled={busy !== null} onClick={() => void suggest()} title={t('快速估計：沿射束到 target 最深處的深度與熱中子的代用指標；最終劑量一律用引擎算')} data-action="bnct-directions">
            {t('建議方向')}
          </button>
        </div>
        {candidates.length > 0 && (
          <table className="planning-beams bnct-candidates">
            <thead>
              <tr>
                <th>{t('方向（LPS）')}</th>
                <th>{t('最深')}</th>
                <th>{t('target 熱中子')}</th>
                <th>{t('器官熱中子')}</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {candidates.map((c, i) => (
                <tr key={i} className={c.collision ? 'fail' : ''}>
                  <td title={c.kind}>{c.direction_lps.map((v) => fmt(v, 2)).join(', ')}</td>
                  <td>{fmt(c.wet_deepest_mm, 0)} mm</td>
                  <td>
                    {fmt(100 * c.target_thermal_min, 0)}%{c.covered ? '' : ' *'}
                  </td>
                  <td>{fmt(100 * c.oar_thermal_max, 0)}%</td>
                  <td>
                    <button type="button" onClick={() => applyCandidate(c)} title={c.collision ? t('準直器會碰到身體') : ''}>
                      {c.collision ? t('會碰到') : t('用這個')}
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section className="bnct-boron">
        <header className="slab-subheader">{t('血硼')}</header>
        <div className="slab-row">
          <select value={plan.boron.method} onChange={(e) => setPlan({ ...plan, boron: { ...plan.boron, method: e.target.value as BoronMethod } })} aria-label={t('血硼的處理方式')} data-field="bnct-boron-method">
            {BORON_METHODS.map((m) => (
              <option key={m.value} value={m.value}>
                {t(m.label)}
              </option>
            ))}
          </select>
          <label className="small" title={t('沒有量測時用這個；輸運時也放入這個濃度')}>
            {t('計畫用')} <input type="number" step={0.5} value={plan.boron.planning_ppm} onChange={(e) => setPlan({ ...plan, boron: { ...plan.boron, planning_ppm: num(e.target.value) } })} data-field="bnct-planning-ppm" /> ppm
          </label>
        </div>
        <div className="slab-row">
          <label className="small">
            {t('照射')} <input type="number" value={plan.boron.irradiation_start_min ?? ''} onChange={(e) => setPlan({ ...plan, boron: { ...plan.boron, irradiation_start_min: optNum(e.target.value) } })} aria-label={t('照射開始（min）')} />–
            <input type="number" value={plan.boron.irradiation_end_min ?? ''} onChange={(e) => setPlan({ ...plan, boron: { ...plan.boron, irradiation_end_min: optNum(e.target.value) } })} aria-label={t('照射結束（min）')} /> min
          </label>
        </div>
        <table className="planning-beams bnct-samples">
          <thead>
            <tr>
              <th>min</th>
              <th>ppm</th>
              <th>{t('前後')}</th>
              <th>{t('方法')}</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {plan.boron.samples.map((s, i) => (
              <tr key={i}>
                <td>
                  <input type="number" value={s.time_min} onChange={(e) => setPlan({ ...plan, boron: withSample(plan.boron, i, { time_min: num(e.target.value) }) })} aria-label={t('時間（min）')} />
                </td>
                <td>
                  <input type="number" step={0.1} value={s.ppm} onChange={(e) => setPlan({ ...plan, boron: withSample(plan.boron, i, { ppm: num(e.target.value) }) })} aria-label="ppm" />
                </td>
                <td>
                  <select value={s.role} onChange={(e) => setPlan({ ...plan, boron: withSample(plan.boron, i, { role: e.target.value as '' | 'pre' | 'post' }) })} aria-label={t('前後')}>
                    <option value="">–</option>
                    <option value="pre">{t('照射前')}</option>
                    <option value="post">{t('照射後')}</option>
                  </select>
                </td>
                <td>
                  <input type="text" value={s.method} onChange={(e) => setPlan({ ...plan, boron: withSample(plan.boron, i, { method: e.target.value }) })} aria-label={t('方法')} />
                </td>
                <td>
                  <button type="button" onClick={() => setPlan({ ...plan, boron: { ...plan.boron, samples: plan.boron.samples.filter((_, k) => k !== i) } })} aria-label={t('刪除')}>
                    ×
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        <div className="slab-row">
          <button type="button" onClick={() => setPlan({ ...plan, boron: addSample(plan.boron) })} data-action="bnct-add-sample">
            {t('加一個樣本')}
          </button>
          <button type="button" onClick={() => void previewBoron()} data-action="bnct-boron-preview">
            {t('算有效血硼')}
          </button>
          {pmp !== null && plan.boron.method === 'mean_pre_post' && <span className="small">{t('前後平均 {ppm} ppm', { ppm: fmt(pmp, 2) })}</span>}
        </div>
        {boronPreview && (
          <p className="small">
            {t('有效血硼 {ppm} ppm（{method}）', { ppm: fmt(boronPreview.ppm, 2), method: boronPreview.method })}
            {boronPreview.notes.length > 0 && <span className="muted"> {joinList(boronPreview.notes)}</span>}
          </p>
        )}
        <div className="slab-row">
          <select value={plan.tumour.ratio_source} onChange={(e) => setPlan({ ...plan, tumour: { ...plan.tumour, ratio_source: e.target.value as BnctPlan['tumour']['ratio_source'] } })} aria-label={t('腫瘤比的來源')} data-field="bnct-tumour-source">
            <option value="parameter_set">{t('腫瘤／血：參數組的預設')}</option>
            <option value="pet">{t('腫瘤／血 ＝ PET 的 T/N')}</option>
            <option value="fixed">{t('腫瘤／血：固定值')}</option>
          </select>
          {plan.tumour.ratio_source === 'pet' && (
            <>
              <label className="small">
                T/N <input type="number" step={0.1} value={plan.tumour.pet_tn ?? ''} onChange={(e) => setPlan({ ...plan, tumour: { ...plan.tumour, pet_tn: optNum(e.target.value) } })} data-field="bnct-pet-tn" />
              </label>
              <input type="text" value={plan.tumour.pet_reference} placeholder={t('T/N 的參考區（例：對側皮下）')} onChange={(e) => setPlan({ ...plan, tumour: { ...plan.tumour, pet_reference: e.target.value } })} aria-label={t('T/N 的參考區')} />
            </>
          )}
          {plan.tumour.ratio_source === 'fixed' && (
            <input type="number" step={0.1} value={plan.tumour.fixed_ratio ?? ''} onChange={(e) => setPlan({ ...plan, tumour: { ...plan.tumour, fixed_ratio: optNum(e.target.value) } })} aria-label={t('腫瘤／血比')} />
          )}
        </div>
      </section>

      <section className="bnct-weighting">
        <header className="slab-subheader">{t('加權與處方')}</header>
        <div className="slab-row">
          <select value={plan.parameter_set_id} onChange={(e) => setPlan({ ...plan, parameter_set_id: e.target.value })} aria-label={t('參數組')} data-field="bnct-parameter-set">
            {sets.map((s) => (
              <option key={s.set_id} value={s.set_id}>
                {s.name}
              </option>
            ))}
          </select>
        </div>
        {pset && (
          <details className="small">
            <summary>{parameterSetText(pset)}</summary>
            <ul>
              {[...pset.sources, ...pset.notes].map((x, i) => (
                <li key={i}>{x}</li>
              ))}
            </ul>
          </details>
        )}
        <p className="muted small">{t('不同參數組的 Gy-Eq 不能互相比較或相加。')}</p>
        <div className="slab-row">
          <label className="small">
            <input type="checkbox" checked={plan.prescription !== null} onChange={(e) => setPlan({ ...plan, prescription: e.target.checked ? { structure_id: plan.target_structure_id, metric: 'd80', dose_gy_eq: 20 } : null })} /> {t('處方')}
          </label>
          {plan.prescription && (
            <>
              <span className="small">{name(plan.prescription.structure_id)}</span>
              <select value={plan.prescription.metric} onChange={(e) => setPlan({ ...plan, prescription: { ...plan.prescription!, metric: e.target.value } })} aria-label={t('處方的指標')} data-field="bnct-rx-metric">
                {METRICS.map((m) => (
                  <option key={m} value={m}>
                    {metricLabel(m)}
                  </option>
                ))}
              </select>
              <input type="number" step={0.5} value={plan.prescription.dose_gy_eq} onChange={(e) => setPlan({ ...plan, prescription: { ...plan.prescription!, dose_gy_eq: num(e.target.value) } })} aria-label={t('處方劑量（Gy-Eq）')} data-field="bnct-rx-dose" />
              Gy-Eq
            </>
          )}
        </div>
        <ul className="planning-goal-list">
          {plan.constraints.map((c, i) => (
            <li key={i} className="planning-goal-row">
              <span className="planning-goal-structure">{name(c.structure_id)}</span>
              <select value={c.metric} onChange={(e) => setPlan({ ...plan, constraints: plan.constraints.map((x, k) => (k === i ? { ...x, metric: e.target.value } : x)) })} aria-label={t('指標')}>
                {METRICS.map((m) => (
                  <option key={m} value={m}>
                    {metricLabel(m)}
                  </option>
                ))}
              </select>
              ≤ <input type="number" step={0.5} value={c.limit_gy_eq} onChange={(e) => setPlan({ ...plan, constraints: plan.constraints.map((x, k) => (k === i ? { ...x, limit_gy_eq: num(e.target.value) } : x)) })} aria-label={t('限制劑量（Gy-Eq）')} /> Gy-Eq
              <span className="planning-goal-actions">
                <button type="button" onClick={() => setPlan({ ...plan, constraints: plan.constraints.filter((_, k) => k !== i) })} aria-label={t('刪除')}>
                  ×
                </button>
              </span>
            </li>
          ))}
        </ul>
        <div className="slab-row">
          <select value="" onChange={(e) => e.target.value && setPlan({ ...plan, constraints: [...plan.constraints, { structure_id: e.target.value, metric: 'max', limit_gy_eq: 12 }] })} aria-label={t('加入限制')} data-field="bnct-add-limit">
            <option value="">{t('加入限制…')}</option>
            {plan.structures.map((s) => (
              <option key={s.structure_id} value={s.structure_id}>
                {name(s.structure_id)}
              </option>
            ))}
          </select>
          <label className="small" title={t('照射量取處方與所有限制允許的最小值')}>
            <input type="checkbox" checked={plan.respect_limits} onChange={(e) => setPlan({ ...plan, respect_limits: e.target.checked })} /> {t('限制優先')}
          </label>
          <label className="small" title={t('空白 ＝ 由處方與限制決定')}>
            {t('照射量')} <input type="number" step={10} value={plan.exposure_mu ?? ''} onChange={(e) => setPlan({ ...plan, exposure_mu: optNum(e.target.value) })} data-field="bnct-exposure" /> MU
          </label>
        </div>
      </section>

      <section className="bnct-run">
        {problems.length > 0 && <p className="small warn">{joinList(problems)}</p>}
        <div className="slab-row">
          <button type="button" className="primary" disabled={busy !== null || problems.length > 0} onClick={() => void submit()} data-action="bnct-submit">
            {busy === 'submit' ? t('送出中…') : t('計算')}
          </button>
        </div>
      </section>

      <BnctResults api={api} base={base} reloadKey={jobsKey} parameterSets={sets} />
    </div>
  );
}
