/**
 * BNCT（研究用）的**純邏輯**：計畫的型別與預設、檢查、射束方向、血硼的預覽、照射當天的修正、結果的文字、報告。
 * 零 React、零 DOM。
 *
 * 計畫的格式跟後端 `rtgaia_core.bnct_jobs.check_plan` 一致（snake_case，原樣送回後端）。
 */

import { joinList, msg, t } from '../../../core/i18n';

export const BNCT_MODULE_ID = 'bnct';

export type Tissue = 'tumour' | 'mucosa' | 'skin' | 'brain' | 'blood' | 'normal';
export const TISSUES: readonly Tissue[] = ['tumour', 'mucosa', 'skin', 'brain', 'blood', 'normal'];
const TISSUE_LABELS: Readonly<Record<Tissue, string>> = {
  tumour: msg('腫瘤'),
  mucosa: msg('黏膜'),
  skin: msg('皮膚'),
  brain: msg('腦'),
  blood: msg('血（大血管）'),
  normal: msg('其他正常組織'),
};
export function tissueLabel(tissue: string): string {
  return TISSUE_LABELS[tissue as Tissue] ? t(TISSUE_LABELS[tissue as Tissue]) : tissue;
}

export type BoronMethod = 'mean_pre_post' | 'constant' | 'interpolate' | 'two_compartment';
export const BORON_METHODS: readonly { readonly value: BoronMethod; readonly label: string }[] = [
  { value: 'mean_pre_post', label: msg('照射前後平均') },
  { value: 'constant', label: msg('照射前一次') },
  { value: 'interpolate', label: msg('線性內插（照射期間平均）') },
  { value: 'two_compartment', label: msg('二室模型（貼量測）') },
];

export interface BloodSample {
  readonly time_min: number;
  readonly ppm: number;
  readonly role: '' | 'pre' | 'post';
  readonly method: string;
  readonly prep: string;
}

export interface BoronSettings {
  readonly samples: readonly BloodSample[];
  readonly method: BoronMethod;
  readonly planning_ppm: number;
  readonly irradiation_start_min: number | null;
  readonly irradiation_end_min: number | null;
  readonly infusion: readonly { start_min: number; end_min: number; rate_mg_per_kg_h: number }[];
  readonly model?: Readonly<Record<string, number>>;
  readonly enrichment?: number;
}

export interface TumourRatio {
  readonly ratio_source: 'parameter_set' | 'pet' | 'fixed';
  readonly pet_tn: number | null;
  readonly pet_reference: string;
  readonly reference_ratio: number;
  readonly fixed_ratio: number | null;
  readonly ratio?: number | null;
}

export interface BnctBeam {
  readonly mode: 'entry' | 'angles';
  readonly isocentre_lps: readonly number[] | null;
  readonly entry_lps: readonly number[] | null;
  readonly gantry_deg: number;
  readonly couch_deg: number;
  readonly aperture_mm: number;
  readonly gap_mm: number;
}

export interface StructureTissue {
  readonly structure_id: string;
  readonly tissue: Tissue;
  readonly ratio: number | null;
}

export interface Prescription {
  readonly structure_id: string;
  readonly metric: string;
  readonly dose_gy_eq: number;
}

export interface Limit {
  readonly structure_id: string;
  readonly metric: string;
  readonly limit_gy_eq: number;
}

export interface BnctPlan {
  readonly target_structure_id: string;
  readonly structures: readonly StructureTissue[];
  readonly beam: BnctBeam;
  readonly engine: 'synthetic' | 'g4bnct';
  readonly source_id: string;
  readonly boron: BoronSettings;
  readonly tumour: TumourRatio;
  readonly parameter_set_id: string;
  readonly prescription: Prescription | null;
  readonly constraints: readonly Limit[];
  readonly respect_limits: boolean;
  readonly exposure_mu: number | null;
  readonly calc_spacing_mm: number;
}

