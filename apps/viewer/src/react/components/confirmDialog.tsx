/**
 * 介面內的確認／輸入對話框，取代瀏覽器原生 `confirm()`／`prompt()`：樣式、鍵盤（Escape、焦點鎖）跟其他對話框一致，
 * 也不會像原生的那樣卡住整個頁面與自動化腳本。
 *
 * `await confirmDialog(句子)` → true（確定）／false（取消、Escape、點背景）；`await promptDialog(句子)` → 輸入的字／null（取消）。
 * 任何地方都能叫：自己掛一個 React root，關掉就卸載；關掉後焦點回到原本的元素。
 */

import { useState, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';

import { t } from '../../core/i18n';
import { Dialog } from './Dialog';

export interface ConfirmOptions {
  /** 確定鈕的字（預設「確定」）。 */
  readonly okLabel?: string;
  /** 會刪東西、不可復原 → 確定鈕用 danger 樣式。 */
  readonly danger?: boolean;
}

/** 掛一個暫時的 React root，`render(finish)` 畫內容；`finish(值)` 卸載並 resolve。 */
function mountDialog<T>(fallback: T, render: (finish: (value: T) => void) => ReactNode): Promise<T> {
  if (typeof document === 'undefined') return Promise.resolve(fallback);
  return new Promise((resolve) => {
    const host = document.createElement('div');
    document.body.appendChild(host);
    const root = createRoot(host);
    let settled = false;
    const finish = (value: T): void => {
      if (settled) return;
      settled = true;
      root.unmount();
      host.remove();
      resolve(value);
    };
    root.render(render(finish));
  });
}

export function confirmDialog(message: string, opts: ConfirmOptions = {}): Promise<boolean> {
  // 焦點預設在「取消」（安全的那個）
  return mountDialog(false, (finish) => (
    <Dialog label={t('確認')} className="send-dialog confirm-dialog" onClose={() => finish(false)}>
      <p>{message}</p>
      <div className="buttons">
        <button type="button" data-autofocus onClick={() => finish(false)}>
          {t('取消')}
        </button>
        <button type="button" className={opts.danger ? 'danger' : 'primary'} onClick={() => finish(true)}>
          {opts.okLabel ?? t('確定')}
        </button>
      </div>
    </Dialog>
  ));
}

export interface PromptOptions {
  readonly initial?: string;
  readonly okLabel?: string;
  /** 密碼：不顯示明碼、不讓瀏覽器自動填。 */
  readonly password?: boolean;
}

/** 輸入一行字；取消 → null。Enter 送出。 */
export function promptDialog(message: string, opts: PromptOptions = {}): Promise<string | null> {
  return mountDialog<string | null>(null, (finish) => <PromptBox message={message} opts={opts} finish={finish} />);
}

function PromptBox(props: { message: string; opts: PromptOptions; finish: (value: string | null) => void }): React.JSX.Element {
  const [value, setValue] = useState(props.opts.initial ?? '');
  return (
    <Dialog label={t('輸入')} className="send-dialog confirm-dialog" onClose={() => props.finish(null)}>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          props.finish(value);
        }}
      >
        <label>
          <span>{props.message}</span>
          <input
            data-autofocus
            type={props.opts.password ? 'password' : 'text'}
            autoComplete={props.opts.password ? 'new-password' : 'off'}
            value={value}
            onChange={(e) => setValue(e.target.value)}
          />
        </label>
        <div className="buttons">
          <button type="button" onClick={() => props.finish(null)}>
            {t('取消')}
          </button>
          <button type="submit" className="primary">
            {props.opts.okLabel ?? t('確定')}
          </button>
        </div>
      </form>
    </Dialog>
  );
}
