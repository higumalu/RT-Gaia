/**
 * 給病人概述 → agent 列 ROI、找切片、用 nnInteractive 圈、用數字檢查、交代 —— 一次執行的流程。
 *
 * 流程（2026-11-23 在 4D-Lung 上用 Inkling 2 Mini 實測過的那一套，加上測試學到的事）：
 * 1. **計畫**：概述 → ROI 清單（名稱、目標／OAR、畫或推得、目標的大小）。伺服器依概述看出部位時，那個部位的標準 OAR
 *    缺的補上（概述只寫「畫肺部OAR」也不會漏掉心臟、脊髓）；雙肺拆成左右肺分開畫；外輪廓用結構運算從影像算。
 *    副駕駛停在這裡等人按開始；清單在執行中仍可增刪（`addRoi`、`skipRoi`）。
 * 2. **找切片**：每幾片一張的軸向總覽，問它每個 ROI 先去哪一片、整個大概跨哪幾片（預期範圍）。
 * 3. **圈**：每一步給它軸向刻度圖（先前的點畫在上面）＋上一筆的三面圖（沒有就冠狀圖）、做過什麼、體積多少、警告；
 *    它回加入／排除（點）、框、套索、塗抹（這三種也可以排除）、換片、復原（可以退回到第 N 步）、畫好了。重複的位置不執行。
 *    **先瞄準再執行**：每個提示先問伺服器（`structure.aim`）—— 明顯錯的（身體外、落在不該重疊的結構裡）直接
 *    不執行；其餘給它三個方向通過落點的圖，要它說三個面各看到什麼、確認了才交給 nnInteractive。
 *    預算：每個 ROI 最多 `stepsPerRoi` 個真的執行的提示；換片、被擋下、沒確認、退回不算，但整個 ROI 最多兩倍的回合。
 *    結果沒有任何警告時它還要退回 → 先給它三面圖問哪裡不對，指得出來才退（小模型常把好的結果當成漏出去）。
 *    執行後看結果（`structure.inspect`）：3D 範圍、幾塊、超出預期範圍等警告寫進下一步的提示。
 *    說「畫好了」時用數字檢查（體積範圍、重疊、漏出去），不過而還有步數就退回、把原因告訴它。
 *    目標畫完一律停給醫師確認（不往下推 CTV／PTV）。
 * 4. **交代**：可靠的、要檢查的、還沒做的。
 *
 * 跟介面、伺服器、檢視器之間全部經 `AgentIO`（測試用假的，`tests/agent-runner.test.ts`）。每次模型呼叫都是獨立的
 * （不帶對話歷史；做過的事寫在提示裡）—— 小模型 16k context 也放得下。
 */

import { parseJson, parsePrescription, parseRecipe, prescriptionText, recipeFor, recipeOp, recipeText, sanitizeName, sizeFromSummary, sphereCc, templateFor, text as str, withModel, withStandard, type StandardRoi } from './runnerModel';
import type { AimResult, AutoContourResult, CheckRow, InspectResult } from './viewerCommands';
import type { Mark } from './image';

export interface RoiPlan {
  readonly name: string;
  readonly type: 'target' | 'oar';
  /** draw ＝ 用 nnInteractive 畫；derived ＝ 由別的結構推得（不畫）；op ＝ 結構運算從影像算（外輪廓）；model ＝ 自動圈選模型。 */
  readonly method: 'draw' | 'derived' | 'op' | 'model';
  readonly description: string;
  readonly why: string;
  /** 目標的大小（公分，最大徑）；用來檢查體積。 */
  readonly sizeCm?: number | null;
}

export type RoiStatus = 'waiting' | 'drawing' | 'done' | 'confirm' | 'check' | 'failed' | 'skipped';

export interface RoiState {
  readonly key: string;
  plan: RoiPlan;
  structureId: string | null;
  status: RoiStatus;
  steps: number;
  slice: number | null;
  volumeCc: number | null;
  note: string;
  check: CheckRow | null;
  /** 找切片時它說這個 ROI 大概跨哪幾片（軸向切片號碼）；結果超出就警告。 */
  expect?: [number, number] | null;
}

export type Action = 'include' | 'exclude' | 'box' | 'lasso' | 'scribble' | 'slice' | 'undo' | 'done';

export interface StepView {
  readonly roi: string;
  readonly step: number;
  readonly slice: number | null;
  readonly image: string | null;
  readonly action: Action | null;
  readonly x?: number;
  readonly y?: number;
  readonly why: string;
  readonly reasoning: string;
  readonly seconds: number;
  readonly volumeBefore: number | null;
  readonly volumeAfter: number | null;
  readonly note: string;
}

export interface Report {
  readonly reliable: readonly string[];
  readonly check: readonly { name: string; reason: string }[];
  readonly todo: readonly string[];
}

export type Phase = 'plan' | 'approve' | 'locate' | 'draw' | 'report' | 'planning' | 'ended';

/** 圈完之後的計畫：處方 → 條件（模板）→ 最佳化 → 載入劑量、評估。 */
export interface PlanningView {
  stage: 'rx' | 'goals' | 'optimize' | 'evaluate' | 'done' | 'failed';
  /** `PTV_AI 60 Gy / 30 fx (2 Gy) VMAT`。 */
  prescription: string | null;
  why: string;
  template: string | null;
  goals: number;
  unmatched: string[];
  goalsetItemId: string | null;
  jobId: string | null;
  percent: number;
  candidate: string | null;
  seriesId: string | null;
  constraints: string | null;
  objectives: string | null;
  notMet: string[];
  note: string;
  /** 模型也給了、但不是計畫靶區的處方（略過；交代裡寫出來）。 */
  ignored?: string[];
}

export interface RunView {
  phase: Phase;
  rois: RoiState[];
  derived: RoiPlan[];
  planning: PlanningView | null;
  current: StepView | null;
  thinking: string | null;
  report: Report | null;
  outcome: 'review' | 'stopped' | 'failed' | null;
  error: string | null;
  slices: number;
}

export interface ChatReply {
  readonly text: string;
  readonly reasoning: string;
  readonly ms: number;
  readonly runaway: boolean;
}

export type ChatContent = string | ({ type: 'text'; text: string } | { type: 'image_url'; image_url: { url: string } })[];

export interface AgentIO {
  chat(messages: { role: 'system' | 'user'; content: ChatContent }[]): Promise<ChatReply>;
  /** 執行指令（權限、要人確認在裡面查）。 */
  exec<R = unknown>(id: string, args: Record<string, unknown>): Promise<R>;
  hasCommand(id: string): boolean;
  /** 記一步（伺服器的執行紀錄）；`image` 是 data URL。失敗不影響流程。 */
  log(kind: string, payload: Record<string, unknown>, image?: string | null): Promise<void>;
  /** 暫停時等、停止時丟 `RunStopped`。 */
  gate(): Promise<void>;
  /** 副駕駛：等人看過清單按開始（可以改清單）；自動駕駛直接回。 */
  approvePlan(rois: RoiPlan[]): Promise<RoiPlan[]>;
  emit(view: RunView): void;
}

export class RunStopped extends Error {
  constructor(readonly reason: string) {
    super(reason);
    this.name = 'RunStopped';
  }
}

/** 超過伺服器的預算（模型呼叫次數或時間）。 */
export class BudgetExceeded extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'BudgetExceeded';
  }
}

export interface RunnerOptions {
  readonly summary: string;
  readonly stepsPerRoi: number;
  readonly maxRois: number;
  readonly suffix?: string;
  readonly overviewEvery?: number;
  /** 給了就不問計畫、只畫這幾個（審閱表的「Agent 再試」）。 */
  readonly preset?: readonly RoiPlan[];
  /** 伺服器依概述看出的部位與它的標準 OAR（開執行時回的 `standard_rois`）。 */
  readonly standard?: { readonly site: string; readonly rois: readonly StandardRoi[] } | null;
  /** 自動圈選模型涵蓋的 OAR（TG-263 名稱；開執行時回的 `model_rois`）：這些用模型畫，不用 nnInteractive。 */
  readonly modelRois?: readonly string[];
  /** 圈完接著做計畫：處方、條件、最佳化、載入劑量與評估。 */
  readonly plan?: boolean;
  /** 等最佳化最多幾分鐘（預設 90）。 */
  readonly planMinutes?: number;
}

const SYSTEM = 'You are a radiation oncology contouring assistant operating a CT viewer. Answer with the requested JSON only, no other text.';
const ACTIONS: readonly Action[] = ['include', 'exclude', 'box', 'lasso', 'scribble', 'slice', 'undo', 'done'];
/** 套索、塗抹最多幾個點。 */
const MAX_PATH = 40;
/** 同一片上離先前的點這麼近（刻度單位）就算重複。 */
const DUPLICATE_RADIUS = 15;
/** 這些警告表示畫出去了：說「畫好了」時跟數字檢查一樣退回。 */
const LEAK_WARNINGS = ['AT_EDGE', 'AIR', 'TOO_WIDE', 'TOO_LONG'];
/** 數字檢查裡表示「圈多了」的：有一項就照它要退回，不再問（太小不算：退回只會更小）。 */
const TOO_MUCH_FLAGS = ['too_large', 'too_wide', 'too_long', 'overlap'];
/** 只是提醒、不是漏出去：太小（退回只會更小）、比模型自己猜的切片範圍長（猜的常不準）。 */
const NOTE_WARNINGS = ['TOO_SMALL', 'BEYOND_EXPECTED'];

