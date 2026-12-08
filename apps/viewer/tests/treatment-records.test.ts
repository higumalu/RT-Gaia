/**
 * 照射記錄（質子 PBS 的機器 log）：清單標籤、直方圖長條、重建與計畫重算工作的挑法、BEV 上超標 spot 的分組與查找、
 * BEV 畫圖（紅圈 ＋ 實際位置），以及資料頁的樹（計畫容納記錄）。
 */

import { describe, expect, it } from 'vitest';

import type { ImageRow, RtRow } from '../src/react/data/catalogApi';
import { EMPTY_TREE, expandMany, expandable, flatten, imageKey, loadedSeries, patientKey, planKey, studyKey, withRt, withSeries, withStudies } from '../src/react/data/tree';
import { drawBev } from '../src/react/modules/plan/bevDraw';
import type { BeamControlPoints, ControlPoint } from '../src/react/modules/plan/model';
import {
  flaggedAt,
  getRecordHighlight,
  highlightOf,
  histogramBars,
  interrupted,
  plannedJobs,
  reconJobsFor,
  recordLabel,
  referenceBeamsText,
  setRecordHighlight,
  type FlaggedSpot,
  type RecordJob,
  type TreatmentRecordRow,
} from '../src/react/modules/plan/treatmentRecordModel';

const row: TreatmentRecordRow = {
  record_id: 'r1',
  sop_instance_uid: 'r1',
  series_instance_uid: 's1',
  treatment_date: '20260105',
  treatment_time: '093000',
  ion: true,
  fractions: [1],
  beam_numbers: [1, 2],
  termination: ['NORMAL'],
  delivery_types: ['TREATMENT'],
};

const flag = (over: Partial<FlaggedSpot>): FlaggedSpot => ({
  beam: 1,
  layer: 0,
  cp: 0,
  spot: 0,
  x: 0,
  y: 0,
  xd: 1.5,
  yd: 0,
  dr: 1.5,
  planned: 1,
  delivered: 1,
  diff_pct: 0,
  reasons: ['position'],
  ...over,
});

function job(id: string, over: Record<string, unknown>, at: string): RecordJob {
  return { job_id: id, status: 'done', phase: '', percent: 100, error: null, requested_by: 'dr', requested_at: at, finished_at: at, loaded: [], summary: { plan_sop_uid: 'plan', ...over } } as unknown as RecordJob;
}

describe('照射記錄的清單與統計', () => {
  it('標籤：日期、時間、第幾次；中斷看結束狀態', () => {
    expect(recordLabel(row)).toMatch(/^2026-01-05 09:30 · /);
    expect(interrupted(row)).toBe(false);
    expect(interrupted({ termination: ['NORMAL', 'MACHINE'] })).toBe(true);
  });

  it('直方圖長條：寬度均分、高度對最大值正規化', () => {
    const bars = histogramBars({ edges: [0, 1, 2, 3], counts: [2, 4, 0], clipped: 0 });
    expect(bars.map((b) => b.h)).toEqual([0.5, 1, 0]);
    expect(bars[1]).toMatchObject({ x: 1 / 3, w: 1 / 3, from: 1, to: 2, count: 4 });
    expect(histogramBars({ edges: [0, 1], counts: [0], clipped: 0 })[0]!.h).toBe(0);
  });

  it('重建工作依記錄挑、計畫重算只挑同一份計畫、算完、不帶記錄的，最新的在前', () => {
    const rec = { treatment_record: { sop_instance_uids: ['r1'], fraction: 1, beams: [1, 2], beams_not_recorded: [], notes: [] } };
    const jobs = [
      job('a', {}, '2026-10-01T10:00'),
      job('b', rec, '2026-10-01T11:00'),
      job('c', {}, '2026-10-01T12:00'),
      job('d', { plan_sop_uid: 'other' }, '2026-10-01T13:00'),
      { ...job('e', {}, '2026-10-01T14:00'), status: 'running' } as RecordJob,
    ];
    expect(reconJobsFor(jobs, 'r1').map((j) => j.job_id)).toEqual(['b']);
    expect(reconJobsFor(jobs, 'r2')).toEqual([]);
    expect(plannedJobs(jobs, 'plan').map((j) => j.job_id)).toEqual(['c', 'a']);
  });
});

