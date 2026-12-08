/**
 * 錄 demo 影片的各幕（英文介面、只用 data/demo 的 CC BY 公開資料）。每一幕各錄一個檔，方便單獨重錄：
 *
 *   scripts/demo/stack.sh start
 *   node scripts/demo/record.mjs                         # 全部幕，依序
 *   node scripts/demo/record.mjs --scenes library,viewer  # 只錄這幾幕
 *   node scripts/demo/record.mjs --scenes contour --dry 1  # 只跑 setup 並截圖（量位置用）
 *   node scripts/demo/render.mjs                         # 接起來、燒字幕、切短片
 *   node scripts/demo/record.mjs --set validation --lang zh-TW --out .rtgaia/validation-runs/<日期>/video
 *                                                        # 劑量計算與逆向計畫的驗證情境（中文介面）
 *
 * 輸出在 .rtgaia/demo/media/raw/<幕>.mkv ＋ <幕>.cues.json（字幕時間點，相對該幕開頭）。
 * 每一幕的 setup 把畫面準備好（不錄），run 才錄；字幕用 rec.cue('…') 標。
 */
import { mkdirSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import { openScreen, login, sleep } from './lib/screen.mjs';

const args = Object.fromEntries(process.argv.slice(2).reduce((acc, a, i, arr) => (a.startsWith('--') ? [...acc, [a.slice(2), arr[i + 1]]] : acc), []));
/** `--set`：哪一組情境（預設 demo 影片的 scenes.mjs）。 */
const SCENE_SETS = { validation: './scenes-validation.mjs', physicist: './scenes-physicist.mjs', tutorial: './scenes-tutorial.mjs', techniques: './scenes-techniques.mjs', registration: './scenes-registration.mjs', nninteractive: './scenes-nninteractive.mjs' };
// `--set validation`：劑量計算與逆向計畫的驗證情境（scenes-validation.mjs，中文介面）；預設是 demo 影片
// 也可以給場景檔的路徑（`--set path/to/scenes.mjs`）
const { DEFAULT_SCENES, SCENES } = await import(SCENE_SETS[args.set] ?? (args.set?.endsWith('.mjs') ? pathToFileURL(resolve(args.set)).href : './scenes.mjs'));
/** 介面語言：`--lang zh-TW` 中文。帳號的偏好會蓋掉瀏覽器的設定，所以三個示範帳號的偏好也一起改。 */
const LANG = args.lang ?? 'en';
const FE = process.env.DEMO_FE ?? 'http://127.0.0.1:5186';
const BE = process.env.DEMO_BE ?? 'http://127.0.0.1:8096';
const OUT = args.out ?? join(process.cwd(), '.rtgaia/demo/media');
const RAW = join(OUT, 'raw');
mkdirSync(RAW, { recursive: true });

const wanted = args.scenes ? args.scenes.split(',') : DEFAULT_SCENES;
const unknown = wanted.filter((id) => !SCENES.some((s) => s.id === id));
if (unknown.length) throw new Error(`不認識的幕：${unknown.join(', ')}（有：${SCENES.map((s) => s.id).join(', ')}）`);

const token = await login(BE, process.env.DEMO_USER ?? 'physicist', process.env.DEMO_PASSWORD ?? 'demo-password-2026');
for (const user of ['admin', 'physicist', 'oncologist']) {
  const who = await login(BE, user, process.env.DEMO_PASSWORD ?? 'demo-password-2026');
  await fetch(`${BE}/api/v1/auth/me/preferences`, {
    method: 'PUT',
    headers: { cookie: `rtgaia_session=${who}`, 'content-type': 'application/json' },
    body: JSON.stringify({ 'rtgaia.lang': LANG }),
  });
}
// 虛擬螢幕預設 :99；被別的程式（例：xvfb-run 的測試）佔著時用 DEMO_DISPLAY 換一個
// WebGL 走 ANGLE＋Vulkan 用實體 GPU：Xvfb 底下 Chrome 預設沒有 WebGL2，檢視器會判成沒有 GPU（3D 格改成伺服器靜態圖）
const GPU_ARGS = ['--use-angle=vulkan', '--enable-features=Vulkan,VulkanFromANGLE,DefaultANGLEVulkan', '--ignore-gpu-blocklist'];
const s = await openScreen({ url: `${FE}/#/library`, token, chromeArgs: process.env.DEMO_NO_GPU ? [] : GPU_ARGS, localStorage: { 'rtgaia.lang': LANG }, ...(process.env.DEMO_DISPLAY ? { display: process.env.DEMO_DISPLAY } : {}) });
const ctx = { FE, BE, LANG, OUT, login: (u) => login(BE, u, process.env.DEMO_PASSWORD ?? 'demo-password-2026') };
// 有 `screen` 的幕（手機）用另一個螢幕：另一個 Xvfb display、另一個 Chrome、裝置模擬；第一次用到才開
const screens = new Map();
async function screenFor(scene) {
  if (!scene.screen) return s;
  const key = JSON.stringify(scene.screen);
  if (!screens.has(key)) {
    const who = await login(BE, scene.screen.user ?? 'physicist', process.env.DEMO_PASSWORD ?? 'demo-password-2026');
    screens.set(key, await openScreen({ url: `${FE}/#/library`, token: who, chromeArgs: GPU_ARGS, display: ':98', port: 9378, localStorage: { 'rtgaia.lang': LANG }, ...scene.screen }));
  }
  return screens.get(key);
}
try {
  for (const scene of SCENES.filter((x) => wanted.includes(x.id))) {
    console.log(`── ${scene.id}：setup`);
    const sc = await screenFor(scene);
    await scene.setup?.(sc, ctx);
    await sleep(800);
    if (args.dry) {
      // 只跑 setup、截圖（量位置用），不錄
      sc.grab(join(RAW, `${scene.id}-setup.png`));
      console.log(`   dry：${join(RAW, `${scene.id}-setup.png`)}`);
      continue;
    }
    console.log(`── ${scene.id}：錄影`);
    // mkv：中途出錯沒收尾也讀得到（mp4 少了 moov 就整個打不開）
    const rec = sc.record(join(RAW, `${scene.id}.mkv`));
    await sleep(400);
    try {
      await scene.run(sc, rec, ctx);
    } catch (err) {
      await rec.stop(join(RAW, `${scene.id}.cues.json`));
      sc.grab(join(RAW, `${scene.id}-failed.png`));
      throw err;
    }
    await sleep(600);
    const cues = await rec.stop(join(RAW, `${scene.id}.cues.json`));
    console.log(`   ${cues.filter((c) => c.text).length} 段字幕、${rec.now().toFixed(1)} s`);
  }
} finally {
  if (s.errors.length) console.error('頁面錯誤：', s.errors.slice(0, 5));
  for (const x of [s, ...screens.values()]) if (x.dialogs.length) console.error('出現過原生對話框（已自動按確定，成片要檢查）：', x.dialogs);
  for (const x of screens.values()) x.close();
  s.close();
}
process.exit(0);
