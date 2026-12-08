#!/usr/bin/env node
/**
 * 逆向計畫（實驗用）—— headless Chrome ＋ CDP（骨架同 `verify-dosecalc.mjs`、零相依），真的滑鼠事件：
 *
 *   開合成計畫的病例（CT ＋ RTPLAN ＋ RTSTRUCT ＋ 合成 TPS 劑量）→ 工具列「逆向計畫」→ 處方不自動帶入、結構選單有
 *   ROI 類型 → 自己加 PTV_60 60 Gy × 2 次 → 套「頭頸」模板（SpinalCord／Lt Parotid／BODY 對到 TG-263）→
 *   評估 TPS 劑量（每條有值與狀態）→ 存條件組 →
 *   開始最佳化（5 mm、2 個建議計畫）→ 完成 → 比較表 → 載入建議計畫的劑量 → 導航滑桿 → 存成 RTPLAN
 *
 * 需要 GPU（CCCS、Monte Carlo）與量測堆疊、資料庫目錄裡有 `data/test_plan`：
 *   uv run python -m rtgaia_testbe.fixtures.synth_plan --out data/test_plan
 *   scripts/perf/stack.sh start
 *   node scripts/verify-planning.mjs --url http://127.0.0.1:5183/#/viewer --api http://127.0.0.1:8091 [--out-dir DIR]
 * 退出碼：任一步失敗 → 1。
 */
import { spawn } from 'node:child_process';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
const args = Object.fromEntries(
  process.argv.slice(2).reduce((acc, a, i, arr) => {
    if (a.startsWith('--')) acc.push([a.slice(2), arr[i + 1]?.startsWith('--') || arr[i + 1] === undefined ? 'true' : arr[i + 1]]);
    return acc;
  }, []),
);
const url = args.url ?? 'http://127.0.0.1:5183/#/viewer';
const outDir = args['out-dir'] ?? null;
const port = Number(args.port ?? 9351);
const chrome = args.chrome ?? process.env.CHROME ?? 'google-chrome';
const token = args.token ?? process.env.TOKEN ?? null;
const origin = new URL(url).origin;

const profile = mkdtempSync(join(tmpdir(), 'rtgaia-planning-'));
const proc = spawn(chrome, ['--headless=new', '--no-sandbox', '--password-store=basic', '--disable-gpu', '--hide-scrollbars', '--window-size=1600,1000', `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`, 'about:blank'], {
  stdio: 'ignore',
});
process.on('exit', () => {
  try {
    proc.kill('SIGKILL');
  } catch {
    /* already gone */
  }
});
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let targets = null;
for (let i = 0; i < 100 && targets === null; i += 1) {
  try {
    targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  } catch {
    await sleep(100);
  }
}
if (targets === null) throw new Error('Chrome 沒有起來');
const ws = new WebSocket((targets.find((t) => t.type === 'page') ?? targets[0]).webSocketDebuggerUrl);
await new Promise((resolve, reject) => {
  ws.onopen = resolve;
  ws.onerror = reject;
});
let seq = 0;
const pending = new Map();
const errors = [];
ws.onmessage = (event) => {
  const msg = JSON.parse(String(event.data));
  if (msg.id !== undefined && pending.has(msg.id)) {
    const { resolve, reject } = pending.get(msg.id);
    pending.delete(msg.id);
    if (msg.error) reject(new Error(msg.error.message));
    else resolve(msg.result);
  } else if (msg.method === 'Runtime.exceptionThrown') {
    errors.push(msg.params.exceptionDetails.exception?.description ?? msg.params.exceptionDetails.text);
  }
};
const send = (method, params = {}) =>
  new Promise((resolve, reject) => {
    const id = ++seq;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params }));
  });
const evaluate = async (expression) => {
  const r = await send('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.text + ' ' + (r.exceptionDetails.exception?.description ?? ''));
  return r.result.value;
};
const shot = async (name) => {
  if (!outDir) return;
  const { data } = await send('Page.captureScreenshot', { format: 'png' });
  writeFileSync(join(outDir, name), Buffer.from(data, 'base64'));
};
const waitFor = async (expression, what, ms = 60000) => {
  const deadline = Date.now() + ms;
  while (Date.now() < deadline) {
    try {
      if (await evaluate(expression)) return;
    } catch {
      /* 頁面還在換 */
    }
    await sleep(250);
  }
  await shot('planning-failed.png').catch(() => undefined);
  throw new Error(`等不到：${what}`);
};
const step = (s) => console.log(`✓ ${s}`);
const clickAt = async (x, y) => {
  await send('Input.dispatchMouseEvent', { type: 'mousePressed', x, y, button: 'left', clickCount: 1 });
  await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x, y, button: 'left', clickCount: 1 });
  await sleep(250);
};
const centerOf = (expr) => evaluate(`(() => { const r = (${expr}).getBoundingClientRect(); return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; })()`);
const cellSel = (label) => `[...document.querySelectorAll('.viewport-cell')].find((c) => c.querySelector('.viewport-label')?.textContent.trim() === ${JSON.stringify(label)})`;

