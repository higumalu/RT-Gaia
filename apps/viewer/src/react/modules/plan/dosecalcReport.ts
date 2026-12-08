/**
 * 劑量驗算報告（後端 `dosecalc_report`）：型別、判定的文字、可列印的 HTML（瀏覽器存成 PDF）。
 */

import { msg, t } from '../../../core/i18n';

export type Verdict = 'pass' | 'warn' | 'fail';

export interface ReportCriteria {
  readonly gamma: { dose_pct: number; dta_mm: number; threshold_pct: number; normalization: 'global' | 'local'; pass_min_pct: number; action_pct: number };
  readonly dvh: { target_pct: number; oar_pct: number; oar_gy: number };
  readonly mean_ratio: { low: number; high: number };
  readonly uncertainty_max_pct: number;
  readonly point_pct: number;
}

export interface ReportItem {
  readonly item: 'gamma' | 'mean_ratio' | 'uncertainty' | 'dvh' | 'points';
  readonly verdict: Verdict;
  readonly value?: number | null;
  readonly limit?: number | readonly number[];
  readonly label?: string | null;
  readonly note?: string;
  readonly failed?: readonly string[];
}

export interface DvhMetric {
  readonly metric: string;
  readonly tps_gy: number;
  readonly calc_gy: number;
  readonly diff_gy: number;
  readonly diff_pct: number | null;
  readonly ok: boolean;
}

export interface DvhRow {
  readonly structure_id: string;
  readonly name: string;
  readonly role: 'target' | 'oar' | 'body';
  readonly metrics: readonly DvhMetric[];
  readonly partial: boolean;
  readonly verdict: Verdict;
}

export interface PointRow {
  readonly name: string;
  readonly position_mm: readonly number[];
  readonly tps_gy: number;
  readonly calc_gy: number;
  readonly diff_pct: number | null;
  readonly gradient: boolean;
  readonly verdict: Verdict;
}

export interface ReportReview {
  readonly decision: 'approved' | 'rejected';
  readonly comment: string;
  readonly by: string;
  readonly at: string;
}

export interface DosecalcReport {
  readonly job_id: string;
  readonly generated_at: string;
  readonly generated_by?: string;
  readonly criteria: ReportCriteria;
  readonly overall: Verdict;
  readonly overall_reasons: readonly string[];
  readonly items: readonly ReportItem[];
  readonly dvh: readonly DvhRow[];
  readonly points: readonly PointRow[];
  readonly explanations: readonly string[];
  readonly conditions: Record<string, unknown>;
  readonly review?: ReportReview;
}

export const DEFAULT_REPORT_CRITERIA: ReportCriteria = {
  gamma: { dose_pct: 3, dta_mm: 2, threshold_pct: 10, normalization: 'global', pass_min_pct: 95, action_pct: 90 },
  dvh: { target_pct: 3, oar_pct: 3, oar_gy: 0.5 },
  mean_ratio: { low: 0.97, high: 1.03 },
  uncertainty_max_pct: 2,
  point_pct: 3,
};

const VERDICT_TEXT: Record<Verdict, string> = { pass: msg('通過'), warn: msg('警告'), fail: msg('不通過') };
const ITEM_TEXT: Record<ReportItem['item'], string> = {
  gamma: msg('γ 通過率'),
  mean_ratio: msg('高劑量區 MC／TPS'),
  uncertainty: msg('統計不確定度'),
  dvh: msg('DVH 指標'),
  points: msg('點劑量'),
};
const METRIC_TEXT: Record<string, string> = {
  d98_gy: 'D98', d95_gy: 'D95', d50_gy: 'D50', d2_gy: 'D2', dmean_gy: msg('平均'), dmax_gy: msg('最大'),
};
const ROLE_TEXT: Record<DvhRow['role'], string> = { target: msg('靶區'), oar: msg('器官'), body: msg('身體') };

export const verdictText = (v: Verdict): string => t(VERDICT_TEXT[v]);
export const metricText = (m: string): string => t(METRIC_TEXT[m] ?? m);
export const roleText = (r: DvhRow['role']): string => t(ROLE_TEXT[r]);

