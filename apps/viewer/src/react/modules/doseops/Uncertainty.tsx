/**
 * 劑量計算的統計不確定度圖（1σ，%）、形變配準的位移圖（|u|，mm）與質子的 LETd 圖（keV/µm）：載入結果時一起產生，
 * 預設隱藏。列在同一個空間底下：顯示開關、門檻線開關、色階條；選取後有說明與「丟棄」。不是劑量 —— 不能運算、
 * 不畫 DVH、不存成 RTDOSE。
 */

import { displacementDisplayOf, letdColorFraction, letdDisplayOf, letdLut, uncertaintyColorFraction, uncertaintyDisplayOf, uncertaintyLut, type Layer } from '../../../core';
import { t } from '../../../core/i18n';
import type { ViewerPanelProps } from '../../panels/types';
import type { DoseOpResult } from './model';
import { backendMessage } from '../../../core/transport/errors';

const LUT = uncertaintyLut();
const LETD_LUT = letdLut();

function rgb(fraction: number, lut: Uint8Array = LUT): string {
  const k = Math.round(Math.min(1, Math.max(0, fraction)) * 255);
  return `rgb(${lut[k * 3]},${lut[k * 3 + 1]},${lut[k * 3 + 2]})`;
}

export type ScalarMapKind = 'uncertainty' | 'displacement' | 'letd';

/** 每一種非劑量純量圖的顯示：上限、線、單位、符號、色階。 */
export function scalarMapDisplay(kind: ScalarMapKind, layer: Pick<Layer, 'params'>): { max: number; threshold: number; isolines: boolean; unit: string; symbol: string; lut: Uint8Array; fraction: (v: number, max: number) => number; jacobian: boolean } {
  if (kind === 'displacement') {
    const v = displacementDisplayOf(layer);
    // 位移圖的 Jacobian 版：無單位、沒有等值線
    if (v.jacobian) return { max: v.maxMm, threshold: v.thresholdMm, isolines: false, unit: '', symbol: 'J', lut: LUT, fraction: uncertaintyColorFraction, jacobian: true };
    return { max: v.maxMm, threshold: v.thresholdMm, isolines: v.isolines, unit: ' mm', symbol: '|u|', lut: LUT, fraction: uncertaintyColorFraction, jacobian: false };
  }
  if (kind === 'letd') {
    const v = letdDisplayOf(layer);
    return { max: v.maxKevUm, threshold: v.thresholdKevUm, isolines: v.isolines, unit: ' keV/µm', symbol: 'LET', lut: LETD_LUT, fraction: letdColorFraction, jacobian: false };
  }
  const u = uncertaintyDisplayOf(layer);
  return { max: u.maxPercent, threshold: u.thresholdPercent, isolines: u.isolines, unit: '%', symbol: 'σ', lut: LUT, fraction: uncertaintyColorFraction, jacobian: false };
}

export function UncertaintyObject({ api, layer, result, selected, onSelect, onDiscarded, kind = 'uncertainty' }: ViewerPanelProps & { layer: Layer; result: DoseOpResult | undefined; selected: boolean; onSelect: () => void; onDiscarded: () => void; kind?: ScalarMapKind }): React.JSX.Element {
  const mm = kind === 'displacement';
  const let_ = kind === 'letd';
  const d = scalarMapDisplay(kind, layer);
  const jac = d.jacobian; // 配準的 Jacobian 圖：無單位、沒有等值線
  const unit = d.unit;
  const discard = async (): Promise<void> => {
    const { studyId } = api.state;
    if (!studyId) return;
    try {
      await api.http.deleteJson(`/studies/${encodeURIComponent(studyId)}/dose-ops/${encodeURIComponent(layer.contentRef)}`);
      onDiscarded();
    } catch (e) {
      api.commands.setError(t('丟棄失敗：{msg}', { msg: backendMessage(e) }));
    }
  };
  const stops = [0, 1 / 3, 2 / 3, 1].map((f) => `${rgb(f, d.lut)} ${Math.round(f * 100)}%`).join(', ');
  return (
    <li className={`dose-object uncertainty-object${selected ? ' selected' : ''}`} data-series={layer.contentRef}>
      <button type="button" className="dose-object-name" aria-pressed={selected} onClick={onSelect} title={let_ ? t('選取這個 LETd 圖') : mm ? t('選取這個位移圖') : t('選取這個不確定度圖')}>
        {result?.text ?? layer.label}
      </button>
      <div className="layer-row uncertainty-row">
        <label className="visibility" title={t('顯示／隱藏')}>
          <input type="checkbox" checked={layer.visible} onChange={(e) => api.commands.setVisible(layer.layerId, e.target.checked)} data-field="uncertainty-visible" />
        </label>
        <span className="kind">{d.symbol}</span>
        {layer.visible && !jac && (
          <label className="small" title={let_ ? t('LETd {p} keV/µm 的線', { p: d.threshold }) : mm ? t('位移 {p} mm 的線', { p: d.threshold }) : t('不確定度 {p}% 的線', { p: d.threshold })}>
            <input type="checkbox" checked={d.isolines} onChange={(e) => api.commands.setLayerParams(layer.layerId, { isolines: e.target.checked })} data-field="uncertainty-isolines" />
            {t('{p} 線', { p: `${d.threshold}${unit}` })}
          </label>
        )}
      </div>
      {layer.visible && (
        <div className="uncertainty-scale small" role="img" aria-label={t('色階：0 到 {max}', { max: `${d.max}${unit}` })}>
          <span className="uncertainty-scale-bar" style={{ background: `linear-gradient(to right, ${stops})` }} />
          <span className="uncertainty-scale-axis">
            <span style={{ left: 0 }}>0</span>
            <span style={{ left: `${d.fraction(d.threshold, d.max) * 100}%` }}>{d.threshold}{unit}</span>
            <span style={{ right: 0 }}>≥ {d.max}{unit}</span>
          </span>
        </div>
      )}
      {selected && (
        <div className="uncertainty-details small" data-for={layer.contentRef}>
          {jac ? (
            <p>{t('形變配準的 Jacobian 行列式：每一點附近的體積變化（< 1 收縮、> 1 擴張、≤ 0 摺疊 —— 摺疊的地方配準一定錯了）。')}</p>
          ) : let_ ? (
            <>
              <p>{t('劑量平均 LET（LETd，keV/µm）：水中、單位密度、一次與二次質子、不限制（EPTN 2024 的定義）。劑量低於最大值 10% 的地方不畫。')}</p>
              <p className="muted">{t('LETd 不是劑量：處方與評估仍用 Gy(RBE)（固定 RBE 1.1）；高 LETd 落在器官裡時（尤其射程末端），可變 RBE 的劑量會比 1.1 高。')}</p>
            </>
          ) : mm ? (
            <p>{t('形變配準的位移大小：當天的解剖上每一點跟計畫 CT 對應點的距離（mm）。大的地方是解剖變化（或配準可能出錯）的地方，映回計畫解剖的劑量在那裡最不確定。')}</p>
          ) : (
            <>
              <p>{t('每個體素的統計不確定度（1σ，相對於該點的劑量）。劑量低於最大值 10% 的地方不畫。')}</p>
              <p className="muted">{t('比 {p}% 大的地方，雜訊本身就可能讓 3% 的 γ 判準失敗：加歷史數或用較粗的計算網格可以降低。', { p: d.threshold })}</p>
            </>
          )}
          <div className="buttons small">
            <button type="button" onClick={() => void discard()} data-action="uncertainty-discard">
              {t('丟棄')}
            </button>
          </div>
        </div>
      )}
    </li>
  );
}
