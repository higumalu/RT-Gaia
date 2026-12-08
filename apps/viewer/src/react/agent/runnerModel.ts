/** agent 流程用到的純函式（`tests/agent-runner.test.ts`）。 */

/** 從 `start`（一個 `{`）起括號配對到結束的那一段（字串裡的括號不算）；配不完 → null。 */
function balanced(t: string, start: number): string | null {
  let depth = 0;
  let inString = false;
  for (let i = start; i < t.length; i += 1) {
    const c = t[i];
    if (inString) {
      if (c === '\\') i += 1;
      else if (c === '"') inString = false;
    } else if (c === '"') inString = true;
    else if (c === '{') depth += 1;
    else if (c === '}') {
      depth -= 1;
      if (depth === 0) return t.slice(start, i + 1);
    }
  }
  return null;
}

/**
 * 回答裡的 JSON：先試第一個 `{` 到最後一個 `}`，再試第一個 `{` 起括號配對的那一段（模型多打一個 `}` 也讀得到），
 * 再退回最後一個不巢狀的物件；都不是 → null。
 */
export function parseJson(text: string): unknown {
  const t = String(text);
  const a = t.indexOf('{');
  const b = t.lastIndexOf('}');
  if (a >= 0 && b > a) {
    try {
      return JSON.parse(t.slice(a, b + 1));
    } catch {
      /* 往下 */
    }
    const first = balanced(t, a);
    if (first !== null) {
      try {
        return JSON.parse(first);
      } catch {
        /* 往下 */
      }
    }
  }
  for (const m of [...t.matchAll(/\{[^{}]*\}/g)].reverse()) {
    try {
      return JSON.parse(m[0]);
    } catch {
      /* 下一個 */
    }
  }
  return null;
}

/** ROI 名稱 → 結構名稱可用的字（英數、底線、加減號；其他換底線）。 */
export function sanitizeName(name: string): string {
  return (
    String(name)
      .trim()
      .replace(/[^A-Za-z0-9_+-]/g, '_')
      .replace(/_+/g, '_')
      .replace(/^_|_$/g, '') || 'ROI'
  );
}

/** 概述裡第一個「N cm／N 公分／N mm」的大小（公分）；沒有 → null。 */
export function sizeFromSummary(summary: string): number | null {
  const m = /(\d+(?:\.\d+)?)\s*(cm|公分|mm|毫米)/i.exec(summary);
  if (!m) return null;
  const v = Number(m[1]);
  if (!(v > 0)) return null;
  return /mm|毫米/i.test(m[2]!) ? v / 10 : v;
}

/** 直徑 `d` 公分的球體積（cc）。 */
export function sphereCc(d: number): number {
  return (4 / 3) * Math.PI * (d / 2) ** 3;
}

/** 模型回的任意值 → 字串（物件用 JSON，不會變成 `[object Object]`）。 */
export function text(v: unknown): string {
  if (v === null || v === undefined) return '';
  if (typeof v === 'string') return v;
  if (typeof v === 'number' || typeof v === 'boolean') return String(v);
  return JSON.stringify(v);
}

/** 標準 OAR 清單的一項（伺服器依概述看出的部位，`standard_rois`）。 */
export interface StandardRoi {
  readonly name: string;
  readonly type: 'target' | 'oar';
  readonly method: 'draw' | 'derived' | 'op' | 'model';
  readonly description: string;
}

interface PlanLike {
  readonly name: string;
  readonly type: 'target' | 'oar';
  readonly method: 'draw' | 'derived' | 'op' | 'model';
  readonly description: string;
  readonly why: string;
  readonly sizeCm?: number | null;
}

const ROI_ALIASES: Record<string, string> = {
  body: 'external',
  skin: 'external',
  outline: 'external',
  patient: 'external',
  lung: 'lungs',
  lungtotal: 'lungs',
  lungsboth: 'lungs',
  lungboth: 'lungs',
  bilaterallungs: 'lungs',
  leftlung: 'lungl',
  lunglt: 'lungl',
  lungleft: 'lungl',
  rightlung: 'lungr',
  lungrt: 'lungr',
  lungright: 'lungr',
  cord: 'spinalcord',
  oesophagus: 'esophagus',
};

