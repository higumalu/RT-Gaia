/**
 * 「給概述 → 列 ROI → 找切片 → 圈 → 檢查 → 交代」的流程（`react/agent/runner.ts`），模型與檢視器都是假的。
 * 重點是 2026-11-23 實測學到的：模型說「畫好了」要用數字檢查、重複的點不執行、思考失控要停、目標停給醫師確認。
 */

import { describe, expect, it } from 'vitest';

import { checkLine } from '../src/react/agent/AgentReview';
import { BudgetExceeded, ContourRunner, RunStopped, type AgentIO, type ChatReply, type RoiPlan, type RunView } from '../src/react/agent/runner';
import { parseJson, parsePrescription, parseRecipe, prescriptionText, recipeFor, recipeOp, recipeText, roiKey, sanitizeName, sizeFromSummary, sphereCc, templateFor, text, withModel, withStandard, type StandardRoi } from '../src/react/agent/runnerModel';
import type { AimResult, CheckRow, InspectResult } from '../src/react/agent/viewerCommands';

const SUMMARY = '男性，左下葉鱗癌約 5 cm，靠近肺門。請圈出目標與危及器官。';

interface Fake {
  io: AgentIO;
  calls: { id: string; args: Record<string, unknown> }[];
  prompts: string[];
  logs: { kind: string; payload: Record<string, unknown> }[];
  views: RunView[];
}

