/**
 * 管理頁「知識導向模型」分頁（逆向計畫、實驗用）：科部的模型清單（病例數、每個器官有幾個樣本、刪除）；
 * 從資料庫勾病例（RTDOSE → RTPLAN → RTSTRUCT → 影像連得起來的）建新模型 —— 背景工作，完成後清單多一個。
 */

import { useCallback, useEffect, useState } from 'react';

import { formatDateTime, joinClauses, t } from '../../../core/i18n';
import { candidateLabel, modelSummary, type KbpCandidate, type KbpModel } from './kbp';
import { backendMessage } from '../../../core/transport/errors';
import { confirmDialog } from '../../components/confirmDialog';

async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const r = await fetch(`/api/v1${path}`, init);
  if (!r.ok) {
    const text = await r.text();
    let message = text.slice(0, 300);
    try {
      const j = JSON.parse(text) as { detail?: { message?: string; problems?: string[] } | string };
      message = typeof j.detail === 'string' ? j.detail : j.detail?.problems ? joinClauses(j.detail.problems) : (j.detail?.message ?? message);
    } catch {
      /* 不是 JSON */
    }
    throw new Error(message);
  }
  return (r.status === 204 ? undefined : await r.json()) as T;
}

const JOB_POLL_MS = 1000;

export function KbpTab(): React.JSX.Element {
  const [models, setModels] = useState<KbpModel[] | null>(null);
  const [cases, setCases] = useState<KbpCandidate[] | null>(null);
  const [picked, setPicked] = useState<Set<string>>(new Set());
  const [name, setName] = useState('');
  const [job, setJob] = useState<{ job_id: string; status: string; percent: number; error?: string | null } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(async () => {
    try {
      setModels((await api<{ models: KbpModel[] }>('/planning/kbp/models')).models);
    } catch (e) {
      setError(backendMessage(e));
    }
  }, []);
  useEffect(() => {
    void load();
  }, [load]);
  useEffect(() => {
    if (!job || job.status === 'done' || job.status === 'failed') return undefined;
    const timer = window.setTimeout(() => {
      api<{ job_id: string; status: string; percent: number; error?: string | null }>(`/jobs/${encodeURIComponent(job.job_id)}`).then(
        (j) => {
          setJob(j);
          if (j.status === 'done') void load();
        },
        (e: unknown) => setError(backendMessage(e)),
      );
    }, JOB_POLL_MS);
    return () => window.clearTimeout(timer);
  }, [job, load]);
  const findCases = async (): Promise<void> => {
    setError(null);
    try {
      setCases((await api<{ cases: KbpCandidate[] }>('/planning/kbp/candidates')).cases);
    } catch (e) {
      setError(backendMessage(e));
    }
  };
  const build = async (): Promise<void> => {
    setError(null);
    try {
      const r = await api<{ job_id: string; status: string }>('/planning/kbp/models', {
        method: 'POST',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ name: name.trim(), dose_uids: [...picked] }),
      });
      setJob({ job_id: r.job_id, status: r.status, percent: 0 });
    } catch (e) {
      setError(backendMessage(e));
    }
  };
  const remove = async (m: KbpModel): Promise<void> => {
    if (!(await confirmDialog(t('刪除知識導向模型「{name}」？', { name: m.name }), { okLabel: t('刪除'), danger: true }))) return;
    try {
      await api(`/planning/kbp/models/${encodeURIComponent(m.model_id)}`, { method: 'DELETE' });
      await load();
    } catch (e) {
      setError(backendMessage(e));
    }
  };
  const toggle = (uid: string): void =>
    setPicked((p) => {
      const n = new Set(p);
      if (n.has(uid)) n.delete(uid);
      else n.add(uid);
      return n;
    });
  return (
    <div className="kbp-tab">
      <p className="muted">
        {t('實驗用。模型從資料庫裡過去的計畫算每個器官的距離體積直方圖（OVH）與 DVH；預測一個新病例時，取「器官比它更靠近 target 的過去病例」裡最低的劑量，當成這個病例做得到的目標（Wu et al., Med Phys 2009）。模型只存統計數字與病例的序列編號，不存影像、輪廓或病人識別。用同一個部位、同一個科部的計畫，病例越多越可靠。')}
      </p>
      {error && <p className="warning">{error}</p>}
      <h3>{t('模型')}</h3>
      {models === null ? (
        <p className="muted">{t('讀取中…')}</p>
      ) : models.length === 0 ? (
        <p className="muted">{t('還沒有模型')}</p>
      ) : (
        <table className="kbp-models">
          <tbody>
            {models.map((m) => (
              <tr key={m.model_id} data-model={m.model_id}>
                <td>{m.name}</td>
                <td>{modelSummary(m)}</td>
                <td className="muted small">{m.created_at ? formatDateTime(m.created_at) : ''}</td>
                <td className="muted small">{m.skipped.length ? t('{n} 個病例不能用', { n: m.skipped.length }) : ''}</td>
                <td>
                  <button type="button" onClick={() => void remove(m)} data-action="kbp-delete">
                    {t('刪除')}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <h3>{t('建新模型')}</h3>
      {cases === null ? (
        <button type="button" onClick={() => void findCases()} data-action="kbp-find-cases">
          {t('從資料庫找病例')}
        </button>
      ) : cases.length === 0 ? (
        <p className="muted">{t('資料庫裡沒有 RTDOSE、RTPLAN、RTSTRUCT 與影像都連得起來的病例')}</p>
      ) : (
        <>
          <div className="slab-row">
            <button type="button" onClick={() => setPicked(new Set(cases.map((c) => c.dose_uid)))}>
              {t('全選')}
            </button>
            <button type="button" onClick={() => setPicked(new Set())}>
              {t('全不選')}
            </button>
            <span className="muted small">{t('選了 {n}／{total} 個', { n: picked.size, total: cases.length })}</span>
          </div>
          <ul className="kbp-cases">
            {cases.map((c) => (
              <li key={c.dose_uid}>
                <label>
                  <input type="checkbox" checked={picked.has(c.dose_uid)} onChange={() => toggle(c.dose_uid)} data-dose={c.dose_uid} /> {candidateLabel(c)}
                </label>
              </li>
            ))}
          </ul>
          <div className="slab-row">
            <input type="text" value={name} onChange={(e) => setName(e.target.value)} placeholder={t('模型名稱（例如：頭頸 70 Gy）')} aria-label={t('模型名稱')} data-field="kbp-name" />
            <button type="button" className="primary" disabled={!name.trim() || picked.size === 0 || (job !== null && job.status !== 'done' && job.status !== 'failed')} onClick={() => void build()} data-action="kbp-build">
              {t('建模型')}
            </button>
          </div>
        </>
      )}
      {job && (
        <p className={job.status === 'failed' ? 'warning' : 'muted'} data-job={job.job_id}>
          {job.status === 'done' ? t('模型建好了') : job.status === 'failed' ? t('建模型失敗：{msg}', { msg: job.error ?? '' }) : t('建模型中… {p}%', { p: job.percent })}
        </p>
      )}
    </div>
  );
}
