#!/usr/bin/env node
/**
 * Agent 在瀏覽器裡走一遍（headless Chrome ＋ CDP ＋ 腳本化的假模型；不需要 GPU）：
 *
 *   1. 管理頁「Agent」分頁打得開；用 API 設一個連到假模型的設定檔
 *   2. 開病例 → 工具列 Agent → 副駕駛、貼概述、開始 → 清單停下來等人 → 開始圈
 *   3. 假模型照劇本回：每個 ROI 先點／框、再說畫好了 → 每一下先瞄準（伺服器的三面圖，模型確認了才執行）→
 *      結構建起來、名稱 `_AI`、結構清單有「AI」徽章、後端結構帶 agent 標記；模型收到的步驟圖有刻度外框；
 *      自動圈選模型（nnU-Net plugin）啟用時 Heart 由模型畫、不經瞄準；目標停給醫師確認；畫完之後推得的 PTV 照模型給的配方（GTVp 聯集 → 外擴 5 mm）用結構運算做出來、也等確認；審閱表出現
 *   4. 審閱表：接受（名稱拿掉 `_AI`）、刪除（做完就算完成，不用另外按「審閱完成」）
 *   5. 副駕駛圈的時候：人點影像、用鍵盤換片都會暫停、按繼續接著做、停止
 *   6. 權限：plugins 設成「每次要人確認」→ 面板問、按允許一次才做；「過去的執行」復原這次 → 它畫的結構刪掉
 *   7. 執行紀錄：每一步有記錄、有圖；稽核記 via
 *   8. 自動駕駛（Agent 專用通道）：外部 agent 經 MCP（scripts/rtgaia-mcp.py）開執行、看圖、瞄準（三面圖）、執行、
 *      再點一下又退回 → 面板「過去的執行」自動打開；按暫停 → 它的下一個呼叫說暫停中；繼續；停止 → 它被告知結束；
 *      復原 → 結構刪掉
 *
 * 需要一個登錄了 nnInteractive plugin（`RTGAIA_NNI_ENGINE=fake` 就夠）的堆疊與一個有 CT 的病例，例如：
 *   RTGAIA_DEMO_DIR=$PWD/.rtgaia/demo-nni DEMO_LIBRARY=$PWD/data/demo-nninteractive \
 *     DEMO_PG_CONTAINER=rtgaia-demo-nni-pg DEMO_PG_PORT=5439 DEMO_BE_PORT=8099 DEMO_FE_PORT=5189 scripts/demo/stack.sh start
 *   （plugin 起在 :8725：cd examples/plugin-nninteractive && RTGAIA_NNI_ENGINE=fake RTGAIA_PLUGIN_TOKEN=… .venv/bin/uvicorn plugin:app --port 8725）
 *   node scripts/verify-agent.mjs --url http://127.0.0.1:5189 --patient Pancreas-CT-CB_014 --study DI [--out-dir DIR]
 * 退出碼：任一步失敗 → 1。
 */
import { spawn } from 'node:child_process';
import { createServer } from 'node:http';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const args = Object.fromEntries(
  process.argv.slice(2).reduce((acc, a, i, arr) => {
    if (a.startsWith('--')) acc.push([a.slice(2), arr[i + 1]?.startsWith('--') || arr[i + 1] === undefined ? 'true' : arr[i + 1]]);
    return acc;
  }, []),
);
const origin = new URL(args.url ?? 'http://127.0.0.1:5189').origin;
const outDir = args['out-dir'] ?? null;
const port = Number(args.port ?? 9342);
const modelPort = Number(args['model-port'] ?? 8796);
const chrome = args.chrome ?? process.env.CHROME ?? 'google-chrome';
const patient = args.patient ?? 'Pancreas-CT-CB_014';
const study = args.study ?? 'DI';
const password = args.password ?? process.env.DEMO_PASSWORD ?? 'demo-password-2026';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const step = (s) => console.log(`✓ ${s}`);
/** 正常離開頁面（nnInteractive 在 pagehide 時結束 session；直接砍 Chrome 的話 session 要等閒置逾時才放）。 */
let leave = async () => undefined;