/** `answers`：依提示內容挑回答（plan／locate／step 的佇列）；`checks`：每次檢查的結果佇列（依結構名稱）。 */
function fake(opts: {
  plan: unknown;
  steps: Record<string, string[]>;
  checks?: Record<string, Partial<CheckRow>[]>;
  approve?: (rois: RoiPlan[]) => RoiPlan[];
  budgetAfter?: number;
  stopAfter?: number;
  /** nnInteractive 怎麼點體積都不變（原地打轉）。 */
  stuck?: boolean;
  /** 瞄準的結果（依呼叫順序；沒給 ＝ 沒問題）。 */
  aims?: Partial<AimResult>[];
  /** 確認瞄準的回答（依順序；沒給 ＝ 確認）。 */
  confirms?: string[];
  /** 執行後看結果的警告（依順序；沒給 ＝ 沒警告）。 */
  looks?: Partial<InspectResult>[];
  /** 沒有警告還要退回時的回答（依順序；沒給 ＝ 確定要退）。 */
  undos?: string[];
  /** 推得的結構的配方（依名稱；陣列 ＝ 依序回答；沒給 ＝ 說做不出來）。 */
  derives?: Record<string, string | string[]>;
  /** 自動圈選模型：涵蓋哪些 ROI 名稱；`fail` ＝ 模型失敗的訊息。 */
  model?: { covers: string[]; fail?: string };
}): Fake {
  const calls: Fake['calls'] = [];
  const prompts: string[] = [];
  const logs: Fake['logs'] = [];
  const views: RunView[] = [];
  const volumes = new Map<string, number>();
  const names = new Map<string, string>();
  let n = 0;
  let chats = 0;
  let gates = 0;
  const reply = (text: string, extra: Partial<ChatReply> = {}): ChatReply => ({ text, reasoning: 'r', ms: 10, runaway: false, ...extra });
  const io: AgentIO = {
    async chat(messages) {
      chats += 1;
      if (opts.budgetAfter !== undefined && chats > opts.budgetAfter) throw new BudgetExceeded('budget');
      const content = messages[1]!.content;
      const prompt = typeof content === 'string' ? content : content.map((c) => (c.type === 'text' ? c.text : '')).join('');
      prompts.push(prompt);
      if (prompt.includes('List the regions')) return reply(JSON.stringify(opts.plan));
      if (prompt.includes('hand-over')) return reply('{"reliable":["Heart"],"check":[],"todo":["PTV"]}');
      if (prompt.includes('overview of axial')) return reply('{"slice": 60, "from": 50, "to": 70}');
      if (prompt.includes('You are about to place')) return reply(opts.confirms?.shift() ?? '{"axial":"a","coronal":"c","sagittal":"s","confirm":true}');
      const build = /^Build (\S+) \(/m.exec(prompt)?.[1];
      if (build) {
        const d = opts.derives?.[build];
        return reply((Array.isArray(d) ? d.shift() : d) ?? '{"steps": [], "why": "no recipe"}');
      }
      if (prompt.includes('You asked to undo')) return reply(opts.undos?.shift() ?? '{"axial":"leaks into the liver","coronal":"c","sagittal":"s","undo":true}');
      const roi = /outlining (\S+)/.exec(prompt)?.[1] ?? '';
      const q = opts.steps[roi] ?? [];
      const next = q.shift() ?? '{"action":"done"}';
      if (next === 'RUNAWAY') return reply('', { runaway: true });
      return reply(next);
    },
    async exec<R>(id: string, args: Record<string, unknown>): Promise<R> {
      calls.push({ id, args });
      const sid = text(args['structure_id']);
      switch (id) {
        case 'viewer.state':
          return { viewports: [{ orientation: 'axial', count: 99 }], structures: [...volumes].map(([k, v]) => ({ id: k, volumeCc: v })) } as R;
        case 'viewer.overview':
          return { image: 'data:overview' } as R;
        case 'viewer.snapshot':
          return { image: `data:${String(args['orientation'])}` } as R;
        case 'structure.create': {
          n += 1;
          const id2 = `s${n}`;
          volumes.set(id2, 0);
          names.set(id2, String(args['name']));
          return { structure_id: id2 } as R;
        }
        case 'viewer.point':
          return { world: [Number(args['x']), Number(args['y']), 0] } as R;
        case 'nninteractive.point':
        case 'nninteractive.box':
        case 'nninteractive.lasso':
        case 'nninteractive.scribble':
          if (!opts.stuck) volumes.set(sid, (volumes.get(sid) ?? 0) + (args['positive'] === false ? -10 : 100));
          return { changed: true, ms: 5 } as R;
        case 'structure.aim':
          return { image: 'data:aim', hu: 40, hu_near: { mean: 40, sd: 5, radius_mm: 5 }, in_body: true, inside: [], slices: { axial: 60, coronal: 1, sagittal: 1 }, blocks: [], warnings: [], ...(opts.aims?.shift() ?? {}) } as R;
        case 'structure.inspect':
          return { image: 'data:look', empty: false, volume_cc: volumes.get(sid) ?? 0, slices: { axial: [55, 65], coronal: [1, 2], sagittal: [1, 2] }, pieces: 1, warnings: [], ...(opts.looks?.shift() ?? {}) } as R;
        case 'structure.undo': {
          const all = [...volumes.keys()];
          const last = all[all.length - 1]!;
          volumes.set(last, Math.max(0, (volumes.get(last) ?? 0) - 100));
          return { ok: true } as R;
        }
        case 'structure.auto_contour': {
          if (opts.model?.fail) throw new Error(opts.model.fail);
          const items = [];
          const missing = [];
          for (const s of args['structures'] as { structure_id: string; name: string }[]) {
            if (opts.model?.covers.includes(s.name)) {
              volumes.set(s.structure_id, 500);
              items.push({ structure_id: s.structure_id, model_roi: s.name, volume_cc: 500 });
            } else missing.push(s.name);
          }
          return { items, missing, job_id: 'job1', seconds: 40 } as R;
        }
        case 'structure.run_op': {
          // 布林聯集：體積相加；外擴：加 50
          const p = args['params'] as Record<string, unknown>;
          if (args['op'] === 'boolean' && p['mode'] === 'union') volumes.set(sid, (volumes.get(sid) ?? 0) + (p['other_structure_ids'] as string[]).reduce((a, id2) => a + (volumes.get(id2) ?? 0), 0));
          if (args['op'] === 'margin') volumes.set(sid, (volumes.get(sid) ?? 0) + 50);
          return { ok: true } as R;
        }
        case 'structure.checks': {
          const ids = args['structure_ids'] as string[];
          const name = names.get(ids[0]!)!.replace(/_AI$/, '');
          const q = opts.checks?.[name] ?? [];
          const c = q.shift() ?? {};
          return { items: [{ structure_id: ids[0], name, volume_cc: volumes.get(ids[0]!), range_cc: null, target: false, overlaps: [], flags: [], ok: true, ...c }] } as R;
        }
        default:
          return { ok: true } as R;
      }
    },
    hasCommand: () => true,
    async log(kind, payload) {
      logs.push({ kind, payload });
    },
    async gate() {
      gates += 1;
      if (opts.stopAfter !== undefined && gates > opts.stopAfter) throw new RunStopped('user');
    },
    approvePlan: async (rois) => (opts.approve ? opts.approve(rois) : rois),
    emit: (v) => views.push(v),
  };
  return { io, calls, prompts, logs, views };
}

const PLAN = {
  rois: [
    { name: 'Heart', type: 'oar', method: 'draw', description: 'heart', why: 'OAR' },
    { name: 'GTV', type: 'target', method: 'draw', description: 'primary tumour', why: 'target', size_cm: 5 },
    { name: 'PTV', type: 'target', method: 'derived', description: 'planning target', why: 'margin' },
  ],
};

describe('ContourRunner', () => {
  it('畫好了要過數字檢查：不過就退回並把原因告訴它；目標停給醫師確認；推得的留到最後', async () => {
    const f = fake({
      plan: PLAN,
      steps: {
        Heart: ['{"action":"include","x":500,"y":420,"why":"heart"}', '{"action":"done"}'],
        GTV: [
          '{"action":"box","x":600,"y":400,"x2":700,"y2":500,"see":"mass at hilum"}',
          '{"action":"done"}',
          '{"action":"exclude","x":650,"y":450}',
          '{"action":"done"}',
        ],
      },
      checks: { GTV: [{ ok: false, flags: ['too_large'], volume_cc: 256, range_cc: [16, 196] }] },
      derives: { PTV: '{"steps":[{"op":"union","structures":["GTV"]},{"op":"expand","mm":5,"inferior":10}],"why":"GTV + 5 mm"}' },
    });
    const runner = new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 });
    const view = await runner.run();
    expect(view.outcome).toBe('review');
    // 推得的留到最後：畫完才從 GTV 做出 PTV；GTV 還沒確認 → PTV 也等確認、說明怎麼來的
    expect(view.rois.map((r) => [r.plan.name, r.status])).toEqual([
      ['Heart', 'done'],
      ['GTV', 'confirm'],
      ['PTV', 'confirm'],
    ]);
    expect(view.derived).toEqual([]);
    const gtvId = view.rois[1]!.structureId;
    const ptv = view.rois[2]!;
    expect(f.calls.filter((c) => c.id === 'structure.run_op').map((c) => c.args)).toEqual([
      { structure_id: ptv.structureId, op: 'boolean', params: { mode: 'union', other_structure_ids: [gtvId] } },
      { structure_id: ptv.structureId, op: 'margin', params: { mode: 'expand', margin_mm: 5, inferior_mm: 10 } },
    ]);
    expect(ptv.note).toContain('GTV, expand 5 mm (inferior 10)');
    expect(ptv.note).toContain('from GTV before it is confirmed');
    // 配方的提示：GTV 在等確認，但要它照樣拿來做（不然小模型會回「GTV 還沒確認」不做）
    const derivePrompt = f.prompts.find((p) => p.includes('Build PTV'))!;
    expect(derivePrompt).toMatch(/GTV: target, [\d.?]+ cc, waiting for the physician to confirm/);
    expect(derivePrompt).toContain('Build it even from a structure that is waiting for the physician to confirm');
    // 框：兩個角都換成病人座標再交給 nnInteractive
    const box = f.calls.find((c) => c.id === 'nninteractive.box')!;
    expect(box.args['corners']).toEqual([
      [600, 400, 0],
      [700, 500, 0],
    ]);
    // 退回的原因寫進下一個提示
    const afterRefusal = f.prompts.find((p) => p.includes('automatic check refused'));
    expect(afterRefusal).toContain('above the expected 16–196 cc');
    // 目標的檢查帶著概述換算的範圍（5 cm 球 65 cc → 0.25–3 倍）
    const gtvCheck = f.calls.filter((c) => c.id === 'structure.checks')[1]!;
    expect(Object.values(gtvCheck.args['expected'] as Record<string, number[]>)[0]).toEqual([16.4, 196.3]);
    // 目標的提示要它先說看到什麼、提醒主動脈
    expect(f.prompts.find((p) => p.includes('outlining GTV'))).toContain('aorta, not a tumour');
    expect(view.report?.todo).toEqual(['PTV']);
    expect(f.logs.map((l) => l.kind)).toEqual(expect.arrayContaining(['plan', 'overview', 'locate', 'step', 'report']));
    // 結構名稱加 _AI
    expect(f.calls.filter((c) => c.id === 'structure.create').map((c) => c.args['name'])).toEqual(['Heart_AI', 'GTV_AI', 'PTV_AI']);
  });

  it('重複的位置不執行；思考失控兩次就放棄這個 ROI、換下一個', async () => {
    const f = fake({
      plan: { rois: [PLAN.rois[0], { name: 'Aorta', type: 'oar', method: 'draw', description: 'aorta', why: '' }] },
      steps: {
        Heart: ['{"action":"include","x":500,"y":420}', '{"action":"include","x":505,"y":425}', '{"action":"done"}'],
        Aorta: ['RUNAWAY', 'RUNAWAY'],
      },
    });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    expect(f.calls.filter((c) => c.id === 'nninteractive.point')).toHaveLength(1);
    expect(f.prompts.some((p) => p.includes('NOT executed: same place'))).toBe(true);
    expect(view.rois.map((r) => [r.plan.name, r.status])).toEqual([
      ['Heart', 'done'],
      ['Aorta', 'failed'],
    ]);
  });

  it('推得：一次給了全部結構的配方也照做；用不了的配方告訴它原因、再問一次；失敗說的是用不了的原因', async () => {
    const plan = { rois: [...PLAN.rois, { name: 'CTV', type: 'target', method: 'derived', description: 'clinical target', why: 'margin' }] };
    const steps = { GTV: ['{"action":"box","x":600,"y":400,"x2":700,"y2":500}', '{"action":"done"}'] };
    const nested = '{"steps":[{"structure":"PTV","ops":[{"op":"union","structures":["GTV"]},{"op":"expand","mm":5}]},{"structure":"CTV","ops":[{"op":"union","structures":["GTV"]}]}],"why":"GTV waits on the physician"}';
    const f = fake({
      plan,
      steps,
      derives: {
        PTV: nested,
        // 第一次用了不在清單裡的名稱 → 再問一次就對了
        CTV: ['{"steps":[{"op":"union","structures":["GTVp"]}],"why":"GTV waits on the physician"}', '{"steps":[{"op":"union","structures":["GTV"]},{"op":"expand","mm":3}]}'],
      },
    });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    expect(view.rois.map((r) => [r.plan.name, r.status])).toEqual([
      ['Heart', 'done'],
      ['GTV', 'confirm'],
      ['PTV', 'confirm'],
      ['CTV', 'confirm'],
    ]);
    expect(f.prompts.filter((p) => p.includes('Build PTV'))).toHaveLength(1);
    const ctvPrompts = f.prompts.filter((p) => p.includes('Build CTV'));
    expect(ctvPrompts).toHaveLength(2);
    expect(ctvPrompts[1]).toContain('Your previous reply could not be used: step 1: GTVp is not among the drawn structures');
    expect(ctvPrompts[0]).toContain('Give the steps for CTV only');

    // 再問一次還是用不了 → 失敗，說的是用不了的原因（不是它配方裡的 why）
    const g = fake({ plan, steps, derives: { PTV: nested, CTV: ['{"steps":[{"op":"dilate"}],"why":"GTV waits on the physician"}', '{"steps":[{"op":"dilate"}],"why":"GTV waits on the physician"}'] } });
    const v2 = await new ContourRunner(g.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    const ctv = v2.rois.find((r) => r.plan.name === 'CTV')!;
    expect(ctv.status).toBe('failed');
    expect(ctv.note).toBe('not derived: step 1: unknown op dilate');
    expect(g.prompts.filter((p) => p.includes('Build CTV'))).toHaveLength(2);
  });

  it('副駕駛：人改過的清單才是要畫的（勾掉、加上）', async () => {
    const f = fake({
      plan: PLAN,
      steps: { Body: ['{"action":"include","x":500,"y":500}', '{"action":"done"}'] },
      approve: (rois) => [...rois.filter((r) => r.name !== 'Heart' && r.name !== 'GTV'), { name: 'Body', type: 'oar', method: 'draw', description: '', why: 'added' }],
    });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    // PTV 要從 GTV 來，但 GTV 被勾掉了 → 做不出來，說原因、不建結構
    expect(view.rois.map((r) => [r.plan.name, r.status])).toEqual([
      ['Body', 'done'],
      ['PTV', 'failed'],
    ]);
    expect(view.rois[1]!.note).toBe('not derived: no recipe');
    expect(f.calls.filter((c) => c.id === 'structure.create')).toHaveLength(1);
  });

  it('超過預算：停下來、用已知的結果寫交代；使用者停止：outcome stopped', async () => {
    const f = fake({ plan: PLAN, steps: { Heart: ['{"action":"include","x":500,"y":420}'] }, budgetAfter: 3 });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    expect(view.outcome).toBe('stopped');
    expect(view.report?.todo).toContain('PTV');
    const g = fake({ plan: PLAN, steps: {}, stopAfter: 1 });
    const v2 = await new ContourRunner(g.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    expect(v2.outcome).toBe('stopped');
    expect(v2.error).toBe('user');
  });

  it('「Agent 再試」：給了 preset 就不問計畫', async () => {
    const f = fake({ plan: PLAN, steps: { Aorta: ['{"action":"include","x":400,"y":500}', '{"action":"done"}'] } });
    const view = await new ContourRunner(f.io, {
      summary: SUMMARY,
      stepsPerRoi: 6,
      maxRois: 10,
      preset: [{ name: 'Aorta', type: 'oar', method: 'draw', description: 'aorta', why: '' }],
    }).run();
    expect(f.prompts.some((p) => p.includes('List the regions'))).toBe(false);
    expect(view.rois.map((r) => [r.plan.name, r.status])).toEqual([['Aorta', 'done']]);
  });
});

describe('ContourRunner：先瞄準再執行、看結果、退回', () => {
  const HEART = { rois: [PLAN.rois[0]] };

  it('伺服器擋下的落點不執行；它自己不確認的也不執行；理由寫進下一步', async () => {
    const f = fake({
      plan: HEART,
      steps: { Heart: ['{"action":"include","x":100,"y":100}', '{"action":"include","x":500,"y":420}', '{"action":"include","x":520,"y":460}', '{"action":"done"}'] },
      aims: [{ blocks: [{ code: 'OUTSIDE_BODY', message: "the point is outside the patient's body" }] }],
      confirms: ['{"axial":"lung","coronal":"lung","sagittal":"lung","confirm":false,"why":"that is lung"}'],
    });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    // 第一下被擋、第二下自己不確認、第三下才執行
    expect(f.calls.filter((c) => c.id === 'structure.aim')).toHaveLength(3);
    expect(f.calls.filter((c) => c.id === 'nninteractive.point')).toHaveLength(1);
    expect(f.prompts.some((p) => p.includes("NOT executed: refused, the point is outside the patient's body"))).toBe(true);
    expect(f.prompts.some((p) => p.includes('NOT executed: you did not confirm the aim (that is lung)'))).toBe(true);
    // 確認的問題帶著落點量到的數字
    expect(f.prompts.find((p) => p.includes('You are about to place'))).toContain('HU 40 at the cross');
    // 瞄準記成一步（有三面圖）；執行的那一步記著它說三個面看到什麼
    expect(f.logs.filter((l) => l.kind === 'aim').map((l) => l.payload['confirm'] ?? l.payload['blocks'])).toEqual([['OUTSIDE_BODY'], false, true]);
    expect(f.logs.find((l) => l.kind === 'step' && l.payload['see'])?.payload['see']).toEqual({ axial: 'a', coronal: 'c', sagittal: 's' });
    expect(view.rois[0]!.status).toBe('done');
  });

  it('執行後看三面圖：漏出去的警告寫進下一步、說「畫好了」也退回；退回到第 N 步', async () => {
    const f = fake({
      plan: HEART,
      steps: {
        Heart: [
          '{"action":"include","x":500,"y":420}',
          '{"action":"include","x":560,"y":300}',
          '{"action":"done"}',
          '{"action":"undo","to":1}',
          '{"action":"done"}',
        ],
      },
      looks: [{}, { warnings: [{ code: 'TOO_LONG', message: 'it is 250 mm head to foot, more than 180 mm for Heart' }] }],
    });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 8, maxRois: 10 }).run();
    // 找切片時說的範圍跟著看結果走
    expect(f.calls.find((c) => c.id === 'structure.inspect')!.args['expect']).toEqual([50, 70]);
    const warned = f.prompts.find((p) => p.includes('After step 2'))!;
    expect(warned).toContain('WARNINGS: it is 250 mm head to foot');
    expect(warned).toContain('Image 2: the axial, coronal');
    expect(f.prompts.some((p) => p.includes('The automatic check refused "done"') && p.includes('more than 180 mm'))).toBe(true);
    // 退回到第 1 步之後 ＝ 退掉第 2 步（一次檢視器的復原）；之後「畫好了」通過
    expect(f.calls.filter((c) => c.id === 'structure.undo')).toHaveLength(1);
    expect(f.prompts.some((p) => p.includes('undid step 2') && p.includes('[UNDONE]'))).toBe(true);
    expect(view.rois[0]!.status).toBe('done');
  });
});

