/**
 * 給 agent 看的圖（看圖實驗證明有用的那幾種）：
 *
 * - **刻度圖**：一格畫面四邊加 0–1000 的刻度（刻度外框不算進 0–1000），先前點過的位置畫上去（綠圈＝加入、紅叉＝排除、
 *   黃框／套索／塗抹＝加入、紅的＝排除、灰＝退回了的）。模型回 0–1000 的座標，`rulerToCanvas` 換回畫面像素、再由工具情境換成病人座標。
 * - **總覽**：好幾張切面排成一張、每張標上切片編號（找切片用）。
 *
 * 座標換算是純函式（`tests/agent-image.test.ts`）；畫圖要 DOM canvas。
 */

/** 刻度外框的寬度（像素）。 */
export const RULER_MARGIN = 52;

export interface Mark {
  /** 0–1000（刻度座標）。 */
  readonly x: number;
  readonly y: number;
  readonly label: string;
  readonly kind: 'include' | 'exclude' | 'box' | 'lasso' | 'scribble';
  /** 框選的另一角（`kind: 'box'`）。 */
  readonly x2?: number;
  readonly y2?: number;
  /** 套索、塗抹的路徑（刻度座標）。 */
  readonly points?: readonly (readonly [number, number])[];
  /** 框、套索、塗抹：false ＝ 排除（畫紅的）。 */
  readonly positive?: boolean;
  /** 退回了的提示：照原本的形狀畫成灰色（agent 才知道那裡試過）。 */
  readonly undone?: boolean;
}

/** 刻度座標（0–1000，只算影像那一塊）→ 畫面的 backing store 像素。 */
export function rulerToCanvas(x: number, y: number, width: number, height: number): { x: number; y: number } {
  return { x: (x / 1000) * width, y: (y / 1000) * height };
}

/** 截圖只留影像那一塊時：刻度座標 → 整格畫面的像素（`crop` 是那一塊在畫面上的位置與大小）。 */
export function rulerToCropped(x: number, y: number, crop: { x: number; y: number; w: number; h: number }): { x: number; y: number } {
  const p = rulerToCanvas(x, y, crop.w, crop.h);
  return { x: crop.x + p.x, y: crop.y + p.y };
}

/** 畫面像素 → 刻度座標（四捨五入到整數）。 */
export function canvasToRuler(px: number, py: number, width: number, height: number): { x: number; y: number } {
  return { x: Math.round((px / Math.max(1, width)) * 1000), y: Math.round((py / Math.max(1, height)) * 1000) };
}

/** 等比縮小到長邊不超過 `maxSide`（模型的圖不用比畫面大；長邊已經夠小就原圖）。 */
export function fitSize(width: number, height: number, maxSide: number): { width: number; height: number } {
  const scale = Math.min(1, maxSide / Math.max(width, height, 1));
  return { width: Math.max(1, Math.round(width * scale)), height: Math.max(1, Math.round(height * scale)) };
}

function canvas(width: number, height: number): { c: HTMLCanvasElement; g: CanvasRenderingContext2D } {
  const c = document.createElement('canvas');
  c.width = width;
  c.height = height;
  const g = c.getContext('2d');
  if (g === null) throw new Error('canvas 2D');
  return { c, g };
}

export function scaled(src: HTMLCanvasElement, maxSide: number): HTMLCanvasElement {
  const { width, height } = fitSize(src.width, src.height, maxSide);
  if (width === src.width && height === src.height) return src;
  const { c, g } = canvas(width, height);
  g.imageSmoothingQuality = 'high';
  g.drawImage(src, 0, 0, width, height);
  return c;
}