const setValue = (selector, value, kind = 'input') =>
  evaluate(`(() => { const el = ${selector}; const proto = el instanceof HTMLSelectElement ? HTMLSelectElement.prototype : HTMLInputElement.prototype; Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, ${JSON.stringify(String(value))}); el.dispatchEvent(new Event(${JSON.stringify(kind)}, { bubbles: true })); return true; })()`);
const clickEl = async (expr) => {
  await evaluate(`(${expr}).scrollIntoView({ block: 'center' }); true`);
  const c = await centerOf(expr);
  await clickAt(c.x, c.y);
};
const panel = `document.querySelector('.dose-panel')`;
const spaces = () => evaluate(`[...${panel}.querySelectorAll('.dose-space')].map((sp) => ({ title: sp.querySelector('.dose-space-head').textContent, doses: [...sp.querySelectorAll('.dose-object')].map((li) => ({ id: li.dataset.series, name: li.querySelector('.dose-object-name').textContent, derived: li.dataset.derived === 'true' })) }))`);
const objectBy = (pred) => `[...${panel}.querySelectorAll('.dose-object')].find((li) => (${pred})(li))`;
const byName = (re) => objectBy(`(li) => ${re}.test(li.querySelector('.dose-object-name').textContent)`);
const actions = `${panel}.querySelector('.dose-actions')`;
const select = async (rowExpr) => {
  // 剛產生的結果會自動選取；已選的再點一次是取消選取 —— 沒選才點
  if (!(await evaluate(`(${rowExpr}).classList.contains('selected')`))) await clickEl(`(${rowExpr}).querySelector('.dose-object-name')`);
  await waitFor(`!!(${rowExpr})?.querySelector('.dose-actions')`, '選取後出現動作', 10000);
  await sleep(300);
};
const countObjects = () => evaluate(`${panel}.querySelectorAll('.dose-object').length`);
const countColors = async () => {
  const r = await evaluate(`(() => { const b = ${cellSel('軸向')}.querySelector('.viewport-canvas-host').getBoundingClientRect(); return { x: b.left, y: b.top, width: b.width, height: b.height }; })()`);
  const { data } = await send('Page.captureScreenshot', { format: 'png', clip: { ...r, scale: 1 } });
  return evaluate(`new Promise((resolve) => { const img = new Image(); img.onload = () => { const c = document.createElement('canvas'); c.width = img.width; c.height = img.height; const g = c.getContext('2d'); g.drawImage(img, 0, 0); const d = g.getImageData(0, 0, c.width, c.height).data; let blue = 0, red = 0; for (let i = 0; i < d.length; i += 4) { if (d[i + 2] > d[i] + 60 && d[i + 2] > d[i + 1] + 20) blue += 1; if (d[i] > d[i + 2] + 60 && d[i] > d[i + 1] + 40) red += 1; } resolve({ blue, red }); }; img.src = 'data:image/png;base64,${data}'; })`);
};



const api = args.api ?? 'http://127.0.0.1:8091';
const expected = JSON.parse((await import('node:fs')).readFileSync(args.expected ?? 'data/test_plan/plan6x/expected.json', 'utf8')).expected;
const opened = await (await fetch(`${api}/api/v1/sessions`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ primary_series_uid: expected.ct_series_instance_uid, image_series_uids: [expected.ct_series_instance_uid], plan_uids: [expected.plan_series_instance_uid], dose_uids: [expected.tps_dose_series_instance_uid], structure_set_uids: [expected.rtstruct_series_instance_uid] }) })).json();
if (!opened.study_id) throw new Error(`開病例失敗：${JSON.stringify(opened)}`);

