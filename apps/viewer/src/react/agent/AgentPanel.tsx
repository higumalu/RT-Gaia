/**
 * Agent 面板（右側欄）：①開始 ②計畫 ③圈 ④交代。
 *
 * - 開始：選 Agent（管理員設的）、貼病人概述或點範本（副駕駛）；也可以選「對話」。自動駕駛不在這裡：外部 agent 經
 *   MCP 走 Agent 專用通道，進度、暫停、停止在「過去的執行」。
 * - 計畫：停在清單等人按開始（可改、可加）；執行中仍可加、可跳過。
 * - 圈：進度表（點一列跳到那個結構）、它這一步看到的圖、動作、體積變化；思考收起來。
 * - 交代：審閱表（體積、常見範圍、重疊、接受／重畫／刪除）＋ Agent 的交代。
 * 隨時：暫停、我來接手、停止；要人確認的指令在這裡問。人一動影像，Agent 就暫停（不搶操作）。
 */

import { useEffect, useMemo, useState } from 'react';

import { msg, t } from '../../core/i18n';
import type { ViewerApi } from '../../core';
import type { ViewerPanelProps } from '../panels/types';
import type { RunRecord } from './agentApi';
import { AgentHistory } from './AgentHistory';
import { AgentReview } from './AgentReview';
import {
  addRoi,
  agentState,
  answerApprove,
  answerConfirm,
  bindApi,
  endChat,
  loadConfig,
  pause,
  resume,
  say,
  skipRoi,
  start,
  stop,
  subscribeAgent,
  userInterfered,
} from './controller';
import { registerAgentOverlay } from './overlay';
import { gotoShownSlice } from './viewerCommands';
import type { PlanningView, RoiPlan, RoiState, RoiStatus } from './runner';

export const TEMPLATES: readonly { label: string; text: string }[] = [
  { label: msg('圈全部 OAR＋目標'), text: msg('請把這個放療計畫需要的目標與危及器官 ROI 都圈出來。') },
  { label: msg('只圈 OAR'), text: msg('只圈危及器官（OAR），目標先不要畫。') },
];

export const STATUS_LABEL: Record<RoiStatus, string> = {
  waiting: msg('等待'),
  drawing: msg('進行中'),
  done: msg('完成'),
  confirm: msg('待醫師確認'),
  check: msg('要看'),
  failed: msg('失敗'),
  skipped: msg('跳過'),
};

const STATUS_ICON: Record<RoiStatus, string> = { waiting: '○', drawing: '▶', done: '✔', confirm: '◆', check: '⚠', failed: '✖', skipped: '–' };

function useAgent(): ReturnType<typeof agentState> {
  const [, bump] = useState(0);
  useEffect(() => subscribeAgent(() => bump((n) => n + 1)), []);
  return agentState();
}

const PHASES = [msg('開始'), msg('計畫'), msg('圈'), msg('交代')] as const;
/** 圈完接著做計畫的執行多一段「處方與劑量」。 */
const PHASES_WITH_PLAN = [msg('開始'), msg('計畫'), msg('圈'), msg('處方與劑量'), msg('交代')] as const;

function phaseIndex(s: ReturnType<typeof agentState>): number {
  if (s.status === 'idle' || s.status === 'starting') return 0;
  const p = s.view?.phase;
  const withPlan = s.view?.planning != null;
  if (p === 'plan' || p === 'approve') return 1;
  if (p === 'locate' || p === 'draw') return 2;
  if (p === 'planning') return 3;
  return withPlan ? 4 : 3;
}

const STAGE_TEXT: Record<PlanningView['stage'], string> = {
  rx: msg('定處方'),
  goals: msg('套模板、存條件'),
  optimize: msg('最佳化中'),
  evaluate: msg('載入劑量、評估'),
  done: msg('完成'),
  failed: msg('沒做完'),
};

