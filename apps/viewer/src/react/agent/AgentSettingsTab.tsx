/**
 * 管理頁「Agent」：模型連線（OpenAI 相容：llama-server、vLLM、Ollama、雲端供應商的相容端點）、Agent 能用的功能、
 * 危險操作（預設關）、預算。金鑰只存在伺服器，這裡顯示遮罩；不改就照舊。
 */

import { useEffect, useState } from 'react';

import { msg, t } from '../../core/i18n';
import { agentApi, type AgentSettings, type ProfileAdmin, type SettingsResponse } from './agentApi';

const BUDGET_LABEL: Record<string, string> = {
  steps_per_roi: msg('每個 ROI 最多幾個提示'),
  max_rois: msg('一次最多畫幾個 ROI'),
  max_calls: msg('一次執行最多幾次模型呼叫'),
  max_minutes: msg('一次執行最多幾分鐘'),
  max_reasoning_chars: msg('思考超過幾個字算失控'),
  max_tokens: msg('每次呼叫的輸出上限（token）'),
  stale_minutes: msg('執行多久沒消息就停止（分鐘；副駕駛的分頁關了或斷線、外部 Agent 不再呼叫）'),
};

const ROLE_LABEL: Record<string, string> = { viewer: msg('檢視者'), contourer: msg('勾畫者'), approver: msg('審核者'), admin: msg('管理者') };

function blankProfile(n: number): ProfileAdmin {
  return {
    id: `agent${n}`,
    name: '',
    base_url: 'http://127.0.0.1:8790/v1',
    model: '',
    api_key: '',
    vision: true,
    local: true,
    enabled: true,
    min_role: 'contourer',
    temperature: 0,
    timeout_s: 300,
    extra: {},
  };
}