await send('Runtime.enable');
await send('Page.enable');
await send('Emulation.setDeviceMetricsOverride', { width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false });
await send('Page.addScriptToEvaluateOnNewDocument', { source: "try { localStorage.setItem('rtgaia.lang', 'zh-TW'); localStorage.setItem('rtgaia.tour.v1', 'done'); localStorage.setItem('rtgaia.layout.current.v1', '2x2'); localStorage.removeItem('rtgaia.dock.v1'); } catch {}" });
if (token) await send('Network.setCookie', { name: 'rtgaia_session', value: token, url: origin, httpOnly: true });
await send('Page.navigate', { url });
await waitFor(`document.querySelectorAll('.viewport-cell canvas').length >= 3 && !!document.querySelector('[data-action="planning-toggle"]')`, '病例載入（工具列有「逆向計畫」）', 90000);
await waitFor(`!document.querySelector('.mask-loading')`, '載入完', 60000);
const P = `document.querySelector('.planning-panel')`;
if (!(await evaluate(`!!${P}`))) await clickEl(`document.querySelector('[data-action="planning-toggle"]')`);
await waitFor(`!!${P}?.querySelector('select[data-field="planning-template"] option')`, '逆向計畫面板與模板清單', 20000);
step('逆向計畫面板打開');

// 1. 處方由使用者設定（不從名稱推）：加 PTV_60 60 Gy、2 次，再套頭頸模板
if (await evaluate(`${P}.querySelectorAll('input[data-field="planning-rx-dose"]').length`)) throw new Error('處方不該自動帶入');
const rxSel = `${P}.querySelector('select[data-field="planning-rx-structure"]')`;
const rxOptions = await evaluate(`[...(${rxSel}).options].map((o) => ({ value: o.value, text: o.textContent }))`);
const ptvOpt = rxOptions.find((o) => o.text.startsWith('PTV_60'));
if (!ptvOpt || !/· PTV/.test(ptvOpt.text) || !rxOptions.some((o) => /^BODY · EXTERNAL/.test(o.text))) throw new Error(`結構選單沒有 ROI 類型：${JSON.stringify(rxOptions.map((o) => o.text))}`);
await setValue(rxSel, ptvOpt.value, 'change');
await setValue(`${P}.querySelector('input[data-field="planning-rx-new-dose"]')`, '60');
await clickEl(`${P}.querySelector('button[data-action="planning-rx-add"]')`);
await waitFor(`${P}.querySelectorAll('input[data-field="planning-rx-dose"]').length === 1`, '加靶區', 10000);
if (!(await evaluate(`${P}.querySelector('button[data-action="planning-apply-template"]').disabled`))) throw new Error('沒有分次數時「套用模板」該停用');
await setValue(`${P}.querySelector('input[data-field="planning-fractions"]')`, '2');
await waitFor(`/每次 30\.00 Gy/.test(${P}.querySelector('[data-field="planning-rx-per-fraction"]')?.textContent ?? '')`, '每次劑量', 10000);
step(`處方：選單有 ROI 類型（${ptvOpt.text}）；PTV_60 60 Gy × 2 次（每次 30 Gy）`);
await setValue(`${P}.querySelector('select[data-field="planning-template"]')`, 'builtin:head-neck', 'change');
await clickEl(`${P}.querySelector('button[data-action="planning-apply-template"]')`);
await waitFor(`${P}.querySelectorAll('.planning-goal-list > li').length >= 6`, '模板帶出的條件', 20000);
const rows = await evaluate(`[...${P}.querySelectorAll('.planning-goal-list > li')].map((li) => ({ text: li.textContent, role: li.dataset.role, unmatched: li.classList.contains('unmatched') }))`);
const rx = await evaluate(`${P}.querySelector('input[data-field="planning-rx-dose"]')?.value`);
if (rx !== '60') throw new Error(`處方：${rx}`);
const cord = rows.find((r) => /SpinalCord/.test(r.text) && /45/.test(r.text));
const parotid = rows.find((r) => /Lt Parotid/.test(r.text));
if (!cord || cord.role !== 'constraint' || !parotid || !rows.some((r) => r.unmatched && /Brainstem/.test(r.text))) throw new Error(`條件：${JSON.stringify(rows.map((r) => r.text))}`);
step(`模板：${rows.length} 條（處方 60 Gy、脊髓硬限制、左腮腺、沒對到的 Brainstem 標出來）`);

// 2. 評估 TPS 劑量
await waitFor(`${P}.querySelectorAll('.planning-result').length >= 3`, '評估結果', 30000);
const res = await evaluate(`[...${P}.querySelectorAll('.planning-result')].map((x) => x.dataset.status)`);
const summary = await evaluate(`[...${P}.querySelectorAll('.planning-eval-summary')].map((x) => x.textContent)`);
step(`評估 TPS 劑量：${res.length} 個結果（${[...new Set(res)].join('、')}）；${summary.join(' ／ ')}`);
await shot('planning-goals.png');