/** 計畫那一段：處方（等醫師確認）、條件、最佳化進度、挑的候選與達成狀況。 */
function PlanningProgress({ p }: { p: PlanningView }): React.JSX.Element {
  return (
    <section className="agent-planning">
      <h4>
        {t('處方與劑量')} · {t(STAGE_TEXT[p.stage])}
        {p.stage === 'optimize' && ` ${p.percent}%`}
      </h4>
      {p.prescription && (
        <p>
          {t('處方：{rx}（等醫師確認）', { rx: p.prescription })}
          {p.why && <span className="muted small"> — {p.why}</span>}
        </p>
      )}
      {p.template && (
        <p className="muted small">
          {t('條件：模板 {template}，{n} 條', { template: p.template, n: p.goals })}
          {p.unmatched.length > 0 && ` · ${t('沒有結構的：{names}', { names: p.unmatched.join(', ') })}`}
        </p>
      )}
      {p.candidate && <p>{t('計畫：{c}；硬限制 {cons}，目標 {obj}', { c: p.candidate, cons: p.constraints ?? '', obj: p.objectives ?? '' })}</p>}
      {p.notMet.length > 0 && (
        <ul className="small agent-planning-fails">
          {p.notMet.slice(0, 8).map((g) => (
            <li key={g}>{g}</li>
          ))}
        </ul>
      )}
      {p.stage === 'done' && <p className="muted small">{t('劑量已載入「劑量」面板（暫存）；條件組與最佳化在「逆向計畫」面板。研究用、demo 機型，不能拿來治療。')}</p>}
      {p.note && <p className="warning small">{p.note}</p>}
    </section>
  );
}

export function AgentPanel({ api }: ViewerPanelProps): React.JSX.Element {
  bindApi(api);
  const s = useAgent();
  useEffect(() => {
    void loadConfig();
  }, []);
  // 只依賴 overlay 註冊表（固定的）：依賴每次 render 都是新的 api 會一直取消再註冊，註冊又觸發 render → 迴圈
  const { overlay } = api;
  useEffect(() => registerAgentOverlay(overlay), [overlay]);
  // 人在影像上動了 → 暫停（agent 的動作不經 DOM 事件，所以這裡收到的都是人）
  useEffect(() => {
    const onInput = (e: Event): void => {
      if (!e.isTrusted) return;
      const target = e.target as Element | null;
      // 滑鼠、滾輪落在影像上；鍵盤（換片、刪除…）的焦點在影像格上
      if (target?.closest?.(e.type === 'keydown' ? '.viewport' : '.viewport-canvas-host')) userInterfered();
    };
    document.addEventListener('pointerdown', onInput, true);
    document.addEventListener('wheel', onInput, true);
    document.addEventListener('keydown', onInput, true);
    return () => {
      document.removeEventListener('pointerdown', onInput, true);
      document.removeEventListener('wheel', onInput, true);
      document.removeEventListener('keydown', onInput, true);
    };
  }, []);
  const active = s.status === 'running' || s.status === 'paused' || s.status === 'starting';
  const step = phaseIndex(s);
  const phone = api.state.formFactor === 'phone';
  // 圈完了：先審閱（開始新的收起來）
  const reviewing = s.status === 'ended' && s.view !== null && s.view.rois.some((r) => r.structureId !== null);
  const profile = s.config?.profiles.find((p) => p.id === s.run?.profile_id) ?? null;

  return (
    <div className="panel agent-panel">
      {s.configError && <p className="warning">{t('讀不到 Agent 設定：{e}', { e: s.configError })}</p>}
      {s.config && !s.config.enabled && <p className="warning">{t('管理員關閉了 Agent')}</p>}
      {s.config?.enabled && s.config.profiles.length === 0 && <p className="notice">{t('還沒有可以用的 Agent：請管理員在「管理 → Agent」加一個模型連線。')}</p>}

      {s.run && (
        <div className="agent-head">
          <strong>{s.run.profile_name}</strong>
          <span className="muted small">
            {s.run.model} · {profile?.local ? t('本機、不出網') : t('雲端')} · {s.run.mode === 'copilot' ? t('副駕駛') : t('自動駕駛')}
          </span>
        </div>
      )}
      <ol className="agent-phases">
        {(s.view?.planning ? PHASES_WITH_PLAN : PHASES).map((p, i) => (
          <li key={p} data-state={i < step ? 'done' : i === step ? 'current' : 'todo'}>
            {i + 1} {t(p)}
          </li>
        ))}
      </ol>

      {!active && !reviewing && (phone ? <p className="muted small">{t('手機上只能看進度與審閱；請在電腦或平板上開始')}</p> : <StartForm api={api} />)}
      {s.error && <p className="warning">{s.error}</p>}

      {active && s.pausedReason && <p className="notice agent-paused">{s.pausedReason}</p>}
      {s.view?.thinking && s.status === 'running' && <p className="muted small agent-thinking">{t('Agent 在想…')}</p>}

      {s.approve && <ApproveList rois={s.approve} />}
      {s.confirm && (
        <div className="agent-confirm" role="alertdialog">
          <p>
            {t('Agent 要執行「{title}」', { title: t(s.confirm.title) })}
            <code className="small">{JSON.stringify(s.confirm.args).slice(0, 160)}</code>
          </p>
          <div className="buttons">
            <button type="button" className="ok" onClick={() => answerConfirm('once')}>
              {t('允許一次')}
            </button>
            <button type="button" onClick={() => answerConfirm('always')}>
              {t('這次執行都允許')}
            </button>
            <button type="button" className="danger" onClick={() => answerConfirm('deny')}>
              {t('拒絕')}
            </button>
          </div>
        </div>
      )}

      {s.view && s.view.rois.length > 0 && !reviewing && <Progress api={api} rois={s.view.rois} derived={s.view.derived} running={active} />}
      {s.view?.current && <CurrentStep />}
      {s.view?.planning && <PlanningProgress p={s.view.planning} />}
      {s.run?.kind === 'chat' && <ChatView active={active} />}

      {active && (
        <div className="buttons agent-controls">
          {s.status === 'paused' ? (
            <button type="button" className="ok" onClick={resume}>
              {t('▶ 繼續')}
            </button>
          ) : (
            <button type="button" onClick={() => pause(t('已暫停'))} disabled={s.status !== 'running'}>
              {t('⏸ 暫停')}
            </button>
          )}
          <button
            type="button"
            onClick={() => pause(t('你接手了：畫面與工具交給你，弄好按「繼續」讓 Agent 接著做'))}
            disabled={s.status !== 'running'}
            title={t('Agent 停下來，畫面與 nnInteractive 交給你；弄好按「繼續」')}
          >
            {t('✋ 我來接手')}
          </button>
          <button type="button" className="danger" onClick={stop}>
            {t('■ 停止')}
          </button>
          {s.run?.kind === 'chat' && (
            <button type="button" onClick={() => void endChat()}>
              {t('結束對話')}
            </button>
          )}
        </div>
      )}

      {reviewing && s.view && <AgentReview key={s.run?.run_id ?? ''} api={api} view={s.view} run={s.run} />}
      {reviewing && !phone && (
        <details className="agent-new-run">
          <summary>{t('開始新的執行')}</summary>
          <StartForm api={api} />
        </details>
      )}
      {!active && <AgentHistory api={api} current={s.run} />}
    </div>
  );
}