export function AgentSettingsTab(): React.JSX.Element {
  const [data, setData] = useState<SettingsResponse | null>(null);
  const [draft, setDraft] = useState<AgentSettings | null>(null);
  const [extraText, setExtraText] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [tests, setTests] = useState<Record<string, string>>({});

  const load = (r: SettingsResponse): void => {
    setData(r);
    setDraft(structuredClone(r.config));
    setExtraText(Object.fromEntries(r.config.profiles.map((p) => [p.id, JSON.stringify(p.extra ?? {})])));
  };
  useEffect(() => {
    agentApi.settings().then(load, (err: Error) => setError(err.message));
  }, []);
  if (error && draft === null) return <p className="warning">{error}</p>;
  if (data === null || draft === null) return <p className="muted">{t('載入中…')}</p>;

  const patch = (p: Partial<AgentSettings>): void => {
    setDraft({ ...draft, ...p });
    setSaved(false);
  };
  const patchProfile = (i: number, p: Partial<ProfileAdmin>): void => patch({ profiles: draft.profiles.map((x, j) => (j === i ? { ...x, ...p } : x)) });
  const withExtra = (): AgentSettings | null => {
    try {
      return { ...draft, profiles: draft.profiles.map((p) => ({ ...p, extra: JSON.parse(extraText[p.id] || '{}') as Record<string, unknown> })) };
    } catch {
      setError(t('extra 要是 JSON 物件'));
      return null;
    }
  };
  const save = async (): Promise<void> => {
    const body = withExtra();
    if (body === null) return;
    setError(null);
    try {
      load(await agentApi.saveSettings(body));
      setSaved(true);
    } catch (err) {
      setError((err as Error).message);
    }
  };
  const test = async (p: ProfileAdmin): Promise<void> => {
    setTests((x) => ({ ...x, [p.id]: t('測試中…') }));
    try {
      const extra = JSON.parse(extraText[p.id] || '{}') as Record<string, unknown>;
      const r = await agentApi.testProfile({ ...p, extra });
      setTests((x) => ({
        ...x,
        [p.id]: r.ok ? t('連得上：回「{text}」，{ms} ms（思考 {n} 字）', { text: r.text ?? '', ms: r.ms ?? 0, n: r.reasoning_chars ?? 0 }) : t('連不上：{e}', { e: r.error ?? '' }),
      }));
    } catch (err) {
      setTests((x) => ({ ...x, [p.id]: (err as Error).message }));
    }
  };

  return (
    <div className="agent-settings">
      <h2>{t('Agent')}</h2>
      <p className="muted">
        {t('Agent 在檢視器裡用指令操作（圈 ROI、看圖、跑運算）。這裡設定它連哪個模型、能用哪些功能。研究用軟體：Agent 畫的結構要人看過、照常簽核。')}
      </p>
      <label>
        <input type="checkbox" checked={draft.enabled} onChange={(e) => patch({ enabled: e.target.checked })} /> {t('開放 Agent')}
      </label>

      <h3>{t('模型連線')}</h3>
      <p className="muted small">{t('OpenAI 相容的 /chat/completions：本機 llama-server、vLLM、Ollama，或雲端供應商的相容端點。「本機」是你宣告資料不出這個網路；面板會顯示。')}</p>
      {draft.profiles.map((p, i) => (
        <fieldset key={i} className="agent-profile">
          <legend>{p.name || t('（未命名）')}</legend>
          <div className="agent-grid">
            <label>
              {t('名稱')}
              <input value={p.name} onChange={(e) => patchProfile(i, { name: e.target.value })} />
            </label>
            <label>
              id
              <input value={p.id} onChange={(e) => patchProfile(i, { id: e.target.value })} />
            </label>
            <label>
              {t('位址（base URL）')}
              <input value={p.base_url} onChange={(e) => patchProfile(i, { base_url: e.target.value })} placeholder="http://127.0.0.1:8790/v1" />
            </label>
            <label>
              {t('模型')}
              <input value={p.model} onChange={(e) => patchProfile(i, { model: e.target.value })} />
            </label>
            <label>
              {t('金鑰')}
              <input type="password" value={p.api_key} onChange={(e) => patchProfile(i, { api_key: e.target.value })} placeholder={t('（本機服務可以不填）')} autoComplete="off" />
            </label>
            <label>
              {t('誰能用（最低角色）')}
              <select value={p.min_role} onChange={(e) => patchProfile(i, { min_role: e.target.value })}>
                {Object.entries(ROLE_LABEL).map(([k, v]) => (
                  <option key={k} value={k}>
                    {t(v)}
                  </option>
                ))}
              </select>
            </label>
            <label>
              temperature
              <input type="number" step="0.1" value={p.temperature} onChange={(e) => patchProfile(i, { temperature: Number(e.target.value) })} />
            </label>
            <label>
              {t('逾時（秒）')}
              <input type="number" value={p.timeout_s} onChange={(e) => patchProfile(i, { timeout_s: Number(e.target.value) })} />
            </label>
            <label className="wide">
              {t('extra（原樣併進請求的 JSON，例：{"reasoning_effort": "low"}）')}
              <input value={extraText[p.id] ?? '{}'} onChange={(e) => setExtraText((x) => ({ ...x, [p.id]: e.target.value }))} />
            </label>
          </div>
          <div className="agent-row">
            <label>
              <input type="checkbox" checked={p.vision} onChange={(e) => patchProfile(i, { vision: e.target.checked })} /> {t('能看圖')}
            </label>
            <label>
              <input type="checkbox" checked={p.local} onChange={(e) => patchProfile(i, { local: e.target.checked })} /> {t('本機（資料不出網）')}
            </label>
            <label>
              <input type="checkbox" checked={p.enabled} onChange={(e) => patchProfile(i, { enabled: e.target.checked })} /> {t('啟用')}
            </label>
            <button type="button" onClick={() => void test(p)}>
              {t('測試連線')}
            </button>
            <button type="button" className="danger" onClick={() => patch({ profiles: draft.profiles.filter((_, j) => j !== i) })}>
              {t('移除')}
            </button>
          </div>
          {tests[p.id] && <p className="small">{tests[p.id]}</p>}
        </fieldset>
      ))}
      <button type="button" onClick={() => patch({ profiles: [...draft.profiles, blankProfile(draft.profiles.length + 1)] })}>
        {t('＋ 加一個模型連線')}
      </button>

      <h3>{t('Agent 能用的功能')}</h3>
      <p className="muted small">{t('讀取一律可以；寫入照這裡：允許、每次要人確認、不允許。伺服器端也照這張表擋。')}</p>
      <table className="agent-table">
        <tbody>
          {data.groups.map((g) => (
            <tr key={g.id}>
              <td>{t(g.label)}</td>
              <td>
                <select value={draft.permissions[g.id] ?? 'allow'} onChange={(e) => patch({ permissions: { ...draft.permissions, [g.id]: e.target.value } })}>
                  <option value="allow">{t('允許')}</option>
                  <option value="confirm">{t('每次要人確認')}</option>
                  <option value="deny">{t('不允許')}</option>
                </select>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <h3>{t('危險操作（預設關）')}</h3>
      <p className="muted small">{t('打開之後 Agent 每次用都要人在面板上按允許。帳號、密碼、Agent 自己的設定與金鑰永遠不開放。')}</p>
      {data.danger_groups.map((g) => (
        <label key={g.id} className="agent-danger">
          <input type="checkbox" checked={draft.danger[g.id] ?? false} onChange={(e) => patch({ danger: { ...draft.danger, [g.id]: e.target.checked } })} /> {t(g.label)}
        </label>
      ))}

      <h3>{t('預算')}</h3>
      <p className="muted small">{t('超過就停下來交還給人（避免 Agent 陷入錯誤迴圈）。')}</p>
      <table className="agent-table">
        <tbody>
          {Object.entries(BUDGET_LABEL).map(([k, label]) => (
            <tr key={k}>
              <td>{t(label)}</td>
              <td>
                <input
                  type="number"
                  min={data.budget_limits[k]?.[0]}
                  max={data.budget_limits[k]?.[1]}
                  value={draft.budgets[k] ?? ''}
                  onChange={(e) => patch({ budgets: { ...draft.budgets, [k]: Number(e.target.value) } })}
                />
              </td>
            </tr>
          ))}
        </tbody>
      </table>

      {error && <p className="warning">{error}</p>}
      <div className="buttons">
        <button type="button" className="ok" onClick={() => void save()}>
          {t('儲存')}
        </button>
        {saved && <span className="muted small">{t('已儲存')}</span>}
        {data.meta && <span className="muted small">{t('上次 {who} 改於 {at}', { who: data.meta.updated_by, at: data.meta.updated_at })}</span>}
      </div>
    </div>
  );
}
