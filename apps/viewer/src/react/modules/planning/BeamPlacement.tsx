/**
 * 逆向計畫的射束：射束表（一開始就攤開 —— 沒自訂時顯示最佳化會用的預設方向，改任何一個就變成自訂）、
 * 影像上畫射束（中心軸、名稱與機架角；弧畫成刻度環）、`planning-beam-drag` 工具在影像上拖曳、選中射束的 BEV 預覽。
 *
 * 幾何（等中心、擺位、預設方向）問後端的 `beam-setup` —— 跟最佳化用同一套規則；畫線與拖曳在前端算（`beamGeometry`）。
 */

import { useEffect, useMemo, useRef, useState } from 'react';

import type { OverlayPaintContext, Vec3, ViewerApi } from '../../../core';
import { t } from '../../../core/i18n';
import { backendMessage } from '../../../core/transport/errors';
import { ISO_COLOR } from '../plan/model';
import { arcAngles, beamOrigin, DRAG_PLANE_COS, dirToPrimary, isAutoName, rotationAxisPrimary, sourceDirLps, sourcePrimary, type BeamSetup } from './beamGeometry';
import { PLANNING_BEAM_PARAMS_KEY, PLANNING_BEAM_TOOL, type BeamToolBridge, type BeamToolState } from './beamTool';
import {
  EDW_ANGLES,
  ELECTRON_BEAM,
  ELECTRON_ENERGY_CHOICES,
  equispacedBeams,
  IMPT_DEFAULT_BEAMS,
  isElectron,
  isImpt,
  PLANNING_MODULE_ID,
  usesArcs,
  wedgeKey,
  withWedgeKey,
  type GoalSet,
  type PlanningModuleState,
  type Scenario,
  type ScenarioBeam,
} from './model';
import { PlanningBev } from './PlanningBev';

/** 射束的顏色（跟 3D 的射束、計畫面板的弧刻度同一組）。 */
export const BEAM_COLORS = ['#6c9cff', '#ffa050', '#8cd973', '#d980f2', '#59d9d9', '#f2737f'] as const;
/** 等中心離目前切面超過這個（mm）：射束畫成虛線（是投影，不在這張切面上）。 */
const ON_PLANE_MM = 2;
/** 弧刻度環上的取樣點離等中心的距離（mm；只拿來決定畫面上的方向）。 */
const ARC_PROBE_MM = 100;

interface OverlayData {
  readonly origin: Vec3;
  readonly sources: readonly Vec3[];
  /** 每個射束的機架旋轉軸（primary）：只畫在法線跟它平行的格子（其他切面上是一條條疊在一起的投影）。 */
  readonly axes: readonly Vec3[];
  readonly labels: readonly string[];
  readonly selected: number;
  /** 每條弧的取樣點（primary）、旋轉軸與名稱。 */
  readonly arcs: readonly { readonly points: readonly Vec3[]; readonly axis: Vec3; readonly label: string }[];
}

/** 這一格的法線跟旋轉軸平行（射束在這張切面上轉）。 */
function inPlane(axis: Vec3, normal: readonly number[]): boolean {
  return Math.abs(axis[0] * normal[0]! + axis[1] * normal[1]! + axis[2] * normal[2]!) >= DRAG_PLANE_COS;
}

/** 影像上的標籤：自動取的名稱（`G045`）就是角度；自己取的名稱再加角度。 */
export function beamLabel(b: Pick<ScenarioBeam, 'name' | 'gantry_deg'>): string {
  return isAutoName(b.name) ? b.name : `${b.name} ${+b.gantry_deg.toFixed(1)}°`;
}

function setupKey(studyId: string | null, s: Scenario, draft: GoalSet): string {
  const rx = draft.prescription.filter((p) => p.structure_id && p.dose_gy).map((p) => `${p.structure_id}:${p.dose_gy}`);
  return JSON.stringify([studyId, s.technique, s.plan_sop_uid, s.isocenter, rx]);
}

