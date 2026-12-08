/**
 * 教學：nnInteractive plugin（互動式 3D 分割）畫 ROI（中文介面、中文字幕）。打開 plugin → 點一下分出肝臟 → 框出左腎 →
 * 套索圈出脾臟 → 塗抹腰椎 → 排除棘突與復原 → 結束、放掉 GPU。跟 demo 影片同一套錄影工具：
 *
 *   mkdir -p data/demo-nninteractive && cp -al data/demo/pancreatic data/demo-nninteractive/   # 只放這一個病例
 *   RTGAIA_DEMO_DIR=$PWD/.rtgaia/demo-nni DEMO_LIBRARY=$PWD/data/demo-nninteractive DEMO_PG_CONTAINER=rtgaia-demo-nni-pg \
 *     DEMO_PG_PORT=5439 DEMO_BE_PORT=8099 DEMO_FE_PORT=5189 scripts/demo/stack.sh start
 *   （plugin：examples/plugin-nninteractive 起在 :8725、以 admin 登錄到 :8099；見該目錄 README）
 *   DEMO_FE=http://127.0.0.1:5189 DEMO_BE=http://127.0.0.1:8099 \
 *     node scripts/demo/record.mjs --set nninteractive --lang zh-TW --out <dir>
 *   node scripts/demo/render.mjs --set nninteractive --lang zh-TW --out <dir> --out-name nninteractive.mp4
 *
 * 病例：Pancreatic-CT-CBCT-SEG 的 Pancreas-CT-CB_014（CC BY 4.0）的計畫 CT。第一幕的 setup 刪掉上一次錄影留下的同名結構
 * （各幕依序錄）。版面：左軸向、右冠狀，各放大一級。點的位置換了版面要重量：
 *   NNI_PROBE='[[x, y], …]' NNI_PROBE_SHOT=<png> node scripts/demo/record.mjs --set nninteractive --scenes n-open --dry 1 …
 * 會在面板打開後印出軸向那一格的位置與每一點的座標、體素與 HU。
 */
import { sleep } from './lib/screen.mjs';
import { helpers } from './scenes.mjs';
import { vhelpers } from './scenes-validation.mjs';

const { rowWith, ensureUser, shiftClick } = helpers;
const { freshLibrary, point, SEARCH } = vhelpers;

export const CARDS = {
  title: ['RT-Gaia 教學：用 nnInteractive 畫 ROI', '點、框、套索、塗抹 → 3D 輪廓', '研究用軟體，不是醫療器材'],
  ending: [
    'RT-Gaia',
    'AI 畫出來的輪廓跟手畫的一樣要逐片檢查',
    'nnInteractive：Isensee et al., MIC-DKFZ（程式 Apache-2.0；權重 CC BY-NC-SA 4.0，非商業）\nPancreatic-CT-CBCT-SEG（TCIA，CC BY 4.0，doi:10.7937/TCIA.ESHQ-4D90）',
    '研究用軟體，不是醫療器材',
  ],
};

const PATIENT = 'Pancreas-CT-CB_014';
const IMAGE = 'CTDI';
const PANEL = `document.querySelector('.nni-panel')`;
const STATUS = `document.querySelector('.nni-status')`;
const AXIAL = `[...document.querySelectorAll('.viewport-cell')].find((c) => c.innerText.trim().startsWith('軸向'))`;
const CORONAL = `[...document.querySelectorAll('.viewport-cell')].find((c) => c.innerText.trim().startsWith('冠狀'))`;
const PLUGINS = `document.querySelector('.plugins-menu .task-toggle')`;
const PLUGIN_ITEM = `[...document.querySelectorAll('.plugins-dropdown [role=menuitemcheckbox]')].find((b) => b.textContent.includes('nnInteractive'))`;
const panelButton = (text) => `[...document.querySelectorAll('.nni-panel button')].find((b) => b.textContent.trim() === ${JSON.stringify(text)})`;
const NAME_INPUT = `document.querySelector('.nni-panel input')`;
/** 結構清單裡名稱是 `name` 的那一列（最內層的 li）。 */
const ROW = (name) => `[...document.querySelectorAll('li')].filter((l) => l.innerText.includes(${JSON.stringify(name)})).sort((a, b) => a.innerText.length - b.innerText.length)[0]`;
const NAMES = ['Liver', 'Kidney_L', 'Spleen', 'Vertebra'];
const ZOOM_STEPS = Number(process.env.NNI_ZOOM ?? 1);

