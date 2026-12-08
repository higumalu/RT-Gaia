/** 近接治療計畫（計畫面板）—— 射源強度的衰變與文字、停留點的影像標記、送算的選項、工作摘要。 */

import { describe, expect, it } from 'vitest';

import {
  brachySubmitBody,
  brachySummaryNotes,
  channelPaths,
  decayedStrength,
  defaultBrachyChoice,
  dwellMarkers,
  formatSeconds,
  isBrachyPlan,
  relativeTimes,
  sourceText,
  type BrachyInfo,
  type BrachyJobSummary,
} from '../src/react/modules/plan/brachyModel';
import { engineLabel } from '../src/react/modules/plan/dosecalcModel';

const src = { number: 1, isotope: 'Ir-192', model: 'RTG-DEMO-HDR', manufacturer: 'RT-Gaia (demo)', air_kerma_rate_u: 40700, reference_datetime: '2026-10-01T12:00:00', half_life_days: 73.83 };

const info: BrachyInfo = {
  supported: true,
  problems: [],
  treatment_type: 'HDR',
  technique: 'INTRACAVITARY',
  fractions: 2,
  plan_datetime: '2026-10-15T09:00:00',
  total_time_s: 30,
  sources: [src],
  channels: [
    {
      number: 1,
      setup_number: 1,
      source_number: 1,
      applicator: 'tandem',
      applicator_type: 'RIGID',
      step_mm: 5,
      time_s: 20,
      pulses: null,
      dwells: [
        { position_mm: [0, 0, 10], position_primary_mm: [0, 0, 10], time_s: 5 },
        { position_mm: [0, 0, 5], position_primary_mm: [0, 0, 5], time_s: 15 },
      ],
      path_mm: [
        [0, 0, 10],
        [0, 0, 5],
      ],
      path_primary_mm: [
        [0, 0, 10],
        [0, 0, 5],
      ],
    },
    {
      number: 2,
      setup_number: 1,
      source_number: 1,
      applicator: 'ovoid',
      applicator_type: 'RIGID',
      step_mm: 5,
      time_s: 10,
      pulses: null,
      dwells: [{ position_mm: [20, 0, 0], position_primary_mm: null, time_s: 10 }],
      path_mm: [[20, 0, 0]],
      path_primary_mm: [null],
    },
  ],
};

describe('近接治療計畫', () => {
  it('認得近接治療計畫', () => {
    expect(isBrachyPlan({ technique: 'brachy' })).toBe(true);
    expect(isBrachyPlan({ technique: 'external_beam' })).toBe(false);
    expect(isBrachyPlan(null)).toBe(false);
    expect(engineLabel('brachy')).toContain('TG-43');
  });

  it('射源強度從參考日期衰變（半衰期 → 一半）；沒有日期不變', () => {
    expect(decayedStrength(src, '2026-12-14T07:55:12')).toBeCloseTo(20350, -1);
    expect(decayedStrength(src, null)).toBe(40700);
    expect(decayedStrength({ ...src, half_life_days: null }, '2026-10-01T12:00:00')).toBe(40700);
    const text = sourceText(src, info.plan_datetime);
    expect(text).toContain('40,700');
    expect(text).toContain('35,7');
  });

  it('時間的格式', () => {
    expect(formatSeconds(12.34)).toBe('12.3 s');
    expect(formatSeconds(185)).toBe('3 min 05 s');
    expect(formatSeconds(Number.NaN)).toBe('–');
  });

  it('影像上的標記：只畫有 primary 座標的停留點，大小照相對時間；路徑至少兩點', () => {
    expect(relativeTimes(info)).toEqual([[5 / 15, 1], [10 / 15]]);
    const m = dwellMarkers(info);
    expect(m).toHaveLength(2);
    expect(m[1]!.radiusPx).toBe(6);
    expect(m[0]!.radiusPx).toBeCloseTo(2 + 4 / 3);
    expect(channelPaths(info)).toEqual([{ channel: 1, points: [[0, 0, 10], [0, 0, 5]] }]);
  });

  it('送算：TG-43 帶 2D／1D；Monte Carlo 帶光子數與劑量的量；有治療日期才帶', () => {
    const c = defaultBrachyChoice();
    expect(brachySubmitBody('P', 'tps', c, true)).toEqual({ plan_sop_uid: 'P', engine: 'brachy', grid: 'tps', brachy_model: 'tg43', density_overrides: true, tg43_mode: '2d' });
    const mc = brachySubmitBody('P', 'ct', { ...c, model: 'mc', treatment: '2026-10-22T09:30', doseQuantity: 'to water' }, false);
    expect(mc).toEqual({ plan_sop_uid: 'P', engine: 'brachy', grid: 'ct', brachy_model: 'mc', density_overrides: false, histories: c.histories, dose_quantity: 'to water', treatment_datetime: '2026-10-22T09:30' });
  });

  it('工作摘要：模型、射源資料（示範）、衰變的日期、停留點與分次', () => {
    const b: BrachyJobSummary = {
      treatment_type: 'HDR',
      technique: 'INTRACAVITARY',
      model: 'tg43',
      tg43_mode: '2d',
      treatment_datetime: null,
      plan_datetime: '2026-10-15T09:00:00',
      dwell_positions: 17,
      total_time_s: 176,
      dose_quantity: 'to water',
      sources: [{ name: 'RT-Gaia generic HDR Ir-192 (demo)', demo: true, fallback: false, origin: 'builtin', dose_rate_constant: 1.1088 }],
      warnings: [],
      conventions: [],
    };
    const notes = brachySummaryNotes({ brachy: b, fractions: 2 });
    expect(notes[0]).toContain('TG-43 2D');
    expect(notes[1]).toContain('1.1088');
    expect(notes[2]).toContain('2026-10-15 09:00');
    expect(notes[3]).toContain('17');
    expect(brachySummaryNotes({ brachy: null, fractions: 1 })).toEqual([]);
    expect(brachySummaryNotes({ brachy: { ...b, model: 'mc', dose_quantity: 'to medium', plan_datetime: null }, fractions: 1 })[2]).not.toContain('2026');
  });
});
