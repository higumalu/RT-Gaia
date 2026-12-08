/**
 * 教學：從登入開始做一個計畫（中文介面、中文字幕）。登入 → 匯入 DICOM → 開病例 → 檢視器基本操作 → 處方與條件 →
 * 技術與參數 → 看結果、存計畫 → 獨立重算 → 送到 TPS。跟 demo 影片同一套錄影工具：
 *
 *   node scripts/demo/record.mjs --set tutorial --lang zh-TW --out <dir>
 *   node scripts/demo/render.mjs --set tutorial --lang zh-TW --out <dir> --out-name tutorial.mp4
 *
 * 錄影站的資料庫要是空的（`DEMO_LIBRARY` 指到空目錄，`stack.sh reset` 之後再 `start`）：匯入那一幕上傳
 * `DEMO_IMPORT_ZIP`（PROTEAS P21 的 CT 與 RTSTRUCT，不含臨床計畫與劑量）。`DEMO_TPS`（host:port）有設時，
 * 最後一幕把計畫送到那裡的 DICOM 接收端（例：`uv run python -m pynetdicom storescp 11199 -aet TPS_DEMO -od <dir>`），
 * 節點在 setup 由管理者帳號登錄。
 *
 * 病例：PROTEAS P21（兩顆腦轉移，CC BY 4.0；影像沒去臉 → 只出軸向、冠狀與 BEV，不出 3D、不出矢狀）。
 * 各幕依序錄（後面的幕用前面匯入、存進資料庫的資料）。選擇器優先用 data-*；文字用中文介面的字樣。
 */
import { join } from 'node:path';
import { sleep } from './lib/screen.mjs';
import { helpers } from './scenes.mjs';
import { vhelpers } from './scenes-validation.mjs';

const { rowWith, cell, chooseOption, typeInto, onlyStructures, ensureUser, waitViewer, goToSlice, setRange, holding } = helpers;
const { act, field, optionText, freshLibrary, setLayout, toggle, point, waitJob, choosePlan, submitDosecalc, submitPlanning, setSelect, SEARCH, PLANNING, DOSECALC, PROTEAS } = vhelpers;

export const CARDS = {
  title: ['RT-Gaia 教學：從零做一個計畫', '登入 → 匯入 → 檢查輪廓 → 處方與條件 → 最佳化 → 評估 → 獨立重算 → 送到 TPS', '研究用軟體，不是醫療器材'],
  ending: [
    'RT-Gaia',
    '建議計畫是實驗用、未核可的 RTPLAN：要在臨床 TPS 匯入、重算、修改與核可',
    'PROTEAS 腦轉移資料集（Flouri et al., Zenodo, CC BY 4.0）',
    '射束模型是示範模型 —— 研究用軟體，不是醫療器材',
  ],
};

const LAYOUT = '劑量評估（軸向 ＋ 冠狀 ＋ DVH）';
const KEEP = /^(PTV|BrainStem|Chiasm|OpticNerve|Brain$|Eye_|Lens_)/;
const PTVS = ['PTV 20 Gy 80%', 'PTV2  20 Gy  80%'];
/** 軸向格的切片編號：PTV2、PTV 的中心。 */
const PTV_SLICES = [164, 142];
const RS = 'CT_1';
const STRUCTURES = `document.querySelector('.structure-list') ?? [...document.querySelectorAll('li')].find((l) => l.querySelector(':scope > span.name'))?.parentElement`;
const IMPORT = `document.querySelector('.import-panel')`;
const LOGIN = `document.querySelector('input[autocomplete="username"]')`;
const RT_ROW = (text) => `[...document.querySelectorAll('.catalog-tree tr[data-kind="rt"]')].find((r) => r.innerText.includes(${JSON.stringify(text)}))`;
const smooth = (expr, block = 'start') => `(${expr})?.scrollIntoView({ behavior: 'smooth', block: '${block}' }); true`;
const TPS_NAME = '模擬 TPS（錄影用）';

