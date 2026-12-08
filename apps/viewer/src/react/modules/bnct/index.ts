/**
 * BNCT 模組（研究用）—— 走 `registerModule()`，`apiNamespace: 'studies'`。
 *
 * 工具列「BNCT」開關（病例有結構才出現）、右側面板（模式開著時）：target 與器官（組織類別、組織／血比）、射束
 * （角度或進皮膚的點、開口、準直器距離）、血硼、參數組、處方與限制 → 計算 → 加權劑量與各分量、每個結構的表、
 * 照射量、照射當天的修正。結果一律標示研究用；示範射源另外標示。
 */

import { registerModule, type ModuleManifest } from '../../../core';
import { BNCT_MODE } from './mode';
import { BNCT_MODULE_ID } from './model';
import { BnctPanel } from './BnctPanel';
import { BnctToggle } from './BnctToggle';

export const BNCT_MODULE_VERSION = '0.1.0';

const MANIFEST: ModuleManifest = {
  id: 'rt-gaia-bnct',
  version: BNCT_MODULE_VERSION,
  apiNamespace: 'studies',
  caseScopedState: { [BNCT_MODULE_ID]: ['draft', 'itemId', 'itemVersion', 'name'] },
  panels: [
    { id: 'bnct.toggle', slot: 'toolbar', order: 51, group: 'view', title: 'BNCT', component: BnctToggle },
    { id: 'bnct.panel', slot: 'right-sidebar', order: 128, title: 'BNCT', component: BnctPanel, visibleWhen: (s) => s.modes.includes(BNCT_MODE) },
  ],
};

let registered = false;

export function registerBnctModule(): void {
  if (registered) return;
  registered = true;
  registerModule(MANIFEST);
}

export function resetBnctModuleRegistration(): void {
  registered = false;
}

export { BNCT_MODE };
export * from './model';