export interface BnctStructure {
  readonly structure_id: string;
  readonly name: string;
  readonly roi_type?: string | null;
  readonly tissue: Tissue;
  readonly target_kind?: string | null;
}

export interface ParameterSet {
  readonly set_id: string;
  readonly name: string;
  readonly version: string;
  readonly drug: string;
  readonly rbe_fast: number;
  readonly rbe_nitrogen: number;
  readonly w_gamma: number;
  readonly cbe: Readonly<Record<string, number | null>>;
  readonly ratios: Readonly<Record<string, number>>;
  readonly sources: readonly string[];
  readonly notes: readonly string[];
}

export const DEFAULT_SOURCE_ID = 'demo-epithermal-synthetic';
export const DEFAULT_PARAMETER_SET = 'taipei-vgh-2023';
export const CALC_SPACINGS = [2, 2.5, 3, 4, 5] as const;
export const METRICS = ['max', 'mean', 'min', 'd98', 'd95', 'd90', 'd80', 'd50', 'd2'] as const;

export const DEFAULT_BORON: BoronSettings = {
  samples: [],
  method: 'mean_pre_post',
  planning_ppm: 25,
  irradiation_start_min: null,
  irradiation_end_min: null,
  infusion: [],
};

const NAME_LIMITS: readonly { readonly tissue: Tissue; readonly limit: number }[] = [
  { tissue: 'mucosa', limit: 12 },
  { tissue: 'skin', limit: 11 },
  { tissue: 'brain', limit: 13 },
];

/** 新計畫：target ＝ 第一個腫瘤類的結構；其他結構照猜的組織類別；處方 D80 ＝ 20 Gy-Eq（北榮頭頸試驗的寫法）；
 * 黏膜、皮膚、腦的最大值限制（12／11／13 Gy-Eq，日本與北榮的文獻值）。 */
export function defaultPlan(structures: readonly BnctStructure[]): BnctPlan {
  const target = structures.find((s) => s.tissue === 'tumour') ?? structures[0];
  const others = structures.filter((s) => s !== target && !isBody(s));
  return {
    target_structure_id: target?.structure_id ?? '',
    structures: others.map((s) => ({ structure_id: s.structure_id, tissue: s.tissue, ratio: null })),
    beam: { mode: 'angles', isocentre_lps: null, entry_lps: null, gantry_deg: 0, couch_deg: 0, aperture_mm: 120, gap_mm: 50 },
    engine: 'synthetic',
    source_id: DEFAULT_SOURCE_ID,
    boron: DEFAULT_BORON,
    tumour: { ratio_source: 'parameter_set', pet_tn: null, pet_reference: '', reference_ratio: 1, fixed_ratio: null },
    parameter_set_id: DEFAULT_PARAMETER_SET,
    prescription: target ? { structure_id: target.structure_id, metric: 'd80', dose_gy_eq: 20 } : null,
    constraints: others.flatMap((s) => {
      const lim = NAME_LIMITS.find((x) => x.tissue === s.tissue);
      return lim ? [{ structure_id: s.structure_id, metric: 'max', limit_gy_eq: lim.limit }] : [];
    }),
    respect_limits: true,
    exposure_mu: null,
    calc_spacing_mm: 4,
  };
}

export function isBody(s: BnctStructure): boolean {
  return (s.roi_type ?? '').toUpperCase() === 'EXTERNAL' || /^(body|external|skin_?outline)$/i.test(s.name);
}