/** 在影像上畫先前的點（刻度座標）。 */
export function drawMarks(g: CanvasRenderingContext2D, marks: readonly Mark[], width: number, height: number): void {
  const r = Math.max(7, Math.round(Math.min(width, height) / 70));
  g.lineWidth = 3;
  g.font = `bold ${Math.max(13, r + 6)}px sans-serif`;
  for (const m of marks) {
    const p = rulerToCanvas(m.x, m.y, width, height);
    const color = m.undone ? '#969696' : m.kind === 'exclude' || m.positive === false ? '#ff3c3c' : m.kind === 'include' ? '#3cff5a' : '#ffd23c';
    g.strokeStyle = color;
    g.fillStyle = color;
    g.beginPath();
    if (m.kind === 'exclude') {
      g.moveTo(p.x - r, p.y - r);
      g.lineTo(p.x + r, p.y + r);
      g.moveTo(p.x - r, p.y + r);
      g.lineTo(p.x + r, p.y - r);
    } else if (m.kind === 'box' && m.x2 !== undefined && m.y2 !== undefined) {
      const q = rulerToCanvas(m.x2, m.y2, width, height);
      g.rect(Math.min(p.x, q.x), Math.min(p.y, q.y), Math.abs(q.x - p.x), Math.abs(q.y - p.y));
    } else if ((m.kind === 'lasso' || m.kind === 'scribble') && m.points && m.points.length >= 2) {
      m.points.forEach(([x, y], i) => {
        const q = rulerToCanvas(x, y, width, height);
        if (i === 0) g.moveTo(q.x, q.y);
        else g.lineTo(q.x, q.y);
      });
      if (m.kind === 'lasso') g.closePath();
    } else {
      g.arc(p.x, p.y, r, 0, Math.PI * 2);
    }
    g.stroke();
    g.fillText(m.label, p.x + r + 2, p.y - r - 2);
  }
}

/** 一格畫面 → 加刻度與先前的點的圖（`maxSide` 是影像那一塊的長邊上限）。 */
export function rulerImage(src: HTMLCanvasElement, marks: readonly Mark[], maxSide = 900): HTMLCanvasElement {
  const img = scaled(src, maxSide);
  const w = img.width;
  const h = img.height;
  const { c: inner, g: ig } = canvas(w, h);
  ig.drawImage(img, 0, 0);
  drawMarks(ig, marks, w, h);
  const M = RULER_MARGIN;
  const { c, g } = canvas(w + 2 * M, h + 2 * M);
  g.fillStyle = '#ffffff';
  g.fillRect(0, 0, c.width, c.height);
  g.drawImage(inner, M, M);
  g.strokeStyle = '#000000';
  g.fillStyle = '#000000';
  g.font = '15px sans-serif';
  g.textBaseline = 'middle';
  for (let v = 0; v <= 1000; v += 50) {
    const x = M + (v / 1000) * w;
    const y = M + (v / 1000) * h;
    const major = v % 100 === 0;
    const n = major ? 12 : 6;
    g.lineWidth = major ? 2 : 1;
    g.beginPath();
    g.moveTo(x, M - n);
    g.lineTo(x, M);
    g.moveTo(x, M + h);
    g.lineTo(x, M + h + n);
    g.moveTo(M - n, y);
    g.lineTo(M, y);
    g.moveTo(M + w, y);
    g.lineTo(M + w + n, y);
    g.stroke();
    if (major) {
      const text = String(v);
      const tw = g.measureText(text).width;
      g.fillText(text, x - tw / 2, 10);
      g.fillText(text, x - tw / 2, M + h + 30);
      g.fillText(text, M - 14 - tw, y);
      g.fillText(text, M + w + 14, y);
    }
  }
  return c;
}

/** 好幾張切面排成一張（每張標上文字），寬 `cols` 張。 */
export function mosaic(tiles: readonly { canvas: HTMLCanvasElement; label: string }[], cols: number, tileWidth = 300): HTMLCanvasElement {
  const first = tiles[0]?.canvas;
  const tw = tileWidth;
  const th = first ? Math.round((tw * first.height) / Math.max(1, first.width)) : tw;
  const rows = Math.max(1, Math.ceil(tiles.length / cols));
  const { c, g } = canvas(cols * tw, rows * (th + 30));
  g.fillStyle = '#ffffff';
  g.fillRect(0, 0, c.width, c.height);
  g.fillStyle = '#000000';
  g.font = 'bold 20px sans-serif';
  g.textBaseline = 'top';
  tiles.forEach((tile, n) => {
    const x = (n % cols) * tw;
    const y = Math.floor(n / cols) * (th + 30);
    g.drawImage(tile.canvas, x + 2, y + 30, tw - 4, th);
    g.fillText(tile.label, x + 8, y + 5);
  });
  return c;
}

export function dataUrl(c: HTMLCanvasElement, type: 'image/png' | 'image/jpeg' = 'image/png', quality = 0.85): string {
  return c.toDataURL(type, quality);
}