function StartForm({ api }: { api: ViewerApi }): React.JSX.Element {
  const s = agentState();
  const profiles = s.config?.profiles ?? [];
  const [profileId, setProfileId] = useState('');
  const [kind, setKind] = useState<'contour' | 'chat'>('contour');
  const [summary, setSummary] = useState('');
  const [plan, setPlan] = useState(false);
  const chosen = profiles.find((p) => p.id === profileId) ?? profiles[0] ?? null;
  const phone = api.state.formFactor === 'phone';
  const noCase = api.state.studyId === null;
  const canContour = chosen?.vision !== false;
  const disabled = chosen === null || noCase || phone || !s.config?.enabled || (kind === 'contour' && (!summary.trim() || !canContour));
  return (
    <section className="agent-start">
      <label>
        {t('Agent')}
        <select value={chosen?.id ?? ''} onChange={(e) => setProfileId(e.target.value)}>
          {profiles.map((p) => (
            <option key={p.id} value={p.id}>
              {t('{name}（{model}，{where}）', { name: p.name, model: p.model, where: p.local ? t('本機') : t('雲端') })}
            </option>
          ))}
        </select>
      </label>
      <div className="agent-row">
        <label>
          <input type="radio" checked={kind === 'contour'} onChange={() => setKind('contour')} /> {t('依病人概述圈 ROI')}
        </label>
        <label>
          <input type="radio" checked={kind === 'chat'} onChange={() => setKind('chat')} /> {t('對話')}
        </label>
      </div>
      {kind === 'contour' && (
        <p className="muted small agent-copilot-note">
          {t('副駕駛：先列 ROI 清單等你確認，你看著它圈。要 Agent 自己做到完（自動駕駛），請用外部 Agent（Claude Code、Codex…）經 MCP 連進來（帳號選單 → Agent 金鑰）；進度、暫停、停止都在下面「過去的執行」。')}
        </p>
      )}
      <textarea
        rows={kind === 'contour' ? 6 : 3}
        placeholder={kind === 'contour' ? t('病人概述：診斷、分期、位置、大小、治療計畫…') : t('想請 Agent 做什麼？')}
        value={summary}
        onChange={(e) => setSummary(e.target.value)}
      />
      {kind === 'contour' && (
        <div className="agent-row">
          {TEMPLATES.map((tpl) => (
            <button key={tpl.label} type="button" className="linkish small" onClick={() => setSummary((v) => (v.trim() ? `${v.trim()}\n${t(tpl.text)}` : t(tpl.text)))}>
              + {t(tpl.label)}
            </button>
          ))}
        </div>
      )}
      {kind === 'contour' && (
        <label className="agent-row" title={t('圈完、做完推得的結構之後：Agent 依概述定處方，套部位的條件模板，送最佳化，載入挑出的計畫的劑量並評估。處方等醫師確認。')}>
          <input type="checkbox" checked={plan} onChange={(e) => setPlan(e.target.checked)} data-action="agent-plan" /> {t('圈完接著做計畫（處方、最佳化、劑量）')}
        </label>
      )}
      {phone && <p className="muted small">{t('手機上只能看進度與審閱；請在電腦或平板上開始')}</p>}
      {noCase && <p className="muted small">{t('先開一個病例')}</p>}
      {chosen && !canContour && kind === 'contour' && <p className="warning small">{t('這個 Agent 不能看圖，只能對話')}</p>}
      <button
        type="button"
        className="ok"
        disabled={disabled}
        onClick={() => void start({ profileId: chosen!.id, kind, summary, plan: kind === 'contour' && plan })}
      >
        {kind === 'contour' ? t('開始') : t('開始對話')}
      </button>
    </section>
  );
}

