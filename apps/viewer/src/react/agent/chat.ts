/**
 * 自由對話：使用者說一句 → 模型回一個指令（`{"command": id, "args": {...}}`）或一段話（`{"reply": "..."}`）；
 * 指令執行的結果（截圖的話是圖）放進下一輪給它，直到它回話或用完步數。
 *
 * 跟所有模型都相容（不靠各家的 tool calling）：指令清單與參數 schema 寫在系統提示裡。歷史只留最近幾輪、圖只留最新那張
 * （小模型的 context 有限）。
 */

import { listCommands } from '../../core';
import { t } from '../../core/i18n';
import type { AgentIO, ChatContent } from './runner';
import { parseJson, text as str } from './runnerModel';

export interface ChatTurn {
  readonly role: 'user' | 'agent' | 'tool';
  readonly text: string;
  readonly image?: string | null;
  readonly command?: string;
  readonly ok?: boolean;
}

/** 一句話最多讓它做幾個指令。 */
const MAX_TOOL_STEPS = 10;
/** 送給模型的歷史留幾輪。 */
const KEEP = 14;

function systemPrompt(): string {
  const commands = listCommands()
    .map((c) => `- ${c.id}${c.write ? ' (changes data)' : ''}: ${c.description}\n  params: ${JSON.stringify(c.params)}`)
    .join('\n');
  return [
    'You are an assistant inside RT-Gaia, a radiotherapy research viewer. You act through commands on the case that is open in the viewer.',
    `Commands:\n${commands}`,
    'Each turn, reply with JSON only: either {"command": "<id>", "args": {...}, "why": "<a few words>"} to run one command, or {"reply": "<your answer to the user>"} when you are done or need to ask something. Use the same language as the user in "reply".',
    'Pictures from viewer.snapshot have a 0–1000 ruler; convert positions with viewer.point before using nninteractive.point or nninteractive.box. Check results with numbers (viewer.state volumes, structure.checks), not by looking alone.',
  ].join('\n\n');
}

function compact(result: unknown): { text: string; image: string | null } {
  if (result !== null && typeof result === 'object' && typeof (result as { image?: unknown }).image === 'string') {
    const { image, ...rest } = result as { image: string };
    return { text: JSON.stringify(rest).slice(0, 4000), image };
  }
  return { text: JSON.stringify(result ?? null).slice(0, 4000), image: null };
}

export class ChatSession {
  private turns: ChatTurn[] = [];

  constructor(
    private readonly io: AgentIO,
    private readonly onTurns: (turns: ChatTurn[]) => void,
  ) {}

  private push(turn: ChatTurn): void {
    this.turns = [...this.turns, turn];
    this.onTurns(this.turns);
  }

  private messages(): { role: 'system' | 'user'; content: ChatContent }[] {
    const recent = this.turns.slice(-KEEP);
    const lastImage = [...recent].reverse().find((x) => x.image)?.image ?? null;
    const lines = recent.map((x) => (x.role === 'user' ? `User: ${x.text}` : x.role === 'agent' ? `You: ${x.text}` : `Result of ${x.command}: ${x.text}`));
    const text = `${lines.join('\n')}\n\nWhat is your next step?`;
    const content: ChatContent = lastImage ? [{ type: 'image_url', image_url: { url: lastImage } }, { type: 'text', text }] : text;
    return [
      { role: 'system', content: systemPrompt() },
      { role: 'user', content },
    ];
  }

  async say(text: string): Promise<void> {
    this.push({ role: 'user', text });
    await this.io.log('chat', { role: 'user', text });
    for (let i = 0; i < MAX_TOOL_STEPS; i += 1) {
      await this.io.gate();
      const r = await this.io.chat(this.messages());
      const j = (parseJson(r.text) ?? {}) as { command?: unknown; args?: unknown; reply?: unknown; why?: unknown };
      if (typeof j.command === 'string') {
        const args = (j.args && typeof j.args === 'object' ? j.args : {}) as Record<string, unknown>;
        this.push({ role: 'agent', text: `${j.command} ${JSON.stringify(args)}${j.why ? ` — ${str(j.why)}` : ''}` });
        try {
          const out = compact(await this.io.exec(j.command, args));
          this.push({ role: 'tool', command: j.command, text: out.text, image: out.image, ok: true });
          await this.io.log('chat', { role: 'tool', command: j.command, args, result: out.text }, out.image);
        } catch (err) {
          const e = err as { name?: string; code?: string; message?: string };
          if (e.name === 'RunStopped' || e.name === 'BudgetExceeded') throw err;
          this.push({ role: 'tool', command: j.command, text: `error ${e.code ?? ''}: ${e.message ?? String(err)}`, ok: false });
          await this.io.log('chat', { role: 'tool', command: j.command, args, error: e.message });
        }
        continue;
      }
      const reply = typeof j.reply === 'string' ? j.reply : r.text.trim() || (r.runaway ? t('（想太久，沒有回答）') : t('（沒有回答）'));
      this.push({ role: 'agent', text: reply });
      await this.io.log('chat', { role: 'agent', text: reply, reasoning_chars: r.reasoning.length });
      return;
    }
    this.push({ role: 'agent', text: t('（這一句做了太多步，先停下來；要繼續請再說一次）') });
  }
}