/** 跟之前那一下是同一個地方：點比位置；框比兩個角；套索、塗抹比整條線（中心一樣、形狀不同的修正不算重複）。 */
function samePlace(h: HistoryItem, p: { x: number; y: number; x2?: number; y2?: number; points?: [number, number][] }): boolean {
  const near = (ax: number, ay: number, bx: number, by: number): boolean => Math.hypot(ax - bx, ay - by) < DUPLICATE_RADIUS;
  if (!near(h.x!, h.y!, p.x, p.y)) return false;
  if (p.x2 !== undefined && p.y2 !== undefined) return h.x2 !== undefined && h.y2 !== undefined && near(h.x2, h.y2, p.x2, p.y2);
  if (p.points && h.points) {
    // 兩條線互相：每一點到另一條線最近的點都在半徑內
    const close = (a: [number, number][], b: [number, number][]): boolean => a.every(([x, y]) => b.some(([u, v]) => near(x, y, u, v)));
    return close(p.points, h.points) && close(h.points, p.points);
  }
  return true;
}

interface HistoryItem {
  action: Action;
  slice: number;
  x?: number;
  y?: number;
  x2?: number;
  y2?: number;
  /** 套索、塗抹的點（刻度座標）。 */
  points?: [number, number][];
  /** 框、套索、塗抹：false ＝ 排除。 */
  positive?: boolean;
  volume: number | null;
  note?: string;
  /** 真的交給 nnInteractive 了（檢視器的復原堆疊上有一筆）。 */
  executed?: boolean;
  undone?: boolean;
}

/** 上一筆執行後的樣子（三面圖＋3D 摘要與警告）。 */
interface LastLook {
  readonly step: number;
  readonly image: string | null;
  readonly text: string;
  readonly leak: boolean;
  /** 沒有漏出去之類的警告（「太小」不算：退回只會更小）。 */
  readonly clean: boolean;
}

export class ContourRunner {
  readonly view: RunView = { phase: 'plan', rois: [], derived: [], planning: null, current: null, thinking: null, report: null, outcome: null, error: null, slices: 0 };
  private overview: string | null = null;
  private counter = 0;

  constructor(
    private readonly io: AgentIO,
    private readonly opts: RunnerOptions,
  ) {}

  private emit(): void {
    this.io.emit({ ...this.view, rois: this.view.rois.map((r) => ({ ...r })), planning: this.view.planning ? { ...this.view.planning } : null });
  }

  private get patient(): string {
    return this.opts.summary.replace(/\s+/g, ' ').trim();
  }

  /** 執行中加一個要畫的 ROI（排到最後）。 */
  addRoi(plan: RoiPlan): void {
    this.view.rois.push(this.roiState(plan));
    this.emit();
  }

  /** 執行中跳過一個還沒開始的 ROI。 */
  skipRoi(key: string): void {
    const r = this.view.rois.find((x) => x.key === key);
    if (r && r.status === 'waiting') {
      r.status = 'skipped';
      this.emit();
    }
  }

  private roiState(plan: RoiPlan): RoiState {
    this.counter += 1;
    return { key: `roi${this.counter}`, plan, structureId: null, status: 'waiting', steps: 0, slice: null, volumeCc: null, note: '', check: null };
  }

  private async ask(images: readonly string[], text: string): Promise<ChatReply> {
    const content: ChatContent = images.length
      ? [...images.map((url) => ({ type: 'image_url' as const, image_url: { url } })), { type: 'text' as const, text }]
      : text;
    this.view.thinking = text.slice(0, 200);
    this.emit();
    try {
      return await this.io.chat([
        { role: 'system', content: SYSTEM },
        { role: 'user', content },
      ]);
    } finally {
      this.view.thinking = null;
    }
  }

  async run(): Promise<RunView> {
    try {
      await this.plan();
      await this.modelAll();
      await this.locateAll();
      for (let i = 0; i < this.view.rois.length; i += 1) {
        const roi = this.view.rois[i]!;
        if (roi.status !== 'waiting') continue;
        await this.io.gate();
        await this.draw(roi);
      }
      await this.deriveAll();
      await this.report();
      if (this.opts.plan) await this.planAll();
      this.view.outcome = 'review';
    } catch (err) {
      if (err instanceof RunStopped) {
        this.view.outcome = 'stopped';
        this.view.error = err.reason;
      } else if (err instanceof BudgetExceeded) {
        this.view.outcome = 'stopped';
        this.view.error = err.message;
        this.view.report = this.localReport();
      } else {
        this.view.outcome = 'failed';
        this.view.error = (err as Error).message;
      }
      for (const r of this.view.rois) if (r.status === 'drawing') r.status = 'check';
    }
    this.view.phase = 'ended';
    this.view.current = null;
    this.emit();
    return this.view;
  }

  // ── 1. 計畫 ─────────────────────────────────────────────────────────────

  planPrompt(): string {
    const std = this.opts.standard?.rois.filter((r) => r.method !== 'derived') ?? [];
    return [
      'Patient summary from the radiation oncologist:',
      this.opts.summary,
      'List the regions of interest (targets and organs at risk) that should be contoured on this planning CT for this radiotherapy plan. Use TG-263 names.',
      std.length ? `The organs at risk usually contoured for this site are: ${std.map((r) => r.name).join(', ')}. Include all of them, each lung separately; add others if the summary needs them.` : '',
      'Targets: keep the primary tumour and involved nodes as separate structures (for example GTVp and GTVn) when the summary mentions nodes. Include the external body outline if planning needs it.',
      'For each, say whether it is drawn directly on the CT by clicking with an interactive segmentation tool (method "draw"), or derived from other structures by margins, boolean or opening/closing operations (method "derived", for example CTV, ITV, PTV, Lungs-GTV). List the "draw" ones in the order you would draw them, large clear organs first. For targets give the expected largest diameter in cm if the summary says it.',
      'Reply with JSON only: {"rois": [{"name": "<TG-263 name>", "type": "target"|"oar", "method": "draw"|"derived", "description": "<what it is, in a few words>", "why": "<why it is needed>", "size_cm": <number or null>}]}',
    ]
      .filter(Boolean)
      .join('\n\n');
  }

  private async plan(): Promise<void> {
    this.view.phase = 'plan';
    this.emit();
    if (this.opts.preset && this.opts.preset.length > 0) {
      this.view.rois = this.opts.preset.map((p) => this.roiState(p));
      await this.io.log('plan', { preset: true, rois: this.opts.preset });
      this.emit();
      return;
    }
    const text = this.planPrompt();
    const r = await this.ask([], text);
    const j = parseJson(r.text) as { rois?: unknown } | null;
    const raw = Array.isArray(j?.rois) ? (j.rois as Record<string, unknown>[]) : [];
    const listed: RoiPlan[] = raw
      .filter((x) => x && typeof x.name === 'string' && x.name.trim())
      .map((x) => ({
        name: String(x.name).trim(),
        type: x.type === 'target' ? 'target' : 'oar',
        method: x.method === 'derived' ? 'derived' : 'draw',
        description: str(x.description),
        why: str(x.why),
        sizeCm: Number(x.size_cm) > 0 ? Number(x.size_cm) : null,
      }));
    if (listed.length === 0 && !this.opts.standard) throw new Error(r.runaway ? 'runaway' : `no plan: ${r.text.slice(0, 200)}`);
    const plans = withModel(withStandard(listed, this.opts.standard?.rois, `standard for ${this.opts.standard?.site ?? 'this site'}`), this.opts.modelRois) as RoiPlan[];
    await this.io.log('plan', { prompt: text, text: r.text, reasoning_chars: r.reasoning.length, ms: r.ms, rois: plans, listed: listed.length, site: this.opts.standard?.site ?? null });
    if (plans.length === 0) throw new Error(r.runaway ? 'runaway' : `no plan: ${r.text.slice(0, 200)}`);
    this.view.phase = 'approve';
    this.view.derived = plans.filter((p) => p.method === 'derived');
    this.view.rois = plans
      .filter((p) => p.method !== 'derived')
      .slice(0, this.opts.maxRois)
      .map((p) => this.roiState(p));
    this.emit();
    const approved = await this.io.approvePlan(plans);
    this.view.derived = approved.filter((p) => p.method === 'derived');
    const draw = approved.filter((p) => p.method !== 'derived').slice(0, this.opts.maxRois);
    this.view.rois = draw.map((p) => this.view.rois.find((r) => r.plan.name === p.name && r.status === 'waiting') ?? this.roiState(p));
    for (const [i, r] of this.view.rois.entries()) r.plan = draw[i]!;
    this.emit();
  }

  // ── 2. 模型 ─────────────────────────────────────────────────────────────