/** 比對 ROI 名稱用：小寫、只留英數、去掉 `_AI`。 */
export function roiKey(name: string): string {
  const k = String(name)
    .toLowerCase()
    .replace(/[_-]ai$/, '')
    .replace(/[^a-z0-9]/g, '');
  return ROI_ALIASES[k] ?? k;
}

/**
 * 模型列的計畫 ＋ 這個部位的標準 OAR：缺的補上；標準清單把雙肺拆成左右肺時，模型列的「雙肺」改成推得的；
 * 外輪廓改用運算畫、排最前面（最快，之後的檢查也用得到）。
 */
export function withStandard<T extends PlanLike>(plans: readonly T[], standard: readonly StandardRoi[] | null | undefined, why: string): PlanLike[] {
  const out: PlanLike[] = plans.map((p) => ({ ...p }));
  if (!standard || standard.length === 0) return out;
  const want = new Map(standard.map((s) => [roiKey(s.name), s]));
  const split = want.has('lungl') && want.has('lungr');
  for (const [i, p] of out.entries()) {
    const k = roiKey(p.name);
    if (k === 'external' && p.method !== 'op') out[i] = { ...p, method: 'op' };
    if (split && k === 'lungs' && p.method !== 'derived') out[i] = { ...p, method: 'derived', description: 'Lung_L + Lung_R' };
  }
  const have = new Set(out.map((p) => roiKey(p.name)));
  for (const s of standard) {
    if (have.has(roiKey(s.name))) continue;
    out.push({ name: s.name, type: s.type, method: s.method, description: s.description, why });
    have.add(roiKey(s.name));
  }
  return [...out.filter((p) => p.method === 'op'), ...out.filter((p) => p.method !== 'op')];
}

/** 推得的結構的一步：從別的結構合起來（布林）、外擴／內縮，或開／閉運算（球的半徑；mm、六個方向都可以各自不同）。 */
export type RecipeStep =
  | { readonly op: 'union' | 'intersect' | 'subtract'; readonly structures: readonly string[] }
  | { readonly op: 'expand' | 'shrink' | 'open' | 'close'; readonly mm: number; readonly directions: Readonly<Partial<Record<Direction, number>>> };

export type Direction = 'right' | 'left' | 'anterior' | 'posterior' | 'superior' | 'inferior';
export const DIRECTIONS: readonly Direction[] = ['right', 'left', 'anterior', 'posterior', 'superior', 'inferior'];
const MAX_MARGIN_MM = 100;

/**
 * 模型給的配方 → 驗過的步驟（名稱換成 structure_id）；不行就回原因。
 * `names`：已經畫好、可以當來源的結構（名稱 → id；比對不分大小寫、可省略 `_AI`）。第一步要是 union（把來源放進空的新結構）。
 */
/**
 * 模型有時一次把好幾個推得結構的配方都寫出來（`{"steps": [{"structure": "GTV", "ops": [...]}, …]}`）：挑出這個結構的那一份，
 * 換成一般的 `{"steps": [...]}`。不是這種格式、或裡面沒有這個結構，原樣回傳（交給 `parseRecipe` 報錯）。
 */
export function recipeFor(raw: unknown, name: string): unknown {
  const steps = (raw as { steps?: unknown } | null)?.steps;
  if (!Array.isArray(steps) || steps.length === 0) return raw;
  const nested = steps.every((x) => x && typeof x === 'object' && Array.isArray((x as { ops?: unknown }).ops));
  if (!nested) return raw;
  const mine = (steps as { structure?: unknown; name?: unknown; ops: unknown[] }[]).find((x) => roiKey(text(x.structure ?? x.name)) === roiKey(name));
  return mine ? { ...(raw as object), steps: mine.ops } : raw;
}

