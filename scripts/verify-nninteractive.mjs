#!/usr/bin/env node
/**
 * nnInteractive plugin 在瀏覽器裡走一遍（headless Chrome ＋ CDP）：
 *
 *   1. 開病例 → Plugins 選單打開 nnInteractive → 面板新增一個結構（工具自動選上）
 *   2. 軸向切面上點一下 → 開 session（模型這時才載入）→ 結構有了內容、存到後端
 *   3. Ctrl＋Z → 結構回到空的；再點一下 → plugin 從目前（空的）輪廓重新起始，結果跟第一次一樣大（差 2% 內）
 *   4. 排除（Shift＋點同一個地方）→ 結構變小；框（在軸向切面上拖）→ 結構變大
 *   5. 換一個結構再點 → 沿用同一個 session（不重載），第一個結構不動
 *   6. 面板「結束」→ session 結束（GPU 放掉）、job 完成
 *
 * 需要一個登錄了 nnInteractive plugin 的堆疊與一個有 CT 的病例，例如配準教學的 RIRE 堆疊：
 *   RTGAIA_DEMO_DIR=$PWD/.rtgaia/demo-reg DEMO_LIBRARY=$PWD/data/demo-registration DEMO_PG_CONTAINER=rtgaia-demo-reg-pg \
 *     DEMO_PG_PORT=5438 DEMO_BE_PORT=8098 DEMO_FE_PORT=5188 scripts/demo/stack.sh start
 *   （plugin 起在 :8723、以 admin 登錄到 :8098；fake 引擎 RTGAIA_NNI_ENGINE=fake 不需要 GPU）
 *   node scripts/verify-nninteractive.mjs --url http://127.0.0.1:5188 --user physicist --password demo-password-2026 \
 *     --patient RIRE --study 'CT head' [--out-dir DIR]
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
const origin = new URL(args.url ?? 'http://127.0.0.1:5188').origin;
const outDir = args['out-dir'] ?? null;
const port = Number(args.port ?? 9341);
const chrome = args.chrome ?? process.env.CHROME ?? 'google-chrome';
const patient = args.patient ?? 'RIRE';
const study = args.study ?? 'CT head';
const name = `NNI ${Date.now() % 100000}`;

const login = await fetch(`${origin}/api/v1/auth/login`, {
  method: 'POST',
  headers: { 'content-type': 'application/json' },
  body: JSON.stringify({ username: args.user ?? 'physicist', password: args.password ?? process.env.DEMO_PASSWORD ?? 'demo-password-2026' }),
});
if (!login.ok) throw new Error(`登入失敗：HTTP ${login.status}`);
const token = (await login.json()).token;

const profile = mkdtempSync(join(tmpdir(), 'rtgaia-nni-'));
const proc = spawn(chrome, ['--headless=new', '--no-sandbox', '--password-store=basic', '--disable-gpu', '--hide-scrollbars', '--window-size=1600,1000', `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`, 'about:blank'], { stdio: 'ignore' });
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
const shot = async (file) => {
  if (!outDir) return;
  const { data } = await send('Page.captureScreenshot', { format: 'png' });
  writeFileSync(join(outDir, file), Buffer.from(data, 'base64'));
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
  await shot('nninteractive-failed.png').catch(() => undefined);
  throw new Error(`等不到：${what}`);
};
const step = (s) => console.log(`✓ ${s}`);
const api = async (path, init = {}) => {
  const r = await fetch(`${origin}/api/v1${path}`, { ...init, headers: { 'content-type': 'application/json', authorization: `Bearer ${token}` } });
  if (!r.ok) throw new Error(`${path} → HTTP ${r.status}`);
  return r.status === 204 ? null : r.json();
};
const mouse = async (type, x, y, modifiers = 0) =>
  send('Input.dispatchMouseEvent', { type, x, y, button: 'left', buttons: type === 'mouseReleased' ? 0 : 1, clickCount: 1, modifiers, pointerType: 'mouse' });
const click = async (x, y, modifiers = 0) => {
  await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x, y, modifiers });
  await mouse('mousePressed', x, y, modifiers);
  await mouse('mouseReleased', x, y, modifiers);
};
const status = () => evaluate(`document.querySelector('.nni-status')?.textContent.trim() ?? ''`);
/** 等這一個提示做完（狀態回到就緒或出錯）。 */
const settled = async (what) => {
  await sleep(300);
  await waitFor(`/就緒|錯誤|失敗|不能|找不到|：/.test(document.querySelector('.nni-status')?.textContent ?? '') && !/計算中|載入/.test(document.querySelector('.nni-status')?.textContent ?? '')`, what, 240000);
  const s = await status();
  if (!/就緒/.test(s)) throw new Error(`${what}：${s}`);
  return s;
};
/** 前端的編輯都送到後端之後，後端記錄的體積（cc）。 */
let studyId = null;
const backendVolume = async () => {
  await waitFor(`!document.querySelector('.save-indicator.pending, .unsaved-edits')`, '編輯存好', 30000).catch(() => undefined);
  await sleep(1500);
  const list = await api(`/studies/${encodeURIComponent(studyId)}/structures`);
  const s = list.find((x) => x.name === name);
  if (!s) throw new Error(`後端沒有結構 ${name}`);
  return Number(s.volume_cc ?? 0);
};