  /**
   * 計畫裡標「模型」的 OAR 一次交給自動圈選模型（一分鐘左右，比一個一個點快得多也穩）。每個照樣過數字檢查與三面圖：
   * 有警告的標「要看」；模型沒涵蓋、或模型失敗 → 改用 nnInteractive 畫（結構沿用）。
   */
  private async modelAll(): Promise<void> {
    const todo = this.view.rois.filter((r) => r.status === 'waiting' && r.plan.method === 'model');
    if (todo.length === 0) return;
    this.view.phase = 'draw';
    for (const r of todo) {
      await this.io.gate();
      r.structureId = (await this.io.exec<{ structure_id: string }>('structure.create', { name: `${sanitizeName(r.plan.name)}${this.opts.suffix ?? '_AI'}` })).structure_id;
      r.status = 'drawing';
    }
    const names = todo.map((r) => r.plan.name).join(', ');
    this.view.current = { roi: names, step: 1, slice: null, image: null, action: null, why: 'automatic segmentation model', reasoning: '', seconds: 0, volumeBefore: 0, volumeAfter: null, note: 'model' };
    this.emit();
    const fallback = (r: RoiState, note: string): void => {
      r.plan = { ...r.plan, method: 'draw' };
      r.status = 'waiting';
      r.note = note;
    };
    let res: AutoContourResult;
    try {
      res = await this.io.exec<AutoContourResult>('structure.auto_contour', { structures: todo.map((r) => ({ structure_id: r.structureId!, name: r.plan.name })) });
    } catch (err) {
      if (err instanceof RunStopped || err instanceof BudgetExceeded) throw err;
      const note = `the model failed (${(err as Error).message}); drawn with nnInteractive instead`;
      for (const r of todo) fallback(r, note);
      await this.io.log('step', { roi: names, action: 'model', note });
      this.view.current = null;
      this.emit();
      return;
    }
    for (const r of todo) {
      const item = res.items.find((x) => x.structure_id === r.structureId);
      if (item === undefined) {
        fallback(r, 'not covered by the model; drawn with nnInteractive instead');
        continue;
      }
      r.steps = 1;
      const last = await this.look(r, 1, null);
      const c = await this.checkRoi(r);
      r.check = c;
      r.volumeCc = c?.volume_cc ?? item.volume_cc;
      r.status = (c && !c.ok) || (last && !last.clean) ? 'check' : 'done';
      r.note = c && !c.ok ? ContourRunner.checkText(c) : last && !last.clean ? last.text : `model (${item.model_roi})`;
      await this.io.log('step', { roi: r.plan.name, structure_id: r.structureId, action: 'model', model_roi: item.model_roi, volume_after: item.volume_cc, look: last?.text, check: c, job_id: res.job_id, seconds: res.seconds }, last?.image ?? null);
      this.emit();
    }
    this.view.current = null;
    this.emit();
  }

  // ── 3. 總覽 ─────────────────────────────────────────────────────────────

  private async locateAll(): Promise<void> {
    this.view.phase = 'locate';
    this.emit();
    const state = await this.io.exec<{ viewports: { orientation: string; count: number | null }[] }>('viewer.state', {});
    this.view.slices = state.viewports.find((v) => v.orientation === 'axial')?.count ?? 0;
    if (this.view.slices <= 0) throw new Error('no axial viewport');
    const every = this.opts.overviewEvery ?? (this.view.slices > 160 ? 10 : 5);
    const ov = await this.io.exec<{ image: string }>('viewer.overview', { every });
    this.overview = ov.image;
    await this.io.log('overview', { every, slices: this.view.slices }, ov.image);
    this.emit();
  }

  locatePrompt(roi: RoiPlan): string {
    const every = this.opts.overviewEvery ?? (this.view.slices > 160 ? 10 : 5);
    return [
      `You are about to outline ${roi.name} (${roi.description}) for this patient: ${this.patient}`,
      `The image is an overview of axial CT slices of this patient (every ${every}th slice), each labelled with its slice number (1 to ${this.view.slices}; read the labels to see which way they run). Radiological convention: the patient's right is on the image left, anterior at the top.`,
      `Which slice number should you go to for the first click on ${roi.name}: a slice where it is clearly visible and large? You may name any slice number from 1 to ${this.view.slices}, not only those shown. Also give the first and last slice numbers you expect ${roi.name} to span; this is only a guess to compare the result with.`,
      'Reply with JSON only: {"slice": <number>, "from": <number>, "to": <number>, "why": "<a few words>"}',
    ].join('\n\n');
  }

  // ── 4. 圈 ──────────────────────────────────────────────────────────────

  stepPrompt(
    roi: RoiPlan,
    slice: number,
    history: readonly HistoryItem[],
    volume: number | null,
    second: 'look' | 'coronal' | null,
    last: LastLook | null = null,
    left: { prompts: number; turns: number } | null = null,
  ): string {
    const lines = history.map((h, i) => {
      const sign = h.positive === false ? ' (remove)' : '';
      const where =
        h.action === 'slice'
          ? ` to slice ${h.slice}`
          : h.action === 'box'
            ? `${sign} from (${h.x}, ${h.y}) to (${h.x2}, ${h.y2}) on slice ${h.slice}`
            : (h.action === 'lasso' || h.action === 'scribble') && h.points
              ? `${sign} through ${h.points.map(([x, y]) => `(${x}, ${y})`).join(' ')} on slice ${h.slice}`
              : h.action === 'undo' || h.action === 'done'
                ? ''
                : ` at (${h.x}, ${h.y}) on slice ${h.slice}`;
      return `step ${i + 1}: ${h.action}${where} -> volume ${h.volume ?? '?'} cc${h.note ? ` (${h.note})` : ''}${h.undone ? ' [UNDONE]' : ''}`;
    });
    const target = roi.type === 'target';
    return [
      `You are outlining ${roi.name} (${roi.description}) with an interactive AI segmentation tool (nnInteractive) by clicking on a CT viewer. Patient: ${this.patient}`,
      `Image 1: axial slice ${slice} of ${this.view.slices}, the only view you can click on. Radiological convention: the patient's right is on the image LEFT, anterior at the TOP. The white border has a ruler from 0 to 1000 across the image: x from the left edge, y from the top edge (the border is not counted). Your earlier prompts on this slice are marked with their step numbers: green circle = include, red cross = exclude point, yellow = box, lasso or scribble (red when it removed), grey = undone. Structures already drawn are shown as coloured outlines.`,
      second === 'look'
        ? `Image 2: the axial, coronal (head at the top) and sagittal (head at the top, anterior on the left) planes through your last prompt (cyan cross), with the current outline of ${roi.name}. Use it to see whether the outline stays on ${roi.name} in 3D.`
        : second === 'coronal'
          ? 'Image 2: a coronal view (head at the top) through your last click, for context only.'
          : '',
      history.length ? `What you did so far:\n${lines.join('\n')}\nCurrent volume of ${roi.name}: ${volume ?? 0} cc.` : `Nothing has been drawn for ${roi.name} yet.`,
      last ? `After step ${last.step}: ${last.text}` : '',
      left ? `You have ${left.prompts} prompt${left.prompts === 1 ? '' : 's'} and ${left.turns} turn${left.turns === 1 ? '' : 's'} left for ${roi.name}.` : '',
      `Each prompt runs the tool, which outlines the whole connected structure in 3D. Prompts: "include" on a point inside ${roi.name} adds it; "exclude" on a point in a wrongly included area removes that area; "box" (x, y to x2, y2) around ${roi.name} on this slice, good for a tumour, a node or a compact organ; "lasso" with "points" around ${roi.name} on this slice (4 to 20 points along its edge, closed automatically), good for a large or irregular organ (for a lung, the liver or the heart a lasso along its edge usually gets most of it in one prompt, where a point often gets only part of it); "scribble" with "points" along a line through ${roi.name} (2 to 10 points), good for a long thin structure. Add "positive": false to a box, lasso or scribble to remove what it covers instead. Before a prompt runs you are shown the three planes through it and asked to confirm it.`,
      `"undo" takes back your last prompt; with "to": <step number> it goes back to how ${roi.name} was after that step (0 = empty). If a prompt leaked into a neighbour or outside the body (the look after it warns, or you see it in the planes), undo it rather than patching it with excludes. If the look has no leak warnings (being small, or longer than you guessed, is not a leak) and the planes show ${roi.name} only, do not undo: add what is missing or answer "done". Do not prompt where you did before, and never exclude at the place of an include. "slice" moves to another axial slice. Answer "done" only when the outline covers the whole ${roi.name} and nothing else; check the three planes and whether the volume is plausible.`,
      target
        ? `${roi.name} is a target: before you prompt, say in "see" what you see at that place (tissue, shape, which organ it touches), and make sure it is the lesion and not a vessel, the heart, the oesophagus or a normal node. A round bright structure next to the vertebra is the aorta, not a tumour.`
        : '',
      `Reply with JSON only: {"action": "include"|"exclude"|"box"|"lasso"|"scribble"|"slice"|"undo"|"done", "x": <0-1000>, "y": <0-1000>, "x2": <0-1000, box only>, "y2": <0-1000, box only>, "points": [[x, y], ...] (lasso or scribble only), "positive": false (only to remove with a box, lasso or scribble), "slice": <number, for slice>, "to": <step number, undo only, optional>, ${target ? '"see": "<what is at that place>", ' : ''}"why": "<a few words>"}`,
    ]
      .filter(Boolean)
      .join('\n\n');
  }

