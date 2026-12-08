/**
 * 影像配準的介面邏輯：請求的組法、狀態文字、品質指標（不好的標警示）、地標 TRE 表、位移場解碼、
 * 變形網格線（零位移 ＝ 規則網格、均勻位移整片平移、場外斷開、fixed 不是 primary 時經它的對位）、
 * 劑量計算可選的配準（連接計畫 CT 與當日影像，兩個方向）、Jacobian 圖的顯示參數；不同模態預設 MIND、選了別的要提醒。
 */

import { describe, expect, it } from 'vitest';

import { displacementDisplayOf, type ViewReference } from '../src/core';
import { connectingRegistrations } from '../src/react/modules/registration/DailyRegistrationPicker';
import { sampleField, warpedGridLines, type DvfField } from '../src/react/modules/registration/dvfGrid';
import {
  DEFAULT_FORM,
  decodeField,
  entryTitle,
  crossModality,
  formProblem,
  jobStatusText,
  methodWarning,
  metricRows,
  requestBody,
  rowsToColumnMajor,
  suggestedMethod,
  treTable,
  withMethod,
  type RegistrationEntry,
  type RegistrationResult,
} from '../src/react/modules/registration/jobsModel';

const axial: ViewReference = {
  frameOfReferenceUid: 'for.p',
  displayGridId: 'dg',
  planeOrigin: [0, 0, 0],
  viewPlaneNormal: [0, 0, 1],
  viewUp: [0, -1, 0],
  slabThicknessMm: 0,
  temporalGroupId: null,
  frameIndex: null,
};
const IDENT16 = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1];

function field(u: readonly [number, number, number], n = 11, spacing = 5): DvfField {
  const data = new Float32Array(n * n * n * 3);
  for (let i = 0; i < n * n * n; i += 1) data.set(u, i * 3);
  const o = -((n - 1) / 2) * spacing;
  return { size: [n, n, n], spacing: [spacing, spacing, spacing], origin: [o, o, o], direction: [1, 0, 0, 0, 1, 0, 0, 0, 1], data };
}

describe('request and status', () => {
  it('builds the body; deformable carries method, rigid mode and the grid', () => {
    const rigid = requestBody({ ...DEFAULT_FORM, fixedSeriesId: 'f', movingSeriesId: 'm' });
    expect(rigid).toEqual({ fixed_series_id: 'f', moving_series_id: 'm', type: 'rigid', start: 'current', region: 'body' });
    const dir = requestBody({ ...DEFAULT_FORM, fixedSeriesId: 'f', movingSeriesId: 'm', type: 'deformable', method: 'bspline', rigid: 'current', gridMm: 3 });
    expect(dir).toMatchObject({ type: 'deformable', method: 'bspline', rigid: 'current', params: { grid_mm: 3 } });
    expect(formProblem({ ...DEFAULT_FORM, fixedSeriesId: 'a', movingSeriesId: 'a' })).not.toBeNull();
    expect(formProblem({ ...DEFAULT_FORM, fixedSeriesId: '', movingSeriesId: 'a' })).not.toBeNull();
    expect(formProblem({ ...DEFAULT_FORM, fixedSeriesId: 'a', movingSeriesId: 'b' })).toBeNull();
  });

  it('different modalities default to MIND and warn on the intensity methods', () => {
    expect(crossModality('CT', 'MR')).toBe(true);
    expect(crossModality('ct', 'CT')).toBe(false);
    expect(crossModality(undefined, 'MR')).toBe(false);
    expect(suggestedMethod('CT', 'MR')).toBe('mind');
    expect(suggestedMethod('CT', 'CT')).toBe('demons');
    expect(suggestedMethod('CT', undefined)).toBe('demons');
    const dir = { ...DEFAULT_FORM, fixedSeriesId: 'f', movingSeriesId: 'm', type: 'deformable' as const };
    expect(methodWarning({ ...dir, method: 'bspline' }, 'CT', 'MR')).toMatch(/MR.*CT/);
    expect(methodWarning({ ...dir, method: 'demons' }, 'CT', 'MR')).not.toBeNull();
    expect(methodWarning({ ...dir, method: 'mind' }, 'CT', 'MR')).toBeNull();
    expect(methodWarning({ ...dir, method: 'demons' }, 'CT', 'CT')).toBeNull();
    expect(methodWarning({ ...dir, type: 'rigid', method: 'demons' }, 'CT', 'MR')).toBeNull();
    expect(withMethod({ ...dir, gridMm: 2.5 }, 'mind')).toMatchObject({ method: 'mind', gridMm: 1.5 });
    expect(withMethod({ ...dir, gridMm: 1 }, 'mind').gridMm).toBe(1);
    expect(withMethod({ ...dir, gridMm: 2.5 }, 'bspline')).toMatchObject({ method: 'bspline', gridMm: 2.5 });
  });

  it('status text: queued, running with the phase, cancelled, failed', () => {
    expect(jobStatusText({ status: 'running', phase: 'registering:deformable', percent: 62, error: null })).toContain('62');
    expect(jobStatusText({ status: 'failed', phase: 'failed', percent: 0, error: 'cancelled' })).not.toContain('cancelled');
    expect(jobStatusText({ status: 'failed', phase: 'failed', percent: 0, error: 'boom' })).toContain('boom');
  });
});

