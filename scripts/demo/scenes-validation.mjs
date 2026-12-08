/**
 * 劑量計算與逆向計畫的驗證情境（中文介面、中文字幕）。跟 demo 影片同一套錄影工具：
 *
 *   node scripts/demo/record.mjs --set validation --lang zh-TW --out <dir>
 *   node scripts/demo/render.mjs --set validation --lang zh-TW --out <dir> --out-name validation.mp4
 *
 * 各幕依序錄（後面的幕用前面存進資料庫的計畫）：
 *   v-recalc     臨床計畫驗證：PROTEAS 的 TPS 計畫 → GPU Monte Carlo 重算 → γ 對 TPS → DVH 對照
 *   v-plan-srs   逆向計畫：PROTEAS 的 RS → SRS 模板 → VMAT（照梯度長開口）→ 候選、比較 → 存入資料庫
 *   v-verify-new 做出來的計畫再驗證：重新開啟（帶剛存的計畫與它的劑量）→ 重算 → γ 對計畫劑量 → DVH
 *   v-plan-panc  逆向計畫：Pancreatic 的 ROI 加為靶區 → 腹部模板 → 手動加器官條件 → IMRT 取捨候選 → 導航
 *   v-no-ct      錯誤處理：只有 MR 的病例（VS）
 * 選擇器優先用 data-*；文字用中文介面的字樣（apps/viewer/src/core/i18n 的鍵）。
 */
import { sleep } from './lib/screen.mjs';
import { helpers } from './scenes.mjs';

const { rowWith, cell, chooseOption, typeInto, onlyStructures, ensureUser } = helpers;

export const CARDS = {
  title: ['RT-Gaia 劑量計算驗證', '計畫驗證 · 由 RS 做多種計畫 · 獨立重算', '研究用軟體，不是醫療器材'],
  ending: [
    'RT-Gaia',
    '測試方法與判定：scripts/validate-dosecalc.py',
    'PROTEAS（Zenodo, CC BY 4.0）· Pancreatic-CT-CBCT-SEG、Vestibular-Schwannoma-SEG（TCIA, CC BY 4.0）',
    '射束模型是示範模型 —— 研究用軟體，不是醫療器材',
  ],
};

const SEARCH = `document.querySelector('input[placeholder^="搜尋病歷號"]')`;
const PLANNING = `document.querySelector('.planning-panel')`;
const DOSECALC = `document.querySelector('.plan-dosecalc')`;
const PROTEAS = { patient: 'RPRO29', study: '（無描述）', images: ['512×512×355'], rts: ['AP1MTFINAL'] };
const PANCREAS = { patient: 'Pancreas-CT-CB_014', study: 'UPPER GI', images: ['DI'], rts: [] };
const VS = { patient: 'VS-SEG-131', study: null, images: [], rts: [] };

const act = (name) => `document.querySelector('[data-action="${name}"]')`;
const field = (name) => `document.querySelector('[data-field="${name}"]')`;
// 結構選單顯示「名稱 · ROI 類型」：照名稱找到那一項的完整文字
const optionText = async (s, selectExpr, name) => {
  const text = await s.evaluate(`[...(${selectExpr}).options].map((o) => o.textContent.trim()).find((x) => x === ${JSON.stringify(name)} || x.startsWith(${JSON.stringify(`${name} · `)}))`);
  if (!text) throw new Error(`下拉選單沒有結構：${name}`);
  return text;
};

// ── 不錄的準備 ──────────────────────────────────────────────────────────────
async function freshLibrary(s, ctx) {
  await s.send('Page.navigate', { url: `${ctx.FE}/#/library` });
  await s.waitFor(`document.querySelectorAll('.catalog-tree tr[data-kind="patient"]').length >= 1`, '資料庫頁', 60000);
  await s.evaluate(`(${s.button('清空')})?.click(); true`);
  await sleep(500);
}