  /** 瞄準之後問它：三個面各看到什麼、確不確定。 */
  aimPrompt(roi: RoiPlan, action: Action, aim: AimResult, positive = true): string {
    const shape = action === 'box' ? 'a box' : action === 'lasso' ? 'a lasso' : action === 'scribble' ? 'a scribble' : 'a point';
    const removing = action === 'exclude' || !positive;
    const what = removing ? `${shape} to remove tissue that should not be part of ${roi.name}` : `${shape} to add ${roi.name}`;
    const facts = [
      `HU ${aim.hu} at the cross (mean ${aim.hu_near.mean} ± ${aim.hu_near.sd} within ${aim.hu_near.radius_mm} mm)`,
      aim.in_body ? 'inside the body' : 'OUTSIDE the body',
      aim.inside.length ? `inside ${aim.inside.join(', ')}` : 'not inside any other structure',
    ].join('; ');
    const marked =
      action === 'include' || action === 'exclude'
        ? 'The cyan cross marks the point.'
        : `The cyan cross marks the centre of the ${action}; the ${removing ? 'red' : 'yellow'} lines are the ${action}.`;
    return [
      `You are about to place ${what} (${roi.description}). Patient: ${this.patient}`,
      `The image shows three planes through that place, zoomed around it: axial (left; patient's right on the left, anterior at the top), coronal (middle; head at the top) and sagittal (right; head at the top, anterior on the left). ${marked} Coloured outlines are structures already drawn.`,
      `Measured: ${facts}.`,
      aim.warnings.length ? `Warnings: ${aim.warnings.map((w) => w.message).join('; ')}.` : '',
      `For each plane, say what is at the cross. Confirm only if in all three planes the cross is on ${removing ? `tissue that should be removed from ${roi.name}` : roi.name}${action === 'lasso' || action === 'box' ? ` and the ${action} follows ${roi.name} on the axial plane` : ''}.`,
      'Reply with JSON only: {"axial": "<what is at the cross>", "coronal": "<...>", "sagittal": "<...>", "confirm": true|false, "why": "<a few words>"}',
    ]
      .filter(Boolean)
      .join('\n\n');
  }

  /** 結果沒有警告它還要退回：給它三面圖與數字（體積對預期範圍），問哪裡不對。 */
  undoPrompt(roi: RoiPlan, last: LastLook, target: string, range: readonly [number, number] | null = null): string {
    return [
      `You asked to undo ${target} on ${roi.name} (${roi.description}). Patient: ${this.patient}`,
      `The look after it raised no leak warning. ${last.text}${range ? ` The expected volume of ${roi.name} is ${range[0]}–${range[1]} cc.` : ''}`,
      `The image shows the axial (left), coronal (middle; head at the top) and sagittal (right; head at the top, anterior on the left) planes through your last prompt with the current outline of ${roi.name} (thick line).`,
      `For each plane, say whether the outline covers something that is not ${roi.name} (which structure, where) or leaves out a large part of ${roi.name}. Confirm the undo if you can point at such a place, or if it is clearly too large or too small for ${roi.name}; a good result stays.`,
      'Reply with JSON only: {"axial": "<what is wrong, or ok>", "coronal": "<...>", "sagittal": "<...>", "undo": true|false, "why": "<a few words>"}',
    ].join('\n\n');
  }

  /** 執行後的樣子 → 給下一步的一段話（3D 範圍、警告）。 */
  private static lookText(roi: string, r: InspectResult): string {
    if (r.empty) return `${roi} is still empty.`;
    const parts = [`${roi} is ${r.volume_cc} cc`];
    if (r.slices) parts.push(`spans axial slices ${r.slices.axial[0]}–${r.slices.axial[1]}`);
    if (r.extent_mm) parts.push(`${r.extent_mm.left_right} × ${r.extent_mm.front_back} × ${r.extent_mm.head_foot} mm (left-right × front-back × head-foot)`);
    if (r.pieces && r.pieces > 1) parts.push(`in ${r.pieces} pieces`);
    const warn = r.warnings.length ? ` WARNINGS: ${r.warnings.map((w) => w.message).join('; ')}.` : ' No warnings.';
    return `${parts.join(', ')}.${warn}`;
  }

  private expectedRange(roi: RoiPlan): [number, number] | null {
    if (roi.type !== 'target') return null;
    const size = roi.sizeCm ?? (/^(gtv|tumou?r|primary)(?!.*(n|node|ln))/i.test(roi.name) ? sizeFromSummary(this.opts.summary) : null);
    if (!size) return null;
    const v = sphereCc(size);
    return [Math.round(v * 0.25 * 10) / 10, Math.round(v * 3 * 10) / 10];
  }

  private async volumeOf(structureId: string): Promise<number> {
    await this.io.exec('viewer.wait_saved', {});
    const st = await this.io.exec<{ structures: { id: string; volumeCc: number }[] }>('viewer.state', {});
    return st.structures.find((s) => s.id === structureId)?.volumeCc ?? 0;
  }

  private async checkRoi(roi: RoiState): Promise<CheckRow | null> {
    if (roi.structureId === null) return null;
    const range = this.expectedRange(roi.plan);
    const out = await this.io.exec<{ items: CheckRow[] }>('structure.checks', {
      structure_ids: [roi.structureId],
      ...(range ? { expected: { [roi.structureId]: range } } : {}),
    });
    return out.items[0] ?? null;
  }

  private static checkText(c: CheckRow): string {
    const parts: string[] = [];
    if (c.flags.includes('empty')) parts.push('the structure is empty');
    if (c.flags.includes('too_small') && c.range_cc) parts.push(`volume ${c.volume_cc} cc is below the expected ${c.range_cc[0]}–${c.range_cc[1]} cc`);
    if (c.flags.includes('too_large') && c.range_cc) parts.push(`volume ${c.volume_cc} cc is above the expected ${c.range_cc[0]}–${c.range_cc[1]} cc`);
    if (c.flags.includes('too_wide') && c.size_mm?.max_width) parts.push(`it is ${c.size_mm.width} mm wide on a typical axial slice, more than ${c.size_mm.max_width} mm: it probably includes a neighbouring organ or bone`);
    if (c.flags.includes('too_long') && c.size_mm?.max_head_foot) parts.push(`it is ${c.size_mm.head_foot} mm head to foot, more than ${c.size_mm.max_head_foot} mm: it probably leaked into another organ`);
    if (c.flags.includes('overlap')) {
      const o = c.overlaps.filter((x) => !x.expected).map((x) => `${x.name} (${x.cc} cc)`);
      parts.push(`it overlaps ${o.join(', ')}, which should not happen: you probably outlined a neighbouring structure`);
    }
    return parts.join('; ');
  }

  private async snapshots(slice: number, history: readonly HistoryItem[], withCoronal = true): Promise<{ axial: string; coronal: string | null }> {
    const marks: Mark[] = history.flatMap((h, i): Mark[] => {
      if (h.slice !== slice || h.x === undefined || h.y === undefined || !h.executed) return [];
      const undone = h.undone === true;
      const positive = h.positive !== false;
      if (h.action === 'box') return [{ x: h.x, y: h.y, x2: h.x2 ?? h.x, y2: h.y2 ?? h.y, label: String(i + 1), kind: 'box', positive, undone }];
      if ((h.action === 'lasso' || h.action === 'scribble') && h.points) return [{ x: h.x, y: h.y, points: h.points, label: String(i + 1), kind: h.action, positive, undone }];
      if (h.action === 'include' || h.action === 'exclude') return [{ x: h.x, y: h.y, label: String(i + 1), kind: h.action, undone }];
      return [];
    });
    const axial = await this.io.exec<{ image: string }>('viewer.snapshot', { orientation: 'axial', ruler: true, marks });
    if (!withCoronal) return { axial: axial.image, coronal: null };
    let coronal: string | null = null;
    try {
      coronal = (await this.io.exec<{ image: string }>('viewer.snapshot', { orientation: 'coronal', ruler: false, maxSide: 500 })).image;
    } catch {
      coronal = null; // 版面上沒有冠狀格
    }
    return { axial: axial.image, coronal };
  }

  /** 執行或退回之後：伺服器畫三面圖（通過 `at`，沒給 → 結構中心）＋3D 摘要與警告。拿不到就算了。 */
  private async look(roi: RoiState, step: number, at: readonly [number, number, number] | null, fovMm?: number): Promise<LastLook | null> {
    if (roi.structureId === null) return null;
    try {
      const r = await this.io.exec<InspectResult>('structure.inspect', { structure_id: roi.structureId, ...(at ? { world: at } : {}), ...(roi.expect ? { expect: roi.expect } : {}), ...(fovMm ? { fov_mm: fovMm } : {}) });
      return { step, image: r.image ?? null, text: ContourRunner.lookText(roi.plan.name, r), leak: r.warnings.some((w) => LEAK_WARNINGS.includes(w.code)), clean: !r.empty && r.warnings.every((w) => NOTE_WARNINGS.includes(w.code)) };
    } catch {
      return null;
    }
  }