describe('ContourRunner：模型畫 OAR、Agent 畫目標', () => {
  const PLAN3 = {
    rois: [
      { name: 'Heart', type: 'oar', method: 'draw', description: 'heart', why: '' },
      { name: 'Lung_L', type: 'oar', method: 'draw', description: 'left lung', why: '' },
      { name: 'GTV', type: 'target', method: 'draw', description: 'tumour', why: '', size_cm: 3 },
    ],
  };

  it('模型涵蓋的 OAR 一次交給模型（不用 nnInteractive）；目標照樣自己畫；模型的結果有警告 → 要看', async () => {
    const f = fake({
      plan: PLAN3,
      steps: { GTV: ['{"action":"box","x":440,"y":420,"x2":560,"y2":540,"see":"mass"}', '{"action":"done"}'] },
      model: { covers: ['Heart', 'Lung_L'] },
      looks: [{}, { warnings: [{ code: 'TOO_LONG', message: 'it is 400 mm head to foot' }] }],
    });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10, modelRois: ['Heart', 'Lung_L', 'Liver'] }).run();
    const calls = f.calls.filter((c) => c.id === 'structure.auto_contour');
    expect(calls).toHaveLength(1);
    expect((calls[0]!.args['structures'] as { name: string }[]).map((s) => s.name)).toEqual(['Heart', 'Lung_L']);
    expect(view.rois.map((r) => [r.plan.name, r.plan.method, r.status])).toEqual([
      ['Heart', 'model', 'done'],
      ['Lung_L', 'model', 'check'],
      ['GTV', 'draw', 'confirm'],
    ]);
    expect(view.rois[1]!.note).toContain('400 mm');
    // nnInteractive 只用在目標；模型的 OAR 沒有找切片、沒有一步一步問
    expect(f.calls.filter((c) => String(c.id).startsWith('nninteractive.')).map((c) => c.id)).toEqual(['nninteractive.box']);
    expect(f.prompts.some((p) => p.includes('outline Heart') || p.includes('outlining Heart'))).toBe(false);
    expect(f.logs.filter((l) => l.payload['action'] === 'model').map((l) => l.payload['roi'])).toEqual(['Heart', 'Lung_L']);
  });

  it('模型沒涵蓋的、模型失敗的 → 改用 nnInteractive 畫（結構沿用，不重建）', async () => {
    const f = fake({
      plan: { rois: PLAN3.rois.slice(0, 2) },
      steps: { Lung_L: ['{"action":"include","x":700,"y":500}', '{"action":"done"}'] },
      model: { covers: ['Heart'] },
    });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10, modelRois: ['Heart', 'Lung_L'] }).run();
    expect(view.rois.map((r) => [r.plan.name, r.plan.method, r.status])).toEqual([
      ['Heart', 'model', 'done'],
      ['Lung_L', 'draw', 'done'],
    ]);
    expect(f.calls.filter((c) => c.id === 'structure.create').map((c) => c.args['name'])).toEqual(['Heart_AI', 'Lung_L_AI']);
    expect(f.calls.find((c) => c.id === 'nninteractive.point')?.args['structure_id']).toBe(view.rois[1]!.structureId);

    const g = fake({ plan: { rois: PLAN3.rois.slice(0, 1) }, steps: { Heart: ['{"action":"include","x":500,"y":420}', '{"action":"done"}'] }, model: { covers: [], fail: 'HTTP 503 model down' } });
    const v2 = await new ContourRunner(g.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10, modelRois: ['Heart'] }).run();
    expect([v2.rois[0]!.plan.method, v2.rois[0]!.status]).toEqual(['draw', 'done']);
    expect(g.calls.filter((c) => c.id === 'nninteractive.point')).toHaveLength(1);
    expect(g.logs.some((l) => String((l.payload['note'] as string | undefined) ?? '').includes('the model failed (HTTP 503 model down)'))).toBe(true);
  });

  it('withModel：只把模型涵蓋的 OAR 改成模型（別名也算）；目標、推得的不動', () => {
    const out = withModel(
      [
        { name: 'Left Lung', type: 'oar', method: 'draw', description: '', why: '' },
        { name: 'GTV', type: 'target', method: 'draw', description: '', why: '' },
        { name: 'Lungs', type: 'oar', method: 'derived', description: '', why: '' },
        { name: 'Brainstem', type: 'oar', method: 'draw', description: '', why: '' },
      ],
      ['Lung_L', 'Lungs', 'GTV'],
    );
    expect(out.map((p) => p.method)).toEqual(['model', 'draw', 'derived', 'draw']);
  });
});