// ── 假模型：OpenAI 相容的 /chat/completions，依提示內容照劇本回 ─────────────────────
const model = { requests: 0, stepImages: [], aimImages: [], byRoi: new Map(), lastAnswer: new Map(), retries: new Map(), pauseHook: null };
/** 被擋下之後換地方的位移（刻度單位）。 */
const MOVES = [[0, -90], [-120, 0], [120, 0], [0, 120], [-200, -60], [200, -60], [-60, 200]];
const SCRIPT = {
  Heart: ['{"action":"include","x":520,"y":430,"why":"heart"}', '{"action":"done"}'],
  GTVp: ['{"action":"box","x":440,"y":420,"x2":560,"y2":540,"see":"mass","why":"tumour"}', '{"action":"done"}', '{"action":"done"}'],
  Liver: ['{"action":"include","x":300,"y":500}', '{"action":"include","x":310,"y":560}', '{"action":"include","x":330,"y":600}', '{"action":"done"}'],
  Spleen: ['{"action":"include","x":720,"y":600}', '{"action":"done"}'],
};
function answer(prompt, images) {
  if (prompt.includes('List the regions')) {
    return JSON.stringify({
      rois: [
        { name: 'Heart', type: 'oar', method: 'draw', description: 'heart', why: 'OAR' },
        { name: 'GTVp', type: 'target', method: 'draw', description: 'primary tumour', why: 'target', size_cm: 3 },
        { name: 'PTV', type: 'target', method: 'derived', description: 'planning target', why: 'margin' },
      ],
    });
  }
  if (prompt.includes('hand-over')) return '{"reliable":["Heart"],"check":[{"name":"GTVp","reason":"confirm the target"}],"todo":["PTV"]}';
  if (prompt.includes('overview of axial')) {
    const n = Number(/1 to (\d+)/.exec(prompt)?.[1] ?? 40);
    return JSON.stringify({ slice: Math.round(n / 2), from: 1, to: n });
  }
  // 先瞄準：三面圖，確認
  if (prompt.includes('You are about to place')) {
    if (images.length) model.aimImages.push(images[0]);
    return '{"axial":"target","coronal":"target","sagittal":"target","confirm":true,"why":"verify"}';
  }
  if (prompt.startsWith('You are an assistant inside RT-Gaia') || prompt.includes('What is your next step?')) return '{"reply":"ok"}';
  // 推得的結構：配方
  if (/^Build PTV \(/m.test(prompt)) return '{"steps":[{"op":"union","structures":["GTVp"]},{"op":"expand","mm":5}],"why":"GTVp + 5 mm"}';
  const roi = /outlining (\S+)/.exec(prompt)?.[1] ?? '?';
  if (images.length) model.stepImages.push(images[0]);
  // 上一下被伺服器擋下（落在別的結構裡、身體外）→ 同一個動作換個地方再瞄，劇本不往下走
  const lastStep = prompt.match(/^step \d+: .*$/gm)?.at(-1) ?? '';
  const prev = model.lastAnswer.get(roi);
  if (prev && lastStep.includes('NOT executed: refused')) {
    const k = (model.retries.get(roi) ?? 0) + 1;
    model.retries.set(roi, k);
    const [dx, dy] = MOVES[(k - 1) % MOVES.length];
    const j = JSON.parse(prev);
    for (const key of ['x', 'x2']) if (typeof j[key] === 'number') j[key] += dx;
    for (const key of ['y', 'y2']) if (typeof j[key] === 'number') j[key] += dy;
    const moved = JSON.stringify(j);
    model.lastAnswer.set(roi, moved);
    return moved;
  }
  const n = model.byRoi.get(roi) ?? 0;
  model.byRoi.set(roi, n + 1);
  const next = (SCRIPT[roi] ?? [])[n] ?? '{"action":"done"}';
  model.lastAnswer.set(roi, next);
  return next;
}
const server = createServer((req, res) => {
  let body = '';
  req.on('data', (c) => (body += c));
  req.on('end', async () => {
    model.requests += 1;
    const j = JSON.parse(body || '{}');
    const user = j.messages?.at(-1)?.content;
    const parts = Array.isArray(user) ? user : [{ type: 'text', text: String(user ?? '') }];
    const prompt = parts.filter((p) => p.type === 'text').map((p) => p.text).join('\n');
    const system = j.messages?.[0]?.content ?? '';
    const images = parts.filter((p) => p.type === 'image_url').map((p) => p.image_url.url);
    if (model.pauseHook) await model.pauseHook();
    // 對話：先用一個指令看狀態，看到結果再回話
    const chat = String(system).startsWith('You are an assistant inside RT-Gaia');
    const content = chat
      ? prompt.includes('Result of viewer.state')
        ? JSON.stringify({ reply: `結構 ${(/"structures":\[([^\]]*)\]/.exec(prompt)?.[1].match(/"name"/g) ?? []).length} 個` })
        : '{"command":"viewer.state","args":{},"why":"look"}'
      : answer(prompt, images);
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify({ choices: [{ message: { role: 'assistant', content, reasoning_content: 'fake reasoning' }, finish_reason: 'stop' }], usage: {} }));
  });
});
await new Promise((r) => server.listen(modelPort, '127.0.0.1', r));

// ── API ──────────────────────────────────────────────────────────────────
async function loginAs(username) {
  const r = await fetch(`${origin}/api/v1/auth/login`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ username, password }) });
  if (!r.ok) throw new Error(`登入 ${username} 失敗：HTTP ${r.status}`);
  return (await r.json()).token;
}
const adminToken = await loginAs('admin');
const token = await loginAs(args.user ?? 'physicist');
const call = (tok) => async (path, init = {}) => {
  const r = await fetch(`${origin}/api/v1${path}`, { ...init, headers: { 'content-type': 'application/json', authorization: `Bearer ${tok}`, ...(init.headers ?? {}) } });
  if (!r.ok) throw new Error(`${init.method ?? 'GET'} ${path} → HTTP ${r.status} ${(await r.text()).slice(0, 200)}`);
  return r.status === 204 ? null : r.json();
};
const api = call(token);
const admin = call(adminToken);
const PROFILE = { id: 'fake', name: 'Fake model', base_url: `http://127.0.0.1:${modelPort}/v1`, model: 'fake', api_key: '', vision: true, local: true, enabled: true, min_role: 'contourer', temperature: 0, timeout_s: 60, extra: {} };
const settings = (patch = {}) => admin('/settings/agent', { method: 'PUT', body: JSON.stringify({ enabled: true, profiles: [PROFILE], ...patch }) });
await settings();