/** 送出前的檢查（後端會再檢查一次）。 */
export function planProblems(p: BnctPlan): string[] {
  const out: string[] = [];
  if (!p.target_structure_id) out.push(t('要選 target'));
  if (p.beam.mode === 'entry' && !p.beam.entry_lps) out.push(t('用進皮膚的點定方向時要給那個點'));
  if (!(p.beam.aperture_mm >= 20 && p.beam.aperture_mm <= 300)) out.push(t('開口直徑要在 20–300 mm'));
  if (!(p.beam.gap_mm >= 0 && p.beam.gap_mm <= 500)) out.push(t('準直器到皮膚的距離要在 0–500 mm'));
  if (!p.prescription && p.constraints.length === 0 && p.exposure_mu === null) out.push(t('要有處方、限制或照射量其中之一'));
  if (p.tumour.ratio_source === 'pet' && !(Number(p.tumour.pet_tn) > 0)) out.push(t('要填 PET 的 T/N'));
  if (p.tumour.ratio_source === 'fixed' && !(Number(p.tumour.fixed_ratio) > 0)) out.push(t('要填腫瘤／血比'));
  if (!(p.boron.planning_ppm > 0)) out.push(t('計畫用的血硼要大於 0'));
  for (const s of p.boron.samples) {
    if (!(s.ppm >= 0 && s.ppm <= 500) || !Number.isFinite(s.time_min)) {
      out.push(t('血硼樣本的時間或濃度不對'));
      break;
    }
  }
  return out;
}

/** 機架角、床角 → 射束方向（射源 → 病人，LPS，仰臥頭先）—— 跟後端 `beam_direction` 同一套 IEC 61217 的換算。 */
export function directionFromAngles(gantryDeg: number, couchDeg: number): [number, number, number] {
  const g = (gantryDeg * Math.PI) / 180;
  const c = (-couchDeg * Math.PI) / 180;
  // 射源在 IEC fixed 的 (sin g, 0, cos g)，床轉 R_z(−couch)；HFS：X → +x、Y → +z、Z → −y
  const sx = Math.sin(g);
  const sz = Math.cos(g);
  const fx = Math.cos(c) * sx;
  const fy = Math.sin(c) * sx;
  const src: [number, number, number] = [fx, -sz, fy];
  return [-src[0] || 0, -src[1] || 0, -src[2] || 0];
}

/** 方向 → 機架與床角（在 HFS、床角 −90°…90° 的範圍裡；候選方向的「用這個」轉回角度給使用者看）。 */
export function anglesFromDirection(d: readonly number[]): { gantry_deg: number; couch_deg: number } {
  const [x, y, z] = [-(d[0] ?? 0), -(d[1] ?? 0), -(d[2] ?? 0)]; // 指向射源
  // src = (cos c · sin g, −cos g, sin c · sin g)
  const g = Math.acos(Math.max(-1, Math.min(1, -y)));
  const s = Math.sin(g);
  if (Math.abs(s) < 1e-9) return { gantry_deg: round1((g * 180) / Math.PI), couch_deg: 0 };
  let c = Math.atan2(z / s, x / s);
  let gDeg = (g * 180) / Math.PI;
  if (c > Math.PI / 2) {
    c -= Math.PI;
    gDeg = 360 - gDeg;
  } else if (c < -Math.PI / 2) {
    c += Math.PI;
    gDeg = 360 - gDeg;
  }
  return { gantry_deg: round1(gDeg % 360), couch_deg: round1((-c * 180) / Math.PI) || 0 };
}

function round1(v: number): number {
  return Math.round(v * 10) / 10;
}

/** 照射前後平均的預覽（後端是準的；這裡只是即時顯示）。分不出前後 → null。 */
export function previewMeanPrePost(samples: readonly BloodSample[]): number | null {
  const pre = samples.filter((s) => s.role === 'pre');
  const post = samples.filter((s) => s.role === 'post');
  if (!pre.length || !post.length) return null;
  const a = [...pre].sort((p, q) => p.time_min - q.time_min).at(-1)!;
  const b = [...post].sort((p, q) => p.time_min - q.time_min)[0]!;
  return (a.ppm + b.ppm) / 2;
}

export function withSample(b: BoronSettings, i: number, patch: Partial<BloodSample>): BoronSettings {
  return { ...b, samples: b.samples.map((s, k) => (k === i ? { ...s, ...patch } : s)) };
}

