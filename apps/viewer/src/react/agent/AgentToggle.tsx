/** 工具列上的「Agent」開關；執行中加一個點（關著面板也看得到它在跑）。 */

import { useEffect, useRef, useState } from 'react';

import { t } from '../../core/i18n';
import type { ViewerPanelProps } from '../panels/types';
import { agentState, bindApi, onCaseChanged, subscribeAgent } from './controller';
import { AGENT_MODE } from './mode';

export function AgentToggle({ api }: ViewerPanelProps): React.JSX.Element {
  // 工具列一直在：面板收起來時 agent 也拿得到最新的檢視器狀態
  bindApi(api);
  const [, bump] = useState(0);
  useEffect(() => subscribeAgent(() => bump((n) => n + 1)), []);
  // 換病例：執行中的停下來（它的結構、切片都是上一個病例的）
  const caseId = api.state.caseId;
  const seen = useRef(caseId);
  useEffect(() => {
    if (seen.current !== caseId) onCaseChanged();
    seen.current = caseId;
  }, [caseId]);
  const on = api.state.modes.includes(AGENT_MODE);
  const status = agentState().status;
  const busy = status === 'running' || status === 'starting';
  return (
    <span className="mode-toggle agent-toggle">
      <button
        type="button"
        aria-pressed={on}
        title={on ? t('關閉 Agent 面板') : t('開啟 Agent：給病人概述，讓 Agent 用 nnInteractive 圈 ROI，或跟它對話')}
        onClick={() => api.commands.setMode(AGENT_MODE, !on)}
      >
        Agent{busy ? ' ●' : status === 'paused' ? ' ❚❚' : ''}
      </button>
    </span>
  );
}
