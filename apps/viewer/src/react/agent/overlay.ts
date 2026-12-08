/**
 * 畫面上的 Agent 標示：它在這一片上點過的位置（綠圈加入、紅叉排除、黃框／套索／塗抹，排除的是紅的，標上第幾下），執行中左上角一行
 * 「Agent 操作中」。只畫在離點 1 mm 內的切面上（跟 nnInteractive 的預覽一樣）。
 */

import type { ViewerApi } from '../../core';
import { t } from '../../core/i18n';
import { agentState } from './controller';

export function registerAgentOverlay(overlay: ViewerApi['overlay']): () => void {
  return overlay.register({
    id: 'agent.marks',
    order: 950,
    paint(p) {
      const s = agentState();
      const c = p.ctx;
      const r = Math.max(6, p.width / 120);
      c.lineWidth = Math.max(2, p.width / 400);
      c.font = `bold ${Math.round(r * 1.6)}px sans-serif`;
      for (const m of s.marks) {
        if (Math.abs(p.signedDistanceMm(m.world)) > 1) continue;
        const a = p.project(m.world);
        const color = m.kind === 'exclude' || m.positive === false ? '#ff4d4d' : m.kind === 'include' ? '#3cff5a' : '#ffd23c';
        c.strokeStyle = color;
        c.fillStyle = color;
        c.beginPath();
        if (m.kind === 'exclude') {
          c.moveTo(a.x - r, a.y - r);
          c.lineTo(a.x + r, a.y + r);
          c.moveTo(a.x - r, a.y + r);
          c.lineTo(a.x + r, a.y - r);
        } else if (m.kind === 'box' && m.world2) {
          const b = p.project(m.world2);
          c.rect(Math.min(a.x, b.x), Math.min(a.y, b.y), Math.abs(b.x - a.x), Math.abs(b.y - a.y));
        } else if (m.path && m.path.length >= 2) {
          m.path.forEach((w, i) => {
            const q = p.project(w);
            if (i === 0) c.moveTo(q.x, q.y);
            else c.lineTo(q.x, q.y);
          });
          if (m.kind === 'lasso') c.closePath();
        } else {
          c.arc(a.x, a.y, r, 0, Math.PI * 2);
        }
        c.stroke();
        c.fillText(m.label, a.x + r + 2, a.y - r);
      }
      if ((s.status === 'running' && s.acting) || (s.status === 'paused' && s.acting)) {
        const text = s.status === 'running' ? t('Agent 操作中 · 動一下影像就會暫停') : t('Agent 暫停中');
        c.font = `${Math.round(Math.max(12, p.width / 70))}px sans-serif`;
        // 上緣中間：左上是格子名稱、右上是切片、下緣是縮放
        const w = c.measureText(text).width;
        const x = Math.max(8, (p.width - w) / 2 - 8);
        c.fillStyle = 'rgba(0,0,0,0.6)';
        c.fillRect(x, 6, w + 16, 26);
        c.fillStyle = s.status === 'running' ? '#78afff' : '#fbbc04';
        c.fillText(text, x + 8, 25);
      }
    },
  });
}