describe('runnerModel', () => {
  it('parseRecipe：名稱換成 id、第一步要聯集、邊距 0–100 mm；recipeOp／recipeText', () => {
    const names = new Map([
      ['Lung_L_AI', 'a'],
      ['Lung_R', 'b'],
      ['GTV', 'g'],
    ]);
    const ok = parseRecipe({ steps: [{ op: 'union', structures: ['lung_l', 'Lung_R'] }, { op: 'subtract', structures: ['GTV'] }, { op: 'shrink', mm: 2, superior: 0 }] }, names);
    expect(ok).toEqual({
      steps: [
        { op: 'union', structures: ['lung_l', 'Lung_R'] },
        { op: 'subtract', structures: ['GTV'] },
        { op: 'shrink', mm: 2, directions: { superior: 0 } },
      ],
      ids: [['a', 'b'], ['g'], []],
    });
    if ('error' in ok) throw new Error(ok.error);
    expect(recipeText(ok.steps)).toBe('lung_l ∪ Lung_R, − GTV, shrink 2 mm (superior 0)');
    expect(recipeOp(ok.steps[2]!, [])).toEqual({ op: 'margin', params: { mode: 'shrink', margin_mm: 2, superior_mm: 0 } });
    expect(parseRecipe({ steps: [{ op: 'expand', mm: 5 }] }, names)).toEqual({ error: 'the first step must be a union of the structures to start from' });
    expect(parseRecipe({ steps: [{ op: 'union', structures: ['Heart'] }] }, names)).toEqual({ error: 'step 1: Heart is not among the drawn structures' });
    expect(parseRecipe({ steps: [{ op: 'union', structures: ['GTV'] }, { op: 'expand', mm: 150 }] }, names)).toEqual({ error: 'step 2: margins must be 0–100 mm' });
    expect(parseRecipe({ steps: [{ op: 'union', structures: ['GTV'] }, { op: 'expand', mm: 0 }] }, names)).toEqual({ error: 'step 2: margin of 0 mm' });
    expect(parseRecipe({ steps: [{ op: 'dilate' }] }, names)).toEqual({ error: 'step 1: unknown op dilate' });
    expect(parseRecipe({ steps: [] }, names)).toEqual({ error: 'no steps' });
  });

  it('recipeFor：一次寫了好幾個結構的配方 → 挑出這個結構的；其他格式原樣', () => {
    const nested = { steps: [{ structure: 'GTV', ops: [{ op: 'union', structures: ['GTVp'] }] }, { structure: 'PTV_AI', ops: [{ op: 'union', structures: ['GTV'] }, { op: 'expand', mm: 5 }] }], why: 'GTV waits' };
    expect(recipeFor(nested, 'GTV')).toEqual({ steps: [{ op: 'union', structures: ['GTVp'] }], why: 'GTV waits' });
    expect(recipeFor(nested, 'PTV')).toEqual({ steps: [{ op: 'union', structures: ['GTV'] }, { op: 'expand', mm: 5 }], why: 'GTV waits' });
    expect(recipeFor(nested, 'Lungs')).toBe(nested);
    const plain = { steps: [{ op: 'union', structures: ['GTVp'] }] };
    expect(recipeFor(plain, 'GTV')).toBe(plain);
    expect(recipeFor(null, 'GTV')).toBeNull();
  });

  it('parseRecipe：開／閉運算的球（半徑＋六個方向）→ open／close 運算', () => {
    const names = new Map([['GTV', 'g']]);
    const ok = parseRecipe({ steps: [{ op: 'union', structures: ['GTV'] }, { op: 'expand', mm: 5 }, { op: 'close', mm: 5, superior: 2 }, { op: 'open', mm: 3, left: 10, right: 10 }] }, names);
    if ('error' in ok) throw new Error(ok.error);
    expect(ok.steps[2]).toEqual({ op: 'close', mm: 5, directions: { superior: 2 } });
    expect(recipeOp(ok.steps[2]!, [])).toEqual({ op: 'close', params: { radius_mm: 5, superior_mm: 2 } });
    expect(recipeOp(ok.steps[3]!, [])).toEqual({ op: 'open', params: { radius_mm: 3, right_mm: 10, left_mm: 10 } });
    expect(recipeText(ok.steps)).toBe('GTV, expand 5 mm, close 5 mm (superior 2), open 3 mm (right 10, left 10)');
    expect(parseRecipe({ steps: [{ op: 'union', structures: ['GTV'] }, { op: 'close', mm: 0 }] }, names)).toEqual({ error: 'step 2: radius of 0 mm' });
    expect(parseRecipe({ steps: [{ op: 'union', structures: ['GTV'] }, { op: 'open', mm: 120 }] }, names)).toEqual({ error: 'step 2: margins must be 0–100 mm' });
  });

  it('parseJson：前後有字、巢狀、壞的', () => {
    expect(parseJson('好的 {"a": {"b": 1}} 結束')).toEqual({ a: { b: 1 } });
    expect(parseJson('think {x} then {"action":"done"}')).toEqual({ action: 'done' });
    expect(parseJson('沒有 JSON')).toBeNull();
    // 模型多打一個 `}`、或後面又接一段：取第一個完整的物件（字串裡的括號不算）
    expect(parseJson('{"command":"viewer.state","args":{},"why":"看 {結構}"}}')).toEqual({ command: 'viewer.state', args: {}, why: '看 {結構}' });
    expect(parseJson('{"reply":"a \\" } b"} 然後 {"x":1}')).toEqual({ reply: 'a " } b' });
  });

  it('名稱、概述裡的大小、球體積、任意值轉字', () => {
    expect(sanitizeName('Lungs-GTV')).toBe('Lungs-GTV');
    expect(sanitizeName('Spinal cord (PRV)')).toBe('Spinal_cord_PRV');
    expect(sizeFromSummary('腫瘤約 5 cm')).toBe(5);
    expect(sizeFromSummary('tumour 32 mm')).toBe(3.2);
    expect(sizeFromSummary('約 4.5 公分')).toBe(4.5);
    expect(sizeFromSummary('沒有大小')).toBeNull();
    expect(Math.round(sphereCc(5))).toBe(65);
    expect(text({ a: 1 })).toBe('{"a":1}');
    expect(text(undefined)).toBe('');
  });
});

