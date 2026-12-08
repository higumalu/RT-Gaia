/**
 * IMPT（質子 PBS 的逆向計畫，研究用）的選項：spot 間距、自動選角、穩健最佳化（擺位、射程、情境、方式）、對照的標稱計畫、
 * Monte Carlo 的質子數。射束方向、計算網格、正常組織項沿用「最佳化」區塊的共用欄位。
 */

import { t } from '../../../core/i18n';
import {
  IMPT_DEFAULTS,
  IMPT_HISTORY_CHOICES,
  imptScenarioCount,
  RANGE_PCT_CHOICES,
  SETUP_MM_CHOICES,
  SPOT_SPACING_CHOICES,
  type Scenario,
} from './model';

export function ImptOptions({ scenario, setScenario }: { scenario: Scenario; setScenario: (s: Scenario) => void }): React.JSX.Element {
  const o = { ...IMPT_DEFAULTS, ...scenario.options };
  const set = (patch: Partial<Scenario['options']>): void => setScenario({ ...scenario, options: { ...scenario.options, ...patch } });
  const robust = o.robust ?? true;
  return (
    <div className="planning-impt" data-section="planning-impt">
      <p className="muted small">
        {t('IMPT（研究用）：spot 與能量層照 target 擺（等中心平面上的方格、每條射線的水等效深度），用解析鉛筆束算劑量影響矩陣做最佳化；劑量用質子 Monte Carlo 判定（Gy(RBE)，RBE 1.1），差值修正後再最佳化。每個 spot 的 MU 不是 0 就不低於機器的最小 MU。示範的質子射束模型與機器，不代表任何實機。')}
      </p>
      <div className="slab-row">
        <select value={o.spot_spacing_mm ?? 5} onChange={(e) => set({ spot_spacing_mm: Number(e.target.value) })} aria-label={t('spot 間距')} data-field="planning-spot-spacing" title={t('等中心平面上相鄰 spot 的距離：越小越能順形、spot 越多、算得越久')}>
          {SPOT_SPACING_CHOICES.map((v) => (
            <option key={v} value={v}>
              {t('spot 間距 {mm} mm', { mm: v })}
            </option>
          ))}
        </select>
        <select value={scenario.beams.length ? 0 : (o.auto_angles ?? 0)} disabled={scenario.beams.length > 0} onChange={(e) => set({ auto_angles: Number(e.target.value) })} aria-label={t('自動選角')} data-field="planning-impt-auto-angles" title={t('沒有指定射束時：每 10° 試一個機架角，挑 target 的水等效路徑短又均勻、射程不停在危及器官前面的方向（彼此至少差 40°）')}>
          <option value={0}>{scenario.beams.length ? t('照上面的射束') : t('照質子計畫的射束')}</option>
          {[1, 2, 3].map((n) => (
            <option key={n} value={n}>
              {t('自動選 {n} 個方向', { n })}
            </option>
          ))}
        </select>
        <label className="small" title={t('最佳化之後，MU 低於這個射束每層平均 1/4 的能量層整層拿掉再最佳化（最多三輪）：換層是照射時間的大宗')}>
          <input type="checkbox" checked={o.layer_reduction ?? false} onChange={(e) => set({ layer_reduction: e.target.checked })} data-field="planning-impt-layers" /> {t('減少能量層')}
        </label>
        <select value={o.mc_histories ?? 4_000_000} onChange={(e) => set({ mc_histories: Number(e.target.value) })} aria-label={t('Monte Carlo 的質子數')} data-field="planning-impt-histories" title={t('修正用的 Monte Carlo 的質子數；最後一次（判定用）自動加到 target 裡的統計不確定度約 1 %')}>
          {IMPT_HISTORY_CHOICES.map((v) => (
            <option key={v} value={v}>
              {t('Monte Carlo {n} 個質子', { n: `${v / 1e6}M` })}
            </option>
          ))}
        </select>
      </div>
      <div className="slab-row">
        <label className="small" title={t('同時看標稱與誤差情境的劑量：target 用每個體素在所有情境裡最低的劑量、熱點與危及器官用最高的（或整體最差的情境）')}>
          <input type="checkbox" checked={robust} onChange={(e) => set({ robust: e.target.checked })} data-field="planning-impt-robust" /> {t('穩健最佳化')}
        </label>
        {robust && (
          <>
            <select value={o.setup_mm ?? 3} onChange={(e) => set({ setup_mm: Number(e.target.value) })} aria-label={t('擺位誤差')} data-field="planning-impt-setup">
              {SETUP_MM_CHOICES.map((v) => (
                <option key={v} value={v}>
                  {t('擺位 ±{mm} mm', { mm: v })}
                </option>
              ))}
            </select>
            <select value={o.range_pct ?? 3.5} onChange={(e) => set({ range_pct: Number(e.target.value) })} aria-label={t('射程誤差')} data-field="planning-impt-range">
              {RANGE_PCT_CHOICES.map((v) => (
                <option key={v} value={v}>
                  {t('射程 ±{pct}%', { pct: v })}
                </option>
              ))}
            </select>
            <select value={o.scenario_set ?? 'axes'} onChange={(e) => set({ scenario_set: e.target.value as 'axes' | 'combined' })} aria-label={t('誤差情境')} data-field="planning-impt-scenarios" title={t('六個方向的位移與兩個射程分開看，或位移與射程的每個組合')}>
              <option value="axes">{t('情境：位移與射程分開')}</option>
              <option value="combined">{t('情境：位移 × 射程')}</option>
            </select>
            <select value={o.robust_mode ?? 'vwwc'} onChange={(e) => set({ robust_mode: e.target.value as 'vwwc' | 'minimax' })} aria-label={t('穩健最佳化的方式')} data-field="planning-impt-mode">
              <option value="vwwc">{t('逐體素最差')}</option>
              <option value="minimax">{t('整體最差的情境')}</option>
            </select>
            <label className="small" title={t('同一組 spot 另做一個只看標稱情境的計畫，兩個都做誤差情境的評估，看穩健最佳化換到了什麼')}>
              <input type="checkbox" checked={o.compare_nominal ?? true} onChange={(e) => set({ compare_nominal: e.target.checked })} data-field="planning-impt-compare" /> {t('對照標稱計畫')}
            </label>
            <span className="muted small">{t('{n} 個情境（含標稱）', { n: imptScenarioCount(o) })}</span>
          </>
        )}
      </div>
    </div>
  );
}
