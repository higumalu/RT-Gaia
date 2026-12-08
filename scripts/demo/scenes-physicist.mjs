/**
 * 物理師的一個完整流程（中文介面、中文字幕）：拿到處方 → 開病例、檢查輪廓 → 設處方與條件 → 最佳化 → 評估、存成計畫 → 獨立重算。
 * 跟 demo 影片同一套錄影工具：
 *
 *   node scripts/demo/record.mjs --set physicist --lang zh-TW --out <dir>
 *   node scripts/demo/render.mjs --set physicist --lang zh-TW --out <dir> --out-name physicist.mp4
 *
 * 病例：PROTEAS P21（兩顆腦轉移，CC BY 4.0；影像沒去臉 → 只出軸向、冠狀與 BEV，不出 3D、不出矢狀）。
 * 各幕依序錄（最後一幕用前面存進資料庫的計畫）。選擇器優先用 data-*；文字用中文介面的字樣。
 */
import { sleep } from './lib/screen.mjs';
import { helpers } from './scenes.mjs';
import { vhelpers } from './scenes-validation.mjs';

const { rowWith, chooseOption, typeInto, onlyStructures, ensureUser, waitViewer, goToSlice } = helpers;
const { act, field, optionText, freshLibrary, setLayout, toggle, point, waitJob, choosePlan, submitDosecalc, submitPlanning, setSelect, SEARCH, PLANNING, DOSECALC, PROTEAS } = vhelpers;

