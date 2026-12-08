/**
 * 逆向計畫（實驗用）右側欄：處方、條件與目標（硬限制／目標、優先序、權重）、模板、存檔；
 * 每條條件在選取的劑量（TPS、重算的、建議計畫的）上達成了沒。
 *
 * 草稿放在模組狀態（換面板不丟、換病例清掉）；存檔在伺服器（大家看得到、只有自己的能改）。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { joinList, t } from '../../../core/i18n';
import type { ViewerPanelProps } from '../../panels/types';
import { KbpSection } from './KbpSection';
import { OptimizeSection } from './OptimizeSection';
import {
  defaultGoal,
  draftProblems,
  EMPTY_SET,
  evaluableGoals,
  goalText,
  marginText,
  METRICS,
  opText,
  PLANNING_MODULE_ID,
  removeGoal,
  replaceGoal,
  roleText,
  sortedGoals,
  statusText,
  structureLabel,
  summaryText,
  targetsFirst,
  topRx,
  unitsOf,
  valueText,
  withMetric,
  type DoseEvaluation,
  type Goal,
  type GoalSet,
  type PlanningContext,
  type PlanningItem,
  type PlanningModuleState,
  type PlanningTemplate,
  type Prescription,
} from './model';
import { backendMessage } from '../../../core/transport/errors';
import { confirmDialog } from '../../components/confirmDialog';

const MAX_EVAL_DOSES = 4;
const EVAL_DEBOUNCE_MS = 400;

export function PlanningPanel({ api }: ViewerPanelProps): React.JSX.Element {
  const { studyId, layers } = api.state;
  const { http } = api;
  const st = (api.state.modules[PLANNING_MODULE_ID] as PlanningModuleState | undefined) ?? {};
  const set = useCallback((patch: Partial<PlanningModuleState>) => api.commands.setModuleState(PLANNING_MODULE_ID, patch), [api.commands]);
  // api.commands 跟著結構、圖層、版面、模組狀態重建：讀資料的 effect 不能依賴它（以前一重建就重抓，面板自己改狀態又重建 → 每秒上百次）
  const commandsRef = useRef(api.commands);
  commandsRef.current = api.commands;
  const draft = st.draft ?? EMPTY_SET;
  const base = studyId ? `/studies/${encodeURIComponent(studyId)}/planning` : '';
  const [ctx, setCtx] = useState<PlanningContext | null>(null);
  const [templates, setTemplates] = useState<PlanningTemplate[]>([]);
  const [templateNote, setTemplateNote] = useState('');
  const [items, setItems] = useState<PlanningItem[]>([]);
  const [templateId, setTemplateId] = useState('builtin:generic');
  const [busy, setBusy] = useState<string | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [evals, setEvals] = useState<DoseEvaluation[]>([]);
  const doses = useMemo(() => layers.filter((l) => l.kind === 'dose'), [layers]);
  const doseIds = (st.doseIds ?? doses.slice(0, MAX_EVAL_DOSES).map((l) => l.contentRef)).filter((id) => doses.some((l) => l.contentRef === id));

  const reloadItems = useCallback(async () => {
    if (!base) return;
    try {
      setItems((await http.getJson<{ items: PlanningItem[] }>(`${base}/items?kind=goalset`)).items);
    } catch {
      /* 清單只是補充 */
    }
  }, [http, base]);
  useEffect(() => {
    if (!base) return undefined;
    let cancelled = false;
    void http.getJson<PlanningContext>(`${base}/context`).then(
      (c) => !cancelled && setCtx(c),
      (e: unknown) => !cancelled && commandsRef.current.setError(t('讀不到病例的結構與處方：{msg}', { msg: backendMessage(e) })),
    );
    void http.getJson<{ templates: PlanningTemplate[]; note: string }>('/planning/templates').then(
      (r) => {
        if (cancelled) return;
        setTemplates(r.templates);
        setTemplateNote(r.note);
      },
      () => undefined,
    );
    void reloadItems();
    return () => {
      cancelled = true;
    };
  }, [http, base, reloadItems]);

  // 評估：條件或劑量一改就重算（連續改只打一次）
  const goalsKey = JSON.stringify(evaluableGoals(draft));
  const doseKey = doseIds.join('|');
  useEffect(() => {
    const goals = evaluableGoals(draft);
    if (!base || goals.length === 0 || doseIds.length === 0) {
      setEvals([]);
      return undefined;
    }
    let cancelled = false;
    const timer = window.setTimeout(() => {
      http.postJson<{ doses: DoseEvaluation[] }>(`${base}/evaluate`, { goals, dose_series_ids: doseIds }).then(
        (r) => !cancelled && setEvals(r.doses),
        (e: unknown) => !cancelled && api.commands.setError(t('評估條件失敗：{msg}', { msg: backendMessage(e) })),
      );
    }, EVAL_DEBOUNCE_MS);
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
    };
    // goalsKey／doseKey 代表內容；draft、doseIds 每次重畫都是新物件
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [goalsKey, doseKey, base, http]);

  const structures = ctx?.structures ?? [];
  const setDraft = (next: GoalSet): void => set({ draft: next });
  const apply = async (): Promise<void> => {
    if (!base) return;
    setBusy('apply');
    try {
      // 處方一律是使用者設定的（不從名稱或計畫推）
      const r = await http.postJson<GoalSet & { problems: string[] }>(`${base}/suggest`, {
        template_id: templateId,
        prescription: draft.prescription,
        fractions: draft.fractions,
      });
      setDraft({ template_id: templateId, fractions: r.fractions, prescription: r.prescription, goals: r.goals });
      set({ itemId: null, itemVersion: null, name: templates.find((x) => x.template_id === templateId)?.name ?? '' });
      if (r.problems.length) api.commands.setNotice(joinList(r.problems));
    } catch (e) {
      api.commands.setError(t('套用模板失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const save = async (asNew: boolean): Promise<void> => {
    if (!base) return;
    setBusy('save');
    try {
      const body = { template_id: draft.template_id, fractions: draft.fractions, prescription: draft.prescription, goals: draft.goals };
      const name = st.name || t('條件組');
      const mine = items.find((i) => i.item_id === st.itemId && i.mine);
      const saved = mine && !asNew
        ? await http.patchJson<PlanningItem>(`${base}/items/${encodeURIComponent(mine.item_id)}`, { name, body, version: st.itemVersion })
        : await http.postJson<PlanningItem>(`${base}/items`, { kind: 'goalset', name: asNew && mine ? t('{name}（複本）', { name }) : name, body });
      set({ itemId: saved.item_id, itemVersion: saved.version, name: saved.name });
      await reloadItems();
      api.commands.setNotice(t('條件組已存檔'));
    } catch (e) {
      api.commands.setError(t('存檔失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const open = (itemId: string): void => {
    const it = items.find((i) => i.item_id === itemId);
    if (!it) {
      set({ draft: null, itemId: null, itemVersion: null, name: '' });
      return;
    }
    set({ draft: it.body, itemId: it.item_id, itemVersion: it.version, name: it.name });
  };
  const remove = async (): Promise<void> => {
    const mine = items.find((i) => i.item_id === st.itemId && i.mine);
    if (!mine || !base) return;
    if (!(await confirmDialog(t('刪除條件組「{name}」？', { name: mine.name }), { okLabel: t('刪除'), danger: true }))) return;
    try {
      await http.deleteJson(`${base}/items/${encodeURIComponent(mine.item_id)}`);
      set({ itemId: null, itemVersion: null });
      await reloadItems();
    } catch (e) {
      api.commands.setError(t('刪除失敗：{msg}', { msg: backendMessage(e) }));
    }
  };
  const current = items.find((i) => i.item_id === st.itemId);
  const problems = draftProblems(draft);
  const rx = topRx(draft);
  const rxReady = rx !== null && (draft.fractions ?? 0) > 0;
  const resultOf = (doseId: string, goalId: string) => evals.find((e) => e.series_id === doseId)?.results?.find((r) => r.goal_id === goalId);
  const doseLabel = (id: string): string => doses.find((l) => l.contentRef === id)?.label ?? id.slice(-6);

  return (
    <div className="slab-panel planning-panel">
      <header className="slab-header">
        {t('逆向計畫')} <span className="badge experimental">{t('實驗用')}</span>
      </header>
      <p className="muted small">{t('設定 target 的目標劑量與 OAR 的耐受劑量：硬限制一定要滿足，目標在滿足硬限制後盡量做好。建議計畫供參考與挑選，修改與核可在臨床 TPS 上做。')}</p>

      <section className="planning-sets">
        <div className="slab-row">
          <select value={st.itemId ?? ''} onChange={(e) => open(e.target.value)} aria-label={t('條件組')} data-field="planning-goalset">
            <option value="">{st.draft ? t('（未存檔的草稿）') : t('（新的條件組）')}</option>
            {items.map((i) => (
              <option key={i.item_id} value={i.item_id}>
                {i.name}
                {i.mine ? '' : ` — ${i.owner}`}
              </option>
            ))}
          </select>
        </div>
        <div className="slab-row">
          <input type="text" value={st.name ?? ''} placeholder={t('名稱')} onChange={(e) => set({ name: e.target.value })} aria-label={t('名稱')} data-field="planning-name" />
          <button type="button" className="primary" disabled={busy !== null || draft.goals.length === 0 || (current !== undefined && !current.mine)} onClick={() => void save(false)} data-action="planning-save">
            {t('存檔')}
          </button>
          <button type="button" disabled={busy !== null || draft.goals.length === 0} onClick={() => void save(true)} data-action="planning-save-as" title={current && !current.mine ? t('別人的條件組：複製一份成自己的') : undefined}>
            {current && !current.mine ? t('複製成我的') : t('另存')}
          </button>
          {current?.mine && (
            <button type="button" onClick={() => void remove()} data-action="planning-delete">
              {t('刪除')}
            </button>
          )}
        </div>
      </section>

      <PrescriptionEditor draft={draft} structures={structures} onChange={setDraft} />

      <section className="planning-template">
        <div className="slab-row">
          <select value={templateId} onChange={(e) => setTemplateId(e.target.value)} aria-label={t('模板')} data-field="planning-template">
            {templates.map((x) => (
              <option key={x.template_id} value={x.template_id}>
                {x.name}
              </option>
            ))}
          </select>
          <button
            type="button"
            disabled={busy !== null || !ctx || !rxReady}
            onClick={() => void apply()}
            data-action="planning-apply-template"
            title={rxReady ? t('從處方與結構名稱（TG-263）帶出條件；會取代目前的草稿') : t('先在上面加靶區、填處方劑量與分次數')}
          >
            {busy === 'apply' ? t('套用中…') : t('套用模板')}
          </button>
        </div>
        {templateNote && <p className="muted small">{templateNote}</p>}
      </section>

      <section className="planning-goals">
        <header className="slab-subheader">{t('條件與目標')}</header>
        {problems.map((p) => (
          <p key={p} className="warning small">
            {p}
          </p>
        ))}
        {doses.length > 0 && (
          <div className="slab-row planning-doses">
            <span className="muted small">{t('評估劑量')}</span>
            {doses.map((l) => (
              <label key={l.contentRef} className="small">
                <input
                  type="checkbox"
                  checked={doseIds.includes(l.contentRef)}
                  disabled={!doseIds.includes(l.contentRef) && doseIds.length >= MAX_EVAL_DOSES}
                  onChange={(e) => set({ doseIds: e.target.checked ? [...doseIds, l.contentRef] : doseIds.filter((x) => x !== l.contentRef) })}
                  data-field="planning-eval-dose"
                />{' '}
                {l.label}
              </label>
            ))}
          </div>
        )}
        {evals.map((e) => (
          <p key={e.series_id} className="small planning-eval-summary" data-dose={e.series_id}>
            {t('{dose}：{summary}', { dose: doseLabel(e.series_id), summary: e.error ?? summaryText(e.summary) })}
          </p>
        ))}
        <ul className="planning-goal-list">
          {sortedGoals(draft, structures).map((g) => (
            <li key={g.goal_id} data-goal={g.goal_id} data-role={g.role} className={g.structure_id ? '' : 'unmatched'}>
              {editing === g.goal_id ? (
                <GoalEditor goal={g} structures={structures} onChange={(next) => setDraft(replaceGoal(draft, next))} onDone={() => setEditing(null)} />
              ) : (
                <div className="planning-goal-row">
                  <span className="planning-goal-structure">{g.structure}</span>
                  <span className="planning-goal-text">{goalText(g)}</span>
                  <span className={`planning-role ${g.role}`} title={g.source || undefined}>
                    {roleText(g.role)}
                    {g.role === 'objective' ? ` P${g.priority}` : ''}
                  </span>
                  <span className="planning-goal-actions">
                    <button type="button" onClick={() => setEditing(g.goal_id)} data-action="planning-edit-goal" aria-label={t('編輯')}>
                      {t('編輯')}
                    </button>
                    <button type="button" onClick={() => setDraft(removeGoal(draft, g.goal_id))} data-action="planning-remove-goal" aria-label={t('刪除')}>
                      ×
                    </button>
                  </span>
                  {doseIds.map((id) => {
                    const r = resultOf(id, g.goal_id);
                    return r ? (
                      <span key={id} className={`planning-result ${r.status}`} title={`${doseLabel(id)} · ${statusText(r)}`} data-dose={id} data-status={r.status}>
                        {doseIds.length > 1 ? `${doseLabel(id)}: ` : ''}
                        {valueText(g, r)} {r.margin !== null ? `(${marginText(g, r)})` : ''}
                      </span>
                    ) : null;
                  })}
                </div>
              )}
            </li>
          ))}
        </ul>
        <AddGoal structures={structures} rx={rx} prescription={draft.prescription} onAdd={(g) => {
          setDraft({ ...draft, goals: [...draft.goals, g] });
          setEditing(g.goal_id);
        }} />
      </section>

      {base && <KbpSection api={api} base={base} draft={draft} onChange={setDraft} />}
      <OptimizeSection api={api} ctx={ctx} draft={draft} />
    </div>
  );
}

function PrescriptionEditor({ draft, structures, onChange }: { draft: GoalSet; structures: PlanningContext['structures']; onChange: (s: GoalSet) => void }): React.JSX.Element | null {
  if (structures.length === 0 && draft.prescription.length === 0) return null;
  const setRx = (i: number, patch: Partial<Prescription>): void =>
    onChange({ ...draft, prescription: draft.prescription.map((p, k) => (k === i ? { ...p, ...patch, source: 'user' } : p)) });
  const removeRx = (i: number): void => onChange({ ...draft, prescription: draft.prescription.filter((_, k) => k !== i) });
  const taken = new Set(draft.prescription.map((p) => p.structure_id));
  const byId = new Map(structures.map((x) => [x.structure_id, x]));
  const fractions = draft.fractions ?? 0;
  return (
    <section className="planning-rx">
      <header className="slab-subheader">{t('處方')}</header>
      <p className="muted small">{t('靶區、處方劑量（整個療程的總劑量）與分次數都由你設定；設定好再套用模板。')}</p>
      {draft.prescription.length === 0 && <p className="muted small">{t('還沒有靶區：從下面選結構、填總劑量後按「加為靶區」。')}</p>}
      {draft.prescription.map((p, i) => {
        const perFraction = p.dose_gy !== null && p.dose_gy > 0 && fractions > 0 ? p.dose_gy / fractions : null;
        return (
          <div key={p.structure_id} className="slab-row" data-rx={p.structure_id}>
            <span className="planning-goal-structure">{p.name}</span> <RoiType s={byId.get(p.structure_id)} />
            <input
              type="number"
              min={0}
              step={0.1}
              value={p.dose_gy ?? ''}
              onChange={(e) => setRx(i, { dose_gy: e.target.value === '' ? null : Number(e.target.value) })}
              aria-label={t('{name} 的處方劑量', { name: p.name })}
              data-field="planning-rx-dose"
            />{' '}
            Gy
            {perFraction !== null && (
              <span className="muted small" data-field="planning-rx-per-fraction">
                {' '}
                {t('每次 {gy} Gy', { gy: perFraction.toFixed(2) })}
              </span>
            )}
            <button type="button" className="small" onClick={() => removeRx(i)} aria-label={t('移除 {name} 的處方', { name: p.name })} data-action="planning-rx-remove">
              ×
            </button>
          </div>
        );
      })}
      <AddTarget
        structures={structures.filter((x) => !taken.has(x.structure_id))}
        onAdd={(s, dose) => onChange({ ...draft, prescription: [...draft.prescription, { structure_id: s.structure_id, name: s.name, dose_gy: dose, source: 'user' }] })}
      />
      <div className="slab-row">
        <span className="muted small">{t('分次數')}</span>
        <input type="number" min={1} max={100} value={draft.fractions ?? ''} onChange={(e) => onChange({ ...draft, fractions: e.target.value === '' ? null : Number(e.target.value) })} aria-label={t('分次數')} data-field="planning-fractions" />
      </div>
      <p className="muted small">{t('改了處方或加了靶區之後，模板帶出來的條件不會跟著改：要的話再套用一次模板（靶區的覆蓋與熱點條件會照處方帶出來）。')}</p>
    </section>
  );
}

/** ROI 類型：RTSTRUCT 寫的 RTROIInterpretedType；沒寫的照名稱推（標「推測」）。 */
function RoiType({ s }: { s: PlanningContext['structures'][number] | undefined }): React.JSX.Element | null {
  if (!s?.roi_type) return null;
  const guessed = s.roi_type_source !== 'rtstruct';
  return (
    <span
      className={`badge roi-type${guessed ? ' guessed' : ''}`}
      title={guessed ? t('RTSTRUCT 沒寫類型：照名稱推測') : t('RTSTRUCT 的 ROI 類型（RTROIInterpretedType）')}
      data-field="planning-roi-type"
    >
      {s.roi_type}
      {guessed ? t('（推測）') : ''}
    </span>
  );
}

function GoalEditor({ goal, structures, onChange, onDone }: { goal: Goal; structures: PlanningContext['structures']; onChange: (g: Goal) => void; onDone: () => void }): React.JSX.Element {
  const p = goal.params;
  const setParam = (k: string, v: number | string): void => onChange({ ...goal, params: { ...p, [k]: v } });
  return (
    <div className="planning-goal-editor">
      <div className="slab-row">
        <select
          value={goal.structure_id}
          onChange={(e) => {
            const s = structures.find((x) => x.structure_id === e.target.value);
            onChange({ ...goal, structure_id: e.target.value, structure: s?.name ?? goal.structure });
          }}
          aria-label={t('結構')}
          data-field="planning-goal-structure"
        >
          <option value="">{t('（選結構：{name}）', { name: goal.structure })}</option>
          {structures.map((s) => (
            <option key={s.structure_id} value={s.structure_id}>
              {structureLabel(s)}
              {s.standard_name && s.standard_name !== s.name ? ` (${s.standard_name})` : ''}
            </option>
          ))}
        </select>
        <select value={goal.metric} onChange={(e) => onChange(withMetric(goal, e.target.value as Goal['metric']))} aria-label={t('指標')} data-field="planning-goal-metric">
          {METRICS.map((m) => (
            <option key={m.metric} value={m.metric}>
              {t(m.label)}
            </option>
          ))}
        </select>
      </div>
      <div className="slab-row">
        {goal.metric === 'max' && <ParamInput label={t('體積 cc（0 ＝ 體素最大值）')} value={p['near_max_cc']} onChange={(v) => setParam('near_max_cc', v)} />}
        {goal.metric === 'min' && <ParamInput label={t('體積 cc（0 ＝ 體素最小值）')} value={p['near_min_cc']} onChange={(v) => setParam('near_min_cc', v)} />}
        {goal.metric === 'dose_at_volume' && (
          <>
            <ParamInput label={t('體積')} value={p['volume']} onChange={(v) => setParam('volume', v)} />
            <select value={String(p['volume_unit'] ?? '%')} onChange={(e) => setParam('volume_unit', e.target.value)} aria-label={t('體積單位')}>
              <option value="%">%</option>
              <option value="cc">cc</option>
            </select>
          </>
        )}
        {goal.metric === 'volume_at_dose' && <ParamInput label={t('劑量 Gy')} value={p['dose_gy']} onChange={(v) => setParam('dose_gy', v)} />}
        {goal.metric === 'geud' && <ParamInput label="a" value={p['a']} onChange={(v) => setParam('a', v)} />}
        {goal.metric === 'ci' && <ParamInput label={t('參考劑量 Gy（0 ＝ 處方）')} value={p['dose_gy']} onChange={(v) => setParam('dose_gy', v)} />}
      </div>
      <div className="slab-row">
        <select value={goal.op} onChange={(e) => onChange({ ...goal, op: e.target.value as Goal['op'] })} aria-label={t('比較')} data-field="planning-goal-op">
          {(['<=', '>='] as const).map((o) => (
            <option key={o} value={o}>
              {opText(o)}
            </option>
          ))}
        </select>
        <input type="number" step={0.1} value={goal.value} onChange={(e) => onChange({ ...goal, value: Number(e.target.value) })} aria-label={t('數值')} data-field="planning-goal-value" />
        {unitsOf(goal.metric).length > 1 ? (
          <select value={goal.unit} onChange={(e) => onChange({ ...goal, unit: e.target.value })} aria-label={t('單位')}>
            {unitsOf(goal.metric).map((u) => (
              <option key={u} value={u}>
                {u}
              </option>
            ))}
          </select>
        ) : (
          <span>{goal.unit}</span>
        )}
      </div>
      <div className="slab-row">
        <select value={goal.role} onChange={(e) => onChange({ ...goal, role: e.target.value as Goal['role'] })} aria-label={t('角色')} data-field="planning-goal-role" title={t('硬限制：一定要滿足（做不到就報告衝突，不偷偷放寬）；目標：滿足硬限制之後盡量做好')}>
          <option value="constraint">{t('硬限制')}</option>
          <option value="objective">{t('目標')}</option>
        </select>
        {goal.role === 'objective' && (
          <>
            <label className="small">
              {t('優先序')}{' '}
              <select value={goal.priority} onChange={(e) => onChange({ ...goal, priority: Number(e.target.value) })} data-field="planning-goal-priority">
                {[1, 2, 3, 4, 5].map((n) => (
                  <option key={n} value={n}>
                    {n}
                  </option>
                ))}
              </select>
            </label>
            <ParamInput label={t('權重')} value={goal.weight} onChange={(v) => onChange({ ...goal, weight: Number(v) || 1 })} />
          </>
        )}
        <button type="button" onClick={onDone} data-action="planning-goal-done">
          {t('完成')}
        </button>
      </div>
      {goal.source && <p className="muted small">{t('出處：{src}', { src: goal.source })}</p>}
    </div>
  );
}

function ParamInput({ label, value, onChange }: { label: string; value: number | string | undefined; onChange: (v: number) => void }): React.JSX.Element {
  return (
    <label className="small">
      {label} <input type="number" step="any" value={value ?? ''} onChange={(e) => onChange(Number(e.target.value))} />
    </label>
  );
}

/** 加靶區：任何結構都可以（類型是 PTV／CTV／GTV 的排前面），自己填處方劑量。 */
function AddTarget({ structures, onAdd }: { structures: PlanningContext['structures']; onAdd: (s: PlanningContext['structures'][number], dose: number) => void }): React.JSX.Element {
  const [sid, setSid] = useState('');
  const [dose, setDose] = useState('');
  const s = structures.find((x) => x.structure_id === sid);
  const value = Number(dose);
  return (
    <div className="slab-row planning-add-target">
      <select value={sid} onChange={(e) => setSid(e.target.value)} aria-label={t('加為靶區的結構')} data-field="planning-rx-structure">
        <option value="">{t('加靶區…')}</option>
        {targetsFirst(structures).map((x) => (
          <option key={x.structure_id} value={x.structure_id}>
            {structureLabel(x)}
          </option>
        ))}
      </select>
      <input type="number" min={0} step={0.1} value={dose} onChange={(e) => setDose(e.target.value)} aria-label={t('新靶區的處方劑量')} data-field="planning-rx-new-dose" />{' '}
      Gy
      <button
        type="button"
        disabled={!s || !(value > 0)}
        onClick={() => {
          if (!s || !(value > 0)) return;
          onAdd(s, value);
          setSid('');
          setDose('');
        }}
        data-action="planning-rx-add"
      >
        {t('加為靶區')}
      </button>
    </div>
  );
}

function AddGoal({ structures, rx, prescription, onAdd }: { structures: PlanningContext['structures']; rx: number | null; prescription: GoalSet['prescription']; onAdd: (g: Goal) => void }): React.JSX.Element {
  const [sid, setSid] = useState('');
  return (
    <div className="slab-row planning-add-goal">
      <select value={sid} onChange={(e) => setSid(e.target.value)} aria-label={t('新增條件的結構')} data-field="planning-add-structure">
        <option value="">{t('選結構…')}</option>
        {structures.map((s) => (
          <option key={s.structure_id} value={s.structure_id}>
            {structureLabel(s)}
          </option>
        ))}
      </select>
      <button
        type="button"
        disabled={!sid}
        onClick={() => {
          const s = structures.find((x) => x.structure_id === sid);
          if (s) onAdd(defaultGoal(s, rx, prescription.find((p) => p.structure_id === s.structure_id)?.dose_gy ?? null));
        }}
        data-action="planning-add-goal"
      >
        {t('新增條件')}
      </button>
    </div>
  );
}
