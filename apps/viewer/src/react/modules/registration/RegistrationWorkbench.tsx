/**
 * 影像配準（剛性、形變）—— 對位面板裡的一個區塊：
 *
 * 1. **新的配準**：選 fixed／moving、剛性或形變（方法、區域、網格）→ 送出（伺服器的 worker 在背景算）→ 進度 →
 *    指標（互資訊、HU 均方根差前後、最大位移、Jacobian）與地標 TRE（目前的對位／剛性／形變）→ 接受或不要。
 *    剛性的結果可以先預覽（當成對位的覆寫），接受就換掉病例的對位（`source: auto`）。
 * 2. **病例裡的配準**（存的 ＋ 匯入的 DIR）：位移大小、Jacobian、變形後的影像（融合比較）、變形網格線、
 *    結構傳到另一個空間、當成對位、存成 DICOM、刪除；地標 TRE 表。
 * 劑量照形變搬到另一個解剖在劑量面板的「套用 REG」；當日影像的劑量計算在計畫面板選配準。
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { mat16Multiply, type FrameGroup } from '../../../core';
import { t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import type { ViewerPanelProps } from '../../panels/types';
import { warpedGridLines, type DvfField } from './dvfGrid';
import {
  DEFAULT_FORM,
  GRID_CHOICES,
  crossModality,
  decodeField,
  entryTitle,
  formProblem,
  isActive,
  methodWarning,
  jobStatusText,
  metricRows,
  overText,
  requestBody,
  rowsToColumnMajor,
  suggestedMethod,
  treColumnLabel,
  treTable,
  withMethod,
  type FieldWire,
  type RegistrationEntry,
  type RegistrationForm,
  type RegistrationJob,
  type TreTable,
} from './jobsModel';
import { DEFAULT_TRE_THRESHOLD_MM } from './landmarks';

const POLL_MS = 2000;
const GRID_PAINTER_ID = 'registration.dvf-grid';
const GRID_RGBA = 'rgba(255, 210, 0, 0.85)';

interface Listing {
  readonly devices: { readonly gpu: boolean; readonly name: string; readonly reason: string };
  readonly registrations: readonly RegistrationEntry[];
  readonly jobs: readonly RegistrationJob[];
}

function TreTableView({ table }: { table: TreTable | undefined }): React.JSX.Element | null {
  const threshold = DEFAULT_TRE_THRESHOLD_MM;
  const view = treTable(table, threshold);
  if (view.rows.length === 0) return <p className="muted small">{t('沒有地標對（在下面「地標對」記錄後重新整理）')}</p>;
  return (
    <>
      <table className="reg-tre small" data-tre-rows={view.rows.length}>
        <thead>
          <tr>
            <th>{t('地標')}</th>
            {view.columns.map((c) => (
              <th key={c}>{treColumnLabel(c)} (mm)</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {view.rows.map((r, n) => (
            <tr key={`${r.label}-${n}`}>
              <td>{r.label}</td>
              {r.cells.map((c, i) => (
                <td key={i}>{c}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      {view.over.length > 0 && <p className="small warn">{overText(view.over, threshold)}</p>}
    </>
  );
}

export function RegistrationWorkbench({ api, fg }: ViewerPanelProps & { fg: FrameGroup }): React.JSX.Element | null {
  const { studyId } = api.state;
  const { http } = api;
  const base = studyId ? `/studies/${encodeURIComponent(studyId)}/registrations` : '';
  const images = useMemo(
    () => api.state.layers.filter((l) => l.kind === 'image' && l.frameIndex === undefined && !(l.params && typeof l.params['derived'] === 'object')),
    [api.state.layers],
  );
  const primary = api.state.frameGroups.find((f) => f.role === 'primary');
  const [form, setForm] = useState<RegistrationForm>({ ...DEFAULT_FORM, fixedSeriesId: primary?.seriesId ?? '', movingSeriesId: fg.seriesId });
  const [listing, setListing] = useState<Listing | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [dismissed, setDismissed] = useState<readonly string[]>([]);
  const [open, setOpen] = useState<string | null>(null);
  const [tre, setTre] = useState<Record<string, TreTable>>({});
  const [gridFor, setGridFor] = useState<string | null>(null);
  const fieldRef = useRef<{ id: string; field: DvfField; fixedUid: string } | null>(null);
  const commandsRef = useRef(api.commands);
  commandsRef.current = api.commands;

  // 對位面板換了要動的序列 → 表單的 moving 跟著換
  useEffect(() => setForm((f) => ({ ...f, movingSeriesId: fg.seriesId })), [fg.seriesId]);
  // 換了影像 → 形變方法跟著模態（不同模態 MIND、同模態 demons）；之後使用者自己選的照留，直到再換影像
  const fixedModality = images.find((l) => l.contentRef === form.fixedSeriesId)?.modality;
  const movingModality = images.find((l) => l.contentRef === form.movingSeriesId)?.modality;
  useEffect(() => setForm((f) => withMethod(f, suggestedMethod(fixedModality, movingModality))), [fixedModality, movingModality]);

  const reload = useCallback(async (): Promise<void> => {
    if (!base) return;
    try {
      setListing(await http.getJson<Listing>(base));
    } catch {
      /* 清單只是補充 */
    }
  }, [http, base]);
  useEffect(() => void reload(), [reload]);
  const active = (listing?.jobs ?? []).some(isActive);
  useEffect(() => {
    if (!active) return undefined;
    const id = window.setInterval(() => void reload(), POLL_MS);
    return () => window.clearInterval(id);
  }, [active, reload]);

  // 變形網格線：選了一個形變配準 → 拿粗位移場、註冊 painter（paint 時讀最新的相機與對位）
  const { overlay } = api;
  useEffect(() => {
    if (gridFor === null || !base) return undefined;
    let cancelled = false;
    let unregister: (() => void) | null = null;
    const cache = new Map<string, { key: string; lines: number[][][] }>();
    void http.getJson<FieldWire>(`${base}/${encodeURIComponent(gridFor)}/field`).then(
      (w) => {
        if (cancelled) return;
        const data = decodeField(w);
        if (data === null) return;
        const g = w.grid;
        fieldRef.current = {
          id: gridFor,
          fixedUid: w.frame_of_reference_uid,
          field: { size: [g.size[0]!, g.size[1]!, g.size[2]!], spacing: [g.spacing[0]!, g.spacing[1]!, g.spacing[2]!], origin: [g.origin[0]!, g.origin[1]!, g.origin[2]!], direction: g.direction, data },
        };
        unregister = overlay.register({
          id: GRID_PAINTER_ID,
          order: 3,
          paint(ctx) {
            const cur = fieldRef.current;
            if (cur === null) return;
            const toPrimary = commandsRef.current.currentTransformToPrimary(cur.fixedUid);
            const cam = ctx.camera;
            const key = `${cam.planeOrigin.join(',')}|${cam.viewPlaneNormal.join(',')}|${cam.viewUp.join(',')}|${toPrimary.join(',')}`;
            let hit = cache.get(ctx.viewportId);
            if (hit === undefined || hit.key !== key) {
              hit = { key, lines: warpedGridLines(cur.field, toPrimary, cam).map((l) => l.map((p) => [p[0], p[1], p[2]])) };
              cache.set(ctx.viewportId, hit);
            }
            ctx.ctx.strokeStyle = GRID_RGBA;
            ctx.ctx.lineWidth = 1;
            ctx.ctx.setLineDash([]);
            for (const line of hit.lines) {
              ctx.ctx.beginPath();
              line.forEach((p, n) => {
                const s = ctx.project([p[0]!, p[1]!, p[2]!]);
                if (n === 0) ctx.ctx.moveTo(s.x, s.y);
                else ctx.ctx.lineTo(s.x, s.y);
              });
              ctx.ctx.stroke();
            }
          },
        });
        commandsRef.current.repaintOverlays();
      },
      (e: unknown) => !cancelled && commandsRef.current.setError(t('變形網格線讀不到：{msg}', { msg: backendMessage(e) })),
    );
    return () => {
      cancelled = true;
      fieldRef.current = null;
      unregister?.();
      commandsRef.current.repaintOverlays();
    };
  }, [gridFor, base, http, overlay]);

  if (!studyId) return null;
  const set = (patch: Partial<RegistrationForm>): void => setForm((f) => ({ ...f, ...patch }));
  const problem = formProblem(form);
  const warning = methodWarning(form, fixedModality, movingModality);
  const run = async (): Promise<void> => {
    setBusy('submit');
    try {
      await http.postJson(base, requestBody(form));
      await reload();
    } catch (e) {
      api.commands.setError(t('配準沒有送出：{msg}', { msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const act = async (key: string, fn: () => Promise<void>, failure: string): Promise<void> => {
    setBusy(key);
    try {
      await fn();
    } catch (e) {
      api.commands.setError(t('{what}失敗：{msg}', { what: failure, msg: backendMessage(e) }));
    } finally {
      setBusy(null);
    }
  };
  const accept = (j: RegistrationJob, apply: boolean): Promise<void> =>
    act(`accept:${j.job_id}`, async () => {
      await http.postJson(`${base}/jobs/${encodeURIComponent(j.job_id)}/accept`, { apply_to_frame_group: apply });
      // 預覽的覆寫丟掉（後端的對位已換或不換）
      const moving = images.find((l) => l.contentRef === j.summary.moving_series_id);
      if (moving) api.commands.setFrameGroupTransform(moving.frameOfReferenceUid, null);
      await reload();
      api.commands.setNotice(apply ? t('已接受：病例的對位換成這個配準') : t('已存成病例的配準'));
    }, t('接受配準'));
  const preview = (j: RegistrationJob): void => {
    const r = j.registration;
    const moving = images.find((l) => l.contentRef === j.summary.moving_series_id);
    const fixed = images.find((l) => l.contentRef === j.summary.fixed_series_id);
    if (!r || !moving || !fixed) return;
    const fixedToPrimary = api.commands.currentTransformToPrimary(fixed.frameOfReferenceUid);
    api.commands.setFrameGroupTransform(moving.frameOfReferenceUid, mat16Multiply(fixedToPrimary, rowsToColumnMajor(r.matrix)));
  };
  const cancel = (j: RegistrationJob): Promise<void> =>
    act(`cancel:${j.job_id}`, async () => {
      await http.deleteJson(`${base}/jobs/${encodeURIComponent(j.job_id)}`);
      await reload();
    }, t('取消'));
  const display = (e: RegistrationEntry, what: 'magnitude' | 'jacobian' | 'warped_image'): Promise<void> =>
    act(`${what}:${e.registration_id}`, async () => {
      await http.postJson(`${base}/${encodeURIComponent(e.registration_id)}/display`, { what });
      api.commands.setNotice(what === 'warped_image' ? t('變形後的影像已加入（資料面板，可設棋盤格／差異融合跟 fixed 比較；暫存，只有你看得到）') : t('已加入左側「劑量」面板（暫存，只有你看得到）'));
    }, t('顯示'));
  const propagate = (e: RegistrationEntry): Promise<void> =>
    act(`dir:${e.registration_id}`, async () => {
      const visible = new Set(api.state.layers.filter((l) => l.kind === 'mask' && l.visible).map((l) => l.contentRef));
      const ids = api.state.structures
        .filter((s) => visible.has(s.structureId) && (s.frameOfReferenceUid === e.moving_frame_of_reference_uid || s.frameOfReferenceUid === e.fixed_frame_of_reference_uid) && !(s.name ?? '').endsWith('(DIR)'))
        .map((s) => s.structureId)
        .slice(0, 40);
      if (ids.length === 0) {
        api.commands.setError(t('沒有看得見的結構可以傳（要在這個配準的兩個空間之一）'));
        return;
      }
      const r = await http.postJson<{ created: { name: string }[]; empty: string[] }>(`${base}/${encodeURIComponent(e.registration_id)}/propagate`, { structure_ids: ids });
      api.commands.setNotice(t('{n} 個結構傳到另一個空間（名稱加「(DIR)」、待審）{empty}', { n: r.created.length, empty: r.empty.length ? t('；變成空的：{list}', { list: r.empty.join(', ') }) : '' }));
    }, t('結構傳遞'));
  const align = (e: RegistrationEntry): Promise<void> =>
    act(`align:${e.registration_id}`, async () => {
      await http.postJson(`${base}/${encodeURIComponent(e.registration_id)}/align`, {});
      api.commands.setNotice(t('病例的對位換成這個配準的剛性部分'));
    }, t('套用對位'));
  const exportDicom = (e: RegistrationEntry): Promise<void> =>
    act(`export:${e.registration_id}`, async () => {
      const job = await http.postJson<{ job_id: string }>(`${base}/${encodeURIComponent(e.registration_id)}/export`, { purpose: 'download' });
      for (let n = 0; n < 60; n += 1) {
        const j = await http.getJson<{ status: string; download_url: string | null; error: string | null }>(`/jobs/${encodeURIComponent(job.job_id)}`);
        if (j.status === 'done' && j.download_url) {
          const a = document.createElement('a');
          a.href = j.download_url;
          a.click();
          return;
        }
        if (j.status === 'failed') throw new Error(j.error ?? 'failed');
        await new Promise((r) => window.setTimeout(r, 500));
      }
    }, t('存成 DICOM'));
  const remove = (e: RegistrationEntry): Promise<void> =>
    act(`delete:${e.registration_id}`, async () => {
      if (gridFor === e.registration_id) setGridFor(null);
      await http.deleteJson(`${base}/${encodeURIComponent(e.registration_id)}`);
      await reload();
    }, t('刪除'));
  const loadTre = (e: RegistrationEntry): Promise<void> =>
    act(`tre:${e.registration_id}`, async () => {
      const r = await http.getJson<TreTable>(`${base}/${encodeURIComponent(e.registration_id)}/landmarks`);
      setTre((cur) => ({ ...cur, [e.registration_id]: r }));
    }, t('地標 TRE'));

  const jobs = (listing?.jobs ?? []).filter((j) => !dismissed.includes(j.job_id) && j.accepted === null).slice(0, 4);
  const entries = listing?.registrations ?? [];
  const label = (id: string): string => images.find((l) => l.contentRef === id)?.label ?? id;
  const modalityOf = (pick: (l: (typeof images)[number]) => boolean): string | undefined => images.find(pick)?.modality;
  const jobCross = (j: RegistrationJob): boolean => crossModality(modalityOf((l) => l.contentRef === j.summary.fixed_series_id), modalityOf((l) => l.contentRef === j.summary.moving_series_id));
  const entryCross = (e: RegistrationEntry): boolean =>
    crossModality(modalityOf((l) => l.frameOfReferenceUid === e.fixed_frame_of_reference_uid), modalityOf((l) => l.frameOfReferenceUid === e.moving_frame_of_reference_uid));

  return (
    <div className="reg-workbench" data-registrations={entries.length}>
      <div className="slab-row">
        <strong>{t('影像配準')}</strong>
        {listing && <span className={`badge ${listing.devices.gpu ? 'badge-registered' : 'badge-unregistered'}`} title={listing.devices.reason}>{listing.devices.gpu ? `GPU ${listing.devices.name}` : t('CPU')}</span>}
      </div>
      <div className="slab-row reg-form">
        <label>
          {t('fixed（參考）')}
          <select value={form.fixedSeriesId} onChange={(e) => set({ fixedSeriesId: e.target.value })} data-field="reg-fixed">
            {images.map((l) => (
              <option key={l.contentRef} value={l.contentRef}>
                {l.label}
              </option>
            ))}
          </select>
        </label>
        <label>
          {t('moving（要動的）')}
          <select value={form.movingSeriesId} onChange={(e) => set({ movingSeriesId: e.target.value })} data-field="reg-moving">
            {images.map((l) => (
              <option key={l.contentRef} value={l.contentRef}>
                {l.label}
              </option>
            ))}
          </select>
        </label>
      </div>
      <div className="slab-row reg-form">
        <label>
          {t('類型')}
          <select value={form.type} onChange={(e) => set({ type: e.target.value as RegistrationForm['type'] })} data-field="reg-type">
            <option value="rigid">{t('剛性（6 自由度）')}</option>
            <option value="deformable">{t('形變（先剛性）')}</option>
          </select>
        </label>
        {form.type === 'deformable' && (
          <>
            <label title={t('demons：同模態（CT 對 CT、CBCT 先做 HU 對齊）；B-spline：平滑的控制點網格；MIND：不同模態（MR 對 CT），比的是邊緣的形狀、不是強度')}>
              {t('方法')}
              <select value={form.method} onChange={(e) => setForm((f) => withMethod(f, e.target.value as RegistrationForm['method']))} data-field="reg-method">
                <option value="demons">demons</option>
                <option value="bspline">B-spline</option>
                <option value="mind">{t('MIND（不同模態）')}</option>
              </select>
            </label>
            <label title={t('形變配準的工作網格（mm）：越細越慢')}>
              {t('網格')}
              <select value={form.gridMm} onChange={(e) => set({ gridMm: Number(e.target.value) })} data-field="reg-grid">
                {GRID_CHOICES.map((g) => (
                  <option key={g} value={g}>
                    {g} mm
                  </option>
                ))}
              </select>
            </label>
            <label title={t('形變前的剛性：先跑一次剛性配準，或直接用目前的對位')}>
              {t('剛性')}
              <select value={form.rigid} onChange={(e) => set({ rigid: e.target.value as RegistrationForm['rigid'] })} data-field="reg-rigid">
                <option value="run">{t('先配準')}</option>
                <option value="current">{t('用目前的對位')}</option>
              </select>
            </label>
          </>
        )}
        <label title={t('相似度只在這個區域算（形變時也只在它附近變形）')}>
          {t('區域')}
          <select value={form.region} onChange={(e) => set({ region: e.target.value })} data-field="reg-region">
            <option value="body">{t('身體')}</option>
            <option value="none">{t('整個影像')}</option>
            {api.state.structures.map((s) => (
              <option key={s.structureId} value={s.structureId}>
                {s.name ?? s.structureId}
              </option>
            ))}
          </select>
        </label>
        <label title={t('起點：目前的對位，或兩組影像的強度質心（差很多時）')}>
          {t('起點')}
          <select value={form.start} onChange={(e) => set({ start: e.target.value as RegistrationForm['start'] })} data-field="reg-start">
            <option value="current">{t('目前的對位')}</option>
            <option value="moments">{t('質心對齊')}</option>
          </select>
        </label>
        <button type="button" className="reset submit" disabled={problem !== null || busy !== null} title={problem ?? ''} onClick={() => void run()} data-action="registration-run">
          {busy === 'submit' ? t('送出中…') : t('開始配準')}
        </button>
      </div>
      {warning && (
        <p className="small warn" data-field="reg-method-warning">
          {warning}
        </p>
      )}
      {jobs.map((j) => {
        const r = j.registration;
        return (
          <div key={j.job_id} className="reg-job" data-job={j.job_id} data-status={j.status}>
            <div className="slab-row">
              <span>
                {j.summary.type === 'deformable' ? t('形變') : t('剛性')}: {label(j.summary.moving_series_id)} → {label(j.summary.fixed_series_id)}
              </span>
              <span className="muted small">{jobStatusText(j)}</span>
              {isActive(j) && (
                <button type="button" className="reset" disabled={busy !== null} onClick={() => void cancel(j)} data-action="registration-cancel">
                  {t('取消')}
                </button>
              )}
              {!isActive(j) && (
                <button type="button" className="reset" onClick={() => setDismissed((d) => [...d, j.job_id])} title={t('不要這個結果（不改任何東西）')}>
                  {t('不要')}
                </button>
              )}
            </div>
            {isActive(j) && <progress max={100} value={j.percent} />}
            {r && (
              <>
                <table className="reg-metrics small">
                  <tbody>
                    {metricRows(r, jobCross(j)).map((m) => (
                      <tr key={m.label} className={m.warn ? 'warn' : ''}>
                        <td>{m.label}</td>
                        <td>{m.value}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                {r.landmarks && <TreTableView table={r.landmarks} />}
                <div className="slab-row">
                  {r.type === 'rigid' ? (
                    <>
                      <button type="button" className="reset" onClick={() => preview(j)} title={t('當成對位的覆寫先看（不改後端）')} data-action="registration-preview">
                        {t('預覽')}
                      </button>
                      <button type="button" className="reset submit" disabled={busy !== null} onClick={() => void accept(j, true)} data-action="registration-accept">
                        {t('接受（換掉對位）')}
                      </button>
                    </>
                  ) : (
                    <>
                      <button type="button" className="reset submit" disabled={busy !== null} onClick={() => void accept(j, false)} data-action="registration-save">
                        {t('存成病例的配準')}
                      </button>
                      <button type="button" className="reset" disabled={busy !== null} onClick={() => void accept(j, true)} title={t('存起來，並用它的剛性部分當病例的對位')}>
                        {t('存並套用剛性部分')}
                      </button>
                    </>
                  )}
                </div>
              </>
            )}
          </div>
        );
      })}
      {entries.length > 0 && (
        <ul className="reg-entries">
          {entries.map((e) => {
            const deformable = e.kind === 'deformable';
            const id = e.registration_id;
            return (
              <li key={id} className={`reg-entry${open === id ? ' selected' : ''}`} data-registration={id}>
                <button type="button" className="dose-object-name" aria-pressed={open === id} onClick={() => setOpen(open === id ? null : id)}>
                  {entryTitle(e)}
                </button>
                {open === id && (
                  <div className="reg-entry-details small">
                    {e.metrics.deformable && <p className="muted">{metricRows({ type: 'deformable', matrix: [], translation_mm: e.translation_mm ?? [], rotation_deg: e.rotation_deg ?? 0, deformable: e.metrics.deformable }, entryCross(e)).slice(2).map((m) => `${m.label} ${m.value}`).join(' · ')}</p>}
                    <div className="buttons small">
                      {deformable && (
                        <>
                          <button type="button" disabled={busy !== null} onClick={() => void display(e, 'magnitude')} title={t('位移大小 |u|（mm）的色階')}>
                            |u|
                          </button>
                          <button type="button" disabled={busy !== null} onClick={() => void display(e, 'jacobian')} title={t('Jacobian 行列式：< 1 收縮、> 1 擴張、≤ 0 摺疊')}>
                            Jacobian
                          </button>
                          <button type="button" aria-pressed={gridFor === id} onClick={() => setGridFor(gridFor === id ? null : id)} title={t('在 2D 畫面上畫變形網格線（每 10 mm）')} data-action="registration-grid">
                            {t('網格線')}
                          </button>
                        </>
                      )}
                      <button type="button" disabled={busy !== null} onClick={() => void display(e, 'warped_image')} title={t('moving 影像照這個配準變形到 fixed 的解剖，跟 fixed 融合比較')}>
                        {t('變形後的影像')}
                      </button>
                      <button type="button" disabled={busy !== null} onClick={() => void propagate(e)} title={t('看得見的結構傳到另一個空間（名稱加「(DIR)」、待審）')}>
                        {t('傳結構')}
                      </button>
                      <button type="button" disabled={busy !== null} onClick={() => void loadTre(e)}>
                        {t('地標 TRE')}
                      </button>
                      <button type="button" disabled={busy !== null} onClick={() => void align(e)} title={t('用這個配準的剛性部分當病例的對位')}>
                        {t('當成對位')}
                      </button>
                      {e.source !== 'dicom' && (
                        <>
                          <button type="button" disabled={busy !== null} onClick={() => void exportDicom(e)} title={deformable ? t('存成 Deformable Spatial Registration（DICOM）') : t('存成 Spatial Registration（DICOM）')}>
                            {t('存成 DICOM')}
                          </button>
                          <button type="button" disabled={busy !== null} onClick={() => void remove(e)}>
                            {t('刪除')}
                          </button>
                        </>
                      )}
                    </div>
                    {tre[id] && <TreTableView table={tre[id]} />}
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}