await send('Runtime.enable');
await send('Page.enable');
await send('Emulation.setDeviceMetricsOverride', { width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false });
await send('Page.addScriptToEvaluateOnNewDocument', { source: "try { localStorage.setItem('rtgaia.lang', 'zh-TW'); localStorage.setItem('rtgaia.tour.v1', 'done'); localStorage.setItem('rtgaia.layout.current.v1', '1x1'); localStorage.removeItem('rtgaia.layout.trees.v1'); } catch {}" });
await send('Network.setCookie', { name: 'rtgaia_session', value: token, url: origin, httpOnly: true });
await api('/auth/me/preferences', { method: 'PUT', body: JSON.stringify({ 'rtgaia.lang': 'zh-TW' }) });

// 1. 開病例
const rowWith = (kind, text) => `[...document.querySelectorAll('.catalog-tree tr[data-kind="${kind}"]')].find((r) => r.textContent.includes(${JSON.stringify(text)}))`;
await send('Page.navigate', { url: `${origin}/#/library` });
await waitFor(`!!${rowWith('patient', patient)}`, `資料頁有 ${patient}`, 60000);
await evaluate(`[...document.querySelectorAll('button')].find((b) => b.textContent.trim() === '清空')?.click(); true`);
// 搜尋病人：符合的病人會整個展開到影像
await evaluate(`(() => { const i = document.querySelector('input[placeholder^="搜尋病歷號"]'); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(patient)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
await waitFor(`!!${rowWith('image', study)}`, `影像 ${study}`, 30000);
await evaluate(`(() => { const c = ${rowWith('image', study)}.querySelector('input[type=checkbox]'); if (!c.checked) c.click(); return true; })()`);
await waitFor(`document.querySelector('.selection-summary')?.textContent.includes('主要影像')`, '選取有主要影像', 20000);
await evaluate(`[...document.querySelectorAll('button.primary')].find((b) => b.textContent.trim() === '開啟').click(); true`);
await waitFor(`location.hash.includes('viewer') && document.querySelectorAll('.viewport-cell canvas').length >= 1 && !!document.querySelector('.plugins-menu .task-toggle')`, '病例開起來', 180000);
await waitFor(`!document.querySelector('.mask-loading')`, '結構載入完', 120000);
await sleep(1500);
studyId = (await api('/sessions/current')).studyId;

await evaluate(`document.querySelector('.plugins-menu .task-toggle').click(); true`);
await waitFor(`!!document.querySelector('.plugins-dropdown [role=menuitemcheckbox]')`, 'Plugins 選單', 10000);
await evaluate(`[...document.querySelectorAll('.plugins-dropdown [role=menuitemcheckbox]')].find((b) => b.textContent.includes('nnInteractive')).click(); true`);
await waitFor(`!!document.querySelector('.nni-panel')`, 'nnInteractive 面板', 20000);
await evaluate(`(() => { const i = document.querySelector('.nni-panel input'); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(name)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
await sleep(200);
await evaluate(`[...document.querySelectorAll('.nni-panel button')].find((b) => b.textContent.trim() === '新增').click(); true`);
await waitFor(`[...document.querySelectorAll('.nni-panel select option')].some((o) => o.selected && o.textContent.includes(${JSON.stringify(name)}))`, '新結構被選上', 20000);
await waitFor(`!![...document.querySelectorAll('button')].find((b) => b.getAttribute('aria-pressed') === 'true' && (b.title || b.textContent).includes('nnInteractive'))`, '工具自動選上', 5000).catch(() => undefined);
step(`開 ${patient} ${study}、打開 nnInteractive、新增結構「${name}」`);

// 2. 點一下（軸向那一格的中心偏上：腦）
const cell = await evaluate(`(() => { const c = [...document.querySelectorAll('.viewport-cell')].find((x) => x.querySelector('select.cell-picker')?.value === 'vp:axial') ?? document.querySelector('.viewport-cell'); const r = c.querySelector('canvas').getBoundingClientRect(); return { x: r.x, y: r.y, w: r.width, h: r.height }; })()`);
const px = cell.x + cell.w * 0.5;
const py = cell.y + cell.h * 0.45;
const t0 = Date.now();
await click(px, py);
const s1 = await settled('第一次點擊（開 session）');
const v1 = await backendVolume();
if (!(v1 > 0)) throw new Error(`點完結構還是空的（${v1} cc）`);
step(`點一下 → ${v1.toFixed(2)} cc，存到後端（含開 session ${((Date.now() - t0) / 1000).toFixed(1)} s；${s1}）`);
await shot('nninteractive-point.png');

// 3. undo → 空；再點 → 從空的重新起始，一樣大
await evaluate(`document.activeElement?.blur(); true`);
await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'z', code: 'KeyZ', windowsVirtualKeyCode: 90, modifiers: 2 });
await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'z', code: 'KeyZ', windowsVirtualKeyCode: 90, modifiers: 2 });
const v0 = await backendVolume();
if (v0 !== 0) throw new Error(`Ctrl＋Z 之後應該是空的：${v0} cc`);
await click(px, py);
await settled('undo 之後再點');
const v2 = await backendVolume();
// GPU 上的推論不保證逐位元相同 → 容許 2%
if (Math.abs(v2 - v1) > 0.02 * Math.max(1, v1)) throw new Error(`重新起始之後結果不同：${v2} vs ${v1} cc`);
step(`Ctrl＋Z → 0 cc；再點 → ${v2.toFixed(2)} cc（從目前的輪廓重新起始）`);

