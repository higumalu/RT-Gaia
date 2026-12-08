"""Agent：功能群權限、設定、委派金鑰、執行與模型轉送、結構檢查、agent 畫的結構標記。

記憶體模式（`RTGAIA_AUTH=off`）測流程；帳號模式（Postgres）測金鑰當身分、角色上限、撤銷。
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from rtgaia_core.agent import aim as agent_aim
from rtgaia_core.agent import automodel, checks, config, policy
from rtgaia_core.agent.grant import flat_routes
from rtgaia_core.api import create_app
from rtgaia_testbe import Session

DB_URL = os.environ.get("RTGAIA_TEST_DB_URL", "")

PROFILE = {
    "id": "local",
    "name": "Inkling 2 Mini",
    "base_url": "http://127.0.0.1:1/v1",
    "model": "inkling-2-mini",
    "api_key": "sk-secret",
    "vision": True,
    "local": True,
}


# ── 功能群 ──────────────────────────────────────────────────────────────


def test_every_write_route_has_a_group() -> None:
    """新加的寫入路由沒有歸到任何功能群 → 這裡失敗（先想過 agent 能不能用，再加規則）。"""
    app = create_app(test_api=False, auth="off")
    missing = sorted(
        (m, r.path)
        for r in flat_routes(app.routes)
        for m in r.methods
        if r.path.startswith("/api/v1/") and m not in ("HEAD", "OPTIONS") and policy.group_of(m, r.path) is None
    )
    assert missing == []


@pytest.mark.parametrize(
    ("method", "template", "group"),
    [
        ("POST", "/api/v1/studies/{study_id}/review", "review"),
        ("POST", "/api/v1/studies/{study_id}/export", "export"),
        ("POST", "/api/v1/dimse/nodes/{node_id}/send", "export"),
        ("DELETE", "/api/v1/structures/{structure_id}", "delete"),
        ("DELETE", "/api/v1/catalog/{level}/{key}", "delete"),
        ("PUT", "/api/v1/settings/dimse", "never"),
        ("POST", "/api/v1/auth/me/password", "never"),
        ("POST", "/api/v1/agent/tokens", "never"),
        ("GET", "/api/v1/agent/config", "never"),
        ("POST", "/api/v1/plugins/{plugin_id}/jobs/{job_id}/results", "never"),
        ("POST", "/api/v1/plugins", "admin"),
        ("POST", "/api/v1/plugins/{plugin_id}/run", "plugins"),
        ("POST", "/api/v1/modules/{plugin_id}/{path:path}", "plugins"),
        ("POST", "/api/v1/studies/{study_id}/structures", "structures"),
        ("POST", "/api/v1/structures/{structure_id}/edit", "structures"),
        ("GET", "/api/v1/studies/{study_id}/structure-checks", "structures"),
        ("POST", "/api/v1/studies/{study_id}/dosecalc", "dose"),
        ("POST", "/api/v1/studies/{study_id}/registration/auto", "registration"),
        ("GET", "/api/v1/catalog/patients", "library"),
        ("GET", "/api/v1/sessions/current", "case"),
    ],
)
def test_group_of(method: str, template: str, group: str) -> None:
    assert policy.group_of(method, template) == group


def test_decide() -> None:
    perms = dict(config.DEFAULT_PERMISSIONS, dose="deny")
    off = {g: False for g in policy.DANGER_GROUPS}
    s = "/api/v1/studies/{study_id}"
    assert policy.decide("GET", s + "/structures", permissions=perms, danger=off, read_only=True)[0]
    assert (
        policy.decide("POST", s + "/structures", permissions=perms, danger=off, read_only=True)[2] == "AGENT_READ_ONLY"
    )
    assert policy.decide("POST", s + "/structures", permissions=perms, danger=off, read_only=False)[0]
    assert (
        policy.decide("POST", s + "/dosecalc", permissions=perms, danger=off, read_only=False)[2]
        == "AGENT_GROUP_DENIED"
    )
    assert policy.decide("POST", s + "/review", permissions=perms, danger=off, read_only=False)[2] == "AGENT_DANGER_OFF"
    assert policy.decide("POST", s + "/review", permissions=perms, danger={**off, "review": True}, read_only=False)[0]
    # 讀取 never 的也不行（agent 看不到別人的金鑰、系統設定）
    assert (
        policy.decide("GET", "/api/v1/settings/dimse", permissions=perms, danger=off, read_only=False)[2]
        == "AGENT_NEVER"
    )


# ── 設定 ────────────────────────────────────────────────────────────────


def test_config_validate_keeps_masked_key_and_rejects_bad_values() -> None:
    stored = config.validate({"profiles": [PROFILE]}, config.default_config())
    assert stored["profiles"][0]["api_key"] == "sk-secret"
    shown = config.masked(stored)
    assert shown["profiles"][0]["api_key"] == config.MASK
    # 管理頁存回遮罩 → 沿用原本的金鑰
    again = config.validate(shown, stored)
    assert again["profiles"][0]["api_key"] == "sk-secret"
    assert "base_url" not in config.public_profile(again["profiles"][0])
    with pytest.raises(config.ConfigError) as err:
        config.validate(
            {
                "profiles": [{**PROFILE, "base_url": "ftp://x", "model": ""}],
                "permissions": {"dose": "maybe", "nope": "allow"},
                "budgets": {"max_calls": 0},
            },
            stored,
        )
    assert len(err.value.problems) == 5


# ── 結構檢查 ─────────────────────────────────────────────────────────────


class _St:
    def __init__(self, sid: str, name: str, offset: tuple[int, int, int], block: np.ndarray) -> None:
        self.structure_id, self.name = sid, name
        self.frame_of_reference_uid = "for"
        self.offset_ijk = offset
        self.size_ijk = (block.shape[2], block.shape[1], block.shape[0])
        self.block = block.astype(np.uint8)


def test_canonical_names_and_ranges() -> None:
    assert checks.canonical("Lung_L_AI") == "lung_l"
    assert checks.canonical("Lungs-GTV") == "lungs"
    assert checks.canonical("SpinalCord") == "spinalcord"
    assert checks.canonical("A_Aorta") == "aorta"
    assert checks.canonical("GTV_Primary") is None
    assert checks.is_target("GTV_AI") and checks.is_target("PTV_60") and not checks.is_target("Heart")
    assert checks.expected_range("Heart_AI") == checks.RANGES["heart"]
    assert round(checks.sphere_cc(5.0)) == 65


def test_check_structures_flags_size_and_unexpected_overlap() -> None:
    cube = np.ones((10, 10, 10), np.uint8)  # 1000 體素
    gtv = _St("g", "GTV_AI", (0, 0, 0), cube)
    aorta = _St("a", "Aorta_AI", (5, 0, 0), cube)  # 跟 GTV 重疊一半
    lung = _St("l", "Lungs_AI", (0, 0, 0), np.ones((20, 20, 20), np.uint8))
    rows = checks.check_structures([gtv, aorta], [gtv, aorta, lung], voxel_cc=0.1, expected={"g": (20.0, 200.0)})
    by = {r["structure_id"]: r for r in rows}
    # GTV 100 cc 在概述換算的範圍內，但跟主動脈重疊 50% → overlap；跟肺重疊是預期的
    assert by["g"]["volume_cc"] == 100.0 and by["g"]["flags"] == ["overlap"]
    lung_overlap = next(o for o in by["g"]["overlaps"] if o["name"] == "Lungs_AI")
    assert lung_overlap["expected"] is True
    # 主動脈 100 cc 低於常見範圍（60–700 不會；改用 0.01 cc 體素）
    small = checks.check_structures([aorta], [aorta], voxel_cc=0.01)
    assert small[0]["flags"] == ["too_small"] and not small[0]["ok"]
    empty = _St("e", "Heart_AI", (0, 0, 0), np.zeros((1, 1, 1), np.uint8))
    assert checks.check_structures([empty], [], voxel_cc=1.0)[0]["flags"] == ["empty"]


def test_check_structures_flags_wide_and_long_shapes() -> None:
    # 體積在常見範圍內、形狀不對：60 cc 的「脊髓」橫切面 80 × 50 mm（把椎體圈進來了）
    cord = _St("c", "SpinalCord_AI", (0, 0, 0), np.ones((20, 50, 80), np.uint8))
    row = checks.check_structures([cord], [cord], voxel_cc=0.00075, spacing=(1.0, 1.0, 3.0))[0]
    assert row["flags"] == ["too_wide"] and row["size_mm"] == {"width": 80.0, "head_foot": 60.0, "max_width": 25}
    # 細的脊髓（10 × 10 mm、180 mm 長）沒事；頭腳長度不限
    thin = _St("t", "SpinalCord_AI", (0, 0, 0), np.ones((60, 10, 10), np.uint8))
    assert checks.check_structures([thin], [], voxel_cc=0.002, spacing=(1.0, 1.0, 3.0))[0]["ok"]
    # 心臟頭腳 240 mm（往下漏進肝）
    heart = _St("h", "Heart_AI", (0, 0, 0), np.ones((80, 10, 10), np.uint8))
    got = checks.check_structures([heart], [], voxel_cc=0.1, spacing=(1.0, 1.0, 3.0))[0]
    assert got["flags"] == ["too_long"] and got["size_mm"]["max_head_foot"] == 180
    # 沒給體素大小 → 不看形狀
    assert checks.check_structures([cord], [], voxel_cc=0.003)[0]["size_mm"] is None
    # 推得的（脊髓外擴 5 mm 的 PRV、雙肺扣掉 PTV）：名字裡有器官，但不套那個器官的體積、寬度範圍；重疊照樣當同一個器官
    prv = _St("p", "SpinalCord_PRV05_AI", (0, 0, 0), np.ones((60, 28, 28), np.uint8))
    got = checks.check_structures([prv], [thin], voxel_cc=0.003, spacing=(1.0, 1.0, 3.0))[0]
    assert got["ok"] and got["range_cc"] is None and got["size_mm"] is None and got["overlaps"][0]["expected"]
    assert checks.is_derived("Lungs-PTV") and checks.is_derived("Brainstem_PRV03")
    assert not checks.is_derived("SpinalCord") and not checks.is_derived("PTV")
    assert checks.expected_range("Lungs-GTV") is None and checks.expected_range("Lungs") == checks.RANGES["lungs"]
    assert automodel.match("SpinalCord_PRV05", {"SpinalCord": ["spinal_cord"]}) is None
    assert automodel.match("SpinalCord_AI", {"SpinalCord": ["spinal_cord"]}) == "SpinalCord"
    # 3D 摘要把它們變成會建議退回的警告
    grid = SimpleNamespace(voxel_volume_mm3=3.0, size=(200, 200, 100), spacing=(1.0, 1.0, 3.0))
    cord.offset_ijk = (60, 60, 10)
    info = agent_aim.summary(np.zeros((100, 200, 200), np.int16), grid, cord, [])
    assert "TOO_WIDE" in [w["code"] for w in info["warnings"]]
    assert "BEYOND_EXPECTED" in agent_aim.NOTE_WARNINGS and "TOO_WIDE" not in agent_aim.NOTE_WARNINGS


# ── API（記憶體模式） ───────────────────────────────────────────────────


@pytest.fixture
def agent_driver(landmark: Session) -> Session:
    landmark._put("/api/v1/settings/agent", {"profiles": [PROFILE]})
    return landmark


def _start_run(drv: Session, **body: object) -> dict:
    return drv._post(
        "/api/v1/agent/runs",
        {"profile_id": "local", "mode": "copilot", "study_id": drv.study_id, "summary": "test", **body},
    )


def test_settings_are_masked_and_config_hides_address(agent_driver: Session) -> None:
    got = agent_driver._get("/api/v1/settings/agent")
    assert got["config"]["profiles"][0]["api_key"] == config.MASK
    assert {g["id"] for g in got["danger_groups"]} == set(policy.DANGER_GROUPS)
    cfg = agent_driver._get("/api/v1/agent/config")
    assert cfg["profiles"] == [
        {
            "id": "local",
            "name": "Inkling 2 Mini",
            "model": "inkling-2-mini",
            "vision": True,
            "local": True,
            "min_role": "contourer",
        }
    ]
    assert cfg["danger"] == {g: False for g in policy.DANGER_GROUPS}


def test_run_token_marks_structures_and_enforces_groups(agent_driver: Session, client) -> None:
    drv = agent_driver
    started = _start_run(drv)
    run_id, token = started["run"]["run_id"], started["token"]
    assert token.startswith("rta_") and started["run"]["status"] == "running"
    agent = {"X-RTGaia-Agent": token}

    # 經 agent 建的結構帶標記；稽核記 via
    r = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": "Heart_AI"}, headers=agent)
    assert r.status_code == 201, r.text
    sid = r.json()["structure_id"]
    st = next(s for s in drv.structures() if s["structure_id"] == sid)
    assert st["agent"]["run_id"] == run_id and st["agent"]["label"] == "Inkling 2 Mini"
    event = next(
        e for e in reversed(drv._app.state.rtgaia.audit_tail) if e["object_id"] == sid or "structures" in e["action"]
    )
    assert event["detail"]["via"] == "agent:Inkling 2 Mini" and event["detail"]["agent_run"] == run_id

    # 危險群預設關、never 永遠不行
    r = client.post(f"/api/v1/studies/{drv.study_id}/review", json={}, headers=agent)
    assert r.status_code == 403 and r.json()["code"] == "AGENT_DANGER_OFF"
    r = client.delete(f"/api/v1/structures/{sid}", headers=agent)
    assert r.status_code == 403 and r.json()["code"] == "AGENT_DANGER_OFF"
    r = client.get("/api/v1/agent/tokens", headers=agent)
    assert r.status_code == 403 and r.json()["code"] == "AGENT_NEVER"
    # 管理員把結構群關掉 → 寫入被擋，讀取照樣可以
    drv._put("/api/v1/settings/agent", {"profiles": [PROFILE], "permissions": {"structures": "deny"}})
    r = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": "Lung_AI"}, headers=agent)
    assert r.status_code == 403 and r.json()["code"] == "AGENT_GROUP_DENIED"
    assert client.get(f"/api/v1/studies/{drv.study_id}/structures", headers=agent).status_code == 200
    drv._put("/api/v1/settings/agent", {"profiles": [PROFILE]})

    # 人改 agent 畫的結構 → human_edited
    mask = np.ones((2, 2, 2), np.uint8)
    drv.edit(sid, offset_ijk=(1, 1, 1), array=mask)
    st = next(s for s in drv.structures() if s["structure_id"] == sid)
    assert st["agent"]["human_edited"] is True

    # 交給人審閱 → 這次的金鑰作廢
    out = drv._patch(f"/api/v1/agent/runs/{run_id}", {"status": "review", "report": {"todo": ["CTV"]}})
    assert out["run"]["status"] == "review" and out["run"]["ended_at"]
    r = client.get(f"/api/v1/studies/{drv.study_id}/structures", headers=agent)
    assert r.status_code == 409 and r.json()["code"] == "AGENT_TOKEN_INVALID"


def test_worklist_shows_that_an_agent_worked_on_the_case(agent_driver: Session) -> None:
    drv = agent_driver
    run_id = _start_run(drv, case_id=drv.case_id)["run"]["run_id"]
    row = next(r for r in drv._get("/api/v1/cases/worklist") if r["case_id"] == drv.case_id)
    assert row["agent_runs"] == 1 and row["agent_running"] == 1
    # 做完不用另外「審閱完成」：徽章照樣在（Agent 動過這個病例），只是不再是執行中
    drv._patch(f"/api/v1/agent/runs/{run_id}", {"status": "done"})
    row = next(r for r in drv._get("/api/v1/cases/worklist") if r["case_id"] == drv.case_id)
    assert row["agent_runs"] == 1 and "agent_running" not in row


def _review_holds(drv: Session) -> None:
    run_id = _start_run(drv)["run"]["run_id"]
    url = f"/api/v1/agent/runs/{run_id}"
    drv._patch(url, {"status": "review", "plan": [{"name": "Heart", "status": "done"}], "stats": {"phase": "ended"}})
    # 瀏覽器較早送出的進度同步晚到：不把「待審閱」蓋回去、不改最後的清單
    late = drv._patch(url, {"plan": [{"name": "Heart", "status": "drawing"}], "stats": {"phase": "draw"}})
    assert late["run"]["status"] == "review"
    assert late["run"]["plan"] == [{"name": "Heart", "status": "done"}] and late["run"]["stats"]["phase"] == "ended"
    # 審閱的決定照收（併進 stats）
    got = drv._patch(url, {"stats": {"phase": "ended", "review": {"s1": "accepted"}}})
    assert got["run"]["stats"] == {"phase": "ended", "review": {"s1": "accepted"}}
    # 交給人審閱之後不能回到執行中
    r = drv._client.patch(url, json={"status": "running"}, headers=drv._headers)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "RUN_IN_REVIEW"
    assert drv._patch(url, {"status": "done"})["run"]["status"] == "done"


def test_review_is_not_undone_by_a_late_progress_sync(agent_driver: Session) -> None:
    _review_holds(agent_driver)


def test_steps_and_images(agent_driver: Session, client) -> None:
    drv = agent_driver
    run_id = _start_run(drv)["run"]["run_id"]
    png = (
        "data:image/png;base64,"
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
    )
    s1 = drv._post(f"/api/v1/agent/runs/{run_id}/steps", {"kind": "plan", "payload": {"rois": ["Heart"]}})
    s2 = drv._post(
        f"/api/v1/agent/runs/{run_id}/steps", {"kind": "step", "payload": {"action": "include"}, "image": png}
    )
    assert (s1["seq"], s2["seq"]) == (1, 2) and s2["has_image"] and not s1["has_image"]
    got = drv._get(f"/api/v1/agent/runs/{run_id}/steps", after=1)
    assert [s["seq"] for s in got["items"]] == [2]
    r = client.get(f"/api/v1/agent/runs/{run_id}/steps/2/image")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:4] == b"\x89PNG"
    assert client.get(f"/api/v1/agent/runs/{run_id}/steps/1/image").status_code == 404
    bad = client.post(
        f"/api/v1/agent/runs/{run_id}/steps", json={"kind": "step", "image": "data:image/gif;base64,R0lG"}
    )
    assert bad.status_code == 422
    listed = drv._get("/api/v1/agent/runs", case_id=None)
    assert run_id in [r["run_id"] for r in listed["items"]]


def test_chat_goes_to_the_profile_and_counts_against_the_budget(agent_driver: Session, client, monkeypatch) -> None:
    from rtgaia_core.agent import llm

    seen: list[dict] = []

    async def fake_chat(profile: dict, messages: list, *, max_tokens: int, client: object = None) -> dict:
        seen.append({"profile": profile, "messages": messages, "max_tokens": max_tokens})
        return {"text": '{"action":"done"}', "reasoning": "x" * 50, "usage": {}, "finish_reason": "stop", "ms": 5}

    monkeypatch.setattr(llm, "chat", fake_chat)
    drv = agent_driver
    drv._put(
        "/api/v1/settings/agent", {"profiles": [PROFILE], "budgets": {"max_calls": 2, "max_reasoning_chars": 1000}}
    )
    run_id = _start_run(drv)["run"]["run_id"]
    msgs = [{"role": "user", "content": "hi"}]
    bad = client.post(f"/api/v1/agent/runs/{run_id}/chat", json={"messages": msgs, "max_tokens": "lots"})
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "BAD_MAX_TOKENS"
    a = drv._post(f"/api/v1/agent/runs/{run_id}/chat", {"messages": msgs, "max_tokens": 999999})
    assert a["text"] == '{"action":"done"}' and a["calls"] == 1 and a["runaway"] is False
    assert (
        seen[0]["profile"]["api_key"] == "sk-secret" and seen[0]["max_tokens"] == config.DEFAULT_BUDGETS["max_tokens"]
    )
    drv._post(f"/api/v1/agent/runs/{run_id}/chat", {"messages": msgs})
    r = client.post(f"/api/v1/agent/runs/{run_id}/chat", json={"messages": msgs})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "AGENT_BUDGET"
    drv._patch(f"/api/v1/agent/runs/{run_id}", {"status": "stopped"})
    r = client.post(f"/api/v1/agent/runs/{run_id}/chat", json={"messages": msgs})
    assert r.status_code == 409


def test_same_organ_overlap_is_expected() -> None:
    """重畫的 Heart_AI 跟上一次的 Heart_AI、人畫的 Heart 重疊是預期的（以前被當成畫錯、一直退回）。"""
    cube = np.ones((10, 10, 10), np.uint8)
    old = _St("h1", "Heart_AI", (0, 0, 0), cube)
    new = _St("h2", "Heart_AI", (1, 0, 0), cube)
    human = _St("h0", "Heart", (0, 0, 0), cube)
    oes = _St("e", "Esophagus", (5, 0, 0), cube)
    row = checks.check_structures([new], [old, new, human, oes], voxel_cc=0.5)[0]
    by = {o["name"]: o["expected"] for o in row["overlaps"]}
    assert by == {"Heart_AI": True, "Heart": True, "Esophagus": False} and row["flags"] == ["overlap"]
    assert checks.check_structures([new], [old, new, human], voxel_cc=0.5)[0]["ok"]


def test_organ_minus_target_overlaps_its_organ_as_expected() -> None:
    """Lungs-PTV 跟兩肺、單側肺重疊是預期的（以前只認 Lungs-GTV，Lungs-PTV 被當成跟肺不該重疊）。"""
    for name in ("Lungs-PTV", "Lungs-ITV_AI", "Lung_L-CTV", "Lungs − GTV"):
        assert checks.overlap_expected(name, "Lung_L") and checks.overlap_expected(name, "Lungs_AI"), name
    assert checks.canonical("Lungs-PTV") == "lungs" and checks.canonical("Lung_L-GTV") == "lung_l"
    assert not checks.overlap_expected("Lungs-PTV", "Heart") and not checks.overlap_expected("Heart-PTV", "Lung_L")
    cube = np.ones((10, 10, 10), np.uint8)
    lp = _St("lp", "Lungs-PTV_AI", (0, 0, 0), cube)
    lungs = [_St("l", "Lung_L_AI", (0, 0, 0), cube), _St("r", "Lung_R_AI", (5, 0, 0), cube)]
    row = checks.check_structures([lp], lungs, voxel_cc=0.5)[0]
    assert "overlap" not in row["flags"] and all(o["expected"] for o in row["overlaps"])


def test_paused_time_is_not_counted_and_server_stats_are_kept(agent_driver: Session) -> None:
    from rtgaia_core.api import routes_agent

    drv = agent_driver
    run_id = _start_run(drv)["run"]["run_id"]
    url = f"/api/v1/agent/runs/{run_id}"
    drv._patch(url, {"status": "paused"})
    store = drv._app.state.rtgaia.agent_store
    # 人接手了 50 分鐘（把暫停開始的時間往前撥）
    store.runs_by_id[run_id].created_at = "2000-01-01T00:00:00+00:00"
    store.runs_by_id[run_id].stats["paused_at"] = "2000-01-01T00:00:00+00:00"
    run = drv._patch(url, {"status": "running", "stats": {"phase": "draw", "paused_s": 0}})["run"]
    assert "paused_at" not in run["stats"] and run["stats"]["paused_s"] > 0 and run["stats"]["phase"] == "draw"
    got = routes_agent.active_minutes(store.runs_by_id[run_id])
    assert got < 1.0  # 從建立算起很久，但幾乎都在暫停
    # 進度同步是「併進去」，不會洗掉伺服器記的欄位
    run = drv._patch(url, {"stats": {"phase": "report"}})["run"]
    assert run["stats"]["paused_s"] > 0 and run["stats"]["phase"] == "report"


def test_a_browser_run_that_stops_reporting_is_marked_stopped(agent_driver: Session, client) -> None:
    import asyncio

    from rtgaia_core.agent import sweep

    drv = agent_driver
    app = drv._app.state.rtgaia
    # 時間是管理頁設的（預設 5 分鐘、2–240）
    assert drv._get("/api/v1/agent/config")["budgets"]["stale_minutes"] == 5
    drv._put("/api/v1/settings/agent", {"profiles": [PROFILE], "budgets": {"stale_minutes": 10}})
    r = client.put("/api/v1/settings/agent", json={"profiles": [PROFILE], "budgets": {"stale_minutes": 1}})
    assert r.status_code == 422
    started = _start_run(drv)
    run_id, token = started["run"]["run_id"], started["token"]
    drv._patch(f"/api/v1/agent/runs/{run_id}", {})  # 心跳
    store = app.agent_store
    store.runs_by_id[run_id].updated_at = (datetime.now(UTC) - timedelta(minutes=8)).isoformat(timespec="seconds")
    # 8 分鐘沒回報、設定 10 分鐘 → 還在
    assert asyncio.run(sweep.settle_stale_runs(app)) == []
    store.runs_by_id[run_id].updated_at = (datetime.now(UTC) - timedelta(minutes=11)).isoformat(timespec="seconds")
    # 伺服器自己的定期檢查就停掉（不用等有人去讀紀錄）
    assert asyncio.run(sweep.settle_stale_runs(app)) == [run_id]
    run = store.runs_by_id[run_id]
    assert run.status == "stopped" and "分頁" in run.error
    r = client.get(f"/api/v1/studies/{drv.study_id}/structures", headers={"X-RTGaia-Agent": token})
    assert r.status_code == 409
    # 分頁晚回來：心跳拿到「已經停了」，再要改成執行中 → 409
    assert drv._patch(f"/api/v1/agent/runs/{run_id}", {})["run"]["status"] == "stopped"
    r = client.patch(f"/api/v1/agent/runs/{run_id}", json={"status": "running"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "RUN_ENDED"


def _versions(drv: Session, sid: str) -> list[dict]:
    return drv._get(f"/api/v1/structures/{sid}/versions")["versions"]


_seq = iter(range(100, 10_000))


def _edit(drv: Session, sid: str, at: tuple[int, int, int], headers: dict | None = None) -> None:
    """寫一個 3³ 方塊（每次新的 client_seq；`headers` 給了就是經 agent）。"""
    import base64

    arr = np.ones((3, 3, 3), np.uint8)
    header, _ = drv.mask(sid)
    r = drv._client.post(
        f"/api/v1/structures/{sid}/edit",
        json={
            "mask_grid_id": drv.mask_grid_id,
            "frame_index": None,
            "base_content_hash": header["content_hash"],
            "client_seq": next(_seq),
            "client_id": "t",
            "offset_ijk": list(at),
            "size_ijk": [3, 3, 3],
            "data": base64.b64encode(arr.tobytes()).decode("ascii"),
            "view_reference": drv.view_reference(),
        },
        headers={**drv._headers, **(headers or {})},
    )
    assert r.status_code == 200, r.text


def test_agent_edits_are_marked_and_a_run_can_be_reverted(agent_driver: Session, client) -> None:
    drv = agent_driver
    human = drv.create_structure("Heart")["structure_id"]
    _edit(drv, human, (1, 1, 1))
    human_v = _versions(drv, human)[-1]["version_id"]
    later = drv.create_structure("Lung")["structure_id"]
    _edit(drv, later, (1, 1, 1))

    started = _start_run(drv, case_id=drv.case_id)
    run_id, agent = started["run"]["run_id"], {"X-RTGaia-Agent": started["token"]}
    made = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": "Aorta_AI"}, headers=agent)
    made_id = made.json()["structure_id"]
    _edit(drv, made_id, (2, 2, 2), agent)
    # agent 改人畫的 Heart、Lung：結構補上 agent 標記（「AI 改過」）、那一版的備註記這次執行
    _edit(drv, human, (4, 4, 4), agent)
    _edit(drv, later, (4, 4, 4), agent)
    st = {s["structure_id"]: s for s in drv.structures()}
    assert st[human]["agent"]["agent_edited"] is True and st[human]["agent"]["run_id"] == run_id
    assert _versions(drv, human)[-1]["note"].startswith(f"agent:{run_id}")
    assert _versions(drv, made_id)[-1]["note"].startswith(f"agent:{run_id}")
    # 人之後又改了 Lung → 復原時不替人丟掉
    _edit(drv, later, (5, 5, 5))
    r = client.post(f"/api/v1/agent/runs/{run_id}/revert", json={})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "RUN_ACTIVE"
    drv._patch(f"/api/v1/agent/runs/{run_id}", {"status": "done"})
    out = drv._post(f"/api/v1/agent/runs/{run_id}/revert", {})
    assert out["deleted"] == ["Aorta_AI"] and out["reverted"] == ["Heart"]
    assert [(s["name"], s["reason"]) for s in out["skipped"]] == [("Lung", "human_edited")]
    st = {s["structure_id"]: s for s in drv.structures()}
    assert made_id not in st and st[human]["agent"] is None
    versions = _versions(drv, human)
    assert versions[-1]["kind"] == "revert" and versions[-1]["content_hash"] == next(
        v["content_hash"] for v in versions if v["version_id"] == human_v
    )
    assert drv._get(f"/api/v1/agent/runs/{run_id}")["run"]["stats"]["reverted"]["deleted"] == ["Aorta_AI"]
    # 稽核裡這個病例經 agent 的寫入
    acts = drv._get("/api/v1/agent/activity", case_id=drv.case_id)["items"]
    assert acts and all(a["detail"]["via"].startswith("agent:") for a in acts)
    assert {a["detail"]["agent_run"] for a in acts} == {run_id}


def test_leftover_server_runs_are_closed(agent_driver: Session) -> None:
    """舊版的伺服器端執行（無頭 Chrome，已移除）還記著「執行中」→ 定期收拾記成失敗。"""
    import asyncio

    from rtgaia_core.agent import sweep

    drv = agent_driver
    app = drv._app.state.rtgaia
    run_id = _start_run(drv)["run"]["run_id"]
    app.agent_store.runs_by_id[run_id].runner = "server"
    assert asyncio.run(sweep.settle_stale_runs(app)) == [run_id]
    assert app.agent_store.runs_by_id[run_id].status == "failed"


def test_the_viewer_only_starts_copilot_runs(agent_driver: Session, client) -> None:
    for extra in ({"mode": "autopilot"}, {"runner": "server"}):
        r = client.post("/api/v1/agent/runs", json={"profile_id": "local", **extra})
        assert r.status_code == 422 and r.json()["detail"]["code"] == "USE_CHANNEL"


def test_structure_checks_endpoint(agent_driver: Session) -> None:
    drv = agent_driver
    a = drv.create_structure("Heart_AI")["structure_id"]
    b = drv.create_structure("GTV_AI")["structure_id"]
    block = np.ones((4, 4, 4), np.uint8)
    drv.edit(a, offset_ijk=(2, 2, 2), array=block)
    drv.edit(b, offset_ijk=(3, 3, 3), array=block)
    got = drv._get(f"/api/v1/studies/{drv.study_id}/structure-checks", ids=f"{a},{b}", expected=f"{b}:0:1000")
    by = {r["structure_id"]: r for r in got["items"]}
    assert "too_small" in by[a]["flags"]  # 幾個體素的心臟
    assert by[b]["overlaps"][0]["structure_id"] == a and "overlap" in by[b]["flags"]
    assert by[b]["range_cc"] == [0.0, 1000.0]


def test_personal_tokens(agent_driver: Session, client) -> None:
    drv = agent_driver
    made = drv._post("/api/v1/agent/tokens", {"label": "Claude Code", "read_only": True, "days": 7})
    assert made["token"].startswith("rta_") and made["item"]["read_only"] is True
    listed = drv._get("/api/v1/agent/tokens")["items"]
    assert [t["label"] for t in listed] == ["Claude Code"] and "token_hash" not in listed[0]
    head = {"X-RTGaia-Agent": made["token"]}
    assert client.get(f"/api/v1/studies/{drv.study_id}/structures", headers=head).status_code == 200
    r = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": "X"}, headers=head)
    assert r.status_code == 403 and r.json()["code"] == "AGENT_READ_ONLY"
    drv._delete(f"/api/v1/agent/tokens/{made['item']['token_id']}")
    assert client.get(f"/api/v1/studies/{drv.study_id}/structures", headers=head).status_code == 409


# ── 帳號模式：金鑰當身分 ───────────────────────────────────────────────


@pytest.fixture
def db_url() -> str:
    if not DB_URL:
        pytest.skip("RTGAIA_TEST_DB_URL 未設")
    from rtgaia_server.db.migrate import downgrade_base, upgrade_to_head

    downgrade_base(DB_URL)
    upgrade_to_head(DB_URL)
    return DB_URL


@pytest.mark.db
def test_bearer_agent_token_acts_as_owner_with_capped_role(db_url: str) -> None:
    with Session(db_url=db_url) as admin:
        admin.bootstrap("admin", "correct-horse-battery")
        admin.create_user("tech1", "correct-horse-battery", role="contourer")
        tech = Session(client=admin._client)
        tech.login("tech1", "correct-horse-battery")
        made = tech._post("/api/v1/agent/tokens", {"label": "hermes", "role_cap": "viewer"})
        # 角色上限不能高過自己
        r = admin._client.post(
            "/api/v1/agent/tokens",
            json={"label": "x", "role_cap": "admin"},
            headers={"Authorization": tech._headers["Authorization"]},
        )
        assert r.status_code == 422
        bot = Session(client=admin._client)
        bot.set_bearer(made["token"])
        me = bot.me()
        assert me["username"] == "tech1" and me["role"] == "viewer" and me["via"] == "agent:hermes"
        # viewer 上限 → 寫入 403（角色），agent 管理 → never
        r = admin._client.post("/api/v1/measurements", json={}, headers=bot._headers)
        assert r.status_code == 403
        r = admin._client.get("/api/v1/agent/tokens", headers=bot._headers)
        assert r.status_code == 403 and r.json()["code"] == "AGENT_NEVER"
        # 管理員看得到所有人的金鑰、可以撤銷
        all_tokens = admin._get("/api/v1/agent/tokens", all=True)["items"]
        assert [t["owner_username"] for t in all_tokens] == ["tech1"]
        admin._delete(f"/api/v1/agent/tokens/{made['item']['token_id']}")
        assert admin._client.get("/api/v1/auth/me", headers=bot._headers).status_code == 401
        # 停用本人 → 金鑰跟著失效
        made2 = tech._post("/api/v1/agent/tokens", {"label": "hermes2"})
        uid = next(u["user_id"] for u in admin._get("/api/v1/auth/users") if u["username"] == "tech1")
        admin._patch(f"/api/v1/auth/users/{uid}", {"disabled": True})
        admin._app.state.rtgaia.forget_agent_token()
        r = admin._client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {made2['token']}"})
        assert r.status_code == 401


@pytest.mark.db
def test_channel_run_with_bearer_keys_in_postgres(db_url: str, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """帳號模式＋Postgres：外部 agent 只帶 Bearer 金鑰開執行、看圖、下提示；人停止後它的金鑰 401（不是 409）。"""
    _fake_nninteractive(monkeypatch)
    with Session(db_url=db_url) as admin:
        admin.bootstrap("admin", "correct-horse-battery")
        admin._put("/api/v1/settings/agent", {"profiles": [PROFILE]})
        admin.create_user("tech1", "correct-horse-battery", role="contourer")
        tech = Session(client=admin._client)
        tech.login("tech1", "correct-horse-battery")
        tech.load("phantom:landmark")
        key = tech._post("/api/v1/agent/tokens", {"label": "Claude Code"})["token"]
        c = admin._client
        r = c.post("/api/v1/agent/runs", json={"case_id": tech.case_id}, headers={"Authorization": f"Bearer {key}"})
        assert r.status_code == 201, r.text
        run_id, rt = r.json()["run"]["run_id"], {"Authorization": f"Bearer {r.json()['token']}"}
        over = c.get(f"/api/v1/agent/runs/{run_id}/overview", headers=rt)
        assert over.status_code == 200, over.text
        middle = over.json()["slices"] // 2
        made = c.post(f"/api/v1/studies/{tech.study_id}/structures", json={"name": "Heart_AI"}, headers=rt)
        assert made.status_code == 201, made.text
        sid = made.json()["structure_id"]
        out = _aim_and_prompt(c, run_id, rt, structure_id=sid, slice=middle, x=500, y=500)
        assert out["volume_cc"] > 0
        # 執行與步驟（含瞄準的三面圖）存進 DB；結構標成這次執行的
        steps = tech._get(f"/api/v1/agent/runs/{run_id}/steps")["items"]
        assert [s["kind"] for s in steps] == ["look", "aim", "act"] and steps[2]["payload"]["structure_id"] == sid
        assert steps[1]["has_image"]
        st = next(s for s in tech.structures() if s["structure_id"] == sid)
        assert st["agent"]["run_id"] == run_id
        # 人在面板按停止 → 這次執行的金鑰作廢：只帶 Bearer 的外部 agent 拿到 401
        tech._patch(f"/api/v1/agent/runs/{run_id}", {"status": "stopped"})
        assert c.get(f"/api/v1/agent/runs/{run_id}/view", params={"slice": 1}, headers=rt).status_code == 401
        # 別人（同角色）的金鑰不能用這次執行的工作台
        admin.create_user("tech2", "correct-horse-battery", role="contourer")
        other = Session(client=c)
        other.login("tech2", "correct-horse-battery")
        key2 = other._post("/api/v1/agent/tokens", {"label": "x"})["token"]
        r = c.get(f"/api/v1/agent/runs/{run_id}/overview", headers={"Authorization": f"Bearer {key2}"})
        assert r.status_code == 403


@pytest.mark.db
def test_runs_and_steps_persist(db_url: str) -> None:
    with Session(db_url=db_url, auth="off") as drv:
        drv._put("/api/v1/settings/agent", {"profiles": [PROFILE]})
        run = drv._post("/api/v1/agent/runs", {"profile_id": "local", "summary": "s", "case_id": "c1"})["run"]
        for i in range(3):
            drv._post(f"/api/v1/agent/runs/{run['run_id']}/steps", {"kind": "step", "payload": {"i": i}})
        drv._patch(f"/api/v1/agent/runs/{run['run_id']}", {"status": "done", "plan": [{"name": "Heart"}]})
    with Session(db_url=db_url, auth="off") as again:
        got = again._get(f"/api/v1/agent/runs/{run['run_id']}")
        assert got["run"]["status"] == "done" and got["run"]["plan"] == [{"name": "Heart"}]
        assert [s["payload"]["i"] for s in got["steps"]] == [0, 1, 2]
        assert [r["run_id"] for r in again._get("/api/v1/agent/runs", case_id="c1")["items"]] == [run["run_id"]]


@pytest.mark.db
def test_review_holds_in_postgres(db_url: str) -> None:
    with Session(db_url=db_url, auth="off") as drv:
        drv._put("/api/v1/settings/agent", {"profiles": [PROFILE]})
        drv.study_id = None
        _review_holds(drv)


@pytest.mark.db
def test_run_stats_changed_in_place_persist_in_postgres(db_url: str) -> None:
    """`change_run` 的函式就地改 stats（暫停時間、通道執行的 nnInteractive job）要真的寫進 DB。
    以前讀出來的 dict 跟資料列是同一個物件，SQLAlchemy 看不出有變 —— 重啟後就找不到記下的東西。"""
    with Session(db_url=db_url, auth="off") as drv:
        drv._put("/api/v1/settings/agent", {"profiles": [PROFILE]})
        run_id = drv._post("/api/v1/agent/runs", {"profile_id": "local", "summary": "s"})["run"]["run_id"]
        url = f"/api/v1/agent/runs/{run_id}"
        drv._patch(url, {"stats": {"phase": "draw"}})
        drv._patch(url, {"status": "paused"})
        assert drv._get(url)["run"]["stats"]["paused_at"]
        drv._patch(url, {"status": "running"})
        stats = drv._get(url)["run"]["stats"]
        assert "paused_at" not in stats and stats["paused_s"] >= 0 and stats["phase"] == "draw"


# ── 背景 session（Agent 專用通道用）─────────────────────────────────────


def test_background_session_does_not_replace_the_users_own(landmark: Session) -> None:
    """伺服器端的 agent 用同一個帳號開同一個病例：開在背景 slot，不換掉這個人自己的 session、不變成他的 current。"""
    from rtgaia_core.state import build_session
    from rtgaia_core.tiers import ClientCapability

    app = landmark._app.state.rtgaia
    own = app.store.get(landmark.session_id)
    bg = build_session(case=own.case, capability=ClientCapability.from_wire(None), user=own.user)
    bg.slot = "ar_test"
    app.store.put(bg)
    assert app.store.get(landmark.session_id) is own  # 自己的還在
    assert app.store.slot_session(own.user, "ar_test") is bg
    assert landmark._get("/api/v1/sessions/current")["sessionId"] == own.session_id
    # 帶自己 session 的請求用那一個；帶背景的用背景那一個
    r = landmark._client.get(
        f"/api/v1/studies/{landmark.study_id}/structures", headers={"X-RTGaia-Session": bg.session_id}
    )
    assert r.status_code == 200
    # 背景 session 重新協商網格（無頭瀏覽器載入時會打）：還是背景的，自己的不動
    r = landmark._client.post(
        f"/api/v1/studies/{landmark.study_id}/grids",
        json={"series_ids": [s["series_id"] for s in landmark.state["series"]] if "series" in landmark.state else []},
        headers={"X-RTGaia-Session": bg.session_id},
    )
    assert r.status_code in (200, 412), r.text
    assert app.store.get(bg.session_id).slot == "ar_test"
    assert app.store.get(landmark.session_id) is own
    # 同一個 slot 再開：換掉背景的舊那一個，自己的仍然不動
    bg2 = build_session(case=own.case, capability=ClientCapability.from_wire(None), user=own.user)
    bg2.slot = "ar_test"
    app.store.put(bg2)
    assert app.store.slot_session(own.user, "ar_test") is bg2
    assert app.store.get(landmark.session_id) is own
    with pytest.raises(KeyError):
        app.store.get(bg.session_id)


# ── 外部 agent：路由清單、MCP 服務 ────────────────────────────────────────


def test_agent_routes_lists_what_the_key_may_call(agent_driver: Session, client) -> None:
    drv = agent_driver
    made = drv._post("/api/v1/agent/tokens", {"label": "Claude Code", "read_only": True})
    r = client.get("/api/v1/agent/routes", headers={"X-RTGaia-Agent": made["token"]})
    assert r.status_code == 200 and r.json()["via"] == "agent:Claude Code"
    routes = {(x["method"], x["path"]): x for x in r.json()["routes"]}
    assert routes[("GET", "/api/v1/studies/{study_id}/structures")]["allowed"] is True
    assert routes[("POST", "/api/v1/studies/{study_id}/structures")]["reason"] == "AGENT_READ_ONLY"
    assert routes[("POST", "/api/v1/studies/{study_id}/review")]["reason"] in ("AGENT_READ_ONLY", "AGENT_DANGER_OFF")
    assert not any(p.startswith("/api/v1/auth/users") or p.startswith("/api/v1/agent/tokens") for _, p in routes)
    # 參數格式：路徑、查詢參數、有沒有 body、完整說明（以前只有一行摘要，外部 Agent 只能猜條件組怎麼送）
    r = client.get("/api/v1/agent/routes", params={"path": "planning/items", "detail": "true"},
                   headers={"X-RTGaia-Agent": made["token"]})  # fmt: skip
    rows = {(x["method"], x["path"]): x for x in r.json()["routes"]}
    assert all("planning/items" in p for _, p in rows)
    post = rows[("POST", "/api/v1/studies/{study_id}/planning/items")]
    assert post["params"] == [{"name": "study_id", "in": "path", "type": "str", "required": True}]
    assert post["body"] == "JSON object" and "goalset" in post["doc"] and "dose_at_volume" in post["doc"]
    listed = rows[("GET", "/api/v1/studies/{study_id}/planning/items")]
    assert {"name": "kind", "in": "query", "type": "str | None", "required": False} in listed["params"]
    assert "params" not in routes[("GET", "/api/v1/studies/{study_id}/structures")], "沒要 detail：清單維持精簡"


def _mcp_module():  # type: ignore[no-untyped-def]
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[3] / "scripts" / "rtgaia-mcp.py"
    spec = importlib.util.spec_from_file_location("rtgaia_mcp", path)
    mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


def test_mcp_server_speaks_json_rpc_and_calls_the_api(capsys) -> None:  # type: ignore[no-untyped-def]
    import json as _json

    mcp = _mcp_module()
    calls: list[tuple] = []

    class FakeApi:
        run = None

        def call(self, method, path, *, query=None, body=None, session_id=None):  # type: ignore[no-untyped-def]
            calls.append((method, path, query, body, session_id))
            if path == "/agent/routes":
                return 200, {
                    "routes": [
                        {"method": "GET", "path": "/api/v1/catalog/patients", "allowed": True},
                        {"method": "POST", "path": "/api/v1/studies/{study_id}/structures", "allowed": False},
                    ],
                    "via": "agent:x",
                }
            if method == "GET" and path.endswith("/structures"):
                return 200, [
                    {
                        "structure_id": "s1",
                        "name": "Heart_AI",
                        "volume_cc": 700.0,
                        "status": "under_review",
                        "agent": {"run_id": "r"},
                    }
                ]
            return 403, {"code": "AGENT_READ_ONLY"}

    api = FakeApi()
    for msg in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "list_routes", "arguments": {"filter": "studies"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "list_structures", "arguments": {"study_id": "st 1"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "call_api",
                "arguments": {
                    "method": "POST",
                    "path": "studies/x/structures",
                    "body": {"name": "A"},
                    "session_id": "sess",
                },
            },
        },
        {"jsonrpc": "2.0", "id": 6, "method": "nope"},
    ):
        mcp.handle(api, msg)
    out = [_json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [m["id"] for m in out] == [1, 2, 3, 4, 5, 6]  # 通知不回
    assert out[0]["result"]["protocolVersion"] == "2025-03-26" and out[0]["result"]["serverInfo"]["name"] == "rt-gaia"
    assert {t["name"] for t in out[1]["result"]["tools"]} == {
        "whoami",
        "list_routes",
        "call_api",
        "list_structures",
        "structure_checks",
        "list_cases",
        "start_run",
        "overview",
        "view",
        "create_structure",
        "aim",
        "prompt",
        "undo",
        "operate",
        "auto_contour",
        "inspect",
        "run_status",
        "finish",
    }
    routes = _json.loads(out[2]["result"]["content"][0]["text"])["result"]["routes"]
    assert [r["path"] for r in routes] == ["/api/v1/studies/{study_id}/structures"]
    assert calls[0][2] == {"path": "studies"}, "filter 交給伺服器篩"
    assert calls[1][1] == "/studies/st%201/structures"
    structures = _json.loads(out[3]["result"]["content"][0]["text"])["result"]
    assert structures == [
        {"id": "s1", "name": "Heart_AI", "volume_cc": 700.0, "status": "under_review", "agent": {"run_id": "r"}}
    ]
    assert out[4]["result"]["isError"] is True and calls[2] == (
        "POST",
        "studies/x/structures",
        None,
        {"name": "A"},
        "sess",
    )
    assert out[5]["error"]["code"] == -32601


# ── Agent 專用通道（外部 agent 經 MCP） ─────────────────────────────────────


def _fake_nninteractive(monkeypatch) -> list[dict]:  # type: ignore[no-untyped-def]
    """假的 nnInteractive：每個點把那一片上以它為角的 3×3 圈起來；框、套索、塗抹圈它蓋到的（排除 ＝ 清掉）。
    回收到的請求。"""
    from rtgaia_core.agent import workbench

    seen: list[dict] = []

    async def ensure(app, session, b, series, mask_grid):  # type: ignore[no-untyped-def]
        if b.live is None:
            b.live = workbench.Live(job_id="job-fake", series_id=series.series_id)
        return None, None, b.live

    async def call(pm, rec, b, method, path, body=None):  # type: ignore[no-untyped-def]
        seen.append({"path": path, "body": body})
        if path.endswith("/interact"):
            if body["kind"] == "point":
                k, j, i = body["point"]
                box = [[k, k + 1], [j, j + 3], [i, i + 3]]
            else:
                box = body["box"]
            shape = tuple(b - a for a, b in box)
            # 套索、塗抹：圈到的就是結果；排除 ＝ 那一塊清掉
            data = workbench._unpack(body["bits"], shape) if body.get("bits") else np.ones(shape, np.uint8)
            if body.get("positive") is False:
                data = np.zeros(shape, np.uint8)
            return 200, {"box": box, "bits": workbench._pack(data), "ms": 1.0}
        return 200, {"voxels": 0}

    monkeypatch.setattr(workbench, "_ensure_live", ensure)
    monkeypatch.setattr(workbench, "_call", call)
    return seen


SEE = {"axial": "heart", "coronal": "heart above the diaphragm", "sagittal": "heart behind the sternum"}
WHY = "the coronal plane shows it spreading into the neighbour"


def _aim_and_prompt(client, run_id: str, rt: dict, **aim_body: object) -> dict:  # type: ignore[no-untyped-def]
    """先瞄準再執行（通道的每一個提示都這樣）。"""
    aimed = client.post(f"/api/v1/agent/runs/{run_id}/aim", json=aim_body, headers=rt)
    assert aimed.status_code == 200 and aimed.json()["aim_id"], aimed.text
    r = client.post(
        f"/api/v1/agent/runs/{run_id}/prompt", json={"aim_id": aimed.json()["aim_id"], "see": SEE}, headers=rt
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_picture_png_and_ruler_mapping() -> None:
    import struct
    import zlib

    from rtgaia_core.agent import picture

    img = np.zeros((4, 6, 3), np.uint8)
    img[1, 2] = (10, 20, 30)
    data = picture.png(img)
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    w, h = struct.unpack(">II", data[16:24])
    assert (w, h) == (6, 4)
    idat = data[data.index(b"IDAT") + 4 : data.index(b"IEND") - 8]
    rows = np.frombuffer(zlib.decompress(idat), np.uint8).reshape(4, 1 + 18)
    assert list(rows[1, 1 + 6 : 1 + 9]) == [10, 20, 30]
    # 刻度 0–1000 → 體素（夾在範圍內）；500 在正中間
    assert picture.ruler_to_ij(500, 500, 100, 200) == (50, 100)
    assert picture.ruler_to_ij(1000, 0, 100, 200) == (0, 199)
    ruled = picture.with_ruler(np.zeros((50, 80, 3), np.uint8))
    assert ruled.shape == (50 + 2 * picture.RULER_MARGIN, 80 + 2 * picture.RULER_MARGIN, 3)


def test_channel_run_over_mcp(agent_driver: Session, client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    import base64

    from rtgaia_core.agent import workbench

    drv = agent_driver
    seen = _fake_nninteractive(monkeypatch)
    key = {"X-RTGaia-Agent": drv._post("/api/v1/agent/tokens", {"label": "Claude Code"})["token"]}

    # 外部 agent 用自己的金鑰開一次執行 → 這次執行專用的金鑰
    r = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id, "summary": "Heart only"}, headers=key)
    assert r.status_code == 201, r.text
    run = r.json()["run"]
    run_id, rt = run["run_id"], {"X-RTGaia-Agent": r.json()["token"]}
    assert (run["runner"], run["mode"], run["profile_name"]) == ("mcp", "autopilot", "Claude Code")
    # 執行的金鑰不能再開執行；工作台只認這次執行的金鑰
    r = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id}, headers=rt)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "RUN_TOKEN"
    r = client.get(f"/api/v1/agent/runs/{run_id}/overview", headers=key)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "NOT_THIS_RUN"

    over = client.get(f"/api/v1/agent/runs/{run_id}/overview", headers=rt).json()
    assert base64.b64decode(over["image"])[:4] == b"\x89PNG" and over["shown"][0] == 5
    middle = over["slices"] // 2

    sid = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": "Heart_AI"}, headers=rt).json()[
        "structure_id"
    ]
    view = client.get(f"/api/v1/agent/runs/{run_id}/view", params={"slice": middle, "structure_id": sid}, headers=rt)
    assert view.status_code == 200, view.text
    assert view.json()["structure"] == {
        "structure_id": sid,
        "name": "Heart_AI",
        "volume_cc": 0.0,
        "on_this_slice": False,
    }
    r = client.get(f"/api/v1/agent/runs/{run_id}/view", params={"slice": over["slices"] + 1}, headers=rt)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "BAD_SLICE"

    # 沒瞄準不能執行；先瞄準 → 三個方向通過落點的圖＋落點的檢查
    r = client.post(f"/api/v1/agent/runs/{run_id}/prompt", json={"aim_id": "nope", "see": SEE}, headers=rt)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NO_AIM"
    aim_body = {"structure_id": sid, "plane": "axial", "slice": middle, "x": 500, "y": 500, "why": "heart"}
    aimed = client.post(f"/api/v1/agent/runs/{run_id}/aim", json=aim_body, headers=rt).json()
    assert aimed["aim_id"] and aimed["blocks"] == [] and aimed["in_body"] is True and aimed["step"] == 1
    assert aimed["slices"] == {"axial": middle, "coronal": 65, "sagittal": 65}
    assert [p["plane"] for p in aimed["panels"]] == ["axial", "coronal", "sagittal"]
    assert base64.b64decode(aimed["image"])[:4] == b"\x89PNG"
    # 執行時要說三個方向各看到什麼
    r = client.post(
        f"/api/v1/agent/runs/{run_id}/prompt", json={"aim_id": aimed["aim_id"], "see": {"axial": "x"}}, headers=rt
    )
    assert r.status_code == 422 and r.json()["detail"]["missing"] == ["coronal", "sagittal"]

    # 執行 → nnInteractive（先以結構目前的輪廓起始）→ 寫進結構，標成這次執行的；回結果的三面圖與 3D 摘要
    out = client.post(
        f"/api/v1/agent/runs/{run_id}/prompt", json={"aim_id": aimed["aim_id"], "see": SEE, "why": "heart"}, headers=rt
    ).json()
    assert out["changed"] is True and out["volume_cc"] > 0 and out["volume_before_cc"] == 0 and out["step"] == 1
    assert out["slices"]["axial"] == [middle, middle] and out["pieces"] == 1
    assert base64.b64decode(out["image"])[:4] == b"\x89PNG" and len(out["panels"]) == 3
    assert [s["path"].rsplit("/", 1)[-1] for s in seen] == ["seed", "interact"]
    assert seen[1]["body"]["point"] == [middle - 1, 64, 64]  # 切片號碼 ＝ k＋1；刻度 500 ＝ 第 64 個體素
    st = next(s for s in drv.structures() if s["structure_id"] == sid)
    assert st["agent"]["run_id"] == run_id and st["agent"]["label"] == "Claude Code"
    assert _versions(drv, sid)[-1]["note"].startswith(f"agent:{run_id}")
    # 瞄準用過就沒了
    r = client.post(f"/api/v1/agent/runs/{run_id}/prompt", json={"aim_id": aimed["aim_id"], "see": SEE}, headers=rt)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NO_AIM"
    # 結構沒被別人改 → 下一個提示不用重新起始；框也可以，而且可以框在冠狀面上
    box = {"structure_id": sid, "plane": "coronal", "slice": 65, "x": 400, "y": 400, "x2": 450, "y2": 460}
    _aim_and_prompt(client, run_id, rt, **box)
    assert [s["path"].rsplit("/", 1)[-1] for s in seen[2:]] == ["interact"]
    # 冠狀面：橫的是 i、直的是 k（頭在上 → k 反過來）、第 65 片 ＝ j 64
    assert seen[-1]["body"] == {"kind": "bbox", "box": [[21, 24], [64, 65], [51, 58]], "positive": True}
    after = client.get(f"/api/v1/agent/runs/{run_id}/view", params={"slice": middle, "structure_id": sid}, headers=rt)
    assert after.json()["structure"]["on_this_slice"] is True
    side = client.get(
        f"/api/v1/agent/runs/{run_id}/view",
        params={"plane": "sagittal", "slice": 65, "structure_id": sid, "x": 500, "y": 500, "fov_mm": 60},
        headers=rt,
    ).json()
    assert side["plane"] == "sagittal" and side["structure"]["on_this_slice"] is True
    assert side["ruler_x"][1] - side["ruler_x"][0] < 500  # 放大了：刻度只有中間那一段

    # 每次看圖、瞄準、每個提示都記成一步（面板「過去的執行」）；瞄準那一步有三面圖
    steps = drv._get(f"/api/v1/agent/runs/{run_id}/steps")["items"]
    assert [(s["kind"], s["payload"].get("action")) for s in steps] == [
        ("look", "overview"),
        ("look", "view"),
        ("aim", "include"),
        ("act", "include"),
        ("aim", "box"),
        ("act", "box"),
        ("look", "view"),
        ("look", "view"),
    ]
    assert steps[3]["payload"]["roi"] == "Heart_AI" and steps[3]["payload"]["see"] == SEE
    assert steps[2]["has_image"] and not steps[3]["has_image"]

    # 人在面板按暫停 → 這次執行的請求回 409（查狀態可以）；繼續 → 照常
    drv._patch(f"/api/v1/agent/runs/{run_id}", {"status": "paused"})
    r = client.post(f"/api/v1/agent/runs/{run_id}/aim", json=aim_body, headers=rt)
    assert r.status_code == 409 and r.json()["code"] == "AGENT_RUN_PAUSED"
    assert client.get(f"/api/v1/agent/runs/{run_id}", headers=rt).json()["run"]["status"] == "paused"
    drv._patch(f"/api/v1/agent/runs/{run_id}", {"status": "running"})

    # 後端重啟（工作台在記憶體）：用掉的提示次數與畫過的點從步驟紀錄找回來
    def shots(b):  # type: ignore[no-untyped-def]
        return [(s.n, s.kind, s.lo, s.hi, s.undone) for s in b.shots[sid]]

    shots_before = shots(workbench.bench(run_id))
    workbench._benches.pop(run_id)
    assert client.get(f"/api/v1/agent/runs/{run_id}/view", params={"slice": middle}, headers=rt).status_code == 200
    restored = workbench.bench(run_id)
    assert restored.prompts[sid] == 2 and shots(restored) == shots_before

    # 預算：每個結構的提示次數
    drv._put("/api/v1/settings/agent", {"profiles": [PROFILE], "budgets": {"steps_per_roi": 3}})
    assert _aim_and_prompt(client, run_id, rt, **{**aim_body, "x": 700})["prompts_left"] == 0
    aimed = client.post(f"/api/v1/agent/runs/{run_id}/aim", json={**aim_body, "x": 300}, headers=rt).json()
    r = client.post(f"/api/v1/agent/runs/{run_id}/prompt", json={"aim_id": aimed["aim_id"], "see": SEE}, headers=rt)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "BUDGET"

    # 交代、結束 → 金鑰作廢、工作台收掉；可以一鍵復原
    done = client.post(
        f"/api/v1/agent/runs/{run_id}/finish", json={"report": {"check": [{"name": "Heart_AI"}]}}, headers=rt
    ).json()["run"]
    assert done["status"] == "done" and done["report"] == {"check": [{"name": "Heart_AI"}]}
    assert workbench.bench(run_id) is None
    r = client.get(f"/api/v1/agent/runs/{run_id}/view", params={"slice": middle}, headers=rt)
    assert r.status_code == 409 and r.json()["code"] == "AGENT_TOKEN_INVALID"
    assert drv._post(f"/api/v1/agent/runs/{run_id}/revert", {})["deleted"] == ["Heart_AI"]


def test_aim_refuses_obvious_mistakes_and_undo_goes_back(agent_driver: Session, client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """瞄準擋下明顯錯的落點；瞄準之後結構變了要重瞄；退回一步、退回到第 N 步；之後有人改過就不退；重啟後退不回去。"""
    from rtgaia_core.agent import workbench

    drv = agent_driver
    _fake_nninteractive(monkeypatch)
    key = {"X-RTGaia-Agent": drv._post("/api/v1/agent/tokens", {"label": "Codex"})["token"]}
    started = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id}, headers=key).json()
    run_id, rt = started["run"]["run_id"], {"X-RTGaia-Agent": started["token"]}
    middle = client.get(f"/api/v1/agent/runs/{run_id}/overview", headers=rt).json()["slices"] // 2

    def create(name: str) -> str:
        r = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": name}, headers=rt)
        return r.json()["structure_id"]

    def aim(**body: object) -> dict:
        r = client.post(f"/api/v1/agent/runs/{run_id}/aim", json=body, headers=rt)
        assert r.status_code == 200, r.text
        return r.json()

    def volume(sid: str) -> float:
        return next(s for s in drv.structures() if s["structure_id"] == sid)["volume_cc"]

    heart, lung = create("Heart_AI"), create("Lung_L_AI")
    # 身體外（假體角落 HU −496）：加入擋下、沒有瞄準編號；排除不擋（只提醒排除的地方本來就沒畫到）
    out = aim(structure_id=heart, slice=1, x=5, y=5)
    assert out["aim_id"] is None and [b["code"] for b in out["blocks"]] == ["OUTSIDE_BODY"] and not out["in_body"]
    out = aim(structure_id=heart, slice=1, x=5, y=5, positive=False)
    assert out["aim_id"] and [w["code"] for w in out["warnings"]] == ["NOT_IN_TARGET"]
    # 落在別的器官裡（心臟不該跟肺重疊）→ 擋下；同一個器官／目標在肺裡就不擋
    _aim_and_prompt(client, run_id, rt, structure_id=lung, slice=middle, x=300, y=300)
    out = aim(structure_id=heart, slice=middle, x=302, y=302)
    assert [b["code"] for b in out["blocks"]] == ["IN_OTHER"] and out["inside"] == ["Lung_L_AI"]
    gtv = create("GTVp_AI")
    assert aim(structure_id=gtv, slice=middle, x=302, y=302)["blocks"] == []

    # 兩下：第 1 步、第 2 步；瞄準時說了預期範圍 → 結果超出就警告
    _aim_and_prompt(client, run_id, rt, structure_id=heart, slice=middle, x=500, y=500)
    second = _aim_and_prompt(
        client,
        run_id,
        rt,
        structure_id=heart,
        plane="coronal",
        slice=65,
        x=400,
        y=300,
        x2=450,
        y2=500,
        expect_slices=[middle, middle],
    )
    assert second["step"] == 2 and "BEYOND_EXPECTED" in [w["code"] for w in second["warnings"]]
    # 瞄準之後結構變了（人改了）→ 要重瞄
    pending = aim(structure_id=heart, slice=middle, x=700, y=700)
    _edit(drv, heart, (100, 100, 2))
    r = client.post(f"/api/v1/agent/runs/{run_id}/prompt", json={"aim_id": pending["aim_id"], "see": SEE}, headers=rt)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "AIM_STALE"
    # 人改過之後 agent 不能退回它自己的步驟（不蓋掉人的修改）
    r = client.post(f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": heart, "why": WHY}, headers=rt)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "EDITED_SINCE"

    # 換一個結構重新來：退回一步 → 回到第 1 步後的體積；退回到 0 → 空的
    liver = create("Liver_AI")
    one = _aim_and_prompt(client, run_id, rt, structure_id=liver, slice=middle, x=750, y=750)
    # 第二下緊貼著第一下（同一塊，沒有警告）
    two = _aim_and_prompt(client, run_id, rt, structure_id=liver, slice=middle, x=770, y=770)
    assert two["volume_cc"] > one["volume_cc"]
    # 結果沒有警告：退回要寫出哪裡不對
    r = client.post(f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": liver}, headers=rt)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "WHY_REQUIRED"
    r = client.post(f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": liver, "why": WHY}, headers=rt).json()
    assert r["undone"] == [2] and r["volume_cc"] == one["volume_cc"]
    assert volume(liver) == pytest.approx(one["volume_cc"], abs=0.01)
    three = _aim_and_prompt(client, run_id, rt, structure_id=liver, slice=middle, x=850, y=850)
    assert three["step"] == 3
    r = client.post(
        f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": liver, "to_step": 0, "why": WHY}, headers=rt
    ).json()
    assert r["undone"] == [1, 3] and r["volume_cc"] == 0 and volume(liver) == 0
    r = client.post(f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": liver, "why": WHY}, headers=rt)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "NOTHING_TO_UNDO"
    steps = drv._get(f"/api/v1/agent/runs/{run_id}/steps")["items"]
    assert [s["payload"]["undone"] for s in steps if s["payload"].get("action") == "undo"] == [[2], [1, 3]]
    # 退回的步驟留在圖上（灰色）；重啟後找得回來，但原內容沒有了 → 退不回去，照說
    four = _aim_and_prompt(client, run_id, rt, structure_id=liver, slice=middle, x=750, y=750)
    assert four["step"] == 4
    workbench._benches.pop(run_id)
    inspect = client.get(f"/api/v1/agent/runs/{run_id}/inspect", params={"structure_id": liver}, headers=rt).json()
    assert inspect["volume_cc"] == four["volume_cc"] and inspect["slices"]["axial"] == [middle, middle]
    assert [(s.n, s.undone) for s in workbench.bench(run_id).shots[liver]] == [
        (1, True),
        (2, True),
        (3, True),
        (4, False),
    ]
    r = client.post(f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": liver, "why": WHY}, headers=rt)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "UNDO_LOST"
    client.post(f"/api/v1/agent/runs/{run_id}/finish", json={}, headers=rt)


def test_agent_lasso_scribble_box_exclude_and_body_op(agent_driver: Session, client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """套索、塗抹、排除的框都先瞄準再執行；外輪廓用結構運算（算一步、可退回、不算提示預算）；開執行回標準 OAR。"""
    from rtgaia_core.agent import workbench

    drv = agent_driver
    seen = _fake_nninteractive(monkeypatch)
    key = {"X-RTGaia-Agent": drv._post("/api/v1/agent/tokens", {"label": "Codex"})["token"]}
    started = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id, "summary": "畫肺部OAR"}, headers=key)
    started = started.json()
    std = started["standard_rois"]
    assert std["site"] == "thorax"
    assert [r["name"] for r in std["rois"]][:4] == ["External", "Lung_R", "Lung_L", "Heart"]
    assert {r["name"]: r["method"] for r in std["rois"]}["External"] == "op"
    run_id, rt = started["run"]["run_id"], {"X-RTGaia-Agent": started["token"]}
    middle = client.get(f"/api/v1/agent/runs/{run_id}/overview", headers=rt).json()["slices"] // 2

    def create(name: str) -> str:
        r = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": name}, headers=rt)
        return r.json()["structure_id"]

    def aim(**body: object):  # type: ignore[no-untyped-def]
        body = {"plane": "axial", "slice": middle, **body}
        return client.post(f"/api/v1/agent/runs/{run_id}/aim", json=body, headers=rt)

    liver = create("Liver_AI")
    square = [[400, 400], [600, 400], [600, 600], [400, 600]]
    r = aim(structure_id=liver, shape="lasso", points=square[:2])
    assert r.status_code == 422 and r.json()["detail"]["code"] == "BAD_PROMPT"
    aimed = aim(structure_id=liver, shape="lasso", points=square).json()
    assert aimed["aim_id"] and aimed["kind"] == "lasso" and aimed["blocks"] == []
    assert aimed["slices"]["axial"] == middle
    out = client.post(
        f"/api/v1/agent/runs/{run_id}/prompt", json={"aim_id": aimed["aim_id"], "see": SEE}, headers=rt
    ).json()
    body = seen[-1]["body"]
    assert body["kind"] == "lasso" and body["positive"] is True and body["box"][0] == [middle - 1, middle]
    # 刻度 400–600 ＝ 128 格裡的第 51–76 格（含）→ 26 × 26
    assert body["box"][1:] == [[51, 77], [51, 77]] and out["volume_cc"] > 0
    lasso_cc = out["volume_cc"]
    # 塗抹排除：清掉它蓋到的；排除的框也可以
    out = _aim_and_prompt(
        client, run_id, rt, structure_id=liver, plane="axial", slice=middle, shape="scribble",
        points=[[450, 500], [550, 500]], positive=False,
    )  # fmt: skip
    assert seen[-1]["body"]["kind"] == "scribble" and seen[-1]["body"]["positive"] is False
    assert out["volume_cc"] < lasso_cc
    out = _aim_and_prompt(
        client, run_id, rt, structure_id=liver, plane="axial", slice=middle, x=420, y=420, x2=460, y2=460,
        positive=False,
    )  # fmt: skip
    assert seen[-1]["body"]["kind"] == "bbox" and seen[-1]["body"]["positive"] is False and out["step"] == 3
    steps = drv._get(f"/api/v1/agent/runs/{run_id}/steps")["items"]
    acts = [s["payload"] for s in steps if s["kind"] == "act"]
    assert [(a["action"], a["positive"]) for a in acts] == [("lasso", True), ("scribble", False), ("box", False)]
    assert len(acts[0]["path"]) == 4
    # 重啟後形狀找得回來（圖上照路徑畫）
    workbench._benches.pop(run_id)
    client.get(f"/api/v1/agent/runs/{run_id}/view", params={"slice": middle, "structure_id": liver}, headers=rt)
    restored = workbench.bench(run_id).shots[liver]
    assert [(s.kind, s.positive, len(s.path)) for s in restored] == [
        ("lasso", True, 4),
        ("scribble", False, 2),
        ("box", False, 0),
    ]

    # 外輪廓：結構運算；不能用的運算擋下
    ext = create("External_AI")
    r = client.post(f"/api/v1/agent/runs/{run_id}/op", json={"structure_id": ext, "op": "threshold"}, headers=rt)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "BAD_OP"
    r = client.post(f"/api/v1/agent/runs/{run_id}/op", json={"structure_id": ext, "op": "body"}, headers=rt)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["changed"] is True and out["volume_cc"] > lasso_cc and out["step"] == 1
    assert workbench.bench(run_id).prompts.get(ext, 0) == 0
    r = client.post(f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": ext, "why": WHY}, headers=rt).json()
    assert r["undone"] == [1] and r["volume_cc"] == 0

    # 推得的結構：新的結構上先布林（從畫好的結構合起來）、再外擴／內縮；每一步都可以退回
    body_cc = client.post(f"/api/v1/agent/runs/{run_id}/op", json={"structure_id": ext, "op": "body"}, headers=rt)
    body_cc = body_cc.json()["volume_cc"]
    inner = create("Body-5mm_AI")
    op = {"structure_id": inner, "op": "boolean", "params": {"mode": "union", "other_structure_ids": [ext]}}
    got = client.post(f"/api/v1/agent/runs/{run_id}/op", json=op, headers=rt).json()
    assert got["volume_cc"] == pytest.approx(body_cc, abs=0.01)
    op = {"structure_id": inner, "op": "margin", "params": {"mode": "shrink", "margin_mm": 5, "superior_mm": 0}}
    shrunk = client.post(f"/api/v1/agent/runs/{run_id}/op", json=op, headers=rt).json()
    assert 0 < shrunk["volume_cc"] < body_cc and shrunk["step"] == 2
    op = {"structure_id": inner, "op": "margin", "params": {"mode": "expand", "margin_mm": 150}}
    r = client.post(f"/api/v1/agent/runs/{run_id}/op", json=op, headers=rt)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "BAD_OP"
    r = client.post(f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": inner, "why": WHY}, headers=rt).json()
    assert r["undone"] == [2] and r["volume_cc"] == pytest.approx(body_cc, abs=0.01)
    # 開／閉運算：球的半徑＋六個方向；開運算只會變小、閉運算只會變大；退回一樣可以
    op = {"structure_id": inner, "op": "open", "params": {"radius_mm": 10, "superior_mm": 2, "inferior_mm": 2}}
    opened = client.post(f"/api/v1/agent/runs/{run_id}/op", json=op, headers=rt)
    assert opened.status_code == 200, opened.text
    opened = opened.json()
    assert 0 < opened["volume_cc"] <= body_cc and opened["step"] == 3
    op = {"structure_id": inner, "op": "close", "params": {"radius_mm": 5, "right_mm": 8, "left_mm": 8}}
    closed = client.post(f"/api/v1/agent/runs/{run_id}/op", json=op, headers=rt).json()
    assert closed["volume_cc"] >= opened["volume_cc"] and closed["step"] == 4
    op = {"structure_id": inner, "op": "close", "params": {"radius_mm": 120}}
    r = client.post(f"/api/v1/agent/runs/{run_id}/op", json=op, headers=rt)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "BAD_OP"
    r = client.post(f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": inner, "why": WHY}, headers=rt).json()
    assert r["undone"] == [4] and r["volume_cc"] == pytest.approx(opened["volume_cc"], abs=0.01)
    client.post(f"/api/v1/agent/runs/{run_id}/finish", json={}, headers=rt)

    # 副駕駛的瞄準也收套索、塗抹（病人座標、同一片軸向）
    app = drv._app.state.rtgaia
    grid = app.store.get(drv.session_id).dataset.primary.grid
    sid = drv.create_structure("Liver")["structure_id"]

    def world(i: int, j: int) -> str:
        return ",".join(str(float(v)) for v in grid.index_to_world([i, j, 19]).reshape(-1))

    url = f"/api/v1/studies/{drv.study_id}/agent-aim"
    path = ";".join(world(i, j) for i, j in ((50, 50), (70, 50), (70, 70), (50, 70)))
    query = {"structure_id": sid, "world": world(50, 50), "shape": "lasso", "path": path}
    out = drv._unwrap(drv._client.get(url, params=query, headers=drv._headers))
    assert out["slices"]["axial"] == 20 and out["blocks"] == [] and len(out["center"]) == 3
    assert grid.world_to_index(out["center"]).reshape(-1)[2] == pytest.approx(19)


def test_copilot_aims_and_inspects_through_the_study(agent_driver: Session) -> None:
    """副駕駛（介面裡）用的瞄準與看結果：病人座標進、三面圖與檢查出；不寫入。"""
    drv = agent_driver
    sid = drv.create_structure("Heart")["structure_id"]
    other = drv.create_structure("Esophagus")["structure_id"]
    _edit(drv, other, (63, 63, 19))
    app = drv._app.state.rtgaia
    grid = app.store.get(drv.session_id).dataset.primary.grid
    world = ",".join(str(float(v)) for v in grid.index_to_world([64, 64, 19]).reshape(-1))
    url = f"/api/v1/studies/{drv.study_id}/agent-aim"
    out = drv._get(url, structure_id=sid, world=world)
    assert out["image"].startswith("data:image/png;base64,") and out["slices"] == {
        "axial": 20,
        "coronal": 65,
        "sagittal": 65,
    }
    assert [b["code"] for b in out["blocks"]] == ["IN_OTHER"] and out["inside"] == ["Esophagus"]
    corner = ",".join(str(float(v)) for v in grid.index_to_world([1, 1, 0]).reshape(-1))
    out = drv._get(url, structure_id=sid, world=corner)
    assert [b["code"] for b in out["blocks"]] == ["OUTSIDE_BODY"]
    r = drv._client.get(url, params={"structure_id": sid, "world": "1e6,0,0"}, headers=drv._headers)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "OUTSIDE_IMAGE"
    # 看結果：空的沒有圖；有東西 → 3D 範圍、幾塊、超出預期範圍的警告
    assert drv._get(f"/api/v1/studies/{drv.study_id}/agent-inspect", structure_id=sid)["empty"] is True
    _edit(drv, sid, (20, 20, 5))
    got = drv._get(f"/api/v1/studies/{drv.study_id}/agent-inspect", structure_id=sid, expect="20,20")
    assert got["slices"]["axial"] == [6, 8] and got["extent_mm"]["head_foot"] == 7.5
    assert "BEYOND_EXPECTED" in [w["code"] for w in got["warnings"]] and got["image"].startswith("data:image/png")


def test_aim_planes_follow_the_viewer() -> None:
    """三個方向的擺法跟檢視器一樣（病人右在左、頭在上、矢狀前在左），刻度 ↔ 體素來回一致；方向反過來的影像也對。"""
    from types import SimpleNamespace

    from rtgaia_core.agent import aim

    grid = SimpleNamespace(size=(10, 20, 30), spacing=(1.0, 1.0, 2.0), direction=[1, 0, 0, 0, 1, 0, 0, 0, 1])
    ax, cor, sag = (aim.frame(grid, p) for p in aim.PLANES)
    assert (ax.h, ax.v, ax.s, ax.flip_h, ax.flip_v) == (0, 1, 2, False, False)
    assert (cor.h, cor.v, cor.s, cor.flip_v) == (0, 2, 1, True)  # k 往頭走 → 畫面上 k 大的在上
    assert (sag.h, sag.v, sag.s, sag.flip_h, sag.flip_v) == (1, 2, 0, False, True)
    for fr in (ax, cor, sag):
        p = (3, 7, 11)
        x, y = aim.to_ruler(fr, p)
        assert aim.from_ruler(fr, p[fr.s] + 1, x, y) == p
    assert aim.from_ruler(cor, 1, 0, 0)[2] == 29  # 冠狀圖最上面 ＝ 最靠頭的那一片
    flipped = SimpleNamespace(size=(10, 20, 30), spacing=(1.0, 1.0, 2.0), direction=[-1, 0, 0, 0, 1, 0, 0, 0, -1])
    fa, fc = aim.frame(flipped, "axial"), aim.frame(flipped, "coronal")
    assert fa.flip_h and not fc.flip_v
    vol = np.arange(30 * 20 * 10).reshape(30, 20, 10)
    assert aim._plane(vol, fc, 5)[0, 0] == vol[0, 5, 9]  # 方向反過來：左上角是 i 最大、k 最小（最靠頭）
    # 放大：刻度範圍對齊體素邊界、夾在 0–1000 裡
    xr, yr = aim.zoom(ax, (50.0, 500.0), 4.0)
    assert xr == (0.0, 400.0) and yr == (400.0, 600.0)


def test_a_channel_run_that_stops_reporting_is_marked_stopped(agent_driver: Session, client) -> None:
    import asyncio

    from rtgaia_core.agent import sweep

    drv = agent_driver
    app = drv._app.state.rtgaia
    key = {"X-RTGaia-Agent": drv._post("/api/v1/agent/tokens", {"label": "Codex"})["token"]}
    started = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id}, headers=key).json()
    run_id = started["run"]["run_id"]
    app.agent_store.runs_by_id[run_id].updated_at = (datetime.now(UTC) - timedelta(minutes=6)).isoformat(
        timespec="seconds"
    )
    assert asyncio.run(sweep.settle_stale_runs(app)) == [run_id]
    run = app.agent_store.runs_by_id[run_id]
    assert run.status == "stopped" and run.error == "外部 Agent 沒有再回報"
    # 讀寫唯讀的金鑰不能開執行
    ro = {"X-RTGaia-Agent": drv._post("/api/v1/agent/tokens", {"label": "ro", "read_only": True})["token"]}
    r = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id}, headers=ro)
    assert r.status_code == 403


def test_mcp_contours_through_the_agent_channel(agent_driver: Session, client, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    """MCP 的工具一路走到後端（記憶體模式：金鑰走 X-RTGaia-Agent）：開執行、看圖、點、暫停、交代。"""
    import json as _json

    drv = agent_driver
    _fake_nninteractive(monkeypatch)
    mcp = _mcp_module()
    key = drv._post("/api/v1/agent/tokens", {"label": "Claude Code"})["token"]

    class ClientApi(mcp.Api):  # type: ignore[name-defined,misc]
        def call(self, method, path, *, query=None, body=None, session_id=None, own_key=False):  # type: ignore[no-untyped-def]
            token = self.run["token"] if self.run is not None and not own_key else self.key
            r = client.request(method, "/api/v1" + path, params=query, json=body, headers={"X-RTGaia-Agent": token})
            return r.status_code, r.json() if r.content else None

    api = ClientApi("http://x", key)
    n = 0

    def tool(tool_name: str, **arguments: object) -> tuple[bool, list[dict]]:
        nonlocal n
        n += 1
        params = {"name": tool_name, "arguments": arguments}
        mcp.handle(api, {"jsonrpc": "2.0", "id": n, "method": "tools/call", "params": params})
        result = _json.loads(capsys.readouterr().out.strip().splitlines()[-1])["result"]
        return not result["isError"], result["content"]

    ok, content = tool("overview")
    assert not ok and "start_run" in content[0]["text"]
    ok, content = tool("list_cases", filter=drv.case_id[:6])
    assert ok and _json.loads(content[0]["text"])["result"][0]["case_id"] == drv.case_id
    ok, content = tool("start_run", case_id=drv.case_id, summary="Heart", model="claude")
    assert ok, content
    run_id = _json.loads(content[0]["text"])["result"]["run_id"]
    ok, content = tool("overview")
    assert ok and content[0]["type"] == "image" and content[0]["mimeType"] == "image/png"
    slices = _json.loads(content[1]["text"])["slices"]
    ok, content = tool("create_structure", name="Heart_AI")
    sid = _json.loads(content[0]["text"])["result"]["structure_id"]
    ok, content = tool("aim", structure_id=sid, slice=slices // 2, x=500, y=500, expect_slices=[1, slices])
    assert ok and content[0]["type"] == "image"
    aim_id = _json.loads(content[1]["text"])["aim_id"]
    ok, content = tool("prompt", aim_id=aim_id, see=SEE, why="heart")
    assert ok and content[0]["type"] == "image" and _json.loads(content[1]["text"])["volume_cc"] > 0
    ok, content = tool("inspect", structure_id=sid)
    assert ok and _json.loads(content[1]["text"])["pieces"] == 1
    ok, content = tool("view", slice=65, structure_id=sid, plane="coronal", x=500, y=500, fov_mm=80)
    assert ok and _json.loads(content[1]["text"])["structure"]["on_this_slice"] is True
    # 結果沒有漏出去的警告：退回要說出哪裡不對
    ok, content = tool("undo", structure_id=sid)
    assert not ok and "WHY_REQUIRED" in content[0]["text"]
    ok, content = tool("undo", structure_id=sid, why=WHY)
    assert ok and _json.loads(content[0]["text"])["undone"] == [1]

    # 人在面板按暫停 → 工具說暫停中；停止 → 工具說結束了、收掉
    drv._patch(f"/api/v1/agent/runs/{run_id}", {"status": "paused"})
    ok, content = tool("view", slice=1)
    assert not ok and _json.loads(content[0]["text"])["paused"] is True
    ok, content = tool("run_status")
    assert ok and _json.loads(content[0]["text"])["result"]["status"] == "paused"
    drv._patch(f"/api/v1/agent/runs/{run_id}", {"status": "stopped"})
    ok, content = tool("view", slice=1)
    body = _json.loads(content[0]["text"])
    assert not ok and body["run_ended"] is True and body["status"] == "stopped" and api.run is None

    # 再開一次、正常交代
    tool("start_run", case_id=drv.case_id)
    ok, content = tool("finish", reliable=["Heart_AI"], note="ok")
    assert ok and _json.loads(content[0]["text"])["result"]["status"] == "done" and api.run is None


def test_a_channel_run_opens_its_background_session_on_the_first_request(agent_driver: Session, client) -> None:
    """通道執行的金鑰第一個請求就開好背景 session：沒人開著病例（或後端重啟過）也能用一般 API 建結構。
    （記憶體模式沒有 DB，放掉人的 session 病例就沒了；「沒人開著」在有 DB 的 demo 上驗。）"""
    drv = agent_driver
    app = drv._app.state.rtgaia
    key = {"X-RTGaia-Agent": drv._post("/api/v1/agent/tokens", {"label": "Codex"})["token"]}
    started = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id}, headers=key).json()
    run_id, rt = started["run"]["run_id"], {"X-RTGaia-Agent": started["token"]}
    assert app.store.slot_session("anonymous", run_id) is None
    r = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": "Probe_AI"}, headers=rt)
    assert r.status_code == 201, r.text
    assert app.store.slot_session("anonymous", run_id) is not None
    sid = r.json()["structure_id"]
    r = client.patch(f"/api/v1/structures/{sid}", json={"name": "Probe2_AI"}, headers=rt)
    assert r.status_code == 200, r.text


def test_bench_reuses_its_nninteractive_session_and_fails_fast(agent_driver: Session, client, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """nnInteractive 的 session：記在執行紀錄（後端重啟後接著用、結束時照紀錄關）；開不起來（名額滿）馬上說，不空等。"""
    import asyncio
    from types import SimpleNamespace

    from rtgaia_core.agent import workbench

    drv = agent_driver
    app = drv._app.state.rtgaia
    key = {"X-RTGaia-Agent": drv._post("/api/v1/agent/tokens", {"label": "Codex"})["token"]}
    started = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id}, headers=key).json()
    run_id, rt = started["run"]["run_id"], {"X-RTGaia-Agent": started["token"]}
    client.get(f"/api/v1/agent/runs/{run_id}/overview", headers=rt)
    calls: list[tuple[str, str]] = []
    jobs: dict[str, object] = {}
    ready = {"job-1"}

    class FakePm:
        async def get_active(self, plugin_id):  # type: ignore[no-untyped-def]
            return SimpleNamespace(id=plugin_id)

        async def start_run(self, rec, **kw):  # type: ignore[no-untyped-def]
            job_id = f"job-{len(jobs) + 1}"
            jobs[job_id] = SimpleNamespace(status="running", error=None)
            return SimpleNamespace(job_id=job_id)

    class FakeQueue:
        async def get(self, job_id):  # type: ignore[no-untyped-def]
            return jobs.get(job_id)

    async def call(pm, rec, b, method, path, body=None):  # type: ignore[no-untyped-def]
        calls.append((method, path))
        job_id = path.split("/")[1]
        if path.endswith("/close"):
            return 204, None
        return (200, {"status": "ready"}) if job_id in ready else (410, None)

    async def plugins():  # type: ignore[no-untyped-def]
        return FakePm()

    async def queue():  # type: ignore[no-untyped-def]
        return FakeQueue()

    monkeypatch.setattr(app, "plugins_async", plugins)
    monkeypatch.setattr(app, "job_queue_async", queue)
    monkeypatch.setattr(workbench, "_call", call)
    b = workbench.bench(run_id)
    session = app.store.slot_session("anonymous", run_id)
    series = session.dataset.primary
    mg = session.mask_grid_for(series.frame_of_reference_uid)
    live = asyncio.run(workbench._ensure_live(app, session, b, series, mg))[2]
    assert live.job_id == "job-1" and app.agent_store.runs_by_id[run_id].stats["nni"]["job_id"] == "job-1"
    # 後端重啟（工作台不在了）：接著用同一個 session，不另開
    workbench._benches.pop(run_id)
    b2, _ = asyncio.run(workbench.session_for(app, app.agent_store.runs_by_id[run_id], user="anonymous", role="admin"))
    assert asyncio.run(workbench._ensure_live(app, session, b2, series, mg))[2].job_id == "job-1" and len(jobs) == 1
    # plugin 那邊收掉了、新開的又因為名額滿失敗 → 馬上回錯，不等到逾時
    ready.clear()
    b2.live = None
    workbench.READY_TIMEOUT_S, before = 5.0, workbench.READY_TIMEOUT_S

    async def failing(rec, **kw):  # type: ignore[no-untyped-def]
        jobs["job-2"] = SimpleNamespace(status="failed", error="PL-DOWN: concurrency limit (429)")
        return SimpleNamespace(job_id="job-2")

    monkeypatch.setattr(FakePm, "start_run", lambda self, rec, **kw: failing(rec, **kw))
    try:
        with pytest.raises(workbench.BenchError) as err:
            asyncio.run(workbench._ensure_live(app, session, b2, series, mg))
    finally:
        workbench.READY_TIMEOUT_S = before
    assert "429" in err.value.message
    # 結束時：工作台不在記憶體也照執行紀錄關掉 plugin 的 session
    ready.add("job-1")
    workbench._benches.pop(run_id)
    asyncio.run(workbench.close(app, run_id))
    assert ("POST", "sessions/job-1/close") in calls


def test_bench_reopens_an_idle_nninteractive_session_from_the_structure(
    agent_driver: Session, client, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """plugin 把閒置的 session 收掉（410）→ 下一個提示開新的，先用結構目前的輪廓起始再點：之前畫的不會丟。"""
    from types import SimpleNamespace

    from rtgaia_core.agent import workbench

    drv = agent_driver
    app = drv._app.state.rtgaia
    key = {"X-RTGaia-Agent": drv._post("/api/v1/agent/tokens", {"label": "Codex"})["token"]}
    started = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id}, headers=key).json()
    run_id, rt = started["run"]["run_id"], {"X-RTGaia-Agent": started["token"]}
    middle = client.get(f"/api/v1/agent/runs/{run_id}/overview", headers=rt).json()["slices"] // 2
    sid = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": "Heart_AI"}, headers=rt).json()[
        "structure_id"
    ]
    jobs: dict[str, object] = {}
    alive: set[str] = set()
    seeds: list[tuple[str, int]] = []

    class FakePm:
        async def get_active(self, plugin_id):  # type: ignore[no-untyped-def]
            return SimpleNamespace(id=plugin_id)

        async def start_run(self, rec, **kw):  # type: ignore[no-untyped-def]
            job_id = f"job-{len(jobs) + 1}"
            jobs[job_id] = SimpleNamespace(status="running", error=None)
            alive.add(job_id)
            return SimpleNamespace(job_id=job_id)

    class FakeQueue:
        async def get(self, job_id):  # type: ignore[no-untyped-def]
            return jobs.get(job_id)

    async def call(pm, rec, b, method, path, body=None):  # type: ignore[no-untyped-def]
        job_id = path.split("/")[1]
        if job_id not in alive:
            return 410, None
        if method == "GET":
            return 200, {"status": "ready"}
        if path.endswith("/seed"):
            box = body["box"]
            shape = tuple(hi - lo for lo, hi in box) if box else ()
            seeds.append((job_id, int(workbench._unpack(body["bits"], shape).sum()) if box else 0))
            return 200, {"voxels": seeds[-1][1]}
        if path.endswith("/interact"):
            k, j, i = body["point"]
            return 200, {
                "box": [[k, k + 1], [j, j + 3], [i, i + 3]],
                "bits": workbench._pack(np.ones((1, 3, 3), np.uint8)),
                "ms": 1.0,
            }
        return 204, None

    async def plugins():  # type: ignore[no-untyped-def]
        return FakePm()

    async def queue():  # type: ignore[no-untyped-def]
        return FakeQueue()

    monkeypatch.setattr(app, "plugins_async", plugins)
    monkeypatch.setattr(app, "job_queue_async", queue)
    monkeypatch.setattr(workbench, "_call", call)
    body = {"structure_id": sid, "slice": middle, "x": 500, "y": 500}
    first = _aim_and_prompt(client, run_id, rt, **body)
    assert first["volume_cc"] > 0 and seeds == [("job-1", 0)]
    # plugin 那邊閒置太久收掉了 → 下一個提示開新的 session，先送結構目前的 9 個體素，再點
    alive.discard("job-1")
    second = _aim_and_prompt(client, run_id, rt, **{**body, "x": 300, "y": 300})
    assert seeds[-1] == ("job-2", 9)
    assert second["volume_before_cc"] == first["volume_cc"] and second["volume_cc"] > first["volume_cc"]
    assert app.agent_store.runs_by_id[run_id].stats["nni"]["job_id"] == "job-2"
    client.post(f"/api/v1/agent/runs/{run_id}/finish", json={}, headers=rt)


def test_agent_auto_contour_on_the_channel_counts_as_an_undoable_step(
    agent_driver: Session, client, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    """自動駕駛：開執行時列出模型涵蓋的 OAR；`auto_contour` 把模型的結果寫進 Agent 建的結構（每個算一步、可以退回、
    不算提示的預算）；模型沒涵蓋的名稱在 `missing`。模型本身（plugin job、暫存區）由 test_plugins 的端對端測試驗。"""
    from rtgaia_core.agent import workbench

    drv = agent_driver
    labels = {
        1: {"name": "heart", "tg263": "Heart"},
        2: {"name": "lung_upper_lobe_left", "tg263": "Lung_L"},
        3: {"name": "lung_lower_lobe_left", "tg263": None},
        4: {"name": "femur_left", "tg263": "Femur_Head_L"},
    }
    avail = automodel.recipes(labels)
    # 肺葉合成左肺；整根股骨不當股骨頭；右肺的肺葉不在 → 沒有 Lung_R、Lungs
    assert avail == {"Heart": ["heart"], "Lung_L": ["lung_upper_lobe_left", "lung_lower_lobe_left"]}
    assert automodel.match("Lung_L_AI", avail) == "Lung_L" and automodel.match("Left Lung", avail) == "Lung_L"
    assert automodel.match("Brainstem", avail) is None
    calls: list[dict] = []

    async def fake_available(app, *, user, role):  # type: ignore[no-untyped-def]
        return avail

    async def fake_segment(app, session, *, user, role, wanted, timeout_s=0):  # type: ignore[no-untyped-def]
        calls.append(wanted)
        grid = session.grid_for_frame(session.dataset.primary.frame_of_reference_uid)
        shape = tuple(reversed(grid.size))
        out = {}
        for n, tg in enumerate(sorted(wanted)):
            m = np.zeros(shape, dtype=bool)
            k = shape[0] // 2
            m[k - 2 : k + 2, 10 + 30 * n : 30 + 30 * n, 10:30] = True
            out[tg] = m
        return out, {"job_id": "job_fake", "seconds": 0.1}

    monkeypatch.setattr(automodel, "available", fake_available)
    monkeypatch.setattr(automodel, "segment", fake_segment)
    key = {"X-RTGaia-Agent": drv._post("/api/v1/agent/tokens", {"label": "Codex"})["token"]}
    started = client.post("/api/v1/agent/runs", json={"case_id": drv.case_id, "summary": "畫肺部OAR"}, headers=key)
    started = started.json()
    assert started["model_rois"] == ["Heart", "Lung_L"]
    run_id, rt = started["run"]["run_id"], {"X-RTGaia-Agent": started["token"]}

    def create(name: str) -> str:
        r = client.post(f"/api/v1/studies/{drv.study_id}/structures", json={"name": name}, headers=rt)
        return r.json()["structure_id"]

    heart, lung, stem = create("Heart_AI"), create("Lung_L_AI"), create("Brainstem_AI")
    body = {
        "structures": [
            {"structure_id": heart, "name": "Heart"},
            {"structure_id": lung, "name": "Lung_L"},
            {"structure_id": stem, "name": "Brainstem"},
        ],
        "why": "OARs from the model",
    }
    r = client.post(f"/api/v1/agent/runs/{run_id}/auto_contour", json=body, headers=rt)
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["missing"] == ["Brainstem"] and calls == [{"Heart": ["heart"], "Lung_L": avail["Lung_L"]}]
    by = {x["structure_id"]: x for x in out["items"]}
    assert by[heart]["step"] == 1 and by[heart]["volume_cc"] > 0 and "warnings" in by[heart]
    assert workbench.bench(run_id).prompts.get(heart, 0) == 0
    # 退回 → 空的；結構的 agent 標記照舊
    r = client.post(f"/api/v1/agent/runs/{run_id}/undo", json={"structure_id": heart, "why": "WHY"}, headers=rt)
    assert r.status_code == 200 and r.json()["volume_cc"] == 0
    steps = drv._get(f"/api/v1/agent/runs/{run_id}/steps")["items"]
    assert [s["payload"].get("model_roi") for s in steps if s["payload"].get("action") == "model"] == [
        "Heart",
        "Lung_L",
    ]
    # 格式不對 → 422
    r = client.post(f"/api/v1/agent/runs/{run_id}/auto_contour", json={"structures": []}, headers=rt)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "BAD_STRUCTURES"
    client.post(f"/api/v1/agent/runs/{run_id}/finish", json={}, headers=rt)


def test_revert_also_takes_back_planning(agent_driver: Session, client) -> None:
    """執行建的條件組刪掉（人改過的留著）、還在跑的最佳化取消、載入的劑量丟掉；人自己的不動。"""
    import asyncio

    from rtgaia_core.api.routes_dose_ops import _register_derived
    from rtgaia_core.jobs import Job, new_job

    drv = agent_driver
    app = drv._app.state.rtgaia
    ptv = drv.create_structure("PTV_AI")["structure_id"]
    started = _start_run(drv, case_id=drv.case_id)
    run_id, agent = started["run"]["run_id"], {"X-RTGaia-Agent": started["token"]}
    owner = started["run"]["owner"]
    base = f"/api/v1/studies/{drv.study_id}/planning/items"
    body = {"prescription": [{"structure_id": ptv, "dose_gy": 60}], "goals": [], "fractions": 30}
    r = client.post(base, json={"kind": "goalset", "name": "no body", **body}, headers=agent)
    assert r.status_code == 422 and "body" in r.json()["detail"]["message"]
    made = client.post(base, json={"kind": "goalset", "name": "agent rx", "body": body}, headers=agent).json()
    assert made["body"]["agent"]["run_id"] == run_id
    kept = client.post(base, json={"kind": "goalset", "name": "agent rx 2", "body": body}, headers=agent).json()
    edited = drv._patch(f"{base}/{kept['item_id']}", {"body": body})
    assert edited["body"]["agent"]["human_edited"] is True
    mine = drv._post(base, {"kind": "goalset", "name": "mine", "body": body})
    assert "agent" not in mine["body"]

    async def plant() -> tuple[str, str]:
        job = new_job(drv.case_id, "planning", {"summary": {"agent": {"run_id": run_id}}}, requested_by=owner)
        job.status, job.worker_id, job.lease_until = "running", "elsewhere", "2999-01-01T00:00:00+00:00"
        await (await app.job_queue_async()).enqueue(job)
        session = next(s for s in app.store.sessions_of(drv.case_id) if s.user == owner)
        ct = session.dataset.series[0]
        values = np.zeros(ct.grid.size[::-1], np.float32)
        node = {"label": "agent dose", "dose_type": "PHYSICAL", "result_dose_type": "PHYSICAL"}
        extra = {"op": "planning", "a": None, "b": None, "k": None, "agent": {"run_id": run_id}}
        series = await _register_derived(app, session, owner, values=values, node=node, text="agent dose",
                                         grid_series=ct, warnings=[], registration_sops=[], extra=extra)  # fmt: skip
        return job.job_id, series.series_id

    job_id, dose_id = asyncio.run(plant())
    drv._patch(f"/api/v1/agent/runs/{run_id}", {"status": "done"})
    out = drv._post(f"/api/v1/agent/runs/{run_id}/revert", {})
    assert "agent rx" in out["deleted"] and job_id in out["deleted"] and "agent dose" in out["deleted"]
    assert ("agent rx 2", "human_edited") in [(s["name"], s["reason"]) for s in out["skipped"]]
    assert {i["name"] for i in drv._get(base)["items"]} == {"agent rx 2", "mine"}

    async def job_of() -> Job | None:
        return await (await app.job_queue_async()).get(job_id)

    job = asyncio.run(job_of())
    assert job is not None and job.status == "failed" and job.error == "cancelled"
    session = next(s for s in app.store.sessions_of(drv.case_id) if s.user == owner)
    assert dose_id not in {s.series_id for s in session.case.derived_doses(owner)}
