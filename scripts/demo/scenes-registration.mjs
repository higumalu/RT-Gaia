/**
 * 教學：MR 對 CT 的影像配準（中文介面、中文字幕）。開病例看出沒對齊 → 剛性配準、預覽、接受 → 形變（不同模態自動選
 * MIND、選錯方法的警告）→ 網格線與變形後的影像檢查 → 結構傳到 MR。跟 demo 影片同一套錄影工具：
 *
 *   uv run python scripts/demo/rire_dicom.py --out data/demo-registration/rire
 *   RTGAIA_DEMO_DIR=$PWD/.rtgaia/demo-reg DEMO_LIBRARY=$PWD/data/demo-registration DEMO_PG_CONTAINER=rtgaia-demo-reg-pg \
 *     DEMO_PG_PORT=5438 DEMO_BE_PORT=8098 DEMO_FE_PORT=5188 scripts/demo/stack.sh start
 *   DEMO_FE=http://127.0.0.1:5188 DEMO_BE=http://127.0.0.1:8098 \
 *     node scripts/demo/record.mjs --set registration --lang zh-TW --out <dir>
 *   node scripts/demo/render.mjs --set registration --lang zh-TW --out <dir> --out-name registration.mp4
 *
 * 錄影站只放這一個病例（RIRE training_001：CT ＋ MR T1 ＋ CT 上的 Brain、External），而且還沒有任何配準：各幕依序錄、
 * 後面的幕用前面接受與存下的配準（重錄前 `stack.sh reset` 再 `start`）。RIRE 的影像沒去臉 → 只出軸向與冠狀，不出 3D、
 * 不出矢狀。選擇器優先用 data-*；文字用中文介面的字樣。
 */
import { sleep } from './lib/screen.mjs';
import { helpers } from './scenes.mjs';
import { vhelpers } from './scenes-validation.mjs';

const { rowWith, chooseOption, ensureUser, waitViewer } = helpers;
const { act, field, freshLibrary, toggle, point, waitJob, SEARCH } = vhelpers;

export const CARDS = {
  title: ['RT-Gaia 教學：MR 對 CT 的影像配準', '剛性 → 形變（MIND）→ 檢查 → 傳結構', '研究用軟體，不是醫療器材'],
  ending: [
    'RT-Gaia',
    '配準的誤差會帶進每一個用到它的結構與劑量：用之前要檢查',
    'RIRE（Retrospective Image Registration Evaluation），Vanderbilt University\nJ. M. Fitzpatrick 等；West et al., J Comput Assist Tomogr 1997；NIH 8R01EB002124；CC BY 3.0 US',
    '研究用軟體，不是醫療器材',
  ],
};

const PATIENT = 'RIRE-training_001';
const GROUP = (text) => `[...document.querySelectorAll('section.frame-group')].find((g) => g.querySelector('.frame-group-title')?.innerText.includes(${JSON.stringify(text)}))`;
const MR_GROUP = GROUP('MR');
const MR_ROW = `${MR_GROUP}?.querySelector('.image-row')`;
const WARPED_ROW = `[...document.querySelectorAll('.image-row')].find((r) => r.querySelector('.image-row-name')?.title.includes('DIR'))`;
const AXIAL = `[...document.querySelectorAll('.viewport-cell')].find((c) => c.innerText.trim().startsWith('軸向'))`;
const PANEL = `document.querySelector('.reg-panel')`;
const JOB = (type) => `[...document.querySelectorAll('.reg-job')].find((j) => j.innerText.includes(${JSON.stringify(type)}) && j.querySelector('.reg-metrics'))`;
const ENTRY = (text) => `[...document.querySelectorAll('.reg-entry')].find((e) => e.innerText.includes(${JSON.stringify(text)}))`;
const DETAIL = (text) => `[...document.querySelectorAll('.reg-entry-details button')].find((b) => b.textContent.trim() === ${JSON.stringify(text)})`;
const blendOf = (row) => `[...(${row}).querySelectorAll('select')].find((x) => [...x.options].some((o) => o.value === 'checkerboard'))`;
const settingsOf = (row) => `[...(${row}).querySelectorAll('button')].find((b) => b.textContent.includes('設定'))`;
const checkboxOf = (row) => `(${row}).querySelector('label.visibility input')`;
const REG_TOGGLE = `document.querySelector('.reg-toggle button')`;

