/**
 * 當日影像的劑量計算（形變）：用病例裡存的形變配準，還是重新算 demons。只列連接計畫 CT 與這組影像（兩個方向都可以）
 * 的形變配準；沒有就不畫。值 '' ＝ 重新算。
 */

import { useEffect, useState } from 'react';

import { t } from '../../../core/i18n';
import type { ViewerPanelProps } from '../../panels/types';
import { entryTitle, type RegistrationEntry } from './jobsModel';

export function connectingRegistrations(entries: readonly RegistrationEntry[], planFor: string, imageFor: string): RegistrationEntry[] {
  return entries.filter(
    (e) =>
      e.kind === 'deformable' &&
      ((e.fixed_frame_of_reference_uid === planFor && e.moving_frame_of_reference_uid === imageFor) ||
        (e.fixed_frame_of_reference_uid === imageFor && e.moving_frame_of_reference_uid === planFor)),
  );
}

export function DailyRegistrationPicker({ api, planFor, imageSeriesId, value, onChange }: ViewerPanelProps & { planFor: string; imageSeriesId: string; value: string; onChange: (id: string) => void }): React.JSX.Element | null {
  const { studyId } = api.state;
  const { http } = api;
  const [entries, setEntries] = useState<readonly RegistrationEntry[]>([]);
  useEffect(() => {
    if (!studyId) return undefined;
    let cancelled = false;
    http.getJson<{ registrations: RegistrationEntry[] }>(`/studies/${encodeURIComponent(studyId)}/registrations`).then(
      (r) => !cancelled && setEntries(r.registrations),
      () => undefined,
    );
    return () => {
      cancelled = true;
    };
  }, [http, studyId]);
  const imageFor = api.state.layers.find((l) => l.contentRef === imageSeriesId)?.frameOfReferenceUid ?? '';
  const options = connectingRegistrations(entries, planFor, imageFor);
  useEffect(() => {
    if (value && !options.some((o) => o.registration_id === value)) onChange('');
  }, [value, options, onChange]);
  if (options.length === 0) return null;
  return (
    <select value={value} onChange={(e) => onChange(e.target.value)} aria-label={t('形變配準')} data-field="dosecalc-registration" title={t('用病例裡存的形變配準（不重算），或重新算 demons')}>
      <option value="">{t('形變：重新算（demons）')}</option>
      {options.map((o) => (
        <option key={o.registration_id} value={o.registration_id}>
          {t('形變：用 {name}', { name: entryTitle(o) })}
        </option>
      ))}
    </select>
  );
}