export function parseRecipe(raw: unknown, names: ReadonlyMap<string, string>): { steps: RecipeStep[]; ids: string[][] } | { error: string } {
  const steps = (raw as { steps?: unknown } | null)?.steps;
  if (!Array.isArray(steps) || steps.length === 0) return { error: 'no steps' };
  const byKey = new Map([...names].map(([n, id]) => [roiKey(n), id]));
  const out: RecipeStep[] = [];
  const ids: string[][] = [];
  for (const [i, s] of (steps as Record<string, unknown>[]).entries()) {
    const op = s?.op;
    if (op === 'union' || op === 'intersect' || op === 'subtract') {
      const list = Array.isArray(s.structures) ? s.structures.map(String) : [];
      const found = list.map((n) => byKey.get(roiKey(n)));
      const missing = list.filter((_, k) => found[k] === undefined);
      if (list.length === 0) return { error: `step ${i + 1}: no structures` };
      if (missing.length) return { error: `step ${i + 1}: ${missing.join(', ')} is not among the drawn structures` };
      out.push({ op, structures: list });
      ids.push(found as string[]);
    } else if (op === 'expand' || op === 'shrink' || op === 'open' || op === 'close') {
      const mm = Number(s.mm ?? 0);
      const directions: Partial<Record<Direction, number>> = {};
      for (const d of DIRECTIONS) if (s[d] !== undefined && s[d] !== null) directions[d] = Number(s[d]);
      const all = [mm, ...Object.values(directions)];
      if (all.some((v) => !(v >= 0 && v <= MAX_MARGIN_MM))) return { error: `step ${i + 1}: margins must be 0–${MAX_MARGIN_MM} mm` };
      if (!all.some((v) => v > 0)) return { error: `step ${i + 1}: ${op === 'open' || op === 'close' ? 'radius' : 'margin'} of 0 mm` };
      out.push({ op, mm, directions });
      ids.push([]);
    } else return { error: `step ${i + 1}: unknown op ${String(op)}` };
    if (i === 0 && op !== 'union') return { error: 'the first step must be a union of the structures to start from' };
  }
  return { steps: out, ids };
}

/** 一步 → `structure.run_op` 的 op 與參數。 */
export function recipeOp(step: RecipeStep, ids: readonly string[]): { op: string; params: Record<string, unknown> } {
  if (step.op === 'open' || step.op === 'close') {
    const params: Record<string, unknown> = { radius_mm: step.mm };
    for (const [d, v] of Object.entries(step.directions)) params[`${d}_mm`] = v;
    return { op: step.op, params };
  }
  if (step.op === 'expand' || step.op === 'shrink') {
    const params: Record<string, unknown> = { mode: step.op, margin_mm: step.mm };
    for (const [d, v] of Object.entries(step.directions)) params[`${d}_mm`] = v;
    return { op: 'margin', params };
  }
  return { op: 'boolean', params: { mode: step.op, other_structure_ids: [...ids] } };
}

/** 給人看的配方：`Lung_L ∪ Lung_R`、`CTV, expand 5 mm (inferior 10)`、`…, close 5 mm`。 */
export function recipeText(steps: readonly RecipeStep[]): string {
  const sym = { union: ' ∪ ', intersect: ' ∩ ', subtract: ' − ' } as const;
  return steps
    .map((s, i) => {
      if (!('structures' in s)) {
        const extra = Object.entries(s.directions).map(([d, v]) => `${d} ${v}`);
        return `${s.op} ${s.mm} mm${extra.length ? ` (${extra.join(', ')})` : ''}`;
      }
      return i === 0 ? s.structures.join(sym.union) : `${sym[s.op].trim()} ${s.structures.join(', ')}`;
    })
    .join(', ');
}

/** 自動圈選模型涵蓋的 OAR（開執行時伺服器回的 `model_rois`）改用模型畫；目標、推得的、外輪廓不動。 */
export function withModel<T extends PlanLike>(plans: readonly T[], modelRois: readonly string[] | null | undefined): PlanLike[] {
  const keys = new Set((modelRois ?? []).map(roiKey));
  return plans.map((p) => (p.type === 'oar' && p.method === 'draw' && keys.has(roiKey(p.name)) ? { ...p, method: 'model' } : { ...p }));
}

// ── 計畫 ────────────────────────────────────────────────────────────────

