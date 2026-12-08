/**
 * 「Agent 金鑰」：給外部 agent（Claude Code、Codex、agy、hermes… 經 MCP 或腳本）用的委派金鑰。
 * 代表你、角色不超過你、可設唯讀與期限；明文只顯示這一次。設定方法見 `tools/rtgaia-mcp/README.md`。
 */

import { useEffect, useState } from 'react';

import { t } from '../../core/i18n';
import { copyText } from '../components/copyText';
import { Dialog } from '../components/Dialog';
import { agentApi, type TokenRecord } from './agentApi';

const ROLES = ['viewer', 'contourer', 'approver', 'admin'];

export function AgentTokensDialog({ role, onClose }: { role: string; onClose: () => void }): React.JSX.Element {
  const [items, setItems] = useState<TokenRecord[] | null>(null);
  const [label, setLabel] = useState('');
  const [readOnly, setReadOnly] = useState(true);
  const [cap, setCap] = useState(role === 'viewer' ? 'viewer' : 'contourer');
  const [days, setDays] = useState(30);
  const [made, setMade] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const reload = (): void => {
    agentApi.tokens().then((r) => setItems(r.items), (err: Error) => setError(err.message));
  };
  useEffect(reload, []);
  const allowed = ROLES.slice(0, ROLES.indexOf(role) + 1);
  return (
    <Dialog label={t('Agent 金鑰')} className="agent-tokens" onClose={onClose}>
      <h3>{t('Agent 金鑰')}</h3>
      <p className="muted small">
        {t('給外部 agent（Claude Code、Codex、agy、hermes… 經 MCP 或腳本）用：它代表你、角色不超過你；管理員設的 Agent 權限一樣適用。')}
      </p>
      {made && (
        <div className="notice">
          <p>{t('新的金鑰（只顯示這一次，請現在複製）：')}</p>
          <code className="small" style={{ wordBreak: 'break-all' }}>
            {made}
          </code>{' '}
          <button type="button" onClick={() => void copyText(made)}>
            {t('複製')}
          </button>
        </div>
      )}
      <div className="agent-row">
        <input data-autofocus placeholder={t('名稱（哪個 agent 用，例：Claude Code）')} value={label} onChange={(e) => setLabel(e.target.value)} />
        <select value={cap} onChange={(e) => setCap(e.target.value)} title={t('角色上限')}>
          {allowed.map((r) => (
            <option key={r} value={r}>
              {r}
            </option>
          ))}
        </select>
        <label>
          <input type="checkbox" checked={readOnly} onChange={(e) => setReadOnly(e.target.checked)} /> {t('唯讀')}
        </label>
        <label>
          {t('天數')} <input type="number" min={1} max={365} value={days} style={{ width: 60 }} onChange={(e) => setDays(Number(e.target.value))} />
        </label>
        <button
          type="button"
          className="ok"
          disabled={!label.trim()}
          onClick={() =>
            void agentApi.createToken({ label: label.trim(), role_cap: cap, read_only: readOnly, days }).then(
              (r) => {
                setMade(r.token);
                setLabel('');
                reload();
              },
              (err: Error) => setError(err.message),
            )
          }
        >
          {t('建立')}
        </button>
      </div>
      {error && <p className="warning">{error}</p>}
      <table className="agent-table">
        <thead>
          <tr>
            <th>{t('名稱')}</th>
            <th>{t('角色上限')}</th>
            <th>{t('到期')}</th>
            <th>{t('最後使用')}</th>
            <th />
          </tr>
        </thead>
        <tbody>
          {(items ?? []).map((tok) => (
            <tr key={tok.token_id} className={tok.active ? '' : 'muted'}>
              <td>
                {tok.label}
                {tok.read_only ? ` · ${t('唯讀')}` : ''}
              </td>
              <td>{tok.role_cap}</td>
              <td className="small">{tok.revoked_at ? t('已撤銷') : tok.expires_at.slice(0, 10)}</td>
              <td className="small">{tok.last_used_at?.slice(0, 16).replace('T', ' ') ?? '–'}</td>
              <td>
                {tok.active && (
                  <button type="button" className="danger" onClick={() => void agentApi.revokeToken(tok.token_id).then(reload, (err: Error) => setError(err.message))}>
                    {t('撤銷')}
                  </button>
                )}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <div className="buttons">
        <button type="button" onClick={onClose}>
          {t('關閉')}
        </button>
      </div>
    </Dialog>
  );
}
