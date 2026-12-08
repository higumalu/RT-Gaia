/**
 * 教學：各種技術與細部功能（中文介面、中文字幕）。接在「從零做一個計畫」（scenes-tutorial.mjs）之後：
 * 錄影站裡已經有 PROTEAS P21 的 CT、RTSTRUCT 與存好的條件組「P21 SRS 20Gy×1」。
 *
 *   node scripts/demo/record.mjs --set techniques --lang zh-TW --out <dir> [--scenes x-beams]
 *   node scripts/demo/render.mjs --set techniques --lang zh-TW --out <dir> --out-name techniques.mp4
 *
 * 每一幕邊錄邊檢查（射束表的值、影像上畫出來的射束、BEV 的角度…），不對就丟例外、停下來 —— 也是瀏覽器驗收。
 * 病例的影像沒去臉 → 只出軸向、冠狀與 BEV，不出 3D、不出矢狀。
 */
import { sleep } from './lib/screen.mjs';
import { helpers } from './scenes.mjs';
import { thelpers } from './scenes-tutorial.mjs';
import { vhelpers } from './scenes-validation.mjs';

const { cell, onlyStructures, ensureUser, goToSlice, typeInto, waitViewer, rowWith, setRange } = helpers;
const { act, field, optionText, freshLibrary, setLayout, toggle, point, setSelect, SEARCH, PROTEAS, PLANNING } = vhelpers;
const { pick, showOptions, addGoal, smooth, LAYOUT, KEEP, PTVS, PTV_SLICES, RS } = thelpers;

/** 一組情境切成幾支影片：`render.mjs --scenes <這支的幕>` 依第一幕挑片頭。 */
export const VIDEOS = [
  { name: 'beams', title: '自己擺射束（IMRT）', sub: '射束表 → 影像上拖曳 → BEV 預覽 → 照自己擺的方向最佳化', scenes: ['x-beams', 'x-imrt'] },
  { name: 'vmat', title: 'VMAT（旋轉弧）', sub: '弧的設定與選項 → 最佳化 → 看控制點的葉片動作', scenes: ['x-vmat', 'x-vmat-mlc'] },
  { name: '3dcrt', title: '3D 順形', sub: '固定角度、楔形、field-in-field → 只最佳化 MU', scenes: ['x-3dcrt'] },
  { name: 'dca', title: '順形弧（DCA）', sub: '弧的開口照 target 投影 → 每度 MU 固定或分段', scenes: ['x-dca'] },
  { name: 'electron', title: '電子（正向計畫）', sub: '能量、cutout、施源器、SSD 自動決定 → Monte Carlo', scenes: ['x-electron'] },
  { name: 'impt', title: 'IMPT（質子，研究用）', sub: 'spot、穩健最佳化（擺位 ＋ 射程）→ 質子 Monte Carlo', scenes: ['x-impt'] },
  { name: 'details', title: '條件的細節與結果判讀', sub: '指標與參數 → 做不到的硬限制怎麼報告 → 用條件評估劑量 → 空氣裡的劑量', scenes: ['x-goals', 'x-conflict', 'x-eval', 'x-air'] },
];

export const CARDS = (ids) => {
  const v = VIDEOS.find((x) => x.scenes.includes(ids[0])) ?? VIDEOS[0];
  return {
    title: [`RT-Gaia 教學：${v.title}`, v.sub, '研究用軟體，不是醫療器材'],
    ending: [
      'RT-Gaia',
      '建議計畫是實驗用、未核可的 RTPLAN：要在臨床 TPS 匯入、重算、修改與核可',
      'PROTEAS 腦轉移資料集（Flouri et al., Zenodo, CC BY 4.0）',
      '射束模型是示範模型 —— 研究用軟體，不是醫療器材',
    ],
  };
};

const GOALSET = 'P21 SRS 20Gy×1';
const BEAMS = `document.querySelector('.planning-beam-placement')`;
const ROWS = `[...${BEAMS}.querySelectorAll('table.planning-beams tbody tr')]`;
const BEV = `${BEAMS}.querySelector('.planning-bev')`;
/** 選中射束的顏色（`ISO_COLOR`）與第一個射束的顏色（弧也用它）。 */
const GOLD = [244, 197, 66];
const BLUE = [108, 156, 255];

const check = (ok, what) => {
  if (!ok) throw new Error(`檢查沒過：${what}`);
};

/** 射束表：每列的名稱與機架角。 */
const beamRows = (s) =>
  s.evaluate(`${ROWS}.map((r) => ({ name: r.querySelector('input[type=text]').value, gantry: Number(r.querySelector('[data-field="planning-beam-gantry_deg"]').value), selected: r.classList.contains('selected') }))`);

