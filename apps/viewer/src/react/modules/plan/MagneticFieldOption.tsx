/**
 * 重算劑量的「磁場（MR-Linac，研究）」選項：沒有／預設（Unity 1.5 T、MRIdian 0.35 T）／自訂（強度、IEC 軸）。
 * 只在 GPU 引擎、光子計畫時顯示；預設清單從 `/dosecalc/engines` 讀。
 */

import { useEffect, useState } from 'react';

import { t } from '../../../core/i18n';
import type { ViewerPanelProps } from '../../panels/types';
import { choiceKey, FIELD_AXES, fromKey, MAX_FIELD_T, presetLabel, type MagneticChoice, type MagneticPreset } from './magneticModel';

export function MagneticFieldOption({ api, value, onChange }: Pick<ViewerPanelProps, 'api'> & { value: MagneticChoice; onChange: (c: MagneticChoice) => void }): React.JSX.Element {
  const [presets, setPresets] = useState<MagneticPreset[]>([]);
  const [custom, setCustom] = useState<{ strength_t: number; direction_iec: string }>({ strength_t: 1.5, direction_iec: '-Y' });
  useEffect(() => {
    let cancelled = false;
    api.http.getJson<{ magnetic_field_presets?: MagneticPreset[] }>('/dosecalc/engines').then(
      (r) => !cancelled && setPresets(r.magnetic_field_presets ?? []),
      () => undefined,
    );
    return () => {
      cancelled = true;
    };
  }, [api.http]);
  const key = choiceKey(value);
  const setCustomField = (next: { strength_t: number; direction_iec: string }): void => {
    setCustom(next);
    onChange(next);
  };
  return (
    <span className="dosecalc-magnetic" data-field="dosecalc-magnetic">
      <select
        value={key}
        onChange={(e) => onChange(fromKey(e.target.value, custom))}
        aria-label={t('磁場（MR-Linac）')}
        data-field="dosecalc-magnetic-field"
        title={t('MR-Linac（研究用）：靜磁場讓二次電子受 Lorentz 力（電子回流效應、劑量側移）。只有 GPU Monte Carlo 能算；射束模型是示範的 FFF，機頭與低溫恆溫器沒有模擬')}
      >
        <option value="">{t('沒有磁場')}</option>
        {presets.map((p) => (
          <option key={p.preset} value={`preset:${p.preset}`}>
            {presetLabel(p)}
          </option>
        ))}
        <option value="custom">{t('自訂磁場')}</option>
      </select>
      {key === 'custom' && (
        <>
          <input
            type="number"
            min={0.05}
            max={MAX_FIELD_T}
            step={0.05}
            value={custom.strength_t}
            onChange={(e) => setCustomField({ ...custom, strength_t: Number(e.target.value) })}
            aria-label={t('磁場強度（T）')}
            data-field="dosecalc-magnetic-strength"
            className="small-number"
          />
          <select value={custom.direction_iec} onChange={(e) => setCustomField({ ...custom, direction_iec: e.target.value })} aria-label={t('磁場方向（IEC fixed）')} data-field="dosecalc-magnetic-axis">
            {FIELD_AXES.map((a) => (
              <option key={a} value={a}>
                {`IEC ${a.replace('-', '−')}`}
              </option>
            ))}
          </select>
        </>
      )}
    </span>
  );
}