  /** 外輪廓：結構運算從影像算（不用 nnInteractive、不問模型）。 */
  private async drawOp(roi: RoiState, name: string): Promise<void> {
    const sid = roi.structureId!;
    roi.steps = 1;
    this.view.current = { roi: roi.plan.name, step: 1, slice: null, image: null, action: null, why: 'body outline from the image', reasoning: '', seconds: 0, volumeBefore: 0, volumeAfter: null, note: 'op body' };
    this.emit();
    try {
      await this.io.exec('structure.run_op', { structure_id: sid, op: 'body' });
    } catch (err) {
      roi.status = 'failed';
      roi.note = (err as Error).message;
      await this.io.log('step', { roi: roi.plan.name, structure: name, step: 1, action: 'op', op: 'body', note: `failed: ${roi.note}` });
      return;
    }
    const volume = await this.volumeOf(sid);
    // 外輪廓要看整個身體
    const last = await this.look(roi, 1, null, 500);
    const c = await this.checkRoi(roi);
    roi.check = c;
    roi.volumeCc = c?.volume_cc ?? volume;
    roi.status = (c && !c.ok) || (last && !last.clean) ? 'check' : 'done';
    roi.note = c && !c.ok ? ContourRunner.checkText(c) : last && !last.clean ? last.text : '';
    await this.io.log('step', { roi: roi.plan.name, structure: name, step: 1, action: 'op', op: 'body', volume_after: volume, look: last?.text, check: c }, last?.image ?? null);
  }

