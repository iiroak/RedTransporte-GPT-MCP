from __future__ import annotations

from starlette.applications import Starlette
from starlette.testclient import TestClient

from red_transporte_mcp.admin import RedAdminController
from red_transporte_mcp.secret_store import SecretStore


def test_admin_contract_requires_internal_token_and_masks_secrets(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("RED_TRANSPORTE_ADMIN_TOKEN", "internal-admin-token")
    store = SecretStore(tmp_path)
    store.set_secret("api_token", "upstream-secret")
    store.set_secret("mcp_token", "mcp-secret")
    controller = RedAdminController(store)
    app = Starlette(routes=controller.routes())

    with TestClient(app) as client:
        assert client.get("/internal-admin/v1/manifest").status_code == 403
        manifest = client.get(
            "/internal-admin/v1/manifest",
            headers={"X-MCP-Admin-Token": "internal-admin-token"},
        )
        assert manifest.status_code == 200
        config = client.get(
            "/internal-admin/v1/config",
            headers={"X-MCP-Admin-Token": "internal-admin-token"},
        )
        assert config.status_code == 200
        body = config.text
        assert "upstream-secret" not in body
        assert "mcp-secret" not in body
        assert '"configured":true' in body


def test_secret_store_empty_value_removes_override(tmp_path) -> None:
    store = SecretStore(tmp_path)
    assert store.get_secret("token") is None
    store.set_secret("token", "value")
    assert store.get_secret("token") == "value"
    store.set_secret("token", "")
    assert store.get_secret("token") is None
    assert store.secret_status("token")["configured"] is False


def _client(monkeypatch, tmp_path):
    monkeypatch.setenv("RED_TRANSPORTE_ADMIN_TOKEN", "internal-admin-token")
    monkeypatch.setenv("RED_TRANSPORTE_API_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("RED_TRANSPORTE_API_TOKEN", "x")
    controller = RedAdminController(SecretStore(tmp_path))
    return controller, TestClient(Starlette(routes=controller.routes()))


H = {"X-MCP-Admin-Token": "internal-admin-token"}


def test_status_reports_degraded_when_upstream_is_down(monkeypatch, tmp_path) -> None:
    _, client = _client(monkeypatch, tmp_path)
    response = client.get("/internal-admin/v1/status", headers=H)
    assert response.status_code == 200
    assert response.json()["state"] == "degraded"


def test_restart_is_scheduled_and_logs_are_served(monkeypatch, tmp_path) -> None:
    from red_transporte_mcp import admin_kit

    calls = []
    monkeypatch.setattr(admin_kit, "schedule_restart", lambda **kw: calls.append(kw) or {"state": "restarting", "restart_scheduled": True})
    _, client = _client(monkeypatch, tmp_path)
    response = client.post("/internal-admin/v1/actions/restart", headers=H, content="{}")
    assert response.json()["restart_scheduled"] is True and calls
    logs = client.get("/internal-admin/v1/logs?limit=5", headers=H).json()
    assert isinstance(logs["lines"], list)


def test_delete_removes_override_and_bad_json_is_400(monkeypatch, tmp_path) -> None:
    controller, client = _client(monkeypatch, tmp_path)
    controller.store.set_secret("api_token", "stored")
    assert client.delete("/internal-admin/v1/config/upstream/api_token", headers=H).status_code == 200
    assert controller.store.get_secret("api_token") is None
    bad = client.patch("/internal-admin/v1/config/upstream", headers=H, content="{nope")
    assert bad.status_code == 400 and "error" in bad.json()