export function addSample(b: BoronSettings): BoronSettings {
  const last = b.samples.at(-1);
  const role: BloodSample['role'] = b.samples.some((s) => s.role === 'pre') ? 'post' : 'pre';
  return { ...b, samples: [...b.samples, { time_min: last ? last.time_min + 30 : 120, ppm: last?.ppm ?? 25, role, method: last?.method ?? 'ICP-AES', prep: '' }] };
}

export function withTissue(p: BnctPlan, structureId: string, patch: Partial<StructureTissue> | null): BnctPlan {
  if (patch === null) return { ...p, structures: p.structures.filter((s) => s.structure_id !== structureId), constraints: p.constraints.filter((c) => c.structure_id !== structureId) };
  const has = p.structures.some((s) => s.structure_id === structureId);
  const structures = has
    ? p.structures.map((s) => (s.structure_id === structureId ? { ...s, ...patch } : s))
    : [...p.structures, { structure_id: structureId, tissue: 'normal' as Tissue, ratio: null, ...patch }];
  return { ...p, structures };
}

// ── 結果 ──────────────────────────────────────────────────────────────────────

export interface ExposureRow {
  readonly kind: 'prescription' | 'constraint';
  readonly structure_id: string;
  readonly name: string;
  readonly metric: string;
  readonly goal_gy_eq: number;
  readonly per_mu: number | null;
  readonly allowed_mu: number | null;
  readonly value_gy_eq: number | null;
  readonly met: boolean | null;
  readonly limiting: boolean;
}

export interface Exposure {
  readonly monitor: number | null;
  readonly minutes: number | null;
  readonly rate_mu_per_min: number | null;
  readonly unit: string;
  readonly definition?: string | null;
  readonly fixed: boolean;
  readonly limiting: string | null;
  readonly rows: readonly ExposureRow[];
}

export interface StructureResult {
  readonly structure_id: string;
  readonly name: string;
  readonly role: string;
  readonly tissue: string;
  readonly cbe: number;
  readonly cbe_fallback: boolean;
  readonly ratio: number;
  readonly tissue_ppm: number;
  readonly volume_cc: number;
  readonly max_gy_eq: number;
  readonly mean_gy_eq: number;
  readonly min_gy_eq: number;
  readonly d98_gy_eq: number;
  readonly d80_gy_eq: number;
  readonly d50_gy_eq: number;
  readonly d2_gy_eq: number;
  readonly boron_share: number | null;
  readonly physical_mean_gy: number;
  readonly uncertainty_max: number;
  readonly uncertainty_max_with_biology: number;
  readonly components_mean_gy_eq: Readonly<Record<string, number>>;
}

export interface CorrectionRow {
  readonly blood_ppm: number;
  readonly monitor: number | null;
  readonly minutes: number | null;
  readonly limiting: string | null;
  readonly ratio_to_plan: number | null;
}

export interface BnctResult {
  readonly exposure: Exposure;
  readonly blood_ppm: number;
  readonly boron?: { readonly ppm: number; readonly method: string; readonly notes: readonly string[]; readonly scale?: number | null };
  readonly parameter_label: string;
  readonly structures: readonly StructureResult[];
  readonly notes: readonly string[];
  readonly transport?: { readonly source_id?: string; readonly engine?: string; readonly demo?: boolean; readonly synthetic?: boolean };
  readonly correction_table?: readonly CorrectionRow[];
  readonly sensitivity?: readonly { readonly case: string; readonly label: string; readonly rows: readonly { readonly name: string; readonly metric: string; readonly value_gy_eq: number | null; readonly met: boolean | null; readonly kind: string }[] }[];
  readonly parameter_set?: ParameterSet;
}

export interface BnctJob {
  readonly job_id: string;
  readonly status: 'queued' | 'running' | 'done' | 'failed';
  readonly phase: string;
  readonly percent: number;
  readonly error?: string | null;
  readonly requested_at?: string;
  readonly summary: { readonly name?: string; readonly target?: string; readonly demo?: boolean; readonly engine?: string; readonly parameter_set_id?: string; readonly beam?: { readonly depth_mm?: number } };
  readonly loaded: readonly string[];
  readonly bnct: BnctResult | null;
}