function ApproveList({ rois }: { rois: RoiPlan[] }): React.JSX.Element {
  const [rows, setRows] = useState(() => rois.map((r) => ({ ...r, keep: true })));
  const [extra, setExtra] = useState('');
  const update = (i: number, patch: Partial<(typeof rows)[number]>): void => setRows((xs) => xs.map((x, j) => (j === i ? { ...x, ...patch } : x)));
  return (
    <section className="agent-approve">
      <h4>{t('Agent 列的清單：看過再開始')}</h4>
      <table className="agent-table">
        <tbody>
          {rows.map((r, i) => (
            <tr key={`${r.name}-${i}`} className={r.keep ? '' : 'muted'}>
              <td>
                <input type="checkbox" checked={r.keep} onChange={(e) => update(i, { keep: e.target.checked })} />
              </td>
              <td>
                <input value={r.name} onChange={(e) => update(i, { name: e.target.value })} />
              </td>
              <td>
                <select value={r.type} onChange={(e) => update(i, { type: e.target.value as RoiPlan['type'] })}>
                  <option value="oar">OAR</option>
                  <option value="target">{t('目標')}</option>
                </select>
              </td>
              <td>
                <select value={r.method} onChange={(e) => update(i, { method: e.target.value as RoiPlan['method'] })}>
                  <option value="draw">{t('畫')}</option>
                  <option value="derived">{t('推得')}</option>
                  <option value="op">{t('從影像算')}</option>
                  <option value="model">{t('模型')}</option>
                </select>
              </td>
              <td className="muted small" title={r.why}>
                {r.description}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="agent-row">
        <input placeholder={t('加一個（例：Body、Lungs-GTV）')} value={extra} onChange={(e) => setExtra(e.target.value)} />
        <button
          type="button"
          disabled={!extra.trim()}
          onClick={() => {
            setRows((xs) => [...xs, { name: extra.trim(), type: 'oar', method: 'draw', description: '', why: t('使用者加的'), keep: true }]);
            setExtra('');
          }}
        >
          {t('加')}
        </button>
      </div>
      <div className="buttons">
        <button type="button" className="ok" onClick={() => answerApprove(rows.filter((r) => r.keep).map(({ keep: _keep, ...r }) => r))}>
          {t('開始圈')}
        </button>
        <button type="button" className="danger" onClick={stop}>
          {t('取消')}
        </button>
      </div>
    </section>
  );
}

function Progress({ api, rois, derived, running }: { api: ViewerApi; rois: RoiState[]; derived: RoiPlan[]; running: boolean }): React.JSX.Element {
  const [extra, setExtra] = useState('');
  const go = (r: RoiState): void => {
    if (r.structureId === null) return;
    const vp = api.commands.viewportCameras().find((c) => c.orientation === 'axial')?.viewportId;
    if (vp && r.slice !== null) void gotoShownSlice(api, vp, r.slice);
    for (const l of api.state.layers) if (l.kind === 'mask' && l.contentRef === r.structureId) api.commands.setVisible(l.layerId, true);
  };
  const drawn = rois.filter((r) => r.status !== 'skipped').length;
  return (
    <section className="agent-progress">
      <h4>{t('計畫：{n} 個要畫、{d} 個之後推得', { n: drawn, d: derived.length })}</h4>
      <table className="agent-table">
        <tbody>
          {rois.map((r) => (
            <tr key={r.key} data-status={r.status} onClick={() => go(r)} title={r.note || r.plan.description}>
              <td className="agent-status">{STATUS_ICON[r.status]}</td>
              <td>
                {r.plan.type === 'target' ? '◆ ' : ''}
                {r.plan.name}
              </td>
              <td className="num">{r.volumeCc !== null ? `${r.volumeCc} cc` : ''}</td>
              <td className="small">
                {r.status === 'drawing' ? t('第 {s} 步 · 第 {n} 片', { s: r.steps, n: r.slice ?? '?' }) : t(STATUS_LABEL[r.status])}
                {r.status === 'waiting' && running && (
                  <button
                    type="button"
                    className="linkish small"
                    onClick={(e) => {
                      e.stopPropagation();
                      skipRoi(r.key);
                    }}
                  >
                    {t('跳過')}
                  </button>
                )}
              </td>
            </tr>
          ))}
          {derived.map((d) => (
            <tr key={`d-${d.name}`} className="muted">
              <td className="agent-status">┄</td>
              <td>{d.name}</td>
              <td />
              <td className="small">{t('推得（目標確認後）')}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {running && (
        <div className="agent-row">
          <input placeholder={t('執行中加一個（排到最後）')} value={extra} onChange={(e) => setExtra(e.target.value)} />
          <button
            type="button"
            disabled={!extra.trim()}
            onClick={() => {
              addRoi({ name: extra.trim(), type: /^(gtv|ctv|ptv|itv|tumou?r)/i.test(extra.trim()) ? 'target' : 'oar', method: 'draw', description: '', why: t('使用者加的') });
              setExtra('');
            }}
          >
            {t('加')}
          </button>
        </div>
      )}
    </section>
  );
}

const ACTION_LABEL: Record<string, string> = { include: msg('加入'), exclude: msg('排除'), box: msg('框'), slice: msg('換片'), undo: msg('復原'), done: msg('畫好了') };

function CurrentStep(): React.JSX.Element | null {
  const c = agentState().view?.current;
  const [big, setBig] = useState(false);
  if (!c) return null;
  return (
    <section className="agent-current">
      <h4>
        {t('正在做：{roi} 第 {step} 步', { roi: c.roi, step: c.step })}
        {c.slice !== null ? ` · ${t('第 {n} 片', { n: c.slice })}` : ''}
      </h4>
      {c.image && <img src={c.image} alt={t('Agent 看到的圖')} className={big ? 'agent-shot big' : 'agent-shot'} onClick={() => setBig((v) => !v)} title={t('點一下放大／縮小')} />}
      {c.action ? (
        <p>
          <strong>{t(ACTION_LABEL[c.action] ?? c.action)}</strong>
          {c.x !== undefined && c.y !== undefined ? ` (${Math.round(c.x)}, ${Math.round(c.y)})` : ''}
          {c.why ? <span className="muted"> · {c.why}</span> : null}
        </p>
      ) : (
        <p className="muted">{t('Agent 在看這張圖…')}</p>
      )}
      <p className="small">
        {t('體積 {a} → {b} cc', { a: c.volumeBefore ?? 0, b: c.volumeAfter ?? '…' })}
        {c.note ? <span className="muted"> · {c.note}</span> : null}
        {c.seconds ? <span className="muted"> · {t('想了 {s} 秒', { s: Math.round(c.seconds) })}</span> : null}
      </p>
      {c.reasoning && (
        <details>
          <summary className="small">{t('它的想法（{n} 字）', { n: c.reasoning.length })}</summary>
          <pre className="agent-reasoning">{c.reasoning.slice(0, 6000)}</pre>
        </details>
      )}
    </section>
  );
}

function ChatView({ active }: { active: boolean }): React.JSX.Element {
  const s = agentState();
  const [text, setText] = useState('');
  const turns = useMemo(() => s.chat.slice(-40), [s.chat]);
  return (
    <section className="agent-chat">
      <ul>
        {turns.map((m, i) => (
          <li key={i} data-role={m.role}>
            {m.role === 'tool' ? <span className="muted small">{m.ok ? '✔' : '✖'} {m.command}: {m.text.slice(0, 200)}</span> : m.text}
            {m.image && <img src={m.image} alt="" className="agent-shot" />}
          </li>
        ))}
      </ul>
      {active && (
        <div className="agent-row">
          <input
            placeholder={t('對它說…')}
            value={text}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && text.trim()) {
                void say(text.trim());
                setText('');
              }
            }}
          />
          <button
            type="button"
            disabled={!text.trim() || s.status !== 'running'}
            onClick={() => {
              void say(text.trim());
              setText('');
            }}
          >
            {t('送出')}
          </button>
        </div>
      )}
    </section>
  );
}

export type { RunRecord };
