"""結構的子取樣點：位置、三線性權重、跟體素中心比較靶區邊緣的劑量，以及最佳化問題在點上評估。"""

from __future__ import annotations

import numpy as np
import pytest
from rtgaia_dosecalc.planning import sampling


def test_points_and_trilinear_weights_reproduce_a_linear_field() -> None:
    sub = np.zeros((3, 4, 5), dtype=np.uint8)
    sub[1, 2, 3] = 0b10000001  # 第 0 個（全部 −0.25）與第 7 個（全部 ＋0.25）子取樣點
    pts, home = sampling.points(sub)
    assert pts.tolist() == [[0.75, 1.75, 2.75], [1.25, 2.25, 3.25]]
    assert home.tolist() == [np.ravel_multi_index((1, 2, 3), sub.shape)] * 2
    assert sampling.count(sub) == 2 and sampling.usable(sub)
    kk, jj, ii = np.meshgrid(np.arange(3), np.arange(4), np.arange(5), indexing="ij")
    field = (2.0 * kk + 3.0 * jj - ii).astype(np.float32)
    got = sampling.sample_numpy(field, sub)
    want = [2 * p[0] + 3 * p[1] - p[2] for p in pts]
    assert got == pytest.approx(want), "線性場的三線性內插是精確的"
    field[0, 1, 2] = np.nan  # 第一個點的一個鄰居是空氣：其他七個加權
    assert np.isfinite(sampling.sample_numpy(field, sub)).all()