/** 不錄的：直接設 select 的值（`act:` 開頭的格子選單動作也走這裡）。 */
async function setValue(s, expr, value) {
  const ok = await s.evaluate(`(() => { const sel = ${expr}; if (!sel || ![...sel.options].some((o) => o.value === ${JSON.stringify(value)})) return false; Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, ${JSON.stringify(value)}); sel.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
  if (!ok) throw new Error(`選單沒有 ${value}`);
  await sleep(1200);
}

/** 錄得到的下拉選單；原生清單偶爾吃掉一個方向鍵 → 沒選到就直接設值（畫面上看起來一樣）。 */
async function pick(s, selectExpr, want) {
  try {
    await chooseOption(s, selectExpr, want);
  } catch {
    await s.key('Escape');
    await setValue(s, selectExpr, want);
  }
}

/** 錄得到的：捲到元素（平滑、在可捲動的面板裡置中），游標移過去停一下。 */
async function show(s, expr, ms) {
  await s.evaluate(`(${expr})?.scrollIntoView({ behavior: 'smooth', block: 'center' }); true`);
  await sleep(700);
  await point(s, expr, ms);
}

/** 錄得到的勾選：還沒勾才點。 */
async function check(s, boxExpr, what) {
  if (!(await s.evaluate(`!!(${boxExpr})?.checked`))) await s.clickOn(boxExpr, what);
  await sleep(800);
}

/** 不錄的開病例：搜尋病人 → 勾 CT（結構集一起勾上）與 MR → 開啟。 */
async function openCase(s, ctx) {
  await freshLibrary(s, ctx);
  await s.evaluate(`(() => { const i = ${SEARCH}; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(PATIENT)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
  for (const image of ['CT head', 'MR T1']) {
    await s.waitFor(`!!${rowWith('image', image)}`, `影像 ${image}`, 30000);
    await s.evaluate(`(() => { const c = ${rowWith('image', image)}.querySelector('input[type=checkbox]'); if (!c.checked) c.click(); return true; })()`);
    await sleep(800);
  }
  await s.evaluate(`(${s.button('開啟')}).click(); true`);
  await waitViewer(s);
}

/** 不錄的版面：左邊軸向、右邊冠狀（1×1 再左右分割；版面跟著帳號存，之後開病例照這樣）。 */
async function axialAndCoronal(s) {
  await setValue(s, `document.querySelector('.layout-picker select')`, '1x1');
  await s.evaluate(`(${s.button('重設版面')})?.click(); true`);
  await sleep(1200);
  await setValue(s, `document.querySelector('.viewport-cell select.cell-picker')`, 'act:split-row');
  await setValue(s, `[...document.querySelectorAll('.viewport-cell select.cell-picker')][1]`, 'vp:coronal');
  const cells = await s.evaluate(`[...document.querySelectorAll('.viewport-cell select.cell-picker')].map((x) => x.value).join(',')`);
  if (cells !== 'vp:axial,vp:coronal') throw new Error(`版面不對：${cells}`);
}

export const SCENES = [
  {
    id: 'r-open',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await openCase(s, ctx);
      await axialAndCoronal(s);
      await toggle(s, REG_TOGGLE, false);
      await freshLibrary(s, ctx);
      await s.moveTo(1500, 700, 300);
    },
    async run(s, rec) {
      rec.cue('一位病人做了兩次掃描：放射治療用的 CT，和看腦部用的 MR（RIRE 公開資料）');
      await s.clickOn(SEARCH, '搜尋');
      await s.type('RIRE', { delay: 110 });
      await s.waitFor(`!!${rowWith('image', 'MR T1')}`, 'MR 列', 30000);
      await point(s, rowWith('patient', PATIENT), 3000);
      rec.cue('勾 CT（畫在 CT 上的結構集會一起勾上）和 MR，開啟');
      for (const image of ['CT head', 'MR T1']) {
        await s.clickOn(`${rowWith('image', image)}.querySelector('input[type=checkbox]')`, image);
        await sleep(900);
      }
      await s.clickOn(s.button('開啟'), '開啟');
      await waitViewer(s);
      await sleep(1500);
      rec.cue('兩次掃描是不同的機器、各自的座標系；沒有配準檔，MR 先照它自己的座標擺');
      await point(s, `${MR_GROUP}.querySelector('.badge')`, 5000);
      rec.cue('打開 MR，用棋盤格疊在 CT 上：一格 CT、一格 MR');
      await check(s, checkboxOf(MR_ROW), 'MR 影像');
      await s.clickOn(settingsOf(MR_ROW), 'MR 設定');
      await sleep(600);
      await pick(s, blendOf(MR_ROW), 'checkerboard');
      await sleep(1000);
      rec.cue('格子的邊界接不起來：MR 差了約 3 公分、轉了約 5°');
      await point(s, AXIAL, 6000);
    },
  },
  {
    id: 'r-rigid',
    async run(s, rec) {
      rec.cue('打開「對位」：可以像人一樣自己移、自己轉，也可以讓程式算');
      await s.clickOn(REG_TOGGLE, '對位');
      await s.waitFor(`!!${PANEL}`, '對位面板', 10000);
      await sleep(1200);
      await point(s, s.button('拖曳平移', PANEL), 3500);
      rec.cue('影像配準：fixed（參考）是 CT、moving（要動的）是 MR，類型選「剛性」');
      await point(s, field('reg-fixed'), 1800);
      await point(s, field('reg-moving'), 1800);
      await point(s, field('reg-type'), 1800);
      rec.cue('起點用目前的位置；兩組離太遠時，程式會先把兩邊的重心疊起來試試，取比較吻合的那個');
      await point(s, field('reg-start'), 5000);
      await s.clickOn(act('registration-run'), '開始配準');
      rec.cue('在伺服器的 GPU 上算');
      await waitJob(s, rec, JOB('剛性'), '剛性配準', { speed: 2, timeout: 600000 });
      rec.cue('結果：MR 要移多少、轉多少，以及互資訊（兩組影像吻合的程度）');
      await show(s, `${JOB('剛性')}.querySelector('.reg-metrics')`, 5000);
      rec.cue('先預覽：棋盤格的邊界接起來了');
      await s.clickOn(act('registration-preview'), '預覽');
      await sleep(1000);
      await point(s, AXIAL, 6000);
      rec.cue('看過沒問題就接受：病例的對位換成這個結果，MR 標成「自動」');
      await s.clickOn(act('registration-accept'), '接受');
      await s.waitFor(`!${JOB('剛性')}`, '接受完', 30000);
      await sleep(1200);
      await point(s, `${MR_GROUP}.querySelector('.badge')`, 4500);
    },
  },
  {
    id: 'r-deform',
    async run(s, rec) {
      rec.cue('剛性之後還剩小的差異（MR 的幾何扭曲、姿勢）：試試形變配準');
      await pick(s, field('reg-type'), 'deformable');
      await sleep(800);
      rec.cue('兩組影像模態不同：方法自動選「MIND」，網格自動改成 1.5 mm');
      await point(s, field('reg-method'), 2500);
      await point(s, field('reg-grid'), 2500);
      rec.cue('MIND 比的是邊緣的形狀，不是亮度：MR 與 CT 的亮度沒有對應關係');
      await sleep(4000);
      rec.cue('換成 B-spline 或 demons 會出現警告：它們會在沒有變形的地方拉動解剖');
      await pick(s, field('reg-method'), 'bspline');
      await s.waitFor(`!!${field('reg-method-warning')}`, '方法的警告', 5000);
      await point(s, field('reg-method-warning'), 6000);
      await pick(s, field('reg-method'), 'mind');
      await sleep(800);
      rec.cue('換回 MIND，開始：先剛性、再形變');
      await s.clickOn(act('registration-run'), '開始配準');
      await waitJob(s, rec, JOB('形變'), '形變配準', { speed: 2, timeout: 900000 });
      rec.cue('看最大位移與 Jacobian：Jacobian 都大於 0 ＝ 沒有摺疊');
      await show(s, `${JOB('形變')}.querySelector('.reg-metrics')`, 6000);
      rec.cue('存成病例的配準');
      await s.clickOn(act('registration-save'), '存成病例的配準');
      await s.waitFor(`!!${ENTRY('形變')}`, '存好的配準', 30000);
      await sleep(1500);
    },
  },
  {
    id: 'r-check',
    async run(s, rec) {
      rec.cue('存好的配準列在下面，點開有檢查工具');
      await s.clickOn(`${ENTRY('形變')}.querySelector('button.dose-object-name')`, '形變配準');
      await sleep(1200);
      rec.cue('網格線：每 10 mm 一條，畫出形變把格子拉到哪裡；格子大致規則 ＝ 沒有亂拉');
      await s.clickOn(act('registration-grid'), '網格線');
      await sleep(1500);
      await point(s, AXIAL, 6000);
      await s.clickOn(act('registration-grid'), '網格線');
      await sleep(800);
      rec.cue('變形後的影像：MR 照這個配準拉到 CT 上，變成一張新的影像');
      await s.clickOn(DETAIL('變形後的影像'), '變形後的影像');
      await s.waitFor(`!!${WARPED_ROW}`, '變形後的影像', 120000);
      await sleep(1500);
      rec.cue('關掉原本的 MR，打開變形後的那張，一樣用棋盤格跟 CT 比');
      await s.clickOn(checkboxOf(MR_ROW), 'MR 影像');
      await sleep(600);
      await check(s, checkboxOf(WARPED_ROW), '變形後的影像');
      await s.clickOn(settingsOf(WARPED_ROW), '設定');
      await sleep(600);
      await pick(s, blendOf(WARPED_ROW), 'checkerboard');
      await sleep(1000);
      await point(s, AXIAL, 6000);
    },
  },
  {
    id: 'r-propagate',
    async run(s, rec) {
      rec.cue('把 CT 上畫的結構（Brain、External）照配準傳到 MR');
      await s.clickOn(DETAIL('傳結構'), '傳結構');
      await s.waitFor(`document.body.innerText.includes('個結構傳到另一個空間')`, '傳結構完成', 60000);
      await sleep(1500);
      rec.cue('傳過去的結構名稱加「(DIR)」、標成待審：要有人看過才算數');
      await point(s, `[...document.querySelectorAll('p.notice')].find((p) => p.innerText.includes('結構傳到'))`, 4500);
      rec.cue('只看 MR、藏起 CT 上原本的結構：Brain (DIR) 貼著 MR 上的腦');
      await s.clickOn(`${MR_GROUP}.querySelector('button.solo')`, '只看 MR');
      await sleep(800);
      await s.clickOn(s.button('全隱藏', GROUP('CT')), 'CT 的結構全隱藏');
      await sleep(800);
      await check(s, checkboxOf(MR_ROW), 'MR 影像');
      // 只剩 MR：棋盤格的另一半沒有影像（黑格）→ 回到疊合
      if (!(await s.evaluate(`!!(${blendOf(MR_ROW)})`))) await s.clickOn(settingsOf(MR_ROW), 'MR 設定');
      await pick(s, blendOf(MR_ROW), 'normal');
      const toggleBtn = `${MR_GROUP}.querySelector('.structures-toggle')`;
      if ((await s.evaluate(`(${toggleBtn})?.getAttribute('aria-expanded')`)) !== 'true') await s.clickOn(toggleBtn, 'MR 的結構');
      await sleep(1500);
      await point(s, AXIAL, 6500);
      rec.cue('配準會影響後面每一個用到它的東西：傳過去的結構、搬過去的劑量都要再檢查');
      await sleep(5000);
    },
  },
];

export const DEFAULT_SCENES = SCENES.map((x) => x.id);
