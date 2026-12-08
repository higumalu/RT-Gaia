/**
 * 近接治療計畫的 2D 標記（painter，掛在工具列的「計畫」開關底下，面板關著也畫）：通道路徑整條投影成虛線、
 * 離切面 `DWELL_NEAR_MM` 內的停留點畫實心圓（大小 ∝ 停留時間）。
 */

import { useEffect, useMemo, useRef } from 'react';

import type { ViewerPanelProps } from '../../panels/types';
import { channelPaths, DWELL_COLOR, DWELL_NEAR_MM, dwellMarkers, isBrachyPlan } from './brachyModel';
import { PLAN_MODULE_ID, type PlanInfo, type PlanModuleState } from './model';

export function BrachyDwellOverlay({ api, plans }: ViewerPanelProps & { plans: readonly PlanInfo[] }): null {
  const st = api.state.modules[PLAN_MODULE_ID] as PlanModuleState | undefined;
  const show = st?.showDwells !== false;
  const plan = plans.find((p) => p.plan_id === st?.planId && isBrachyPlan(p)) ?? null;
  const markers = useMemo(() => (plan?.brachy ? dwellMarkers(plan.brachy) : []), [plan]);
  const paths = useMemo(() => (plan?.brachy ? channelPaths(plan.brachy) : []), [plan]);
  const { overlay } = api;
  const commandsRef = useRef(api.commands);
  commandsRef.current = api.commands;

  useEffect(() => {
    if (!show || (markers.length === 0 && paths.length === 0)) return undefined;
    const unregister = overlay.register({
      id: 'plan.brachy',
      order: 6,
      paint(ctx) {
        const g = ctx.ctx;
        g.strokeStyle = DWELL_COLOR;
        g.fillStyle = DWELL_COLOR;
        g.lineWidth = 1;
        g.globalAlpha = 0.7;
        g.setLineDash([4, 3]);
        for (const p of paths) {
          g.beginPath();
          p.points.forEach((w, i) => {
            const q = ctx.project(w);
            if (i === 0) g.moveTo(q.x, q.y);
            else g.lineTo(q.x, q.y);
          });
          g.stroke();
        }
        g.setLineDash([]);
        g.globalAlpha = 1;
        for (const m of markers) {
          if (Math.abs(ctx.signedDistanceMm(m.world)) > DWELL_NEAR_MM) continue;
          const q = ctx.project(m.world);
          g.beginPath();
          g.arc(q.x, q.y, m.radiusPx, 0, Math.PI * 2);
          g.fill();
          g.lineWidth = 1;
          g.strokeStyle = '#000000b0';
          g.stroke();
          g.strokeStyle = DWELL_COLOR;
        }
      },
    });
    commandsRef.current.repaintOverlays();
    return () => {
      unregister();
      commandsRef.current.repaintOverlays();
    };
  }, [show, markers, paths, overlay]);
  return null;
}
