"""`PluginApp` 的授權：設了 token 時結果檔（病人資料）與 `require_role` 守的自訂端點都要 bearer（宿主都會帶）。

以前 `/artifacts` 用 StaticFiles 掛、不驗；`require_role` 只看 `X-RTGaia-Role`（誰都能偽造）。
"""

from __future__ import annotations

from fastapi import Request
from fastapi.testclient import TestClient
from rtgaia_plugin_sdk import PluginApp, require_role

MANIFEST = {
    "id": "auth-check",
    "version": "0.0.1",
    "api_version": "1",
    "label": "auth",
    "licenses": ["MIT"],
    "soup": [],
    "required_role": "contourer",
    "capabilities": ["write-transient"],
    "inputs": {"image": {"required": True, "format": "nifti"}, "params_schema": {"type": "object"}},
    "outputs": {"kinds": ["structures"], "encodings": ["labelmap"]},
    "execution": {"timeout_s": 60, "progress": "poll", "concurrency": 1},
}


def _app(tmp_path, token):  # type: ignore[no-untyped-def]
    plugin = PluginApp(manifest=MANIFEST, run=lambda ctx: None, artifacts_dir=tmp_path / "art", token=token)

    @plugin.app.get("/custom")
    def custom(request: Request) -> dict[str, str]:
        return {"actor": require_role(request, "viewer")}

    (tmp_path / "art" / "job1").mkdir(parents=True)
    (tmp_path / "art" / "job1" / "seg.nii.gz").write_bytes(b"mask")
    (tmp_path / "secret.txt").write_text("outside")
    return TestClient(plugin.app)


def test_artifacts_and_role_guarded_endpoints_need_the_bearer(tmp_path) -> None:  # type: ignore[no-untyped-def]
    c = _app(tmp_path, "tok")
    bearer = {"Authorization": "Bearer tok"}
    assert c.get("/artifacts/job1/seg.nii.gz").status_code == 401
    r = c.get("/artifacts/job1/seg.nii.gz", headers=bearer)
    assert r.status_code == 200 and r.content == b"mask"
    assert c.get("/artifacts/job1/nope", headers=bearer).status_code == 404
    assert c.get("/artifacts/..%2F/secret.txt", headers=bearer).status_code == 404  # 跳不出結果目錄
    # 角色標頭沒有 bearer 不算數
    assert c.get("/custom", headers={"X-RTGaia-Role": "admin", "X-RTGaia-Actor": "eve"}).status_code == 401
    assert c.get("/custom", headers=bearer).status_code == 403  # 有 bearer 但沒經宿主（沒角色）
    r = c.get("/custom", headers={**bearer, "X-RTGaia-Role": "viewer", "X-RTGaia-Actor": "amy"})
    assert r.status_code == 200 and r.json() == {"actor": "amy"}


def test_without_a_token_nothing_is_checked(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    """本機開發（沒設 token）：照舊不驗 bearer；角色仍要有。"""
    monkeypatch.delenv("RTGAIA_PLUGIN_TOKEN", raising=False)
    c = _app(tmp_path, None)
    assert c.get("/artifacts/job1/seg.nii.gz").status_code == 200
    assert c.get("/custom", headers={"X-RTGaia-Role": "viewer"}).status_code == 200
    assert c.get("/custom").status_code == 403