export function jobActive(j: BnctJob): boolean {
  return j.status === 'queued' || j.status === 'running';
}

export function fmt(v: number | null | undefined, digits = 1): string {
  return v === null || v === undefined || !Number.isFinite(v) ? '–' : v.toFixed(digits);
}

export function metricLabel(metric: string): string {
  if (metric === 'max') return 'Dmax';
  if (metric === 'mean') return 'Dmean';
  if (metric === 'min') return 'Dmin';
  const m = /^d(\d+(?:\.\d+)?)$/.exec(metric);
  return m ? `D${m[1]}` : metric;
}

export function jobStatusLine(j: BnctJob): string {
  if (j.status === 'queued') return t('排隊中');
  if (j.status === 'running') return t('計算中 {p}%（{phase}）', { p: j.percent, phase: j.phase });
  if (j.status === 'failed') return j.error === 'cancelled' ? t('已取消') : t('失敗：{msg}', { msg: j.error ?? '' });
  return t('完成');
}

export function exposureText(e: Exposure): string {
  if (e.monitor === null) return t('算不出照射量');
  const time = e.minutes !== null ? t('（約 {min} 分鐘）', { min: fmt(e.minutes) }) : '';
  const why = e.limiting ? t('由 {name} 決定', { name: e.limiting }) : '';
  return joinList([`${fmt(e.monitor, 0)} ${e.unit}${time}`, ...(why ? [why] : [])]);
}

export function exposureRowText(r: ExposureRow): string {
  const op = r.kind === 'prescription' ? '≥' : '≤';
  return `${r.name} ${metricLabel(r.metric)} ${fmt(r.value_gy_eq, 2)} ${op} ${fmt(r.goal_gy_eq, 1)} Gy-Eq`;
}

export function parameterSetText(p: ParameterSet): string {
  const cbe = TISSUES.filter((k) => p.cbe[k] !== null && p.cbe[k] !== undefined).map((k) => `${tissueLabel(k)} ${p.cbe[k]}`);
  return t('RBE 快中子 {h}、氮 {n}、γ {g}；CBE：{cbe}', { h: p.rbe_fast, n: p.rbe_nitrogen, g: p.w_gamma, cbe: joinList(cbe) });
}

/** 修正表在量到的血硼的照射量（表是每 1 ppm 一列；中間線性內插、範圍外 null）。 */
export function correctionAt(table: readonly CorrectionRow[], ppm: number): { monitor: number; minutes: number | null } | null {
  const rows = table.filter((r) => r.monitor !== null);
  for (let i = 0; i + 1 < rows.length; i++) {
    const a = rows[i]!;
    const b = rows[i + 1]!;
    if (ppm >= a.blood_ppm && ppm <= b.blood_ppm) {
      const f = (ppm - a.blood_ppm) / (b.blood_ppm - a.blood_ppm || 1);
      const monitor = a.monitor! + f * (b.monitor! - a.monitor!);
      const minutes = a.minutes !== null && b.minutes !== null ? a.minutes + f * (b.minutes - a.minutes) : null;
      return { monitor, minutes };
    }
  }
  return null;
}

/** 結果的表：target 在前，其他依最大值由高到低。 */
export function sortedStructures(rows: readonly StructureResult[]): StructureResult[] {
  return [...rows].sort((a, b) => (a.role === 'target' ? -1 : b.role === 'target' ? 1 : b.max_gy_eq - a.max_gy_eq));
}

function esc(s: string | number | null | undefined): string {
  return String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]!);
}

