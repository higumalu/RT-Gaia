/** 逆向計畫在影像上擺射束：幾何跟後端 `beam_geometry.py` 一致、拖曳的機架角、抓哪個射束、名稱、預設射束、BEV 請求。 */

import { describe, expect, it } from 'vitest';

import type { Vec3 } from '../src/core';
import {
  arcAngles,
  beamName,
  dirFromPrimary,
  dirToPrimary,
  gantryFromDirLps,
  gantryToward,
  inRotationPlane,
  snapGantry,
  sourceDirLps,
  sourcePrimary,
  type BeamSetup,
} from '../src/react/modules/planning/beamGeometry';
import { grabbedBeam, withGantry } from '../src/react/modules/planning/beamTool';
import { beamLabel, effectiveBeams } from '../src/react/modules/planning/BeamPlacement';
import { bevCenterLps, bevStructureIds, planningDrrPath } from '../src/react/modules/planning/PlanningBev';
import { DEFAULT_SCENARIO, EMPTY_SET, equispacedBeams } from '../src/react/modules/planning/model';

const IDENTITY = [
  [1, 0, 0, 0],
  [0, 1, 0, 0],
  [0, 0, 1, 0],
  [0, 0, 0, 1],
];

const setup = (over: Partial<BeamSetup> = {}): BeamSetup => ({
  ct_series_id: 'ct',
  isocenter_lps: [10, 20, 30],
  isocenter_primary_mm: [10, 20, 30],
  target_center_lps: [11, 21, 31],
  target_center_primary_mm: [11, 21, 31],
  patient_position: 'HFS',
  supported_position: true,
  sad_mm: 1000,
  lps_to_primary: IDENTITY,
  default_beams: equispacedBeams(7),
  default_arcs: [],
  ...over,
});

/** 後端 `source_lps(iso=0, SAD=1)` 算出來的（擺位、機架、床 → 射源方向）。 */
const BACKEND: readonly [string, number, number, Vec3][] = [
  ['HFS', 0, 0, [0, -1, 0]],
  ['HFS', 90, 0, [1, 0, 0]],
  ['HFS', 45, 0, [0.7071, -0.7071, 0]],
  ['HFS', 90, 90, [0, 0, -1]],
  ['HFS', 30, 270, [0, -0.866, 0.5]],
  ['FFS', 90, 0, [-1, 0, 0]],
  ['FFS', 30, 270, [0, -0.866, -0.5]],
  ['HFP', 45, 0, [-0.7071, 0.7071, 0]],
  ['HFP', 30, 270, [0, 0.866, 0.5]],
  ['FFP', 90, 90, [0, 0, 1]],
  ['FFP', 30, 270, [0, 0.866, -0.5]],
];

describe('射束幾何', () => {
  it.each(BACKEND)('%s 機架 %d° 床 %d°：射源方向跟後端一樣', (pos, g, c, want) => {
    const d = sourceDirLps(g, c, pos);
    d.forEach((v, i) => expect(v).toBeCloseTo(want[i]!, 3));
  });

  it('方向 → 機架角是反函數（四種擺位、幾個床角）', () => {
    for (const pos of ['HFS', 'FFS', 'HFP', 'FFP']) {
      for (const couch of [0, 15, 90, 270]) {
        for (const g of [0, 33, 90, 181.5, 270, 359]) {
          expect(gantryFromDirLps(sourceDirLps(g, couch, pos), couch, pos)).toBeCloseTo(g, 6);
        }
      }
    }
  });

  it('按下的點 → 機架角：HFS 床 0，往病人左邊（+x）是 90°、往前（−y）是 0°；沿頭腳方向的分量不管', () => {
    const s = setup();
    const o: Vec3 = [10, 20, 30];
    expect(gantryToward(s, o, [110, 20, 30], 0)).toBe(90);
    expect(gantryToward(s, o, [10, -80, 77], 0)).toBe(0);
    expect(gantryToward(s, o, [-90, 120, 30], 0)).toBe(225);
  });

  it('CT 不是 primary（轉 90°）：方向換過去再換回來不變，拖曳的角度照 CT 的病人座標算', () => {
    const rz90 = [
      [0, -1, 0, 5],
      [1, 0, 0, 0],
      [0, 0, 1, 0],
      [0, 0, 0, 1],
    ];
    const s = setup({ lps_to_primary: rz90 });
    const d = dirToPrimary(s, [0.3, -0.4, 0.5]);
    dirFromPrimary(s, d).forEach((v, i) => expect(v).toBeCloseTo([0.3, -0.4, 0.5][i]!, 9));
    const o: Vec3 = [0, 0, 0];
    const src = sourcePrimary(s, o, { gantry_deg: 60, couch_deg: 0 }, 100);
    expect(gantryToward(s, o, src, 0)).toBeCloseTo(60, 6);
  });

  it('拖曳只在法線跟旋轉軸平行的切面：床 0 的軸向可以，冠狀不行；床 90 的軸向也不行', () => {
    const s = setup();
    expect(inRotationPlane(s, 0, [0, 0, 1])).toBe(true);
    expect(inRotationPlane(s, 0, [0, 0, -1])).toBe(true);
    expect(inRotationPlane(s, 0, [0, 1, 0])).toBe(false);
    expect(inRotationPlane(s, 90, [0, 0, 1])).toBe(false);
  });

  it('對齊：Shift 5°、平常 1°；收在 [0, 360)', () => {
    expect(snapGantry(47.6, 5)).toBe(50);
    expect(snapGantry(47.6, 1)).toBe(48);
    expect(snapGantry(359.7, 1)).toBe(0);
    expect(snapGantry(-3, 1)).toBe(357);
  });

  it('弧走過的角度：順時針 181 → 179 繞一整圈；逆時針反過來', () => {
    const cw = arcAngles({ start_deg: 181, stop_deg: 179, direction: 'cw' }, 5);
    expect(cw[0]).toBe(181);
    expect(cw[cw.length - 1]).toBe(179);
    expect(cw.length).toBe(73);
    expect(cw[1]).toBeCloseTo(185.97, 1);
    const ccw = arcAngles({ start_deg: 179, stop_deg: 181, direction: 'ccw' }, 5);
    expect(ccw[1]).toBeCloseTo(174.03, 1);
    expect(arcAngles({ start_deg: 0, stop_deg: 179, direction: 'cw' }, 5).every((g) => g >= 0 && g <= 179)).toBe(true);
  });
});