@pytest.mark.parametrize(("radius", "gradient"), [(2.6, 4.0), (3.4, 3.0)])
def test_sub_points_agree_with_the_viewer_dvh(radius, gradient) -> None:  # type: ignore[no-untyped-def]
    """小球形靶區、劑量從中心往外陡降。檢視器的 DVH：結構的細點（這裡每 1/4 體素）在劑量網格上三線性內插。
    計算網格的遮罩（體素過半在裡面）＋ 體素中心 → D95 偏高、比檢視器樂觀；子取樣點跟檢視器接近得多。"""
    from rtgaia_core.dvh import trilinear_sample

    n = 15
    c = np.arange(n) - n // 2
    kk, jj, ii = np.meshgrid(c, c, c, indexing="ij")
    dose = (30.0 - gradient * np.sqrt(kk**2 + jj**2 + ii**2)).astype(np.float32)
    sub = np.zeros((n, n, n), dtype=np.uint8)
    for b, (dx, dy, dz) in enumerate(sampling.OFFSETS):
        inside = ((kk + dz) ** 2 + (jj + dy) ** 2 + (ii + dx) ** 2) <= radius**2
        sub |= inside.astype(np.uint8) << b
    centre_mask = np.unpackbits(sub[..., None], axis=-1).sum(axis=-1) >= 4  # 跟計算網格的遮罩同一個規則
    f = np.arange(-radius, radius + 1e-9, 0.25)
    fk, fj, fi = np.meshgrid(f, f, f, indexing="ij")
    inside = fk**2 + fj**2 + fi**2 <= radius**2
    viewer = np.percentile(trilinear_sample(dose, np.stack([fi[inside], fj[inside], fk[inside]], 1) + n // 2)[0], 5)
    d_centre = float(np.percentile(dose[centre_mask], 5))
    d_sub = float(np.percentile(sampling.sample_numpy(dose, sub), 5))
    assert abs(d_sub - viewer) < 0.5 * abs(d_centre - viewer), (d_sub, d_centre, viewer)
    assert d_centre > viewer + 0.2, "體素中心看不到邊緣：D95 比檢視器樂觀"


def test_problem_terms_use_the_sub_points() -> None:
    cp = pytest.importorskip("cupy")
    try:
        cp.zeros(1)
    except Exception:  # noqa: BLE001 — 沒有 GPU
        pytest.skip("沒有 GPU")
    from rtgaia_dosecalc.planning import goals as gl
    from rtgaia_dosecalc.planning import objectives as ob
    from rtgaia_dosecalc.planning import problem as pr

    shape = (9, 9, 9)
    mask = np.zeros(shape, dtype=bool)
    mask[3:6, 3:6, 3:6] = True
    sub = np.zeros(shape, dtype=np.uint8)
    sub[mask] = 0xFF
    body = np.ones(shape, dtype=bool)
    rho = np.ones(shape, dtype=np.float32)
    goal, _ = gl.check_goal({"goal_id": "g1", "structure_id": "ptv", "structure": "PTV", "metric": "dose_at_volume",
                             "op": ">=", "value": 20, "params": {"volume": 95}, "role": "objective"})  # fmt: skip
    pp = pr.build([goal], {"ptv": mask, "body": body}, [{"structure_id": "ptv", "dose_gy": 20.0}],
                  spacing=(2.5, 2.5, 2.5), rho=rho, body_id="body", nto={"enabled": False},
                  subs={"ptv": sub})  # fmt: skip
    smp = pp.samplers["ptv"]
    assert smp.n == 27 * 8 and smp.point_cc == pytest.approx(2.5**3 / 1000 / 8)
    (term,) = [t for t in pp.terms if t.goal_id == "g1"]
    assert term.sampler is smp
    # 劑量在 VOI：靶區體素 20 Gy、外面 0 → 子取樣點靠邊的內插到外面的 0，比 20 低 → 懲罰 > 0、梯度落在 VOI 上
    flat = np.zeros(int(np.prod(shape)), dtype=np.float32)
    flat[np.flatnonzero(mask.ravel())] = 20.0
    d = cp.asarray(flat[pp.voi])
    val, grad = ob.value_grad(term, d)
    assert val > 0 and grad.shape == d.shape and float(cp.abs(grad).sum()) > 0
    # 體素中心的版本看不到：全部剛好 20 Gy → 沒有懲罰
    (plain,) = ob.terms_for(goal, pp.rows["ptv"], int(pp.rows["ptv"].size), 2.5**3 / 1000)
    assert ob.value_grad(plain, d)[0] == pytest.approx(0.0)


def test_point_form_carries_its_volume_and_grid_shape() -> None:
    shape = (3, 4, 5)
    pts = np.array([[1.0, 2.0, 3.0, 0.004], [0.5, 1.5, 2.5, 0.004]], dtype=np.float32)
    assert sampling.is_points(pts) and sampling.count(pts) == 2 and sampling.usable(pts)
    assert sampling.point_cc(pts, 1.0) == pytest.approx(0.004)
    got, home = sampling.points(pts, shape)
    assert got.tolist() == [[1.0, 2.0, 3.0], [0.5, 1.5, 2.5]]
    assert home.tolist() == [np.ravel_multi_index((1, 2, 3), shape), np.ravel_multi_index((0, 2, 2), shape)]
    with pytest.raises(ValueError):
        sampling.points(pts)
    nb = sampling.neighbours(pts, shape)
    assert nb.shape == shape and nb[1, 2, 3] and nb[0, 1, 2] and nb.sum() == 8 + 8 - 1  # 兩組 8 個角共用一個
    kk, jj, ii = np.meshgrid(np.arange(3), np.arange(4), np.arange(5), indexing="ij")
    field = (2.0 * kk + 3.0 * jj - ii).astype(np.float32)
    assert sampling.sample_numpy(field, pts) == pytest.approx([2 + 6 - 3, 1 + 4.5 - 2.5])


def _sphere_case(radius_mm: float, *, slices: int | None = None):  # type: ignore[no-untyped-def]
    """1 mm 的結構網格上的小球（或只留中間幾張切片的薄片）、2.5 mm 的計算網格、從中心往外陡降的劑量。"""
    from types import SimpleNamespace

    from rtgaia_geom import Grid

    eye = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    mg = Grid(size=(60, 60, 60), spacing=(1.0, 1.0, 1.0), origin=(-29.5, -29.5, -29.5), direction=eye,
              frame_of_reference_uid="1.2.3")  # fmt: skip
    c = np.arange(60) - 29.5
    zz, yy, xx = np.meshgrid(c, c, c, indexing="ij")
    block = (xx**2 + yy**2 + zz**2 <= radius_mm**2).astype(np.uint8)
    if slices is not None:
        keep = np.zeros(60, dtype=bool)
        keep[30 - slices // 2 : 30 - slices // 2 + slices] = True
        block[~keep] = 0
    st = SimpleNamespace(frame_of_reference_uid="1.2.3", offset_ijk=(0, 0, 0), block=block, structure_id="s", name="S")
    session = SimpleNamespace(
        structure=lambda sid, frame: st, mask_grid_for=lambda f: SimpleNamespace(grid=mg), frame_groups=[]
    )
    calc = Grid(size=(24, 24, 24), spacing=(2.5, 2.5, 2.5), origin=(-28.75, -28.75, -28.75), direction=eye,
                frame_of_reference_uid="1.2.3")  # fmt: skip
    g = (np.arange(24) * 2.5) - 28.75
    gz, gy, gx = np.meshgrid(g, g, g, indexing="ij")
    dose = (30.0 - 2.0 * np.sqrt(gx**2 + gy**2 + gz**2)).astype(np.float32)
    return session, st, mg, calc, dose


@pytest.mark.parametrize(("radius", "slices"), [(6.2, None), (4.0, None), (9.0, 2)])
def test_reported_dose_is_the_viewer_dvh(radius, slices) -> None:  # type: ignore[no-untyped-def]
    """最佳化報的 D95／D98 跟檢視器的 DVH 同一組點、同一個內插：小球（SRS 約 0.3–1 cc）與只有兩張切片的薄片
    （以前子取樣點落空、退回體素中心 → 報 59、檢視器 54）。"""
    from rtgaia_core.dvh import DvhTarget, sample_dose_for_target
    from rtgaia_core.planning_jobs import rasterize

    session, st, mg, calc, dose = _sphere_case(radius, slices=slices)
    _mask, sub = rasterize(session, "s", calc, "1.2.3", with_sub=True)
    assert sampling.is_points(sub) and sampling.count(sub) == int(st.block.sum())
    assert sampling.point_cc(sub, 2.5**3 / 1000) == pytest.approx(0.001)
    plan = sampling.sample_numpy(dose, sub)
    eye = np.eye(4)
    target = DvhTarget("s", "S", (255, 0, 0), st.block, (0, 0, 0), mg, eye)
    viewer, inside = sample_dose_for_target(target, dose, calc, eye)
    assert inside.all()
    for q in (2, 5, 50):
        assert np.percentile(plan, q) == pytest.approx(np.percentile(viewer, q), abs=1e-4)


def test_points_sit_at_the_structure_voxel_centres_in_world_space() -> None:
    """不對稱的結構（偏移、各軸間距不同、兩個網格的原點不同），劑量是世界座標的線性場：每個取樣點內插出來的值 ＝
    結構體素中心的世界座標代進線性場 —— 軸的順序或半個體素的位移錯了都會抓到（對稱的球看不出軸弄反）。"""
    from types import SimpleNamespace

    from rtgaia_core.planning_jobs import rasterize
    from rtgaia_geom import Grid

    eye = (1, 0, 0, 0, 1, 0, 0, 0, 1)
    mg = Grid(size=(50, 40, 30), spacing=(0.8, 1.1, 2.0), origin=(-12.3, 4.1, -20.0), direction=eye,
              frame_of_reference_uid="1.2.3")  # fmt: skip
    block = np.zeros((6, 5, 9), dtype=np.uint8)  # (k, j, i)：L 形
    block[:, :2, :] = 1
    block[:3, :, :3] = 1
    off = (17, 9, 11)
    st = SimpleNamespace(frame_of_reference_uid="1.2.3", offset_ijk=off, block=block)
    session = SimpleNamespace(
        structure=lambda sid, frame: st, mask_grid_for=lambda f: SimpleNamespace(grid=mg), frame_groups=[]
    )
    calc = Grid(size=(20, 24, 18), spacing=(2.5, 3.0, 2.0), origin=(-14.0, 0.0, -21.0), direction=eye,
                frame_of_reference_uid="1.2.3")  # fmt: skip
    _mask, pts = rasterize(session, "s", calc, "1.2.3", with_sub=True)
    assert sampling.is_points(pts) and len(pts) == int(block.sum())
    kk, jj, ii = np.meshgrid(np.arange(18), np.arange(24), np.arange(20), indexing="ij")
    world = calc.index_to_world(np.stack([ii, jj, kk], axis=-1).reshape(-1, 3).astype(np.float64))
    field = (3.0 * world[:, 0] - 2.0 * world[:, 1] + 0.5 * world[:, 2]).reshape(18, 24, 20).astype(np.float64)
    got = sampling.sample_numpy(field, pts)
    k, j, i = np.nonzero(block)
    centres = mg.index_to_world(np.stack([i, j, k], axis=1).astype(np.float64) + np.asarray(off, dtype=np.float64))
    want = 3.0 * centres[:, 0] - 2.0 * centres[:, 1] + 0.5 * centres[:, 2]
    assert np.sort(got) == pytest.approx(np.sort(want), abs=1e-3)


def test_large_structures_are_thinned_but_keep_their_volume(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """身體這種大結構：每軸等間隔抽樣到上限以下，點數 × 每點體積 ＝ 結構體積（D0.03cc、V20 這類照樣對）。"""
    from rtgaia_core.planning_jobs import rasterize

    session, st, mg, calc, dose = _sphere_case(9.0)
    full = rasterize(session, "s", calc, "1.2.3", with_sub=True)[1]
    monkeypatch.setattr(sampling, "MAX_POINTS", 500)
    _mask, pts = rasterize(session, "s", calc, "1.2.3", with_sub=True)
    n_vox = int(st.block.sum())
    assert n_vox > 500 and sampling.is_points(pts) and 0 < len(pts) <= 500
    assert sampling.point_cc(pts, 1.0) * len(pts) == pytest.approx(n_vox * 0.001)
    assert len(full) == n_vox
    thin, every = sampling.sample_numpy(dose, pts), sampling.sample_numpy(dose, full)
    assert float(np.mean(thin)) == pytest.approx(float(np.mean(every)), abs=0.3)
    assert float(thin.max()) <= float(every.max()) + 1e-6


def test_thinned_body_still_sees_hot_spots_between_its_points(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """抽樣過的大結構：熱點落在點之間，點上的 D0.03cc 比檢視器低很多（一個胸腔的計畫 124.8 對 136 Gy），
    而且比它裡面的器官還低。最大劑量另外看計算網格的子取樣點 → 跟檢視器（全部的點）接近。"""
    from rtgaia_core.planning_jobs import rasterize
    from rtgaia_dosecalc.planning import goals as gl

    session, st, mg, calc, _dose = _sphere_case(9.0)
    full = rasterize(session, "s", calc, "1.2.3", with_sub=True)[1]
    monkeypatch.setattr(sampling, "MAX_POINTS", 40)
    mask, pts = rasterize(session, "s", calc, "1.2.3", with_sub=True)
    assert sampling.coarse(pts) and not sampling.coarse(full)
    # 背景 10 Gy，一個計算體素的尖峰：挑點最看不到的那個體素
    inner = np.argwhere(mask)
    inner = inner[np.all((inner >= 9) & (inner <= 14), axis=1)]
    seen = []
    for k, j, i in inner:
        spike = np.zeros(mask.shape)
        spike[k, j, i] = 1.0
        seen.append(float(sampling.sample_numpy(spike, pts).max()))
    k, j, i = inner[int(np.argmin(seen))]
    dose = np.full(mask.shape, 10.0)
    dose[k, j, i] = 210.0
    goal, _ = gl.check_goal({"goal_id": "g", "structure_id": "s", "structure": "S", "metric": "max", "op": "<=",
                             "value": 20, "params": {"near_max_cc": 0.03}})  # fmt: skip
    viewer = gl.evaluate([goal], {"s": gl.StructureDoses(sampling.sample_numpy(dose, full), 0.001)})[0]["value"]
    thin = gl.StructureDoses(sampling.sample_numpy(dose, pts), sampling.point_cc(pts, 1.0))
    before = gl.evaluate([goal], {"s": thin})[0]["value"]
    vcc = 2.5**3 / 1000
    thin.near_max = lambda cc, floor: sampling.peak_near_max(dose, mask, vcc, cc, floor)
    (after,) = gl.evaluate([goal], {"s": thin})
    assert viewer - before > 10, (viewer, before)
    assert abs(after["value"] - viewer) < 0.15 * (viewer - before) and after["status"] == "fail", (after, viewer)
    # 門檻只是省事：結果 ≥ 門檻時跟不設門檻一樣
    assert sampling.peak_near_max(dose, mask, vcc, 0.03, before) == sampling.peak_near_max(dose, mask, vcc, 0.03, -1e9)
    # VOI 的版本（最佳化的評估用）：VOI 外的體素是 NaN、不參與
    voi = np.flatnonzero(mask.ravel())
    peak = sampling.Peak(mask=mask, voi=voi, voxel_cc=vcc)
    assert peak.near_max(dose.ravel()[voi], 0.03, before) == pytest.approx(after["value"], rel=0.05)


def test_coarse_body_hot_spot_terms_use_voxel_centres() -> None:
    """抽樣過的身體：最大劑量的懲罰項用體素中心（熱點不會躲在點之間），平均這類照樣在點上；評估帶 `near_max`。"""
    cp = pytest.importorskip("cupy")
    try:
        cp.zeros(1)
    except Exception:  # noqa: BLE001 — 沒有 GPU
        pytest.skip("沒有 GPU")
    from rtgaia_dosecalc.planning import fmo
    from rtgaia_dosecalc.planning import goals as gl
    from rtgaia_dosecalc.planning import problem as pr

    shape = (9, 9, 9)
    body = np.ones(shape, dtype=bool)
    ptv = np.zeros(shape, dtype=bool)
    ptv[3:6, 3:6, 3:6] = True
    k, j, i = np.meshgrid(np.arange(1, 8, 3), np.arange(1, 8, 3), np.arange(1, 8, 3), indexing="ij")
    sub = np.column_stack([k.ravel(), j.ravel(), i.ravel(), np.full(k.size, 0.4), np.full(k.size, 3)])
    sub = sub.astype(np.float32)
    hot, _ = gl.check_goal({"goal_id": "hot", "structure_id": "body", "structure": "Body", "metric": "max",
                            "op": "<=", "value": 66, "role": "constraint"})  # fmt: skip
    mean, _ = gl.check_goal({"goal_id": "mean", "structure_id": "body", "structure": "Body", "metric": "mean",
                             "op": "<=", "value": 20})  # fmt: skip
    pp = pr.build([hot, mean], {"ptv": ptv, "body": body}, [{"structure_id": "ptv", "dose_gy": 60.0}],
                  spacing=(2.5, 2.5, 2.5), rho=np.ones(shape, dtype=np.float32), body_id="body",
                  nto={"enabled": False}, subs={"body": sub})  # fmt: skip
    smp = pp.samplers["body"]
    assert smp.peak is not None
    (t_hot,) = [t for t in pp.terms if t.goal_id == "hot"]
    (t_mean,) = [t for t in pp.terms if t.goal_id == "mean"]
    assert t_hot.sampler is None and int(t_hot.rows.size) == body.sum()
    assert t_mean.sampler is smp
    sd = fmo.structure_doses(fmo.Problem(A=None, terms=pp.terms, goals=[hot, mean], rows=pp.rows,
                                         voxel_cc=2.5**3 / 1000, samplers=pp.samplers), "body",
                             np.full(len(pp.voi), 10.0))  # fmt: skip
    assert sd.near_max is not None and sd.near_max(0.03, 5.0) == pytest.approx(10.0)


def test_inside_lists_structures_within_a_large_one() -> None:
    body = np.zeros((6, 6, 6), dtype=bool)
    body[1:5, 1:5, 1:5] = True
    organ = np.zeros_like(body)
    organ[2:4, 2:4, 2:4] = True
    edge = np.zeros_like(body)
    edge[0:3, 2:4, 2:4] = True  # 一半在身體外
    masks = {"body": body, "organ": organ, "edge": edge, "empty": np.zeros_like(body)}
    assert sampling.inside("body", masks) == ("organ",)


def test_air_in_a_target_is_left_out_not_counted_as_zero_dose() -> None:
    """Monte Carlo 的劑量在空氣是 NaN（肺癌的 CTV 裡有支氣管）。以前評估前先把 NaN 換成 0：貼著空氣的子取樣點
    內插到 0，CTV D99 報 42 Gy（照 NaN 不參與算是 58.5）、最佳化的 MC 修正輪還以為覆蓋不夠而一直加劑量。
    現在跟檢視器的 DVH 一樣：NaN 鄰居不參與，八個鄰居都是空氣的點不算。"""
    cp = pytest.importorskip("cupy")
    try:
        cp.zeros(1)
    except Exception:  # noqa: BLE001 — 沒有 GPU
        pytest.skip("沒有 GPU")
    from rtgaia_dosecalc.planning import fmo
    from rtgaia_dosecalc.planning import goals as gl
    from rtgaia_dosecalc.planning import problem as pr

    shape = (12, 12, 12)
    mask = np.zeros(shape, dtype=bool)
    mask[2:10, 2:10, 2:10] = True
    sub = np.zeros(shape, dtype=np.uint8)
    sub[mask] = 0xFF
    goals = [gl.check_goal({"goal_id": gid, "structure_id": sid, "structure": sid, "metric": "dose_at_volume",
                            "op": ">=", "value": 59, "params": {"volume": 99}, "role": "constraint"})[0]
             for gid, sid in (("g1", "ctv"), ("g2", "box"))]  # fmt: skip
    masks = {"ctv": mask, "box": mask.copy(), "body": np.ones(shape, dtype=bool)}
    pp = pr.build(goals, masks, [{"structure_id": "ctv", "dose_gy": 60.0}], spacing=(4.0, 4.0, 4.0),
                  rho=np.ones(shape, dtype=np.float32), body_id="body", nto={"enabled": False},
                  subs={"ctv": sub})  # fmt: skip
    assert "ctv" in pp.samplers and "box" not in pp.samplers, "一個用子取樣點、一個用體素中心"
    P = fmo.Problem(A=None, terms=pp.terms, goals=goals, rows=pp.rows, voxel_cc=0.064, samplers=pp.samplers)
    dose = np.full(shape, 60.0, dtype=np.float32)
    dose[5:7, 5:7, 5:7] = np.nan  # CTV 中間一段支氣管
    d_voi = dose.ravel()[pp.voi]
    got = {r["goal_id"]: r["value"] for r in fmo.evaluate(P, d_voi)}
    assert got["g1"] == pytest.approx(60.0) and got["g2"] == pytest.approx(60.0), got
    old = {r["goal_id"]: r["value"] for r in fmo.evaluate(P, np.nan_to_num(d_voi))}
    assert old["g1"] < 50 and old["g2"] == pytest.approx(0.0), "以前的做法（NaN → 0）確實會報低"
    # 八個鄰居都是空氣的點：不算（不是 0）
    pts = fmo.sample(P, "ctv", d_voi)
    assert np.isnan(pts).any() and np.nanmin(pts) == pytest.approx(60.0)
    assert gl.metric_value(goals[0], np.array([60.0, np.nan, 60.0]), 0.1) == pytest.approx(60.0)


def test_isolated_near_air_voxels_on_the_skin_are_not_reported() -> None:
    """皮膚邊上幾乎是空氣的孤立體素（0.025 g/cm³、26 個鄰居 18 個是空氣）：Monte Carlo 的介質劑量雜訊大（一個
    VMAT 計畫 80 Gy，其他地方最高 68），周圍的點內插只拿到它、整片變熱點。不報 → 身體的最大劑量回到組織的值。
    平的皮膚表面、密度高的孤立體素（床板、bolus）照樣報。"""
    from types import SimpleNamespace

    from rtgaia_dosecalc.planning.package import air_edge, not_reported
    from rtgaia_dosecalc.planning.step_and_shoot import _voi_known

    rho = np.zeros((9, 9, 9), dtype=np.float32)
    rho[:, :, :4] = 1.0  # 身體佔 i < 4，表面是 i = 3 那一面
    rho[2, 2, 3] = 0.05  # 表面上的低密度體素：平的一面，只有 9 個鄰居是空氣
    rho[6, 6, 4] = 0.025  # 表面外凸出一個幾乎是空氣的體素
    rho[2, 6, 6] = 0.6  # 離開身體、密度高的孤立體素（床板）
    mat = np.where(rho > 0, 1, 0)
    inp = SimpleNamespace(report=None)
    air = not_reported(inp, rho, mat)  # type: ignore[arg-type]
    assert air[6, 6, 4] and not air[2, 2, 3] and not air[2, 6, 6] and not air[4, 4, 3]
    assert int(air_edge((rho < 0.02), rho).sum()) == 1
    # 封包有範圍時，範圍外也算進「四周是空氣」
    report = np.ones_like(rho, dtype=bool)
    report[:, :, 5:] = False
    assert not_reported(SimpleNamespace(report=report), rho, mat)[2, 6, 6]  # type: ignore[arg-type]

    dose = np.where(rho >= 0.02, 60.0, np.nan).astype(np.float32)
    dose[6, 6, 4] = 80.0
    kk, jj, ii = np.nonzero(rho >= 0.02)
    pts = np.concatenate([np.stack([kk, jj, ii], 1) + np.array([dz, dy, dx]) for dx, dy, dz in sampling.OFFSETS])
    sub = np.concatenate([pts, np.full((len(pts), 1), 0.001)], axis=1).astype(np.float32)
    assert np.nanmax(sampling.sample_numpy(dose, sub)) == pytest.approx(80.0)
    assert np.nanmax(sampling.sample_numpy(np.where(air, np.nan, dose), sub)) == pytest.approx(60.0)
    # 最佳化的評估（Monte Carlo 修正輪與最後判定）用同一份：不報的體素是 NaN
    voi = np.flatnonzero(rho.ravel() >= 0.02)
    v = _voi_known(dose, voi, air)
    assert np.isnan(v[voi == np.ravel_multi_index((6, 6, 4), rho.shape)]).all()
    assert np.isfinite(v).sum() == len(voi) - 1
