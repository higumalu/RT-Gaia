/**
 * 重算劑量的近接治療選項（引擎固定 `brachy`）：模型（TG-43／研究用的 Monte Carlo）、TG-43 的 2D／1D、治療日期
 * （射源強度衰變到這天；空白 ＝ 計畫日期）、Monte Carlo 的光子數與劑量的量（介質／水）。
 */

import { t } from '../../../core/i18n';
import { BRACHY_HISTORY_PRESETS, BRACHY_MODELS, type BrachyChoice } from './brachyModel';
import { engineLabel, type DosecalcEngine } from './dosecalcModel';

export function BrachyCalcOptions({ engine, value, onChange }: { engine: DosecalcEngine | undefined; value: BrachyChoice; onChange: (v: BrachyChoice) => void }): React.JSX.Element {
  const set = (patch: Partial<BrachyChoice>): void => onChange({ ...value, ...patch });
  const mcReady = engine?.mc_ready === true;
  return (
    <>
      <span className="small dosecalc-engine-fixed" data-field="dosecalc-engine-brachy" title={engine && !engine.ready ? engine.reason : undefined}>
        {engineLabel('brachy')}
      </span>
      <select value={value.model} onChange={(e) => set({ model: e.target.value as BrachyChoice['model'] })} aria-label={t('劑量模型')} data-field="dosecalc-brachy-model">
        {BRACHY_MODELS.map((m) => (
          <option key={m.value} value={m.value} title={t(m.title)} disabled={m.value === 'mc' && !mcReady}>
            {t(m.label)}
            {m.value === 'mc' && !mcReady && engine?.mc_reason ? ` — ${engine.mc_reason}` : ''}
          </option>
        ))}
      </select>
      {value.model === 'tg43' ? (
        <select value={value.mode} onChange={(e) => set({ mode: e.target.value as BrachyChoice['mode'] })} aria-label={t('TG-43 的形式')} data-field="dosecalc-tg43-mode" title={t('2D：線射源（方向照通道路徑）；1D：點射源近似（各向異性因子）。沒有方向的種子一律 1D')}>
          <option value="2d">{t('2D 線射源')}</option>
          <option value="1d">{t('1D 點射源')}</option>
        </select>
      ) : (
        <>
          <select value={value.histories} onChange={(e) => set({ histories: Number(e.target.value) })} aria-label={t('統計量')} data-field="dosecalc-brachy-histories" title={t('放出的光子數：越多統計不確定度越小、計算越久')}>
            {BRACHY_HISTORY_PRESETS.map((h) => (
              <option key={h.value} value={h.value}>
                {t(h.label)}
              </option>
            ))}
          </select>
          <select value={value.doseQuantity} onChange={(e) => set({ doseQuantity: e.target.value as BrachyChoice['doseQuantity'] })} aria-label={t('劑量的量')} data-field="dosecalc-brachy-quantity" title={t('TG-186 建議報介質中的劑量（D_m,m）；水中的劑量（D_w,m）比較接近 TG-43 與 TPS')}>
            <option value="to medium">{t('介質中的劑量 D_m,m')}</option>
            <option value="to water">{t('水中的劑量 D_w,m')}</option>
          </select>
        </>
      )}
      <label className="small" title={t('射源強度從參考日期衰變到這個時間；空白 ＝ 用計畫日期（RTPlanDate）')}>
        {t('治療日期')} <input type="datetime-local" value={value.treatment} onChange={(e) => set({ treatment: e.target.value })} data-field="dosecalc-brachy-treatment" />
      </label>
    </>
  );
}