export const CARDS = {
  title: ['RT-Gaia：物理師的計畫流程', '處方 → 輪廓檢查 → 條件 → 最佳化 → 評估 → 存計畫 → 獨立重算', '研究用軟體，不是醫療器材'],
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
const STRUCTURES = `document.querySelector('.structure-list') ?? [...document.querySelectorAll('li')].find((l) => l.querySelector(':scope > span.name'))?.parentElement`;
const smooth = (expr, block = 'start') => `(${expr})?.scrollIntoView({ behavior: 'smooth', block: '${block}' }); true`;
/** RT 物件列：只留文字含 `keep` 其中之一的（勾影像時同座標系的結構集、計畫、劑量會一起勾上）。回改了幾列。 */
const keepRtRows = (keep) => `(() => {
  let n = 0;
  for (const r of document.querySelectorAll('.catalog-tree tr[data-kind="rt"]')) {
    const c = r.querySelector('input[type=checkbox]');
    const want = ${JSON.stringify(keep)}.some((k) => r.innerText.includes(k));
    if (c && c.checked !== want) { c.click(); n += 1; }
  }
  return n;
})()`;
/** 不錄的開病例：搜尋病人 → 勾 CT → RT 物件只留 `keep` → 開啟。 */
async function openWith(s, ctx, keep) {
  await freshLibrary(s, ctx);
  await s.evaluate(`(() => { const i = ${SEARCH}; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(PROTEAS.patient)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
  await s.waitFor(`!!${rowWith('image', PROTEAS.images[0])}`, '影像列', 30000);
  await s.evaluate(`(() => { const c = ${rowWith('image', PROTEAS.images[0])}.querySelector('input[type=checkbox]'); if (!c.checked) c.click(); return true; })()`);
  await sleep(1200);
  for (const k of keep) await s.waitFor(`!!${rowWith('rt', k)}`, `RT 物件 ${k}`, 30000);
  await s.evaluate(keepRtRows(keep));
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
const RS = 'CT_1';
/** 錄得到的：新增一條條件（選結構 → 新增 → 指標、參數、值 → 完成）。`param`：[參數欄位的標籤開頭, 值]。 */
async function addGoal(s, structure, { metric, value, role = 'objective', param = null, unit = null }) {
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
  if (unit) await setSelect(s, `${EDITOR}.querySelector('select[aria-label="單位"]')`, unit);
  await setSelect(s, field('planning-goal-role'), role);
  await sleep(500);
  await s.clickOn(act('planning-goal-done'), '完成');
  await sleep(800);
}

export const SCENES = [
  {
    id: 'p-open',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      // 版面跟著帳號存：先開一次設好版面，再回資料庫頁從頭錄
      await openWith(s, ctx, [RS]);
      await setLayout(s, LAYOUT);
      await toggle(s, act('planning-toggle'), false);
      await toggle(s, s.button('計畫'), false);
      await freshLibrary(s, ctx);
      await s.moveTo(1500, 700, 300);
    },
    async run(s, rec) {
      rec.cue('物理師拿到處方：兩顆腦轉移（PTV、PTV2）各 20 Gy、單次，處方到 80% 等劑量線');
      await sleep(4500);
      rec.cue('在資料庫搜尋病歷號');
      await s.clickOn(SEARCH, '搜尋欄');
      await s.type(PROTEAS.patient, { delay: 85 });
      await s.waitFor(`!!${rowWith('image', PROTEAS.images[0])}`, '影像列', 30000);
      await sleep(1500);
      rec.cue('勾計畫 CT：同一個座標系的結構集會一起帶進來');
      await s.clickOn(`${rowWith('image', PROTEAS.images[0])}.querySelector('input[type=checkbox]')`, 'CT 勾選');
      await sleep(2500);
      rec.cue('這次從零開始計畫：只帶結構集，臨床計畫與劑量不勾');
      const rows = await s.evaluate(`[...document.querySelectorAll('.catalog-tree tr[data-kind="rt"]')].filter((r) => r.querySelector('input[type=checkbox]')?.checked && !r.innerText.includes(${JSON.stringify(RS)})).length`);
      for (let i = 0; i < rows; i += 1) {
        await s.clickOn(`[...document.querySelectorAll('.catalog-tree tr[data-kind="rt"]')].find((r) => r.querySelector('input[type=checkbox]')?.checked && !r.innerText.includes(${JSON.stringify(RS)}))?.querySelector('input[type=checkbox]')`, '取消勾選');
        await sleep(900);
      }
      await sleep(1500);
      rec.cue('開啟病例');
      await s.clickOn(s.button('開啟'), '開啟');
      await waitViewer(s);
      await sleep(2500);
    },
  },
  {
    id: 'p-contours',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      if (!(await s.evaluate(`location.hash.includes('viewer')`))) {
        await openWith(s, ctx, [RS]);
        await setLayout(s, LAYOUT);
      }
      await sleep(800);
    },
    async run(s, rec) {
      rec.cue('先檢查輪廓：靶區與危及器官都在，每個結構都標了 ROI 類型（PTV、ORGAN…）');
      await point(s, STRUCTURES, 4500);
      rec.cue('只顯示這次計畫會用到的結構');
      await onlyStructures(s, KEEP);
      await sleep(2500);
      rec.cue('捲動切片確認兩個 PTV 的位置');
      await goToSlice(s, '軸向', PTV_SLICES[0]);
      await sleep(2500);
      await goToSlice(s, '軸向', PTV_SLICES[1]);
      await sleep(2500);
    },
  },
  {
    id: 'p-goals',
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
      rec.cue('打開「逆向計畫」');
      await s.clickOn(act('planning-toggle'), '逆向計畫');
      await s.waitFor(`!!${PLANNING}`, '逆向計畫面板');
      await sleep(2500);
      rec.cue('處方由自己設定，不從結構名稱猜：選結構、填總劑量 20 Gy、加為靶區');
      for (const name of PTVS) {
        await pick(s, field('planning-rx-structure'), await optionText(s, field('planning-rx-structure'), name));
        await typeInto(s, field('planning-rx-new-dose'), '20', '處方劑量');
        await s.clickOn(act('planning-rx-add'), '加為靶區');
        await sleep(900);
      }
      rec.cue('分次數 1：每個靶區顯示每次劑量');
      await typeInto(s, field('planning-fractions'), '1', '分次數');
      await point(s, `document.querySelector('.planning-rx')`, 3000);
      rec.cue('套用「腦部 SRS」模板：TG-101 的器官限制，加上靶區的覆蓋與熱點條件');
      await pick(s, field('planning-template'), 'builtin:brain-srs');
      await s.clickOn(act('planning-apply-template'), '套用模板');
      await s.waitFor(`document.querySelectorAll('.planning-goal-list > li').length >= 5`, '條件清單', 30000);
      await sleep(1200);
      await s.evaluate(smooth(`document.querySelector('.planning-goals')`));
      rec.cue('結構名稱自動對到 TG-263；每條是「硬限制」或「目標＋優先序」');
      await point(s, `document.querySelector('.planning-goal-list')`, 5000);
      rec.cue('模板沒有的器官自己補：兩側水晶體最大劑量 ≤ 1 Gy（目標）');
      for (const lens of ['Lens_L', 'Lens_R']) {
        await addGoal(s, await optionText(s, field('planning-add-structure'), lens), { metric: 'max', value: '1', param: ['體積 cc', '0.03'] });
      }
      await sleep(1500);
      rec.cue('條件組存檔：之後可以重用，也能給同事看');
      await s.evaluate(smooth(field('planning-name'), 'center'));
      await typeInto(s, field('planning-name'), 'P21 SRS 20Gy×1', '名稱');
      await s.clickOn(act('planning-save'), '存檔');
      await sleep(2500);
    },
  },
  {
    id: 'p-optimize',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await s.waitFor(`!!${PLANNING}`, '逆向計畫面板（接著上一幕錄）', 10000);
      await s.evaluate(`${field('planning-technique')}?.scrollIntoView({ block: 'start' }); true`);
      await sleep(1200);
    },
    async run(s, rec) {
      rec.cue('技術選 VMAT；從零開始做，不參考臨床計畫');
      await pick(s, field('planning-technique'), 'vmat');
      await pick(s, field('planning-plan'), '');
      await sleep(800);
      rec.cue('等中心放在靶區中心；射束用預設：兩個全弧，機型預設 6 MV');
      await point(s, field('planning-isocenter'), 2500);
      await point(s, field('planning-machine'), 2000);
      rec.cue('SRS 小靶區：計算網格 2.5 mm；弧的葉片序列「照梯度長開口」');
      await pick(s, field('planning-spacing'), '2.5');
      await pick(s, field('planning-vmat-sequencing'), 'aperture');
      await sleep(1000);
      rec.cue('開始最佳化：理想通量 → 取捨候選 → 葉片序列 → 開口與 MU 最佳化 → GPU Monte Carlo');
      const job = await submitPlanning(s);
      await sleep(2500);
      rec.cue('伺服器上跑（這一段加速播放）');
      await waitJob(s, rec, `${job}?.dataset.status === 'done'`, '最佳化', { speed: 120, failed: `${job}?.dataset.status === 'failed' && ${job}` });
      rec.cue(null);
      s.planningJob = job;
    },
  },
  {
    id: 'p-review',
    async setup(s) {
      if (!s.planningJob) {
        const id = await s.evaluate(`[...document.querySelectorAll('.planning-jobs > li[data-status="done"]')].pop()?.dataset.job ?? ''`);
        if (!id) throw new Error('沒有做完的最佳化工作（先錄 p-optimize）');
        s.planningJob = `document.querySelector('.planning-jobs > li[data-job="${id}"]')`;
      }
      await s.evaluate(`${s.planningJob}?.scrollIntoView({ block: 'start' }); true`);
      await sleep(1000);
    },
    async run(s, rec) {
      const job = s.planningJob;
      const c1 = (action) => `${job}.querySelector('.planning-candidate[data-candidate="c1"] [data-action="${action}"]')`;
      rec.cue('幾個建議計畫：平衡的，以及偏重某一邊的取捨；每個標明硬限制是否全部達成');
      await s.evaluate(smooth(`${job}?.querySelector('.planning-candidate')`));
      await sleep(5000);
      rec.cue('每個計畫的 MU、控制點、機器檢查（葉片速度、每度 MU、照射時間）');
      await point(s, `${job}.querySelector('.planning-candidate')`, 4500);
      rec.cue('並排比較：每條條件的值，最好的格子標出來');
      await s.evaluate(smooth(`document.querySelector('.planning-compare')`, 'center'));
      await sleep(5500);
      rec.cue('選平衡的那一個，載入它的劑量');
      await s.evaluate(smooth(c1('planning-load'), 'center'));
      await sleep(800);
      await s.clickOn(c1('planning-load'), '載入劑量');
      await sleep(3500);
      rec.cue('在影像上看等劑量分佈，DVH 看靶區覆蓋與器官劑量');
      await point(s, `[...document.querySelectorAll('.viewport-cell')][0]`, 4000);
      await point(s, `[...document.querySelectorAll('.viewport-cell')].pop()`, 4500);
      rec.cue('存入資料庫：RTPLAN（實驗用、未核可）連同它的劑量');
      await s.evaluate(smooth(c1('planning-save-library'), 'center'));
      await sleep(800);
      await s.clickOn(c1('planning-save-library'), '存入資料庫');
      await s.waitFor(`document.body.innerText.includes('RTG-')`, '存好的提示', 120000);
      await sleep(4000);
    },
  },
  {
    id: 'p-verify',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await openWith(s, ctx, [RS, 'RTG-']);
      await setLayout(s, LAYOUT);
      await onlyStructures(s, KEEP);
      await toggle(s, act('planning-toggle'), false);
      await toggle(s, s.button('計畫'), true);
      await choosePlan(s, 'RTG-');
      await sleep(1500);
    },
    async run(s, rec) {
      rec.cue('重新開啟病例：帶剛存的計畫（RTG-…）與它的劑量');
      await sleep(3500);
      rec.cue('計畫面板：弧、控制點、MU；射束視角看 MLC 開口');
      await point(s, `document.querySelector('.right-sidebar')`, 4500);
      rec.cue('獨立重算：GPU Monte Carlo、10 億個歷史、計分網格 2 mm');
      await s.evaluate(`${DOSECALC}?.querySelector('[data-action=dosecalc-submit]')?.scrollIntoView({ behavior: 'smooth', block: 'center' }); true`);
      await sleep(1200);
      await pick(s, field('dosecalc-histories'), '標準（10 億個歷史）');
      await pick(s, field('dosecalc-grid'), 'ct');
      await pick(s, field('dosecalc-calc-spacing'), '2');
      const job = await submitDosecalc(s);
      rec.cue('計算中（加速播放）');
      await waitJob(s, rec, `${job}?.querySelector('[data-action=dosecalc-load]')`, '重算', { speed: 8 });
      await s.evaluate(`${job}?.scrollIntoView({ block: 'center' }); true`);
      rec.cue('結果寫明射束模型（示範模型）與統計不確定度');
      await point(s, `${job}.querySelector('.dosecalc-notes') ?? ${job}`, 4000);
      rec.cue('載入後和計畫劑量做 γ 比對（3%/2 mm、全域、10% 門檻）');
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-load]')`, '載入結果');
      await s.waitFor(`!!${job}?.querySelector('[data-action=dosecalc-tps-gamma]')`, '載入完成', 120000);
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-tps-gamma]')`, 'γ 比對');
      await waitJob(s, rec, `${job}?.querySelector('.dosecalc-gamma')`, 'γ', { speed: 10, timeout: 1800000 });
      await point(s, `${job}.querySelector('.dosecalc-gamma')`, 4500);
      rec.cue('DVH 對照：計畫劑量與獨立重算疊在一起');
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-tps-dvh]')`, 'DVH 對照');
      await sleep(5000);
      rec.cue('接下來：把 RTPLAN 匯出到臨床 TPS，在那裡重算、修改、核可');
      await sleep(4000);
    },
  },
];

/** 預設錄的幕（依序）。 */
export const DEFAULT_SCENES = SCENES.map((x) => x.id);