// 3. 存條件組
await setValue(`${P}.querySelector('input[data-field="planning-name"]')`, '驗證用條件組');
await clickEl(`${P}.querySelector('button[data-action="planning-save"]')`);
await waitFor(`[...${P}.querySelectorAll('select[data-field="planning-goalset"] option')].some((o) => o.textContent.includes('驗證用條件組'))`, '條件組存檔', 15000);
step('條件組存檔');

// 4. 最佳化
await setValue(`${P}.querySelector('select[data-field="planning-spacing"]')`, '5', 'change');
const jobsBefore = await evaluate(`${P}.querySelectorAll('.planning-jobs > li').length`);
await clickEl(`${P}.querySelector('button[data-action="planning-submit"]')`);
await waitFor(`${P}.querySelectorAll('.planning-jobs > li').length === ${jobsBefore + 1}`, '工作出現', 60000);
const job = `${P}.querySelector('.planning-jobs > li')`;
const t0 = Date.now();
await waitFor(`['done', 'failed'].includes((${job}).dataset.status)`, '最佳化完成', 1500000);
const status = await evaluate(`(${job}).dataset.status`);
if (status !== 'done') throw new Error(`最佳化失敗：${await evaluate(`(${job}).textContent`)}`);
step(`最佳化完成（${Math.round((Date.now() - t0) / 1000)} 秒）`);
const cands = await evaluate(`[...(${job}).querySelectorAll('.planning-candidate')].map((c) => ({ id: c.dataset.candidate, feasible: c.dataset.feasible, text: c.textContent.slice(0, 160) }))`);
if (cands.length < 2) throw new Error(`候選：${JSON.stringify(cands)}`);
step(`候選：${cands.map((c) => `${c.id}（硬限制${c.feasible === 'true' ? '達成' : '沒全達成'}）`).join('、')}`);
const table = await evaluate(`(() => { const t = (${job}).querySelector('.planning-compare'); return t ? { cols: [...t.querySelectorAll('thead th')].map((x) => x.textContent), rows: t.querySelectorAll('tbody tr').length, best: t.querySelectorAll('td.best').length } : null; })()`);
if (!table || table.rows < 5) throw new Error(`比較表：${JSON.stringify(table)}`);
step(`比較表：${table.cols.join(' | ')}；${table.rows} 列、${table.best} 格標最好`);
await shot('planning-results.png');

// 5. 載入建議計畫的劑量
const doseCount = () => evaluate(`document.querySelectorAll('.dose-panel .dose-object').length`);
const n0 = await doseCount();
await clickEl(`[...(${job}).querySelectorAll('.planning-candidate')].find((c) => c.dataset.candidate === 'c1').querySelector('button[data-action="planning-load"]')`);
await waitFor(`document.querySelectorAll('.dose-panel .dose-object').length > ${n0}`, '劑量面板多一個', 30000);
step('建議計畫的劑量載入左側「劑量」面板');

// 6. 導航
const sliders = await evaluate(`(${job}).querySelectorAll('input[data-field="planning-nav-weight"]').length`);
if (sliders >= 2) {
  await setValue(`[...(${job}).querySelectorAll('input[data-field="planning-nav-weight"]')][1]`, '100');
  await waitFor(`[...(${job}).querySelectorAll('.planning-compare thead th')].some((x) => /導航點/.test(x.textContent))`, '導航點那一欄', 20000);
  step(`導航：${sliders} 個錨點滑桿，比較表多「導航點」一欄`);
}

// 7. 存成 RTPLAN
await clickEl(`[...(${job}).querySelectorAll('.planning-candidate')].find((c) => c.dataset.candidate === 'c1').querySelector('button[data-action="planning-save-rtplan"]')`);
await waitFor(`/RTPLAN/.test(document.body.textContent) && /RTG-/.test(document.body.textContent)`, '存成 RTPLAN 的提示', 20000);
// 匯出是 job：完成後才寫匯出紀錄
await waitFor(`fetch(${JSON.stringify(`${api}/api/v1/export-records`)}).then((r) => r.json()).then((d) => (d.items ?? []).some((r) => r.kind === 'rtplan' && r.status === 'done'))`, '匯出紀錄有 RTPLAN', 60000);
step('存成 RTPLAN：匯出紀錄有這一筆');
if (errors.length) throw new Error(`頁面錯誤：${errors.join(' | ')}`);
console.log('全部通過');
process.exit(0);