/** 問後端這個情境的幾何；情境的技術、計畫、等中心或處方變了才重問。 */
function useBeamSetup(api: ViewerApi, scenario: Scenario, draft: GoalSet): { setup: BeamSetup | null; error: string | null } {
  const { http } = api;
  const { studyId } = api.state;
  const key = setupKey(studyId, scenario, draft);
  const [state, setState] = useState<{ key: string; setup: BeamSetup | null; error: string | null }>({ key: '', setup: null, error: null });
  const argsRef = useRef({ scenario, draft });
  argsRef.current = { scenario, draft };
  useEffect(() => {
    if (!studyId) return undefined;
    let cancelled = false;
    const { scenario: s, draft: d } = argsRef.current;
    const body = {
      scenario: { technique: s.technique, plan_sop_uid: s.plan_sop_uid, isocenter: s.isocenter },
      prescription: d.prescription.filter((p) => p.structure_id && p.dose_gy).map((p) => ({ structure_id: p.structure_id, dose_gy: p.dose_gy })),
    };
    http.postJson<BeamSetup>(`/studies/${encodeURIComponent(studyId)}/planning/beam-setup`, body).then(
      (setup) => !cancelled && setState({ key, setup, error: null }),
      (e: unknown) => !cancelled && setState({ key, setup: null, error: backendMessage(e) }),
    );
    return () => {
      cancelled = true;
    };
  }, [key, studyId, http]);
  return state.key === key ? { setup: state.setup, error: state.error } : { setup: state.setup, error: null };
}

/** 最佳化會用的射束：自訂的，沒有就是後端說的預設（臨床計畫的，或等角度 7 個）。 */
export function effectiveBeams(scenario: Scenario, setup: BeamSetup | null): readonly ScenarioBeam[] {
  if (scenario.beams.length > 0) return scenario.beams;
  if (setup !== null) return setup.default_beams;
  if (isImpt(scenario)) return [];
  return scenario.plan_sop_uid ? [] : equispacedBeams(7);
}

