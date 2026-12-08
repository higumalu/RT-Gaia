"""瞄準：Agent 用 nnInteractive 下提示之前先驗證落點，執行之後看結果。自動駕駛（工作台）與副駕駛（介面）共用。

* `Frame`：一個方向的切面怎麼擺 —— 哪個體素軸朝右、朝下、哪個是切片。跟檢視器的相機一樣（放射科慣例：病人右在畫面
  左、前在上；冠狀與矢狀頭在上；矢狀前在左）。切片號碼 ＝ 那個軸的體素索引＋1（檢視器角落的號碼）。
* `render_plane`：一個方向的一片，可以放大到某一點附近；刻度照整張的 0–1000 標，放大圖上讀到的數字直接能用。
* `triptych`：軸、冠、矢三個方向通過同一點，放大到那一點附近，十字標出那一點 —— 三個面一起看，不只看一片。
* `facts`：落點的 HU、附近的平均、在不在身體裡、落在哪些結構裡 → `blocks`（明顯錯的，不能執行）與 `warnings`（提醒）。
* `summary`：結構的 3D 範圍、分成幾塊、碰到影像邊緣、空氣佔多少、超出瞄準時預期的範圍、體積、重疊 → `warnings`。

警告與擋下的說明寫英文：是給模型讀的（工具說明、副駕駛的提示也是英文）。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

from . import checks, picture

PLANES: tuple[str, ...] = ("axial", "coronal", "sagittal")
FOV_MM = 160.0
"""三面圖每一面預設看多大（mm，正方形）。"""
PANEL_SIDE = 420
BODY_HU = -400.0
"""高於這個 HU 算身體（含肺的外圍組織；肺本身由補洞補進來）。"""
AIR_HU = -900.0
NOTE_WARNINGS: tuple[str, ...] = ("TOO_SMALL", "BEYOND_EXPECTED")
"""只是提醒、不是漏出去的警告：太小（退回只會更小）、比模型自己猜的切片範圍長（猜的常不準）。"""
NEAR_MM = 5.0
"""落點附近（平均 HU）的半徑。"""

# (朝右的體素軸, 朝下的, 切片的)（0=i、1=j、2=k）；畫面右、畫面下在病人座標（LPS）的方向
_AXES: dict[str, tuple[int, int, int, tuple[float, float, float], tuple[float, float, float]]] = {
    "axial": (0, 1, 2, (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)),
    "coronal": (0, 2, 1, (1.0, 0.0, 0.0), (0.0, 0.0, -1.0)),
    "sagittal": (1, 2, 0, (0.0, 1.0, 0.0), (0.0, 0.0, -1.0)),
}
#: 四邊的方向字（左、右、上、下）
_SIDES = {"axial": ("R", "L", "A", "P"), "coronal": ("R", "L", "S", "I"), "sagittal": ("A", "P", "S", "I")}
TITLES = {"axial": "AX", "coronal": "COR", "sagittal": "SAG"}
SIDE_COLOR = (255, 220, 0)


class BenchError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


Ijk = tuple[int, int, int]


@dataclass(frozen=True)
class Frame:
    plane: str
    h: int
    v: int
    s: int
    flip_h: bool
    flip_v: bool
    size: Ijk
    spacing: tuple[float, float, float]

    @property
    def n_h(self) -> int:
        return self.size[self.h]

    @property
    def n_v(self) -> int:
        return self.size[self.v]

    @property
    def n_s(self) -> int:
        return self.size[self.s]

    @property
    def mm_h(self) -> float:
        return self.spacing[self.h]

    @property
    def mm_v(self) -> float:
        return self.spacing[self.v]


def frame(grid: Any, plane: str) -> Frame:
    if plane not in _AXES:
        raise BenchError("BAD_PLANE", "plane 要是 axial、coronal 或 sagittal")
    h, v, s, right, down = _AXES[plane]
    d = np.asarray(grid.direction, dtype=np.float64).reshape(3, 3)
    return Frame(
        plane=plane,
        h=h,
        v=v,
        s=s,
        flip_h=float(d[:, h] @ np.asarray(right)) < 0,
        flip_v=float(d[:, v] @ np.asarray(down)) < 0,
        size=(int(grid.size[0]), int(grid.size[1]), int(grid.size[2])),
        spacing=(float(grid.spacing[0]), float(grid.spacing[1]), float(grid.spacing[2])),
    )


def _flip(n: int, idx: int, flip: bool) -> int:
    return n - 1 - idx if flip else idx


def check_slice(fr: Frame, slice_no: int) -> int:
    if not 1 <= int(slice_no) <= fr.n_s:
        raise BenchError("BAD_SLICE", f"{fr.plane} 的切片號碼要在 1 到 {fr.n_s} 之間")
    return int(slice_no) - 1


def from_ruler(fr: Frame, slice_no: int, x: float, y: float) -> Ijk:
    """切片號碼＋刻度座標（0–1000）→ 體素 (i, j, k)。"""
    for value in (x, y):
        if not 0 <= float(value) <= 1000:
            raise BenchError("BAD_PROMPT", "座標要在 0–1000（圖上的刻度）")
    c = int(np.clip(np.floor(float(x) / 1000.0 * fr.n_h), 0, fr.n_h - 1))
    r = int(np.clip(np.floor(float(y) / 1000.0 * fr.n_v), 0, fr.n_v - 1))
    out = [0, 0, 0]
    out[fr.h] = _flip(fr.n_h, c, fr.flip_h)
    out[fr.v] = _flip(fr.n_v, r, fr.flip_v)
    out[fr.s] = check_slice(fr, slice_no)
    return out[0], out[1], out[2]


def to_ruler(fr: Frame, ijk: Sequence[int]) -> tuple[float, float]:
    """體素 → 這個方向的刻度座標（體素中心）。"""
    c = _flip(fr.n_h, int(ijk[fr.h]), fr.flip_h)
    r = _flip(fr.n_v, int(ijk[fr.v]), fr.flip_v)
    return (c + 0.5) / fr.n_h * 1000.0, (r + 0.5) / fr.n_v * 1000.0


def from_world(grid: Any, world: Sequence[float]) -> Ijk:
    """病人座標（LPS mm）→ 最近的體素，要在影像裡。"""
    idx = np.rint(np.asarray(grid.world_to_index(list(world)), dtype=np.float64).reshape(-1)[:3]).astype(int)
    if any(not 0 <= int(idx[a]) < int(grid.size[a]) for a in range(3)):
        raise BenchError("OUTSIDE_IMAGE", "這一點不在影像範圍裡")
    return int(idx[0]), int(idx[1]), int(idx[2])


def slices_of(grid: Any, ijk: Sequence[int]) -> dict[str, int]:
    """通過這一點的三個方向各是第幾片。"""
    return {p: int(ijk[frame(grid, p).s]) + 1 for p in PLANES}


def _plane(arr3: np.ndarray, fr: Frame, idx: int) -> np.ndarray:
    """`(k, j, i)` 的三維陣列 → 這個方向第 idx 片，排成畫面的樣子（列朝下、行朝右）。"""
    a = np.moveaxis(arr3, (2 - fr.v, 2 - fr.h), (0, 1))[:, :, idx]
    if fr.flip_v:
        a = a[::-1]
    if fr.flip_h:
        a = a[:, ::-1]
    return a


def mask_plane(st: Any, fr: Frame, idx: int) -> np.ndarray | None:
    """結構在這一片上的 mask（畫面排法）；這一片上沒有 → None。結構的體素跟影像網格同一套索引（工作台也這樣假設）。"""
    o, sz = st.offset_ijk, st.size_ijk
    if not o[fr.s] <= idx < o[fr.s] + sz[fr.s]:
        return None
    blk = np.moveaxis(np.asarray(st.block), (2 - fr.v, 2 - fr.h), (0, 1))[:, :, idx - o[fr.s]] > 0
    if not blk.any():
        return None
    out = np.zeros((fr.n_v, fr.n_h), dtype=bool)
    out[o[fr.v] : o[fr.v] + sz[fr.v], o[fr.h] : o[fr.h] + sz[fr.h]] = blk
    if fr.flip_v:
        out = out[::-1]
    if fr.flip_h:
        out = out[:, ::-1]
    return out


def contains(st: Any, ijk: Sequence[int]) -> bool:
    o, sz = st.offset_ijk, st.size_ijk
    if not all(o[a] <= ijk[a] < o[a] + sz[a] for a in range(3)):
        return False
    return bool(np.asarray(st.block)[ijk[2] - o[2], ijk[1] - o[1], ijk[0] - o[0]])


def zoom(fr: Frame, center: tuple[float, float] | None, fov_mm: float | None) -> tuple[picture.Range, picture.Range]:
    """放大到 `center`（刻度座標）附近 `fov_mm` 見方；回刻度範圍，對齊體素邊界。沒給 → 整張。"""
    if center is None or not fov_mm:
        return picture.FULL, picture.FULL

    def axis(c: float, n: int, mm: float) -> picture.Range:
        half = float(fov_mm) / 2.0 / max(n * mm, 1e-6) * 1000.0
        if half >= 500.0:
            return picture.FULL
        lo, hi = c - half, c + half
        if lo < 0:
            lo, hi = 0.0, hi - lo
        if hi > 1000:
            lo, hi = lo - (hi - 1000.0), 1000.0
        a = int(np.floor(max(lo, 0.0) / 1000.0 * n))
        b = int(np.ceil(min(hi, 1000.0) / 1000.0 * n))
        b = max(b, a + 1)
        return a / n * 1000.0, b / n * 1000.0

    return axis(center[0], fr.n_h, fr.mm_h), axis(center[1], fr.n_v, fr.mm_v)


SHAPES: tuple[str, ...] = ("point", "box", "lasso", "scribble")
SCRIBBLE_VOXELS = 2.0
"""塗抹的粗細（體素；跟 nnInteractive 介面的預設一樣）。"""


@dataclass(frozen=True)
class Prompt:
    """一個提示的形狀（體素座標）：點、框、套索（圈起來的範圍）、塗抹（畫過的線）。框、套索、塗抹在同一片上。"""

    kind: str
    """point｜box｜lasso｜scribble"""
    positive: bool
    lo: Ijk
    hi: Ijk
    """不含"""
    center: Ijk
    """檢查與三面圖通過的那一點（點本身；框的中心；套索、塗抹裡最靠近重心的體素）"""
    path: tuple[Ijk, ...] = ()
    crop: np.ndarray | None = None
    """套索、塗抹在 [lo, hi) 裡的 `(k, j, i)` 0／1"""

    @property
    def action(self) -> str:
        """畫面與紀錄用的名字：點 → include｜exclude；其餘照形狀。"""
        if self.kind == "point":
            return "include" if self.positive else "exclude"
        return self.kind


def _slice_axis(pts: Sequence[Ijk], axis: int | None = None) -> int:
    """這些點共同所在的切片軸（給了 `axis` 就是它；否則軸向優先）；不在同一片上 → 錯。"""
    for a in (2, 1, 0) if axis is None else (axis,):
        if len({p[a] for p in pts}) == 1:
            return a
    raise BenchError("BAD_PROMPT", "框、套索、塗抹要畫在同一片上")


def _lasso(poly: np.ndarray, a0: int, b0: int, na: int, nb: int) -> np.ndarray:
    """多邊形（體素座標 (a, b)）裡的體素，奇偶規則；每一列在中心線上下各掃一次再取聯集（跟 plugin 介面一樣）。"""
    out = np.zeros((na, nb), dtype=bool)
    ya, xa = poly[:, 0], poly[:, 1]
    yb, xb = np.roll(ya, -1), np.roll(xa, -1)
    for r in range(na):
        for y in (a0 + r - 1e-6, a0 + r + 1e-6):
            hit = (ya <= y) != (yb <= y)
            if not hit.any():
                continue
            xs = np.sort(xa[hit] + (y - ya[hit]) * (xb[hit] - xa[hit]) / (yb[hit] - ya[hit]))
            for s in range(0, len(xs) - 1, 2):
                c0 = max(0, int(np.ceil(xs[s] - b0 - 1e-6)))
                c1 = min(nb - 1, int(np.floor(xs[s + 1] - b0 + 1e-6)))
                if c1 >= c0:
                    out[r, c0 : c1 + 1] = True
    return out


def _scribble(path: np.ndarray, a0: int, b0: int, na: int, nb: int, thickness: float) -> np.ndarray:
    """線（體素座標 (a, b)）畫過的體素：沿線每 0.25 體素蓋一個半徑 thickness/2 的圓。"""
    radius = max(0.5, thickness / 2.0)
    pts = [path[0]]
    for p, q in zip(path, path[1:], strict=False):
        n = max(1, int(np.ceil(float(np.hypot(*(q - p))) / 0.25)))
        pts.extend(p + (q - p) * t / n for t in range(1, n + 1))
    rr, cc = np.mgrid[0:na, 0:nb]
    out = np.zeros((na, nb), dtype=bool)
    for y, x in pts:
        out |= (a0 + rr - y) ** 2 + (b0 + cc - x) ** 2 <= radius * radius
    return out


def shape_of(grid: Any, kind: str, pts: Sequence[Ijk], *, positive: bool = True, axis: int | None = None) -> Prompt:
    """落點（體素）→ 提示的形狀。點一個；框兩個對角；套索至少三個（自動閉合）；塗抹至少兩個。
    `axis`：畫在哪個方向的切片上（體素軸 0=i、1=j、2=k）；沒給就從點看。"""
    if kind not in SHAPES:
        raise BenchError("BAD_PROMPT", "提示要是 point、box、lasso 或 scribble")
    pts = [(int(p[0]), int(p[1]), int(p[2])) for p in pts]
    need = {"point": 1, "box": 2, "lasso": 3, "scribble": 2}[kind]
    if kind in ("point", "box") and len(pts) != need:
        raise BenchError("BAD_PROMPT", f"{kind} 要剛好 {need} 個點")
    if len(pts) < need:
        raise BenchError("BAD_PROMPT", f"{kind} 至少要 {need} 個點")
    if kind == "point":
        p = pts[0]
        return Prompt(kind, positive, p, (p[0] + 1, p[1] + 1, p[2] + 1), p)
    s = _slice_axis(pts, axis)
    a, b = (ax for ax in (0, 1, 2) if ax != s)
    if kind == "box":
        p, q = pts
        lo = (min(p[0], q[0]), min(p[1], q[1]), min(p[2], q[2]))
        hi = (max(p[0], q[0]) + 1, max(p[1], q[1]) + 1, max(p[2], q[2]) + 1)
        if hi[a] - lo[a] < 3 or hi[b] - lo[b] < 3:
            raise BenchError("BAD_PROMPT", "框太小（兩邊至少 3 個體素）")
        center = ((lo[0] + hi[0] - 1) // 2, (lo[1] + hi[1] - 1) // 2, (lo[2] + hi[2] - 1) // 2)
        return Prompt(kind, positive, lo, hi, center)
    xy = np.asarray([(p[a], p[b]) for p in pts], dtype=np.float64)
    pad = int(np.ceil(SCRIBBLE_VOXELS / 2.0)) if kind == "scribble" else 0
    n_a, n_b = int(grid.size[a]), int(grid.size[b])
    a0, b0 = max(0, int(xy[:, 0].min()) - pad), max(0, int(xy[:, 1].min()) - pad)
    a1, b1 = min(n_a, int(xy[:, 0].max()) + 1 + pad), min(n_b, int(xy[:, 1].max()) + 1 + pad)
    if kind == "lasso":
        m2 = _lasso(xy, a0, b0, a1 - a0, b1 - b0) | _scribble(np.vstack([xy, xy[:1]]), a0, b0, a1 - a0, b1 - b0, 1.0)
        if int(m2.sum()) < 9:
            raise BenchError("BAD_PROMPT", "套索太小（圈起來不到 9 個體素）")
    else:
        m2 = _scribble(xy, a0, b0, a1 - a0, b1 - b0, SCRIBBLE_VOXELS)
    lo_l, hi_l = [0, 0, 0], [0, 0, 0]
    lo_l[a], hi_l[a], lo_l[b], hi_l[b] = a0, a1, b0, b1
    lo_l[s], hi_l[s] = pts[0][s], pts[0][s] + 1
    lo, hi = (lo_l[0], lo_l[1], lo_l[2]), (hi_l[0], hi_l[1], hi_l[2])
    # 2D (a, b) → 3D (k, j, i)：a < b，所以 (a, b) 在 (k, j, i) 裡的順序是 (b, a)
    crop = np.expand_dims(m2.T.astype(np.uint8), axis=2 - s)
    on = np.argwhere(m2)
    near = on[int(np.argmin(((on - on.mean(axis=0)) ** 2).sum(axis=1)))]
    c = list(pts[0])
    c[a], c[b] = a0 + int(near[0]), b0 + int(near[1])
    return Prompt(kind, positive, lo, hi, (c[0], c[1], c[2]), path=tuple(pts), crop=crop)


@dataclass
class Shot:
    """一個執行過的提示（體素座標，三個方向都畫得出來）。"""

    n: int
    """第幾步（0 ＝ 還沒執行的預覽，不標號）"""
    kind: str
    """include｜exclude（點）｜box｜lasso｜scribble｜op（結構運算，圖上不標）"""
    lo: Ijk
    hi: Ijk
    """不含（點 ＝ lo＋1）"""
    changed: bool = True
    """nnInteractive 有沒有改到結構（沒改到的退回時不必寫回什麼）。"""
    undone: bool = False
    positive: bool = True
    path: tuple[Ijk, ...] = ()


def shot_of(n: int, p: Prompt, *, changed: bool = True) -> Shot:
    return Shot(n=n, kind=p.action, lo=p.lo, hi=p.hi, changed=changed, positive=p.positive, path=p.path)


def marks_on(fr: Frame, idx: int, shots: Sequence[Shot]) -> list[picture.Mark]:
    out = []
    for s in shots:
        if s.kind == "op" or not s.lo[fr.s] <= idx < s.hi[fr.s]:
            continue
        x, y = to_ruler(fr, s.lo)
        label = str(s.n) if s.n else ""
        if s.path and s.hi[fr.s] - s.lo[fr.s] == 1:
            # 套索、塗抹畫在這個方向的切片上 → 照路徑畫
            pts = tuple(to_ruler(fr, p) for p in s.path)
            out.append(
                picture.Mark(
                    x=pts[0][0], y=pts[0][1], kind=s.kind, label=label, undone=s.undone, positive=s.positive, points=pts
                )
            )
        elif s.kind not in ("include", "exclude"):
            # 框；套索、塗抹在別的方向看是一條線（外接框）
            x2, y2 = to_ruler(fr, [v - 1 for v in s.hi])
            out.append(
                picture.Mark(x=x, y=y, x2=x2, y2=y2, kind="box", label=label, undone=s.undone, positive=s.positive)
            )
        else:
            out.append(picture.Mark(x=x, y=y, kind=s.kind, label=label, undone=s.undone))
    return out


def render_plane(
    vol: np.ndarray,
    fr: Frame,
    idx: int,
    *,
    window: tuple[float, float],
    structures: Sequence[Any],
    target_id: str | None = None,
    marks: Sequence[picture.Mark] = (),
    cross: tuple[float, float] | None = None,
    x_range: picture.Range = picture.FULL,
    y_range: picture.Range = picture.FULL,
    side: int = PANEL_SIDE,
) -> tuple[np.ndarray, list[str]]:
    """一片（含刻度外框）＋畫了輪廓的結構名稱。"""
    c0, c1 = round(x_range[0] / 1000.0 * fr.n_h), round(x_range[1] / 1000.0 * fr.n_h)
    r0, r1 = round(y_range[0] / 1000.0 * fr.n_v), round(y_range[1] / 1000.0 * fr.n_v)
    gray = picture.windowed(_plane(vol, fr, idx)[r0:r1, c0:c1], window[0], window[1])
    h, w = picture.display_size(r1 - r0, c1 - c0, fr.mm_v, fr.mm_h, side)
    rgb = picture.gray_rgb(picture.resized(gray, h, w))
    drawn = []
    for st in structures:
        m = mask_plane(st, fr, idx)
        if m is None:
            continue
        m = m[r0:r1, c0:c1]
        if not m.any():
            continue
        edge = picture.outline(picture.resized(m.astype(np.uint8), h, w, order=0) > 0)
        picture.paint(rgb, edge, st.color_rgb, thick=3 if st.structure_id == target_id else 1)
        drawn.append(st.name)
    picture.draw_marks(rgb, marks, x_range, y_range)
    if cross is not None:
        r, c = picture.ruler_to_pixel(cross[0], cross[1], h, w, x_range, y_range)
        picture.crosshair(rgb, r, c)
    left, right, top, bottom = _SIDES[fr.plane]
    picture.text(rgb, h // 2 - 5, 4, left, SIDE_COLOR, scale=2)
    picture.text(rgb, h // 2 - 5, w - 10, right, SIDE_COLOR, scale=2)
    picture.text(rgb, 4, w // 2 - 3, top, SIDE_COLOR, scale=2)
    picture.text(rgb, h - 14, w // 2 - 3, bottom, SIDE_COLOR, scale=2)
    return picture.with_ruler(rgb, x_range, y_range), drawn


def triptych(
    vol: np.ndarray,
    grid: Any,
    ijk: Sequence[int],
    *,
    window: tuple[float, float],
    structures: Sequence[Any],
    target_id: str | None = None,
    shots: Sequence[Shot] = (),
    fov_mm: float | None = FOV_MM,
) -> tuple[bytes, dict[str, Any]]:
    """軸、冠、矢三個方向通過同一點，各放大到那一點附近，十字標出那一點。回 (PNG, 每一面的切片與刻度範圍)。"""
    panels = []
    meta = []
    for plane in PLANES:
        fr = frame(grid, plane)
        idx = int(ijk[fr.s])
        center = to_ruler(fr, ijk)
        xr, yr = zoom(fr, center, fov_mm)
        img, drawn = render_plane(
            vol,
            fr,
            idx,
            window=window,
            structures=structures,
            target_id=target_id,
            marks=marks_on(fr, idx, shots),
            cross=center,
            x_range=xr,
            y_range=yr,
        )
        panels.append((img, f"{TITLES[plane]} {idx + 1}"))
        meta.append(
            {
                "plane": plane,
                "slice": idx + 1,
                "x": round(center[0], 1),
                "y": round(center[1], 1),
                "ruler_x": [round(xr[0], 1), round(xr[1], 1)],
                "ruler_y": [round(yr[0], 1), round(yr[1], 1)],
                "outlined": drawn,
            }
        )
    return picture.png(picture.side_by_side(panels)), {"panels": meta}


# ── 落點的事實與檢查 ─────────────────────────────────────────────────────────

_body_cache: dict[tuple[int, int], np.ndarray] = {}


def body_slice(vol: np.ndarray, k: int) -> np.ndarray:
    """軸向第 k 片的身體範圍：高於 BODY_HU 的大塊（最大那塊的 2% 以上，手臂也算）、補洞（肺在裡面）。"""
    key = (id(vol), int(k))
    hit = _body_cache.get(key)
    if hit is not None:
        return hit
    from scipy import ndimage

    m = np.asarray(vol[k]) > BODY_HU
    lab, n = ndimage.label(m)
    if n == 0:
        out = np.zeros_like(m)
    else:
        sizes = np.bincount(lab.ravel())[1:]
        keep = np.flatnonzero(sizes >= 0.02 * sizes.max()) + 1
        out = ndimage.binary_fill_holes(np.isin(lab, keep))
    if len(_body_cache) > 64:
        _body_cache.clear()
    _body_cache[key] = out
    return out


_LUNG = re.compile(r"lung", re.I)
_AIRWAY = re.compile(r"trachea|bronch|airway|larynx|sinus|esophag|bowel|colon|rectum|stomach|duoden", re.I)
_BONE = re.compile(
    r"bone|femur|mandible|rib|vertebra|sacrum|pelvi|humer|skull|clavicle|scapula|sternum|spine_?b|cochlea", re.I
)


def tissue_range(name: str) -> tuple[float, float] | None:
    """這個名字的結構裡面大概是什麼 HU（只用來提醒）；說不準 → None。"""
    if checks.is_container(name) or _AIRWAY.search(name):
        return None
    if _LUNG.search(name) and not checks.is_target(name):
        return (-1000.0, -300.0)
    if _BONE.search(name):
        return (100.0, 3000.0)
    return (-250.0, 400.0)


def structures_on(session: Any, frame_of_reference_uid: str) -> list[Any]:
    """畫面上看得到的靜態結構（同一個 FoR；別人的暫存集不算）。"""
    visible = {s["structure_id"] for s in session.structure_list()}
    out = []
    for (sid, fi), st in session.structures.items():
        if st.frame_of_reference_uid == frame_of_reference_uid and fi is None and st.default_visible and sid in visible:
            out.append(st)
    return out


def facts(
    vol: np.ndarray,
    grid: Any,
    target: Any,
    others: Sequence[Any],
    ijk: Sequence[int],
    *,
    positive: bool = True,
) -> dict[str, Any]:
    """落點的事實＋檢查：`blocks` 有東西就不能執行（明顯錯）；`warnings` 只提醒。"""
    i, j, k = (int(v) for v in ijk)
    r = [max(1, round(NEAR_MM / float(sp))) for sp in grid.spacing]
    near = np.asarray(
        vol[max(0, k - r[2]) : k + r[2] + 1, max(0, j - r[1]) : j + r[1] + 1, max(0, i - r[0]) : i + r[0] + 1],
        dtype=np.float32,
    )
    hu = float(vol[k, j, i])
    mean, std = float(near.mean()), float(near.std())
    in_body = bool(body_slice(vol, k)[j, i])
    inside = [st for st in others if st.structure_id != target.structure_id and contains(st, ijk)]
    blocks: list[dict[str, str]] = []
    warnings: list[dict[str, str]] = []
    if positive and not in_body and not checks.is_container(target.name):
        blocks.append({"code": "OUTSIDE_BODY", "message": "the point is outside the patient's body (air or the couch)"})
    for st in inside:
        if positive and not checks.overlap_expected(target.name, st.name):
            blocks.append(
                {
                    "code": "IN_OTHER",
                    "message": f"the point is inside {st.name}, which {target.name} should not overlap",
                }
            )
    rng = tissue_range(target.name)
    if positive and rng is not None and not rng[0] <= mean <= rng[1]:
        warnings.append(
            {
                "code": "HU",
                "message": (
                    f"the mean HU around the point is {mean:.0f}, unusual for {target.name} "
                    f"(about {rng[0]:.0f} to {rng[1]:.0f}); check that you are on the right tissue"
                ),
            }
        )
    if not positive and not contains(target, ijk):
        warnings.append(
            {
                "code": "NOT_IN_TARGET",
                "message": (f"the point is not inside the current {target.name}: nothing to remove there"),
            }
        )
    return {
        "hu": round(hu),
        "hu_near": {"mean": round(mean), "sd": round(std), "radius_mm": NEAR_MM},
        "in_body": in_body,
        "inside": [st.name for st in inside],
        "slices": slices_of(grid, ijk),
        "blocks": blocks,
        "warnings": warnings,
    }


def _voxels(p: Prompt) -> np.ndarray:
    """套索、塗抹蓋到的體素 (n, 3)（i, j, k）。"""
    assert p.crop is not None
    kji = np.argwhere(p.crop > 0)
    return np.stack([kji[:, 2] + p.lo[0], kji[:, 1] + p.lo[1], kji[:, 0] + p.lo[2]], axis=1)


def _inside(st: Any, vox: np.ndarray) -> np.ndarray:
    """這些體素 (n, 3)（i, j, k）各在不在結構裡。"""
    o, sz = np.asarray(st.offset_ijk), np.asarray(st.size_ijk)
    rel = vox - o
    ok = np.all((rel >= 0) & (rel < sz), axis=1)
    out = np.zeros(len(vox), dtype=bool)
    if ok.any():
        r = rel[ok]
        out[ok] = np.asarray(st.block)[r[:, 2], r[:, 1], r[:, 0]] > 0
    return out


def check_prompt(vol: np.ndarray, grid: Any, target: Any, others: Sequence[Any], p: Prompt) -> dict[str, Any]:
    """一個提示的事實＋檢查：`facts` 看中心那一點；套索、塗抹另外看整個形狀有多少在身體外、在不該重疊的結構裡。"""
    f = facts(vol, grid, target, others, p.center, positive=p.positive)
    if p.crop is None:
        return f
    vox = _voxels(p)
    n = max(1, len(vox))
    warnings = [w for w in f["warnings"] if w["code"] != "NOT_IN_TARGET"]
    if p.positive and not checks.is_container(target.name):
        out = sum(int(np.count_nonzero(~body_slice(vol, int(k))[vox[vox[:, 2] == k, 1], vox[vox[:, 2] == k, 0]]))
                  for k in np.unique(vox[:, 2]))  # fmt: skip
        if out / n > 0.3:
            warnings.append(
                {
                    "code": "PART_OUTSIDE_BODY",
                    "message": f"{100 * out / n:.0f}% of the {p.kind} is outside the patient's body",
                }
            )
    if p.positive:
        for st in others:
            if st.structure_id == target.structure_id or checks.overlap_expected(target.name, st.name):
                continue
            hit = int(np.count_nonzero(_inside(st, vox)))
            if hit / n > 0.3:
                warnings.append(
                    {
                        "code": "PART_IN_OTHER",
                        "message": f"{100 * hit / n:.0f}% of the {p.kind} is inside {st.name}, which "
                        f"{target.name} should not overlap",
                    }
                )
    elif not _inside(target, vox).any():
        warnings.append(
            {
                "code": "NOT_IN_TARGET",
                "message": f"the {p.kind} does not touch the current {target.name}: nothing to remove there",
            }
        )
    return {**f, "warnings": warnings}


# ── 結果 ─────────────────────────────────────────────────────────────────────


def _extent(st: Any) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    """結構有體素的範圍 (lo, hi 含)（i, j, k）與裁好的 mask；空的 → None。"""
    blk = np.asarray(st.block) > 0
    if not blk.any():
        return None
    ks = np.flatnonzero(blk.any(axis=(1, 2)))
    js = np.flatnonzero(blk.any(axis=(0, 2)))
    is_ = np.flatnonzero(blk.any(axis=(0, 1)))
    o = np.asarray(st.offset_ijk, dtype=int)
    lo = o + np.array([is_[0], js[0], ks[0]])
    hi = o + np.array([is_[-1], js[-1], ks[-1]])
    crop = blk[ks[0] : ks[-1] + 1, js[0] : js[-1] + 1, is_[0] : is_[-1] + 1]
    return lo, hi, crop


def center_of(st: Any) -> Ijk | None:
    """結構「中心」的體素：重心；重心不在結構裡（彎的器官）就取結構裡離重心最近的一點。"""
    ext = _extent(st)
    if ext is None:
        return None
    lo, _hi, crop = ext
    pts = np.argwhere(crop)  # (k, j, i)
    c = pts.mean(axis=0)
    rk, rj, ri = (int(round(v)) for v in c)
    if not crop[rk, rj, ri]:
        rk, rj, ri = (int(v) for v in pts[int(np.argmin(((pts - c) ** 2).sum(axis=1)))])
    return int(lo[0] + ri), int(lo[1] + rj), int(lo[2] + rk)


def summary(
    vol: np.ndarray,
    grid: Any,
    st: Any,
    neighbours: Sequence[Any],
    *,
    expect_slices: tuple[int, int] | None = None,
    expected_cc: tuple[float, float] | None = None,
) -> dict[str, Any]:
    """結構現在的樣子（3D）＋看起來不對的地方（`warnings`，建議退回的會說）。"""
    from scipy import ndimage

    voxel_cc = float(grid.voxel_volume_mm3) / 1000.0
    ext = _extent(st)
    if ext is None:
        return {"empty": True, "volume_cc": 0.0, "warnings": []}
    lo, hi, crop = ext
    size = np.asarray(grid.size, dtype=int)
    sp = np.asarray(grid.spacing, dtype=float)
    vol_cc = float(crop.sum()) * voxel_cc
    warnings: list[dict[str, str]] = []
    axial = (int(lo[2]) + 1, int(hi[2]) + 1)
    if expect_slices is not None:
        a, b = sorted(int(v) for v in expect_slices)
        tol = max(2, round(0.15 * (b - a + 1)))
        if axial[0] < a - tol or axial[1] > b + tol:
            warnings.append(
                {
                    "code": "BEYOND_EXPECTED",
                    "message": (
                        f"it spans axial slices {axial[0]}–{axial[1]}, more than the {a}–{b} you guessed: your guess "
                        "may simply be off, so check the coronal and sagittal panels; undo only if you see it run "
                        "into another organ"
                    ),
                }
            )
    rng = expected_cc or checks.expected_range(st.name)
    if rng is not None and vol_cc > rng[1]:
        warnings.append(
            {
                "code": "TOO_LARGE",
                "message": (
                    f"{vol_cc:.1f} cc is above the usual {rng[0]:g}–{rng[1]:g} cc: it probably leaked; consider undo"
                ),
            }
        )
    elif rng is not None and vol_cc < rng[0]:
        warnings.append(
            {"code": "TOO_SMALL", "message": f"{vol_cc:.1f} cc is below the usual {rng[0]:g}–{rng[1]:g} cc"}
        )
    edges = []
    if lo[0] == 0 or hi[0] == size[0] - 1:
        edges.append("left/right")
    if lo[1] == 0 or hi[1] == size[1] - 1:
        edges.append("front/back")
    if edges:
        warnings.append(
            {
                "code": "AT_EDGE",
                "message": (
                    f"it reaches the {' and '.join(edges)} edge of the image: it probably leaked outside the body"
                ),
            }
        )
    lab, n = ndimage.label(crop)
    pieces = 1
    if n > 1:
        sizes = np.sort(np.bincount(lab.ravel())[1:])[::-1]
        pieces = int(np.count_nonzero(sizes >= 0.05 * sizes[0]))
        if pieces > 1 and not _LUNG.search(st.name):
            warnings.append(
                {"code": "PIECES", "message": f"it is in {pieces} separate pieces; one of them may be another organ"}
            )
    o = lo
    hu = np.asarray(vol[o[2] : hi[2] + 1, o[1] : hi[1] + 1, o[0] : hi[0] + 1])[crop]
    air = float(np.count_nonzero(hu < AIR_HU)) / max(1, hu.size)
    rng_hu = tissue_range(st.name)
    if rng_hu is not None and rng_hu[0] > AIR_HU and air > 0.05:
        warnings.append(
            {
                "code": "AIR",
                "message": (
                    f"{air * 100:.0f}% of it is air (HU < {AIR_HU:.0f}): it leaked outside the body or into the lung"
                ),
            }
        )
    row = checks.check_structures([st], list(neighbours), voxel_cc=voxel_cc, spacing=tuple(sp))[0]
    size = row["size_mm"] or {}
    if "too_wide" in row["flags"]:
        warnings.append(
            {
                "code": "TOO_WIDE",
                "message": (
                    f"it is {size['width']:g} mm wide on a typical axial slice, more than {size['max_width']:g} mm for "
                    f"{st.name}: it probably includes a neighbouring organ or bone; undo"
                ),
            }
        )
    if "too_long" in row["flags"]:
        warnings.append(
            {
                "code": "TOO_LONG",
                "message": (
                    f"it is {size['head_foot']:g} mm head to foot, more than {size['max_head_foot']:g} mm for "
                    f"{st.name}: it probably leaked up or down into another organ; undo"
                ),
            }
        )
    bad = [f"{x['name']} ({x['cc']} cc)" for x in row["overlaps"] if not x["expected"] and x["fraction"] >= 0.1]
    if "overlap" in row["flags"] and bad:
        warnings.append(
            {"code": "OVERLAP", "message": f"it overlaps {', '.join(bad)}: you probably outlined part of a neighbour"}
        )
    return {
        "empty": False,
        "volume_cc": round(vol_cc, 2),
        "slices": {
            "axial": list(axial),
            "coronal": [int(lo[1]) + 1, int(hi[1]) + 1],
            "sagittal": [int(lo[0]) + 1, int(hi[0]) + 1],
        },
        "extent_mm": {
            "left_right": round(float((hi[0] - lo[0] + 1) * sp[0]), 1),
            "front_back": round(float((hi[1] - lo[1] + 1) * sp[1]), 1),
            "head_foot": round(float((hi[2] - lo[2] + 1) * sp[2]), 1),
        },
        "pieces": pieces,
        "air_fraction": round(air, 3),
        "warnings": warnings,
    }