describe('ContourRunner：原地打轉', () => {
  it('連續三下體積幾乎沒變 → 停下這個 ROI、標「要看」、不再點下去', async () => {
    const f = fake({
      plan: { rois: [{ name: 'Liver', type: 'oar', method: 'draw', description: 'liver', why: '' }] },
      steps: {
        Liver: ['{"action":"include","x":300,"y":500}', '{"action":"include","x":400,"y":600}', '{"action":"include","x":310,"y":700}', '{"action":"include","x":650,"y":200}', '{"action":"done"}'],
      },
      stuck: true,
      checks: { Liver: [{ ok: false, flags: ['empty'] }] },
    });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 8, maxRois: 10 }).run();
    expect(f.calls.filter((c) => c.id === 'nninteractive.point')).toHaveLength(3);
    expect(view.rois[0]!.status).toBe('check');
    expect(f.logs.some((l) => l.payload['note'] === 'no progress in 3 prompts')).toBe(true);
  });
});

describe('審閱表的檢查結果', () => {
  const check = { structure_id: 's', name: 'Heart_AI', volume_cc: 700, range_cc: [300, 1300] as [number, number], target: false, overlaps: [], flags: [], ok: true };
  it('有檢查才說「檢查都過」；執行在檢查之前就停了 → 空的說沒畫、有東西說還沒檢查', () => {
    expect(checkLine({ check, status: 'done', note: '', volumeCc: 700 })).toEqual({ ok: true, text: '檢查都過' });
    expect(checkLine({ check: null, status: 'drawing', note: '', volumeCc: null })).toEqual({ ok: false, text: '沒畫（是空的）' });
    expect(checkLine({ check: null, status: 'drawing', note: '', volumeCc: 0 })).toEqual({ ok: false, text: '沒畫（是空的）' });
    expect(checkLine({ check: null, status: 'failed', note: '', volumeCc: 12 })).toEqual({ ok: false, text: '沒畫完，還沒檢查' });
    expect(checkLine({ check: null, status: 'check', note: '', volumeCc: 12 })).toEqual({ ok: false, text: '還沒檢查' });
    expect(checkLine({ check: { ...check, ok: false, flags: ['empty'] }, status: 'check', note: '', volumeCc: 0 }).ok).toBe(false);
  });
});

const LUNG_STD: StandardRoi[] = [
  { name: 'External', type: 'oar', method: 'op', description: 'body outline' },
  { name: 'Lung_R', type: 'oar', method: 'draw', description: 'right lung' },
  { name: 'Lung_L', type: 'oar', method: 'draw', description: 'left lung' },
  { name: 'Heart', type: 'oar', method: 'draw', description: 'heart' },
  { name: 'SpinalCord', type: 'oar', method: 'draw', description: 'spinal cord' },
  { name: 'Lungs', type: 'oar', method: 'derived', description: 'Lung_L + Lung_R' },
];

