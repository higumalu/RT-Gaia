/**
 * 質子 PBS 計畫的「計畫檢查」：對照機器設定檔的一致性與可照射性（能量、spot 範圍與 MU、meterset、range shifter、
 * snout、paintings、照射時間）。沒過的、要注意的排前面。
 */

import { useState } from 'react';

import { t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import type { ViewerPanelProps } from '../../panels/types';
import { ION_CHECK_MARK, sortedIonChecks, type IonCheckResult, type PlanInfo } from './model';

export function IonCheckSection({ api, plan }: ViewerPanelProps & { plan: PlanInfo }): React.JSX.Element | null {
  const { studyId } = api.state;
  const [result, setResult] = useState<IonCheckResult | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  if (!studyId) return null;
  const run = async (): Promise<void> => {
    setBusy(true);
    setProblem(null);
    try {
      setResult(await api.http.getJson<IonCheckResult>(`/studies/${encodeURIComponent(studyId)}/plans/${encodeURIComponent(plan.plan_id)}/ion-check`));
    } catch (e) {
      setProblem(backendMessage(e));
    } finally {
      setBusy(false);
    }
  };
  const s = result?.summary;
  return (
    <section className="plan-ion-check" data-section="ion-check">
      <header className="slab-subheader">{t('計畫檢查（質子 PBS）')}</header>
      <div className="slab-row">
        <button type="button" disabled={busy} onClick={() => void run()} data-action="ion-check" title={t('對照機器設定檔：能量、spot 範圍與 MU、meterset 一致、range shifter、snout、paintings、照射時間')}>
          {busy ? t('檢查中…') : result ? t('重新檢查') : t('檢查計畫')}
        </button>
        {s && (
          <span className="small" data-field="ion-check-summary">
            {t('{fail} 項沒過、{warn} 項要注意、{ok} 項通過', { fail: s.fail, warn: s.warn, ok: s.ok })}
          </span>
        )}
      </div>
      {problem && <p className="warning small">{problem}</p>}
      {result && (
        <ul className="plan-ion-checks">
          {sortedIonChecks(result.checks).map((c, i) => (
            <li key={i} data-status={c.status} className={c.status === 'fail' || c.status === 'warn' ? 'warning small' : 'small'}>
              <span className="plan-ion-mark">{ION_CHECK_MARK[c.status]}</span> {c.beam ? t('{beam}：', { beam: c.beam }) : ''}
              {c.detail}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
