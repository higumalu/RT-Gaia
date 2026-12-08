/**
 * 還沒最佳化的射束的 BEV 預覽：DRR ＋ 條件用到的結構投影（跟計畫面板的 BEV 同一套畫法），看射束會穿過哪些器官。
 * 開口要最佳化之後才有，這裡不畫。拖曳中請求延後 250 ms，同一個角度只抓一次。
 */

import { useEffect, useRef, useState } from 'react';

import type { ViewerApi } from '../../../core';
import { t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import { drawBev } from '../plan/bevDraw';
import { MAX_DRR_STRUCTURES, type ControlPoint, type DrrResponse } from '../plan/model';
import type { BeamSetup } from './beamGeometry';
import type { GoalSet, ScenarioBeam } from './model';

const BEV_SIZE = 192;
const BEV_HALF_MM = 120;
const DEBOUNCE_MS = 250;
const CACHE_MAX = 32;
const cache = new Map<string, Promise<{ image: HTMLImageElement; resp: DrrResponse }>>();

/** 條件用到的結構（處方的在前），最多 12 個。 */
export function bevStructureIds(draft: GoalSet): string[] {
  const ids = [...draft.prescription.map((p) => p.structure_id), ...draft.goals.map((g) => g.structure_id)].filter((x): x is string => !!x);
  return [...new Set(ids)].slice(0, MAX_DRR_STRUCTURES);
}

/** BEV 的等中心（CT 的病人座標）：等中心；電子是 target 的中心。沒有 → null。 */
export function bevCenterLps(setup: BeamSetup): readonly number[] | null {
  return setup.isocenter_lps ?? setup.target_center_lps;
}

export function planningDrrPath(studyId: string, setup: BeamSetup, iso: readonly number[], beam: ScenarioBeam, structureIds: readonly string[]): string {
  const q = new URLSearchParams({
    iso: iso.map((v) => v.toFixed(1)).join(','),
    gantry: String(beam.gantry_deg),
    collimator: String(beam.collimator_deg),
    couch: String(beam.couch_deg),
    position: setup.patient_position,
    sad: String(setup.sad_mm),
    ct: setup.ct_series_id,
    size: String(BEV_SIZE),
    half: String(BEV_HALF_MM),
  });
  if (structureIds.length) q.set('structure_ids', structureIds.join(','));
  return `/studies/${encodeURIComponent(studyId)}/planning/drr?${q.toString()}`;
}

function load(path: string, getJson: <T>(p: string) => Promise<T>): Promise<{ image: HTMLImageElement; resp: DrrResponse }> {
  let p = cache.get(path);
  if (p === undefined) {
    p = getJson<DrrResponse>(path).then(
      (resp) =>
        new Promise((resolve, reject) => {
          const image = new Image();
          image.onload = () => resolve({ image, resp });
          image.onerror = () => reject(new Error('DRR image decode failed'));
          image.src = `data:image/png;base64,${resp.png_base64}`;
        }),
    );
    p.catch(() => cache.delete(path));
    cache.set(path, p);
    if (cache.size > CACHE_MAX) cache.delete(cache.keys().next().value!);
  }
  return p;
}

/** 沒有開口的控制點（BEV 只畫 DRR、結構、格線、等中心）。 */
function bareControlPoint(beam: ScenarioBeam): ControlPoint {
  return { index: 0, gantry_deg: beam.gantry_deg, collimator_deg: beam.collimator_deg, couch_deg: beam.couch_deg, weight: null, mu: null, dose_rate: null, jaws: { x: null, y: null }, mlc: {} };
}

export function PlanningBev(props: { api: ViewerApi; setup: BeamSetup; beam: ScenarioBeam; draft: GoalSet; electron: boolean; on: boolean; setOn: (on: boolean) => void }): React.JSX.Element {
  const { api, setup, beam, draft, on } = props;
  const { studyId } = api.state;
  const ids = bevStructureIds(draft);
  const iso = bevCenterLps(setup);
  const path = on && studyId && iso && setup.supported_position ? planningDrrPath(studyId, setup, iso, beam, ids) : null;
  const [drr, setDrr] = useState<{ image: HTMLImageElement; resp: DrrResponse } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const getJsonRef = useRef(api.http.getJson.bind(api.http));
  getJsonRef.current = api.http.getJson.bind(api.http);
  useEffect(() => {
    if (path === null) return undefined;
    let cancelled = false;
    const timer = setTimeout(() => {
      load(path, getJsonRef.current).then(
        (d) => {
          if (cancelled) return;
          setDrr(d);
          setError(null);
        },
        (e: unknown) => !cancelled && setError(backendMessage(e)),
      );
    }, DEBOUNCE_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [path]);

  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const hostRef = useRef<HTMLDivElement | null>(null);
  const [size, setSize] = useState(0);
  useEffect(() => {
    const host = hostRef.current;
    if (!host) return undefined;
    const ro = new ResizeObserver(() => setSize(host.clientWidth));
    ro.observe(host);
    setSize(host.clientWidth);
    return () => ro.disconnect();
  }, [on]);
  const title = `${beam.name} · ${t('機架 {g}°', { g: +beam.gantry_deg.toFixed(1) })}${beam.couch_deg ? ` · ${t('床 {c}°', { c: +beam.couch_deg.toFixed(1) })}` : ''}`;
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas || size === 0) return;
    const dpr = window.devicePixelRatio || 1;
    canvas.width = Math.round(size * dpr);
    canvas.height = Math.round(size * dpr);
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    drawBev(ctx, size, size, {
      cp: bareControlPoint(beam),
      devices: [],
      halfMm: BEV_HALF_MM,
      rotate: true,
      dpr,
      title,
      background: drr ? { image: drr.image, halfMm: drr.resp.half_mm, opacity: 1 } : undefined,
      contours: drr?.resp.contours,
      footer: props.electron ? t('等中心在 target 中心（最佳化時移到皮膚）') : t('開口要最佳化之後才有'),
    });
  }, [drr, size, beam, title, props.electron]);

  return (
    <div className="planning-bev-wrap">
      <label className="small" title={t('選中射束的射束視角：DRR 與條件用到的結構投影（開口要最佳化之後才有）')}>
        <input type="checkbox" checked={on} onChange={(e) => props.setOn(e.target.checked)} data-field="planning-show-bev" /> {t('BEV 預覽')}
      </label>
      {on && (
        <>
          <div className="planning-bev" ref={hostRef} data-gantry={drr?.resp.gantry_deg}>
            <canvas ref={canvasRef} className="bev-canvas" style={{ width: '100%', height: '100%' }} />
          </div>
          {error && <p className="muted small">{t('BEV 算不出來：{msg}', { msg: error })}</p>}
        </>
      )}
    </div>
  );
}