  private async draw(roi: RoiState): Promise<void> {
    this.view.phase = 'draw';
    roi.status = 'drawing';
    this.emit();
    const name = `${sanitizeName(roi.plan.name)}${this.opts.suffix ?? '_AI'}`;
    // 模型沒涵蓋（或模型失敗）退回來畫的：結構已經建好了
    if (roi.structureId === null) roi.structureId = (await this.io.exec<{ structure_id: string }>('structure.create', { name })).structure_id;
    await this.io.exec('structure.select', { structure_id: roi.structureId });
    if (roi.plan.method === 'op') {
      await this.drawOp(roi, name);
      this.view.current = null;
      this.emit();
      return;
    }
    // 找切片
    const lp = this.locatePrompt(roi.plan);
    const lr = await this.ask(this.overview ? [this.overview] : [], lp);
    const located = (parseJson(lr.text) ?? {}) as { slice?: unknown; from?: unknown; to?: unknown };
    let slice = Math.round(Number(located.slice));
    if (!(slice >= 1 && slice <= this.view.slices)) slice = Math.round(this.view.slices / 2);
    const from = Math.round(Number(located.from));
    const to = Math.round(Number(located.to));
    const inSlices = (v: number): boolean => v >= 1 && v <= this.view.slices;
    roi.expect = inSlices(from) && inSlices(to) ? [Math.min(from, to), Math.max(from, to)] : null;
    await this.io.log('locate', { roi: roi.plan.name, structure: name, prompt: lp, text: lr.text, reasoning_chars: lr.reasoning.length, ms: lr.ms, slice, expect: roi.expect });
    await this.io.exec('viewer.goto_slice', { orientation: 'axial', slice });
    roi.slice = slice;
    this.emit();

    const history: HistoryItem[] = [];
    let volume: number | null = 0;
    let failures = 0;
    let stalled = 0;
    let prompts = 0;
    let feedback: string | null = null;
    let last: LastLook | null = null;
    // 預算算的是真的交給 nnInteractive 的提示；換片、被擋下、沒確認、退回只算回合
    const turns = this.opts.stepsPerRoi * 2;
    for (let step = 1; step <= turns; step += 1) {
      await this.io.gate();
      roi.steps = step;
      const shots = await this.snapshots(slice, history, last === null);
      const second = last?.image ?? shots.coronal;
      const left = { prompts: Math.max(0, this.opts.stepsPerRoi - prompts), turns: turns - step + 1 };
      let text = this.stepPrompt(roi.plan, slice, history, volume, last?.image ? 'look' : shots.coronal ? 'coronal' : null, last, left);
      if (feedback) text += `\n\nThe automatic check refused "done": ${feedback}. Fix it before answering "done" again.`;
      this.view.current = { roi: roi.plan.name, step, slice, image: shots.axial, action: null, why: '', reasoning: '', seconds: 0, volumeBefore: volume, volumeAfter: null, note: '' };
      this.emit();
      const r = await this.ask(second ? [shots.axial, second] : [shots.axial], text);
      const j = (parseJson(r.text) ?? {}) as Record<string, unknown>;
      const action = ACTIONS.includes(j.action as Action) ? (j.action as Action) : null;
      const why = [j.see ? `see: ${str(j.see)}` : '', str(j.why)].filter(Boolean).join(' · ');
      const entry: Record<string, unknown> = { roi: roi.plan.name, structure: name, step, slice, prompt: text, text: r.text, reasoning: r.reasoning.slice(0, 20000), reasoning_chars: r.reasoning.length, ms: r.ms, action, ...j };
      const show = (note: string, after: number | null): void => {
        this.view.current = { roi: roi.plan.name, step, slice, image: shots.axial, action, why, reasoning: r.reasoning, seconds: r.ms / 1000, volumeBefore: volume, volumeAfter: after, note, ...(typeof j.x === 'number' ? { x: j.x } : {}), ...(typeof j.y === 'number' ? { y: j.y } : {}) };
        this.emit();
      };

      if (r.runaway || action === null) {
        failures += 1;
        const note = r.runaway ? 'thinking ran away (no answer)' : 'no valid action';
        show(note, volume);
        history.push({ action: 'done', slice, volume, note: `${note}, nothing happened` });
        await this.io.log('step', { ...entry, note }, shots.axial);
        if (failures >= 2) {
          roi.status = 'failed';
          roi.note = note;
          break;
        }
        continue;
      }
      failures = 0;

      if (action === 'done') {
        const c = await this.checkRoi(roi);
        roi.check = c;
        roi.volumeCc = c?.volume_cc ?? volume;
        const leaked = last?.leak ? `the last look at ${roi.plan.name} warned: ${last.text}` : '';
        if (((c && !c.ok) || leaked) && step < turns) {
          feedback = [c && !c.ok ? ContourRunner.checkText(c) : '', leaked].filter(Boolean).join('; ');
          show(`check refused: ${feedback}`, volume);
          history.push({ action: 'done', slice, volume, note: `refused by the check: ${feedback}` });
          await this.io.log('step', { ...entry, note: 'check refused', check: c }, shots.axial);
          continue;
        }
        roi.status = c && !c.ok ? 'check' : roi.plan.type === 'target' ? 'confirm' : 'done';
        roi.note = c && !c.ok ? ContourRunner.checkText(c) : '';
        show('done', volume);
        await this.io.log('step', { ...entry, check: c }, shots.axial);
        break;
      }

      if (action === 'slice') {
        const to = Math.round(Number(j.slice));
        if (!(to >= 1 && to <= this.view.slices) || to === slice) {
          history.push({ action, slice: to, volume, note: 'invalid slice number, nothing happened' });
          show('invalid slice', volume);
        } else {
          await this.io.exec('viewer.goto_slice', { orientation: 'axial', slice: to });
          history.push({ action, slice: to, volume });
          slice = to;
          roi.slice = to;
          show(`slice ${to}`, volume);
        }
        await this.io.log('step', entry, shots.axial);
        continue;
      }

      if (action === 'undo') {
        // 一筆執行過的提示 ＝ 檢視器復原堆疊上的一筆；「to」給了就退到那一步之後
        const live = history.map((h, i) => ({ h, n: i + 1 })).filter(({ h }) => h.executed && !h.undone);
        const toStep = Number(j.to);
        const targets = Number.isFinite(toStep) && j.to !== undefined && j.to !== null ? live.filter(({ n }) => n > toStep) : live.slice(-1);
        if (targets.length === 0) {
          history.push({ action, slice, volume, note: 'NOT executed: nothing to undo' });
          show('undo', volume);
          await this.io.log('step', { ...entry, note: 'nothing to undo' }, shots.axial);
          continue;
        }
        const steps = targets.map((t) => t.n).join(', ');
        // 沒有漏出去的警告時，先用數字檢查（體積對概述的大小、寬度、長度、重疊）：圈多了就照它退，不再問
        const c = last?.clean && last.image ? await this.checkRoi(roi) : null;
        const tooMuch = c !== null && c.flags.some((f) => TOO_MUCH_FLAGS.includes(f));
        if (last?.clean && last.image && !tooMuch) {
          // 結果沒有任何警告：先問它哪裡不對，指得出來才退
          const up = this.undoPrompt(roi.plan, last, `step ${steps}`, c?.range_cc ?? this.expectedRange(roi.plan));
          const ur = await this.ask([last.image], up);
          const uj = (parseJson(ur.text) ?? {}) as Record<string, unknown>;
          const see = { axial: str(uj.axial), coronal: str(uj.coronal), sagittal: str(uj.sagittal) };
          await this.io.log('aim', { roi: roi.plan.name, structure: name, step, action: 'undo', prompt: up, text: ur.text, ms: ur.ms, see, confirm: uj.undo === true }, last.image);
          if (uj.undo !== true) {
            const reason = str(uj.why) || 'not confirmed';
            history.push({ action, slice, volume, note: `NOT executed: the result has no leak warnings and you did not point at a mistake (${reason}); step ${steps} kept` });
            show(`undo not confirmed: ${reason}`, volume);
            await this.io.log('step', { ...entry, note: 'undo not confirmed' }, shots.axial);
            continue;
          }
        }
        try {
          for (let k = 0; k < targets.length; k += 1) await this.io.exec('structure.undo', {});
          for (const t of targets) t.h.undone = true;
          volume = await this.volumeOf(roi.structureId);
          roi.volumeCc = volume;
          history.push({ action, slice, volume, note: `undid step ${steps}${tooMuch && c ? ` (${ContourRunner.checkText(c)})` : ''}` });
          last = await this.look(roi, step, null);
        } catch (err) {
          history.push({ action, slice, volume, note: `NOT executed: ${(err as Error).message}` });
        }
        show('undo', volume);
        await this.io.log('step', { ...entry, undone: targets.map((t) => t.n) }, shots.axial);
        continue;
      }

      // 提示：點、框、套索、塗抹
      const inRange = (v: number): boolean => Number.isFinite(v) && v >= 0 && v <= 1000;
      const isPath = action === 'lasso' || action === 'scribble';
      const pathPts: [number, number][] = isPath && Array.isArray(j.points) ? (j.points as unknown[]).slice(0, MAX_PATH).flatMap((q) => (Array.isArray(q) && inRange(Number(q[0])) && inRange(Number(q[1])) ? [[Math.round(Number(q[0])), Math.round(Number(q[1]))] as [number, number]] : [])) : [];
      const cx = isPath && pathPts.length ? Math.round(pathPts.reduce((a2, q) => a2 + q[0], 0) / pathPts.length) : Number(j.x);
      const cy = isPath && pathPts.length ? Math.round(pathPts.reduce((a2, q) => a2 + q[1], 0) / pathPts.length) : Number(j.y);
      const x2 = Number(j.x2);
      const y2 = Number(j.y2);
      const bad = isPath
        ? pathPts.length < (action === 'lasso' ? 3 : 2)
        : !inRange(cx) || !inRange(cy) || (action === 'box' && (!inRange(x2) || !inRange(y2) || Math.abs(x2 - cx) < 5 || Math.abs(y2 - cy) < 5));
      if (bad) {
        failures += 1;
        history.push({ action, slice, volume, note: isPath ? `NOT executed: a ${action} needs ${action === 'lasso' ? 'at least 3' : 'at least 2'} points with x, y in 0–1000` : 'NOT executed: coordinates missing or outside 0–1000' });
        show('bad coordinates', volume);
        await this.io.log('step', { ...entry, note: 'bad coordinates' }, shots.axial);
        if (failures >= 2) {
          roi.status = 'failed';
          roi.note = 'no valid coordinates';
          break;
        }
        continue;
      }
      const positive = action === 'exclude' ? false : action === 'include' ? true : j.positive !== false;
      const point = { x: Math.round(cx), y: Math.round(cy), ...(action === 'box' ? { x2: Math.round(x2), y2: Math.round(y2) } : {}), ...(isPath ? { points: pathPts } : {}), ...(action === 'include' || action === 'exclude' ? {} : { positive }) };
      if (prompts >= this.opts.stepsPerRoi) {
        history.push({ action, ...point, slice, volume, note: `NOT executed: no prompts left (${prompts} used); undo or answer "done"` });
        show('no prompts left', volume);
        await this.io.log('step', { ...entry, note: 'no prompts left' }, shots.axial);
        continue;
      }
      const pointLike = (a2: Action): boolean => a2 === 'include' || a2 === 'exclude';
      const dup = history.find((h) => h.slice === slice && h.x !== undefined && h.y !== undefined && pointLike(h.action) === pointLike(action) && (pointLike(action) || h.action === action) && samePlace(h, point));
      if (dup) {
        history.push({ action, ...point, slice, volume, note: 'NOT executed: same place as an earlier prompt' });
        show('duplicate, not executed', volume);
        await this.io.log('step', { ...entry, note: 'duplicate' }, shots.axial);
        continue;
      }
      const toWorld = async (x: number, y: number): Promise<[number, number, number]> => (await this.io.exec<{ world: [number, number, number] }>('viewer.point', { orientation: 'axial', x, y })).world;
      const p = isPath ? await toWorld(pathPts[0]![0], pathPts[0]![1]) : await toWorld(cx, cy);
      const q = action === 'box' ? await toWorld(x2, y2) : null;
      const path: [number, number, number][] = [];
      if (isPath) for (const [x, y] of pathPts) path.push(await toWorld(x, y));
      // 先瞄準：伺服器擋下明顯錯的；其餘給它三個面通過落點的圖，確認了才執行
      const aimed = await this.io.exec<AimResult>('structure.aim', { structure_id: roi.structureId, world: p, ...(q ? { world2: q } : {}), ...(isPath ? { shape: action, path } : {}), positive });
      const at = aimed.center ?? p;
      if (aimed.blocks.length > 0) {
        const why2 = aimed.blocks.map((b) => b.message).join('; ');
        history.push({ action, ...point, slice, volume, note: `NOT executed: refused, ${why2}` });
        show(`refused: ${why2}`, volume);
        await this.io.log('aim', { roi: roi.plan.name, structure: name, step, action, ...point, slice, blocks: aimed.blocks.map((b) => b.code), world: at }, aimed.image);
        continue;
      }
      const ap = this.aimPrompt(roi.plan, action, aimed, positive);
      this.view.current = { ...this.view.current, image: aimed.image, action, why, note: 'aiming' };
      this.emit();
      const ar = await this.ask([aimed.image], ap);
      const aj = (parseJson(ar.text) ?? {}) as Record<string, unknown>;
      const see = { axial: str(aj.axial), coronal: str(aj.coronal), sagittal: str(aj.sagittal) };
      await this.io.log('aim', { roi: roi.plan.name, structure: name, step, action, ...point, slice, prompt: ap, text: ar.text, ms: ar.ms, see, confirm: aj.confirm === true, warnings: aimed.warnings.map((w) => w.code), world: at }, aimed.image);
      if (aj.confirm !== true) {
        const reason = str(aj.why) || (ar.runaway ? 'thinking ran away' : 'not confirmed');
        history.push({ action, ...point, slice, volume, note: `NOT executed: you did not confirm the aim (${reason})` });
        show(`aim not confirmed: ${reason}`, volume);
        continue;
      }
      try {
        if (q) {
          await this.io.exec('nninteractive.box', { structure_id: roi.structureId, corners: [p, q], positive });
        } else if (isPath) {
          await this.io.exec(`nninteractive.${action}`, { structure_id: roi.structureId, points: path, positive });
        } else {
          await this.io.exec('nninteractive.point', { structure_id: roi.structureId, world: p, positive });
        }
      } catch (err) {
        history.push({ action, ...point, slice, volume, note: `NOT executed: ${(err as Error).message}` });
        show(`failed: ${(err as Error).message}`, volume);
        await this.io.log('step', { ...entry, note: `failed: ${(err as Error).message}` }, shots.axial);
        failures += 1;
        if (failures >= 2) {
          roi.status = 'failed';
          roi.note = (err as Error).message;
          break;
        }
        continue;
      }
      prompts += 1;
      await this.io.exec('viewer.crosshair', { world: at }).catch(() => undefined);
      const before = volume;
      volume = await this.volumeOf(roi.structureId);
      roi.volumeCc = volume;
      history.push({ action, ...point, slice, volume, executed: true });
      last = await this.look(roi, step, at);
      feedback = null;
      // 連續三下幾乎沒變（< 1%）＝ 在原地打轉：停下這個 ROI，交給人
      stalled = Math.abs(volume - (before ?? 0)) <= 0.01 * Math.max(1, volume) ? stalled + 1 : 0;
      if (stalled >= 3) {
        show('no progress', volume);
        await this.io.log('step', { ...entry, world: at, volume_before: before, volume_after: volume, note: 'no progress in 3 prompts' }, shots.axial);
        roi.note = 'no progress in 3 prompts';
        break;
      }
      show(`${before ?? 0} → ${volume} cc`, volume);
      await this.io.log('step', { ...entry, world: at, see, volume_before: before, volume_after: volume, look: last?.text }, shots.axial);
    }
    if (roi.status === 'drawing') {
      const c = await this.checkRoi(roi);
      roi.check = c;
      roi.volumeCc = c?.volume_cc ?? volume;
      roi.status = c && !c.ok ? 'check' : roi.plan.type === 'target' ? 'confirm' : 'check';
      roi.note = c && !c.ok ? ContourRunner.checkText(c) : roi.note || 'step limit';
    }
    this.view.current = null;
    this.emit();
  }