/** 模型定的處方：每個靶區的總劑量（Gy）、分次、技術、理由。 */
export interface Prescribed {
  readonly targets: readonly { readonly name: string; readonly structureId: string; readonly doseGy: number }[];
  readonly fractions: number;
  readonly technique: 'vmat' | 'imrt';
  readonly why: string;
  /** 模型也給了、但不是這次的計畫靶區的（例如 PTV 之外又給 GTV 同劑量）：略過，交代裡寫出來。 */
  readonly ignored: readonly string[];
}

/**
 * `{"prescription": [{"name", "dose_gy"}], "fractions", "technique", "why"}` → 處方（名稱對到這次的靶區；劑量 1–150 Gy、
 * 分次 1–100、每次不超過 25 Gy）；不合理就回 `{error}`（不猜）。不是計畫靶區的名稱略過、記在 `ignored`（模型常把
 * GTV 也列上同一個劑量）；一個靶區都沒對到才算沒有處方。
 */
export function parsePrescription(raw: unknown, targets: ReadonlyMap<string, string>): Prescribed | { error: string } {
  const j = (raw ?? {}) as { prescription?: unknown; fractions?: unknown; technique?: unknown; why?: unknown };
  const list = Array.isArray(j.prescription) ? (j.prescription as Record<string, unknown>[]) : [];
  const byKey = new Map([...targets].map(([name, id]) => [roiKey(name), { name, id }]));
  const out: { name: string; structureId: string; doseGy: number }[] = [];
  const ignored: string[] = [];
  for (const p of list) {
    const hit = byKey.get(roiKey(text(p?.['name'])));
    const dose = Number(p?.['dose_gy']);
    if (hit === undefined) {
      ignored.push(`${text(p?.['name']) || '?'} ${Number.isFinite(dose) ? dose : '?'} Gy`);
      continue;
    }
    if (!(dose >= 1 && dose <= 150)) return { error: `${hit.name}: dose ${String(p?.['dose_gy'])} Gy` };
    if (!out.some((x) => x.structureId === hit.id)) out.push({ name: hit.name, structureId: hit.id, doseGy: dose });
  }
  if (out.length === 0) return { error: ignored.length ? `no planning target in ${ignored.join(', ')}` : 'no prescription' };
  const fractions = Math.round(Number(j.fractions));
  if (!(fractions >= 1 && fractions <= 100)) return { error: `fractions ${String(j.fractions)}` };
  if (Math.max(...out.map((x) => x.doseGy)) / fractions > 25) return { error: `${Math.max(...out.map((x) => x.doseGy)) / fractions} Gy per fraction` };
  return { targets: out, fractions, technique: j.technique === 'imrt' ? 'imrt' : 'vmat', why: text(j.why), ignored };
}

/** 給人看的處方：`PTV_AI 60 Gy / 30 fx (2 Gy) VMAT`。 */
export function prescriptionText(rx: Prescribed): string {
  const per = (d: number): string => `${Math.round((d / rx.fractions) * 100) / 100} Gy`;
  return `${rx.targets.map((x) => `${x.name} ${x.doseGy} Gy`).join(', ')} / ${rx.fractions} fx (${per(Math.max(...rx.targets.map((x) => x.doseGy)))}) ${rx.technique.toUpperCase()}`;
}

/** 部位（開執行時伺服器看出來的）→ 內建的條件模板；單次的腦用 SRS 模板，其他部位單次或看不出部位用通用的。 */
export function templateFor(site: string | null | undefined, fractions: number): string {
  if (site === 'brain') return fractions === 1 ? 'builtin:brain-srs' : 'builtin:brain';
  if (fractions <= 5) return 'builtin:generic'; // 低分次：常規分次的器官限制不適用
  const map: Record<string, string> = { thorax: 'builtin:thorax', esophagus: 'builtin:thorax', breast: 'builtin:thorax', head_neck: 'builtin:head-neck', liver: 'builtin:abdomen', pancreas: 'builtin:abdomen', pelvis: 'builtin:prostate' };
  return map[site ?? ''] ?? 'builtin:generic';
}
