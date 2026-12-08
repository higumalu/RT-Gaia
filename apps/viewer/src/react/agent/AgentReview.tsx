/**
 * 審閱表：Agent 畫的每個結構一列 —— 體積、常見範圍、重疊、它的說明；接受（目標要逐一確認）、重畫（我自己來／讓 Agent
 * 再試，可以附一句話）、刪除。檢查都過的 OAR 可以一鍵接受。接受可以順手把名稱的 `_AI` 拿掉；之後照常要簽核。
 * 只是方便的操作清單，不是必經的關卡：不看也行（結構上的「AI」標記一直在，要退回用「過去的執行」的「復原」）。
 */

import { useState } from 'react';

import { joinList, msg, t } from '../../core/i18n';
import type { ViewerApi } from '../../core';
import { agentApi, type RunRecord } from './agentApi';
import { start } from './controller';
import type { RoiState, RunView } from './runner';
import { gotoShownSlice, type CheckRow } from './viewerCommands';

type Decision = 'accepted' | 'deleted';

const FLAG_LABEL: Record<string, string> = {
  empty: msg('是空的'),
  too_small: msg('比常見小'),
  too_large: msg('比常見大'),
  too_wide: msg('比常見寬'),
  too_long: msg('比常見長'),
  overlap: msg('跟別的結構重疊'),
};

export function checkSummary(c: CheckRow | null): string {
  if (c === null) return '';
  const parts = c.flags.map((f) => t(FLAG_LABEL[f] ?? f));
  const o = c.overlaps.filter((x) => !x.expected && x.cc > 0).slice(0, 2);
  if (o.length) parts.push(joinList(o.map((x) => t('與 {name} 重疊 {cc} cc', { name: x.name, cc: x.cc }))));
  return joinList(parts);
}

/**
 * 審閱表一列的檢查結果：有檢查就照檢查（體積範圍、重疊、空的）；沒檢查過（執行在檢查之前就停了）不能寫「檢查都過」——
 * 空的說「沒畫」，有東西的說「還沒檢查」。
 */
export function checkLine(r: Pick<RoiState, 'check' | 'status' | 'note' | 'volumeCc'>): { ok: boolean; text: string } {
  if (r.check !== null) {
    const summary = checkSummary(r.check) || (r.status === 'failed' ? t('沒畫完') : r.note);
    return { ok: r.check.ok, text: summary || t('檢查都過') };
  }
  if (!r.volumeCc) return { ok: false, text: t('沒畫（是空的）') };
  return { ok: false, text: r.status === 'failed' ? t('沒畫完，還沒檢查') : t('還沒檢查') };
}

