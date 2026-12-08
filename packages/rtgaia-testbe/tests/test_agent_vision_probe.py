"""`scripts/agent-vision-probe.py`：圖上的 mm 刻度跟評分用的座標一致、題目可重現、評分算得對。

模型不在這裡跑：用照真值回答的假模型走完整個流程。
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def avp() -> Any:
    spec = importlib.util.spec_from_file_location("agent_vision_probe", ROOT / "scripts" / "agent-vision-probe.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _vol(avp: Any) -> Any:
    arr = np.zeros((20, 30, 40), np.float32)
    return avp.Vol(arr, np.array([-30.0, 10.0, -100.0]), np.array([1.5, 2.0, 2.5]))


@pytest.mark.parametrize("plane", ["axial", "coronal", "sagittal"])
def test_panel_pixels_sit_at_their_world_coordinates(avp: Any, plane: str) -> None:
    vol = _vol(avp)
    i, j, k = 7, 21, 13
    vol.arr[k, j, i] = 1.0
    x, y, z = vol.world([i, j, k])
    c = {"axial": z, "coronal": y, "sagittal": x}[plane]
    img, ext, title = avp._plane(vol, plane, c)
    h, v = avp._centers(ext, img.shape)
    row, col = np.argwhere(img > 0)[0]
    want = {"axial": (x, y), "coronal": (x, z), "sagittal": (y, z)}[plane]
    assert (h[col], v[row]) == pytest.approx(want)
    assert f"{c:.1f}" in title


def test_axial_is_radiological_and_coronal_has_the_head_up(avp: Any) -> None:
    vol = _vol(avp)
    _, ext, _ = avp._plane(vol, "axial", -100.0)
    assert ext[0] < ext[1]  # x（往病人左）向右增加：病人右邊在畫面左邊
    assert ext[2] > ext[3]  # y（往後）向下增加：前面在上
    _, ext, _ = avp._plane(vol, "coronal", 10.0)
    assert ext[2] < ext[3]  # z（往頭）向上增加


@pytest.mark.parametrize("cols", [1, 3])
def test_a_point_on_the_image_converts_back_to_the_world(avp: Any, tmp_path: Path, cols: int) -> None:
    """紅十字畫在已知的世界座標；在 PNG 上找到它、用 0–1000 的圖上座標換回 mm，要回到原點（差 < 2 mm）。"""
    from PIL import Image

    vol = _vol(avp)
    target = vol.world([7, 21, 13])
    panels = [avp.Panel(pl, float(target[ax])) for pl, ax in (("axial", 2), ("coronal", 1), ("sagittal", 0))]
    path = avp.draw(tmp_path / "x.png", vol, panels, cols, marker=target, panel_in=3.0)
    rgb = np.asarray(Image.open(path).convert("RGB")).astype(int)
    red = (rgb[..., 0] > 200) & (rgb[..., 1] < 60) & (rgb[..., 2] < 60)
    meta = json.loads(path.with_suffix(".json").read_text())
    assert [rgb.shape[1], rgb.shape[0]] == meta["size"]
    for panel in meta["panels"]:
        left, top, right, bottom = (int(round(v)) for v in panel["px"])
        rows, cols_ = np.nonzero(red[top:bottom, left:right])
        u, v = cols_.mean() + left + 0.5, rows.mean() + top + 0.5
        p = avp.image_point(path, u / rgb.shape[1] * 1000, v / rgb.shape[0] * 1000)
        assert p is not None and np.linalg.norm(p - target) < 2.0, (panel["plane"], p, target)
    assert avp.image_point(path, 0.5, 0.5) is None  # 左上角的邊框不在任何切面裡
    assert avp.point_of({"image": 1, "x": 0.5, "y": 0.5}, [path]) is None
    assert avp.point_of({"image": 2, "x": 500, "y": 500}, [path]) is None  # 沒有第 2 張圖


def test_rigid_residual(avp: Any) -> None:
    rc = avp.RegCase("x", _vol(avp), None, None, np.eye(4), np.random.default_rng(0).normal(size=(50, 3)) * 40,
                     np.zeros(3), np.zeros((3, 2)))  # fmt: skip
    a = avp.rigid(np.array([3.0, -2.0, 4.0]), np.array([10.0, -5.0, 3.0]), rc.center)
    assert rc.residual(a) > 5.0
    assert rc.residual(np.linalg.inv(a) @ a) == pytest.approx(0.0, abs=1e-6)
    t = avp.rigid(np.zeros(3), np.array([3.0, 4.0, 0.0]), rc.center)
    assert rc.residual(t) == pytest.approx(5.0, abs=0.01)


def test_parse_json_takes_the_last_object(avp: Any) -> None:
    text = 'I think {"x": 1} is wrong.\n```json\n{"x": 2, "y": 3.5, "z": -4}\n```'
    assert avp.parse_json(text) == {"x": 2, "y": 3.5, "z": -4}
    assert avp.parse_json("no json") is None
    assert avp.point_of({"x": "1", "y": 2, "z": 3}) is not None
    assert avp.point_of({"x": 1, "y": 2}) is None


def _phantom(tmp: Path) -> Path:
    """一個 NIfTI 病例：身體（水）裡一顆球形「肝」（120 HU），還有夠大的軟組織讓 leak 有東西可以多包。"""
    import SimpleITK as sitk

    folder = tmp / "s0001"
    (folder / "segmentations").mkdir(parents=True)
    zz, yy, xx = np.indices((60, 80, 80))
    body = ((xx - 40) ** 2 + (yy - 40) ** 2) < 35**2
    organ = ((xx - 50) ** 2 + (yy - 35) ** 2 + (zz - 30) ** 2) < 15**2
    ct = np.where(body, 40.0, -1000.0) + np.where(organ, 80.0, 0.0)
    for arr, name, dtype in ((ct, "ct.nii.gz", np.int16), (organ, "segmentations/liver.nii.gz", np.uint8)):
        img = sitk.GetImageFromArray(arr.astype(dtype))
        img.SetSpacing((1.5, 1.5, 1.5))
        img.SetOrigin((-60.0, -60.0, -45.0))
        sitk.WriteImage(img, str(folder / name))
    return folder


class Truthful:
    """照真值回答的假模型（看的是測試給它的答案，不看圖）。"""

    name = "fake"

    def __init__(self) -> None:
        self.reply: dict[str, Any] = {}
        self.images: list[list[Path]] = []

    def ask(self, images: list[Path], prompt: str) -> dict[str, Any]:
        self.images.append(images)
        return {"text": json.dumps(self.reply)}


def test_locate_and_errors_score_a_truthful_model(avp: Any, tmp_path: Path) -> None:
    sub = avp.Subject("s0001", _phantom(tmp_path))
    assert [s.sid for s in avp.subjects(tmp_path)] == ["s0001"]
    assert avp.organ_ok(sub.folder / "segmentations" / "liver.nii.gz")
    mask = sub.mask("liver")
    k, j, i = np.nonzero(mask.arr)
    centre = mask.world([i.mean(), j.mean(), k.mean()])
    fake = Truthful()
    fake.reply = {"x": centre[0], "y": centre[1], "z": centre[2]}
    out = tmp_path / "out"
    [row] = avp.task_locate(fake, [(sub, "liver")], out, rounds=1)
    assert row["first_inside"] and row["first_mm"] == 0.0
    assert all(p.is_file() for p in fake.images[0])
    fake.reply = {"x": centre[0] + 60, "y": centre[1], "z": centre[2]}
    [row] = avp.task_locate(fake, [(sub, "liver")], out, rounds=1)
    assert not row["first_inside"] and row["first_mm"] > 30

    # 圖上指位置的答法：指冠狀切面上器官中心的位置（冠狀切面過身體中心，器官球在那一層也有）
    meta = json.loads(fake.images[0][1].with_suffix(".json").read_text())
    cor = meta["panels"][0]
    left, top, right, bottom = cor["px"]
    u = left + (centre[0] - cor["xlim"][0]) / (cor["xlim"][1] - cor["xlim"][0]) * (right - left)
    v = bottom - (centre[2] - cor["ylim"][0]) / (cor["ylim"][1] - cor["ylim"][0]) * (bottom - top)
    fake.reply = {"image": 2, "x": u / meta["size"][0] * 1000, "y": v / meta["size"][1] * 1000}
    [row] = avp.task_locate(fake, [(sub, "liver")], out, rounds=1, answer="image")
    assert row["first_inside"], row

    # 第 0 題是 leak、第 1 題是 miss；回錯的那一塊的中心 → 種類對、點命中
    for n, kind in ((0, "leak"), (1, "miss")):
        rng = np.random.default_rng([7, n])
        _, region = avp.corrupt(sub.ct()[0], mask, kind, 15.0, rng)
        rk, rj, ri = np.nonzero(region.arr)
        p = region.world([ri.mean(), rj.mean(), rk.mean()])
        fake.reply = {"error": kind, "x": p[0], "y": p[1], "z": p[2]}
        [row] = avp.task_errors(fake, [(sub, "liver")], out, 15.0, 7, n)
        assert row["truth"] == kind and row["correct"] and row["point_hit"], row
        assert row["region_cc"] >= 2.0


def test_corrupt_only_touches_its_side(avp: Any, tmp_path: Path) -> None:
    sub = avp.Subject("s0001", _phantom(tmp_path))
    ct, mask = sub.ct()[0], sub.mask("liver")
    leak, region = avp.corrupt(ct, mask, "leak", 15.0, np.random.default_rng(1))
    assert not (region.arr & mask.arr).any() and (leak.arr == (mask.arr | region.arr)).all()
    miss, region = avp.corrupt(ct, mask, "miss", 15.0, np.random.default_rng(1))
    assert (region.arr <= mask.arr).all() and (miss.arr == (mask.arr & ~region.arr)).all()