/** 不錄的：開條件組（依名稱）。 */
async function openGoalset(s, name) {
  const ok = await s.evaluate(`(() => {
    const sel = document.querySelector('[data-field="planning-goalset"]');
    const o = [...sel.options].find((x) => x.textContent.includes(${JSON.stringify(name)}));
    if (!o) return false;
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, o.value);
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  if (!ok) throw new Error(`沒有條件組 ${name}（先錄 tutorial）`);
  await s.waitFor(`document.querySelectorAll('.planning-goal-list > li').length >= 5`, '條件清單', 30000);
  await sleep(800);
}

/** 不錄的：開病例、版面、只顯示要用的結構、打開逆向計畫、開條件組、到 PTV 那一張。 */
export async function openPlanning(s, ctx) {
  await ensureUser(s, ctx, 'physicist');
  await openCase(s, ctx);
  await setLayout(s, LAYOUT);
  await onlyStructures(s, KEEP);
  await toggle(s, s.button('計畫'), false);
  await toggle(s, act('planning-toggle'), true);
  await s.waitFor(`!!${PLANNING}`, '逆向計畫面板');
  await openGoalset(s, GOALSET);
  await goToSlice(s, '軸向', PTV_SLICES[1]);
}

/** 指標放到某一點、讀座標讀數（primary 世界座標 mm）。 */
async function readWorld(s, x, y) {
  s.xdo('mousemove', Math.round(x) + 1, Math.round(y));
  await sleep(120);
  s.xdo('mousemove', Math.round(x), Math.round(y));
  await sleep(250);
  const nums = ((await s.evaluate(`document.querySelector('.probe-world')?.textContent ?? ''`)).match(/-?\d+(?:\.\d+)?/g) ?? []).map(Number);
  return nums.length >= 3 ? nums.slice(0, 3) : null;
}

/** 軸向格：世界座標 (x, y) → 螢幕 px。用讀數量三個點解出換算（版面、縮放都不用寫死）。 */
async function axialMapping(s) {
  const b = await s.box(cell('軸向'));
  const d = 100;
  const o = await readWorld(s, b.x, b.y);
  const px = await readWorld(s, b.x + d, b.y);
  const py = await readWorld(s, b.x, b.y + d);
  if (!o || !px || !py) throw new Error('讀不到座標（指標不在影像上？）');
  // 螢幕 → 世界：[wx, wy] = o + M · [sx − b.x, sy − b.y]
  const m = [(px[0] - o[0]) / d, (py[0] - o[0]) / d, (px[1] - o[1]) / d, (py[1] - o[1]) / d];
  const det = m[0] * m[3] - m[1] * m[2];
  return (wx, wy) => {
    const dx = wx - o[0];
    const dy = wy - o[1];
    return { x: b.x + (m[3] * dx - m[1] * dy) / det, y: b.y + (-m[2] * dx + m[0] * dy) / det };
  };
}

/** 等中心（射束表上面那一行「等中心 (x, y, z) mm」）。 */
async function isocenter(s) {
  const text = await s.evaluate(`[...${BEAMS}.querySelectorAll('p')].map((p) => p.textContent).find((x) => x.startsWith('等中心')) ?? ''`);
  const nums = (text.match(/-?\d+(?:\.\d+)?/g) ?? []).map(Number);
  if (nums.length < 3) throw new Error(`讀不到等中心：${text}`);
  return nums.slice(0, 3);
}

/** HFS、床 0：機架角 g 的射源在等中心的哪個方向（LPS 的 x、y）。 */
const toward = (g) => [Math.sin((g * Math.PI) / 180), -Math.cos((g * Math.PI) / 180)];

/** 某一格的畫面裡有幾個像素接近這個顏色（overlay 有沒有畫出來）。 */
async function colorCount(s, label, rgb, tol = 40) {
  const r = await s.evaluate(`(() => { const b = (${cell(label)}).querySelector('.viewport-canvas-host').getBoundingClientRect(); return { x: b.left, y: b.top, width: b.width, height: b.height }; })()`);
  const { data } = await s.send('Page.captureScreenshot', { format: 'png', clip: { ...r, scale: 1 } });
  return s.evaluate(`new Promise((resolve) => { const img = new Image(); img.onload = () => { const c = document.createElement('canvas'); c.width = img.width; c.height = img.height; const g = c.getContext('2d'); g.drawImage(img, 0, 0); const d = g.getImageData(0, 0, c.width, c.height).data; let n = 0; for (let i = 0; i < d.length; i += 4) { if (Math.abs(d[i] - ${rgb[0]}) < ${tol} && Math.abs(d[i + 1] - ${rgb[1]}) < ${tol} && Math.abs(d[i + 2] - ${rgb[2]}) < ${tol}) n += 1; } resolve(n); }; img.src = 'data:image/png;base64,${data}'; })`);
}

/** BEV 預覽換到這個機架角了（DRR 回來）。 */
const waitBev = (s, gantry) => s.waitFor(`Math.abs(Number(${BEV}?.dataset.gantry) - ${gantry}) < 0.1`, `BEV 換到 ${gantry}°`, 30000);


const ROI_PANEL = `document.querySelector('.roi-panel')`;
const ROI_POST = `[...document.querySelectorAll('.roi-panel .roi-section')].find((x) => x.querySelector('.roi-section-title')?.textContent.trim() === '後處理')`;
/** 頭皮上的示範病灶：軸向第幾張到第幾張（中間內插）。 */
const SCALP_SLICES = [136, 148];
const SCALP = 'PTV_scalp';

/** 指標放到某一點、讀 CT 值（HU）。 */
async function huAt(s, x, y) {
  s.xdo('mousemove', Math.round(x) + 1, Math.round(y));
  await sleep(100);
  s.xdo('mousemove', Math.round(x), Math.round(y));
  await sleep(220);
  const m = (await s.evaluate(`document.querySelector('.probe-value')?.textContent ?? ''`)).match(/-?\d+(?:\.\d+)?/);
  return m ? Number(m[0]) : null;
}

/** 從軸向格中間（腦裡）往病人左側（+x）走，找到皮膚（HU 連兩點 < −400）；回皮膚往內約 5 mm 的世界座標。 */
async function scalpPoint(s) {
  const b = await s.box(cell('軸向'));
  const start = await readWorld(s, b.x, b.y);
  const toScreen = await axialMapping(s);
  let air = 0;
  for (let mm = 0; mm < 160; mm += 2) {
    const p = toScreen(start[0] + mm, start[1]);
    const hu = await huAt(s, p.x, p.y);
    air = hu !== null && hu < -400 ? air + 1 : 0;
    if (air >= 2) return [start[0] + mm - 2 - 2 - 2, start[1]];
  }
  throw new Error('找不到皮膚');
}

/** 錄得到的：新增一條硬限制（結構、指標、比較、數值；近似最大／最小用 0.03 cc）。 */
async function addConstraint(s, structure, { metric, op, value }) {
  const EDITOR = `document.querySelector('.planning-goal-editor')`;
  await pick(s, field('planning-add-structure'), await optionText(s, field('planning-add-structure'), structure));
  await s.clickOn(act('planning-add-goal'), '新增條件');
  await s.waitFor(`!!${EDITOR}`, '條件編輯器', 10000);
  await sleep(600);
  await setSelect(s, field('planning-goal-metric'), metric);
  await setSelect(s, field('planning-goal-op'), op);
  await typeInto(s, field('planning-goal-value'), value, '條件的值');
  await setSelect(s, field('planning-goal-role'), 'constraint');
  await sleep(600);
  await s.clickOn(act('planning-goal-done'), '完成');
  await sleep(800);
}

/** 錄得到的：勾選框點到想要的狀態（清單剛重畫時第一下可能沒點到 —— 沒變就再點）。 */
async function setChecked(s, expr, on, what) {
  for (let tries = 0; tries < 3 && (await s.evaluate(`(${expr}).checked`)) !== on; tries += 1) {
    await s.clickOn(expr, what);
    await sleep(800);
  }
  check((await s.evaluate(`(${expr}).checked`)) === on, `${what}：${on ? '勾起來' : '取消'}`);
}

/** 建議計畫（第一個可以照射的候選）。 */
const deliverable = (job) => `[...${job}.querySelectorAll('.planning-candidate')].find((c) => c.querySelector('strong')?.textContent.startsWith('建議計畫'))`;

/**
 * 錄得到的：按「開始最佳化」、等它跑完；回傳這個工作的選擇器。按下去之後就加速播放 —— 伺服器先準備資料
 * （結構換到計算網格）才把工作列出來，網格細的時候要一兩分鐘。
 */
async function optimize(s, rec, { speed = 60, cue = '在伺服器的 GPU 上跑（這一段加速播放）' } = {}) {
  const before = await s.evaluate(`[...document.querySelectorAll('.planning-jobs > li')].map((l) => l.dataset.job)`);
  await s.clickOn(act('planning-submit'), '開始最佳化');
  await sleep(1500);
  rec.mark('fast', 'begin', { speed });
  rec.cue(cue);
  const added = `[...document.querySelectorAll('.planning-jobs > li')].find((l) => !${JSON.stringify(before)}.includes(l.dataset.job))`;
  await s.waitFor(`!!${added}`, '工作出現', 600000);
  const job = `document.querySelector('.planning-jobs > li[data-job="${await s.evaluate(`${added}.dataset.job`)}"]')`;
  const t0 = Date.now();
  while (!(await s.evaluate(`${job}?.dataset.status === 'done'`))) {
    if (await s.evaluate(`${job}?.dataset.status === 'failed'`)) throw new Error(`最佳化失敗：${await s.evaluate(`${job}.innerText`)}`);
    if (Date.now() - t0 > 3600000) throw new Error('最佳化超過一小時');
    await sleep(2000);
  }
  rec.mark('fast', 'end');
  await sleep(800);
  return job;
}

/** 不錄的：已經顯示的劑量先關掉（新載入的劑量才不會跟上一個疊在一起）。 */
async function hideDoses(s) {
  await s.evaluate(`(() => { for (const c of document.querySelectorAll('.dose-row label.visibility input')) if (c.checked) c.click(); return true; })()`);
  await sleep(600);
}

/** 錄得到的：捲到建議計畫、逐段說明（`cues`：[字幕, 停幾毫秒]）、載入劑量。回傳建議計畫的文字。 */
async function review(s, rec, job, cues) {
  const c = deliverable(job);
  await s.waitFor(`!!${c}`, '建議計畫', 30000);
  await s.evaluate(smooth(c, 'center'));
  await sleep(1200);
  const text = await s.evaluate(`${c}.innerText`);
  for (const [cue, ms] of cues) {
    rec.cue(cue);
    await point(s, c, ms);
  }
  rec.cue('載入劑量：影像上看等劑量線，DVH 跟條件對照');
  await hideDoses(s);
  await s.clickOn(`${c}.querySelector('[data-action="planning-load"]')`, '載入劑量');
  await s.waitFor(`${c}.innerText.includes('已載入')`, '劑量載入', 180000);
  await sleep(2000);
  await point(s, cell('軸向'), 4000);
  return text;
}

/** 不錄的：這個病人在資料庫裡的 RTPLAN（series UID）。 */
async function planUids(ctx) {
  const cookie = `rtgaia_session=${await ctx.login('physicist')}`;
  const tree = await (await fetch(`${ctx.BE}/api/v1/library/series?patient_id=${encodeURIComponent(PROTEAS.patient)}&modality=RTPLAN`, { headers: { cookie } })).json();
  const out = new Set();
  const walk = (x) => {
    if (Array.isArray(x)) x.forEach(walk);
    else if (x && typeof x === 'object') {
      if (x.modality === 'RTPLAN' && typeof x.series_instance_uid === 'string') out.add(x.series_instance_uid);
      Object.values(x).forEach(walk);
    }
  };
  walk(tree);
  return [...out];
}

/** 錄得到的：建議計畫存入資料庫，等它出現在資料庫裡；回傳新計畫的 series UID。 */
async function saveToLibrary(s, rec, ctx, job) {
  const before = await planUids(ctx);
  rec.cue('「存入資料庫」：存成實驗用、未核可的 RTPLAN，之後可以像臨床計畫一樣打開');
  await s.clickOn(`${deliverable(job)}.querySelector('[data-action="planning-save-library"]')`, '存入資料庫');
  const t0 = Date.now();
  for (;;) {
    const added = (await planUids(ctx)).filter((u) => !before.includes(u));
    if (added.length) return added[0];
    if (Date.now() - t0 > 300000) throw new Error('存入資料庫：5 分鐘內沒出現新的 RTPLAN');
    await sleep(2000);
  }
}

/** 不錄的開病例：CT ＋ 結構集（只勾 RTSTRUCT 那一列 —— 建議計畫參照同一個結構集，用文字比對會一起勾到）＋ 某一份計畫（依 series UID）。 */
async function openCase(s, ctx, planUid = null) {
  await freshLibrary(s, ctx);
  await s.evaluate(`(() => { const i = ${SEARCH}; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(PROTEAS.patient)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
  await s.waitFor(`!!${rowWith('image', PROTEAS.images[0])}`, '影像列', 30000);
  await s.evaluate(`(() => { const c = ${rowWith('image', PROTEAS.images[0])}.querySelector('input[type=checkbox]'); if (!c.checked) c.click(); return true; })()`);
  await sleep(1200);
  const rs = `[...document.querySelectorAll('.catalog-tree tr[data-kind="rt"][data-rt="rtstruct"]')].find((r) => r.innerText.includes(${JSON.stringify(RS)}))`;
  const plan = planUid ? `[...document.querySelectorAll('.catalog-tree tr[data-kind="rt"]')].find((r) => r.querySelector('a.download')?.getAttribute('href')?.includes(${JSON.stringify(planUid)}))` : 'null';
  await s.waitFor(`!!${rs}`, '結構集那一列', 30000);
  if (planUid) await s.waitFor(`!!${plan}`, '計畫那一列', 30000);
  await s.evaluate(`(() => {
    const keep = [${rs}, ${plan}];
    for (const r of document.querySelectorAll('.catalog-tree tr[data-kind="rt"]')) {
      const c = r.querySelector('input[type=checkbox]');
      if (c && !c.disabled && c.checked !== keep.includes(r)) c.click();
    }
    return true;
  })()`);
  await sleep(600);
  await s.evaluate(`(${s.button('開啟')}).click(); true`);
  await waitViewer(s);
}

/** 不錄的：逆向計畫面板還開著就沿用（接著上一幕錄），不然重新開。 */
async function ensurePlanning(s, ctx, technique) {
  if (!(await s.evaluate(`!!${BEAMS}`))) await openPlanning(s, ctx);
  const current = await s.evaluate(`(() => { const sel = document.querySelector('[data-field="planning-goalset"]'); return sel.options[sel.selectedIndex]?.textContent ?? ''; })()`);
  if (!current.includes(GOALSET)) await openGoalset(s, GOALSET);
  // 前一幕載入的劑量先關掉：這一幕的影像上只有這一幕的東西
  await hideDoses(s);
  await setSelect(s, field('planning-technique'), technique);
  await sleep(1200);
  await s.evaluate(`${field('planning-technique')}?.scrollIntoView({ block: 'start' }); true`);
  await sleep(1000);
}

/** 錄得到的：拖曳一個射束（索引 `i`）到機架角 `to`（拖曳工具要開著）。 */
async function dragBeam(s, i, to) {
  const iso = await isocenter(s);
  const toScreen = await axialMapping(s);
  const from = (await beamRows(s))[i].gantry;
  const delta = ((((to - from) % 360) + 540) % 360) - 180;
  const path = [];
  for (let k = 0; k <= 30; k += 1) {
    const [ux, uy] = toward(from + (delta * k) / 30);
    const p = toScreen(iso[0] + ux * 70, iso[1] + uy * 70);
    path.push([p.x, p.y]);
  }
  await s.drag(path, { stepMs: 40 });
  await sleep(800);
  const row = (await beamRows(s))[i];
  check(Math.abs(row.gantry - (((to % 360) + 360) % 360)) <= 1, `拖到 ${to}°：${JSON.stringify(row)}`);
}

export const SCENES = [
  {
    id: 'x-beams',
    async setup(s, ctx) {
      await openPlanning(s, ctx);
      await setSelect(s, field('planning-technique'), 'imrt');
      await s.evaluate(`document.querySelector('[data-action="planning-beams-default"]')?.click(); true`);
      await sleep(1500);
      await s.evaluate(smooth(BEAMS));
      await sleep(1000);
    },
    async run(s, rec) {
      rec.cue('射束一開始就列出來：沒有臨床計畫時，預設是等角度 7 個；影像上畫出每個射束的中心軸');
      await s.waitFor(`${ROWS}.length === 7`, '預設 7 個射束', 30000);
      check((await s.evaluate(`${BEAMS}.querySelector('[data-field="planning-beams-status"]').textContent`)).startsWith('預設'), '狀態寫「預設」');
      await point(s, `${BEAMS}.querySelector('table.planning-beams')`, 4000);
      check((await colorCount(s, '軸向', GOLD)) > 150, '軸向格畫出選中的射束（金色）');
      rec.cue('實線從等中心往射源（射束從這一側進來），淡虛線是出口；金色是選中的射束');
      await point(s, cell('軸向'), 5000);
      rec.cue('下面的 BEV 預覽：從射源看過去的 DRR，加上條件用到的結構 —— 看得到這個方向會穿過哪些器官');
      await waitBev(s, 0);
      await point(s, BEV, 5000);
      rec.cue('點表格的一列就選那個射束：影像、BEV 一起換');
      await s.clickOn(`${ROWS}[1].querySelector('input[type=text]')`, '第二個射束');
      await waitBev(s, (await beamRows(s))[1].gantry);
      check((await beamRows(s))[1].selected, '第二列選中');
      await sleep(3000);

      rec.cue('「在影像上拖曳射束」：在軸向格按住射束拖，就是轉機架角');
      await s.clickOn(act('planning-beam-drag'), '在影像上拖曳射束');
      check((await s.evaluate(`${act('planning-beam-drag')}.getAttribute('aria-pressed')`)) === 'true', '拖曳工具開著');
      const iso = await isocenter(s);
      const toScreen = await axialMapping(s);
      const at = (g, mm) => {
        const [ux, uy] = toward(g);
        return toScreen(iso[0] + ux * mm, iso[1] + uy * mm);
      };
      const g1 = (await beamRows(s))[1].gantry;
      const path = [];
      for (let k = 0; k <= 30; k += 1) {
        const p = at(g1 + ((30 - g1) * k) / 30, 70);
        path.push([p.x, p.y]);
      }
      await s.drag(path, { stepMs: 40 });
      await sleep(800);
      const after = await beamRows(s);
      check(Math.abs(after[1].gantry - 30) <= 1 && after[1].name === `G${String(Math.round(after[1].gantry)).padStart(3, '0')}`, `拖到 30°：${JSON.stringify(after[1])}`);
      check((await s.evaluate(`${BEAMS}.querySelector('[data-field="planning-beams-status"]').textContent`)).startsWith('自訂'), '改了就變成自訂');
      rec.cue('角度、名稱跟著改，表格變成「自訂」；BEV 也跟著轉');
      await waitBev(s, after[1].gantry);
      await sleep(3500);

      rec.cue('按在沒有射束的地方，就在那個方向加一個射束');
      const p330 = at(330, 70);
      await s.moveTo(p330.x, p330.y);
      await s.click();
      await sleep(1000);
      const added = await beamRows(s);
      check(added.length === 8 && added[7].gantry === 330 && added[7].name === 'G330' && added[7].selected, `加了 G330：${JSON.stringify(added)}`);
      await waitBev(s, 330);
      await sleep(3000);
      rec.cue('數字也可以直接在表格裡改：機架、准直器、床；不要的按 × 刪掉');
      await s.clickOn(`${ROWS}[7].querySelector('[data-action="planning-beam-delete"]')`, '刪掉 G330');
      await sleep(800);
      check((await beamRows(s)).length === 7, '刪掉後剩 7 個');
      await sleep(2000);
      await s.clickOn(act('planning-beam-drag'), '結束拖曳');
      check((await s.evaluate(`${act('planning-beam-drag')}.getAttribute('aria-pressed')`)) === 'false', '拖曳工具關了');
      rec.cue('VMAT、順形弧畫成弧走過的範圍，箭頭是旋轉方向');
      await setSelect(s, field('planning-technique'), 'vmat');
      await sleep(1500);
      check((await colorCount(s, '軸向', BLUE)) > 150, '軸向格畫出弧');
      await point(s, cell('軸向'), 4000);
      await setSelect(s, field('planning-technique'), 'imrt');
      await sleep(1000);
      check((await beamRows(s)).length === 7, '換回 IMRT，自訂的射束還在');
    },
  },
  {
    id: 'x-imrt',
    async setup(s, ctx) {
      await ensurePlanning(s, ctx, 'imrt');
      await s.evaluate(smooth(BEAMS));
      await sleep(800);
    },
    async run(s, rec) {
      rec.cue('實際做一次：從「等角度 5 個」開始，再依解剖調整');
      await s.clickOn(act('planning-beams-5'), '等角度 5 個');
      await s.waitFor(`${ROWS}.length === 5`, '5 個射束', 10000);
      await sleep(2500);
      rec.cue('選一個射束看 BEV：這個方向前後會經過哪些器官');
      await s.clickOn(`${ROWS}[0].querySelector('input[type=text]')`, '第一個射束');
      await waitBev(s, 0);
      await point(s, BEV, 4500);
      rec.cue('想換方向就在影像上拖：例如把正前方的射束轉到 20°');
      await s.clickOn(act('planning-beam-drag'), '在影像上拖曳射束');
      await dragBeam(s, 0, 20);
      await waitBev(s, 20);
      await sleep(2500);
      rec.cue('再把 G144 轉到 160°；BEV 一直跟著');
      await dragBeam(s, 2, 160);
      await waitBev(s, 160);
      await sleep(2500);
      await s.clickOn(act('planning-beam-drag'), '結束拖曳');
      rec.cue('准直器角直接在表格打（例如 15°）：葉片方向跟著轉，BEV 也轉');
      await typeInto(s, `${ROWS}[1].querySelector('[data-field="planning-beam-collimator_deg"]')`, '15', '准直器角');
      await sleep(2500);
      check((await s.evaluate(`Number(${ROWS}[1].querySelector('[data-field="planning-beam-collimator_deg"]').value)`)) === 15, '准直器 15°');
      const beams = await beamRows(s);
      check(beams.map((b) => Math.round(b.gantry)).join() === '20,72,160,216,288', `射束：${JSON.stringify(beams)}`);
      rec.cue('「自動選角」會改成由最佳化挑方向；這次用自己擺的，所以不選');
      await point(s, field('planning-auto-angles'), 3000);
      rec.cue('計算網格 2.5 mm（靶區小）；其他用預設');
      await pick(s, field('planning-spacing'), '2.5');
      await sleep(800);
      rec.cue('開始最佳化：照表格上的 5 個方向');
      const job = await optimize(s, rec);
      s.imrtJob = job;
      const text = await review(s, rec, job, [
        ['建議計畫就是表格上的 5 個方向：射束數、開口數、MU 都列在這裡', 5000],
        ['硬限制、目標達成幾條；做不到的會列出原因，不會偷偷放寬', 4500],
      ]);
      check(text.includes('5 個射束'), `建議計畫是 5 個射束：${text.slice(0, 200)}`);
      rec.cue('影像上的射束線跟劑量疊在一起看：熱點在哪個射束的路徑上一目了然');
      await point(s, cell('軸向'), 5000);
    },
  },
  {
    id: 'x-vmat',
    async setup(s, ctx) {
      await ensurePlanning(s, ctx, 'vmat');
    },
    async run(s, rec, ctx) {
      rec.cue('VMAT：機架一邊轉、葉片一邊動。先選弧的樣板');
      await point(s, act('planning-arcs-full1'), 2500);
      rec.cue('右側半弧：影像上畫出弧走過的範圍，箭頭是旋轉方向');
      await s.clickOn(act('planning-arcs-halfR'), '右側半弧');
      await sleep(1000);
      check((await colorCount(s, '軸向', BLUE)) > 100, '軸向格畫出半弧');
      await point(s, cell('軸向'), 3500);
      rec.cue('這次用兩條全弧（順、逆時針，准直器 30° 和 330°）');
      await s.clickOn(act('planning-arcs-full2'), '兩條全弧');
      await sleep(1500);
      check((await s.evaluate(`document.querySelectorAll('.planning-optimize tr[data-arc]').length`)) === 2, '兩條弧');
      rec.cue('每條弧的起、止角度、方向、准直器、床都可以改');
      await point(s, `document.querySelector('.planning-optimize tr[data-arc]')`, 3500);
      rec.cue('葉片每度移動上限：越大調變越多、照射越久');
      await point(s, field('planning-leaf-speed'), 3000);
      rec.cue('jaw tracking：jaw 跟著每個控制點的開口；限制每度 MU：照射時機架不必放慢');
      await point(s, field('planning-jaw-tracking'), 2500);
      await point(s, field('planning-cap-mu'), 2500);
      rec.cue('葉片序列：sweep 把理想通量切成階梯；「照梯度長開口」開口較大、MU 較少');
      await showOptions(s, field('planning-vmat-sequencing'), '葉片序列', 3500);
      rec.cue('開口最佳化每幾度算一次、控制點間隔：越細越準、越久');
      await point(s, field('planning-dao-sector'), 2500);
      await point(s, field('planning-cp-step'), 2500);
      await pick(s, field('planning-spacing'), '2.5');
      await sleep(600);
      rec.cue('開始最佳化');
      const job = await optimize(s, rec);
      const text = await review(s, rec, job, [
        ['建議計畫：2 條弧、控制點數、每次 MU', 4500],
        ['機器檢查：葉片速度、每度 MU、劑量率有沒有在機器限制內（✓／✗）', 4500],
      ]);
      check(text.includes('2 條弧'), `建議計畫是 2 條弧：${text.slice(0, 200)}`);
      s.vmatPlan = await saveToLibrary(s, rec, ctx, job);
      await sleep(1500);
    },
  },
  {
    id: 'x-vmat-mlc',
    async setup(s, ctx) {
      if (!s.vmatPlan) throw new Error('沒有存好的 VMAT 計畫（先錄 x-vmat）');
      await ensureUser(s, ctx, 'physicist');
      await openCase(s, ctx, s.vmatPlan);
      await setLayout(s, LAYOUT);
      await onlyStructures(s, KEEP);
      await toggle(s, act('planning-toggle'), false);
      await toggle(s, s.button('計畫'), true);
      await s.waitFor(`!!document.querySelector('.plan-panel table.plan-beams')`, '計畫面板', 30000);
      await goToSlice(s, '軸向', PTV_SLICES[1]);
    },
    async run(s, rec) {
      rec.cue('存進資料庫的計畫像臨床計畫一樣打開：工具列「計畫」列出弧、MU、等中心');
      check((await s.evaluate(`document.querySelectorAll('.plan-panel table.plan-beams tbody tr').length`)) === 2, '計畫有 2 條弧');
      await point(s, `document.querySelector('.plan-panel table.plan-beams')`, 4500);
      rec.cue('BEV：每個控制點的葉片開口疊在 DRR 上；按播放看葉片怎麼跟著機架動');
      await s.evaluate(smooth(`document.querySelector('.bev-play')`, 'center'));
      await sleep(800);
      await s.clickOn(`document.querySelector('.bev-play')`, '播放');
      await sleep(9000);
      rec.cue('軸向影像上的弧刻度：每個控制點一根，長度代表那裡每度給多少 MU');
      await point(s, cell('軸向'), 6000);
      await s.clickOn(`document.querySelector('.bev-play')`, '暫停');
      await sleep(1000);
    },
  },
  {
    id: 'x-3dcrt',
    async setup(s, ctx) {
      await ensurePlanning(s, ctx, '3dcrt');
    },
    async run(s, rec) {
      rec.cue('3D 順形：每個射束的開口照 target 的投影（不調變），只最佳化各射束的 MU');
      await sleep(3500);
      rec.cue('開口邊距：葉片開到 target 投影外多少（含半影）；這裡用 5 mm');
      await pick(s, field('planning-conformal-margin'), '5');
      await sleep(1000);
      rec.cue('field-in-field：劑量超過處方 107%、103% 的地方擋掉當子野，一起最佳化 MU');
      await showOptions(s, field('planning-fif'), 'field-in-field', 3500);
      await s.evaluate(smooth(BEAMS));
      await sleep(1200);
      rec.cue('射束：等角度 5 個，再把一個拖開');
      await s.clickOn(act('planning-beams-5'), '等角度 5 個');
      await s.waitFor(`${ROWS}.length === 5`, '5 個射束', 10000);
      await s.clickOn(act('planning-beam-drag'), '在影像上拖曳射束');
      await dragBeam(s, 0, 340);
      await s.clickOn(act('planning-beam-drag'), '結束拖曳');
      rec.cue('3D 順形多一欄「楔形」：動態楔形（EDW），例如 G072 加 15° IN');
      await pick(s, `${ROWS}[1].querySelector('[data-field="planning-beam-wedge"]')`, '15-IN');
      await sleep(1500);
      check((await s.evaluate(`${ROWS}[1].querySelector('[data-field="planning-beam-wedge"]').value`)) === '15-IN', '楔形 15° IN');
      rec.cue('開始最佳化');
      const job = await optimize(s, rec, { speed: 30 });
      const text = await review(s, rec, job, [
        ['建議計畫：射束數、開口（含 field-in-field 子野）、MU', 5000],
        ['3D 順形不調變，條件通常比 IMRT 難全部達成：取捨看這裡', 4500],
      ]);
      check(text.includes('3D 順形：5 個射束'), `建議計畫是 5 個射束的 3D 順形：${text.slice(0, 200)}`);
    },
  },
  {
    id: 'x-dca',
    async setup(s, ctx) {
      await ensurePlanning(s, ctx, 'dca');
    },
    async run(s, rec) {
      rec.cue('順形弧（DCA）：機架轉的時候葉片一直貼著 target 的投影，只最佳化 MU');
      await sleep(3500);
      rec.cue('弧：這裡用兩條全弧；影像上畫出範圍與方向');
      await s.clickOn(act('planning-arcs-full2'), '兩條全弧');
      await sleep(1500);
      await point(s, cell('軸向'), 3000);
      rec.cue('MU：整條弧一個 MU（劑量率固定），或每 60°、30° 一段各自最佳化');
      await pick(s, field('planning-arc-sector'), '60');
      await sleep(1000);
      rec.cue('開口邊距與控制點間隔');
      await point(s, field('planning-conformal-margin'), 2500);
      await point(s, field('planning-cp-step'), 2500);
      rec.cue('開始最佳化');
      const job = await optimize(s, rec, { speed: 30 });
      const text = await review(s, rec, job, [
        ['建議計畫：2 條順形弧、控制點數、MU；分段時每段各自的 MU', 5000],
      ]);
      check(text.includes('2 條順形弧'), `建議計畫是 2 條順形弧：${text.slice(0, 200)}`);
    },
  },
  {
    id: 'x-electron',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await openCase(s, ctx);
      await setLayout(s, LAYOUT);
      await onlyStructures(s, KEEP);
      await toggle(s, s.button('計畫'), false);
      await toggle(s, act('planning-toggle'), false);
      if (!(await s.evaluate(`!!${ROI_PANEL}`))) await s.evaluate(`(${s.button('ROI 編輯')}).click(); true`);
      await s.waitFor(`!!${ROI_PANEL}`, 'ROI 編輯面板');
      if (await s.evaluate(`!!document.querySelector('.roi-create')`)) await s.evaluate(`(${s.button('新建', ROI_PANEL)}).click(); true`);
      await s.key('Escape');
      await goToSlice(s, '軸向', SCALP_SLICES[0]);
      s.scalp = await scalpPoint(s);
      s.scalpScreen = (await axialMapping(s))(...s.scalp);
      await s.moveTo(s.scalpScreen.x - 200, s.scalpScreen.y - 150, 300);
    },
    async run(s, rec) {
      const P = s.scalpScreen;
      rec.cue('電子適合淺層的靶區。這個病例沒有，先示範畫一個：頭皮上的病灶（示範用）');
      await sleep(3500);
      rec.cue('ROI 編輯 →「新建」一個結構，取名 PTV_scalp');
      await s.clickOn(s.button('新建', ROI_PANEL), '新建');
      await s.clickOn(`document.querySelector('.roi-create input.roi-name')`, '名稱欄');
      await s.type(SCALP, { delay: 100 });
      await sleep(300);
      await s.clickOn(s.button('建立', `document.querySelector('.roi-create')`), '建立');
      await s.waitFor(`document.body.innerText.includes(${JSON.stringify(SCALP)})`, '新結構', 15000);
      await sleep(1500);
      rec.cue('閾值筆刷只畫 HU 在範圍內的體素：設成軟組織（−150 到 200），骨頭和空氣不會被畫進去');
      await s.clickOn(s.button('閾值筆刷', ROI_PANEL), '閾值筆刷');
      const brush = `${ROI_PANEL}.querySelector('.roi-brush')`;
      await s.waitFor(`!!${brush}`, '筆刷設定', 5000);
      // 半徑小、沿著皮膚刷：範圍留在皮膚下約 1 公分（跨過顱骨的話，腦的 HU 也在範圍裡，會被畫進去）
      await setRange(s, `${brush}.querySelector('input[type=range]')`, 4, '筆刷半徑');
      // 數字欄直接設值（負號打不進原本是 0 的欄位）
      for (const [i, v] of [[0, -150], [1, 200]]) {
        await point(s, `${brush}.querySelectorAll('.roi-inline input')[${i}]`, 700);
        await s.evaluate(`(() => { const el = ${brush}.querySelectorAll('.roi-inline input')[${i}]; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(el, '${v}'); el.dispatchEvent(new Event('input', { bubbles: true })); el.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
      }
      check((await s.evaluate(`[...${brush}.querySelectorAll('.roi-inline input')].slice(0, 2).map((e) => e.value).join()`)) === '-150,200', 'HU 範圍 −150～200');
      await sleep(500);
      // 沿著皮膚（病人左側，軸向上是上下方向）來回刷兩趟
      const band = (cx, cy, half) => Array.from({ length: 49 }, (_, n) => [cx, cy + half * Math.sin((n / 48) * 2 * Math.PI * 2)]);
      await s.drag(band(P.x, P.y, 28), { stepMs: 20 });
      await sleep(700);
      rec.cue('隔幾張再畫一次，中間用「內插」補起來');
      await s.evaluate(smooth(ROI_POST, 'center'));
      await sleep(600);
      await pick(s, `${ROI_POST}.querySelector('select')`, 'interpolate');
      await s.clickOn(s.button('起＝目前', ROI_POST), '起＝目前');
      await sleep(400);
      await goToSlice(s, '軸向', SCALP_SLICES[1]);
      await s.moveTo(P.x, P.y);
      await s.drag(band(P.x, P.y, 28), { stepMs: 20 });
      // 筆刷存好了才內插（不然伺服器拿到舊的內容，409）
      await sleep(800);
      await s.waitFor(`document.querySelector('.save-status')?.dataset.kind === 'saved'`, '筆刷存好', 30000);
      await sleep(500);
      await s.clickOn(s.button('終＝目前', ROI_POST), '終＝目前');
      await sleep(400);
      await s.clickOn(s.button('執行', ROI_POST), '執行');
      await s.waitFor(`[...${ROI_PANEL}.querySelectorAll('.hint')].some((e) => /^上次：.*內插/.test(e.textContent.trim()))`, '內插完成', 30000);
      await s.key('c');
      await sleep(800);

      rec.cue('逆向計畫：開一份新的條件組，處方給 PTV_scalp 30 Gy／10 次');
      await s.evaluate(`(${s.button('ROI 編輯')}).click(); true`);
      await s.clickOn(act('planning-toggle'), '逆向計畫');
      await s.waitFor(`!!${PLANNING}`, '逆向計畫面板');
      await setSelect(s, field('planning-goalset'), '');
      await sleep(1000);
      await pick(s, field('planning-rx-structure'), await optionText(s, field('planning-rx-structure'), SCALP));
      await typeInto(s, field('planning-rx-new-dose'), '30', '處方劑量');
      await s.clickOn(act('planning-rx-add'), '加為靶區');
      await sleep(1000);
      await typeInto(s, field('planning-fractions'), '10', '分次數');
      rec.cue('條件：靶區 D95 ≥ 28.5 Gy；腦的最大劑量 ≤ 20 Gy（電子是正向計畫，條件拿來評估）');
      await addGoal(s, await optionText(s, field('planning-add-structure'), SCALP), { metric: 'dose_at_volume', value: '28.5', param: ['體積', '95'] });
      await addGoal(s, await optionText(s, field('planning-add-structure'), 'Brain'), { metric: 'max', value: '20', param: ['體積 cc', '0.03'] });
      check((await s.evaluate(`document.querySelectorAll('.planning-goal-list > li').length`)) === 2, '兩條條件');

      rec.cue('技術選「電子」：能量、cutout、施源器、等中心都依 target 決定');
      await s.evaluate(`${field('planning-technique')}?.scrollIntoView({ block: 'start' }); true`);
      await pick(s, field('planning-technique'), 'electron');
      await sleep(1500);
      rec.cue('cutout 邊距：開到 target 投影外多少（電子的高劑量線在深處會往內縮）');
      await point(s, field('planning-cutout-margin'), 3500);
      rec.cue('處方到 90% 等劑量線：MU 讓最大劑量 ＝ 處方 ÷ 90%');
      await point(s, field('planning-rx-isodose'), 3500);
      rec.cue('自動選機架角：每 5° 試一次，挑 target 最深處最淺的方向（盡量垂直皮膚）');
      await point(s, field('planning-auto-gantry'), 3500);
      rec.cue('能量「自動」：挑 R90 涵蓋 target 最深處的最低能量；SSD 100 cm');
      await point(s, `${ROWS}[0]`, 3500);
      rec.cue('按「建立電子計畫」');
      const job = await optimize(s, rec, { speed: 20, cue: '劑量用 Monte Carlo 算（這一段加速播放）' });
      const text = await review(s, rec, job, [
        ['結果：能量（target 最深處的水等效深度、R90）、機架角、施源器、cutout 面積、MU', 6000],
        ['電子模型是示範模型；施源器的散射沒有算 —— 下面的註記都寫出來', 4500],
      ]);
      check(/\d+ MeV（自動/.test(text), `自動選了能量：${text.slice(0, 300)}`);
      const depth = Number((text.match(/最深處水等效 (\d+) mm/) ?? [])[1]);
      check(depth > 0 && depth <= 25, `頭皮的靶區是淺的（最深處水等效 ${depth} mm）`);
      await goToSlice(s, '軸向', Math.round((SCALP_SLICES[0] + SCALP_SLICES[1]) / 2));
      rec.cue('等劑量線貼著皮膚：深處很快掉下來，這就是用電子的原因');
      await point(s, cell('軸向'), 5000);
    },
  },
  {
    id: 'x-impt',
    async setup(s, ctx) {
      await ensurePlanning(s, ctx, 'impt');
      // 前面幾幕留下的射束（光子的 5 個）換成 IMPT 的預設兩個側野
      await s.evaluate(`document.querySelector('[data-action="planning-beams-2"]')?.click(); true`);
      await sleep(800);
      await s.evaluate(`${field('planning-technique')}?.scrollIntoView({ block: 'start' }); true`);
      await sleep(800);
    },
    async run(s, rec) {
      rec.cue('IMPT（研究用）：質子筆形束掃描。spot 與能量層照 target 擺，劑量用質子 Monte Carlo 判定');
      await point(s, `document.querySelector('[data-section="planning-impt"]')`, 5000);
      rec.cue('spot 間距：越小越能順形、spot 越多、算得越久');
      await point(s, field('planning-spot-spacing'), 3000);
      rec.cue('穩健最佳化：同時看擺位 ±3 mm、射程 ±3.5% 的誤差情境');
      await point(s, field('planning-impt-robust'), 2500);
      await point(s, field('planning-impt-setup'), 2000);
      await point(s, field('planning-impt-range'), 2000);
      rec.cue('情境：位移與射程分開看，或每個組合；方式：逐體素最差，或整體最差的情境');
      await point(s, field('planning-impt-scenarios'), 2500);
      await point(s, field('planning-impt-mode'), 2500);
      rec.cue('「對照標稱計畫」：另做一個不管誤差的計畫，看穩健最佳化換到了什麼');
      await point(s, field('planning-impt-compare'), 3500);
      await s.evaluate(smooth(BEAMS));
      await sleep(1200);
      rec.cue('射束：預設兩個側野；質子的方向一樣可以在影像上拖');
      await s.waitFor(`${ROWS}.length === 2`, '兩個射束', 10000);
      await s.clickOn(act('planning-beam-drag'), '在影像上拖曳射束');
      await dragBeam(s, 1, 300);
      await s.clickOn(act('planning-beam-drag'), '結束拖曳');
      await waitBev(s, 300);
      rec.cue('BEV 看這個方向的路徑：質子停在射程末端，路徑上的組織密度變化會影響射程');
      await point(s, BEV, 4500);
      rec.cue('開始最佳化');
      const job = await optimize(s, rec, { speed: 60, cue: '鉛筆束最佳化 → 質子 Monte Carlo 修正 → 再最佳化（這一段加速播放）' });
      const text = await review(s, rec, job, [
        ['每個射束：機架角、能量層、spot 數、MU、能量範圍、照射時間', 5500],
        ['誤差情境下每條條件最差的值；對照的標稱計畫在旁邊，看穩健換到了什麼', 5500],
      ]);
      check(text.includes('spot'), `IMPT 的結果：${text.slice(0, 300)}`);
    },
  },
  {
    id: 'x-goals',
    async setup(s, ctx) {
      await ensurePlanning(s, ctx, 'imrt');
      await s.evaluate(smooth(`document.querySelector('.planning-goals')`));
      await sleep(1000);
    },
    async run(s, rec) {
      const first = `document.querySelector('.planning-goal-list [data-action="planning-edit-goal"]')`;
      const EDITOR = `document.querySelector('.planning-goal-editor')`;
      rec.cue('每一條條件：結構、指標、數值、角色。打開一條看細節');
      await s.clickOn(first, '編輯');
      await s.waitFor(`!!${EDITOR}`, '條件編輯器', 10000);
      await sleep(1500);
      rec.cue('指標：近似最大、平均、Dx、Vx、近似最小、gEUD、均勻度 HI、適形度 CI（Paddick）');
      await showOptions(s, field('planning-goal-metric'), '指標', 5500);
      rec.cue('近似最大／最小用一小塊體積（預設 0.03 cc；填 0 就是單一體素），比單點穩定');
      await point(s, EDITOR, 4500);
      rec.cue('Dx：某個體積收到的劑量（體積可以是 % 或 cc）；Vx：收到某劑量的體積');
      await point(s, field('planning-goal-value'), 4000);
      rec.cue('角色：「硬限制」一定要達成；「目標」依優先序（1 最高）在硬限制之內盡量做好');
      await point(s, field('planning-goal-role'), 4500);
      await s.clickOn(act('planning-goal-done'), '完成');
      await sleep(1000);
      rec.cue('條件組可以存檔：同事看得到、下次直接開，也可以另存成自己的一份');
      await point(s, field('planning-goalset'), 4000);
    },
  },
  {
    id: 'x-conflict',
    async setup(s, ctx) {
      await ensurePlanning(s, ctx, 'imrt');
      await s.evaluate(`document.querySelector('[data-action="planning-beams-5"]')?.click(); true`);
      await setSelect(s, field('planning-spacing'), '4');
      await s.evaluate(smooth(`document.querySelector('.planning-goals')`));
      await sleep(1000);
    },
    async run(s, rec) {
      rec.cue('條件互相矛盾會怎樣？加兩條硬限制：PTV 最小 ≥ 20 Gy、最大 ≤ 19 Gy —— 不可能同時做到');
      await sleep(2500);
      await addConstraint(s, PTVS[0], { metric: 'min', op: '>=', value: '20' });
      await addConstraint(s, PTVS[0], { metric: 'max', op: '<=', value: '19' });
      const added = `[...document.querySelectorAll('.planning-goal-list > li[data-role="constraint"]')].filter((li) => li.innerText.includes(${JSON.stringify(PTVS[0])}) && /(≥ 20|≤ 19) Gy/.test(li.innerText))`;
      check((await s.evaluate(`${added}.length`)) === 2, '兩條互相矛盾的硬限制');
      await point(s, `${added}[1]`, 3000);
      rec.cue('照樣開始最佳化（5 個射束、4 mm 網格，跑得快一點）');
      await s.evaluate(`${field('planning-technique')}?.scrollIntoView({ block: 'start' }); true`);
      await sleep(1000);
      const job = await optimize(s, rec);
      s.conflictJob = job;
      const c = deliverable(job);
      await s.waitFor(`!!${c}`, '建議計畫', 30000);
      await s.evaluate(smooth(c, 'center'));
      await sleep(1200);
      check(await s.evaluate(`!${c}.querySelector('.badge.feasible')`), '標成「有硬限制做不到」');
      const lines = await s.evaluate(`[...${c}.querySelectorAll('.planning-infeasible')].map((p) => p.textContent)`);
      check(lines.length > 0, '列出做不到的原因');
      rec.cue('結果標成「有硬限制做不到」：列出哪一條、差多少、跟哪幾條衝突 —— 不會偷偷放寬');
      await point(s, `${c}.querySelector('.planning-infeasible')`, 7000);
      rec.cue('這時候要回頭改條件（或改處方）。刪掉這兩條');
      for (let left = 2; left > 0; left -= 1) {
        await s.evaluate(smooth(`${added}[0]`, 'center'));
        await sleep(1200);
        for (let tries = 0; tries < 3 && (await s.evaluate(`${added}.length`)) === left; tries += 1) {
          await s.clickOn(`${added}[0].querySelector('[data-action="planning-remove-goal"]')`, '刪掉');
          await sleep(1000);
        }
      }
      check((await s.evaluate(`${added}.length`)) === 0, '刪掉了');
      await sleep(1500);
    },
  },
  {
    id: 'x-eval',
    async setup(s) {
      if (!s.conflictJob) throw new Error('先錄 x-conflict');
      await s.evaluate(smooth(deliverable(s.conflictJob), 'center'));
      await sleep(1000);
    },
    async run(s, rec) {
      const c = deliverable(s.conflictJob);
      rec.cue('條件也能拿來評估任何劑量：先把這個結果的劑量載入');
      await hideDoses(s);
      await s.clickOn(`${c}.querySelector('[data-action="planning-load"]')`, '載入劑量');
      await s.waitFor(`${c}.innerText.includes('已載入')`, '劑量載入', 180000);
      await sleep(1500);
      await s.evaluate(smooth(`document.querySelector('.planning-goals')`));
      await sleep(1000);
      rec.cue('「評估劑量」勾起來：每一條旁邊出現這份劑量的值與達成狀態');
      await setChecked(s, `[...document.querySelectorAll('[data-field="planning-eval-dose"]')].pop()`, true, '評估劑量');
      await s.waitFor(`!!document.querySelector('.planning-eval-summary')`, '評估結果', 60000);
      await sleep(1500);
      await point(s, `document.querySelector('.planning-goal-list')`, 5500);
      rec.cue('最多同時勾幾份劑量（例如臨床計畫和建議計畫）並排比較；匯入的臨床計畫劑量也可以');
      await point(s, `document.querySelector('.planning-eval-summary')`, 5000);
    },
  },
  {
    id: 'x-air',
    async setup(s) {
      if (!(await s.evaluate(`!!document.querySelector('[data-field="dose-show-air"]')`))) throw new Error('沒有帶「空氣」的劑量（先錄 x-eval）');
      await goToSlice(s, '軸向', PTV_SLICES[1]);
      await sleep(800);
    },
    async run(s, rec) {
      const box = `[...document.querySelectorAll('[data-field="dose-show-air"]')].pop()`;
      rec.cue('計算的劑量只在身體裡、和體外的床、面罩、頭枕上報；其他地方當空氣');
      await point(s, cell('軸向'), 4500);
      rec.cue('頭旁邊的空氣 CT 常讀 −950 到 −900，Monte Carlo 在那裡算到的是空氣自己的劑量：高、而且很雜');
      await s.evaluate(`(${box}).scrollIntoView({ block: 'center' }); true`);
      await sleep(800);
      const before = await colorCount(s, '軸向', [0, 0, 200], 90);
      rec.cue('劑量那一列的「空氣裡也顯示」：勾起來看得到（同一個色階）');
      await setChecked(s, box, true, '空氣裡也顯示');
      await sleep(2000);
      const after = await colorCount(s, '軸向', [0, 0, 200], 90);
      check(after > before + 200, `勾了之後空氣裡多了顏色：${before} → ${after}`);
      await point(s, cell('軸向'), 6000);
      rec.cue('它只拿來看：不進 DVH、條件評估、劑量運算，也不會存進 RTDOSE。看完取消');
      await setChecked(s, box, false, '空氣裡也顯示');
      await sleep(2000);
      check((await colorCount(s, '軸向', [0, 0, 200], 90)) < after - 200, '取消後空氣裡的顏色不見了');
      await point(s, cell('軸向'), 3000);
    },
  },
];

export const DEFAULT_SCENES = SCENES.map((x) => x.id);