describe('拖曳工具', () => {
  // 軸向格：畫面 x ＝ LPS x、畫面 y ＝ LPS y（前方在上）
  const toCanvas = (w: Vec3): { x: number; y: number } => ({ x: w[0], y: w[1] });
  const s = { setup: setup(), origin: [0, 0, 0] as Vec3, beams: [{ name: 'G000', gantry_deg: 0, collimator_deg: 0, couch_deg: 0 }, { name: 'G090', gantry_deg: 90, collimator_deg: 0, couch_deg: 0 }] };

  it('按在射束的中心軸附近（10° 內）抓到那個射束；空白處 → -1', () => {
    expect(grabbedBeam(s, { x: 5, y: -100 }, toCanvas, [0, 0, 1])).toBe(0);
    expect(grabbedBeam(s, { x: 100, y: 3 }, toCanvas, [0, 0, 1])).toBe(1);
    expect(grabbedBeam(s, { x: -100, y: -100 }, toCanvas, [0, 0, 1])).toBe(-1);
    expect(grabbedBeam(s, { x: 5, y: -100 }, toCanvas, [0, 1, 0]), '冠狀格不抓').toBe(-1);
  });

  it('改角度：自動取的名稱跟著改、重複的加序號；自己取的名稱不動', () => {
    const beams = [...s.beams, { name: 'LAO', gantry_deg: 30, collimator_deg: 0, couch_deg: 0 }];
    expect(withGantry(beams, 0, 45).map((b) => b.name)).toEqual(['G045', 'G090', 'LAO']);
    expect(withGantry(beams, 0, 90).map((b) => b.name)).toEqual(['G090-2', 'G090', 'LAO']);
    expect(withGantry(beams, 2, 300)[2]).toEqual({ name: 'LAO', gantry_deg: 300, collimator_deg: 0, couch_deg: 0 });
    expect(beamName(90, ['G090', 'G090-2'])).toBe('G090-3');
  });
});

describe('射束表與 BEV', () => {
  it('沒自訂 → 顯示後端說的預設（臨床計畫的或等角度 7 個）；有自訂 → 自訂的', () => {
    const fromPlan = setup({ default_beams: [{ name: 'AP', gantry_deg: 0, collimator_deg: 0, couch_deg: 0 }] });
    expect(effectiveBeams({ ...DEFAULT_SCENARIO, plan_sop_uid: '1.2' }, fromPlan).map((b) => b.name)).toEqual(['AP']);
    expect(effectiveBeams(DEFAULT_SCENARIO, null)).toHaveLength(7);
    const mine = { ...DEFAULT_SCENARIO, beams: equispacedBeams(5) };
    expect(effectiveBeams(mine, fromPlan)).toHaveLength(5);
  });

  it('影像上的標籤：自動取的名稱就是角度；自己取的名稱加角度', () => {
    expect(beamLabel({ name: 'G045', gantry_deg: 45 })).toBe('G045');
    expect(beamLabel({ name: 'G045-2', gantry_deg: 45 })).toBe('G045-2');
    expect(beamLabel({ name: 'LAO', gantry_deg: 30.04 })).toBe('LAO 30°');
  });

  it('BEV 請求：等中心（電子是 target 中心）、角度、CT、條件用到的結構（處方的在前、不重複）', () => {
    const draft = {
      ...EMPTY_SET,
      prescription: [{ structure_id: 'ptv', name: 'PTV', dose_gy: 60 }],
      goals: [
        { structure_id: 'cord', structure: 'Cord' },
        { structure_id: 'ptv', structure: 'PTV' },
        { structure_id: null, structure: 'Lens' },
      ],
    } as never;
    expect(bevStructureIds(draft)).toEqual(['ptv', 'cord']);
    expect(bevCenterLps(setup())).toEqual([10, 20, 30]);
    expect(bevCenterLps(setup({ isocenter_lps: null }))).toEqual([11, 21, 31]);
    const path = planningDrrPath('st 1', setup(), [10, 20, 30], { name: 'G045', gantry_deg: 45, collimator_deg: 10, couch_deg: 0 }, ['ptv', 'cord']);
    expect(path.startsWith('/studies/st%201/planning/drr?')).toBe(true);
    const q = new URLSearchParams(path.split('?')[1]);
    expect(q.get('iso')).toBe('10.0,20.0,30.0');
    expect(q.get('gantry')).toBe('45');
    expect(q.get('collimator')).toBe('10');
    expect(q.get('ct')).toBe('ct');
    expect(q.get('structure_ids')).toBe('ptv,cord');
  });
});
