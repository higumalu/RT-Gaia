/**
 * 逆向計畫面板的「知識導向」區塊（實驗用）：選科部的模型 → 預測這個病例每個器官做得到的劑量（平均、D20%、D50%，
 * 括號是依據的病例數）→ 加進條件組當目標（換掉上一次知識導向加的，自己加的不動）。模型在管理頁建。
 */

import { useEffect, useState } from 'react';

import { t } from '../../../core/i18n';
import type { ViewerApi } from '../../../core';
import { basisNote, mergeKbpGoals, modelSummary, predictionCells, type KbpModel, type KbpPrediction } from './kbp';
import { topRx, type GoalSet } from './model';
import { backendMessage } from '../../../core/transport/errors';

export function KbpSection({ api, base, draft, onChange }: { api: ViewerApi; base: string; draft: GoalSet; onChange: (next: GoalSet) => void }): React.JSX.Element | null {
  const { http } = api;
  const [models, setModels] = useState<KbpModel[]>([]);
  const [modelId, setModelId] = useState('');
  const [pred, setPred] = useState<KbpPrediction | null>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let cancelled = false;
    http.getJson<{ models: KbpModel[] }>('/planning/kbp/models').then(
      (r) => {
        if (cancelled) return;
        setModels(r.models);
        setModelId((cur) => cur || r.models[0]?.model_id || '');
      },
      () => undefined,
    );
    return () => {
      cancelled = true;
    };
  }, [http]);
  if (models.length === 0) return null;
  const rx = topRx(draft);
  const predict = async (): Promise<void> => {
    setBusy(true);
    try {
      setPred(await http.postJson<KbpPrediction>(`${base}/kbp/predict`, { model_id: modelId, rx_gy: rx, fractions: draft.fractions }));
    } catch (e) {
      api.commands.setError(t('知識導向預測失敗：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(false);
    }
  };
  const model = models.find((m) => m.model_id === modelId);
  return (
    <section className="planning-kbp">
      <header className="slab-subheader">{t('知識導向（實驗用）')}</header>
      <div className="slab-row">
        <select value={modelId} onChange={(e) => {
          setModelId(e.target.value);
          setPred(null);
        }} aria-label={t('知識導向模型')} data-field="planning-kbp-model">
          {models.map((m) => (
            <option key={m.model_id} value={m.model_id}>
              {m.name}
            </option>
          ))}
        </select>
        <button type="button" disabled={busy || !rx || !modelId} onClick={() => void predict()} data-action="planning-kbp-predict" title={rx ? undefined : t('先設處方劑量')}>
          {busy ? t('預測中…') : t('預測')}
        </button>
      </div>
      {model && <p className="muted small">{modelSummary(model)}</p>}
      {pred && (
        <>
          <table className="planning-kbp-table">
            <thead>
              <tr>
                <th>{t('器官')}</th>
                <th>{t('平均')}</th>
                <th>D20%</th>
                <th>D50%</th>
              </tr>
            </thead>
            <tbody>
              {pred.structures.map((s) => {
                const c = predictionCells(s);
                return (
                  <tr key={s.structure_id} data-structure={s.standard}>
                    <td title={[s.standard, basisNote(s)].filter(Boolean).join(' · ')}>
                      {s.name}
                      {basisNote(s) ? ' ⚠' : ''}
                    </td>
                    {s.samples === 0 ? (
                      <td colSpan={3} className="muted">
                        {t('模型裡沒有這個器官')}
                      </td>
                    ) : (
                      <>
                        <td>{c.mean}</td>
                        <td>{c.d20}</td>
                        <td>{c.d50}</td>
                      </>
                    )}
                  </tr>
                );
              })}
            </tbody>
          </table>
          <p className="muted small">{t('括號是依據的病例數（器官比這個病例更靠近 target 的）；「–」＝ 沒有幾何比較不利的病例，不預測。只比同一類分次、target 不比這個病例小太多的病例（⚠ ＝ 沒有，放寬了）。預測是過去做到的最好結果，當成目標（優先序 3），不是硬限制。')}</p>
          <button type="button" disabled={pred.goals.length === 0} onClick={() => onChange(mergeKbpGoals(draft, pred.goals))} data-action="planning-kbp-add">
            {t('加入 {n} 條目標', { n: pred.goals.length })}
          </button>
        </>
      )}
    </section>
  );
}