describe('metrics and TRE', () => {
  const r: RegistrationResult = {
    type: 'deformable',
    matrix: [[1, 0, 0, 4], [0, 1, 0, -3], [0, 0, 1, 2], [0, 0, 0, 1]],
    translation_mm: [4, -3, 2],
    rotation_deg: 0,
    deformable: { method: 'demons', device: 'cpu', seconds: 3, rms_before: 120, rms_after: 140, max_mm: 7, jacobian_min: -0.1, jacobian_negative_fraction: 0.002, grid_mm: 2.5 },
  };
  it('flags a worse HU difference and folding', () => {
    const rows = metricRows(r);
    expect(rows.length).toBe(7);
    expect(rows.filter((x) => x.warn).length).toBe(3);
  });
  it('leaves out the HU difference across modalities (MR intensities are not HU)', () => {
    const rows = metricRows(r, true);
    expect(rows.length).toBe(6);
    expect(rows.some((x) => x.label.includes('HU'))).toBe(false);
  });
  it('TRE table: one row per pair plus mean and max, only columns with data, over-threshold names', () => {
    const view = treTable(
      {
        pairs: [
          { label: 'L1', current: 5, rigid: 3, deformable: 1 },
          { label: 'L2', current: 6, rigid: 4, deformable: 2.5 },
        ],
        summary: { current: { n: 2, mean: 5.5, sd: 0.5, max: 6, p95: 6 }, rigid: { n: 2, mean: 3.5, sd: 0.5, max: 4, p95: 4 }, deformable: { n: 2, mean: 1.75, sd: 0.75, max: 2.5, p95: 2.5 } },
      },
      2,
    );
    expect(view.columns).toEqual(['current', 'rigid', 'deformable']);
    expect(view.rows.length).toBe(4);
    expect(view.rows[0]!.cells).toEqual(['5.00', '3.00', '1.00']);
    expect(view.over).toEqual(['L2']);
    expect(treTable(undefined, 2).rows).toEqual([]);
  });
  it('row-major matrix → column-major wire', () => {
    expect(rowsToColumnMajor([[1, 0, 0, 4], [0, 1, 0, -3], [0, 0, 1, 2], [0, 0, 0, 1]])).toEqual([1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 4, -3, 2, 1]);
  });
});

