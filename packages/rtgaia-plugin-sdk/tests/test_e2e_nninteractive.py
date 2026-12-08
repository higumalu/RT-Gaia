"""nnInteractive plugin（fake 引擎）：一個互動 session 走完契約（開 → 互動 → 關 → job 完成）；只有開 session 的人能用；
提示的格式檢查；影像不在結構的網格上時取樣過去；閒置自動結束。"""

from __future__ import annotations

import base64
import sys
import threading
import time
from typing import Any

import httpx
import numpy as np
import pytest
from conftest import Served, load_plugin_app
from rtgaia_plugin_sdk.check import CheckReport, phantom, run_check

pytestmark = pytest.mark.e2e

ME = {"X-RTGaia-Actor": "plugin-check", "X-RTGaia-Role": "contourer"}
MODULE = "example_plugin_nninteractive_plugin"


@pytest.fixture
def nni(artifacts_dir, monkeypatch):
    monkeypatch.setenv("RTGAIA_NNI_ENGINE", "fake")
    monkeypatch.setenv("RTGAIA_NNI_IDLE_S", "30")
    for name in [n for n in sys.modules if n.startswith("example_plugin_nninteractive") or n == "engine"]:
        del sys.modules[name]
    return load_plugin_app("plugin-nninteractive")


def pack(mask: np.ndarray) -> str:
    return base64.b64encode(np.packbits(mask.ravel() > 0, bitorder="little")).decode()


def unpack(bits: str, shape: tuple[int, ...]) -> np.ndarray:
    n = int(np.prod(shape))
    return np.unpackbits(np.frombuffer(base64.b64decode(bits), dtype=np.uint8), bitorder="little")[:n].reshape(shape)


class Running:
    """`run_check` 在背景跑（它等 job 結束）；這裡等 session 可以用。"""

    def __init__(self, url: str, params: dict[str, Any] | None = None) -> None:
        self.report: CheckReport | None = None
        self.thread = threading.Thread(
            target=lambda: setattr(self, "report", run_check(url, timeout_s=60, params=params, results_required=False))
        )
        self.thread.start()
        live = sys.modules[MODULE].LIVE
        deadline = time.time() + 30
        while time.time() < deadline:
            ready = [k for k, v in list(live.items()) if v.status == "ready"]
            if ready:
                self.job = ready[0]
                return
            time.sleep(0.05)
        raise AssertionError("the session never became ready")

    def finish(self) -> CheckReport:
        self.thread.join(timeout=30)
        assert self.report is not None
        return self.report