export function BeamPlacement({ api, scenario, setScenario, draft }: { api: ViewerApi; scenario: Scenario; setScenario: (s: Scenario) => void; draft: GoalSet }): React.JSX.Element {
  const st = (api.state.modules[PLANNING_MODULE_ID] as PlanningModuleState | undefined) ?? {};
  const setSt = (patch: Partial<PlanningModuleState>): void => api.commands.setModuleState(PLANNING_MODULE_ID, patch);
  const { setup, error } = useBeamSetup(api, scenario, draft);
  const opts = scenario.options;
  const arcsMode = usesArcs(scenario);
  const electron = isElectron(scenario);
  const autoAngles = (opts.auto_angles ?? 0) > 0 || (isImpt(scenario) && scenario.beams.length === 0 && (setup?.default_beams.length ?? 0) === 0);
  const autoGantry = electron && (opts.auto_gantry ?? true);
  const beams = effectiveBeams(scenario, setup);
  const custom = scenario.beams.length > 0;
  const selected = Math.min(Math.max(0, st.beamIndex ?? 0), Math.max(0, beams.length - 1));
  const showBeams = st.showBeams !== false;
  const origin = setup ? beamOrigin(setup) : null;
  const dragging = api.state.activeToolId === PLANNING_BEAM_TOOL;
  const setBeams = (b: readonly ScenarioBeam[]): void => setScenario({ ...scenario, beams: [...b] });
  const setBeam = (i: number, patch: Partial<ScenarioBeam>): void => setBeams(beams.map((b, k) => (k === i ? { ...b, ...patch } : b)));
  const newBeam = (): ScenarioBeam => (electron ? { ...ELECTRON_BEAM, name: `E${beams.length + 1}` } : { name: `B${beams.length + 1}`, gantry_deg: 0, collimator_deg: 0, couch_deg: 0 });

  // ── 拖曳工具的橋：建一次，內容每次 render 更新 ───────────────────────────────
  const toolState: BeamToolState | null =
    setup && origin && !arcsMode && !autoAngles && setup.supported_position
      ? { setup, origin, beams, canAdd: !electron, template: electron ? ELECTRON_BEAM : { name: '', gantry_deg: 0, collimator_deg: 0, couch_deg: 0 }, canRotate: !autoGantry }
      : null;
  const stateRef = useRef(toolState);
  stateRef.current = toolState;
  const actionsRef = useRef({ setBeams, select: (i: number) => setSt({ beamIndex: i }) });
  actionsRef.current = { setBeams, select: (i: number) => setSt({ beamIndex: i }) };
  const bridge = useMemo<BeamToolBridge>(
    () => ({
      current: () => stateRef.current,
      select: (i) => actionsRef.current.select(i),
      setBeams: (b) => actionsRef.current.setBeams(b),
    }),
    [],
  );
  const { setToolParams, setActiveTool } = api.commands;
  const activeRef = useRef(api.state.activeToolId);
  activeRef.current = api.state.activeToolId;
  useEffect(() => {
    setToolParams({ [PLANNING_BEAM_PARAMS_KEY]: bridge });
    return () => {
      setToolParams({ [PLANNING_BEAM_PARAMS_KEY]: null });
      if (activeRef.current === PLANNING_BEAM_TOOL) setActiveTool('navigate');
    };
  }, [bridge, setToolParams, setActiveTool]);
  // 弧、自動選角：沒有可以拖的射束 → 工具收起來
  useEffect(() => {
    if (toolState === null && dragging) setActiveTool('navigate');
  }, [toolState === null, dragging, setActiveTool]); // eslint-disable-line react-hooks/exhaustive-deps -- 只看有沒有

  // ── 影像上的射束 ──────────────────────────────────────────────────────────────
  const arcs = arcsMode ? (scenario.arcs?.length ? scenario.arcs : (setup?.default_arcs ?? [])) : [];
  const overlay: OverlayData | null = useMemo(() => {
    if (!showBeams || setup === null || origin === null || !setup.supported_position) return null;
    if (arcsMode) {
      return {
        origin,
        sources: [],
        axes: [],
        labels: [],
        selected: -1,
        arcs: arcs.map((a) => ({
          label: a.name,
          axis: rotationAxisPrimary(setup, a.couch_deg),
          points: arcAngles(a).map((g) => {
            const d = dirToPrimary(setup, sourceDirLps(g, a.couch_deg, setup.patient_position));
            return [origin[0] + d[0] * ARC_PROBE_MM, origin[1] + d[1] * ARC_PROBE_MM, origin[2] + d[2] * ARC_PROBE_MM] as Vec3;
          }),
        })),
      };
    }
    if (autoAngles || autoGantry) return null;
    return {
      origin,
      sources: beams.map((b) => sourcePrimary(setup, origin, b)),
      axes: beams.map((b) => rotationAxisPrimary(setup, b.couch_deg)),
      labels: beams.map(beamLabel),
      selected,
      arcs: [],
    };
  }, [showBeams, setup, origin?.join(','), arcsMode, JSON.stringify(arcs), autoAngles, autoGantry, JSON.stringify(beams), selected]); // eslint-disable-line react-hooks/exhaustive-deps -- 內容比對
  const overlayRef = useRef(overlay);
  overlayRef.current = overlay;
  const { overlay: overlays } = api;
  const repaintRef = useRef(api.commands.repaintOverlays);
  repaintRef.current = api.commands.repaintOverlays;
  useEffect(() => {
    const unregister = overlays.register({ id: 'planning.beams', order: 7, paint: (ctx) => paintBeams(ctx, overlayRef.current) });
    return () => {
      unregister();
      repaintRef.current();
    };
  }, [overlays]);
  useEffect(() => repaintRef.current(), [overlay]);

  const status = autoGantry
    ? t('機架角：自動選（關掉「自動選機架角」才能自己擺）')
    : autoAngles
      ? isImpt(scenario)
        ? t('射束：沒有質子計畫可照，最佳化時自動選方向')
        : t('自動選角：方向由最佳化挑（准直器、床、等中心照第一個射束）')
      : custom
        ? t('自訂 {n} 個射束', { n: beams.length })
        : scenario.plan_sop_uid
          ? t('預設：照臨床計畫（改任何一個就變成自訂）')
          : t('預設：等角度 {n} 個（改任何一個就變成自訂）', { n: beams.length });

  return (
    <div className="planning-beam-placement">
      <div className="slab-row">
        <label className="small" title={t('在 2D 影像上畫射束的中心軸（名稱、機架角）；VMAT、順形弧畫弧走過的範圍')}>
          <input type="checkbox" checked={showBeams} onChange={(e) => setSt({ showBeams: e.target.checked })} data-field="planning-show-beams" /> {t('影像上顯示射束')}
        </label>
        {!arcsMode && (
          <button
            type="button"
            aria-pressed={dragging}
            disabled={toolState === null && !dragging}
            onClick={() => setActiveTool(dragging ? 'navigate' : PLANNING_BEAM_TOOL)}
            data-action="planning-beam-drag"
            title={t('在軸向影像上按住射束拖曳 ＝ 轉機架角；按在空白處 ＝ 在那個方向加一個射束。Shift 對齊 5°')}
          >
            {dragging ? t('結束拖曳') : t('在影像上拖曳射束')}
          </button>
        )}
        {setup && origin && (
          <button type="button" onClick={() => api.commands.moveCrosshair(origin)} data-action="planning-go-iso" title={t('十字線移到射束穿過的點（等中心；電子是 target 的中心）')}>
            {electron ? t('到 target 中心') : t('到 ISO')}
          </button>
        )}
      </div>
      {error && <p className="muted small">{t('射束的位置算不出來：{msg}', { msg: error })}</p>}
      {setup && !setup.supported_position && <p className="muted small">{t('病人擺位 {p}：不支援在影像上畫射束', { p: setup.patient_position })}</p>}
      {setup && setup.isocenter_lps && !arcsMode && (
        <p className="muted small">
          {t('等中心 ({xyz}) mm · {pos}', { xyz: setup.isocenter_lps.map((v) => v.toFixed(1)).join(', '), pos: setup.patient_position })}
        </p>
      )}
      {!arcsMode && (
        <>
          <div className="slab-row">
            <span className="muted small" data-field="planning-beams-status">{status}</span>
            {!electron &&
              (isImpt(scenario) ? [2, 3] : [5, 7, 9]).map((n) => (
                <button key={n} type="button" onClick={() => setScenario({ ...scenario, beams: isImpt(scenario) && n === 2 ? [...IMPT_DEFAULT_BEAMS] : equispacedBeams(n) })} data-action={`planning-beams-${n}`}>
                  {t('等角度 {n} 個', { n })}
                </button>
              ))}
            {custom && !electron && (
              <button type="button" onClick={() => setScenario({ ...scenario, beams: [] })} data-action="planning-beams-default">
                {t('清除（用預設）')}
              </button>
            )}
            {scenario.technique === 'imrt' && (
              <select value={opts.auto_angles ?? 0} onChange={(e) => setScenario({ ...scenario, options: { ...opts, auto_angles: Number(e.target.value) } })} aria-label={t('自動選角')} data-field="planning-auto-angles" title={t('從每 20° 一個的共面候選方向一起最佳化，挑對 target 貢獻最大的幾個（准直器、床、等中心照第一個射束）')}>
                <option value={0}>{t('不自動選角')}</option>
                {[5, 7, 9].map((n) => (
                  <option key={n} value={n}>
                    {t('自動選 {n} 個方向', { n })}
                  </option>
                ))}
              </select>
            )}
          </div>
          {beams.length > 0 && (
            <table className="planning-beams">
              <thead>
                <tr>
                  <th>{t('名稱')}</th>
                  <th>{t('機架')}</th>
                  <th>{t('准直器')}</th>
                  <th>{t('床')}</th>
                  {scenario.technique === '3dcrt' && <th>{t('楔形')}</th>}
                  {electron && <th>{t('能量')}</th>}
                  {electron && <th>{t('SSD cm')}</th>}
                  <th />
                </tr>
              </thead>
              <tbody>
                {beams.map((b, i) => (
                  <tr key={i} data-beam={i} className={i === selected ? 'selected' : undefined} onFocus={() => i !== selected && setSt({ beamIndex: i })} onClick={() => i !== selected && setSt({ beamIndex: i })}>
                    <td>
                      <input type="text" value={b.name} onChange={(e) => setBeam(i, { name: e.target.value })} aria-label={t('射束名稱')} style={{ borderLeftColor: i === selected ? ISO_COLOR : BEAM_COLORS[i % BEAM_COLORS.length] }} />
                    </td>
                    {(['gantry_deg', 'collimator_deg', 'couch_deg'] as const).map((k) => (
                      <td key={k}>
                        <input type="number" step={1} value={Math.round(b[k] * 10) / 10} onChange={(e) => setBeam(i, { [k]: Number(e.target.value) })} aria-label={k} data-field={`planning-beam-${k}`} disabled={(k === 'gantry_deg' && autoGantry) || autoAngles} />
                      </td>
                    ))}
                    {scenario.technique === '3dcrt' && (
                      <td>
                        <select value={wedgeKey(b)} onChange={(e) => setBeams(beams.map((x, k) => (k === i ? withWedgeKey(x, e.target.value) : x)))} aria-label={t('楔形')} data-field="planning-beam-wedge" title={t('動態楔形（EDW）：IN ＝ Y1 jaw 移動、OUT ＝ Y2；有楔形的射束不加 field-in-field 子野')}>
                          <option value="">{t('無')}</option>
                          {EDW_ANGLES.flatMap((a) =>
                            (['IN', 'OUT'] as const).map((o) => (
                              <option key={`${a}-${o}`} value={`${a}-${o}`}>
                                {`EDW ${a}° ${o}`}
                              </option>
                            )),
                          )}
                        </select>
                      </td>
                    )}
                    {electron && (
                      <td>
                        <select value={b.energy_mev ?? 0} onChange={(e) => setBeam(i, { energy_mev: Number(e.target.value) })} aria-label={t('能量')} data-field="planning-beam-energy">
                          {ELECTRON_ENERGY_CHOICES.map((v) => (
                            <option key={v} value={v}>
                              {v ? `${v} MeV` : t('自動')}
                            </option>
                          ))}
                        </select>
                      </td>
                    )}
                    {electron && (
                      <td>
                        <input type="number" step={1} min={90} max={120} value={(b.ssd_mm ?? 1000) / 10} onChange={(e) => setBeam(i, { ssd_mm: Number(e.target.value) * 10 })} aria-label={t('SSD cm')} data-field="planning-beam-ssd" />
                      </td>
                    )}
                    <td>
                      <button type="button" disabled={autoAngles || beams.length <= 1} onClick={(e) => { e.stopPropagation(); setBeams(beams.filter((_, k) => k !== i)); }} aria-label={t('刪除')} data-action="planning-beam-delete">
                        ×
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
          {!autoAngles && (
            <button type="button" onClick={() => setBeams([...beams, newBeam()])} data-action="planning-add-beam">
              {t('加一個射束')}
            </button>
          )}
          {setup && origin && beams[selected] && !autoAngles && !autoGantry && (
            <PlanningBev api={api} setup={setup} beam={beams[selected]} draft={draft} electron={electron} on={st.showBev !== false} setOn={(on) => setSt({ showBev: on })} />
          )}
        </>
      )}
    </div>
  );
}

/** 畫射束（overlay painter）：中心軸從等中心往射源畫實線、往出口畫淡虛線；名稱與機架角寫在射源那一側。 */
function paintBeams(pc: OverlayPaintContext, d: OverlayData | null): void {
  if (d === null) return;
  const g = pc.ctx;
  const o = pc.project(d.origin);
  const short = Math.min(pc.width, pc.height);
  const far = Math.hypot(pc.width, pc.height);
  const scale = Math.max(1, short / 600);
  const offPlane = Math.abs(pc.signedDistanceMm(d.origin)) > ON_PLANE_MM;
  g.font = `${Math.round(11 * scale)}px system-ui, sans-serif`;
  g.textBaseline = 'middle';
  const normal = pc.camera.viewPlaneNormal;
  d.sources.forEach((src, i) => {
    if (!inPlane(d.axes[i]!, normal)) return;
    const p = pc.project(src);
    const len = Math.hypot(p.x - o.x, p.y - o.y);
    if (len < 1) return; // 射束跟切面垂直：畫不出方向
    const ux = (p.x - o.x) / len;
    const uy = (p.y - o.y) / len;
    const sel = i === d.selected;
    const color = sel ? ISO_COLOR : BEAM_COLORS[i % BEAM_COLORS.length]!;
    g.strokeStyle = color;
    g.fillStyle = color;
    // 出口（淡虛線）
    g.globalAlpha = offPlane ? 0.3 : 0.45;
    g.lineWidth = scale;
    g.setLineDash([4 * scale, 4 * scale]);
    g.beginPath();
    g.moveTo(o.x, o.y);
    g.lineTo(o.x - ux * far, o.y - uy * far);
    g.stroke();
    // 入射（實線；等中心不在這張切面上 → 虛線）
    g.globalAlpha = offPlane ? 0.6 : 1;
    g.lineWidth = (sel ? 2.5 : 1.5) * scale;
    g.setLineDash(offPlane ? [8 * scale, 5 * scale] : []);
    g.beginPath();
    g.moveTo(o.x, o.y);
    g.lineTo(o.x + ux * far, o.y + uy * far);
    g.stroke();
    g.setLineDash([]);
    const r = short * 0.42;
    const hx = o.x + ux * r;
    const hy = o.y + uy * r;
    g.beginPath();
    g.arc(hx, hy, (sel ? 5 : 3.5) * scale, 0, Math.PI * 2);
    g.fill();
    const text = d.labels[i] ?? '';
    const tx = hx + (ux >= 0 ? 8 : -8) * scale;
    g.textAlign = ux >= 0 ? 'left' : 'right';
    g.lineWidth = 3 * scale;
    g.strokeStyle = '#000000b0';
    g.globalAlpha = 1;
    g.strokeText(text, tx, hy);
    g.fillText(text, tx, hy);
  });
  // 弧：刻度環（每條往外錯開一點），終點畫箭頭
  d.arcs.forEach((arc, k) => {
    if (!inPlane(arc.axis, normal)) return;
    const r = short * (0.3 + 0.035 * k);
    const color = BEAM_COLORS[k % BEAM_COLORS.length]!;
    g.strokeStyle = color;
    g.fillStyle = color;
    g.globalAlpha = offPlane ? 0.6 : 1;
    g.lineWidth = 2 * scale;
    g.setLineDash(offPlane ? [8 * scale, 5 * scale] : []);
    let last: { x: number; y: number; ux: number; uy: number } | null = null;
    let first: { x: number; y: number; ux: number } | null = null;
    g.beginPath();
    for (const w of arc.points) {
      const p = pc.project(w);
      const len = Math.hypot(p.x - o.x, p.y - o.y);
      if (len < 1) continue;
      const ux = (p.x - o.x) / len;
      const uy = (p.y - o.y) / len;
      const x = o.x + ux * r;
      const y = o.y + uy * r;
      if (last === null) g.moveTo(x, y);
      else g.lineTo(x, y);
      if (first === null) first = { x, y, ux };
      last = { x, y, ux, uy };
    }
    g.stroke();
    g.setLineDash([]);
    if (last !== null && arc.points.length >= 2) {
      const prev = pc.project(arc.points[arc.points.length - 2]!);
      const pl = Math.hypot(prev.x - o.x, prev.y - o.y) || 1;
      const px = o.x + ((prev.x - o.x) / pl) * r;
      const py = o.y + ((prev.y - o.y) / pl) * r;
      const dl = Math.hypot(last.x - px, last.y - py) || 1;
      const dx = (last.x - px) / dl;
      const dy = (last.y - py) / dl;
      const a = 9 * scale;
      g.beginPath();
      g.moveTo(last.x + dx * a * 0.4, last.y + dy * a * 0.4);
      g.lineTo(last.x - dx * a - dy * a * 0.6, last.y - dy * a + dx * a * 0.6);
      g.lineTo(last.x - dx * a + dy * a * 0.6, last.y - dy * a - dx * a * 0.6);
      g.closePath();
      g.fill();
    }
    if (first !== null) {
      g.textAlign = first.ux >= 0 ? 'left' : 'right';
      g.lineWidth = 3 * scale;
      g.strokeStyle = '#000000b0';
      g.strokeText(arc.label, first.x + (first.ux >= 0 ? 6 : -6) * scale, first.y);
      g.fillText(arc.label, first.x + (first.ux >= 0 ? 6 : -6) * scale, first.y);
    }
  });
}