describe('displacement field', () => {
  it('decodes base64 float32 and rejects a wrong length', () => {
    const f = new Float32Array([1.5, -2, 3, 0, 0, 0]);
    const b64 = btoa(String.fromCharCode(...new Uint8Array(f.buffer)));
    const w = { grid: { size: [2, 1, 1], spacing: [1, 1, 1], origin: [0, 0, 0], direction: [1, 0, 0, 0, 1, 0, 0, 0, 1] }, frame_of_reference_uid: 'x', data: b64, max_mm: 3 };
    expect(Array.from(decodeField(w)!)).toEqual([1.5, -2, 3, 0, 0, 0]);
    expect(decodeField({ ...w, grid: { ...w.grid, size: [3, 1, 1] } })).toBeNull();
  });

  it('samples trilinearly and returns null outside or on NaN', () => {
    const f = field([0, 0, 0], 3, 10);
    f.data[(1 * 9 + 1 * 3 + 2) * 3] = 4; // (i 2, j 1, k 1) 的 x 分量
    expect(sampleField(f, [5, 0, 0])![0]).toBeCloseTo(2);
    expect(sampleField(f, [11, 0, 0])).toBeNull();
    f.data[0] = Number.NaN;
    expect(sampleField(f, [-10, -10, -10])).toBeNull();
  });

  it('zero field gives a regular grid; a uniform field shifts every line', () => {
    const zero = warpedGridLines(field([0, 0, 0]), IDENT16, axial, { spacingMm: 10, stepMm: 5 });
    // 場的外框 ±25 mm：每個方向在 −20、−10、0、10、20 各一條
    expect(zero.length).toBe(10);
    const xs = new Set(zero.flatMap((l) => l.map((p) => Math.round(p[0] * 1000) / 1000)));
    expect(xs.has(0)).toBe(true);
    const shifted = warpedGridLines(field([3, 0, 0]), IDENT16, axial, { spacingMm: 10, stepMm: 5 });
    expect(shifted.length).toBe(zero.length);
    expect(shifted[0]![0]![0]).toBeCloseTo(zero[0]![0]![0] + 3);
    // 切面不經過場 → 沒有線
    expect(warpedGridLines(field([0, 0, 0]), IDENT16, { ...axial, planeOrigin: [0, 0, 100] })).toEqual([]);
  });

  it('uses the fixed series alignment when fixed is not the primary', () => {
    const toPrimary = [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 100, 0, 0, 1]; // fixed → primary：x ＋ 100
    const lines = warpedGridLines(field([0, 0, 0]), toPrimary, axial, { spacingMm: 10, stepMm: 5 });
    const xs = lines.flatMap((l) => l.map((p) => p[0]));
    expect(Math.min(...xs)).toBeGreaterThanOrEqual(75 - 1e-6);
  });
});

describe('dose calculation and display', () => {
  const entry = (fixed: string, moving: string, kind: 'rigid' | 'deformable' = 'deformable'): RegistrationEntry => ({
    registration_id: `${fixed}>${moving}`,
    kind,
    source: 'auto',
    method: 'demons',
    label: '',
    fixed_series_id: null,
    moving_series_id: null,
    fixed_frame_of_reference_uid: fixed,
    moving_frame_of_reference_uid: moving,
    fixed_label: 'CT',
    moving_label: 'CBCT',
    created_at: null,
    created_by: null,
    metrics: {},
  });
  it('lists deformable registrations between the plan CT and the daily image, either way round', () => {
    const got = connectingRegistrations([entry('P', 'D'), entry('D', 'P'), entry('P', 'X'), entry('P', 'D', 'rigid')], 'P', 'D');
    expect(got.map((e) => e.registration_id)).toEqual(['P>D', 'D>P']);
    expect(entryTitle(entry('P', 'D'))).toContain('CBCT → CT');
  });
  it('Jacobian maps are flagged from the layer params', () => {
    expect(displacementDisplayOf({ params: { field: 'jacobian', max_mm: 2 } }).jacobian).toBe(true);
    expect(displacementDisplayOf({ params: { max_mm: 10 } }).jacobian).toBe(false);
  });
});