def test_session_point_seed_box_lasso_close(nni) -> None:
    vol, _grid = phantom()  # (48, 64, 64)，半徑 20 mm 的球（200 HU），中心在 (24, 32, 32)
    with Served(nni) as s:
        run = Running(s.url)
        base = f"{s.url}/sessions/{run.job}"
        state = httpx.get(base, headers=ME).json()
        assert state["status"] == "ready" and state["shape"] == [48, 64, 64] and state["engine"] == "fake"
        # 別人、只有 viewer 角色、沒經宿主：都不行
        assert httpx.get(base, headers={**ME, "X-RTGaia-Actor": "mallory"}).status_code == 403
        assert httpx.post(f"{base}/interact", json={}, headers={**ME, "X-RTGaia-Role": "viewer"}).status_code == 403
        assert httpx.get(base).status_code == 403

        # 正的點：球那一塊（fake：強度差 150 內、20 格內相連）
        r = httpx.post(f"{base}/interact", json={"kind": "point", "point": [24, 32, 32]}, headers=ME).json()
        box = r["box"]
        got = unpack(r["bits"], tuple(b - a for a, b in box))
        assert got.sum() > 1000 and box[0][0] >= 4 and box[0][1] <= 45
        sl = tuple(slice(a, b) for a, b in box)
        assert np.all(vol[sl][got > 0] == 200)
        # 負的點：拿掉那一塊 → 區塊全是 0
        r = httpx.post(f"{base}/interact", json={"kind": "point", "point": [24, 32, 32], "positive": False}, headers=ME)
        assert unpack(r.json()["bits"], tuple(b - a for a, b in r.json()["box"])).sum() == 0
        # 再點一次空氣裡的負點：沒變 → box null
        r = httpx.post(f"{base}/interact", json={"kind": "point", "point": [2, 2, 2], "positive": False}, headers=ME)
        assert r.json()["box"] is None

        # seed：一個 4 × 5 × 6 的方塊
        cube = np.ones((4, 5, 6), dtype=np.uint8)
        r = httpx.post(f"{base}/seed", json={"box": [[10, 14], [20, 25], [30, 36]], "bits": pack(cube)}, headers=ME)
        assert r.json()["voxels"] == 120
        assert httpx.post(f"{base}/seed", json={"box": None}, headers=ME).json()["voxels"] == 0

        # 框（一片）與套索（一片的區塊 ＋ 填滿的形狀）
        r = httpx.post(f"{base}/interact", json={"kind": "bbox", "box": [[24, 25], [10, 20], [10, 30]]}, headers=ME)
        assert r.json()["box"] == [[24, 25], [10, 20], [10, 30]]
        tri = np.tril(np.ones((10, 10), dtype=np.uint8))[None]
        r = httpx.post(
            f"{base}/interact",
            json={"kind": "lasso", "box": [[30, 31], [40, 50], [40, 50]], "bits": pack(tri)},
            headers=ME,
        )
        assert unpack(r.json()["bits"], (1, 10, 10)).sum() == tri.sum()

        # 格式錯：框不在一片上、超出影像、位元數不對、空的塗抹、不認識的種類
        bad = [
            {"kind": "bbox", "box": [[20, 25], [10, 20], [10, 30]]},
            {"kind": "bbox", "box": [[24, 25], [10, 20], [10, 99]]},
            {"kind": "lasso", "box": [[30, 31], [40, 50], [40, 50]], "bits": pack(np.ones(5))},
            {"kind": "scribble", "box": [[30, 31], [40, 50], [40, 50]], "bits": pack(np.zeros((1, 10, 10)))},
            {"kind": "point", "point": [99, 0, 0]},
            {"kind": "magic"},
        ]
        for body in bad:
            assert httpx.post(f"{base}/interact", json=body, headers=ME).status_code == 422, body

        assert httpx.post(f"{base}/close", headers=ME).status_code == 204
        report = run.finish()
        assert report.ok, report.render()
        assert report.done is not None and report.done["status"] == "done"
        # 結束之後：410；再關一次不算錯
        assert httpx.get(base, headers=ME).status_code == 410
        assert httpx.post(f"{base}/close", headers=ME).status_code == 204


def test_image_is_resampled_onto_the_structure_grid(nni) -> None:
    """結構的 MaskGrid 跟送來的影像不同（同一個 FoR 的另一組影像）→ 取樣到 MaskGrid，提示與結果都用它的索引。"""
    mask_grid = {"size": [32, 32, 24], "spacing": [2.0, 2.0, 4.0], "origin": [-31.5, -31.5, -47.0],
                 "direction": [1, 0, 0, 0, 1, 0, 0, 0, 1]}  # fmt: skip
    with Served(nni) as s:
        run = Running(s.url, params={"mask_grid": mask_grid})
        base = f"{s.url}/sessions/{run.job}"
        assert httpx.get(base, headers=ME).json()["shape"] == [24, 32, 32]
        r = httpx.post(f"{base}/interact", json={"kind": "point", "point": [12, 16, 16]}, headers=ME).json()
        assert r["box"] is not None
        httpx.post(f"{base}/close", headers=ME)
        assert run.finish().ok


def test_idle_session_ends_by_itself(nni, monkeypatch) -> None:
    sys.modules[MODULE].IDLE_S = 0.5
    with Served(nni) as s:
        run = Running(s.url)
        report = run.finish()
        assert report.ok, report.render()
        assert httpx.get(f"{s.url}/sessions/{run.job}", headers=ME).status_code == 410
