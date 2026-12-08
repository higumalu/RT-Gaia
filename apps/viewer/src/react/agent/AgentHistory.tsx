/**
 * 過去的執行（這個病例）：誰、何時、哪個 Agent、結果；點開看清單與每一步（它看到的圖、做了什麼），
 * 可以「復原這次 Agent 做的事」（刪掉它建的結構、它改過的退回改之前那一版）。
 * 外部 agent 經 Agent 專用通道（MCP）在這個病例跑的自動駕駛也在這裡：清單每 5 秒重讀、新開的自動打開；跑著的每 2 秒
 * 更新，可以「跟著看」（自己的畫面跟著它換片）、暫停、繼續、停止。
 * 最後列外部 Agent（Claude Code 等經 MCP 的金鑰）在這個病例做過的寫入（稽核裡 via 是 agent 的）。
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import { joinList, msg, t } from '../../core/i18n';
import type { ViewerApi } from '../../core';
import { agentApi, type ActivityEvent, type RevertResult, type RunRecord, type StepRecord } from './agentApi';
import { confirmDialog } from '../components/confirmDialog';
import { STATUS_LABEL } from './AgentPanel';
import type { RoiStatus } from './runner';
import { text as str } from './runnerModel';
import { gotoShownSlice } from './viewerCommands';

const RUN_STATUS: Record<RunRecord['status'], string> = {
  running: msg('執行中'),
  paused: msg('暫停'),
  review: msg('完成'),
  done: msg('完成'),
  stopped: msg('停止'),
  failed: msg('失敗'),
};

const SKIP_REASON: Record<string, string> = {
  approved: msg('已簽核'),
  human_edited: msg('人之後改過'),
  not_editable: msg('你不能改'),
  no_earlier_version: msg('沒有更早的版本'),
};

function when(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

export function AgentHistory({ api, current }: { api: ViewerApi; current: RunRecord | null }): React.JSX.Element | null {
  const caseId = api.state.caseId;
  const [runs, setRuns] = useState<RunRecord[] | null>(null);
  const [external, setExternal] = useState<ActivityEvent[]>([]);
  const [open, setOpen] = useState<string | null>(null);
  const reload = useCallback(() => {
    if (caseId === null) return;
    agentApi
      .runs({ case_id: caseId, limit: 20 })
      .then((r) => setRuns(r.items))
      .catch(() => setRuns([]));
    // 外部 agent（金鑰、不是這裡開的執行）的寫入
    agentApi
      .activity(caseId)
      .then((r) => setExternal(r.items.filter((e) => !e.detail.agent_run)))
      .catch(() => setExternal([]));
  }, [caseId]);
  useEffect(reload, [reload, current?.status]);
  // 外部 agent 隨時可能開始：定時重讀；新開的通道執行直接打開來看
  useEffect(() => {
    const timer = setInterval(reload, 5000);
    return () => clearInterval(timer);
  }, [reload]);
  const opened = useRef(new Set<string>());
  const liveChannel = runs?.find((r) => r.runner === 'mcp' && (r.status === 'running' || r.status === 'paused'));
  useEffect(() => {
    if (liveChannel === undefined || opened.current.has(liveChannel.run_id)) return;
    opened.current.add(liveChannel.run_id);
    setOpen(liveChannel.run_id);
  }, [liveChannel]);
  if (caseId === null || runs === null || (runs.length === 0 && external.length === 0)) return null;
  return (
    <section className="agent-history">
      <h4>{t('過去的執行（這個病例）')}</h4>
      <ul>
        {runs.map((r) => (
          <li key={r.run_id}>
            <button type="button" className="linkish" onClick={() => setOpen(open === r.run_id ? null : r.run_id)}>
              {when(r.created_at)} · {r.owner} · {r.profile_name} · {r.kind === 'chat' ? t('對話') : r.mode === 'copilot' ? t('副駕駛') : t('自動駕駛')}
              {r.runner === 'server' ? ` · ${t('伺服器')}` : r.runner === 'mcp' ? ` · ${t('外部（MCP）')}` : ''} · <strong>{r.stats?.['merged_into'] ? t('重畫，併回上一次的審閱') : t(RUN_STATUS[r.status])}</strong>
            </button>
            {open === r.run_id && <RunDetail api={api} runId={r.run_id} onChanged={reload} />}
          </li>
        ))}
      </ul>
      {external.length > 0 && (
        <details className="agent-external">
          <summary className="small">{t('外部 Agent 在這個病例做過的事（{n}）', { n: external.length })}</summary>
          <ul className="small">
            {external.slice(0, 50).map((e, i) => (
              <li key={i}>
                {when(e.at)} · {e.user} · {(e.detail.via ?? '').replace(/^agent:/, '')} · <code>{e.action}</code>
                {e.object_id ? ` · ${e.object_id}` : ''}
              </li>
            ))}
          </ul>
          <p className="muted small">{t('結構的改動在版本記錄裡標了 agent，可以退回任一版')}</p>
        </details>
      )}
    </section>
  );
}

function RunDetail({ api, runId, onChanged }: { api: ViewerApi; runId: string; onChanged: () => void }): React.JSX.Element {
  const [run, setRun] = useState<RunRecord | null>(null);
  const [steps, setSteps] = useState<StepRecord[]>([]);
  const [follow, setFollow] = useState(false);
  const [shown, setShown] = useState<number | null>(null);
  useEffect(() => {
    let cancelled = false;
    let after = 0;
    let status: string | null = null;
    let timer: ReturnType<typeof setTimeout> | null = null;
    const tick = async (): Promise<void> => {
      try {
        const out = await agentApi.steps(runId, after);
        if (cancelled) return;
        setRun(out.run);
        // 狀態變了（暫停、繼續）→ 上面的清單跟著重讀，不等下一輪
        if (status !== null && status !== out.run.status) onChanged();
        status = out.run.status;
        if (out.items.length) {
          after = out.items[out.items.length - 1]!.seq;
          setSteps((xs) => [...xs, ...out.items]);
        }
        if (out.run.status === 'running' || out.run.status === 'paused') timer = setTimeout(() => void tick(), 2000);
        else onChanged();
      } catch {
        /* 下次再試 */
      }
    };
    void tick();
    return () => {
      cancelled = true;
      if (timer) clearTimeout(timer);
    };
  }, [runId, onChanged]);
  // 跟著看：它瞄準的那一點（三個方向一起，十字線移過去）；只看了一片軸向 → 我的軸向也到那一片
  const lastAt = [...steps].reverse().find((s) => Array.isArray(s.payload['world']) || (typeof s.payload['slice'] === 'number' && (s.payload['plane'] ?? 'axial') === 'axial'));
  // api 每次 render 都是新的物件：放 ref，effect 只在換到新的一步（或打開跟著看）時跑；依賴 api 會每次 render 都移十字線
  const apiRef = useRef(api);
  apiRef.current = api;
  useEffect(() => {
    if (!follow || lastAt === undefined) return;
    const viewer = apiRef.current;
    const world = lastAt.payload['world'];
    if (Array.isArray(world) && world.length === 3) {
      viewer.commands.moveCrosshair(world.map(Number) as [number, number, number]);
      return;
    }
    const vp = viewer.commands.viewportCameras().find((c) => c.orientation === 'axial')?.viewportId;
    if (vp) void gotoShownSlice(viewer, vp, lastAt.payload['slice'] as number);
    // eslint-disable-next-line react-hooks/exhaustive-deps -- 只在換到新的一步時跟
  }, [follow, lastAt?.seq]);
  if (run === null) return <p className="muted small">{t('載入中…')}</p>;
  const plan = (run.plan ?? []) as { name?: string; status?: RoiStatus; volume_cc?: number | null; note?: string }[];
  const report = run.report as { reliable?: string[]; check?: { name: string; reason: string }[]; todo?: string[] };
  const live = run.status === 'running' || run.status === 'paused';
  const reverted = run.stats?.['reverted'] as RevertResult | undefined;
  const channel = run.runner === 'mcp';
  const setStatus = (status: 'paused' | 'running' | 'stopped'): void => {
    agentApi
      .updateRun(runId, { status })
      .then((out) => {
        setRun(out.run);
        onChanged();
      })
      .catch((err: Error) => api.commands.setNotice(err.message));
  };
  const revert = (): void => {
    void confirmDialog(t('復原這次 Agent 做的事？它建的結構會刪掉（進暫存區，救得回），它改過的結構退回它動手之前那一版。人之後又改過的、已簽核的不動。'), {
      okLabel: t('復原'),
      danger: true,
    }).then(async (ok) => {
      if (!ok) return;
      try {
        const out = await agentApi.revert(runId);
        setRun(out.run);
        void api.commands.refreshStructures().catch(() => undefined);
        onChanged();
      } catch (err) {
        api.commands.setNotice((err as Error).message);
      }
    });
  };
  return (
    <div className="agent-run-detail">
      {run.summary && <p className="small agent-summary">{run.summary}</p>}
      {live && channel && (
        <div className="agent-channel-controls">
          {run.status === 'running' ? (
            <button type="button" onClick={() => setStatus('paused')} title={t('它下一次呼叫會收到「暫停中」，等你按繼續')}>
              {t('❚❚ 暫停')}
            </button>
          ) : (
            <button type="button" className="ok" onClick={() => setStatus('running')}>
              {t('▶ 繼續')}
            </button>
          )}
          <button type="button" className="danger" onClick={() => setStatus('stopped')} title={t('結束這次執行、作廢它的金鑰；它做過的可以復原')}>
            {t('■ 停止')}
          </button>
        </div>
      )}
      {live && (channel || run.runner === 'server') && (
        <label className="small">
          <input type="checkbox" checked={follow} onChange={(e) => setFollow(e.target.checked)} /> {t('跟著看（我的畫面跟著它換片）')}
        </label>
      )}
      {plan.length > 0 && (
        <table className="agent-table">
          <tbody>
            {plan.map((p, i) => (
              <tr key={i} data-status={p.status}>
                <td>{p.name}</td>
                <td className="num">{p.volume_cc != null ? `${p.volume_cc} cc` : ''}</td>
                <td className="small">{p.status ? t(STATUS_LABEL[p.status] ?? p.status) : ''}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {report?.reliable?.length ? <p className="small">✓ {t('它說可靠：{names}', { names: joinList(report.reliable) })}</p> : null}
      {report?.check?.length ? (
        <ul className="small">
          {report.check.map((c, i) => (
            <li key={i}>
              ⚠ <strong>{c.name}</strong> — {c.reason}
            </li>
          ))}
        </ul>
      ) : null}
      {report?.todo?.length ? <p className="small">{t('沒做：{names}', { names: joinList(report.todo) })}</p> : null}
      {typeof run.stats?.['note'] === 'string' && run.stats['note'] ? <p className="small agent-summary">{run.stats['note']}</p> : null}
      {run.error && <p className="warning small">{t(run.error)}</p>}
      {reverted ? (
        <p className="small agent-reverted">
          {t('{who} 在 {at} 復原了這次執行：刪掉 {deleted} 個、退回 {reverted} 個', { who: reverted.by, at: when(reverted.at), deleted: reverted.deleted.length, reverted: reverted.reverted.length })}
          {reverted.skipped.length > 0 &&
            ` · ${t('沒動：{names}', { names: joinList(reverted.skipped.map((x) => t('{name}（{reason}）', { name: x.name, reason: t(SKIP_REASON[x.reason] ?? x.reason) }))) })}`}
        </p>
      ) : (
        !live && (
          <button type="button" className="danger small" onClick={revert} title={t('刪掉它建的結構、它改過的退回改之前那一版')}>
            {t('復原這次 Agent 做的事')}
          </button>
        )
      )}
      <details>
        <summary className="small">{t('每一步（{n}）', { n: steps.length })}</summary>
        <ol className="agent-steps">
          {steps.map((s) => (
            <li key={s.seq}>
              <span className="small">
                {s.kind} · {str(s.payload['roi'])} {s.payload['action'] ? `· ${str(s.payload['action'])}` : ''}{' '}
                {s.payload['volume_after'] !== undefined ? `· ${str(s.payload['volume_after'])} cc` : ''} {s.payload['note'] ? `· ${str(s.payload['note'])}` : ''}
              </span>
              {s.has_image && (
                <button type="button" className="linkish small" onClick={() => setShown(shown === s.seq ? null : s.seq)}>
                  {shown === s.seq ? t('收起圖') : t('看圖')}
                </button>
              )}
              {shown === s.seq && <img className="agent-shot big" src={agentApi.stepImageUrl(runId, s.seq)} alt="" />}
            </li>
          ))}
        </ol>
      </details>
    </div>
  );
}
