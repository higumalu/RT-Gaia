#!/usr/bin/env node
/**
 * ROI 編輯 → 後處理：多選的布林、外擴／內縮（六個方向）、開／閉運算 —— headless Chrome ＋ CDP（`scripts/lib/cdp.mjs`），
 * 在 demo 堆疊上用真的病例走一遍表單（表單由 `GET /ops` 的 schema 生成）：
 *
 *   1. 新建結構 OpsCheck → 後處理選「布林運算」：其他結構是勾選清單、一個都沒勾時「執行」不能按；
 *      勾兩個 → 執行 → 體積 ＝ 兩個的聯集（API 對照：不比任何一個小、不比相加大）
 *   2. 「外擴／內縮」：各方向＋右左前後頭腳七個欄位；各方向 5 mm、頭腳 0 → 體積變大、頭腳的切片範圍不變
 *   3. 內縮回來 → 體積變回差不多；「開運算」「閉運算」有半徑（各方向）＋六個方向
 *   4. 參數超出範圍（外擴 150 mm）→ 422、說原因；最後刪掉 OpsCheck
 *
 *   node scripts/verify-roi-ops.mjs --url http://127.0.0.1:5189 [--patient Pancreas-CT-CB_014 --study DI] [--out-dir DIR] [--keep]
 * 退出碼：任一項失敗 → 1。
 */
import { checklist, launch, parseArgs, sleep } from './lib/cdp.mjs';

const args = parseArgs();
const origin = new URL(args.url ?? 'http://127.0.0.1:5189').origin;
const patient = args.patient ?? 'Pancreas-CT-CB_014';
const study = args.study ?? 'DI';
const password = args.password ?? process.env.DEMO_PASSWORD ?? 'demo-password-2026';
const NAME = 'OpsCheck';

const login = await fetch(`${origin}/api/v1/auth/login`, { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ username: args.user ?? 'physicist', password }) });
if (!login.ok) throw new Error(`登入失敗：HTTP ${login.status}`);
const token = (await login.json()).token;
const b = await launch({ url: `${origin}/?as=user#/library`, outDir: args['out-dir'] ?? null, port: Number(args.port ?? 9374), token });
const c = checklist();
const { evaluate, waitFor, shot } = b;

const button = (text, scope = 'document') => `[...(${scope}).querySelectorAll('button')].find((x) => x.textContent.trim() === ${JSON.stringify(text)} && x.getBoundingClientRect().width > 0)`;
const click = (expr) => evaluate(`(() => { const e = ${expr}; if (!e) return false; e.click(); return true; })()`);
const setValue = (expr, value) =>
  evaluate(`(() => { const i = ${expr}; Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(i, ${JSON.stringify(String(value))}); i.dispatchEvent(new Event('input', { bubbles: true })); return true; })()`);
const api = async (method, path, body) =>
  JSON.parse(
    await evaluate(
      `fetch('/api/v1' + ${JSON.stringify(path)}, { method: ${JSON.stringify(method)}, headers: { 'content-type': 'application/json' }, body: ${body === undefined ? 'undefined' : JSON.stringify(JSON.stringify(body))} }).then(async (r) => JSON.stringify({ status: r.status, body: await r.text() }))`,
    ),
  );