describe('ContourRunner：標準 OAR、外輪廓、套索與塗抹、預算、退回要說出哪裡不對', () => {
  it('概述太簡短：標準 OAR 補上、雙肺拆成左右肺、外輪廓用運算畫（不問模型、不用 nnInteractive）', async () => {
    const f = fake({
      plan: { rois: [{ name: 'GTV', type: 'target', method: 'draw', description: 'tumour', why: '' }, { name: 'Lungs', type: 'oar', method: 'draw', description: 'both lungs', why: '' }, { name: 'Body', type: 'oar', method: 'draw', description: 'body', why: '' }] },
      steps: { Lung_R: ['{"action":"include","x":300,"y":500}', '{"action":"done"}'], Lung_L: ['{"action":"include","x":700,"y":500}', '{"action":"done"}'] },
      derives: { Lungs: '{"steps":[{"op":"union","structures":["Lung_L","Lung_R_AI"]}]}' },
    });
    const view = await new ContourRunner(f.io, { summary: '畫肺部OAR', stepsPerRoi: 4, maxRois: 10, standard: { site: 'thorax', rois: LUNG_STD } }).run();
    expect(f.prompts[0]).toContain('The organs at risk usually contoured for this site are: External, Lung_R, Lung_L, Heart, SpinalCord.');
    expect(view.rois.map((r) => r.plan.name)).toEqual(['Body', 'GTV', 'Lung_R', 'Lung_L', 'Heart', 'SpinalCord', 'Lungs']);
    // 雙肺畫完之後由左右肺聯集做出來（名稱可以帶 _AI）
    const [lungR, lungL, lungs] = [view.rois[2]!, view.rois[3]!, view.rois[6]!];
    expect(f.calls.find((c) => c.id === 'structure.run_op' && c.args['op'] === 'boolean')?.args).toEqual({ structure_id: lungs.structureId, op: 'boolean', params: { mode: 'union', other_structure_ids: [lungL.structureId, lungR.structureId] } });
    expect([lungs.status, lungs.volumeCc, lungs.note]).toEqual(['done', 200, 'Lung_L ∪ Lung_R_AI']);
    const body = view.rois[0]!;
    expect(body.plan.method).toBe('op');
    expect(f.calls.find((c) => c.id === 'structure.run_op')?.args).toEqual({ structure_id: body.structureId, op: 'body' });
    expect(f.prompts.filter((p) => p.includes('outline Body') || p.includes('outlining Body'))).toHaveLength(0);
    expect(body.status).toBe('done');
  });

  it('套索、塗抹：先瞄準（形狀與路徑）再交給 nnInteractive；positive false 是排除', async () => {
    const f = fake({
      plan: { rois: [{ name: 'Liver', type: 'oar', method: 'draw', description: 'liver', why: '' }] },
      steps: {
        Liver: [
          '{"action":"lasso","points":[[300,300],[600,300],[600,600],[300,600]],"why":"around the liver"}',
          '{"action":"scribble","points":[[620,320],[640,500]],"positive":false,"why":"remove the kidney edge"}',
          '{"action":"lasso","points":[[1,2],[3,4]]}',
          '{"action":"done"}',
        ],
      },
    });
    await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    const aims = f.calls.filter((c) => c.id === 'structure.aim');
    expect(aims[0]!.args).toMatchObject({ shape: 'lasso', positive: true });
    expect(aims[0]!.args['path']).toHaveLength(4);
    expect(aims[1]!.args).toMatchObject({ shape: 'scribble', positive: false });
    expect(f.calls.find((c) => c.id === 'nninteractive.lasso')?.args).toMatchObject({ positive: true });
    expect(f.calls.find((c) => c.id === 'nninteractive.scribble')?.args).toMatchObject({ positive: false });
    expect(f.prompts.some((p) => p.includes('a lasso to add Liver'))).toBe(true);
    expect(f.prompts.some((p) => p.includes('a scribble to remove tissue'))).toBe(true);
    // 套索少於三個點：不執行，原因寫進下一步
    expect(f.prompts.some((p) => p.includes('NOT executed: a lasso needs at least 3 points'))).toBe(true);
    expect(f.prompts.some((p) => p.includes('lasso through (300, 300) (600, 300) (600, 600) (300, 600) on slice 60'))).toBe(true);
  });

  it('預算算的是執行的提示：換片不算；用完了再提示不執行，只能退回或畫好了', async () => {
    const f = fake({
      plan: { rois: [{ name: 'Liver', type: 'oar', method: 'draw', description: 'liver', why: '' }] },
      steps: {
        Liver: ['{"action":"include","x":300,"y":500}', '{"action":"slice","slice":62}', '{"action":"include","x":400,"y":600}', '{"action":"include","x":700,"y":200}', '{"action":"include","x":200,"y":800}', '{"action":"done"}'],
      },
    });
    // 3 個提示、6 個回合
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 3, maxRois: 10 }).run();
    expect(f.calls.filter((c) => c.id === 'nninteractive.point')).toHaveLength(3);
    expect(f.prompts.some((p) => p.includes('NOT executed: no prompts left (3 used)'))).toBe(true);
    expect(f.prompts.some((p) => p.includes('You have 0 prompts and'))).toBe(true);
    expect(view.rois[0]!.status).toBe('done');
  });

  it('結果沒有警告還要退回：先問哪裡不對；指不出來就不退，有警告就直接退', async () => {
    const f = fake({
      plan: { rois: [{ name: 'Liver', type: 'oar', method: 'draw', description: 'liver', why: '' }] },
      steps: { Liver: ['{"action":"include","x":300,"y":500}', '{"action":"undo","why":"leaked outside the body"}', '{"action":"include","x":600,"y":500}', '{"action":"undo"}', '{"action":"done"}'] },
      undos: ['{"axial":"ok","coronal":"ok","sagittal":"ok","undo":false,"why":"looks fine"}'],
      looks: [{}, { warnings: [{ code: 'AIR', message: 'air inside' }] }],
    });
    await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    expect(f.prompts.filter((p) => p.includes('You asked to undo step 1'))).toHaveLength(1);
    expect(f.prompts.some((p) => p.includes('NOT executed: the result has no leak warnings and you did not point at a mistake (looks fine); step 1 kept'))).toBe(true);
    // 第二次有警告：不問、直接退回第 3 步
    expect(f.prompts.some((p) => p.includes('You asked to undo step 3'))).toBe(false);
    expect(f.calls.filter((c) => c.id === 'structure.undo')).toHaveLength(1);
  });

  it('沒有漏出去的警告、但數字檢查說圈多了（目標比概述大很多）→ 照它退回，不再問；確認的提示列出預期體積', async () => {
    const f = fake({
      plan: { rois: [{ name: 'GTVp', type: 'target', method: 'draw', description: 'primary tumour', why: '', size_cm: 5 }] },
      steps: { GTVp: ['{"action":"include","x":600,"y":500}', '{"action":"undo","see":"spans the whole lower lobe","why":"too big for a 5 cm tumour"}', '{"action":"include","x":620,"y":500}', '{"action":"undo"}', '{"action":"done"}'] },
      // 第一次退回前：體積太大（不問就退）；第二次：數字沒問題（照舊先問）
      checks: { GTVp: [{ ok: false, flags: ['too_large'], volume_cc: 208.8, range_cc: [16, 196] }, { ok: true, flags: [], range_cc: [16, 196] }] },
      undos: ['{"axial":"ok","coronal":"ok","sagittal":"ok","undo":false,"why":"looks fine"}'],
    });
    await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    expect(f.prompts.some((p) => p.includes('You asked to undo step 1'))).toBe(false);
    expect(f.prompts.some((p) => p.includes('undid step 1 (volume 208.8 cc is above the expected 16–196 cc)'))).toBe(true);
    const asked = f.prompts.find((p) => p.includes('You asked to undo step 3'))!;
    expect(asked).toContain('The expected volume of GTVp is 16–196 cc.');
    expect(asked).toContain('or if it is clearly too large or too small for GTVp');
    expect(f.calls.filter((c) => c.id === 'structure.undo')).toHaveLength(1);
  });

  it('比自己猜的切片範圍長只是提醒：「畫好了」照收、退回要先說哪裡不對', async () => {
    const note = { warnings: [{ code: 'BEYOND_EXPECTED', message: 'it spans axial slices 31–92, more than the 39–84 you guessed' }] };
    const f = fake({
      plan: { rois: [{ name: 'Liver', type: 'oar', method: 'draw', description: 'liver', why: '' }] },
      steps: { Liver: ['{"action":"include","x":300,"y":500}', '{"action":"undo","why":"beyond expected"}', '{"action":"done"}'] },
      undos: ['{"axial":"liver","coronal":"liver","sagittal":"liver","undo":false,"why":"it is all liver"}'],
      looks: [note, note],
    });
    const view = await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    expect(f.prompts.filter((p) => p.includes('You asked to undo step 1'))).toHaveLength(1);
    expect(f.calls.filter((c) => c.id === 'structure.undo')).toHaveLength(0);
    expect(f.prompts.some((p) => p.includes('The automatic check refused "done"'))).toBe(false);
    expect(view.rois[0]!.status).toBe('done');
  });

  it('套索中心一樣、形狀不同不算重複；同一條線再來一次才算', async () => {
    const lasso1 = '{"action":"lasso","points":[[400,400],[600,400],[600,600],[400,600]]}';
    const lasso2 = '{"action":"lasso","points":[[450,350],[550,350],[650,500],[550,650],[450,650],[350,500]]}';
    const f = fake({
      plan: { rois: [{ name: 'Liver', type: 'oar', method: 'draw', description: 'liver', why: '' }] },
      steps: { Liver: [lasso1, lasso1, lasso2, '{"action":"done"}'] },
      confirms: ['{"axial":"heart","coronal":"heart","sagittal":"heart","confirm":false,"why":"that is heart"}'],
    });
    await new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    // 第一個不確認、第二個（同一條線）重複、第三個（中心一樣、形狀不同）照樣瞄準並執行
    expect(f.calls.filter((c) => c.id === 'structure.aim')).toHaveLength(2);
    expect(f.prompts.some((p) => p.includes('NOT executed: same place as an earlier prompt'))).toBe(true);
    expect(f.calls.filter((c) => c.id === 'nninteractive.lasso')).toHaveLength(1);
  });

  it('withStandard：名稱別名、已有的不重複、雙肺改推得、外輪廓排前面', () => {
    expect(roiKey('Lung_L_AI')).toBe('lungl');
    expect(roiKey('Left Lung')).toBe('lungl');
    expect(roiKey('BODY')).toBe('external');
    const out = withStandard(
      [
        { name: 'GTVp', type: 'target', method: 'draw', description: '', why: '' },
        { name: 'Lung_Left', type: 'oar', method: 'draw', description: '', why: '' },
        { name: 'Lungs', type: 'oar', method: 'draw', description: '', why: '' },
      ],
      LUNG_STD,
      'std',
    );
    expect(out.map((p) => `${p.name}:${p.method}`)).toEqual(['External:op', 'GTVp:draw', 'Lung_Left:draw', 'Lungs:derived', 'Lung_R:draw', 'Heart:draw', 'SpinalCord:draw']);
    expect(withStandard([{ name: 'Heart', type: 'oar', method: 'draw', description: '', why: '' }], null, 'x')).toHaveLength(1);
  });
});

