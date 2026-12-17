"""GET/PUT /api/freefall (freefall-tab R3, R4, R8)."""
import httpx
import pytest

from mcp_hub import secrets
from mcp_hub.config import Config, HubConfig
from mcp_hub.hub_app import build_app
from mcp_hub.manager import HubManager


async def _client(manager: HubManager) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=build_app(manager)), base_url="http://127.0.0.1:37450")


@pytest.fixture
def manager(monkeypatch):
    saved = []
    monkeypatch.setattr("mcp_hub.management_api.save_config", lambda config: saved.append(config.freefall))
    m = HubManager(Config(hub=HubConfig(), servers={}))
    m.saved = saved
    return m


@pytest.mark.asyncio
async def test_get_returns_defaults_without_any_key(manager):
    async with await _client(manager) as client:
        body = (await client.get("/api/freefall")).json()
    assert body["settings"]["planner"] == "cc/claude-sonnet-5-5"
    assert "key" not in "".join(body["settings"]).lower()


@pytest.mark.asyncio
async def test_put_saves_validated_settings(manager):
    async with await _client(manager) as client:
        resp = await client.put("/api/freefall", json={"planner": "cc/claude-opus-5-5", "mode": "background", "app": "Notepad"})
        assert resp.status_code == 200
        assert (await client.get("/api/freefall")).json()["settings"]["planner"] == "cc/claude-opus-5-5"
    assert manager.saved and manager.saved[-1].mode == "background"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [{"mode": "drive"}, {"baseUrl": "http://gw.example/v1"}, {"nope": 1}])
async def test_put_rejects_invalid_settings_and_keeps_old(manager, bad):
    async with await _client(manager) as client:
        resp = await client.put("/api/freefall", json=bad)
        assert resp.status_code == 400
        assert (await client.get("/api/freefall")).json()["settings"]["mode"] == "dry-run"
    assert not manager.saved


@pytest.mark.asyncio
async def test_register_mcp_needs_a_saved_key(manager, monkeypatch):
    monkeypatch.setattr(secrets, "available", lambda: True)
    monkeypatch.setattr(secrets, "get_secret", lambda server, key: None)
    async with await _client(manager) as client:
        resp = await client.put("/api/freefall", json={"mcpRegistered": True})
    assert resp.status_code == 400 and "key" in resp.json()["error"]
    assert "freefall" not in manager.config.servers and not manager.saved


@pytest.mark.asyncio
async def test_register_then_unregister_mcp_server(manager, monkeypatch):
    monkeypatch.setattr(secrets, "available", lambda: True)
    monkeypatch.setattr(secrets, "get_secret", lambda server, key: "sk-test")
    started = []

    async def fake_start(self):
        started.append(self)
    monkeypatch.setattr("mcp_hub.manager.ManagedServer.start", fake_start)
    async with await _client(manager) as client:
        assert (await client.put("/api/freefall", json={"mcpRegistered": True})).status_code == 200
        cfg = manager.config.servers["freefall"]
        assert cfg.args == ["-I", "-m", "freefall", "mcp"]
        assert cfg.env["OPENAI_COMPATIBLE_API_KEY"] == "${secret:freefall/OPENAI_COMPATIBLE_API_KEY}"  # a reference, not the key
        assert "sk-test" not in repr(cfg)
        assert started

        assert (await client.put("/api/freefall", json={"mcpRegistered": False})).status_code == 200
        assert "freefall" not in manager.config.servers


@pytest.mark.asyncio
async def test_registering_adds_the_run_wrapper_too_and_unregistering_removes_both(manager, monkeypatch):
    monkeypatch.setattr(secrets, "available", lambda: True)
    monkeypatch.setattr(secrets, "get_secret", lambda server, key: "sk-test")

    async def fake_start(self):
        pass
    monkeypatch.setattr("mcp_hub.manager.ManagedServer.start", fake_start)
    async with await _client(manager) as client:
        assert (await client.put("/api/freefall", json={"mcpRegistered": True})).status_code == 200
        run = manager.config.servers["freefall-run"]
        assert run.args[-1] == "freefall-mcp" and not run.env, "no secret in the wrapper's env"
        assert "freefall" in manager.config.servers
        assert (await client.put("/api/freefall", json={"mcpRegistered": False})).status_code == 200
        assert "freefall" not in manager.config.servers and "freefall-run" not in manager.config.servers