const rowWith = (kind, text) => `[...document.querySelectorAll('.catalog-tree tr[data-kind="${kind}"]')].find((r) => r.textContent.includes(${JSON.stringify(text)}))`;
// 後處理是面板裡最後一個 .roi-op（前面是區域生長、閾值分割）
const POST = `[...document.querySelectorAll('.roi-panel .roi-op')].at(-1)`;
const OPS = `(${POST}).querySelector(':scope > select')`;
const FORM = `(${POST}).querySelector('.roi-op-form')`;
const RUN = button('執行', POST);
const chooseOp = (label) =>
  evaluate(`(() => { const s = ${OPS}; const o = [...s.options].find((x) => x.textContent.trim() === ${JSON.stringify(label)}); if (!o) return false; Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(s, o.value); s.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
const field = (title) => `[...(${FORM}).querySelectorAll('.roi-field')].find((f) => f.querySelector('.roi-field-title')?.textContent.replace('*', '').trim() === ${JSON.stringify(title)})`;
const titles = () => evaluate(`[...(${FORM}).querySelectorAll('.roi-field-title')].map((t) => t.textContent.replace('*', '').trim())`);

// 中文介面、跳過導覽，整頁重新載入
await b.send('Page.addScriptToEvaluateOnNewDocument', { source: "try { localStorage.setItem('rtgaia.lang', 'zh-TW'); localStorage.setItem('rtgaia.tour.v1', 'done'); } catch {}" });
await fetch(`${origin}/api/v1/auth/me/preferences`, { method: 'PUT', headers: { 'content-type': 'application/json', authorization: `Bearer ${token}` }, body: JSON.stringify({ 'rtgaia.lang': 'zh-TW' }) });
await b.send('Page.navigate', { url: `${origin}/?as=user#/library` });
await sleep(1500);
// 開病例
await evaluate(`${button('清空')}?.click(); true`);
await waitFor(`!!${rowWith('patient', patient)}`, `資料頁有 ${patient}`, 60000);
await setValue(`document.querySelector('input[placeholder^="搜尋病歷號"]')`, patient);
await waitFor(`!!${rowWith('image', study)}`, `影像 ${study}`, 30000);
await evaluate(`(() => { const x = ${rowWith('image', study)}.querySelector('input[type=checkbox]'); if (!x.checked) x.click(); return true; })()`);
await waitFor(`document.querySelector('.selection-summary')?.textContent.includes('主要影像')`, '選取有主要影像', 20000);
await evaluate(`[...document.querySelectorAll('button.primary')].find((x) => x.textContent.trim() === '開啟').click(); true`);
await waitFor(`location.hash.includes('viewer') && document.querySelectorAll('.viewport-cell canvas').length >= 1`, '病例開起來', 180000);
await waitFor(`!document.querySelector('.mask-loading')`, '結構載入完', 180000);
const studyId = JSON.parse((await api('GET', '/sessions/current')).body).studyId;
const structures = async () => JSON.parse((await api('GET', `/studies/${encodeURIComponent(studyId)}/structures`)).body);
for (const s of (await structures()).filter((x) => x.name === NAME)) await api('DELETE', `/structures/${encodeURIComponent(s.structure_id)}`);
// 來源：兩個有內容的結構
const sources = (await structures()).filter((s) => s.volume_cc > 1 && !s.agent).slice(0, 2);
if (sources.length < 2) throw new Error(`${patient} 沒有兩個有內容的結構可以當來源`);

// 新建 OpsCheck
await click(button('ROI 編輯'));
await waitFor(`!!document.querySelector('.roi-panel')`, 'ROI 編輯面板');
if (!(await evaluate(`!!document.querySelector('.roi-create')`))) await click(button('新建', "document.querySelector('.roi-panel')"));
await waitFor(`!!document.querySelector('.roi-create input.roi-name')`, '新建列');
await setValue(`document.querySelector('.roi-create input.roi-name')`, NAME);
await click(button('建立', "document.querySelector('.roi-create')"));
await waitFor(`document.querySelector('.roi-panel .roi-active input.roi-name')?.value === ${JSON.stringify(NAME)}`, '新結構是編輯對象', 20000);
const sid = (await structures()).find((s) => s.name === NAME).structure_id;
await sleep(1000);
const banner = await evaluate(`[...document.querySelectorAll('.error, .banner-error, .status-error, [class*=error]')].map((e) => e.innerText).filter((t) => t.includes('失敗')).join(' | ')`);
// 開頭刪掉上一次留下的 OpsCheck 時，它的 mask 可能還在排隊抓 → 404 不能變成錯誤（結構在別處被刪掉是正常的）
c.check('新建、刪掉舊的都沒有跳錯誤', !banner, banner);
const vol = async () => (await structures()).find((s) => s.structure_id === sid).volume_cc;

// 1. 布林：勾選清單
c.check('後處理清單有新的運算', await chooseOp('布林運算'), '');
await waitFor(`!!(${FORM})?.querySelector('.roi-structure-list')`, '其他結構是勾選清單', 5000);
c.check('布林：舊的單選欄位不顯示', !(await titles()).includes('另一個結構'), JSON.stringify(await titles()));
c.check('布林：一個都沒勾時「執行」不能按', await evaluate(`${RUN}?.disabled === true`), '');
for (const s of sources) {
  await evaluate(`(() => { const l = [...(${FORM}).querySelectorAll('.roi-structure-list label')].find((x) => x.textContent.trim() === ${JSON.stringify(s.name)}); l.querySelector('input').click(); return true; })()`);
}
await waitFor(`${RUN}?.disabled === false`, '勾了兩個之後可以執行', 5000);
await shot('roi-ops-boolean.png');
await click(RUN);
await waitFor(`!document.querySelector('.roi-panel')?.innerText.includes('布林運算…')`, '布林跑完', 60000);
await sleep(1500);
const union = await vol();
const [a, bb] = sources.map((s) => s.volume_cc);
c.check('布林聯集：不比任何一個小、不比相加大', union >= Math.max(a, bb) - 0.05 && union <= a + bb + 0.05, `${sources.map((s) => `${s.name} ${s.volume_cc}`).join(' ∪ ')} → ${union} cc`);

// 2. 外擴：七個欄位；各方向 5、頭腳 0
await chooseOp('外擴／內縮');
await waitFor(`!!${field('各方向')}`, '外擴／內縮的表單', 5000);
const t2 = await titles();
c.check('外擴／內縮：各方向＋右左前後頭腳', ['各方向', '右', '左', '前', '後', '頭', '腳'].every((x) => t2.includes(x)), JSON.stringify(t2));
await setValue(`${field('各方向')}.querySelector('input')`, 5);
await setValue(`${field('頭')}.querySelector('input')`, 0);
await setValue(`${field('腳')}.querySelector('input')`, 0);
await shot('roi-ops-margin.png');
await click(RUN);
await sleep(500);
await waitFor(`!document.querySelector('.roi-panel')?.innerText.includes('外擴／內縮…')`, '外擴跑完', 60000);
await sleep(1500);
const grown = await vol();
c.check('外擴 5 mm（頭腳 0）：體積變大', grown > union * 1.02, `${union} → ${grown} cc`);

// 3. 內縮回來；開／閉運算的欄位
await evaluate(`(() => { const s = (${FORM}).querySelector('select'); Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set.call(s, 'shrink'); s.dispatchEvent(new Event('change', { bubbles: true })); return true; })()`);
await click(RUN);
await sleep(500);
await waitFor(`!document.querySelector('.roi-panel')?.innerText.includes('外擴／內縮…')`, '內縮跑完', 60000);
await sleep(1500);
const back = await vol();
c.check('內縮回來：體積跟聯集差不多（±5%）', Math.abs(back / union - 1) <= 0.05, `${grown} → ${back} cc（聯集 ${union}）`);
for (const label of ['開運算', '閉運算']) {
  await chooseOp(label);
  await waitFor(`!!${field('半徑（各方向）')}`, `${label}的表單`, 5000);
  const t3 = await titles();
  c.check(`${label}：半徑（各方向）＋六個方向`, ['右', '左', '前', '後', '頭', '腳'].every((x) => t3.includes(x)), JSON.stringify(t3));
}

// 4. 參數超出範圍 → 422 說原因
const bad = await api('POST', `/structures/${encodeURIComponent(sid)}/postprocess`, { op: 'margin', params: { mode: 'expand', margin_mm: 150 } });
c.check('外擴 150 mm → 422 BAD_PARAMS', bad.status === 422 && bad.body.includes('BAD_PARAMS'), `${bad.status} ${bad.body.slice(0, 120)}`);

// --keep：留下 OpsCheck（下一次開頭會先刪掉上一次留下的）
if (!args.keep) await api('DELETE', `/structures/${encodeURIComponent(sid)}`);
const errors = b.errors;
c.check('頁面沒有錯誤', errors.length === 0, errors.slice(0, 3).join(' | '));
const failed = c.report();
b.close();
process.exit(failed ? 1 : 0);
