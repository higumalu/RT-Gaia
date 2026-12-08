/**
 * 逆向計畫模組（實驗用）—— 走 `registerModule()`，`apiNamespace: 'studies'`。
 *
 * 工具列「逆向計畫」開關（病例有結構才出現）、右側面板（模式開著時）：處方、條件與目標、模板、存檔、達成狀態；
 * 射束畫在影像上，`planning-beam-drag` 工具在影像上拖曳射束。指令（`planning.*`、`dose.*`，`commands.ts`）給 Agent 用。
 * 產生的計畫是建議，供參考與挑選；修改與核可在臨床 TPS 上做。
 */

import { registerModule, type ModuleManifest } from '../../../core';
import { msg } from '../../../core/i18n';
import { PLANNING_BEAM_PLUGIN, registerPlanningBeamTool } from './beamTool';
import { PLANNING_COMMANDS } from './commands';
import { PLANNING_MODE } from './mode';
import { PLANNING_MODULE_ID } from './model';
import { PlanningPanel } from './PlanningPanel';
import { PlanningToggle } from './PlanningToggle';

export const PLANNING_MODULE_VERSION = '0.3.1';

const MANIFEST: ModuleManifest = {
  id: 'rt-gaia-planning',
  version: PLANNING_MODULE_VERSION,
  apiNamespace: 'studies',
  caseScopedState: { [PLANNING_MODULE_ID]: ['draft', 'itemId', 'itemVersion', 'name', 'doseIds', 'scenario', 'beamIndex'] },
  tools: [PLANNING_BEAM_PLUGIN],
  commands: PLANNING_COMMANDS,
  panels: [
    { id: 'planning.toggle', slot: 'toolbar', order: 49, group: 'view', title: msg('逆向計畫'), component: PlanningToggle },
    { id: 'planning.panel', slot: 'right-sidebar', order: 126, title: msg('逆向計畫'), component: PlanningPanel, visibleWhen: (s) => s.modes.includes(PLANNING_MODE) },
  ],
};

let registered = false;

export function registerPlanningModule(): void {
  registerPlanningBeamTool();
  if (registered) return;
  registered = true;
  registerModule(MANIFEST);
}

export function resetPlanningModuleRegistration(): void {
  registered = false;
}

export { PLANNING_MODE };
export * from './model';