  // ── 5. 推得 ─────────────────────────────────────────────────────────────

  /** 計畫裡「推得」的結構：畫完之後從畫好的結構用布林、外擴／內縮、開／閉運算做出來（新的 `_AI` 結構，跟畫的一樣標記、可以復原）。 */
  private async deriveAll(): Promise<void> {
    const todo = [...this.view.derived];
    for (const plan of todo) {
      await this.io.gate();
      const roi = this.roiState(plan);
      this.view.rois.push(roi);
      this.view.derived = this.view.derived.filter((d) => d !== plan);
      await this.derive(roi);
      this.view.current = null;
      this.emit();
    }
  }

  derivePrompt(roi: RoiPlan, sources: readonly RoiState[]): string {
    const rows = sources.map((r) => `${r.plan.name}: ${r.plan.type}, ${r.volumeCc ?? '?'} cc, ${r.status === 'confirm' ? 'waiting for the physician to confirm' : r.status}`).join('\n');
    return [
      `Patient: ${this.patient}`,
      `Build ${roi.name} (${roi.description}) from structures already drawn on this CT:`,
      rows || '(none)',
      'Give the steps as structure operations. "union", "intersect" and "subtract" take "structures" (names from the list above; subtract removes their union). "expand" and "shrink" take "mm" (all directions) and optionally "right", "left", "anterior", "posterior", "superior", "inferior" in mm (the patient\'s directions) where the margin differs. "open" and "close" take a ball the same way ("mm" for its radius in all directions, optionally per direction): "close" fills dents and gaps and joins nearby pieces, "open" removes thin bits and small protrusions. The first step must be a union of the structures to start from (one structure is fine). Examples: Lungs = [{"op":"union","structures":["Lung_L","Lung_R"]}]; PTV = [{"op":"union","structures":["CTV"]},{"op":"expand","mm":5,"superior":7,"inferior":7}]; Lungs-GTV = [{"op":"union","structures":["Lung_L","Lung_R"]},{"op":"subtract","structures":["GTV"]}]; a smoothed PTV = [{"op":"union","structures":["CTV"]},{"op":"expand","mm":5},{"op":"close","mm":5}]. Use margins and operations from the summary if it gives them.',
      'Build it even from a structure that is waiting for the physician to confirm: what you build from it waits for the same confirmation and is rebuilt if it changes.',
      'If it cannot be built from these structures (one it needs is not in the list), reply with no steps and say why.',
      `Give the steps for ${roi.name} only. Reply with JSON only: {"steps": [...], "why": "<a few words>"}`,
    ].join('\n\n');
  }

  private async derive(roi: RoiState): Promise<void> {
    this.view.phase = 'draw';
    roi.status = 'drawing';
    this.emit();
    const sources = this.view.rois.filter((r) => r !== roi && r.structureId !== null && ['done', 'check', 'confirm'].includes(r.status) && (r.volumeCc ?? 0) > 0);
    const text = this.derivePrompt(roi.plan, sources);
    const ids = new Map(sources.map((x) => [x.plan.name, x.structureId!]));
    const attempt = async (prompt: string) => {
      const reply = await this.ask([], prompt);
      const raw = recipeFor(parseJson(reply.text), roi.plan.name);
      return { reply, raw, recipe: parseRecipe(raw, ids) };
    };
    let a = await attempt(text);
    const gaveSteps = (raw: unknown): boolean => Array.isArray((raw as { steps?: unknown } | null)?.steps) && ((raw as { steps: unknown[] }).steps.length > 0);
    // 給了步驟但用不了（格式錯、名稱不對）：把原因告訴它、再問一次；它說做不出來（沒有步驟）就不再問
    if ('error' in a.recipe && gaveSteps(a.raw)) a = await attempt(`${text}\n\nYour previous reply could not be used: ${a.recipe.error}. Reply again with the steps for ${roi.plan.name} only.`);
    const { reply: r, raw, recipe } = a;
    const fail = async (note: string): Promise<void> => {
      roi.status = 'failed';
      roi.note = note;
      await this.io.log('step', { roi: roi.plan.name, action: 'derive', prompt: text, text: r.text, ms: r.ms, note });
    };
    if ('error' in recipe) {
      // 它說做不出來 → 它的理由；給了步驟卻用不了 → 用不了的原因（它的 why 是在說配方，不是失敗的原因）
      await fail(`not derived: ${(!gaveSteps(raw) && str((raw as { why?: unknown } | null)?.why)) || recipe.error}`);
      return;
    }
    const how = recipeText(recipe.steps);
    roi.steps = recipe.steps.length;
    this.view.current = { roi: roi.plan.name, step: 1, slice: null, image: null, action: null, why: how, reasoning: r.reasoning, seconds: r.ms / 1000, volumeBefore: 0, volumeAfter: null, note: 'derive' };
    this.emit();
    const name = `${sanitizeName(roi.plan.name)}${this.opts.suffix ?? '_AI'}`;
    const created = await this.io.exec<{ structure_id: string }>('structure.create', { name });
    roi.structureId = created.structure_id;
    await this.io.exec('structure.select', { structure_id: roi.structureId });
    try {
      for (const [i, step] of recipe.steps.entries()) {
        const { op, params } = recipeOp(step, recipe.ids[i]!);
        await this.io.exec('structure.run_op', { structure_id: roi.structureId, op, params });
      }
    } catch (err) {
      await fail(`${how}: ${(err as Error).message}`);
      return;
    }
    const volume = await this.volumeOf(roi.structureId);
    const c = await this.checkRoi(roi);
    roi.check = c;
    roi.volumeCc = c?.volume_cc ?? volume;
    // 從還沒確認的目標做出來的（PTV ← GTV）跟目標一樣等人確認；目標改了要重做
    const unconfirmed = recipe.steps.flatMap((s) => ('structures' in s ? s.structures : [])).filter((n) => sources.some((x) => x.plan.name === n && x.status === 'confirm'));
    roi.status = c && !c.ok ? 'check' : roi.plan.type === 'target' || unconfirmed.length ? 'confirm' : 'done';
    roi.note = [how, c && !c.ok ? ContourRunner.checkText(c) : '', unconfirmed.length ? `from ${unconfirmed.join(', ')} before it is confirmed: rebuild if it changes` : ''].filter(Boolean).join('; ');
    this.view.current = { ...this.view.current, volumeAfter: volume };
    await this.io.log('step', { roi: roi.plan.name, structure: name, action: 'derive', prompt: text, text: r.text, ms: r.ms, recipe: recipe.steps, how, volume_after: volume, check: c });
  }

  // ── 6. 交代 ─────────────────────────────────────────────────────────────

  private localReport(): Report {
    return {
      reliable: this.view.rois.filter((r) => r.status === 'done').map((r) => r.plan.name),
      check: this.view.rois.filter((r) => ['check', 'failed', 'confirm'].includes(r.status)).map((r) => ({ name: r.plan.name, reason: r.note || r.status })),
      todo: [...this.view.rois.filter((r) => r.status === 'waiting').map((r) => r.plan.name), ...this.view.derived.map((d) => d.name)],
    };
  }

  private async report(): Promise<void> {
    this.view.phase = 'report';
    this.emit();
    const rows = this.view.rois
      .filter((r) => r.status !== 'skipped')
      .map((r) => `${r.plan.name}: ${r.status}${r.note ? ` (${r.note})` : ''}, ${r.steps} steps, final volume ${r.volumeCc ?? '?'} cc`)
      .join('\n');
    const text = [
      `You outlined these structures for this patient (${this.patient}):`,
      rows || '(none)',
      `Derived structures were built from the drawn ones with boolean, margin and opening/closing operations (the recipe is in the parentheses); those built from a target are waiting for the physician to confirm it. Derived structures not built: ${this.view.derived.map((d) => d.name).join(', ') || 'none'}.`,
      'Structures computed by a structure operation from the image (such as the body outline) take one step; that alone is not a reason to doubt them.',
      'Write a short hand-over note for the radiation oncologist: which structures look reliable, which need checking or redrawing and why (use the volumes, the automatic checks and how each one ended), and what is still to be done.',
      'Reply with JSON only: {"reliable": ["..."], "check": [{"name": "...", "reason": "..."}], "todo": ["..."]}',
    ].join('\n\n');
    let report = this.localReport();
    try {
      const r = await this.ask([], text);
      const j = parseJson(r.text) as Partial<Report> | null;
      if (j && (Array.isArray(j.reliable) || Array.isArray(j.check) || Array.isArray(j.todo))) {
        report = {
          reliable: (j.reliable ?? []).map(String),
          check: (j.check ?? []).map((c) => ({ name: str((c as { name?: unknown }).name), reason: str((c as { reason?: unknown }).reason) })),
          todo: (j.todo ?? []).map(String),
        };
      }
      await this.io.log('report', { prompt: text, text: r.text, reasoning_chars: r.reasoning.length, ms: r.ms, report });
    } catch (err) {
      if (err instanceof RunStopped) throw err;
      await this.io.log('report', { prompt: text, error: (err as Error).message, report });
    }
    this.view.report = report;
    this.emit();
  }