describe('ContourRunner：圈完接著做計畫', () => {
  /** 在 `fake` 外面包計畫的指令：處方的回答、伺服器的條件組、最佳化（先跑一半再完成）、載入、評估。 */
  function planned(rx: string, wait: Record<string, unknown>[] = []): Fake {
    const f = fake({
      plan: PLAN,
      steps: { Heart: ['{"action":"include","x":500,"y":420}', '{"action":"done"}'], GTV: ['{"action":"box","x":600,"y":400,"x2":700,"y2":500}', '{"action":"done"}'] },
      derives: { PTV: '{"steps":[{"op":"union","structures":["GTV"]},{"op":"expand","mm":5}],"why":"GTV + 5 mm"}' },
    });
    const chat = f.io.chat.bind(f.io);
    const exec = f.io.exec.bind(f.io);
    const waits = [...wait];
    f.io.chat = async (messages) => {
      const c = messages[1]!.content;
      const prompt = typeof c === 'string' ? c : '';
      if (prompt.includes('Prescribe this course')) {
        f.prompts.push(prompt);
        return { text: rx, reasoning: '', ms: 5, runaway: false };
      }
      return chat(messages);
    };
    f.io.exec = async <R,>(id: string, args: Record<string, unknown>): Promise<R> => {
      const ptv = f.calls.find((x) => x.id === 'structure.create' && x.args['name'] === 'PTV_AI');
      const ptvId = ptv ? `s${f.calls.filter((x) => x.id === 'structure.create').indexOf(ptv) + 1}` : '';
      if (!id.startsWith('planning.')) return exec<R>(id, args);
      f.calls.push({ id, args });
      switch (id) {
        case 'planning.context':
          return { structures: [{ structure_id: ptvId, name: 'PTV_AI', target: 'PTV' }, { structure_id: 's1', name: 'Heart_AI', target: null }] } as R;
        case 'planning.suggest':
          return { goals: [{ goal_id: 'g1' }, { goal_id: 'g2' }], unmatched: ['BrachialPlex_L'], problems: [] } as R;
        case 'planning.save_goals':
          return { item_id: 'it1' } as R;
        case 'planning.optimize':
          return { job_id: 'job_9' } as R;
        case 'planning.wait':
          return (waits.shift() ?? { status: 'failed', percent: 0, error: 'boom', best: null, candidates: [] }) as R;
        case 'planning.load_candidate':
          return { series_id: 'doseop_1', label: 'Agent c1' } as R;
        case 'planning.evaluate':
          return {
            goals: [
              { goal: 'PTV_AI D98% ≥ 95 %Rx (constraint)', value: 96.1, status: 'pass' },
              { goal: 'SpinalCord_AI D0.03cc ≤ 45 Gy (constraint)', value: 46.2, status: 'fail' },
              { goal: 'Heart_AI mean ≤ 20 Gy (objective p2)', value: 12, status: 'pass' },
            ],
          } as R;
        default:
          return { ok: true } as R;
      }
    };
    return f;
  }

  const RX = '{"prescription":[{"name":"PTV","dose_gy":60}],"fractions":30,"technique":"vmat","why":"RTOG 0617"}';
  const DONE = { status: 'done', percent: 100, error: null, best: 'c1', candidates: [{ candidate_id: 'c1', label: 'Balanced', constraints: '1 met, 1 not met', objectives: '1 met, 0 not met', not_met: [] }] };

  it('處方 → 部位的模板 → 存條件組 → 最佳化（等的時候照樣過關卡）→ 挑的候選載入、評估 → 交代裡處方等醫師確認', async () => {
    const f = planned(RX, [{ status: 'running', percent: 40, error: null, best: null, candidates: [] }, DONE]);
    const runner = new ContourRunner(f.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10, plan: true, standard: { site: 'thorax', rois: [] } });
    const view = await runner.run();
    expect(view.outcome).toBe('review');
    // 先關掉 nnInteractive（放顯存）才開始計畫
    const order = f.calls.map((c) => c.id);
    expect(order.indexOf('nninteractive.close')).toBeGreaterThan(-1);
    expect(order.indexOf('nninteractive.close')).toBeLessThan(order.indexOf('planning.context'));
    const ids = f.calls.filter((c) => c.id.startsWith('planning.')).map((c) => c.id);
    expect(ids).toEqual(['planning.context', 'planning.suggest', 'planning.save_goals', 'planning.optimize', 'planning.wait', 'planning.wait', 'planning.load_candidate', 'planning.evaluate']);
    const ptvId = view.rois.find((r) => r.plan.name === 'PTV')!.structureId;
    expect(f.calls.find((c) => c.id === 'planning.suggest')!.args).toEqual({ template_id: 'builtin:thorax', prescription: [{ structure_id: ptvId, dose_gy: 60 }], fractions: 30 });
    expect(f.calls.find((c) => c.id === 'planning.save_goals')!.args).toMatchObject({ name: 'Agent: PTV 60 Gy / 30 fx (2 Gy) VMAT', fractions: 30, goals: [{ goal_id: 'g1' }, { goal_id: 'g2' }] });
    expect(f.calls.find((c) => c.id === 'planning.optimize')!.args).toMatchObject({ goalset_item_id: 'it1', technique: 'vmat' });
    expect(f.calls.find((c) => c.id === 'planning.load_candidate')!.args).toEqual({ job_id: 'job_9', candidate_id: 'c1' });
    // 提示裡有概述與靶區（體積）
    expect(f.prompts.find((p) => p.includes('Prescribe this course'))).toMatch(/PTV: planning target, [\d.]+ cc/);
    expect(view.planning).toMatchObject({ stage: 'done', prescription: 'PTV 60 Gy / 30 fx (2 Gy) VMAT', why: 'RTOG 0617', template: 'builtin:thorax', goals: 2, unmatched: ['BrachialPlex_L'], jobId: 'job_9', seriesId: 'doseop_1', candidate: 'Balanced (c1)', constraints: '1 met, 1 not met', objectives: '1 met, 0 not met' });
    expect(view.planning!.notMet).toEqual(['SpinalCord_AI D0.03cc ≤ 45 Gy (constraint): 46.2']);
    expect(view.report!.check.map((c) => c.name)).toEqual(expect.arrayContaining(['Prescription PTV 60 Gy / 30 fx (2 Gy) VMAT', 'Plan Balanced (c1)']));
    expect(view.report!.check.find((c) => c.name.startsWith('Prescription'))!.reason).toContain('physician confirms');
    expect(view.report!.todo).toContain('Template goals with no structure: BrachialPlex_L');
    expect(f.logs.filter((l) => l.kind === 'planning').map((l) => l.payload['stage'])).toEqual(['rx', 'goals', 'optimize', 'done']);
    expect(f.views.some((v) => v.phase === 'planning' && v.planning?.stage === 'optimize' && v.planning.percent === 40)).toBe(true);
  });

  it('處方不合理就不送最佳化；最佳化失敗寫在待辦；沒勾就不做計畫', async () => {
    const bad = planned('{"prescription":[{"name":"PTV","dose_gy":600}],"fractions":30}');
    const v1 = await new ContourRunner(bad.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10, plan: true }).run();
    expect(v1.outcome).toBe('review');
    expect(v1.planning).toMatchObject({ stage: 'failed', note: 'no prescription: PTV: dose 600 Gy' });
    expect(bad.calls.some((c) => c.id === 'planning.optimize')).toBe(false);
    expect(v1.report!.todo).toContain('Plan not finished (no prescription: PTV: dose 600 Gy)');
    const failed = planned(RX, [{ status: 'failed', percent: 3, error: 'GPU out of memory', best: null, candidates: [] }]);
    const v2 = await new ContourRunner(failed.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10, plan: true }).run();
    expect(v2.planning).toMatchObject({ stage: 'failed', note: 'optimization failed: GPU out of memory', template: 'builtin:generic' });
    const scale = 'PTV D50 101.2 Gy against a prescription of 60 Gy: the dose is on the wrong scale, do not use this candidate';
    const wrong = planned(RX, [{ ...DONE, best: null, candidates: [{ ...DONE.candidates[0], dose_scale: scale }] }]);
    const v4 = await new ContourRunner(wrong.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10, plan: true }).run();
    expect(v4.planning).toMatchObject({ stage: 'failed', note: `no candidate to load: ${scale}` });
    // 模型把 GTV 也列上同一個劑量：照 PTV 做，交代裡寫略過了什麼
    const gtv = planned('{"prescription":[{"name":"GTV","dose_gy":60},{"name":"PTV","dose_gy":60}],"fractions":30,"technique":"vmat"}', [DONE]);
    const v5 = await new ContourRunner(gtv.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10, plan: true }).run();
    expect(v5.planning).toMatchObject({ stage: 'done', prescription: 'PTV 60 Gy / 30 fx (2 Gy) VMAT', ignored: ['GTV 60 Gy'] });
    expect(v5.report!.check.find((c) => c.name.startsWith('Prescription'))!.reason).toContain('also gave GTV 60 Gy, not a planning target: left out');
    expect(wrong.calls.some((c) => c.id === 'planning.load_candidate')).toBe(false);
    const off = planned(RX);
    const v3 = await new ContourRunner(off.io, { summary: SUMMARY, stepsPerRoi: 6, maxRois: 10 }).run();
    expect(v3.planning).toBeNull();
    expect(off.calls.some((c) => c.id.startsWith('planning.'))).toBe(false);
  });

  it('parsePrescription：名稱對到靶區、劑量 1–150 Gy、分次 1–100、每次 ≤ 25 Gy；templateFor 照部位與分次', () => {
    const t = new Map([
      ['PTV_High', 'a'],
      ['PTV_Low', 'b'],
    ]);
    expect(parsePrescription({ prescription: [{ name: 'PTV_High', dose_gy: 70 }, { name: 'ptv low', dose_gy: 56 }], fractions: 35, technique: 'imrt', why: 'RTOG' }, t)).toEqual({
      targets: [
        { name: 'PTV_High', structureId: 'a', doseGy: 70 },
        { name: 'PTV_Low', structureId: 'b', doseGy: 56 },
      ],
      fractions: 35,
      technique: 'imrt',
      why: 'RTOG',
      ignored: [],
    });
    // 不是計畫靶區的（模型把 GTV 也列上同一個劑量）略過、記下來；一個靶區都沒有才算沒有處方
    const both = parsePrescription({ prescription: [{ name: 'GTV', dose_gy: 60 }, { name: 'PTV_High', dose_gy: 60 }], fractions: 30 }, t);
    expect(both).toMatchObject({ targets: [{ name: 'PTV_High', structureId: 'a', doseGy: 60 }], fractions: 30, ignored: ['GTV 60 Gy'] });
    expect(parsePrescription({ prescription: [{ name: 'CTV', dose_gy: 60 }], fractions: 30 }, t)).toEqual({ error: 'no planning target in CTV 60 Gy' });
    expect(parsePrescription({ prescription: [{ name: 'PTV_High', dose_gy: 60 }], fractions: 0 }, t)).toEqual({ error: 'fractions 0' });
    expect(parsePrescription({ prescription: [{ name: 'PTV_High', dose_gy: 60 }], fractions: 2 }, t)).toEqual({ error: '30 Gy per fraction' });
    expect(parsePrescription(null, t)).toEqual({ error: 'no prescription' });
    const rx = parsePrescription({ prescription: [{ name: 'PTV_High', dose_gy: 54 }], fractions: 3 }, t);
    expect('error' in rx ? rx.error : prescriptionText(rx)).toBe('PTV_High 54 Gy / 3 fx (18 Gy) VMAT');
    expect(templateFor('thorax', 30)).toBe('builtin:thorax');
    expect(templateFor('esophagus', 28)).toBe('builtin:thorax');
    expect(templateFor('thorax', 3)).toBe('builtin:generic');
    expect(templateFor('brain', 1)).toBe('builtin:brain-srs');
    expect(templateFor('brain', 30)).toBe('builtin:brain');
    expect(templateFor('pelvis', 39)).toBe('builtin:prostate');
    expect(templateFor(null, 30)).toBe('builtin:generic');
  });
});