/** 列印用的報告（HTML，英文的欄名與文獻照原樣；介面文字照目前語言）。 */
export function reportHtml(report: { labels?: readonly string[]; name?: string; job_id?: string; generated_at?: string; parameter_label?: string; parameter_set?: ParameterSet | null; blood_ppm?: number; boron?: BnctResult['boron']; exposure?: Exposure; structures?: readonly StructureResult[]; correction_table?: readonly CorrectionRow[]; assumptions?: readonly string[]; notes?: readonly string[] }): string {
  const rows = sortedStructures(report.structures ?? [])
    .map((s) => `<tr><td>${esc(s.name)}</td><td>${esc(tissueLabel(s.tissue))}</td><td>${fmt(s.cbe, 2)}</td><td>${fmt(s.ratio, 2)}</td><td>${fmt(s.max_gy_eq, 2)}</td><td>${fmt(s.mean_gy_eq, 2)}</td><td>${fmt(s.d80_gy_eq, 2)}</td><td>${s.boron_share === null ? '–' : fmt(100 * s.boron_share, 0)}</td><td>${fmt(100 * s.uncertainty_max, 1)}</td></tr>`)
    .join('');
  const corr = (report.correction_table ?? []).map((r) => `<tr><td>${fmt(r.blood_ppm, 0)}</td><td>${fmt(r.monitor, 0)}</td><td>${fmt(r.minutes, 1)}</td><td>${esc(r.limiting ?? '')}</td></tr>`).join('');
  const lim = (report.exposure?.rows ?? []).map((r) => `<li>${esc(exposureRowText(r))} — ${r.met ? esc(t('達成')) : esc(t('未達成'))}${r.limiting ? ` (${esc(t('決定照射量'))})` : ''}</li>`).join('');
  const list = (xs: readonly string[] | undefined): string => (xs ?? []).map((x) => `<li>${esc(x)}</li>`).join('');
  return `<!doctype html><html><head><meta charset="utf-8"><title>${esc(t('BNCT 驗算報告'))}</title><style>body{font:13px system-ui,sans-serif;margin:24px;color:#111}table{border-collapse:collapse}td,th{border:1px solid #999;padding:2px 6px;text-align:right}td:first-child,th:first-child{text-align:left}.warn{color:#a00;font-weight:600}</style></head><body>
<h1>${esc(t('BNCT 驗算報告'))} ${esc(report.name ?? '')}</h1>
${(report.labels ?? []).map((l) => `<p class="warn">${esc(l)}</p>`).join('')}
<p>${esc(t('工作'))} ${esc(report.job_id)} · ${esc(report.generated_at)}</p>
<h2>${esc(t('參數組'))}</h2><p>${esc(report.parameter_label)}</p><ul>${list(report.parameter_set?.sources)}</ul>
<h2>${esc(t('血硼'))}</h2><p>${fmt(report.blood_ppm, 2)} ppm (${esc(report.boron?.method ?? '')})</p><ul>${list(report.boron?.notes)}</ul>
<h2>${esc(t('照射量'))}</h2><p>${esc(report.exposure ? exposureText(report.exposure) : '')}</p><ul>${lim}</ul>
<h2>${esc(t('結構'))}</h2><table><tr><th>${esc(t('結構'))}</th><th>${esc(t('組織'))}</th><th>CBE</th><th>T/B</th><th>Dmax</th><th>Dmean</th><th>D80</th><th>${esc(t('硼 %'))}</th><th>u(max) %</th></tr>${rows}</table>
<h2>${esc(t('照射當天的修正表'))}</h2><table><tr><th>ppm</th><th>MU</th><th>min</th><th>${esc(t('決定的結構'))}</th></tr>${corr}</table>
<h2>${esc(t('假設'))}</h2><ul>${list(report.assumptions)}</ul>
${report.notes?.length ? `<h2>${esc(t('提示'))}</h2><ul>${list(report.notes)}</ul>` : ''}
</body></html>`;
}

export interface BnctModuleState {
  readonly draft?: BnctPlan | null;
  readonly itemId?: string | null;
  readonly itemVersion?: number | null;
  readonly name?: string;
}
