/**
 * Agent 模組：工具列的「Agent」開關、右側欄的 Agent 面板（開始、計畫、圈、交代、對話、審閱、過去的執行）、
 * 檢視器指令（指令層的核心那一份）。
 *
 * 不是任務模式：Agent 自己會切 ROI、看別的任務；面板在任何任務下都能開（`agent` 模式只管面板開關）。
 */

import { registerModule, type ModuleManifest } from '../../core';
import { AgentPanel } from './AgentPanel';
import { AgentToggle } from './AgentToggle';
import { AGENT_MODE } from './mode';
import { VIEWER_COMMANDS } from './viewerCommands';

export const AGENT_MODULE_VERSION = '0.1.0';

const MANIFEST: ModuleManifest = {
  id: 'rt-gaia-agent',
  version: AGENT_MODULE_VERSION,
  commands: VIEWER_COMMANDS,
  panels: [
    { id: 'agent.toggle', slot: 'toolbar', order: 49, group: 'view', title: 'Agent', component: AgentToggle },
    { id: 'agent.panel', slot: 'right-sidebar', order: 30, title: 'Agent', component: AgentPanel, visibleWhen: (s) => s.modes.includes(AGENT_MODE) },
  ],
};

let registered = false;

export function registerAgentModule(): void {
  if (registered) return;
  registered = true;
  registerModule(MANIFEST);
}