/** 用搜尋展開整條路徑（病人 → study → 影像 → RT 物件），勾要的列，再按「開啟」。 */
async function openCase(s, ctx, { patient, images = [], rts = [], study = null }) {
  await freshLibrary(s, ctx);
  await s.evaluate(`(() => { const i = ${SEARCH}; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(patient)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
  await s.waitFor(`!!${rowWith('patient', patient)}`, `病人 ${patient}`);
  if (study && !(await s.evaluate(`!!${rowWith('study', study)}`))) await s.evaluate(`${rowWith('patient', patient)}.click(); true`);
  for (const image of images) {
    await s.waitFor(`!!${rowWith('image', image)}`, `影像 ${image}`);
    await s.evaluate(`(() => { const c = ${rowWith('image', image)}.querySelector('input[type=checkbox]'); if (!c.checked) c.click(); return true; })()`);
    await sleep(400);
  }
  for (const rt of rts) {
    // 同一段文字的列都勾（例：存入資料庫的計畫與它的劑量都帶 RTG-… 的標籤）
    await s.waitFor(`!!${rowWith('rt', rt)}`, `RT 物件 ${rt}`);
    await s.evaluate(`(() => { for (const r of document.querySelectorAll('.catalog-tree tr[data-kind="rt"]')) { if (!r.innerText.includes(${JSON.stringify(rt)})) continue; const c = r.querySelector('input[type=checkbox]'); if (c && !c.checked) c.click(); } return true; })()`);
    await sleep(600);
  }
  await s.evaluate(`(${s.button('開啟')}).click(); true`);
  await s.waitFor(`location.hash.includes('viewer') && document.querySelectorAll('.viewport-cell canvas, .viewport-cell .render3d-img').length >= 1`, '檢視器', 300000);
  await s.waitFor(`!document.querySelector('.mask-loading')`, '結構載入完', 300000);
  await sleep(1500);
}

async function setLayout(s, label) {
  const ok = await s.evaluate(`(() => {
    const sel = document.querySelector('.layout-picker select');
    const opt = [...sel.options].find((o) => o.textContent.trim() === ${JSON.stringify(label)});
    if (!opt) return false;
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, opt.value);
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  if (!ok) throw new Error(`沒有這個版面：${label}`);
  await sleep(800);
  await s.evaluate(`(${s.button('重設版面')})?.click(); true`);
  await sleep(1000);
}

/** 不錄的：工具列的模式按鈕（計畫、逆向計畫）打開或關掉。 */
async function toggle(s, expr, on) {
  await s.evaluate(`(() => { const b = ${expr}; if (b && (b.getAttribute('aria-pressed') === 'true') !== ${on}) b.click(); return true; })()`);
  await sleep(900);
}
const PLANS_BUTTON = s0 => s0.button('計畫');

/** 錄得到的：游標移到元素上停一下（讓人看清楚）。 */
async function point(s, expr, ms = 2000) {
  const b = await s.box(expr);
  if (b) await s.moveTo(b.x, b.y);
  await sleep(ms);
}

/** 不錄的：直接設 select 的值（不需要錄下拉的過程）。 */
async function setSelect(s, expr, value) {
  const ok = await s.evaluate(`(() => {
    const sel = ${expr};
    if (!sel || ![...sel.options].some((o) => o.value === ${JSON.stringify(value)})) return false;
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, ${JSON.stringify(value)});
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  if (!ok) throw new Error(`下拉選單沒有 ${value}`);
  await sleep(500);
}

/** 等一個工作做完（加速段）：`done` 是完成的條件；失敗的提示出現就丟錯。 */
async function waitJob(s, rec, done, what, { speed = 20, timeout = 3600000, failed = null } = {}) {
  rec.mark('fast', 'begin', { speed });
  const t0 = Date.now();
  while (!(await s.evaluate(`!!(${done})`))) {
    if (failed && (await s.evaluate(`!!(${failed})`))) throw new Error(`${what}失敗：${await s.evaluate(`(${failed})?.innerText ?? ''`)}`);
    if (Date.now() - t0 > timeout) throw new Error(`${what}超過 ${timeout / 60000} 分鐘`);
    await sleep(2000);
  }
  rec.mark('fast', 'end');
  await sleep(800);
}

/** 不錄的：計畫面板選哪一份計畫（病例有好幾份時才有選單；依標籤開頭）。 */
async function choosePlan(s, prefix) {
  await s.evaluate(`(() => {
    const sel = document.querySelector('select[aria-label="選計畫"]');
    if (!sel) return true;
    const opt = [...sel.options].find((o) => o.textContent.trim().startsWith(${JSON.stringify(prefix)}));
    if (!opt) throw new Error('沒有計畫 ' + ${JSON.stringify(prefix)});
    Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, opt.value);
    sel.dispatchEvent(new Event('change', { bubbles: true }));
    return true;
  })()`);
  await sleep(1500);
}

/** 錄得到的：按「重算劑量」→ 回新出現的那一列工作（選擇器；清單裡可能還有以前的工作）。 */
async function submitDosecalc(s) {
  const LIST = `[...document.querySelectorAll('.plan-dosecalc-jobs > li[data-job]')]`;
  const before = await s.evaluate(`${LIST}.map((l) => l.dataset.job)`);
  await s.clickOn(act('dosecalc-submit'), '重算劑量');
  await s.waitFor(`${LIST}.some((l) => !${JSON.stringify(before)}.includes(l.dataset.job)) || !!document.querySelector('.dosecalc-problem')`, '送出', 60000);
  const problem = await s.evaluate(`document.querySelector('.dosecalc-problem')?.innerText ?? ''`);
  if (problem) throw new Error(`送出被拒：${problem}`);
  const id = await s.evaluate(`${LIST}.find((l) => !${JSON.stringify(before)}.includes(l.dataset.job)).dataset.job`);
  return `document.querySelector('.plan-dosecalc-jobs > li[data-job="${id}"]')`;
}

/** 錄得到的：按「開始最佳化」→ 回新出現的那一列工作（選擇器；清單裡可能還有以前的工作）。 */
async function submitPlanning(s) {
  const before = await s.evaluate(`[...document.querySelectorAll('.planning-jobs > li')].map((l) => l.dataset.job)`);
  await s.clickOn(act('planning-submit'), '開始最佳化');
  await s.waitFor(`[...document.querySelectorAll('.planning-jobs > li')].some((l) => !${JSON.stringify(before)}.includes(l.dataset.job))`, '工作出現', 300000);
  const id = await s.evaluate(`[...document.querySelectorAll('.planning-jobs > li')].find((l) => !${JSON.stringify(before)}.includes(l.dataset.job)).dataset.job`);
  await sleep(1500);
  return `document.querySelector('.planning-jobs > li[data-job="${id}"]')`;
}

/** 錄得到的：新增一條條件（選結構 → 新增 → 編輯：指標、參數、值、單位、硬限制或目標 → 完成）。
 * `param`：[參數欄位的標籤開頭, 值]（例：['劑量 Gy', '45']）。 */
async function addGoal(s, structure, { metric, value, role = 'objective', param = null, unit = null }) {
  const EDITOR = `document.querySelector('.planning-goal-editor')`;
  await chooseOption(s, field('planning-add-structure'), structure);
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

// ── 分鏡 ────────────────────────────────────────────────────────────────────
export const SCENES = [
  {
    id: 'v-recalc',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await openCase(s, ctx, PROTEAS);
      await setLayout(s, '劑量評估（軸向 ＋ 冠狀 ＋ DVH）');
      await onlyStructures(s, /^(PTV|BrainStem|Chiasm|OpticNerve)/);
      await toggle(s, PLANS_BUTTON(s), true);
      await choosePlan(s, 'AP1MTFINAL');
      await s.evaluate(`${DOSECALC}?.querySelector('[data-action=dosecalc-submit]')?.scrollIntoView({ block: 'center' }); true`);
      await sleep(1200);
      await s.moveTo(1200, 560, 300);
    },
    async run(s, rec) {
      rec.cue('情境一：臨床計畫驗證 —— PROTEAS P21 腦轉移，Eclipse 的 VMAT 計畫（12 條弧、6015 MU）');
      await sleep(3500);
      rec.cue('在計畫 CT 上用 GPU Monte Carlo 重算：10 億個歷史、計分網格 2 mm（SRS 的小靶區，TG-101 建議 ≤ 2 mm）');
      await chooseOption(s, field('dosecalc-histories'), '標準（10 億個歷史）');
      await chooseOption(s, field('dosecalc-grid'), 'ct');
      await chooseOption(s, field('dosecalc-calc-spacing'), '2');
      const job = await submitDosecalc(s);
      rec.cue('計算中（約一分鐘）');
      await waitJob(s, rec, `${job}?.querySelector('[data-action=dosecalc-load]')`, '重算', { speed: 8 });
      await s.evaluate(`${job}?.scrollIntoView({ block: 'center' }); true`);
      rec.cue('結果寫明射束模型（示範模型）、CT 曲線與統計不確定度');
      await point(s, `${job}.querySelector('.dosecalc-notes') ?? ${job}`, 4000);
      rec.cue('載入成暫存劑量（只有自己看得到）');
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-load]')`, '載入結果');
      await s.waitFor(`!!${job}?.querySelector('[data-action=dosecalc-tps-gamma]')`, '載入完成', 120000);
      await sleep(2000);
      rec.cue('γ 比對 TPS：3%/2 mm、全域、10% 門檻（判定標準 TG-218：≥ 95% 通過）');
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-tps-gamma]')`, 'γ 比對 TPS');
      await waitJob(s, rec, `${job}?.querySelector('.dosecalc-gamma')`, 'γ', { speed: 10, timeout: 1800000 });
      await point(s, `${job}.querySelector('.dosecalc-gamma')`, 4500);
      rec.cue('DVH 對照：TPS 與重算疊在一起（PTV 平均劑量重算高約 3.5%，示範模型的已知偏差）');
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-tps-dvh]')`, 'DVH 對照');
      await sleep(6000);
    },
  },
  {
    id: 'v-plan-srs',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await openCase(s, ctx, PROTEAS);
      await setLayout(s, '劑量評估（軸向 ＋ 冠狀 ＋ DVH）');
      await onlyStructures(s, /^(PTV|BrainStem|Chiasm|OpticNerve)/);
      await toggle(s, PLANS_BUTTON(s), false);
      await toggle(s, act('planning-toggle'), true);
      await s.waitFor(`!!${PLANNING}`, '逆向計畫面板');
      await sleep(1500);
    },
    async run(s, rec) {
      rec.cue('情境二：由 RS 的輪廓做計畫 —— 同一個病例，從零開始最佳化，只沿用臨床計畫的弧與等中心');
      await sleep(3000);
      rec.cue('處方自己設定：兩個 PTV 各 20 Gy、單次');
      for (const name of ['PTV 20 Gy 80%', 'PTV2  20 Gy  80%']) {
        await chooseOption(s, field('planning-rx-structure'), await optionText(s, field('planning-rx-structure'), name));
        await typeInto(s, field('planning-rx-new-dose'), '20', '處方劑量');
        await s.clickOn(act('planning-rx-add'), '加為靶區');
      }
      await typeInto(s, field('planning-fractions'), '1', '分次數');
      rec.cue('套用「腦部 SRS」模板：TG-101 的器官限制、靶區覆蓋與熱點條件');
      await chooseOption(s, field('planning-template'), 'builtin:brain-srs');
      await s.clickOn(act('planning-apply-template'), '套用模板');
      await s.waitFor(`document.querySelectorAll('.planning-goal-list > li').length >= 5`, '條件清單', 30000);
      await sleep(1200);
      await point(s, `document.querySelector('.planning-rx')`, 3000);
      rec.cue('每條條件立刻用 TPS 的劑量評估（綠：達成、紅：沒達成）');
      await s.evaluate(`document.querySelector('.planning-goals')?.scrollIntoView({ behavior: 'smooth', block: 'start' }); true`);
      await sleep(4500);
      rec.cue('VMAT：12 條弧、葉片序列選「照梯度長開口」、計算網格 2.5 mm');
      await s.evaluate(`document.querySelector('.planning-optimize')?.scrollIntoView({ behavior: 'smooth', block: 'start' }); true`);
      await sleep(1200);
      await chooseOption(s, field('planning-technique'), 'vmat');
      await chooseOption(s, field('planning-vmat-sequencing'), 'aperture');
      await chooseOption(s, field('planning-spacing'), '2.5');
      await sleep(1000);
      rec.cue('開始最佳化：理想通量 → 三個取捨候選 → 弧的葉片序列 → 開口最佳化 → Monte Carlo');
      const job = await submitPlanning(s);
      rec.cue(null);
      await waitJob(s, rec, `${job}?.dataset.status === 'done'`, '最佳化', { speed: 120, failed: `${job}?.dataset.status === 'failed' && ${job}` });
      rec.cue('三個候選：平衡、偏重保護器官、偏重靶區；每個都標明硬限制是否全部達成');
      await s.evaluate(`${job}?.querySelector('.planning-candidate')?.scrollIntoView({ behavior: 'smooth', block: 'start' }); true`);
      await sleep(4500);
      rec.cue('並排比較：每條條件、MU、照射時間，最好的格子標出來');
      await s.evaluate(`document.querySelector('.planning-compare')?.scrollIntoView({ behavior: 'smooth', block: 'center' }); true`);
      await sleep(5000);
      rec.cue('載入候選的劑量，跟 TPS 的劑量一起看 DVH');
      await s.clickOn(`${job}.querySelector('.planning-candidate[data-candidate="c1"] [data-action="planning-load"]')`, '載入劑量');
      await sleep(5000);
      rec.cue('選定的計畫存入資料庫：RTPLAN（實驗用、未核可）連同它的劑量，之後可以獨立重算');
      await s.clickOn(`${job}.querySelector('.planning-candidate[data-candidate="c1"] [data-action="planning-save-library"]')`, '存入資料庫');
      await s.waitFor(`document.body.innerText.includes('RTG-')`, '存好的提示', 120000);
      await sleep(4000);
    },
  },
  {
    id: 'v-verify-new',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await freshLibrary(s, ctx);
      await openCase(s, ctx, { ...PROTEAS, rts: ['RTG-'] });
      await setLayout(s, '劑量評估（軸向 ＋ 冠狀 ＋ DVH）');
      await onlyStructures(s, /^(PTV|BrainStem|Chiasm|OpticNerve)/);
      await toggle(s, act('planning-toggle'), false);
      await toggle(s, PLANS_BUTTON(s), true);
      await choosePlan(s, 'RTG-');
      await s.evaluate(`${DOSECALC}?.querySelector('[data-action=dosecalc-submit]')?.scrollIntoView({ block: 'center' }); true`);
      await sleep(1500);
    },
    async run(s, rec) {
      rec.cue('情境三：做出來的計畫再驗證 —— 重新開啟病例，帶剛存的計畫（RTG-…）與它的劑量');
      await sleep(3500);
      rec.cue('用劑量計算模組獨立重算：同一個射束模型、10 億個歷史、計分網格 2 mm');
      await chooseOption(s, field('dosecalc-histories'), '標準（10 億個歷史）');
      await chooseOption(s, field('dosecalc-grid'), 'ct');
      await chooseOption(s, field('dosecalc-calc-spacing'), '2');
      const job = await submitDosecalc(s);
      await waitJob(s, rec, `${job}?.querySelector('[data-action=dosecalc-load]')`, '重算', { speed: 8 });
      rec.cue('載入後跟最佳化當時的劑量比 γ（3%/2 mm）');
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-load]')`, '載入結果');
      await s.waitFor(`!!${job}?.querySelector('[data-action=dosecalc-tps-gamma]')`, '載入完成', 120000);
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-tps-gamma]')`, 'γ 比對');
      await waitJob(s, rec, `${job}?.querySelector('.dosecalc-gamma')`, 'γ', { speed: 10, timeout: 1800000 });
      await point(s, `${job}.querySelector('.dosecalc-gamma')`, 4500);
      rec.cue('DVH 對照：計畫劑量與獨立重算');
      await s.clickOn(`${job}.querySelector('[data-action=dosecalc-tps-dvh]')`, 'DVH 對照');
      await sleep(6000);
    },
  },
  {
    id: 'v-plan-panc',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await openCase(s, ctx, PANCREAS);
      await setLayout(s, '劑量評估（軸向 ＋ 冠狀 ＋ DVH）');
      await toggle(s, PLANS_BUTTON(s), false);
      await toggle(s, act('planning-toggle'), true);
      await s.waitFor(`!!${PLANNING}`, '逆向計畫面板');
      await sleep(1500);
    },
    async run(s, rec) {
      rec.cue('情境四：胰臟（Pancreatic-CT-CBCT-SEG #014）—— 靶區叫「ROI」，不是 PTV 開頭');
      await sleep(3000);
      rec.cue('自己把 ROI 加為靶區：處方 50 Gy、25 次');
      await chooseOption(s, field('planning-rx-structure'), await optionText(s, field('planning-rx-structure'), 'ROI'));
      await typeInto(s, field('planning-rx-new-dose'), '50', '處方劑量');
      await s.clickOn(act('planning-rx-add'), '加為靶區');
      await typeInto(s, field('planning-fractions'), '25', '分次數');
      await sleep(800);
      rec.cue('套用「腹部」模板：靶區的覆蓋與熱點條件照處方帶出來');
      await chooseOption(s, field('planning-template'), 'builtin:abdomen');
      await s.clickOn(act('planning-apply-template'), '套用模板');
      await s.waitFor(`document.querySelectorAll('.planning-goal-list > li').length >= 3`, '條件清單', 30000);
      await sleep(2000);
      rec.cue('器官名稱對不到模板（Stomach_duo_planCT、Bowel_sm_planCT）：手動加條件（QUANTEC）');
      await addGoal(s, 'Stomach_duo_planCT', { metric: 'max', value: '55', role: 'constraint', param: ['體積 cc', '0.03'] });
      await addGoal(s, 'Bowel_sm_planCT', { metric: 'volume_at_dose', value: '195', param: ['劑量 Gy', '45'], unit: 'cc' });
      await sleep(1500);
      rec.cue('IMRT step-and-shoot、7 個等角度射束：一次做三個取捨候選');
      await s.evaluate(`document.querySelector('.planning-optimize')?.scrollIntoView({ behavior: 'smooth', block: 'start' }); true`);
      await chooseOption(s, field('planning-technique'), 'imrt');
      await chooseOption(s, field('planning-spacing'), '3');
      const job = await submitPlanning(s);
      rec.cue(null);
      await waitJob(s, rec, `${job}?.dataset.status === 'done'`, '最佳化', { speed: 30, failed: `${job}?.dataset.status === 'failed' && ${job}` });
      rec.cue('比較三個候選；拖動滑桿在它們之間導航（理想通量，即時）');
      await s.evaluate(`document.querySelector('.planning-compare')?.scrollIntoView({ behavior: 'smooth', block: 'center' }); true`);
      await sleep(4000);
      const slider = `document.querySelectorAll('[data-field="planning-nav-weight"]')[1]`;
      if (await s.evaluate(`!!(${slider})`)) {
        const b = await s.box(slider);
        await s.drag(Array.from({ length: 25 }, (_, i) => [b.left + 4 + (i / 24) * (b.w * 0.7), b.y]), { stepMs: 40 });
        await sleep(4000);
      }
      rec.cue('載入選定的候選、看 DVH');
      await s.clickOn(`${job}.querySelector('.planning-candidate[data-candidate="c1"] [data-action="planning-load"]')`, '載入劑量');
      await sleep(6000);
    },
  },
  {
    id: 'v-no-ct',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await openCase(s, ctx, { ...VS, images: ['t1_fl3d_tra_gk_v1'], rts: ['Plan1'] });
      await setLayout(s, '1×1 軸向');
      await sleep(800);
    },
    async run(s, rec) {
      rec.cue('情境五：錯誤處理 —— 只有 MR 的病例（VS-SEG-131，Gamma Knife 計畫）');
      await sleep(3000);
      rec.cue('Gamma Knife 計畫只顯示內容：沒有重算的按鈕，面板說明原因');
      await toggle(s, PLANS_BUTTON(s), true);
      await s.evaluate(`[...document.querySelectorAll('.right-sidebar p, .right-sidebar .muted')].pop()?.scrollIntoView({ behavior: 'smooth', block: 'center' }); true`);
      await sleep(4500);
      rec.cue('逆向計畫：把 TV 加為靶區（13 Gy × 1）、開始最佳化');
      await toggle(s, PLANS_BUTTON(s), false);
      await toggle(s, act('planning-toggle'), true);
      await s.waitFor(`!!${PLANNING}`, '逆向計畫面板');
      await chooseOption(s, field('planning-rx-structure'), await optionText(s, field('planning-rx-structure'), 'TV'));
      await typeInto(s, field('planning-rx-new-dose'), '13', '處方劑量');
      await s.clickOn(act('planning-rx-add'), '加為靶區');
      await typeInto(s, field('planning-fractions'), '1', '分次數');
      await chooseOption(s, field('planning-template'), 'builtin:brain-srs');
      await s.clickOn(act('planning-apply-template'), '套用模板');
      await s.waitFor(`document.querySelectorAll('.planning-goal-list > li').length >= 2`, '條件清單', 30000);
      await sleep(1000);
      await s.clickOn(act('planning-submit'), '開始最佳化');
      rec.cue('劑量要在 CT 上算：送出被擋下來，訊息說明原因（沒有 CT）');
      await s.waitFor(`document.body.innerText.includes('沒有 CT')`, '錯誤訊息', 30000);
      await sleep(5000);
    },
  },
];

/** 預設錄的幕（依序）。 */
export const DEFAULT_SCENES = SCENES.map((x) => x.id);

/** 其他情境檔共用（物理師流程的 scenes-physicist.mjs）。 */
export const vhelpers = { act, field, optionText, freshLibrary, setLayout, toggle, point, setSelect, waitJob, choosePlan, submitDosecalc, submitPlanning, SEARCH, PLANNING, DOSECALC, PROTEAS };