  // ── 7. 計畫 ─────────────────────────────────────────────────────────────

  prescriptionPrompt(targets: readonly RoiState[]): string {
    const rows = targets.map((r) => `${r.plan.name}: ${r.plan.description || r.plan.type}, ${r.volumeCc ?? '?'} cc`).join('\n');
    return [
      `Patient summary from the radiation oncologist: ${this.patient}`,
      `Planning target volumes drawn on this CT:\n${rows}`,
      'Prescribe this course as a radiation oncologist would for this diagnosis, stage and intent (use the dose in the summary if it gives one): the total dose of the whole course in Gy for each planning target (a lower dose for an elective target if there is one), the number of fractions, and the technique ("vmat" unless IMRT with fixed beams is clearly better). Say briefly why (the usual regimen or trial it follows).',
      'Reply with JSON only: {"prescription": [{"name": "<target name from the list>", "dose_gy": <total Gy>}], "fractions": <number>, "technique": "vmat"|"imrt", "why": "<a few words>"}',
    ].join('\n\n');
  }

  /**
   * 圈完接著做計畫：先關掉 nnInteractive（放顯存）→ 模型依概述定處方（醫療決定 → 標「等醫師確認」，不擋流程）
   * → 照部位套條件模板（伺服器對結構名）→ 存成條件組 → 最佳化（伺服器的工作，幾分鐘到十幾分鐘；等的時候照樣能
   * 暫停、停止）→ 挑候選、載入劑量、評估。
   * 每一步都經指令（權限照管理設定），伺服器把條件組、工作、載入的劑量記成這次執行的，「復原」一起收掉。
   */
  private async planAll(): Promise<void> {
    this.view.phase = 'planning';
    const pv: PlanningView = { stage: 'rx', prescription: null, why: '', template: null, goals: 0, unmatched: [], goalsetItemId: null, jobId: null, percent: 0, candidate: null, seriesId: null, constraints: null, objectives: null, notMet: [], note: '' };
    this.view.planning = pv;
    this.emit();
    const fail = async (note: string): Promise<void> => {
      pv.stage = 'failed';
      pv.note = note;
      await this.io.log('planning', { stage: 'failed', note });
    };
    try {
      // 圈完就用不到 nnInteractive：先關掉這次的 session、放掉顯存（最佳化與 Monte Carlo 要用；外掛閒置要 10 分鐘才放）
      if (this.io.hasCommand('nninteractive.close')) await this.io.exec('nninteractive.close', {}).catch(() => undefined);
      const ctx = await this.io.exec<{ structures: { structure_id: string; name: string; target: string | null }[] }>('planning.context', {});
      const ptvIds = new Set(ctx.structures.filter((s) => s.target === 'PTV').map((s) => s.structure_id));
      const targets = this.view.rois.filter((r) => r.structureId !== null && ptvIds.has(r.structureId) && (r.volumeCc ?? 0) > 0);
      if (targets.length === 0) {
        await fail('no PTV was built in this run: nothing to prescribe to');
        return;
      }
      await this.io.gate();
      const text = this.prescriptionPrompt(targets);
      const r = await this.ask([], text);
      const rx = parsePrescription(parseJson(r.text), new Map(targets.map((t) => [t.plan.name, t.structureId!])));
      await this.io.log('planning', { stage: 'rx', prompt: text, text: r.text, ms: r.ms, rx });
      if ('error' in rx) {
        await fail(`no prescription: ${rx.error}`);
        return;
      }
      pv.prescription = prescriptionText(rx);
      pv.why = rx.why;
      if (rx.ignored.length) pv.ignored = [...rx.ignored];
      pv.stage = 'goals';
      this.emit();

      const prescription = rx.targets.map((x) => ({ structure_id: x.structureId, dose_gy: x.doseGy }));
      pv.template = templateFor(this.opts.standard?.site, rx.fractions);
      const suggested = await this.io.exec<{ goals: unknown[]; unmatched: string[]; problems: string[] }>('planning.suggest', { template_id: pv.template, prescription, fractions: rx.fractions });
      pv.goals = suggested.goals.length;
      pv.unmatched = suggested.unmatched;
      const saved = await this.io.exec<{ item_id: string }>('planning.save_goals', { name: `Agent: ${pv.prescription}`, prescription, fractions: rx.fractions, goals: suggested.goals, template_id: pv.template });
      pv.goalsetItemId = saved.item_id;
      await this.io.log('planning', { stage: 'goals', template: pv.template, goals: pv.goals, unmatched: pv.unmatched, problems: suggested.problems, item_id: saved.item_id });
      await this.io.gate();

      pv.stage = 'optimize';
      this.emit();
      const job = await this.io.exec<{ job_id: string }>('planning.optimize', { goalset_item_id: saved.item_id, technique: rx.technique, name: `Agent ${pv.prescription}` });
      pv.jobId = job.job_id;
      await this.io.log('planning', { stage: 'optimize', job_id: job.job_id, technique: rx.technique });
      const until = Date.now() + (this.opts.planMinutes ?? 90) * 60_000;
      type Line = { status: string; percent: number; error: string | null; best: string | null; candidates: { candidate_id: string; label: string; constraints: string; objectives: string; not_met: string[]; dose_scale?: string }[] };
      let j: Line;
      for (;;) {
        await this.io.gate();
        j = await this.io.exec<Line>('planning.wait', { job_id: job.job_id, seconds: 30 });
        pv.percent = j.percent;
        this.emit();
        if (j.status !== 'queued' && j.status !== 'running') break;
        if (Date.now() > until) {
          await fail(`optimization still running after ${this.opts.planMinutes ?? 90} min (job ${job.job_id}): check it in the Inverse planning panel`);
          return;
        }
      }
      if (j.status !== 'done' || !j.best) {
        // 做完了卻沒有可以載入的：候選的劑量規模不對（條件的單位或數值錯了）
        const off = j.candidates.find((c) => c.dose_scale)?.dose_scale;
        await fail(j.status === 'done' && off ? `no candidate to load: ${off}` : `optimization ${j.status}${j.error ? `: ${j.error}` : ''}`);
        return;
      }

      pv.stage = 'evaluate';
      this.emit();
      const best = j.candidates.find((c) => c.candidate_id === j.best)!;
      const loaded = await this.io.exec<{ series_id: string; label: string }>('planning.load_candidate', { job_id: job.job_id, candidate_id: best.candidate_id });
      pv.seriesId = loaded.series_id;
      pv.candidate = `${best.label} (${best.candidate_id})`;
      const ev = await this.io.exec<{ goals: { goal: string; value: number | null; status: string }[] }>('planning.evaluate', { series_id: loaded.series_id, goalset_item_id: saved.item_id });
      const tally = (rows: typeof ev.goals): string => `${rows.filter((g) => g.status === 'pass').length} met, ${rows.filter((g) => g.status !== 'pass').length} not met`;
      pv.constraints = tally(ev.goals.filter((g) => g.goal.endsWith('(constraint)')));
      pv.objectives = tally(ev.goals.filter((g) => !g.goal.endsWith('(constraint)')));
      pv.notMet = ev.goals.filter((g) => g.status !== 'pass').map((g) => `${g.goal}${g.value !== null ? `: ${Math.round(g.value * 10) / 10}` : ''}`);
      pv.stage = 'done';
      await this.io.log('planning', { stage: 'done', job_id: job.job_id, candidate: best, series_id: loaded.series_id, evaluation: ev.goals });
    } catch (err) {
      if (err instanceof RunStopped || err instanceof BudgetExceeded) throw err;
      await fail((err as Error).message);
    } finally {
      this.addPlanToReport(pv);
      this.emit();
    }
  }

  /** 交代加上計畫：處方等醫師確認；計畫要物理師看（demo 機型、研究用）；沒做完的寫在待辦。 */
  private addPlanToReport(pv: PlanningView): void {
    const base = this.view.report ?? this.localReport();
    const check = [...base.check];
    const todo = [...base.todo];
    if (pv.prescription) {
      const left = pv.ignored?.length ? `; also gave ${pv.ignored.join(', ')}, not a planning target: left out` : '';
      check.push({ name: `Prescription ${pv.prescription}`, reason: `chosen by the agent from the summary (${pv.why || 'no reason given'})${left}: the physician confirms it` });
    }
    if (pv.stage === 'done') {
      const fails = pv.notMet.length ? `; not met: ${pv.notMet.slice(0, 6).join('; ')}` : '';
      check.push({ name: `Plan ${pv.candidate}`, reason: `goals: constraints ${pv.constraints}, objectives ${pv.objectives}${fails}. Research plan on a demo beam model, not for treatment: a physicist reviews it` });
    } else {
      todo.push(`Plan not finished (${pv.stage === 'failed' ? pv.note : pv.stage})`);
    }
    if (pv.unmatched.length) todo.push(`Template goals with no structure: ${pv.unmatched.join(', ')}`);
    this.view.report = { reliable: base.reliable, check, todo };
  }
}
