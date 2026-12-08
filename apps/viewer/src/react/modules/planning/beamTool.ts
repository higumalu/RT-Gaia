/**
 * `planning-beam-drag`：在影像上擺射束 —— 按住射束的中心軸拖曳 ＝ 轉機架角；在空白處按下 ＝ 在那個方向加一個射束
 * （再拖就調它）。Shift 對齊到 5°，不然取到 1°。
 *
 * 只在法線跟機架旋轉軸平行的 2D 格（床角 0 時就是軸向）有作用 —— 其他切面上的射束是投影，拖了也不知道會轉到哪。
 * 工具不認識面板：面板把 `BeamToolBridge` 放進工具參數（`PLANNING_BEAM_PARAMS_KEY`），工具每一筆從它讀現況、寫回射束。
 */

import { listTools, registerTool, type Modifiers, type ToolContext, type ToolInstance, type ToolPlugin, type Vec3 } from '../../../core';
import { beamName, gantryToward, inRotationPlane, isAutoName, snapGantry, sourcePrimary, type BeamSetup } from './beamGeometry';
import type { ScenarioBeam } from './model';
import { PLANNING_MODE } from './mode';
import { msg, t } from '../../../core/i18n';

export const PLANNING_BEAM_TOOL = 'planning-beam-drag';
export const PLANNING_BEAM_PARAMS_KEY = 'planningBeams';

export interface BeamToolState {
  readonly setup: BeamSetup;
  /** 射束穿過的點（primary）：等中心，電子是 target 的中心。 */
  readonly origin: Vec3;
  readonly beams: readonly ScenarioBeam[];
  /** 可以在空白處加射束（固定角度的技術、沒有自動選角）。 */
  readonly canAdd: boolean;
  /** 新射束的樣板（電子帶能量、SSD）。 */
  readonly template: ScenarioBeam;
  /** 可以拖的射束（電子自動選機架角時不行）。 */
  readonly canRotate: boolean;
}

export interface BeamToolBridge {
  current(): BeamToolState | null;
  select(index: number): void;
  setBeams(beams: ScenarioBeam[]): void;
}

/** 按下的點離射束中心軸（角度）在這個以內算抓到它。 */
export const GRAB_DEG = 6;
/** 離等中心太近（px）分不出方向：不動作。 */
const MIN_RADIUS_PX = 12;

const wrap180 = (d: number): number => ((((d + 180) % 360) + 360) % 360) - 180;

/** 按在哪個射束上（畫面上的角度差最小、而且在 `GRAB_DEG` 以內）；沒有 → -1。 */
export function grabbedBeam(
  s: Pick<BeamToolState, 'setup' | 'origin' | 'beams'>,
  pointer: { x: number; y: number },
  worldToCanvas: (w: Vec3) => { x: number; y: number },
  normal: readonly number[],
): number {
  const o = worldToCanvas(s.origin);
  const a = Math.atan2(pointer.y - o.y, pointer.x - o.x);
  let best = -1;
  let bestDiff = GRAB_DEG;
  s.beams.forEach((b, i) => {
    if (!inRotationPlane(s.setup, b.couch_deg, normal)) return;
    const p = worldToCanvas(sourcePrimary(s.setup, s.origin, b));
    const diff = Math.abs(wrap180(((a - Math.atan2(p.y - o.y, p.x - o.x)) * 180) / Math.PI));
    if (diff <= bestDiff) {
      best = i;
      bestDiff = diff;
    }
  });
  return best;
}

/** 射束 `i` 換成機架角 `gantry`（自動取的名稱跟著改）。 */
export function withGantry(beams: readonly ScenarioBeam[], i: number, gantry: number): ScenarioBeam[] {
  const taken = beams.filter((_, k) => k !== i).map((b) => b.name);
  return beams.map((b, k) => (k === i ? { ...b, gantry_deg: gantry, ...(isAutoName(b.name) ? { name: beamName(gantry, taken) } : {}) } : b));
}

function bridgeOf(ctx: ToolContext): BeamToolBridge | null {
  const b = ctx.params[PLANNING_BEAM_PARAMS_KEY] as BeamToolBridge | undefined;
  return b && typeof b.current === 'function' ? b : null;
}

function activate(ctx: ToolContext): ToolInstance {
  let grab: { index: number; state: BeamToolState } | null = null;
  const angleAt = (s: BeamToolState, x: number, y: number, couch: number, mods?: Modifiers): number =>
    snapGantry(gantryToward(s.setup, s.origin, ctx.canvasToWorld(x, y), couch), mods?.shift ? 5 : 1);
  return {
    onPointerDown(x, y, mods) {
      grab = null;
      const bridge = bridgeOf(ctx);
      const s = bridge?.current() ?? null;
      if (bridge === null || s === null) {
        ctx.notify?.(t('先在逆向計畫面板選好處方與等中心，射束才畫得出來'));
        return;
      }
      if (!s.canRotate) {
        ctx.notify?.(t('電子自動選機架角時不能拖：先關掉「自動選機架角」'));
        return;
      }
      const o = ctx.worldToCanvas(s.origin);
      if (Math.hypot(x - o.x, y - o.y) < MIN_RADIUS_PX) return;
      const normal = ctx.camera.viewPlaneNormal;
      const i = grabbedBeam(s, { x, y }, (w) => ctx.worldToCanvas(w), normal);
      if (i >= 0) {
        grab = { index: i, state: s };
        bridge.select(i);
        return;
      }
      if (!inRotationPlane(s.setup, 0, normal)) {
        ctx.notify?.(t('在跟機架旋轉軸垂直的切面（床角 0° 時是軸向）上才能拖曳射束'));
        return;
      }
      if (!s.canAdd) return;
      const g = angleAt(s, x, y, 0, mods);
      const beams = [...s.beams, { ...s.template, name: beamName(g, s.beams.map((b) => b.name)), gantry_deg: g, couch_deg: 0 }];
      bridge.setBeams(beams);
      bridge.select(beams.length - 1);
      grab = { index: beams.length - 1, state: { ...s, beams } };
    },
    onPointerMove(x, y, mods) {
      const bridge = bridgeOf(ctx);
      if (grab === null || bridge === null) return;
      const { index, state } = grab;
      const beam = state.beams[index];
      if (beam === undefined) return;
      const g = angleAt(state, x, y, beam.couch_deg, mods);
      if (g === beam.gantry_deg) return;
      const beams = withGantry(state.beams, index, g);
      grab = { index, state: { ...state, beams } };
      bridge.setBeams(beams);
    },
    onPointerUp() {
      grab = null;
    },
    deactivate() {
      grab = null;
    },
  };
}

export const PLANNING_BEAM_PLUGIN: ToolPlugin = {
  id: PLANNING_BEAM_TOOL,
  label: msg('擺射束'),
  icon: '⟲',
  cursor: 'grab',
  appliesTo: (vp) => !vp.is3D,
  hidden: true,
  requiresMode: PLANNING_MODE,
  activate,
};

/** 冪等：`clearTools()` 之後可以再註冊。 */
export function registerPlanningBeamTool(): void {
  if (listTools().some((x) => x.id === PLANNING_BEAM_TOOL)) return;
  registerTool(PLANNING_BEAM_PLUGIN);
}