describe('BEV 上的超標 spot', () => {
  const cps: ControlPoint[] = [0, 1, 2, 3].map((i) => ({ index: i, jaws: { x: null, y: null }, mlc: [], ...(i % 2 === 0 ? { spots: { xy: [[0, 0]], weights: [1] }, energy_mev: 100 + i } : {}) }) as unknown as ControlPoint);
  const bcp = { number: 1, control_points: cps } as unknown as BeamControlPoints;

  it('依射束與控制點分組；一對控制點的第二點往前找；別的計畫不畫', () => {
    const h = highlightOf('plan', 'r1', { flagged: [flag({ cp: 0 }), flag({ cp: 2, spot: 3 }), flag({ beam: 2, cp: 0 })] });
    expect(Object.keys(h.byLayer).sort()).toEqual(['1:0', '1:2', '2:0']);
    expect(flaggedAt(h, 'plan', bcp, 0)).toHaveLength(1);
    expect(flaggedAt(h, 'plan', bcp, 3)[0]!.spot).toBe(3);
    expect(flaggedAt(h, 'other', bcp, 0)).toEqual([]);
    expect(flaggedAt(null, 'plan', bcp, 0)).toEqual([]);
    setRecordHighlight(h);
    expect(getRecordHighlight()).toBe(h);
    setRecordHighlight(null);
    expect(getRecordHighlight()).toBeNull();
  });

  it('畫圖：超標的 spot 畫紅圈、有實際位置再畫線與點，底下的計數寫幾個超標', () => {
    const calls: string[] = [];
    const texts: string[] = [];
    const store: Record<string, unknown> = {};
    const ctx = new Proxy(store, {
      get(target, prop: string) {
        if (prop in target) return target[prop];
        if (prop === 'measureText') return () => ({ width: 10 });
        if (prop === 'fillText') return (s: string) => texts.push(s);
        return (...args: unknown[]) => calls.push(`${prop}:${args.length}`);
      },
      set(target, prop: string, v) {
        target[prop] = v;
        if (prop === 'strokeStyle') calls.push(`stroke=${String(v)}`);
        return true;
      },
    }) as unknown as CanvasRenderingContext2D;
    drawBev(ctx, 200, 200, {
      cp: cps[0]!,
      devices: [],
      halfMm: 50,
      rotate: false,
      spots: { spots: { xy: [[0, 0]], weights: [1] }, energy: 100 },
      flagged: [flag({}), flag({ x: 5, y: 5, xd: null, yd: null, reasons: ['missing'] })],
    });
    expect(calls).toContain('stroke=#ff4d4f');
    expect(calls.filter((c) => c === 'setLineDash:1').length).toBeGreaterThanOrEqual(2);
    expect(texts.some((s) => s.includes('2'))).toBe(true);
  });
});

describe('資料頁的樹：計畫容納照射記錄', () => {
  const base = { study_instance_uid: 'st1', patient_id: 'P1', series_date: '', series_time: '', series_description: '', series_number: '', frame_of_reference_uid: '', manufacturer_model_name: '', instance_count: 1, is_image: false, refs: {}, links: {}, hit: true };
  const rec = { ...base, series_instance_uid: 'rec', modality: 'RTRECORD', kind: 'record' } as unknown as RtRow;
  const plan = { ...base, series_instance_uid: 'plan', modality: 'RTPLAN', kind: 'plan', doses: [], records: [rec] } as unknown as RtRow;
  const ct = { ...base, series_instance_uid: 'ct', modality: 'CT', is_image: true, kind: 'image', rt_count: 1 } as unknown as ImageRow;

  it('計畫只有記錄也可展開；展開後記錄在下一層；已載入序列含記錄', () => {
    let t = expandMany(EMPTY_TREE, [patientKey('P1'), studyKey('st1'), imageKey('ct')]);
    t = withStudies(t, 'P1', [{ kind: 'study', study_instance_uid: 'st1', patient_id: 'P1', study_date: '', study_description: '', image_series_count: 1, rt_object_count: 2, unlinked_count: 0, modalities: [], hit_count: 1 }]);
    t = withSeries(t, 'st1', { images: [ct], unlinked: [] });
    t = withRt(t, 'ct', [plan]);
    const patient = { kind: 'patient', patient_id: 'P1', study_count: 1, series_count: 3, image_series_count: 1, modalities: [], date_from: '', date_to: '', hit_count: 1 } as const;
    const rows = flatten(t, [patient]);
    const planRow = rows.find((r) => r.kind === 'rt' && r.row.kind === 'plan')!;
    expect(expandable(planRow)).toBe(true);
    const opened = flatten(expandMany(t, [planKey('plan')]), [patient]);
    const kinds = opened.map((r) => `${r.depth}:${r.kind === 'rt' ? r.row.kind : r.kind}`);
    expect(kinds.slice(-2)).toEqual(['3:plan', '4:record']);
    expect(loadedSeries(t).map((s) => s.series_instance_uid).sort()).toEqual(['ct', 'plan', 'rec']);
  });
});

describe('照射記錄：部分射束的比較', () => {
  it('參考只取部分射束時寫出來', () => {
    expect(referenceBeamsText({ conditions: { reference_beams: [1] } })).toBe('只跟計畫重算的射束 1 比');
    expect(referenceBeamsText({ conditions: { reference_beams: null } })).toBe('');
    expect(referenceBeamsText({})).toBe('');
  });
});
