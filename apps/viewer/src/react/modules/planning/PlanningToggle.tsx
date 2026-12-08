/**
 * 工具列「逆向計畫」開關（實驗用）—— 病例有結構才出現（條件要掛在結構上）。
 */

import type { ViewerPanelProps } from '../../panels/types';
import { PLANNING_MODE } from './mode';
import { t } from '../../../core/i18n';

export function PlanningToggle({ api }: ViewerPanelProps): React.JSX.Element | null {
  const on = api.state.modes.includes(PLANNING_MODE);
  if (!api.state.layers.some((l) => l.kind === 'mask')) return null;
  return (
    <span className="mode-toggle planning-toggle">
      <button
        type="button"
        aria-pressed={on}
        title={on ? t('關閉逆向計畫面板') : t('逆向計畫（實驗用）：設定處方與器官的耐受劑量、評估任何劑量的達成狀態')}
        onClick={() => api.commands.setMode(PLANNING_MODE, !on)}
        data-action="planning-toggle"
      >
        {t('逆向計畫')}
      </button>
    </span>
  );
}
