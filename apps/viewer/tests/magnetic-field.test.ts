/**
 * MR-Linac（研究用）的磁場選項：送出的 body 只在 GPU 引擎、光子計畫時帶；自訂強度超出範圍不送；軸名與工作清單說明。
 */

import { describe, expect, it } from 'vitest';

import { axisName, choiceKey, fromKey, magneticFieldBody, magneticSummaryNotes } from '../src/react/modules/plan/magneticModel';

describe('magnetic field option', () => {
  it('sends the field only for the GPU engine and photon plans', () => {
    expect(magneticFieldBody({ preset: 'unity' }, 'gpu', true)).toEqual({ magnetic_field: { preset: 'unity' } });
    expect(magneticFieldBody({ preset: 'unity' }, 'cccs', true)).toEqual({});
    expect(magneticFieldBody({ preset: 'unity' }, 'gpu', false)).toEqual({});
    expect(magneticFieldBody(null, 'gpu', true)).toEqual({});
    expect(magneticFieldBody({ strength_t: 0.35, direction_iec: '+Y' }, 'gpu', true)).toEqual({ magnetic_field: { strength_t: 0.35, direction_iec: '+Y' } });
    expect(magneticFieldBody({ strength_t: 0, direction_iec: '+Y' }, 'gpu', true)).toEqual({});
    expect(magneticFieldBody({ strength_t: 4, direction_iec: '+Y' }, 'gpu', true)).toEqual({});
  });

  it('round-trips the select value', () => {
    const custom = { strength_t: 1, direction_iec: '-X' };
    for (const c of [null, { preset: 'mridian' }, custom]) expect(fromKey(choiceKey(c), custom)).toEqual(c);
  });

  it('names IEC axes and describes the field of a job', () => {
    expect(axisName([0, -1, 0])).toBe('−Y');
    expect(axisName([0.6, 0.8, 0])).toBe('(0.60, 0.80, 0.00)');
    expect(magneticSummaryNotes({})).toEqual([]);
    const notes = magneticSummaryNotes({ magnetic_field: { strength_t: 0.35, direction_iec: [0, -1, 0], name: 'ViewRay MRIdian 0.35 T', assumed_sign: true } });
    expect(notes).toHaveLength(2);
    expect(notes[0]).toContain('0.35 T');
    expect(notes[0]).toContain('−Y');
  });
});