// ── Chrome ───────────────────────────────────────────────────────────────
const profileDir = mkdtempSync(join(tmpdir(), 'rtgaia-agent-'));
const proc = spawn(chrome, ['--headless=new', '--no-sandbox', '--password-store=basic', '--disable-gpu', '--hide-scrollbars', '--window-size=1600,1000', `--remote-debugging-port=${port}`, `--user-data-dir=${profileDir}`, 'about:blank'], { stdio: 'ignore' });
process.on('exit', () => {
  try {
    proc.kill('SIGKILL');
  } catch {
    /* already gone */
  }
});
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
  await shot('agent-failed.png').catch(() => undefined);
  throw new Error(`等不到：${what}`);
};
const button = (text, scope = 'document') => `[...${scope}.querySelectorAll('button')].find((b) => b.textContent.trim() === ${JSON.stringify(text)})`;
const clickButton = async (text, scope) => {
  // 面板的設定是非同步載入的：等按鈕可以按（最多 10 秒）
  await waitFor(`(() => { const b = ${button(text, scope)}; return !!b && !b.disabled; })()`, `「${text}」可以按`, 10000).catch(() => undefined);
  if (!(await evaluate(`(() => { const b = ${button(text, scope)}; if (!b || b.disabled) return false; b.click(); return true; })()`))) {
    await shot('agent-failed.png').catch(() => undefined);
    const diag = await evaluate(`(() => { const t = document.querySelector('.agent-start textarea'); const k = t && Object.keys(t).find((x) => x.startsWith('__reactProps')); const b = [...document.querySelectorAll('.agent-start button')].map((x) => ({ text: x.textContent.trim(), disabled: x.disabled })); return JSON.stringify({ dom: t?.value?.slice(0, 10), react: k ? t[k].value?.slice(0, 10) : null, b }); })()`).catch(() => '');
    throw new Error(`按不到「${text}」：${diag} ${(await panelText().catch(() => '')).slice(0, 200)}`);
  }
};
const setValue = (selector, value) =>
  evaluate(`(() => { const el = document.querySelector(${JSON.stringify(selector)}); const proto = el instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype; Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, ${JSON.stringify(value)}); el.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
const panelText = () => evaluate(`document.querySelector('.agent-panel')?.innerText ?? ''`);

leave = async () => {
  await send('Page.navigate', { url: 'about:blank' }).catch(() => undefined);
  await sleep(1500);
};
process.on('uncaughtException', async (err) => {
  console.error(err);
  await leave();
  process.exit(1);
});
await send('Runtime.enable');
await send('Page.enable');
await send('Emulation.setDeviceMetricsOverride', { width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false });
await send('Page.addScriptToEvaluateOnNewDocument', { source: "try { localStorage.setItem('rtgaia.lang', 'zh-TW'); localStorage.setItem('rtgaia.tour.v1', 'done'); localStorage.setItem('rtgaia.layout.current.v1', '1+3'); localStorage.removeItem('rtgaia.layout.trees.v1'); } catch {}" });
await api('/auth/me/preferences', { method: 'PUT', body: JSON.stringify({ 'rtgaia.lang': 'zh-TW' }) });

// 1. 管理頁
await send('Network.setCookie', { name: 'rtgaia_session', value: adminToken, url: origin, httpOnly: true });
await send('Page.navigate', { url: `${origin}/#/admin/agent` });
await waitFor(`document.querySelector('.agent-settings')?.innerText.includes('Fake model')`, '管理頁 Agent 分頁', 60000);
await waitFor(`[...document.querySelectorAll('.agent-settings input[type=password]')].every((i) => i.value === '' || i.value === '••••••')`, '金鑰遮罩', 5000);
await shot('agent-admin.png');
step('管理頁「Agent」分頁：模型連線、功能群、危險操作、預算');

// 2. 開病例
await send('Network.setCookie', { name: 'rtgaia_session', value: token, url: origin, httpOnly: true });
const rowWith = (kind, text) => `[...document.querySelectorAll('.catalog-tree tr[data-kind="${kind}"]')].find((r) => r.textContent.includes(${JSON.stringify(text)}))`;
await send('Page.navigate', { url: `${origin}/?as=user#/library` }); // 整頁重新載入（只換 hash 不會重讀登入的人）
await waitFor(`!!${rowWith('patient', patient)}`, `資料頁有 ${patient}`, 60000);
await evaluate(`${button('清空')}?.click(); true`);
await setValue('input[placeholder^="搜尋病歷號"]', patient);
await waitFor(`!!${rowWith('image', study)}`, `影像 ${study}`, 30000);
await evaluate(`(() => { const c = ${rowWith('image', study)}.querySelector('input[type=checkbox]'); if (!c.checked) c.click(); return true; })()`);
await waitFor(`document.querySelector('.selection-summary')?.textContent.includes('主要影像')`, '選取有主要影像', 20000);
await evaluate(`[...document.querySelectorAll('button.primary')].find((b) => b.textContent.trim() === '開啟').click(); true`);
await waitFor(`location.hash.includes('viewer') && document.querySelectorAll('.viewport-cell canvas').length >= 1`, '病例開起來', 180000);
await waitFor(`!document.querySelector('.mask-loading')`, '結構載入完', 180000);
await sleep(1500);
const cur = await api('/sessions/current');
const studyId = cur.studyId;
const caseId = cur.caseId;
// 上一次留下的 *_AI（與拿掉尾巴的）先清掉
for (const s of await api(`/studies/${encodeURIComponent(studyId)}/structures`)) {
  if (s.agent) await api(`/structures/${encodeURIComponent(s.structure_id)}`, { method: 'DELETE' }).catch(() => undefined);
}
step(`開 ${patient} ${study}`);

// 3. 副駕駛一輪
const agentToggle = `[...document.querySelectorAll('.agent-toggle button')][0]`;
await waitFor(`!!${agentToggle}`, '工具列 Agent 開關', 10000);
await evaluate(`${agentToggle}.click(); true`);
await waitFor(`!!document.querySelector('.agent-panel .agent-start')`, 'Agent 面板', 10000);
await setValue('.agent-start textarea', '男性，左下葉鱗癌約 3 cm。請把這個放療計畫需要的目標與危及器官 ROI 都圈出來。');
await clickButton('開始', `document.querySelector('.agent-start')`);
await waitFor(`!!document.querySelector('.agent-approve')`, '清單停下來等人', 60000);
const approveText = await evaluate(`[...document.querySelectorAll('.agent-approve input:not([type=checkbox])')].map((i) => i.value).join(' ')`);
if (!/Heart/.test(approveText) || !/GTVp/.test(approveText)) throw new Error(`清單不對：${approveText}`);
await shot('agent-approve.png');
await clickButton('開始圈');
step('副駕駛：Agent 列清單（Heart、GTVp；PTV 推得）、停下來等人按「開始圈」');
await waitFor(`!!document.querySelector('.agent-current img.agent-shot')`, '面板顯示 Agent 看到的圖', 120000);
await shot('agent-drawing.png');
await waitFor(`!!document.querySelector('.agent-review')`, '審閱表', 300000);
await shot('agent-review.png');
const structures = await api(`/studies/${encodeURIComponent(studyId)}/structures`);
const ai = structures.filter((s) => s.agent);
const names = ai.map((s) => s.name).sort();
if (names.join() !== 'GTVp_AI,Heart_AI,PTV_AI') throw new Error(`Agent 畫的結構不對：${names.join()}`);
if (!ai.every((s) => s.agent.run_id && s.agent.label === 'Fake model')) throw new Error('結構缺 agent 標記');
const heart = ai.find((s) => s.name === 'Heart_AI');
if (!(heart.volume_cc > 0)) throw new Error(`Heart_AI 是空的（${heart.volume_cc} cc）`);
const gtv = ai.find((s) => s.name === 'GTVp_AI');
const ptv = ai.find((s) => s.name === 'PTV_AI');
if (!(ptv.volume_cc > gtv.volume_cc)) throw new Error(`PTV_AI ${ptv.volume_cc} cc 沒有比 GTVp_AI ${gtv.volume_cc} cc 大`);
const reviewText = await evaluate(`document.querySelector('.agent-review').innerText`);
if (!/GTVp/.test(reviewText) || !/確認/.test(reviewText)) throw new Error('審閱表沒有目標的「確認」');
if (!/PTV/.test(reviewText) || !/GTVp, expand 5 mm/.test(reviewText)) throw new Error('審閱表沒有 PTV 的配方');
const badges = await evaluate(`[...document.querySelectorAll('.structure-ai-badge')].length`);
if (badges < 2) throw new Error(`結構清單的 AI 徽章 ${badges} 個`);
// 模型收到的步驟圖：有刻度外框（白邊）
const firstImage = model.stepImages[0] ?? '';
if (!firstImage.startsWith('data:image/png;base64,')) throw new Error('步驟圖不是 PNG');
const ruler = await evaluate(`(async () => { const img = new Image(); img.src = ${JSON.stringify(firstImage)}; await img.decode(); const c = document.createElement('canvas'); c.width = img.width; c.height = img.height; const g = c.getContext('2d'); g.drawImage(img, 0, 0); const px = g.getImageData(5, Math.floor(img.height / 2), 1, 1).data; return { w: img.width, h: img.height, white: px[0] > 240 && px[1] > 240 && px[2] > 240 }; })()`);
if (!ruler.white) throw new Error('步驟圖沒有刻度外框');
if (outDir) writeFileSync(join(outDir, 'agent-step-image.png'), Buffer.from(firstImage.split(',')[1], 'base64'));
const runs = (await api(`/agent/runs?case_id=${encodeURIComponent(caseId)}`)).items;
const run = runs[0];
if (run.status !== 'done') throw new Error(`執行狀態 ${run.status}`);
const detail = await api(`/agent/runs/${run.run_id}`);
const kinds = new Set(detail.steps.map((s) => s.kind));
for (const k of ['plan', 'overview', 'locate', 'aim', 'step', 'report']) if (!kinds.has(k)) throw new Error(`執行紀錄沒有 ${k}`);
if (!detail.steps.some((s) => s.kind === 'step' && s.has_image)) throw new Error('步驟沒有圖');
// 自動圈選模型（nnU-Net plugin）啟用時，它涵蓋的 Heart 由模型畫（不經瞄準）；沒啟用就跟 GTVp 一樣用 nnInteractive 畫
const heartByModel = detail.steps.some((s) => s.kind === 'step' && s.payload.action === 'model' && s.payload.roi === 'Heart');
// 每一下執行前，模型看過伺服器畫的三面圖並確認
if (model.aimImages.length < (heartByModel ? 1 : 2) || !model.aimImages[0].startsWith('data:image/png;base64,')) throw new Error(`瞄準的三面圖 ${model.aimImages.length} 張`);
if (!detail.steps.some((s) => s.kind === 'aim' && s.has_image && s.payload.confirm === true)) throw new Error('執行紀錄沒有確認過的瞄準');
if (outDir) writeFileSync(join(outDir, 'agent-aim-image.png'), Buffer.from(model.aimImages[0].split(',')[1], 'base64'));
step(`圈完：${names.join('、')}（Heart ${heart.volume_cc} cc${heartByModel ? '，由自動圈選模型畫' : ''}；PTV ${ptv.volume_cc} cc ← GTVp ${gtv.volume_cc} cc 外擴 5 mm）、AI 徽章 ${badges} 個、刻度圖 ${ruler.w}×${ruler.h}、瞄準三面圖 ${model.aimImages.length} 張、紀錄 ${detail.steps.length} 步、狀態完成`);

// 稽核：經 agent 的寫入記 via
const audit = await admin('/audit?limit=200').catch(() => null);
const auditItems = Array.isArray(audit) ? audit : (audit?.items ?? audit?.events ?? []);
if (auditItems.length && !auditItems.some((e) => e.detail?.via === 'agent:Fake model')) throw new Error('稽核沒有 via');
step('稽核記下 via: agent:Fake model');

// 4. 審閱：接受 Heart（拿掉 _AI）、刪除 GTVp
const reviewRow = (name) => `[...document.querySelectorAll('.agent-review-list li')].find((r) => r.querySelector('.agent-review-head strong')?.innerText.includes(${JSON.stringify(name)}))`;
await evaluate(`[...(${reviewRow('Heart')}).querySelectorAll('button')].find((b) => b.textContent.trim() === '接受').click(); true`);
await waitFor(`(${reviewRow('Heart')})?.innerText.includes('已接受')`, 'Heart 已接受', 20000);
await evaluate(`[...(${reviewRow('GTVp')}).querySelectorAll('button')].find((b) => b.textContent.trim() === '刪除').click(); true`);
await waitFor(`(${reviewRow('GTVp')})?.innerText.includes('已刪除')`, 'GTVp 已刪除', 20000);
await evaluate(`[...(${reviewRow('PTV')}).querySelectorAll('button')].find((b) => b.textContent.trim() === '刪除').click(); true`);
await waitFor(`(${reviewRow('PTV')})?.innerText.includes('已刪除')`, 'PTV 已刪除', 20000);
const after = await api(`/studies/${encodeURIComponent(studyId)}/structures`);
if (!after.some((s) => s.name === 'Heart' && s.agent)) throw new Error('接受後名稱沒拿掉 _AI');
if (after.some((s) => s.name === 'GTVp_AI')) throw new Error('GTVp_AI 沒刪掉');
await sleep(800);
const decided = (await api(`/agent/runs/${run.run_id}`)).run;
if (decided.stats?.review?.[heart.structure_id] !== 'accepted') throw new Error('接受沒記下');
step('審閱表：接受 Heart（名稱拿掉 _AI）、刪除 GTVp、PTV');

// 5. 副駕駛圈的時候：人點影像 → 暫停；繼續；停止（審閱表下面的「開始新的執行」）
await evaluate(`(() => { const d = document.querySelector('.agent-new-run'); if (d) d.open = true; return true; })()`);
const sliceBefore = await evaluate(`document.querySelector('.agent-panel') ? 1 : 0`);
if (!sliceBefore) throw new Error('面板不見了');
await evaluate(`(() => { const r = [...document.querySelectorAll('.agent-start input[type=radio]')]; r[0].click(); return true; })()`);
await setValue('.agent-start textarea', '只圈危及器官（OAR）。');
let release = null;
await clickButton('開始', `document.querySelector('.agent-start')`);
await waitFor(`!!${button('開始圈')}`, '清單等人確認', 60000);
model.pauseHook = () => new Promise((r) => (release = r)); // 讓模型卡住，好在執行中點影像
await clickButton('開始圈');
await waitFor(`(() => { const b = ${button('⏸ 暫停')}; return !!b && !b.disabled; })()`, '開始圈', 30000);
const cell = await evaluate(`(() => { const r = document.querySelector('.viewport-canvas-host').getBoundingClientRect(); return { x: r.x + r.width / 2, y: r.y + r.height / 2 }; })()`);
await send('Input.dispatchMouseEvent', { type: 'mouseMoved', x: cell.x, y: cell.y });
await send('Input.dispatchMouseEvent', { type: 'mousePressed', x: cell.x, y: cell.y, button: 'left', buttons: 1, clickCount: 1 });
await send('Input.dispatchMouseEvent', { type: 'mouseReleased', x: cell.x, y: cell.y, button: 'left', buttons: 0, clickCount: 1 });
await waitFor(`document.querySelector('.agent-paused')?.innerText.includes('你動了畫面')`, '人點影像 → 暫停', 10000);
await shot('agent-paused.png');
model.pauseHook = null;
release?.();
await clickButton('▶ 繼續');
await waitFor(`!!${button('⏸ 暫停')}`, '繼續', 10000);
// 鍵盤換片（焦點在影像格上）也算人動了畫面
await evaluate(`document.querySelector('.viewport')?.focus(); true`);
await send('Input.dispatchKeyEvent', { type: 'keyDown', key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40 });
await send('Input.dispatchKeyEvent', { type: 'keyUp', key: 'ArrowDown', code: 'ArrowDown', windowsVirtualKeyCode: 40 });
await waitFor(`document.querySelector('.agent-paused')?.innerText.includes('你動了畫面')`, '鍵盤換片 → 暫停', 10000);
await clickButton('▶ 繼續');
await waitFor(`!!${button('⏸ 暫停')}`, '繼續', 10000);
await clickButton('■ 停止');
await waitFor(`!document.querySelector('.agent-controls')`, '停止', 120000);
const stoppedRun = (await api(`/agent/runs?case_id=${encodeURIComponent(caseId)}`)).items[0];
if (stoppedRun.status !== 'stopped') throw new Error(`停止後狀態 ${stoppedRun.status}`);
step('副駕駛：人點影像、鍵盤換片都會暫停、按繼續接著做、停止 → 狀態停止');

// 6. 權限：plugins 每次要人確認 → 面板問
await settings({ permissions: { plugins: 'confirm' } });
await evaluate(`(() => { const r = [...document.querySelectorAll('.agent-start input[type=radio]')]; r[0].click(); return true; })()`);
await setValue('.agent-start textarea', '只圈脾臟。');
model.byRoi.clear();
await clickButton('開始', `document.querySelector('.agent-start')`);
await waitFor(`!!${button('開始圈')}`, '清單等人確認', 60000);
await clickButton('開始圈');
await waitFor(`!!document.querySelector('.agent-confirm')`, '面板問要不要允許', 120000);
const confirmText = await evaluate(`document.querySelector('.agent-confirm').innerText`);
// 第一個 plugins 群組的指令：模型啟用時是自動圈選模型（Heart），沒啟用時是 nnInteractive
if (!/nnInteractive|自動圈選模型/.test(confirmText)) throw new Error(`確認框不對：${confirmText}`);
await shot('agent-confirm.png');
await clickButton('這次執行都允許');
await waitFor(`!document.querySelector('.agent-controls')`, '確認後做完', 300000);
await settings();
step('權限：plugins「每次要人確認」→ 面板問、允許後做完');

// 6a. 復原這次執行：「過去的執行」打開最新那一次 → 復原 → 它畫的結構刪掉、紀錄記下
const lastRun = (await api(`/agent/runs?case_id=${encodeURIComponent(caseId)}`)).items[0];
const drawnIds = (lastRun.plan ?? []).map((p) => p.structure_id).filter(Boolean);
const present = () => api(`/studies/${encodeURIComponent(studyId)}/structures`).then((xs) => xs.filter((x) => drawnIds.includes(x.structure_id)));
if (drawnIds.length === 0 || (await present()).length !== drawnIds.length) throw new Error('最新那次執行沒有畫出結構可以復原');
await evaluate(`document.querySelector('.agent-history li button.linkish')?.click(); true`);
await clickButton('復原這次 Agent 做的事');
await waitFor(`!!document.querySelector('.confirm-dialog')`, '復原的確認框', 5000);
await clickButton('復原', `document.querySelector('.confirm-dialog')`);
await waitFor(`!!document.querySelector('.agent-reverted')`, '復原完成', 20000);
if ((await present()).length) throw new Error('復原後它畫的結構還在');
const revertedRun = (await api(`/agent/runs/${lastRun.run_id}`)).run;
if (revertedRun.stats?.reverted?.deleted?.length !== drawnIds.length) throw new Error(`復原沒記下：${JSON.stringify(revertedRun.stats?.reverted)}`);
await shot('agent-revert.png');
step(`「過去的執行」→ 復原這次 Agent 做的事：${revertedRun.stats.reverted.deleted.join('、')} 刪掉、紀錄記下誰在何時復原`);

// 6b. 對話：模型用指令看狀態再回話；對話結束
await evaluate(`(() => { const d = document.querySelector('.agent-new-run'); if (d) d.open = true; const r = [...document.querySelectorAll('.agent-start input[type=radio]')]; r[1].click(); return true; })()`);
await setValue('.agent-start textarea', '這個病例有幾個結構？');
await clickButton('開始對話', `document.querySelector('.agent-start')`);
await waitFor(`[...document.querySelectorAll('.agent-chat li[data-role=agent]')].some((li) => /結構 [0-9]+ 個/.test(li.innerText))`, '對話：Agent 看過狀態再回話', 60000);
const toolLine = await evaluate(`[...document.querySelectorAll('.agent-chat li[data-role=tool]')].map((li) => li.innerText).join(' ')`);
if (!toolLine.includes('viewer.state')) throw new Error(`對話沒有用指令：${toolLine}`);
await shot('agent-chat.png');
await clickButton('結束對話');
await waitFor(`!document.querySelector('.agent-controls')`, '對話結束', 20000);
step('對話：Agent 用 viewer.state 看過再回答、結束對話');

// 7. 帳號選單的 Agent 金鑰（帳號模式才有使用者徽章）
const hasBadge = await evaluate(`!!${button('Agent 金鑰')}`);
if (hasBadge) {
  await clickButton('Agent 金鑰');
  await waitFor(`!!document.querySelector('.agent-tokens')`, 'Agent 金鑰對話框', 10000);
  await setValue('.agent-tokens input[data-autofocus]', 'verify');
  await clickButton('建立', `document.querySelector('.agent-tokens')`);
  await waitFor(`document.querySelector('.agent-tokens')?.innerText.includes('rta_')`, '新金鑰只顯示一次', 10000);
  await shot('agent-tokens.png');
  const key = await evaluate(`document.querySelector('.agent-tokens code').innerText.trim()`);
  const me = await (await fetch(`${origin}/api/v1/auth/me`, { headers: { authorization: `Bearer ${key}` } })).json();
  if (me.via !== 'agent:verify') throw new Error(`金鑰當身分：${JSON.stringify(me)}`);
  await clickButton('撤銷', `document.querySelector('.agent-tokens')`);
  await sleep(500);
  await clickButton('關閉', `document.querySelector('.agent-tokens')`);
  step('帳號選單：建 Agent 金鑰、用它當身分（via agent:verify）、撤銷');
}

// 8. 自動駕駛（Agent 專用通道）：外部 agent 經 MCP 做，面板看進度、暫停、停止、復原
{
  const key = (await api('/agent/tokens', { method: 'POST', body: JSON.stringify({ label: 'verify-mcp', days: 1 }) })).token;
  const root = new URL('..', import.meta.url).pathname;
  const mcp = spawn('python3', [join(root, 'scripts/rtgaia-mcp.py')], {
    env: { ...process.env, RTGAIA_URL: origin, RTGAIA_AGENT_KEY: key, RTGAIA_LANG: 'zh-TW' },
    stdio: ['pipe', 'pipe', 'inherit'],
  });
  let buffer = '';
  const waiting = [];
  mcp.stdout.on('data', (d) => {
    buffer += String(d);
    let i;
    while ((i = buffer.indexOf('\n')) >= 0) {
      const line = buffer.slice(0, i);
      buffer = buffer.slice(i + 1);
      waiting.shift()?.(JSON.parse(line));
    }
  });
  let rpcId = 0;
  const rpc = (method, params) =>
    new Promise((resolve) => {
      waiting.push(resolve);
      mcp.stdin.write(JSON.stringify({ jsonrpc: '2.0', id: (rpcId += 1), method, params }) + '\n');
    });
  /** 呼叫一個工具 → `{ok, body, image}`（body 是文字那段的 JSON）。 */
  const tool = async (name, args = {}) => {
    const r = (await rpc('tools/call', { name, arguments: args })).result;
    const textPart = r.content.find((c) => c.type === 'text');
    return { ok: !r.isError, body: JSON.parse(textPart.text), image: r.content.some((c) => c.type === 'image') };
  };
  await rpc('initialize', { protocolVersion: '2025-06-18' });
  const begun = await tool('start_run', { case_id: caseId, summary: '只圈心臟（MCP 驗證）', model: 'verify' });
  if (!begun.ok) throw new Error(`start_run：${JSON.stringify(begun.body)}`);
  const runId = begun.body.result.run_id;
  const over = await tool('overview', {});
  if (!over.ok || !over.image) throw new Error('overview 沒有圖');
  const middle = Math.round(over.body.slices / 2);
  const made = await tool('create_structure', { name: 'Heart_MCP_AI' });
  const sid = made.body.result.structure_id;
  // 人的畫面上這個結構顏色的像素：點之前當基準，點了要變多、復原後要回到基準（輪廓不能留在畫面上）
  const rgb = (await api(`/studies/${encodeURIComponent(studyId)}/structures`)).find((x) => x.structure_id === sid).color_rgb;
  const outlinePixels = `(() => { let n = 0; for (const c of document.querySelectorAll('.viewport-cell canvas')) { const g = c.width && c.height ? c.getContext('2d') : null; if (!g) continue; const d = g.getImageData(0, 0, c.width, c.height).data; for (let i = 0; i < d.length; i += 4) if (d[i + 3] > 0 && Math.abs(d[i] - ${rgb[0]}) < 40 && Math.abs(d[i + 1] - ${rgb[1]}) < 40 && Math.abs(d[i + 2] - ${rgb[2]}) < 40) n += 1; } return n; })()`;
  const baseline = await evaluate(outlinePixels);
  const seen = await tool('view', { slice: middle, structure_id: sid });
  if (!seen.ok || !seen.image) throw new Error('view 沒有圖');
  // 先瞄準（三面圖＋落點檢查）、說三個面看到什麼，再執行
  const see = { axial: 'target', coronal: 'target', sagittal: 'target' };
  // 被擋下（落在病例原有的結構裡）→ 換個地方再瞄，跟真的 agent 一樣
  let aimed = null;
  for (const [dx, dy] of [[0, 0], ...MOVES]) {
    aimed = await tool('aim', { structure_id: sid, slice: middle, x: 500 + dx, y: 500 + dy, why: 'verify' });
    if (!aimed.ok || !aimed.image) throw new Error(`aim：${JSON.stringify(aimed.body).slice(0, 400)}`);
    if (aimed.body.aim_id) break;
  }
  if (!aimed.body.aim_id) throw new Error(`每個地方都被擋下：${JSON.stringify(aimed.body.blocks)}`);
  const pointed = await tool('prompt', { aim_id: aimed.body.aim_id, see });
  if (!pointed.ok || !pointed.image) throw new Error(`prompt：${JSON.stringify(pointed.body).slice(0, 400)}`);
  step(`MCP：開執行、總覽、建結構、看圖、瞄準（三面圖 ${aimed.body.panels.map((p) => `${p.plane} ${p.slice}`).join('、')}）、執行 nnInteractive（${pointed.body.volume_cc} cc）`);
  // 再點一下、退回 → 回到第一下之後的體積
  const again = await tool('aim', { structure_id: sid, plane: 'coronal', slice: aimed.body.slices.coronal, x: aimed.body.panels[1].x + 20, y: aimed.body.panels[1].y, why: 'verify undo' });
  if (!again.body.aim_id) throw new Error(`第二次瞄準被擋：${JSON.stringify(again.body.blocks)}`);
  const second = await tool('prompt', { aim_id: again.body.aim_id, see });
  const undone = await tool('undo', { structure_id: sid });
  if (!second.ok || !undone.ok || JSON.stringify(undone.body.undone) !== '[2]' || undone.body.volume_cc !== pointed.body.volume_cc) {
    throw new Error(`退回：${JSON.stringify(undone.body)}`);
  }
  step(`MCP：冠狀面再點一下（${second.body.volume_cc} cc）、退回 → ${undone.body.volume_cc} cc`);
  const live = `[...document.querySelectorAll('.agent-history > ul > li')].find((li) => li.innerText.includes('外部（MCP）') && li.querySelector('.agent-channel-controls'))`;
  await waitFor(`!!(${live})`, '面板的過去的執行自動打開外部執行', 30000);
  await waitFor(`document.body.innerText.includes('Heart_MCP_AI')`, '結構清單有 Heart_MCP_AI', 15000);
  await waitFor(`${outlinePixels} > ${baseline + 30}`, '人的畫面上畫出 Heart_MCP_AI 的輪廓', 15000);
  await shot('agent-mcp.png');
  await clickButton('❚❚ 暫停', `(${live})`);
  await waitFor(`!!${button('▶ 繼續', `(${live})`)}`, '面板顯示暫停（出現繼續）', 10000);
  const paused = await tool('view', { slice: middle });
  if (paused.ok || !paused.body.paused) throw new Error(`暫停中還能呼叫：${JSON.stringify(paused.body)}`);
  await clickButton('▶ 繼續', `(${live})`);
  await waitFor(`!!${button('❚❚ 暫停', `(${live})`)}`, '繼續了', 10000);
  if (!(await tool('view', { slice: middle })).ok) throw new Error('繼續之後不能呼叫');
  await clickButton('■ 停止', `(${live})`);
  await sleep(1000);
  const ended = await tool('view', { slice: middle });
  if (ended.ok || !ended.body.run_ended) throw new Error(`停止之後還能呼叫：${JSON.stringify(ended.body)}`);
  step('面板：外部執行自動打開；暫停 → 它的呼叫說暫停中；繼續；停止 → 它被告知結束');
  const runItem = `[...document.querySelectorAll('.agent-history > ul > li')].find((li) => li.querySelector('.agent-run-detail') && li.innerText.includes('外部（MCP）'))`;
  const undoButton = `[...(${runItem})?.querySelectorAll('button') ?? []].find((b) => b.textContent.includes('復原這次 Agent 做的事'))`;
  await waitFor(`!!(${undoButton})`, '有復原按鈕', 15000);
  await evaluate(`(${undoButton}).click(); true`);
  await waitFor(`!!document.querySelector('.confirm-dialog')`, '確認視窗', 5000);
  await evaluate(`[...document.querySelectorAll('.confirm-dialog button')].find((b) => b.textContent.trim() === '復原').click(); true`);
  await waitFor(`!!(${runItem})?.querySelector('.agent-reverted')`, '復原完成', 30000);
  if ((await api(`/studies/${encodeURIComponent(studyId)}/structures`)).some((x) => x.name === 'Heart_MCP_AI')) throw new Error('復原後 Heart_MCP_AI 還在');
  // 不碰畫面：推來的「移除圖層」自己就要讓輪廓消失（以前要等人捲動才重畫）
  await waitFor(`${outlinePixels} <= ${baseline + 5}`, '復原後畫面上的 Heart_MCP_AI 輪廓消失', 5000);
  await shot('agent-mcp-reverted.png');
  const steps = (await api(`/agent/runs/${runId}/steps`)).items;
  if (!steps.some((x) => x.kind === 'act') || !steps.some((x) => x.kind === 'aim' && x.has_image) || !steps.some((x) => x.payload.action === 'undo')) {
    throw new Error('通道執行的步驟（瞄準、執行、退回）沒記下');
  }
  step(`通道執行：${steps.length} 步記下來；復原 → Heart_MCP_AI 刪掉`);
  mcp.stdin.end();
}

// 9. 手機：分頁列有 Agent；面板看得到過去的執行、不能在手機上開始
await send('Emulation.setDeviceMetricsOverride', { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
await send('Emulation.setTouchEmulationEnabled', { enabled: true, maxTouchPoints: 5 });
await send('Page.navigate', { url: `${origin}/?phone=1#/viewer` });
await waitFor(`!!document.querySelector('.phone-tabbar button[data-tab="agent"]')`, '手機分頁列有 Agent', 120000);
await waitFor(`!document.querySelector('.mask-loading')`, '手機上結構載入完', 120000);
await evaluate(`document.querySelector('.phone-tabbar button[data-tab="agent"]').click(); true`);
await waitFor(`!!document.querySelector('.phone-sheet .agent-panel .agent-history')`, '手機的 Agent 抽屜有過去的執行', 20000);
const phoneStart = await evaluate(`({ form: !!document.querySelector('.phone-sheet .agent-start'), note: document.querySelector('.phone-sheet .agent-panel')?.innerText.includes('手機上只能看進度與審閱') })`);
if (phoneStart.form || !phoneStart.note) throw new Error(`手機上不該能開始：${JSON.stringify(phoneStart)}`);
await shot('agent-phone.png');
step('手機：分頁列有 Agent、看得到過去的執行、開始要在電腦或平板上');

const fatal = errors.filter((e) => !/ResizeObserver/.test(e));
if (fatal.length) throw new Error(`頁面例外：${fatal.join(' | ').slice(0, 500)}`);
console.log(`全部通過（假模型收到 ${model.requests} 次呼叫）`);
await leave();
server.close();
ws.close();
proc.kill('SIGKILL');
process.exit(0);