export function AgentReview({ api, view, run }: { api: ViewerApi; view: RunView; run: RunRecord | null }): React.JSX.Element {
  const rows = view.rois.filter((r) => r.structureId !== null);
  const [decisions, setDecisions] = useState<Record<string, Decision>>(() => ((run?.stats?.['review'] as Record<string, Decision> | undefined) ?? {}));
  const [dropSuffix, setDropSuffix] = useState(true);
  const [busy, setBusy] = useState<string | null>(null);
  const [hint, setHint] = useState<{ key: string; text: string } | null>(null);
  const [error, setError] = useState<string | null>(null);

  const record = async (next: Record<string, Decision>): Promise<void> => {
    setDecisions(next);
    if (run) await agentApi.updateRun(run.run_id, { stats: { review: next } }).catch(() => undefined);
  };
  const act = async (label: string, f: () => Promise<void>): Promise<void> => {
    setBusy(label);
    setError(null);
    try {
      await f();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(null);
    }
  };
  const accept = (r: RoiState): Promise<void> =>
    act(r.key, async () => {
      const st = api.state.structures.find((x) => x.structureId === r.structureId);
      if (dropSuffix && st?.name?.endsWith('_AI')) await api.commands.updateStructureMeta(r.structureId!, { name: st.name.slice(0, -3) });
      await record({ ...decisions, [r.structureId!]: 'accepted' });
    });
  const remove = (r: RoiState): Promise<void> =>
    act(r.key, async () => {
      await api.commands.deleteStructure(r.structureId!);
      await record({ ...decisions, [r.structureId!]: 'deleted' });
    });
  const mine = (r: RoiState): void => {
    // 我自己來：選這個結構、打開 nnInteractive
    api.commands.setActiveStructure(r.structureId);
    api.commands.setMode('plugin:nninteractive', true);
    const vp = api.commands.viewportCameras().find((c) => c.orientation === 'axial')?.viewportId;
    if (vp && r.slice !== null) void gotoShownSlice(api, vp, r.slice);
  };
  const retry = (r: RoiState, note: string): void => {
    if (!run) return;
    void start({
      profileId: run.profile_id,
      kind: 'contour',
      summary: note.trim() ? `${run.summary}\n\n${t('醫師的提示：')}${note.trim()}` : run.summary,
      label: t('重畫 {name}', { name: r.plan.name }),
      preset: [r.plan],
    });
  };
  const okOars = rows.filter((r) => r.plan.type === 'oar' && r.check?.ok && r.status === 'done' && !decisions[r.structureId!]);

  return (
    <section className="agent-review">
      <h4>{t('審閱 Agent 的結果（{n} 個）', { n: rows.length })}</h4>
      {view.outcome !== 'review' && view.error && <p className="warning">{t('Agent 停了：{reason}', { reason: view.error })}</p>}
      <ul className="agent-review-list">
        {rows.map((r) => {
          const d = decisions[r.structureId!];
          const target = r.plan.type === 'target';
          const line = checkLine(r);
          return (
            <li key={r.key} data-status={r.status} data-decision={d ?? undefined}>
              <div className="agent-review-head" title={r.plan.description}>
                <strong>
                  {target ? '◆ ' : ''}
                  {r.plan.name}
                </strong>
                <span className="num">{r.check?.volume_cc ?? r.volumeCc ?? '–'} cc</span>
                {r.check?.range_cc && <span className="muted small">{t('常見 {lo}–{hi} cc', { lo: r.check.range_cc[0], hi: r.check.range_cc[1] })}</span>}
              </div>
              <div className="small agent-review-check">
                {line.ok ? '✔ ' : '⚠ '}
                {line.text}
              </div>
              <div className="agent-actions">
                {d === 'accepted' ? (
                  <span className="badge">{target ? t('已確認') : t('已接受')}</span>
                ) : d === 'deleted' ? (
                  <span className="muted small">{t('已刪除')}</span>
                ) : (
                  <>
                    <button type="button" className="ok" disabled={busy !== null} onClick={() => void accept(r)}>
                      {target ? t('確認') : t('接受')}
                    </button>
                    <button type="button" disabled={busy !== null} onClick={() => mine(r)} title={t('選這個結構、打開 nnInteractive，你自己點')}>
                      {t('我來改')}
                    </button>
                    <button type="button" disabled={busy !== null || !run} onClick={() => setHint({ key: r.key, text: '' })} title={t('讓 Agent 再畫一次（可以附一句提示）')}>
                      {t('Agent 再試')}
                    </button>
                    <button type="button" className="danger" disabled={busy !== null} onClick={() => void remove(r)}>
                      {t('刪除')}
                    </button>
                  </>
                )}
              </div>
              {hint?.key === r.key && (
                <div className="agent-row">
                  <input
                    autoFocus
                    placeholder={t('給 Agent 一句提示（例：腫瘤在第 61 片左肺門、主動脈的前外側）')}
                    value={hint.text}
                    onChange={(e) => setHint({ key: r.key, text: e.target.value })}
                  />
                  <button
                    type="button"
                    onClick={() => {
                      retry(r, hint.text);
                      setHint(null);
                    }}
                  >
                    {t('再試')}
                  </button>
                </div>
              )}
            </li>
          );
        })}
      </ul>
      {error && <p className="warning">{error}</p>}
      <div className="agent-row">
        <label className="small">
          <input type="checkbox" checked={dropSuffix} onChange={(e) => setDropSuffix(e.target.checked)} /> {t('接受時把名稱的「_AI」拿掉')}
        </label>
      </div>
      <div className="buttons">
        <button
          type="button"
          className="ok"
          disabled={okOars.length === 0 || busy !== null}
          onClick={() =>
            void act('bulk', async () => {
              let next = { ...decisions };
              for (const r of okOars) {
                const st = api.state.structures.find((x) => x.structureId === r.structureId);
                if (dropSuffix && st?.name?.endsWith('_AI')) await api.commands.updateStructureMeta(r.structureId!, { name: st.name.slice(0, -3) });
                next = { ...next, [r.structureId!]: 'accepted' };
              }
              await record(next);
            })
          }
        >
          {t('接受所有檢查都過的 OAR（{n}）', { n: okOars.length })}
        </button>
      </div>
      <p className="muted small">{t('不用每列都按：結構上的「AI」標記會一直在；要退回整次執行，用「過去的執行」的「復原」。接受只是你看過了（可順手拿掉 _AI），之後照常要簽核。')}</p>
      {view.report && (
        <div className="agent-report">
          <h4>{t('Agent 的交代')}</h4>
          {view.report.reliable.length > 0 && (
            <p>
              <strong>{t('可靠：')}</strong>
              {joinList(view.report.reliable)}
            </p>
          )}
          {view.report.check.length > 0 && (
            <ul>
              {view.report.check.map((c, i) => (
                <li key={i}>
                  <strong>{c.name}</strong> — {c.reason}
                </li>
              ))}
            </ul>
          )}
          {view.report.todo.length > 0 && (
            <p>
              <strong>{t('還沒做：')}</strong>
              {joinList(view.report.todo)}
            </p>
          )}
        </div>
      )}
    </section>
  );
}