/** 不錄的開病例：搜尋病人 → 勾 CT（同座標系的 RT 物件會一起勾上）→ 只留 `keep` → 開啟。 */
async function openWith(s, ctx, keep) {
  await freshLibrary(s, ctx);
  await s.evaluate(`(() => { const i = ${SEARCH}; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(PROTEAS.patient)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
  await s.waitFor(`!!${rowWith('image', PROTEAS.images[0])}`, '影像列', 30000);
  await s.evaluate(`(() => { const c = ${rowWith('image', PROTEAS.images[0])}.querySelector('input[type=checkbox]'); if (!c.checked) c.click(); return true; })()`);
  await sleep(1200);
  for (const k of keep) await s.waitFor(`!!${RT_ROW(k)}`, `RT 物件 ${k}`, 30000);
  await s.evaluate(`(() => {
    for (const r of document.querySelectorAll('.catalog-tree tr[data-kind="rt"]')) {
      const c = r.querySelector('input[type=checkbox]');
      const want = ${JSON.stringify(keep)}.some((k) => r.innerText.includes(k));
      if (c && c.checked !== want) c.click();
    }
    return true;
  })()`);
  await sleep(600);
  await s.evaluate(`(${s.button('開啟')}).click(); true`);
  await waitViewer(s);
}

/** 錄得到的下拉選單；原生清單偶爾吃掉一個方向鍵 → 沒選到就直接設值（畫面上看起來一樣）。 */
async function pick(s, selectExpr, want) {
  try {
    await chooseOption(s, selectExpr, want);
  } catch {
    await s.key('Escape');
    await s.evaluate(`(() => { const sel = ${selectExpr}; const o = [...sel.options].find((x) => x.value === ${JSON.stringify(want)} || x.textContent.trim() === ${JSON.stringify(want)}); Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, o.value); sel.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
    await sleep(600);
  }
}

/** 錄得到的：把下拉清單打開給人看一下，再關掉（不改值）。 */
async function showOptions(s, selectExpr, what, ms) {
  await s.clickOn(selectExpr, what);
  await sleep(ms);
  await s.key('Escape');
  await sleep(500);
}

/** 錄得到的：新增一條條件（選結構 → 新增 → 指標、參數、值 → 完成）。`param`：[參數欄位的標籤開頭, 值]。 */
async function addGoal(s, structure, { metric, value, role = 'objective', param = null }) {
  const EDITOR = `document.querySelector('.planning-goal-editor')`;
  await pick(s, field('planning-add-structure'), structure);
  await s.clickOn(act('planning-add-goal'), '新增條件');
  await s.waitFor(`!!${EDITOR}`, '條件編輯器', 10000);
  await sleep(600);
  await setSelect(s, field('planning-goal-metric'), metric);
  if (param) {
    const input = `[...${EDITOR}.querySelectorAll('label')].find((l) => l.textContent.trim().startsWith(${JSON.stringify(param[0])}))?.querySelector('input')`;
    await typeInto(s, input, param[1], param[0]);
  }
  await typeInto(s, field('planning-goal-value'), value, '條件的值');
  await setSelect(s, field('planning-goal-role'), role);
  await sleep(500);
  await s.clickOn(act('planning-goal-done'), '完成');
  await sleep(800);
}

/** 不錄的：管理者帳號登錄 `DEMO_TPS` 那台 DICOM 接收端（已登錄就略過），並做一次 C-ECHO。 */
async function ensureTpsNode(ctx) {
  const [host, port] = process.env.DEMO_TPS.split(':');
  const cookie = `rtgaia_session=${await ctx.login('admin')}`;
  const nodes = await (await fetch(`${ctx.BE}/api/v1/dimse/nodes`, { headers: { cookie } })).json();
  let node = nodes.find((n) => n.name === TPS_NAME);
  if (!node) {
    const r = await fetch(`${ctx.BE}/api/v1/dimse/nodes`, {
      method: 'POST',
      headers: { cookie, 'content-type': 'application/json' },
      body: JSON.stringify({ name: TPS_NAME, ae_title: 'TPS_DEMO', host, port: Number(port), roles: { send: true, receive: false } }),
    });
    if (!r.ok) throw new Error(`登錄 TPS 節點失敗：${r.status} ${await r.text()}`);
    node = await r.json();
  }
  const echo = await fetch(`${ctx.BE}/api/v1/dimse/nodes/${node.node_id}/echo`, { method: 'POST', headers: { cookie } });
  if (!echo.ok) throw new Error(`TPS 節點 C-ECHO 失敗：${echo.status} ${await echo.text()}`);
}

export const SCENES = [
  {
    id: 't-login',
    async setup(s, ctx) {
      // 登出（清掉 session cookie）→ 登入頁
      await s.send('Network.deleteCookies', { name: 'rtgaia_session', url: s.origin });
      await s.send('Page.navigate', { url: `${ctx.FE}/#/library` });
      await s.send('Page.reload', { ignoreCache: false });
      await s.waitFor(`!!${LOGIN}`, '登入頁', 60000);
      await s.moveTo(1500, 700, 300);
      await sleep(800);
    },
    async run(s, rec) {
      rec.cue('打開 RT-Gaia 的網址（Chrome、Edge 都可以），先登入');
      await sleep(3500);
      rec.cue('帳號由管理者建立；角色決定能做什麼：檢視、勾畫、簽核、管理');
      await s.clickOn(LOGIN, '帳號');
      await s.type('physicist', { delay: 90 });
      await s.clickOn(`document.querySelector('input[autocomplete="current-password"]')`, '密碼');
      await s.type(process.env.DEMO_PASSWORD ?? 'demo-password-2026', { delay: 45 });
      await sleep(1200);
      await s.clickOn(`document.querySelector('form button[type=submit]')`, '登入');
      await s.waitFor(`!document.querySelector('input[autocomplete="username"]')`, '登入後', 30000);
      rec.cue('登入後是資料庫頁：所有病人的影像與 RT 物件都在這裡');
      await sleep(4000);
    },
  },
  {
    id: 't-import',
    async setup(s, ctx) {
      if (!process.env.DEMO_IMPORT_ZIP) throw new Error('要設 DEMO_IMPORT_ZIP（P21 的 CT ＋ RTSTRUCT zip）');
      await ensureUser(s, ctx, 'physicist');
      await s.send('Page.navigate', { url: `${ctx.FE}/#/library` });
      await s.waitFor(`!!${s.button('匯入…')}`, '資料庫頁', 60000);
      await sleep(1000);
    },
    async run(s, rec) {
      rec.cue('資料庫還是空的：先把病人的 DICOM 匯入');
      await sleep(3000);
      await s.clickOn(s.button('匯入…'), '匯入');
      await s.waitFor(`!!${IMPORT}`, '匯入面板');
      rec.cue('可以拖進資料夾、DICOM 檔或 zip；也可以匯入伺服器上的目錄，或從 PACS／DICOM 節點取回');
      await point(s, `${IMPORT}.querySelector('.dropzone')`, 5000);
      rec.cue('這裡選一個 zip：病人的 CT 與勾好輪廓的結構集（RTSTRUCT）');
      // 原生的選檔視窗不錄：攔下來，直接把檔案交給那個 <input>（畫面上照樣看得到按下按鈕）
      await s.send('Page.setInterceptFileChooserDialog', { enabled: true });
      await s.clickOn(s.button('選檔案／zip…'), '選檔案');
      const { result } = await s.send('Runtime.evaluate', { expression: `${IMPORT}.querySelectorAll('input[type=file]')[1]` });
      await s.send('DOM.setFileInputFiles', { files: [process.env.DEMO_IMPORT_ZIP], objectId: result.objectId });
      await s.send('Page.setInterceptFileChooserDialog', { enabled: false });
      await s.waitFor(`!!${s.button('開始上傳')}`, '上傳前的檢查', 60000);
      await sleep(2500);
      rec.cue('瀏覽器先檢查是不是 DICOM，再上傳；同一個 UID 內容不同會被拒絕，不會覆寫');
      await point(s, `${IMPORT}.querySelector('.import-ready')`, 4000);
      await s.clickOn(s.button('開始上傳'), '開始上傳');
      rec.cue('上傳，伺服器解開 zip、建目錄');
      await waitJob(s, rec, `${IMPORT}.querySelector('.import-result.done')`, '匯入', { speed: 2, timeout: 900000, failed: `${IMPORT}.querySelector('.import-result.failed')` });
      rec.cue('匯入完成：列出這一批動到的病人與序列數');
      await point(s, `${IMPORT}.querySelector('.import-result')`, 4500);
      await s.clickOn(`${IMPORT}.querySelector('button[aria-label="關閉"]')`, '關閉');
      await sleep(1500);
    },
  },
  {
    id: 't-open',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      // 版面跟著帳號存：先開一次設成劑量評估（PROTEAS 沒去臉 —— 預設的 2×2 有矢狀與 3D 格，不能出現）
      await openWith(s, ctx, [RS]);
      await setLayout(s, LAYOUT);
      await toggle(s, act('planning-toggle'), false);
      await toggle(s, s.button('計畫'), false);
      await freshLibrary(s, ctx);
      await s.moveTo(1500, 700, 300);
    },
    async run(s, rec) {
      rec.cue('用病歷號搜尋（也可以用姓名、日期、檢查類型篩選）');
      await s.clickOn(SEARCH, '搜尋欄');
      await s.type(PROTEAS.patient, { delay: 85 });
      await s.waitFor(`!!${rowWith('image', PROTEAS.images[0])}`, '影像列', 30000);
      await sleep(1500);
      rec.cue('目錄是 病人 → 檢查 → 影像，RT 物件（結構集、計畫、劑量）掛在它參照的影像底下');
      await point(s, rowWith('patient', PROTEAS.patient), 2500);
      await point(s, rowWith('image', PROTEAS.images[0]), 3000);
      rec.cue('勾計畫 CT：同一個座標系的結構集會自動一起勾');
      await s.clickOn(`${rowWith('image', PROTEAS.images[0])}.querySelector('input[type=checkbox]')`, 'CT 勾選');
      await sleep(1500);
      await point(s, RT_ROW(RS), 3000);
      rec.cue('按「開啟」進入檢視器');
      await s.clickOn(s.button('開啟'), '開啟');
      await waitViewer(s);
      await sleep(2500);
    },
  },
  {
    id: 't-viewer',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      if (!(await s.evaluate(`location.hash.includes('viewer')`))) await openWith(s, ctx, [RS]);
      await toggle(s, act('planning-toggle'), false);
      await toggle(s, s.button('計畫'), false);
      await sleep(800);
    },
    async run(s, rec) {
      rec.cue('檢視器：左邊是資料與結構，中間是影像格，上方工具列切換功能');
      await point(s, `document.querySelector('.left-sidebar') ?? ${STRUCTURES}`, 3000);
      await point(s, `document.querySelector('.viewport-cell')`, 2500);
      rec.cue('右上角的「版面」可以換格子的配置；做計畫用「劑量評估」：軸向、冠狀和 DVH 一起看');
      await point(s, `document.querySelector('.layout-picker select')`, 4000);
      const ax = await s.box(cell('軸向'));
      rec.cue('滾輪換切片；Ctrl ＋ 滾輪縮放');
      await s.moveTo(ax.x, ax.y);
      await s.wheel(-12, { delay: 90 });
      await sleep(600);
      await holding(s, 'ctrl', () => s.wheel(-3, { delay: 200 }));
      await sleep(1200);
      rec.cue('右鍵拖曳調窗寬、窗位');
      await s.drag([[ax.x, ax.y], ...Array.from({ length: 30 }, (_, i) => [ax.x + i * 4, ax.y - i * 2]), ...Array.from({ length: 30 }, (_, i) => [ax.x + 120 - i * 4, ax.y - 60 + i * 2])], { button: 3, stepMs: 30 });
      await sleep(1500);
      rec.cue('結構清單：每個結構標了 ROI 類型（PTV、ORGAN…），勾選框控制顯示');
      await point(s, STRUCTURES, 4000);
      rec.cue('只顯示這次計畫會用到的：靶區、腦幹、視神經、視交叉、眼睛與水晶體');
      await onlyStructures(s, KEEP);
      await sleep(2500);
      rec.cue('翻到兩個 PTV 的位置確認輪廓');
      await goToSlice(s, '軸向', PTV_SLICES[0]);
      await sleep(2500);
      await goToSlice(s, '軸向', PTV_SLICES[1]);
      await sleep(2500);
    },
  },
  {
    id: 't-goals',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      if (!(await s.evaluate(`location.hash.includes('viewer')`))) {
        await openWith(s, ctx, [RS]);
        await setLayout(s, LAYOUT);
        await onlyStructures(s, KEEP);
      }
      await toggle(s, s.button('計畫'), false);
      await sleep(800);
    },
    async run(s, rec) {
      rec.cue('工具列按「逆向計畫」，右邊打開計畫面板');
      await s.clickOn(act('planning-toggle'), '逆向計畫');
      await s.waitFor(`!!${PLANNING}`, '逆向計畫面板');
      await sleep(3000);
      rec.cue('第一步：處方。自己選結構、填整個療程的總劑量，按「加為靶區」');
      await point(s, `document.querySelector('.planning-add-target')`, 3000);
      for (const name of PTVS) {
        await pick(s, field('planning-rx-structure'), await optionText(s, field('planning-rx-structure'), name));
        await typeInto(s, field('planning-rx-new-dose'), '20', '處方劑量');
        await s.clickOn(act('planning-rx-add'), '加為靶區');
        await sleep(1200);
      }
      rec.cue('填分次數（這裡單次）：每個靶區會顯示每次劑量');
      await typeInto(s, field('planning-fractions'), '1', '分次數');
      await point(s, `document.querySelector('.planning-rx')`, 3500);
      rec.cue('第二步：套模板。選「腦部 SRS」（TG-101），自動加上靶區覆蓋、熱點與器官限制');
      await pick(s, field('planning-template'), 'builtin:brain-srs');
      await s.clickOn(act('planning-apply-template'), '套用模板');
      await s.waitFor(`document.querySelectorAll('.planning-goal-list > li').length >= 5`, '條件清單', 30000);
      await sleep(1500);
      await s.evaluate(smooth(`document.querySelector('.planning-goals')`));
      rec.cue('結構名稱自動對到 TG-263；模板的數值是文獻常用值，要依科內規範檢查');
      await point(s, `document.querySelector('.planning-goal-list')`, 5000);
      rec.cue('每一條可以編輯：結構、指標（最大、平均、Dx、Vx…）、數值');
      await s.clickOn(`document.querySelector('.planning-goal-list [data-action="planning-edit-goal"]')`, '編輯第一條');
      await s.waitFor(`!!document.querySelector('.planning-goal-editor')`, '條件編輯器', 10000);
      await point(s, `document.querySelector('.planning-goal-editor')`, 4500);
      rec.cue('「硬限制」一定要達成；「目標」在硬限制之內盡量好，依優先序（1 最高）處理');
      await point(s, field('planning-goal-role'), 5000);
      await s.clickOn(act('planning-goal-done'), '完成');
      await sleep(1000);
      rec.cue('模板沒有的自己補：兩側水晶體最大劑量 ≤ 1 Gy（目標）');
      for (const lens of ['Lens_L', 'Lens_R']) {
        await addGoal(s, await optionText(s, field('planning-add-structure'), lens), { metric: 'max', value: '1', param: ['體積 cc', '0.03'] });
      }
      await sleep(1500);
      rec.cue('條件組取個名字存檔：之後可以重用，同事也看得到（只能另存成自己的）');
      await s.evaluate(smooth(field('planning-name'), 'center'));
      await typeInto(s, field('planning-name'), 'P21 SRS 20Gy×1', '名稱');
      await s.clickOn(act('planning-save'), '存檔');
      await sleep(3000);
    },
  },
  {
    id: 't-optimize',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await s.waitFor(`!!${PLANNING}`, '逆向計畫面板（接著上一幕錄）', 10000);
      await s.evaluate(`${field('planning-technique')}?.scrollIntoView({ block: 'start' }); true`);
      await sleep(1200);
    },
    async run(s, rec) {
      rec.cue('第三步：選技術');
      await sleep(1500);
      rec.cue('IMRT：固定角度調強（step-and-shoot 或 sliding window）；VMAT：旋轉弧');
      await showOptions(s, field('planning-technique'), '技術', 5000);
      rec.cue('3D 順形、順形弧只最佳化 MU；電子是正向計畫；IMPT 是質子（研究用）');
      await showOptions(s, field('planning-technique'), '技術', 5000);
      rec.cue('這裡示範 IMRT（step-and-shoot）；其他技術的步驟一樣');
      await pick(s, field('planning-technique'), 'imrt');
      await sleep(1500);
      rec.cue('射束方向：沒有臨床計畫可參考，就從零建');
      await point(s, field('planning-plan'), 3000);
      rec.cue('機型（射束模型）：預設 6 MV 示範模型；等中心放在處方靶區的中心');
      await point(s, field('planning-machine'), 2500);
      await point(s, field('planning-isocenter'), 2500);
      rec.cue('射束：預設等角度 7 個；可以逐一改機架、准直器、床的角度，或讓它自動選角');
      await s.evaluate(smooth(`document.querySelector('.planning-beams')`, 'center'));
      await sleep(800);
      await point(s, `document.querySelector('.planning-beams')`, 3000);
      await point(s, field('planning-auto-angles'), 2500);
      rec.cue('計算網格：靶區小（SRS）用 2.5 mm；一般 3–4 mm 就夠，越細越慢');
      await pick(s, field('planning-spacing'), '2.5');
      await sleep(800);
      rec.cue('子射束寬度、通量平滑、MU 效率（劑量差不多時偏好少 MU）用預設');
      await point(s, field('planning-beamlet'), 1800);
      await point(s, field('planning-smoothing'), 1800);
      await point(s, field('planning-mu-efficiency'), 2200);
      rec.cue('勾「擺位誤差 ±3 mm」：每條條件會多列病人偏移時最差的值');
      await s.clickOn(field('planning-robustness'), '擺位誤差');
      await sleep(1500);
      rec.cue('「正常組織」：靶區外的劑量上限隨距離下降，避免劑量散開');
      await point(s, field('planning-nto'), 3500);
      rec.cue('按「開始最佳化」：理想通量 → 取捨候選 → 葉片序列 → 開口與 MU → GPU Monte Carlo');
      const job = await submitPlanning(s);
      await sleep(2500);
      rec.cue('在伺服器上跑，可以關掉面板做別的事（這一段加速播放）');
      await waitJob(s, rec, `${job}?.dataset.status === 'done'`, '最佳化', { speed: 60, failed: `${job}?.dataset.status === 'failed' && ${job}` });
      rec.cue(null);
      s.planningJob = job;
    },
  },
  {
    id: 't-review',
    async setup(s, ctx) {
      if (!(await s.evaluate(`!!${PLANNING}`))) {
        // 單獨重錄這一幕：重新開病例、打開計畫面板（做完的工作跟著病例留著）
        await ensureUser(s, ctx, 'physicist');
        await openWith(s, ctx, [RS]);
        await setLayout(s, LAYOUT);
        await onlyStructures(s, KEEP);
        await toggle(s, s.button('計畫'), false);
        await toggle(s, act('planning-toggle'), true);
        await s.waitFor(`!!document.querySelector('.planning-jobs > li[data-status="done"]')`, '做完的最佳化工作', 60000);
        await goToSlice(s, '軸向', PTV_SLICES[1]);
      }
      if (!s.planningJob) {
        const id = await s.evaluate(`[...document.querySelectorAll('.planning-jobs > li[data-status="done"]')].pop()?.dataset.job ?? ''`);
        if (!id) throw new Error('沒有做完的最佳化工作（先錄 t-optimize）');
        s.planningJob = `document.querySelector('.planning-jobs > li[data-job="${id}"]')`;
      }
      await s.evaluate(`${s.planningJob}?.scrollIntoView({ block: 'start' }); true`);
      await sleep(1000);
    },
    async run(s, rec) {
      const job = s.planningJob;
      const c1 = (action) => `${job}.querySelector('.planning-candidate[data-candidate="c1"] [data-action="${action}"]')`;
      rec.cue('第四步：看結果。「理想通量」是這組方向能做到多好的參考，「建議計畫」才能照射');
      await s.evaluate(smooth(`${job}?.querySelector('.planning-candidate')`));
      await sleep(5000);
      rec.cue('綠色標籤：硬限制全部達成；也列出達成幾條目標');
      await point(s, `${job}.querySelector('.planning-candidate .badge')`, 4000);
      rec.cue('每個建議計畫的射束、段數、MU，和機器檢查（最小 MU、葉片間隙）');
      await point(s, `${job}.querySelector('.planning-candidate .planning-checks') ?? ${job}.querySelector('.planning-candidate')`, 4500);
      rec.cue('擺位誤差 ±3 mm：每條條件在病人偏移時最差會變多少');
      await point(s, `${job}.querySelector('.planning-candidate')`, 4000);
      rec.cue('比較表：每條條件在各個計畫的值，最好的格子標出來（* 是硬限制）');
      await s.evaluate(smooth(`${job}.querySelector('.planning-compare')`, 'center'));
      await sleep(5500);
      const sliders = `[...${job}.querySelectorAll('[data-field="planning-nav-weight"]')]`;
      if (await s.evaluate(`${sliders}.length > 1`)) {
        rec.cue('在取捨之間調整：拉滑桿，比較表多一欄「導航點」，即時算出來');
        await s.evaluate(smooth(`${job}.querySelector('.planning-nav')`, 'center'));
        await sleep(800);
        await setRange(s, `${sliders}[1]`, 50, '取捨滑桿');
        await s.waitFor(`[...${job}.querySelectorAll('.planning-compare th')].some((th) => th.textContent.includes('導航點'))`, '導航點欄', 60000);
        await sleep(1500);
        await s.evaluate(smooth(`${job}.querySelector('.planning-compare')`, 'center'));
        await sleep(4500);
        rec.cue('滿意的話按「把這一點做成可照射計畫」；這裡直接用平衡的那一個');
        await point(s, act('planning-nav-deliver'), 3500);
      }
      rec.cue('報告可以下載成 CSV，或列印存成 PDF：在 TPS 重建條件時對照用');
      await point(s, act('planning-report'), 2000);
      await point(s, act('planning-report-pdf'), 2000);
      rec.cue('載入平衡計畫的劑量');
      await s.evaluate(smooth(c1('planning-load'), 'center'));
      await sleep(800);
      await s.clickOn(c1('planning-load'), '載入劑量');
      await sleep(3500);
      rec.cue('影像上看等劑量分佈，DVH 看靶區覆蓋與器官劑量');
      await point(s, `[...document.querySelectorAll('.viewport-cell')][0]`, 4500);
      await point(s, `[...document.querySelectorAll('.viewport-cell')].pop()`, 4500);
      rec.cue('存入資料庫：RTPLAN（實驗用、未核可，標籤 RTG-…）連同它的劑量');
      await s.evaluate(smooth(c1('planning-save-library'), 'center'));
      await sleep(800);
      await s.clickOn(c1('planning-save-library'), '存入資料庫');
      await s.waitFor(`document.body.innerText.includes('RTG-')`, '存好的提示', 120000);
      await sleep(4000);
    },
  },
  {
    id: 't-verify',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await openWith(s, ctx, [RS, 'RTG-']);
      await setLayout(s, LAYOUT);
      await onlyStructures(s, KEEP);
      await toggle(s, act('planning-toggle'), false);
      await toggle(s, s.button('計畫'), true);
      await choosePlan(s, 'RTG-');
      await goToSlice(s, '軸向', PTV_SLICES[1]);
      await sleep(1500);
    },
    async run(s, rec) {
      rec.cue('第五步：獨立驗算。重新開啟病例，帶剛存的計畫與它的劑量');
      await sleep(3500);
      rec.cue('計畫面板：射束、MU；射束視角看 MLC 開口');
      await point(s, `document.querySelector('.right-sidebar')`, 4500);
      rec.cue('「重算劑量」：另一個引擎（GPU Monte Carlo）重算，10 億個歷史、計分網格 2 mm');
      await s.evaluate(`${DOSECALC}?.querySelector('[data-action=dosecalc-submit]')?.scrollIntoView({ behavior: 'smooth', block: 'center' }); true`);
      await sleep(1200);
      await pick(s, field('dosecalc-histories'), '標準（10 億個歷史）');
      await pick(s, field('dosecalc-grid'), 'ct');
      await pick(s, field('dosecalc-calc-spacing'), '2');
      const job = await submitDosecalc(s);
      rec.cue('計算中（加速播放）');
      await waitJob(s, rec, `${job}?.querySelector('[data-action=dosecalc-load]')`, '重算', { speed: 8 });
      await s.evaluate(`${job}?.scrollIntoView({ block: 'center' }); true`);
      rec.cue('結果寫明用了哪個射束模型（示範模型）與統計不確定度');
      await point(s, `${job}.querySelector('.dosecalc-notes') ?? ${job}`, 4500);
      rec.cue('載入後和計畫劑量做 γ 比對（3%/2 mm、全域、10% 門檻）');
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-load]')`, '載入結果');
      await s.waitFor(`!!${job}?.querySelector('[data-action=dosecalc-tps-gamma]')`, '載入完成', 120000);
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-tps-gamma]')`, 'γ 比對');
      await waitJob(s, rec, `${job}?.querySelector('.dosecalc-gamma')`, 'γ', { speed: 10, timeout: 1800000 });
      await point(s, `${job}.querySelector('.dosecalc-gamma')`, 4500);
      rec.cue('DVH 對照：計畫劑量與獨立重算疊在一起');
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-tps-dvh]')`, 'DVH 對照');
      await sleep(5500);
    },
  },
  {
    id: 't-export',
    async setup(s, ctx) {
      if (process.env.DEMO_TPS) await ensureTpsNode(ctx);
      await ensureUser(s, ctx, 'physicist');
      await s.send('Page.setDownloadBehavior', { behavior: 'allow', downloadPath: join(ctx.OUT, 'downloads') });
      await freshLibrary(s, ctx);
      await s.evaluate(`(() => { const i = ${SEARCH}; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(PROTEAS.patient)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
      await s.waitFor(`!!${RT_ROW('RTG-')}`, '存進資料庫的計畫', 30000);
      await sleep(1000);
    },
    async run(s, rec) {
      const plan = `[...document.querySelectorAll('.catalog-tree tr[data-rt="plan"]')].find((r) => r.innerText.includes('RTG-'))`;
      rec.cue('最後一步：把計畫交給臨床 TPS。回到資料庫，存的計畫與劑量都在病人底下');
      await point(s, plan, 4500);
      if (process.env.DEMO_TPS) {
        rec.cue('「⇪」用 DICOM C-STORE 送到登錄的節點（這裡是一台模擬的 TPS）');
        await s.clickOn(`${plan}.querySelector('.send-btn')`, '送到節點');
        await s.waitFor(`!!document.querySelector('.send-dialog')`, '送出對話框', 10000);
        await sleep(2500);
        await s.clickOn(`[...document.querySelectorAll('.send-dialog button')].find((b) => b.textContent.trim() === '送出')`, '送出');
        await s.waitFor(`!!document.querySelector('.send-dialog .job.done, .send-dialog .job.failed')`, '送出完成', 120000);
        if (await s.evaluate(`!!document.querySelector('.send-dialog .job.failed')`)) throw new Error(`送出失敗：${await s.evaluate(`document.querySelector('.send-dialog').innerText`)}`);
        rec.cue('送出完成');
        await sleep(3500);
        await s.clickOn(`[...document.querySelectorAll('.send-dialog button')].find((b) => b.textContent.trim() === '關閉')`, '關閉');
        await sleep(1000);
      }
      rec.cue('也可以按「⤓」下載成 zip，再從 TPS 匯入');
      await s.clickOn(`${plan}.querySelector('a.download')`, '下載');
      await sleep(3000);
      rec.cue('在 TPS 匯入、重算、修改，經過一般的計畫審查與核可後才能用於治療');
      await sleep(5000);
    },
  },
];

/** 預設錄的幕（依序）。 */
export const DEFAULT_SCENES = SCENES.map((x) => x.id);

/** 給其他教學情境（各種技術、細部功能）共用。 */
export const thelpers = { openWith, pick, showOptions, addGoal, smooth, LAYOUT, KEEP, PTVS, PTV_SLICES, RS };
