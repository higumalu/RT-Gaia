/**
 * effect 的依賴不能放 `api.commands` 或整個 `api`（原始碼守衛；沒有 jsdom）：`api` 每次 render 都是新物件，`api.commands`
 * 跟著結構、圖層、版面、模組狀態重建。逆向計畫面板讀病例資料的 effect 依賴 `api.commands`，面板自己改狀態又讓它重建，
 * 結果每秒重抓上百次、瀏覽器回「Failed to fetch」。要在 effect 裡叫指令就放 ref（`commandsRef.current = api.commands`）。
 */

import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join } from 'node:path';
import { fileURLToPath, URL } from 'node:url';

import { describe, expect, it } from 'vitest';

const ROOT = fileURLToPath(new URL('../src/react', import.meta.url));

function sources(dir: string): string[] {
  return readdirSync(dir).flatMap((name) => {
    const p = join(dir, name);
    if (statSync(p).isDirectory()) return sources(p);
    return /\.tsx?$/.test(name) ? [p] : [];
  });
}

/** `useEffect(() => { … }, [deps]);` 的依賴陣列（只看 useEffect／useLayoutEffect）。 */
function effectDeps(src: string): string[] {
  const out: string[] = [];
  const re = /use(?:Layout)?Effect\(/g;
  for (let m = re.exec(src); m; m = re.exec(src)) {
    // 從呼叫的左括號往後找配對的右括號，取最後一個 `[...]`
    let depth = 0;
    let end = -1;
    for (let i = m.index + m[0].length - 1; i < src.length; i += 1) {
      if (src[i] === '(') depth += 1;
      else if (src[i] === ')') {
        depth -= 1;
        if (depth === 0) {
          end = i;
          break;
        }
      }
    }
    if (end < 0) continue;
    const deps = /,\s*\[([^\]]*)\]\s*$/.exec(src.slice(m.index, end));
    if (deps) out.push(deps[1]!);
  }
  return out;
}

describe('effect 的依賴', () => {
  it('沒有 api.commands 或整個 api', () => {
    const bad: string[] = [];
    for (const file of sources(ROOT)) {
      for (const deps of effectDeps(readFileSync(file, 'utf8'))) {
        if (/\bapi\.commands\b/.test(deps) || /(^|[\s,])api\s*(,|$)/.test(deps)) bad.push(`${file.slice(ROOT.length + 1)}: [${deps}]`);
      }
    }
    expect(bad).toEqual([]);
  });

  it('抓得到違規的寫法', () => {
    expect(effectDeps('useEffect(() => { f(); }, [http, base, api.commands]);')).toEqual(['http, base, api.commands']);
    expect(effectDeps('useEffect(() => {\n  g(api);\n}, [follow, api]);')).toEqual(['follow, api']);
    expect(effectDeps('useEffect(() => { h(); });')).toEqual([]);
  });
});
