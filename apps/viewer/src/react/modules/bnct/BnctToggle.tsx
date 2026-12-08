/**
 * 工具列「BNCT」開關（研究用）—— 病例有結構才出現（target 與器官要掛在結構上）。
 */

import type { ViewerPanelProps } from '../../panels/types';
import { BNCT_MODE } from './mode';
import { t } from '../../../core/i18n';

export function BnctToggle({ api }: ViewerPanelProps): React.JSX.Element | null {
  const on = api.state.modes.includes(BNCT_MODE);
  if (!api.state.layers.some((l) => l.kind === 'mask')) return null;
  return (
    <span className="mode-toggle bnct-toggle">
      <button
        type="button"
        aria-pressed={on}
        title={on ? t('關閉 BNCT 面板') : t('BNCT（研究用）：硼濃度、加權劑量、照射量與照射當天的血硼修正')}
        onClick={() => api.commands.setMode(BNCT_MODE, !on)}
        data-action="bnct-toggle"
      >
        BNCT
      </button>
    </span>
  );
}