/** 一項判定一行：「γ 通過率 97.2%（門檻 95%）通過」。 */
export function itemLine(i: ReportItem): string {
  const name = t(ITEM_TEXT[i.item]);
  if (i.item === 'gamma') return i.value === null || i.value === undefined ? t('{name}：{note}', { name, note: i.note ?? '–' }) : t('{name} {v}%（{label}，門檻 {lim}%）', { name, v: i.value, label: i.label ?? '', lim: i.limit as number });
  if (i.item === 'mean_ratio') {
    const [lo, hi] = (i.limit as readonly number[]) ?? [];
    return t('{name} {v}（容許 {lo}–{hi}）', { name, v: i.value ?? '–', lo: lo ?? '', hi: hi ?? '' });
  }
  if (i.item === 'uncertainty') return t('{name} {v}%（上限 {lim}%）', { name, v: i.value ?? '–', lim: i.limit as number });
  if (i.item === 'dvh') return i.failed && i.failed.length ? t('{name}：超出門檻的結構 {list}', { name, list: i.failed.join(', ') }) : name;
  return name;
}

function esc(s: string): string {
  return s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

const CSS = `body{font:12px/1.4 system-ui,sans-serif;color:#111;margin:16mm}h1{font-size:18px;margin:0 0 4px}h2{font-size:14px;margin:18px 0 6px}
.warn{border:1px solid #b00;color:#b00;padding:6px 8px;margin:8px 0}table{border-collapse:collapse;width:100%;margin:4px 0}
th,td{border:1px solid #999;padding:2px 4px;text-align:left;vertical-align:top}.pass{color:#060}.warnv{color:#a60}.fail{color:#b00;font-weight:600}
.muted{color:#555}ul{margin:2px 0 8px 16px;padding:0}@page{size:A4;margin:12mm}`;

const cls = (v: Verdict): string => (v === 'warn' ? 'warnv' : v);

/** 可列印的報告（新分頁 → 瀏覽器列印或存成 PDF）。 */
export function reportHtml(r: DosecalcReport, exportedAt: string): string {
  const h: string[] = [];
  const title = t('RT-Gaia 劑量驗算報告');
  const c = r.conditions as { plan_label?: string; engine?: string; beam_model?: { name?: string; demo?: boolean }; histories?: number; fractions?: number };
  h.push(`<!doctype html><html><head><meta charset="utf-8"><title>${esc(title)}</title><style>${CSS}</style></head><body>`);
  h.push(`<h1>${esc(title)}</h1>`);
  h.push(`<p class="warn">${esc(t('獨立驗算：Monte Carlo 重算的劑量對 TPS 劑量。判定照下列門檻；示範模型的判定只供流程示範。'))}</p>`);
  const meta: [string, string][] = [
    [t('計畫'), String(c.plan_label ?? '–')],
    [t('引擎'), `${c.engine ?? '–'}${c.histories ? ` · ${Number(c.histories).toExponential(2)} ${t('歷史')}` : ''}`],
    [t('射束模型'), `${c.beam_model?.name ?? '–'}${c.beam_model?.demo ? ` · ${t('示範用')}` : ''}`],
    [t('分次'), String(c.fractions ?? '–')],
    [t('產生'), `${r.generated_at}${r.generated_by ? ` · ${r.generated_by}` : ''}`],
    [t('匯出時間'), exportedAt],
  ];
  h.push(`<table>${meta.map(([k, v]) => `<tr><th>${esc(k)}</th><td>${esc(v)}</td></tr>`).join('')}</table>`);
  h.push(`<h2 class="${cls(r.overall)}">${esc(t('結論：{v}', { v: verdictText(r.overall) }))}</h2>`);
  if (r.overall_reasons.length) h.push(`<ul>${r.overall_reasons.map((x) => `<li>${esc(x)}</li>`).join('')}</ul>`);
  h.push(`<table><tr><th>${esc(t('項目'))}</th><th>${esc(t('判定'))}</th></tr>${r.items.map((i) => `<tr><td>${esc(itemLine(i))}</td><td class="${cls(i.verdict)}">${esc(verdictText(i.verdict))}</td></tr>`).join('')}</table>`);
  if (r.dvh.length) {
    h.push(`<h2>${esc(t('DVH 指標（TPS → 重算）'))}</h2><table><tr><th>${esc(t('結構'))}</th><th>${esc(t('指標'))}</th><th>TPS Gy</th><th>${esc(t('重算'))} Gy</th><th>${esc(t('差'))}</th><th>${esc(t('判定'))}</th></tr>`);
    for (const row of r.dvh) {
      row.metrics.forEach((m, k) => {
        const diff = `${m.diff_gy >= 0 ? '+' : ''}${m.diff_gy.toFixed(2)} Gy${m.diff_pct !== null ? ` (${m.diff_pct >= 0 ? '+' : ''}${m.diff_pct.toFixed(1)}%)` : ''}`;
        h.push(`<tr>${k === 0 ? `<td rowspan="${row.metrics.length}">${esc(row.name)} · ${esc(roleText(row.role))}${row.partial ? ` · ${esc(t('部分在網格外'))}` : ''}</td>` : ''}<td>${esc(metricText(m.metric))}</td><td>${m.tps_gy.toFixed(2)}</td><td>${m.calc_gy.toFixed(2)}</td><td class="${m.ok ? 'pass' : 'fail'}">${esc(diff)}</td>${k === 0 ? `<td rowspan="${row.metrics.length}" class="${cls(row.verdict)}">${esc(verdictText(row.verdict))}</td>` : ''}</tr>`);
      });
    }
    h.push('</table>');
  }
  if (r.points.length) {
    h.push(`<h2>${esc(t('點劑量'))}</h2><table><tr><th>${esc(t('點'))}</th><th>TPS Gy</th><th>${esc(t('重算'))} Gy</th><th>${esc(t('差'))}</th><th>${esc(t('判定'))}</th></tr>`);
    for (const p of r.points) h.push(`<tr><td>${esc(p.name)} (${p.position_mm.join(', ')})${p.gradient ? ` · ${esc(t('梯度區'))}` : ''}</td><td>${p.tps_gy.toFixed(3)}</td><td>${p.calc_gy.toFixed(3)}</td><td>${p.diff_pct !== null ? `${p.diff_pct.toFixed(2)}%` : '–'}</td><td class="${cls(p.verdict)}">${esc(verdictText(p.verdict))}</td></tr>`);
    h.push('</table>');
  }
  if (r.explanations.length) h.push(`<h2>${esc(t('說明'))}</h2><ul>${r.explanations.map((x) => `<li>${esc(x)}</li>`).join('')}</ul>`);
  const g = r.criteria.gamma;
  h.push(`<h2>${esc(t('門檻'))}</h2><p class="muted">${esc(t('γ {dose}%/{dta} mm（{norm}、{th}% 門檻）≥ {pass}% 通過、≥ {act}% 警告；靶區 DVH ≤ {tp}%；器官 ≤ {op}% 或 ≤ {og} Gy；MC／TPS {lo}–{hi}；不確定度 ≤ {u}%；點劑量 ≤ {pp}%', { dose: g.dose_pct, dta: g.dta_mm, norm: g.normalization, th: g.threshold_pct, pass: g.pass_min_pct, act: g.action_pct, tp: r.criteria.dvh.target_pct, op: r.criteria.dvh.oar_pct, og: r.criteria.dvh.oar_gy, lo: r.criteria.mean_ratio.low, hi: r.criteria.mean_ratio.high, u: r.criteria.uncertainty_max_pct, pp: r.criteria.point_pct }))}</p>`);
  h.push(`<h2>${esc(t('簽核'))}</h2>`);
  h.push(r.review ? `<p>${esc(r.review.decision === 'approved' ? t('同意') : t('退回'))} · ${esc(r.review.by)} · ${esc(r.review.at)}${r.review.comment ? ` — ${esc(r.review.comment)}` : ''}</p>` : `<p class="muted">${esc(t('尚未簽核'))}</p>`);
  h.push('</body></html>');
  return h.join('');
}