/** 不錄的：直接設 select 的值（`act:` 開頭的格子選單動作也走這裡）。 */
async function setValue(s, expr, value) {
  const ok = await s.evaluate(`(() => { const sel = ${expr}; if (!sel || ![...sel.options].some((o) => o.value === ${JSON.stringify(value)})) return false; Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(sel, ${JSON.stringify(value)}); sel.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
  if (!ok) throw new Error(`選單沒有 ${value}`);
  await sleep(1200);
}

/** 不錄的開病例：搜尋病人 → 勾計畫 CT → 開啟。 */
async function openCase(s, ctx) {
  await freshLibrary(s, ctx);
  await s.evaluate(`(() => { const i = ${SEARCH}; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(PATIENT)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
  await s.waitFor(`!!${rowWith('image', IMAGE)}`, `影像 ${IMAGE}`, 30000);
  await s.evaluate(`(() => { const c = ${rowWith('image', IMAGE)}.querySelector('input[type=checkbox]'); if (!c.checked) c.click(); return true; })()`);
  await s.waitFor(`document.querySelector('.selection-summary')?.textContent.includes('主要影像')`, '選取有主要影像', 20000);
  await s.evaluate(`(${s.button('開啟')}).click(); true`);
  await s.waitFor(`location.hash.includes('viewer') && document.querySelectorAll('.viewport-cell canvas').length >= 1`, '檢視器', 300000);
  await s.waitFor(`!document.querySelector('.mask-loading')`, '結構載入完', 300000);
  await sleep(1500);
}

/** 不錄的版面：左邊軸向、右邊冠狀。 */
async function axialAndCoronal(s) {
  await setValue(s, `document.querySelector('.layout-picker select')`, '1x1');
  await s.evaluate(`(${s.button('重設版面')})?.click(); true`);
  await sleep(1200);
  await setValue(s, `document.querySelector('.viewport-cell select.cell-picker')`, 'act:split-row');
  await setValue(s, `[...document.querySelectorAll('.viewport-cell select.cell-picker')][1]`, 'vp:coronal');
  // 腹部只占畫面中間一小塊：兩格都放大
  for (const cellExpr of [AXIAL, CORONAL]) {
    for (let i = 0; i < ZOOM_STEPS; i += 1) {
      await s.evaluate(`[...(${cellExpr}).querySelectorAll('.viewport-controls button')][1]?.click(); true`);
      await sleep(300);
    }
  }
  await sleep(800);
}

/** 不錄的：刪掉上一次錄影留下的結構（同名）。 */
async function cleanup(ctx) {
  const token = await ctx.login('physicist');
  const headers = { cookie: `rtgaia_session=${token}` };
  const cur = await (await fetch(`${ctx.BE}/api/v1/sessions/current`, { headers })).json();
  if (!cur.studyId) return;
  const list = await (await fetch(`${ctx.BE}/api/v1/studies/${encodeURIComponent(cur.studyId)}/structures`, { headers })).json();
  for (const st of list.filter((x) => NAMES.includes(x.name))) {
    await fetch(`${ctx.BE}/api/v1/structures/${encodeURIComponent(st.structure_id)}`, { method: 'DELETE', headers });
  }
}

/**
 * 軸向那一格裡的位置：以 1920 × 1080、面板打開、放大一級（164%）時量的螢幕座標為準（`NNI_PROBE` 量的），
 * 換成這一格的比例再換回來 —— 版面一樣時就是原值。第 38 片：肝、兩顆腎、脾、主動脈、腰椎都在。
 */
const AXIAL_BOX = { left: 401.25, top: 150, w: 565, h: 899.25 };
async function at(s, x, y) {
  const b = await s.box(`(${AXIAL}).querySelector('canvas')`);
  return [b.left + ((x - AXIAL_BOX.left) / AXIAL_BOX.w) * b.w, b.top + ((y - AXIAL_BOX.top) / AXIAL_BOX.h) * b.h];
}

/** 等這一個提示做完（狀態回到「就緒」）。 */
async function settled(s, what, ms = 240000) {
  await sleep(400);
  await s.waitFor(`/就緒/.test((${STATUS})?.textContent ?? '') && !/計算中|載入/.test((${STATUS})?.textContent ?? '')`, what, ms);
  await sleep(600);
}

/** 錄得到的：按住 Shift 把滑鼠移到軸向的那一點 → 冠狀那一格跟著切到穿過它的那一片（不按鍵，不會變成「排除」）。 */
async function coronalThrough(s, x, y) {
  const [px, py] = await at(s, x, y);
  await s.moveTo(px, py);
  s.xdo('keydown', 'shift');
  await sleep(100);
  await s.moveTo(px + 2, py + 2, 200);
  s.xdo('keyup', 'shift');
  await sleep(1000);
}

/** 錄得到的：在面板新增一個結構（打字、按新增；工具會自動選上）。 */
async function newStructure(s, name) {
  await s.clickOn(NAME_INPUT, '新結構的名稱');
  await s.type(name, { delay: 90 });
  await sleep(300);
  await s.clickOn(panelButton('新增'), '新增');
  await s.waitFor(`[...document.querySelectorAll('.nni-panel select option')].some((o) => o.selected && o.textContent.includes(${JSON.stringify(name)}))`, `選上 ${name}`, 20000);
  await sleep(800);
}

export const SCENES = [
  {
    id: 'n-open',
    async setup(s, ctx) {
      await ensureUser(s, ctx, 'physicist');
      await openCase(s, ctx);
      await cleanup(ctx);
      await openCase(s, ctx); // 刪掉的結構要重新開病例才不會留在清單上
      await axialAndCoronal(s);
      // 原本的結構（匯入的 RTSTRUCT）先藏起來：畫面上只看新畫的
      await s.evaluate(`(${s.button('全隱藏')})?.click(); true`);
      await sleep(800);
      await s.moveTo(1500, 700, 300);
      if (process.env.NNI_PROBE) {
        // 量位置用（不錄）：面板開著時的版面
        await s.evaluate(`(${PLUGINS}).click(); true`);
        await s.waitFor(`!!${PLUGIN_ITEM}`, 'Plugins 選單', 10000);
        await s.evaluate(`(${PLUGIN_ITEM}).click(); true`);
        await s.waitFor(`!!${PANEL}`, 'nnInteractive 面板', 20000);
        await sleep(1500);
        console.log('BOX', JSON.stringify(await s.box(`(${AXIAL}).querySelector('canvas')`)));
        for (const [x, y] of JSON.parse(process.env.NNI_PROBE)) {
          await s.moveTo(x, y, 100);
          await sleep(300);
          console.log('PROBE', x, y, await s.evaluate(`document.querySelector('.probe-caption')?.parentElement?.parentElement?.innerText.replace(/\\s+/g, ' ') ?? ''`));
        }
        if (process.env.NNI_PROBE_SHOT) s.grab(process.env.NNI_PROBE_SHOT);
      }
    },
    async run(s, rec) {
      rec.cue('一組腹部 CT（公開資料）。要畫肝、腎、脾、腰椎：用 nnInteractive 這個 plugin');
      await point(s, AXIAL, 3500);
      rec.cue('plugin 由管理者登錄；在「Plugins」選單打開它');
      await s.clickOn(PLUGINS, 'Plugins');
      await s.waitFor(`!!${PLUGIN_ITEM}`, 'Plugins 選單', 10000);
      await sleep(800);
      await s.clickOn(PLUGIN_ITEM, 'nnInteractive');
      await s.waitFor(`!!${PANEL}`, 'nnInteractive 面板', 20000);
      await sleep(1000);
      rec.cue('右邊出現它的面板：選要畫的結構、提示的種類（點、框、套索、塗抹）、加入或排除');
      await point(s, PANEL, 5000);
      rec.cue('模型的權重是非商業授權（CC BY-NC-SA 4.0）：只能用在研究');
      await point(s, `document.querySelector('.nni-licence')`, 4000);
    },
  },
  {
    id: 'n-point',
    async run(s, rec) {
      rec.cue('先新增一個結構「Liver」：選好之後，工具（✋）會自動選上');
      await newStructure(s, 'Liver');
      rec.cue('提示用「點」：在肝臟上點一下');
      await point(s, panelButton('點'), 1800);
      const [x, y] = await at(s, 500, 610);
      await s.moveTo(x, y);
      await sleep(1200);
      await s.click();
      rec.cue('第一次用會先載入影像與模型（GPU 上，約十秒）');
      await settled(s, '肝臟');
      rec.cue('一個點就分出整個肝臟的 3D 輪廓：軸向、冠狀都有');
      await point(s, CORONAL, 5000);
      rec.cue('結果直接寫進「Liver」：跟筆刷畫的一樣照常存檔，也可以再用筆刷修');
      await point(s, STATUS, 3500);
    },
  },
  {
    id: 'n-box',
    async run(s, rec) {
      rec.cue('左腎：新增「Kidney_L」，提示換成「框」');
      await newStructure(s, 'Kidney_L');
      await s.clickOn(panelButton('框'), '框');
      await sleep(600);
      rec.cue('在軸向切面上把腎臟框起來');
      const path = [];
      const [x0, y0] = await at(s, 703, 678);
      const [x1, y1] = await at(s, 817, 792);
      for (let i = 0; i <= 24; i += 1) path.push([x0 + ((x1 - x0) * i) / 24, y0 + ((y1 - y0) * i) / 24]);
      await s.drag(path, { stepMs: 30 });
      await settled(s, '左腎');
      rec.cue('框只畫在一片上，出來的是整顆腎臟：按住 Shift 移到腎臟上，冠狀切面跟著切過去');
      await coronalThrough(s, 760, 735);
      await point(s, CORONAL, 5000);
    },
  },
  {
    id: 'n-lasso',
    async run(s, rec) {
      rec.cue('脾臟：新增「Spleen」，用「套索」沿著它圈一圈');
      await newStructure(s, 'Spleen');
      await s.clickOn(panelButton('套索'), '套索');
      await sleep(600);
      const path = [];
      for (let i = 0; i <= 48; i += 1) {
        const a = (2 * Math.PI * i) / 48;
        path.push(await at(s, 885 + 34 * Math.cos(a), 655 + 66 * Math.sin(a)));
      }
      await s.drag(path, { stepMs: 25 });
      await settled(s, '脾臟');
      await coronalThrough(s, 885, 655);
      await point(s, CORONAL, 4500);
    },
  },
  {
    id: 'n-scribble',
    async run(s, rec) {
      rec.cue('腰椎：新增「Vertebra」，用「塗抹」在椎體上畫一筆');
      await newStructure(s, 'Vertebra');
      await s.clickOn(panelButton('塗抹'), '塗抹');
      await sleep(600);
      const path = [];
      for (let i = 0; i <= 20; i += 1) path.push(await at(s, 655 + (52 * i) / 20, 722 + (8 * i) / 20));
      await s.drag(path, { stepMs: 35 });
      await settled(s, '腰椎');
      rec.cue('相連的整條脊椎都算進來了');
      await coronalThrough(s, 680, 730);
      await point(s, CORONAL, 4500);
    },
  },
  {
    id: 'n-finish',
    async run(s, rec) {
      rec.cue('不要的地方：按住 Shift 再點一下，就是「排除」—— 這裡把這一節的棘突拿掉');
      await s.clickOn(panelButton('點'), '點');
      await sleep(500);
      const [x, y] = await at(s, 660, 785);
      await s.moveTo(x, y);
      await sleep(1500);
      await shiftClick(s, x, y);
      await settled(s, '排除');
      rec.cue('排除只拿掉點的那一塊（看左邊 Vertebra 的體積變小），其他節不動');
      await point(s, ROW('Vertebra'), 4000);
      rec.cue('每一次提示都是一步，可以用 Ctrl＋Z 復原；之後的提示會從結構現在的樣子接著算');
      await s.key('ctrl+z');
      await sleep(3500);
      rec.cue('畫完按「結束」：模型從 GPU 放掉；下次用到會自動再載入，閒置 10 分鐘也會自己結束');
      await s.clickOn(panelButton('結束'), '結束');
      await s.waitFor(`/還沒開始/.test((${STATUS})?.textContent ?? '')`, '結束', 15000);
      await point(s, STATUS, 4000);
      rec.cue('四個結構都畫好了：AI 畫的輪廓跟手畫的一樣要逐片檢查，再送簽核');
      await point(s, `${ROW('Liver')}?.parentElement`, 4500);
    },
  },
];

export const DEFAULT_SCENES = SCENES.map((x) => x.id);
