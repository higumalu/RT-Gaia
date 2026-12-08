"""VMAT：弧 → 扇區 → 通量最佳化 → 弧的葉片序列 → DAO（加葉片移動的限制）→ 修正 → Monte Carlo。

## 弧的切法

一條弧（起點、終點、方向、准直器、床）每 `cp_step_deg`（預設 2°）一個控制點；兩個控制點之間是一個開口（segment），
開口的劑量用它所在扇區（每 `sector_deg`，預設 40°）中心方向的子射束算 —— 跟大部分 VMAT 最佳化一樣的近似，
扇區方向與每個控制點方向的差由修正項（完整 CCCS 照實際的弧、再加 Monte Carlo）補回來。

控制點每 4° 時一段葉片可以動 20 mm，照出來的通量是梯形、模型用平均開口（方塊），熱點差到 2–3 Gy；2° 時
在統計不確定度內。

最佳化的是**控制點**的葉片位置（`VmatModel`）：照射時葉片在兩個控制點之間線性移動，所以一段的劑量用前後兩個
控制點的平均開口算，跟寫出去的計畫一致（如果最佳化每一段自己的開口、控制點再取平均，相鄰兩段差很多時平均出來的
開口完全不同 —— 第一版這樣做，PTV 覆蓋掉到一半）。

## 弧的葉片序列（arc sequencing）

每個扇區的理想通量用 sweep 分解成**跟這個扇區的開口一樣多**個（階數從開口數往下調到分解出來的不超過開口數；
不夠就把開口重複、MU 平分）。sweep 的開口是葉片單向往右掃的順序；相鄰扇區方向交替（右 → 左），扇區交界的
葉片不必跳回去。

另一種（`sequencing="aperture"`，`arcgen`）：不切理想通量，每個控制點照目標函數的梯度直接放最划算的開口（column
generation，由粗到細）。理想通量很尖的時候（小病灶、多條弧）開口大很多、MU 少很多：PROTEAS P21（12 條弧）
10546 → 4512 MU（臨床 6015）；C 形假體 959 → 839 MU、但 PTV D10 高 2 Gy，所以預設還是 sweep。

## DAO 的機器限制

相鄰兩個開口之間每一對葉片的移動 ≤ `max_leaf_mm_per_deg` × 控制點間隔（預設 5 mm／度）：超過的平方懲罰
（`VmatModel.penalty`，跟劑量目標一起最佳化）。這不是機器的物理極限（葉片 2.5 cm/s、機架最慢時每度可以動很多），
是讓照射時間合理、跟臨床 VMAT 一樣的做法；可以改。

## 可照射性（`checks`）

每度的葉片移動、每度的 MU、估計的照射時間（每段 ＝ max(角度／機架最快, MU／最大劑量率, 葉片移動／葉片最快)）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ..delivery import Beam, ControlPoint, Delivery
from . import arcgen, dao
from . import sequencing as sq
from .beamlets import BeamGeometry, BeamletSet

DEFAULT_CP_STEP_DEG = 2.0
DEFAULT_SECTOR_DEG = 40.0
DEFAULT_DAO_SECTOR_DEG = 10.0
"""DAO 用的細扇區：每一段開口的劑量用 ±5° 以內的子射束算（粗扇區只給通量最佳化與葉片序列的起點）。
扇區中心跟實際角度的差是開口模型最大的誤差：大靶區（胰臟 ROI 1 L）20° 時模型說 ROI 最大 55、實際 59–65 Gy，10° 時
實際 56 Gy（跟 IMRT 一樣）。C 形假體上的 D10：40° 59.8 → 20° 57.2 → 10° 57.1 Gy。"""
DEFAULT_DAO_RADIUS_MM = 10.0
"""DAO 劑量矩陣的散射半徑（通量最佳化用 30 mm）：遠一點的散射平滑、由修正項補（真實劑量 − 模型，跟著通量縮放）；
矩陣小很多 —— 胰臟兩條全弧 20° 時 30 mm 放不進 32 GB、10 mm 1.6 億個元素 10.6 GB，品質一樣。"""
DEFAULT_DAO_TRUST_MM = 10.0
"""DAO 第一輪葉片最多走幾 mm；之後照模型準不準放寬或縮小（`dao.TrustRegion`）。修正項只在起點那組開口上準，
大範圍、多靶區時走太遠模型就不準（胰臟：不限制時熱點 147–159 %；固定 3 mm 收斂但 C 形的 MU 多 36 %；照模型準不準
調整：胰臟 ROI 最大 56 Gy、2676 → 1345 MU，C 形不變）。"""
DEFAULT_MAX_LEAF_MM_PER_DEG = 5.0
DEFAULT_SEQUENCING = "sweep"
GANTRY_DEG_PER_S = 6.0
LEAF_MM_PER_S = 25.0
DOSE_RATE_MU_PER_MIN = {"STANDARD": 600.0, "FFF": 1400.0}
GANTRY_MIN_DEG_PER_S = 0.5
"""機架最慢的速度（假設值：廠商沒有公開這個數字，可在機器限制 `gantry_min_deg_s` 改）。每度 MU 不是硬性的機器極限
—— 劑量率到頂時機架放慢 —— 上限 ＝ 最大劑量率 ÷ 最慢的機架：一般 600 MU/min → 20 MU／度、FFF 1400 → 46.7。
臨床的 SRS（PROTEAS，單次 20 Gy、FFF）最多 3.4 MU／度；超過上限多半是 MU 集中在少數幾個控制點。"""


def max_mu_per_deg(limits: dict[str, float]) -> float:
    """每度 MU 的上限：最大劑量率（MU/s）÷ 最慢的機架速度。"""
    return limits["dose_rate_mu_min"] / 60.0 / limits.get("gantry_min_deg_s", GANTRY_MIN_DEG_PER_S)


@dataclass
class Arc:
    name: str
    start_deg: float
    stop_deg: float
    direction: str
    """`cw`（機架角增加）｜`ccw`。"""
    collimator_deg: float = 0.0
    couch_deg: float = 0.0

    @property
    def sign(self) -> float:
        return 1.0 if self.direction == "cw" else -1.0

    @property
    def span(self) -> float:
        d = ((self.stop_deg - self.start_deg) * self.sign) % 360.0
        return 360.0 if d < 1e-6 else d


@dataclass
class ArcLayout:
    """一條弧：控制點的角度、每個開口屬於哪個扇區（扇區 ＝ `BeamletSet` 的索引）。"""

    arc: Arc
    cp_angles: list[float]
    sector_of_segment: list[int]
    sectors: list[int] = field(default_factory=list)


def layout(
    arcs: list[Arc], *, iso: tuple[float, float, float], sad: float, position: str, bounds: list[float],
    cp_step: float = DEFAULT_CP_STEP_DEG, sector_deg: float = DEFAULT_SECTOR_DEG,
) -> tuple[list[ArcLayout], list[BeamGeometry]]:  # fmt: skip
    """每條弧的控制點與扇區；扇區中心的方向是通量最佳化的「射束」。"""
    lays: list[ArcLayout] = []
    geoms: list[BeamGeometry] = []
    for arc in arcs:
        n = max(1, int(round(arc.span / cp_step)))
        step = arc.span / n
        cps = [(arc.start_deg + arc.sign * step * i) % 360.0 for i in range(n + 1)]
        per = max(1, int(round(sector_deg / step)))
        sector_of = []
        lay = ArcLayout(arc=arc, cp_angles=cps, sector_of_segment=sector_of)
        for k0 in range(0, n, per):
            k1 = min(n, k0 + per)
            centre = (arc.start_deg + arc.sign * step * (k0 + k1) / 2) % 360.0
            idx = len(geoms)
            geoms.append(BeamGeometry(
                name=f"{arc.name}-{len(lay.sectors) + 1}"[:16], gantry_deg=round(centre, 3),
                collimator_deg=arc.collimator_deg, couch_deg=arc.couch_deg, isocenter_lps=iso, sad_mm=sad,
                patient_position=position, leaf_boundaries_mm=list(bounds),
            ))  # fmt: skip
            lay.sectors.append(idx)
            sector_of += [idx] * (k1 - k0)
        lays.append(lay)
    return lays, geoms


def _fill(segs: list[sq.Segment], n: int) -> list[sq.Segment]:
    """把開口重複到剛好 n 個（MU 平分）；0 個 → n 個關著的。"""
    if not segs:
        return []
    reps = [n // len(segs) + (1 if i < n % len(segs) else 0) for i in range(len(segs))]
    out = []
    for s, r in zip(segs, reps, strict=True):
        for _ in range(r):
            out.append(sq.Segment(a=s.a.copy(), b=s.b.copy(), mu=s.mu / r))
    return out


def sequence_sector(inten: np.ndarray, x_edges: np.ndarray, n: int) -> list[sq.Segment]:
    """一個扇區的通量 → 剛好 n 個開口（階數往下調直到 sweep 分解出來的 ≤ n）。"""
    for levels in range(n, 0, -1):
        segs = sq.sweep(inten, x_edges, levels=levels)
        if len(segs) <= n:
            if segs:
                return _fill(segs, n)
            rows = inten.shape[0]
            return [sq.Segment(a=np.zeros(rows), b=np.zeros(rows), mu=0.0) for _ in range(n)]
    return []


class VmatModel:
    """VMAT 的參數：每條弧每個**控制點**的葉片（左位置 ＋ 開口寬）與每段的 MU。

    段 k 的劑量用控制點 k 與 k ＋ 1 的平均開口算（照射時葉片在兩個控制點之間線性移動，平均開口就是那一段實際的
    平均）—— 跟寫出去的控制點一致。相鄰控制點的葉片移動 > 上限 → 平方懲罰（`penalty`）。
    `beams` 是每個扇區的 `BeamApertures`（段的開口與 MU 由 `unpack` 寫回，給覆蓋率與正規化用）。"""

    dlg_half = 0.0
    trans = 0.0
    mu_caps: list[float] | None = None
    """每條弧每段 MU 的上限（每度 MU 的上限 × 那條弧的控制點間隔）；None ＝ 不限。"""

    def __init__(self, beams: list[dao.BeamApertures], n_beamlets: int, order: list[list[tuple[int, int]]],
                 max_move_mm: list[float], cps: list[arcgen.ArcCps] | None = None) -> None:  # fmt: skip
        """`cps`：控制點的葉片直接給（`arcgen`）；沒給 → 控制點 k ＝ 段 k 的開口（sweep）。"""
        self.beams = beams
        self.n = n_beamlets
        self.order = order
        self.max_move = max_move_mm
        self.arcs = []
        for arc_order in order:
            segs = [beams[bi].segments[k] for bi, k in arc_order]
            rows = beams[arc_order[0][0]].open_rows if arc_order else np.zeros(0, int)
            n = len(segs)
            if cps is not None:
                a, b = cps[len(self.arcs)].a[:, rows], cps[len(self.arcs)].b[:, rows]
            else:
                a = np.array([segs[min(c, n - 1)].a[rows] for c in range(n + 1)]) if n else np.zeros((0, len(rows)))
                b = np.array([segs[min(c, n - 1)].b[rows] for c in range(n + 1)]) if n else np.zeros((0, len(rows)))
            self.arcs.append({"rows": rows, "a": a, "g": np.maximum(b - a, dao.MIN_GAP_MM),
                              "mu": np.array([x.mu for x in segs], dtype=np.float64)})  # fmt: skip
        self._write()

    @property
    def index(self) -> list[tuple[int, int]]:
        return [x for o in self.order for x in o]

    def pack(self) -> np.ndarray:
        return np.concatenate([np.concatenate([a["mu"], a["a"].ravel(), a["g"].ravel()]) for a in self.arcs]
                              or [np.zeros(0)])  # fmt: skip

    def unpack(self, v: np.ndarray) -> None:
        off = 0
        for a in self.arcs:
            n, r = len(a["mu"]), len(a["rows"])
            a["mu"] = np.maximum(v[off : off + n], 0.0)
            off += n
            a["a"] = v[off : off + (n + 1) * r].reshape(n + 1, r)
            off += (n + 1) * r
            a["g"] = v[off : off + (n + 1) * r].reshape(n + 1, r)
            off += (n + 1) * r
        self._write()

    def _write(self) -> None:
        for arc, arc_order in zip(self.arcs, self.order, strict=True):
            rows = arc["rows"]
            for k, (bi, kk) in enumerate(arc_order):
                s = self.beams[bi].segments[kk]
                a0, a1 = arc["a"][k], arc["a"][k + 1]
                s.a[rows] = (a0 + a1) / 2
                s.b[rows] = (a0 + arc["g"][k] + a1 + arc["g"][k + 1]) / 2
                s.mu = float(arc["mu"][k])

    def mu_mask(self) -> np.ndarray:
        """參數裡哪些是每段的 MU（每條弧的參數 ＝ MU、控制點的葉片）。"""
        parts = []
        for arc in self.arcs:
            n = len(arc["mu"])
            rest = len(self._arc_params(arc)) - n
            parts += [np.ones(n), np.zeros(rest)]
        return np.concatenate(parts) if parts else np.zeros(0)

    def _arc_params(self, arc: dict[str, Any]) -> np.ndarray:
        return np.concatenate([arc["mu"], arc["a"].ravel(), arc["g"].ravel()])

    def mu_bound(self, i: int) -> tuple[float, float | None]:
        return (0.0, self.mu_caps[i] if self.mu_caps else None)

    def cap_mu(self) -> None:
        """每段 MU 夾到上限以內（正規化的縮放之後也照這個判）。"""
        if not self.mu_caps:
            return
        for arc, cap in zip(self.arcs, self.mu_caps, strict=True):
            arc["mu"] = np.minimum(arc["mu"], cap)
        self.unpack(self.pack())  # 段的 MU 寫回開口（雙層的寫法不一樣，照各自的 unpack）

    def bounds(self) -> list[tuple[float | None, float | None]]:
        out: list[tuple[float | None, float | None]] = []
        for i, (arc, arc_order) in enumerate(zip(self.arcs, self.order, strict=True)):
            jx = self.beams[arc_order[0][0]].jaw_x
            n, r = len(arc["mu"]), len(arc["rows"])
            out += [self.mu_bound(i)] * n
            out += [(jx[0] - sq.PARK_MM, jx[1])] * ((n + 1) * r)
            out += [(dao.MIN_GAP_MM, jx[1] - jx[0] + sq.PARK_MM)] * ((n + 1) * r)
        return out

    def fluence(self) -> np.ndarray:
        x = np.zeros(self.n)
        for b in self.beams:
            sl = np.zeros(b.cols.stop - b.cols.start)
            for s in b.segments:
                c, _da, _db = dao.transmit(s.a, s.b, b.rows, b.x0, b.x1, self.dlg_half, self.trans)
                sl += s.mu * c
            x[b.cols] += sl
        return x

    def grad(self, gx: np.ndarray) -> np.ndarray:
        parts = []
        for arc, arc_order in zip(self.arcs, self.order, strict=True):
            rows = arc["rows"]
            n, r = len(arc["mu"]), len(rows)
            gmu = np.zeros(n)
            ga_cp = np.zeros((n + 1, r))
            gg_cp = np.zeros((n + 1, r))
            for k, (bi, kk) in enumerate(arc_order):
                b = self.beams[bi]
                s = b.segments[kk]
                g = gx[b.cols]
                c, da, db = dao.transmit(s.a, s.b, b.rows, b.x0, b.x1, self.dlg_half, self.trans)
                gmu[k] = float(g @ c)
                ga = np.bincount(b.rows, weights=g * da * s.mu, minlength=len(s.a))[rows]
                gb = np.bincount(b.rows, weights=g * db * s.mu, minlength=len(s.a))[rows]
                # 段的 a ＝ (a_k ＋ a_k+1)／2、b ＝ (a_k ＋ g_k ＋ a_k+1 ＋ g_k+1)／2
                for cpi in (k, k + 1):
                    ga_cp[cpi] += 0.5 * (ga + gb)
                    gg_cp[cpi] += 0.5 * gb
            parts += [gmu, ga_cp.ravel(), gg_cp.ravel()]
        return np.concatenate(parts) if parts else np.zeros(0)

    def penalty(self) -> tuple[float, np.ndarray]:
        """相鄰控制點的葉片移動超過上限：Σ max(0, |Δ| − L)² ÷ (L² × 個數)。"""
        parts = []
        val, cnt = 0.0, 0
        for arc, lim in zip(self.arcs, self.max_move, strict=True):
            n = len(arc["mu"])
            a, g = arc["a"], arc["g"]
            b = a + g
            ga = np.zeros_like(a)
            gg = np.zeros_like(g)
            for side, arr in (("a", a), ("b", b)):
                d = np.diff(arr, axis=0)
                ex = np.maximum(np.abs(d) - lim, 0.0)
                val += float((ex * ex).sum()) / (lim * lim)
                gd = 2 * ex * np.sign(d) / (lim * lim)
                gcp = np.zeros_like(arr)
                gcp[1:] += gd
                gcp[:-1] -= gd
                ga += gcp  # a 動 → a 跟 b 都動
                if side == "b":
                    gg += gcp
                cnt += d.size
            parts += [np.zeros(n), ga.ravel(), gg.ravel()]
        grad = np.concatenate(parts) if parts else np.zeros(0)
        return val / max(cnt, 1), grad / max(cnt, 1)

    def enforce(self) -> float:
        """把相鄰控制點的葉片移動投影回上限以內（前後各掃一次；b 不小於 a ＋ 最小間隙）；回最大的修正量（mm）。
        懲罰只讓它接近上限，照射前要真的滿足。"""
        worst = 0.0
        for arc, lim in zip(self.arcs, self.max_move, strict=True):
            a = arc["a"].copy()
            b = a + arc["g"]
            for _ in range(2):
                for rng in (range(1, len(a)), range(len(a) - 2, -1, -1)):
                    for c in rng:
                        ref = c - 1 if rng.step == 1 else c + 1
                        a[c] = np.clip(a[c], a[ref] - lim, a[ref] + lim)
                        b[c] = np.clip(b[c], b[ref] - lim, b[ref] + lim)
                        b[c] = np.maximum(b[c], a[c] + dao.MIN_GAP_MM)
            worst = max(worst, float(np.abs(a - arc["a"]).max(initial=0.0)),
                        float(np.abs(b - arc["a"] - arc["g"]).max(initial=0.0)))  # fmt: skip
            arc["a"], arc["g"] = a, b - a
        self._write()
        return worst

    def cp_positions(self, arc_i: int, full_rows: int, park: float) -> tuple[np.ndarray, np.ndarray]:
        """這條弧每個控制點完整的葉片位置（沒在最佳化的列停在 jaw 後面）。"""
        arc = self.arcs[arc_i]
        n = len(arc["mu"])
        A = np.full((n + 1, full_rows), park)
        B = np.full((n + 1, full_rows), park)
        A[:, arc["rows"]] = arc["a"]
        B[:, arc["rows"]] = arc["a"] + arc["g"]
        return A, B


def arc_apertures(
    lays: list[ArcLayout], sets: list[BeamletSet], intensities: list[np.ndarray],
    fine: tuple[list[ArcLayout], list[BeamletSet]] | None = None, cps: list[arcgen.ArcCps] | None = None,
) -> tuple[list[dao.BeamApertures], list[list[tuple[int, int]]]]:  # fmt: skip
    """每個扇區 → `BeamApertures`（開口數 ＝ 扇區裡的控制點間隔數）；同一條弧共用 jaw 與葉片列。

    `fine`（細的扇區與它的子射束）：葉片序列照粗扇區的通量排，開口再依控制點分到細扇區 —— DAO 用細扇區的
    劑量矩陣，每一段開口的劑量是它附近角度的子射束算的（粗扇區中心最多差 ±20°，C 形這種形狀在不同角度投影
    差很多，模型會一直比真實樂觀）。

    `cps`（每條弧的控制點開口與每段 MU，`arcgen.generate` 長出來的）：不用通量排序列，直接用這些控制點。"""
    aps: list[dao.BeamApertures] = []
    order: list[list[tuple[int, int]]] = []
    out_lays, out_sets = fine if fine is not None else (lays, sets)
    col0 = {}
    c = 0
    for i, s in enumerate(out_sets):
        col0[i] = c
        c += s.n
    for ai, (lay, out_lay) in enumerate(zip(lays, out_lays, strict=True)):
        bounds = sets[lay.sectors[0]].beam.rows()
        if cps is not None:
            jx, jy = sq.jaws(cps[ai].segments(), bounds)
            arcgen.place_closed(cps[ai].a, cps[ai].b, max(-sq.LEAF_LIMIT_MM, jx[0] - sq.PARK_MM))
            all_segs = cps[ai].segments()
        else:
            per_sector = {si: sum(1 for x in lay.sector_of_segment if x == si) for si in lay.sectors}
            segs_by = {}
            for j, si in enumerate(lay.sectors):
                s = sets[si]
                segs = sequence_sector(intensities[si], s.x_edges, per_sector[si])
                if j % 2 == 1:
                    segs = segs[::-1]  # 交替方向：扇區交界的葉片不必跳回左邊
                segs_by[si] = segs
            all_segs = [x for si in lay.sectors for x in segs_by[si]]
            jx, jy = sq.jaws(all_segs, bounds)
            sq.park(all_segs, jx)
        if fine is not None or cps is not None:
            if len(out_lay.sector_of_segment) != len(all_segs):
                raise ValueError("細扇區的控制點跟粗扇區的不一樣")
            segs_by = {si: [] for si in out_lay.sectors}
            for k, seg in enumerate(all_segs):
                segs_by[out_lay.sector_of_segment[k]].append(seg)
        all_rows = [sets[si].row for si in lay.sectors] + [out_sets[si].row for si in out_lay.sectors]
        rows_all = np.unique(np.concatenate(all_rows)) if all_segs else np.zeros(0, int)
        in_y = (bounds[rows_all + 1] > jy[0]) & (bounds[rows_all] < jy[1]) if len(rows_all) else np.zeros(0, bool)
        open_rows = rows_all[in_y].astype(np.int64)
        arc_order = []
        for si in out_lay.sectors:
            s = out_sets[si]
            bi = len(aps)
            aps.append(dao.BeamApertures(
                beam_index=si, cols=slice(col0[si], col0[si] + s.n), rows=s.row.astype(np.int64),
                x0=np.clip(s.rects[:, 0], jx[0], jx[1]), x1=np.clip(s.rects[:, 1], jx[0], jx[1]),
                segments=segs_by[si], jaw_x=jx, jaw_y=jy, open_rows=open_rows,
            ))  # fmt: skip
            arc_order += [(bi, k) for k in range(len(segs_by[si]))]
        order.append(arc_order)
    return aps, order


def to_delivery(
    lays: list[ArcLayout], model: VmatModel, beam_model: dict[str, Any], *, fractions: int,
    iso: tuple[float, float, float], sad: float, position: str, bounds: list[float], machine: str = "",
    plan_label: str = "RTG-SUGGEST", jaw_tracking: bool = False,
) -> Delivery:  # fmt: skip
    """每條弧一個射束：控制點的葉片就是最佳化的控制點，兩個控制點之間的 MU ＝ 那一段的 MU。
    `jaw_tracking`：每個控制點的 jaw ＝ 那一刻開著的葉片的外框 ＋ `JAW_TRACK_MARGIN_MM`（不超過整條弧的 jaw），
    關著的葉片縫與穿透大多擋在 jaw 後面。"""
    beams = []
    for n, (lay, arc_order) in enumerate(zip(lays, model.order, strict=True), start=1):
        if not arc_order:
            continue
        ap0 = model.beams[arc_order[0][0]]
        jx, jy = ap0.jaw_x, ap0.jaw_y
        A, B = model.cp_positions(n - 1, len(bounds) - 1, max(-sq.LEAF_LIMIT_MM, jx[0] - sq.PARK_MM))
        mus = model.arcs[n - 1]["mu"]
        cps = []
        cum = 0.0
        bnd = np.asarray(bounds, dtype=np.float64)
        for i, ang in enumerate(lay.cp_angles):
            cjx, cjy = jx, jy
            if jaw_tracking:
                cjx, cjy = _tracked(A[i], B[i], bnd, jx, jy)
            cps.append(ControlPoint(cum, ang, lay.arc.collimator_deg, lay.arc.couch_deg, cjx, cjy,
                                    mlc_a=[float(v) for v in A[i]], mlc_b=[float(v) for v in B[i]]))  # fmt: skip
            if i < len(mus):
                cum += float(mus[i])
        if cum <= MIN_ARC_MU:
            continue  # 整條弧的 MU 被最佳化降到 0：不寫進計畫
        beams.append(Beam(
            number=n, name=lay.arc.name[:16], energy_mv=float(beam_model["energy_mv"]),
            fluence_mode=str(beam_model["fluence_mode"]), sad_mm=sad, isocenter_lps=iso, patient_position=position,
            mu=float(cum), control_points=cps, leaf_boundaries_mm=list(bounds), machine=machine,
            mlc_devices=list(beam_model.get("mlc_devices") or ["MLCX"]),
        ))  # fmt: skip
    return Delivery(beams=beams, fractions=fractions, plan_label=plan_label)


MIN_ARC_MU = 1e-3
JAW_TRACK_MARGIN_MM = 2.0
JAW_MIN_OPEN_MM = 5.0


def _tracked(a: np.ndarray, b: np.ndarray, bounds: np.ndarray, jx: tuple[float, float], jy: tuple[float, float]):  # type: ignore[no-untyped-def]
    """一個控制點跟著葉片開口的 jaw（開口外框 ＋ 邊距，夾在弧的 jaw 裡；全關 → 中間一小格）。"""
    gap = b - a
    rows = np.flatnonzero(gap > dao.MIN_GAP_MM + 0.1)
    m = JAW_TRACK_MARGIN_MM
    if not len(rows):
        cx = float(np.clip(0.0, jx[0], jx[1]))
        return (cx - JAW_MIN_OPEN_MM / 2, cx + JAW_MIN_OPEN_MM / 2), jy
    x0 = max(jx[0], float(a[rows].min()) - m)
    x1 = min(jx[1], float(b[rows].max()) + m)
    y0 = max(jy[0], float(bounds[rows.min()]) - m)
    y1 = min(jy[1], float(bounds[rows.max() + 1]) + m)
    return (x0, max(x1, x0 + JAW_MIN_OPEN_MM)), (y0, max(y1, y0 + JAW_MIN_OPEN_MM))


def checks(
    delivery: Delivery, *, max_leaf_mm_per_deg: float, fluence_mode: str, limits: dict[str, float] | None = None
) -> list[dict[str, Any]]:  # fmt: skip
    """VMAT 的可照射性：每度的葉片移動（雙層 MLC 兩層都看）、每度 MU、估計的照射時間（秒，所有弧加起來）。"""
    lim = limits or {"gantry_deg_s": GANTRY_DEG_PER_S, "leaf_mm_s": LEAF_MM_PER_S,
                     "dose_rate_mu_min": DOSE_RATE_MU_PER_MIN.get(fluence_mode.upper(), 600.0)}  # fmt: skip
    dr = lim["dose_rate_mu_min"] / 60.0
    worst_move, worst_mu, total = 0.0, 0.0, 0.0
    for b in delivery.beams:
        for c0, c1 in zip(b.control_points, b.control_points[1:], strict=False):
            dg = abs(((c1.gantry_deg - c0.gantry_deg + 180) % 360) - 180) or 1e-6
            mv = max(
                float(np.abs(np.subtract(y, x)).max())
                for x, y in ((c0.mlc_a, c1.mlc_a), (c0.mlc_b, c1.mlc_b), (c0.mlc2_a, c1.mlc2_a), (c0.mlc2_b, c1.mlc2_b))
                if x is not None and y is not None
            )
            mu = c1.cumulative_mu - c0.cumulative_mu
            worst_move = max(worst_move, mv / dg)
            worst_mu = max(worst_mu, mu / dg)
            total += max(dg / lim["gantry_deg_s"], mu / dr, mv / lim["leaf_mm_s"])
    return [
        {"check": "leaf_mm_per_deg", "ok": worst_move <= max_leaf_mm_per_deg * 1.05, "detail": round(worst_move, 2)},
        {"check": "mu_per_deg", "ok": worst_mu <= max_mu_per_deg(lim) * 1.001, "detail": round(worst_mu, 2),
         "limit": round(max_mu_per_deg(lim), 1)},
        {"check": "delivery_time_s", "ok": True, "detail": round(total, 1)},
    ]


def arcs_from_plan(delivery: Delivery) -> list[Arc]:
    """臨床計畫的弧（機架有轉的射束）。"""
    out = []
    for b in delivery.beams:
        cps = b.control_points
        steps = [((y.gantry_deg - x.gantry_deg + 180) % 360) - 180 for x, y in zip(cps, cps[1:], strict=False)]
        span = sum(abs(d) for d in steps)
        if span < 1.0:
            continue
        out.append(Arc(name=b.name[:16], start_deg=cps[0].gantry_deg, stop_deg=cps[-1].gantry_deg,
                       direction="cw" if sum(steps) >= 0 else "ccw", collimator_deg=cps[0].collimator_deg,
                       couch_deg=cps[0].couch_deg))  # fmt: skip
    return out


def default_arcs() -> list[Arc]:
    """兩條全弧（順、逆時針，准直器 30°／330°）。"""
    return [Arc("ARC1", 181.0, 179.0, "cw", 30.0), Arc("ARC2", 179.0, 181.0, "ccw", 330.0)]


def _travel_penalty(arr: np.ndarray, lim: float) -> tuple[float, np.ndarray, int]:
    """(控制點, 葉片) 的位置：相鄰控制點移動超過上限的平方和 ÷ L² 與梯度、個數。"""
    d = np.diff(arr, axis=0)
    ex = np.maximum(np.abs(d) - lim, 0.0)
    gd = 2 * ex * np.sign(d) / (lim * lim)
    g = np.zeros_like(arr)
    g[1:] += gd
    g[:-1] -= gd
    return float((ex * ex).sum()) / (lim * lim), g, d.size


def _project_travel(a: np.ndarray, b: np.ndarray, lim: float) -> tuple[np.ndarray, np.ndarray]:
    """相鄰控制點的移動投影回上限以內（前後各掃兩次；b ≥ a ＋ 最小間隙）。"""
    a, b = a.copy(), b.copy()
    for _ in range(2):
        for rng in (range(1, len(a)), range(len(a) - 2, -1, -1)):
            for c in rng:
                ref = c - 1 if rng.step == 1 else c + 1
                a[c] = np.clip(a[c], a[ref] - lim, a[ref] + lim)
                b[c] = np.clip(b[c], b[ref] - lim, b[ref] + lim)
                b[c] = np.maximum(b[c], a[c] + dao.MIN_GAP_MM)
    return a, b


class DualVmatModel(VmatModel):
    """雙層 MLC 的 VMAT：參數是每個控制點**兩層**葉片的位置（下層、上層各自的左位置 ＋ 開口寬）與每段的 MU。
    有效列的開口 ＝ 兩層的交集，段的開口照 `VmatModel` 用前後兩個控制點的平均；梯度依哪一層擋住分給那一層；
    葉片移動的懲罰與投影在每一層的葉片上做。"""

    def __init__(self, beams: list[dao.BeamApertures], n_beamlets: int, order: list[list[tuple[int, int]]],
                 max_move_mm: list[float], layers: Any) -> None:  # fmt: skip
        super().__init__(beams, n_beamlets, order, max_move_mm)
        self.lay = layers
        for i, (arc, arc_order) in enumerate(zip(self.arcs, self.order, strict=True)):
            rows = arc["rows"]
            park = self.beams[arc_order[0][0]].jaw_x[0] - sq.PARK_MM if arc_order else 0.0
            A, B = self.cp_positions(i, layers.rows, park)
            active = np.zeros(layers.rows, dtype=bool)
            active[rows] = True
            parts = [layers.split(A[c], B[c], active) for c in range(len(A))]
            full = [np.array([p[k] for p in parts]) for k in range(4)]
            lo = np.unique(layers.of_lower[rows]) if len(rows) else np.zeros(0, int)
            up_all = layers.of_upper[rows] if len(rows) else np.zeros(0, int)
            up = np.unique(up_all[up_all >= 0])
            arc["full"] = full  # (下 A, 下 B, 上 A, 上 B)，每個 (控制點, 葉片)
            arc["sel"] = (lo.astype(np.int64), up.astype(np.int64))
            full[1][:, lo] = np.maximum(full[1][:, lo], full[0][:, lo] + dao.MIN_GAP_MM)
            full[3][:, up] = np.maximum(full[3][:, up], full[2][:, up] + dao.MIN_GAP_MM)
        self._effective()

    def _effective(self) -> None:
        of_l, of_u = self.lay.of_lower, self.lay.of_upper
        for arc in self.arcs:
            if "full" not in arc:
                continue
            rows = arc["rows"]
            la, lb, ua, ub = arc["full"]
            ul = of_u[rows]
            ok = ul >= 0
            uu = np.maximum(ul, 0)
            ea = np.maximum(la[:, of_l[rows]], np.where(ok, ua[:, uu], -np.inf))
            eb = np.minimum(lb[:, of_l[rows]], np.where(ok, ub[:, uu], np.inf))
            arc["a"], arc["g"] = ea, eb - ea
        self._write()

    def _arc_params(self, arc: dict[str, Any]) -> np.ndarray:
        la, lb, ua, ub = arc["full"]
        lo, up = arc["sel"]
        return np.concatenate([arc["mu"], la[:, lo].ravel(), (lb - la)[:, lo].ravel(), ua[:, up].ravel(),
                               (ub - ua)[:, up].ravel()])  # fmt: skip

    def pack(self) -> np.ndarray:
        parts = []
        for arc in self.arcs:
            la, lb, ua, ub = arc["full"]
            lo, up = arc["sel"]
            parts += [arc["mu"], la[:, lo].ravel(), (lb - la)[:, lo].ravel(), ua[:, up].ravel(),
                      (ub - ua)[:, up].ravel()]  # fmt: skip
        return np.concatenate(parts) if parts else np.zeros(0)

    def unpack(self, v: np.ndarray) -> None:
        off = 0
        for arc in self.arcs:
            n = len(arc["mu"])
            arc["mu"] = np.maximum(v[off : off + n], 0.0)
            off += n
            la, lb, ua, ub = arc["full"]
            for xa, xb, sel in ((la, lb, arc["sel"][0]), (ua, ub, arc["sel"][1])):
                m = (n + 1) * len(sel)
                a = v[off : off + m].reshape(n + 1, len(sel))
                g = v[off + m : off + 2 * m].reshape(n + 1, len(sel))
                off += 2 * m
                xa[:, sel] = a
                xb[:, sel] = a + g
        self._effective()

    def bounds(self) -> list[tuple[float | None, float | None]]:
        out: list[tuple[float | None, float | None]] = []
        for i, (arc, arc_order) in enumerate(zip(self.arcs, self.order, strict=True)):
            jx = self.beams[arc_order[0][0]].jaw_x if arc_order else (-5.0, 5.0)
            n = len(arc["mu"])
            out += [self.mu_bound(i)] * n
            for sel in arc["sel"]:
                m = (n + 1) * len(sel)
                out += [(jx[0] - sq.PARK_MM, jx[1])] * m
                out += [(dao.MIN_GAP_MM, jx[1] - jx[0] + sq.PARK_MM)] * m
        return out

    def grad(self, gx: np.ndarray) -> np.ndarray:
        base = super().grad(gx)
        of_l, of_u = self.lay.of_lower, self.lay.of_upper
        out = []
        off = 0
        for arc in self.arcs:
            n, r = len(arc["mu"]), len(arc["rows"])
            gmu = base[off : off + n]
            ga = base[off + n : off + n + (n + 1) * r].reshape(n + 1, r)
            gg = base[off + n + (n + 1) * r : off + n + 2 * (n + 1) * r].reshape(n + 1, r)
            off += n + 2 * (n + 1) * r
            f_a, f_b = ga - gg, gg  # 對有效 a、b 的偏導數（b ＝ a ＋ g）
            rows = arc["rows"]
            la, lb, ua, ub = arc["full"]
            lo_i = of_l[rows]
            ul = of_u[rows]
            ok = ul >= 0
            uu = np.maximum(ul, 0)
            a_low = ~ok | (la[:, lo_i] >= np.where(ok, ua[:, uu], -np.inf))
            b_low = ~ok | (lb[:, lo_i] <= np.where(ok, ub[:, uu], np.inf))
            nl, nu = la.shape[1], ua.shape[1]
            g_la = np.zeros((n + 1, nl))
            g_lb = np.zeros((n + 1, nl))
            g_ua = np.zeros((n + 1, nu))
            g_ub = np.zeros((n + 1, nu))
            for c in range(n + 1):
                g_la[c] = np.bincount(lo_i, weights=np.where(a_low[c], f_a[c], 0.0), minlength=nl)
                g_lb[c] = np.bincount(lo_i, weights=np.where(b_low[c], f_b[c], 0.0), minlength=nl)
                g_ua[c] = np.bincount(uu[ok], weights=np.where(a_low[c], 0.0, f_a[c])[ok], minlength=nu)
                g_ub[c] = np.bincount(uu[ok], weights=np.where(b_low[c], 0.0, f_b[c])[ok], minlength=nu)
            lo, up = arc["sel"]
            out += [gmu, (g_la + g_lb)[:, lo].ravel(), g_lb[:, lo].ravel(), (g_ua + g_ub)[:, up].ravel(),
                    g_ub[:, up].ravel()]  # fmt: skip
        return np.concatenate(out) if out else np.zeros(0)

    def penalty(self) -> tuple[float, np.ndarray]:
        parts = []
        val, cnt = 0.0, 0
        for arc, lim in zip(self.arcs, self.max_move, strict=True):
            n = len(arc["mu"])
            la, lb, ua, ub = arc["full"]
            parts.append(np.zeros(n))
            for xa, xb, sel in ((la, lb, arc["sel"][0]), (ua, ub, arc["sel"][1])):
                va, gva, na = _travel_penalty(xa[:, sel], lim)
                vb, gvb, nb = _travel_penalty(xb[:, sel], lim)
                val += va + vb
                cnt += na + nb
                parts += [(gva + gvb).ravel(), gvb.ravel()]
        grad = np.concatenate(parts) if parts else np.zeros(0)
        return val / max(cnt, 1), grad / max(cnt, 1)

    def enforce(self) -> float:
        worst = 0.0
        for arc, lim in zip(self.arcs, self.max_move, strict=True):
            la, lb, ua, ub = arc["full"]
            for xa, xb, sel in ((la, lb, arc["sel"][0]), (ua, ub, arc["sel"][1])):
                if not len(sel):
                    continue
                pa, pb = _project_travel(xa[:, sel], xb[:, sel], lim)
                worst = max(worst, float(np.abs(pa - xa[:, sel]).max()), float(np.abs(pb - xb[:, sel]).max()))
                xa[:, sel], xb[:, sel] = pa, pb
        self._effective()
        return worst

    def layer_positions(self, arc_i: int) -> tuple[np.ndarray, ...]:
        return tuple(x.copy() for x in self.arcs[arc_i]["full"])