// 4. 排除（Shift）→ 變小；框 → 變大
await click(px, py, 8);
await settled('排除');
const v3 = await backendVolume();
if (!(v3 < v2)) throw new Error(`排除之後沒有變小：${v3} vs ${v2} cc`);
await evaluate(`[...document.querySelectorAll('.nni-panel button')].find((b) => b.textContent.trim() === '框').click(); true`);
await sleep(200);
const bx0 = cell.x + cell.w * 0.3;
const by0 = cell.y + cell.h * 0.3;
await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: bx0, y: by0 });
await mouse('mousePressed', bx0, by0);
for (let i = 1; i <= 8; i += 1) await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: bx0 + i * 12, y: by0 + i * 10, button: 'left', buttons: 1 });
await mouse('mouseReleased', bx0 + 96, by0 + 80);
await settled('框');
const v4 = await backendVolume();
if (!(v4 > v3)) throw new Error(`框之後沒有變大：${v4} vs ${v3} cc`);
step(`排除 → ${v3.toFixed(2)} cc；框 → ${v4.toFixed(2)} cc`);
await shot('nninteractive-box.png');

// 4b. 換一個結構：沿用同一個 session（不重載影像與模型），新結構有自己的結果、第一個結構不動
const sessions = async () => ((await api('/jobs?kind=plugin:nninteractive')) ?? []).filter((j) => j.kind === 'plugin:nninteractive' && j.status === 'running');
const name2 = `${name} B`;
await evaluate(`(() => { const i = document.querySelector('.nni-panel input'); Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(name2)}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
await sleep(200);
await evaluate(`[...document.querySelectorAll('.nni-panel button')].find((b) => b.textContent.trim() === '新增').click(); true`);
await waitFor(`[...document.querySelectorAll('.nni-panel select option')].some((o) => o.selected && o.textContent.includes(${JSON.stringify(name2)}))`, '第二個結構被選上', 20000);
await evaluate(`[...document.querySelectorAll('.nni-panel button')].find((b) => b.textContent.trim() === '點').click(); true`);
await sleep(200);
const t1 = Date.now();
await click(px, py);
await settled('第二個結構的點擊');
const switchMs = Date.now() - t1;
const second = (await api(`/studies/${encodeURIComponent(studyId)}/structures`)).find((x) => x.name === name2);
const v5 = await backendVolume();
if (!(Number(second?.volume_cc ?? 0) > 0)) throw new Error(`第二個結構是空的：${second?.volume_cc}`);
if (Math.abs(v5 - v4) > 1e-6 * Math.max(1, v4)) throw new Error(`第一個結構被改到了：${v5} vs ${v4} cc`);
if ((await sessions()).length !== 1) throw new Error(`換結構之後 session 數不是 1：${(await sessions()).length}`);
step(`換結構「${name2}」→ ${Number(second.volume_cc).toFixed(2)} cc，沿用同一個 session（${(switchMs / 1000).toFixed(1)} s，沒有重載），第一個結構不動`);

// 5. 結束（`/jobs` 不認 status 參數 → 自己篩）
const before = (await sessions()).length;
if (before !== 1) throw new Error(`應該正好有一個 session 在跑：${before}`);
await evaluate(`[...document.querySelectorAll('.nni-panel button')].find((b) => b.textContent.trim() === '結束').click(); true`);
await waitFor(`/還沒開始/.test(document.querySelector('.nni-status')?.textContent ?? '')`, '面板回到還沒開始', 10000);
const deadline = Date.now() + 15000;
while ((await sessions()).length > 0) {
  if (Date.now() > deadline) throw new Error('按了結束，session 還在跑');
  await sleep(500);
}
step('結束 → session 收掉、job 完成');

// 收拾：刪掉這次建的結構
for (const s of (await api(`/studies/${encodeURIComponent(studyId)}/structures`)).filter((x) => x.name === name || x.name === name2)) {
  await api(`/structures/${encodeURIComponent(s.structure_id)}`, { method: 'DELETE' });
}

if (errors.length > 0) throw new Error(`頁面例外：${errors.join(' | ')}`);
console.log('全部通過');
process.exit(0);
