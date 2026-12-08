/**
 * 質子劑量計算的 LET 統計（EPTN）：每個結構在劑量門檻以上的 LETd 平均、劑量加權平均、L2%、最大、D·LETd、
 * V(LETd ≥ 2／4 keV/µm)，加上 LET 體積直方圖（LVH）。LETd 不是劑量：處方與評估仍用 Gy(RBE)。
 */

import { useState } from 'react';

import { t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import type { ViewerPanelProps } from '../../panels/types';
import { fmt, letStatsBody, letThresholdText, lvhPoints, type LetStats } from './protonModel';

const W = 240;
const H = 110;

export function LetStatsSection({ api, base, jobId, initial }: ViewerPanelProps & { base: string; jobId: string; initial: LetStats | null }): React.JSX.Element {
  const [stats, setStats] = useState<LetStats | null>(initial);
  const [threshold, setThreshold] = useState('');
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const run = async (): Promise<void> => {
    const body = letStatsBody(threshold);
    if (body === null) {
      setProblem(t('劑量門檻要是 0–500 的數字（Gy），空白 ＝ 參考最大劑量的 10%'));
      return;
    }
    setBusy(true);
    setProblem(null);
    try {
      setStats(await api.http.postJson<LetStats>(`${base}/${encodeURIComponent(jobId)}/let-stats`, body));
    } catch (e) {
      setProblem(backendMessage(e));
    } finally {
      setBusy(false);
    }
  };
  const levels = stats?.let_levels_kev_um ?? [2, 4];
  return (
    <section className="dosecalc-let" data-section="let-stats">
      <header className="slab-subheader">{t('LET 統計（EPTN）')}</header>
      <div className="slab-row">
        <label className="small" title={t('只算劑量 ≥ 這個值的體素（低劑量區的 LETd 雜訊大、不拿來判讀）；空白 ＝ 參考最大劑量的 10%')}>
          {t('劑量門檻')}{' '}
          <input type="text" inputMode="decimal" size={5} value={threshold} placeholder="10%" onChange={(e) => setThreshold(e.target.value)} data-field="let-threshold" /> Gy
        </label>
        <button type="button" disabled={busy} onClick={() => void run()} data-action="let-stats">
          {busy ? t('計算中…') : stats ? t('重新計算') : t('計算 LET 統計')}
        </button>
      </div>
      {problem && <p className="warning small">{problem}</p>}
      {stats && (
        <>
          <p className="muted small">{letThresholdText(stats)}</p>
          <div className="plan-beams-wrap">
            <table className="dvh-table let-table">
              <thead>
                <tr>
                  <th>{t('結構')}</th>
                  <th title={t('劑量門檻以上的體積比例')}>{t('體積')}</th>
                  <th title={t('LETd 的平均（keV/µm）')}>{t('平均')}</th>
                  <th title={t('劑量加權的 LETd 平均（keV/µm）')}>{t('劑量加權')}</th>
                  <th title={t('L2%：2% 體積的 LETd 高於這個值（接近最大、不被單一雜訊體素撐高）')}>L2%</th>
                  <th title={t('最大 LETd（keV/µm）')}>{t('最大')}</th>
                  <th title={t('D·LETd 的平均（Gy·keV/µm）：劑量與 LET 一起看')}>D·LET</th>
                  {levels.map((x) => (
                    <th key={x} title={t('LETd ≥ {x} keV/µm 的體積比例', { x })}>
                      V≥{x}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {stats.structures.map((r) => (
                  <tr key={r.structure_id} data-structure={r.structure_id}>
                    <td>
                      <span className="swatch" style={{ background: `rgb(${r.color_rgb.join(',')})` }} /> {r.name}
                    </td>
                    <td>{Math.round(r.above_fraction * 100)}%</td>
                    <td>{fmt(r.letd_mean)}</td>
                    <td>{fmt(r.letd_dose_weighted)}</td>
                    <td>{fmt(r.letd_l2)}</td>
                    <td>{fmt(r.letd_max)}</td>
                    <td>{fmt(r.dlet_mean, 1)}</td>
                    {levels.map((x) => (
                      <td key={x}>{fmt(r.v_letd_pct[String(x)] ?? null, 0)}%</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <figure className="let-lvh">
            <svg width={W} height={H + 16} viewBox={`0 0 ${W} ${H + 16}`} role="img" aria-label={t('LET 體積直方圖（LVH）')}>
              <rect x={0} y={0} width={W} height={H} fill="none" stroke="currentColor" strokeOpacity={0.3} />
              {stats.structures
                .filter((r) => r.voxels_above > 0)
                .map((r) => (
                  <polyline key={r.structure_id} points={lvhPoints(stats.lvh_edges_kev_um, r.lvh_pct, W, H)} fill="none" stroke={`rgb(${r.color_rgb.join(',')})`} strokeWidth={1.5}>
                    <title>{r.name}</title>
                  </polyline>
                ))}
              <text x={0} y={H + 12} fontSize={10} fill="currentColor">
                0
              </text>
              <text x={W} y={H + 12} fontSize={10} fill="currentColor" textAnchor="end">
                {fmt(stats.lvh_edges_kev_um[stats.lvh_edges_kev_um.length - 1] ?? null, 1)} keV/µm
              </text>
            </svg>
            <figcaption className="muted small">{t('LVH：體積 %（縱軸）收到 ≥ 某個 LETd（橫軸）')}</figcaption>
          </figure>
          {stats.definition && <p className="muted small">{t('LETd 的定義：{d}', { d: stats.definition })}</p>}
        </>
      )}
    </section>
  );
}
