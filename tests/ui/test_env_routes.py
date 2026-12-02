"""env_routes FastAPI 路由测试。"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from illusion.ui.web.env_routes import register_env_routes


@pytest.fixture
def app(tmp_path, monkeypatch):
    """创建带 env 路由的 FastAPI 测试 app。"""
    monkeypatch.setenv("ILLUSION_CONFIG_DIR", str(tmp_path / "config"))
    app = FastAPI()
    register_env_routes(app, host_config=None)
    return app


@pytest.fixture
def client(app):
    # 浏览器信任栅栏要求 Host 为回环地址（TestClient 默认 host 是 testserver）
    return TestClient(app, base_url="http://127.0.0.1")


def test_get_envs_returns_empty_when_no_config(client):
    """无 env 配置时 GET /api/envs 返回空列表。"""
    resp = client.get("/api/envs")
    assert resp.status_code == 200
    data = resp.json()
    assert data["envs"] == []
    assert data["active_env_key"] is None


def test_create_env_returns_env_key(client):
    """POST /api/envs 创建新 env 返回 env_key。"""
    resp = client.post("/api/envs", json={
        "api_format": "anthropic",
        "base_url": "https://api.anthropic.com",
        "api_key": "sk-test",
        "model_1": {"name": "claude-sonnet-4-6", "capabilities": []},
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["env_key"].startswith("env_")
    assert data["success"] is True


def test_get_envs_after_create(client):
    """创建 env 后 GET /api/envs 返回该 env。"""
    client.post("/api/envs", json={
        "api_format": "anthropic",
        "base_url": "https://api.anthropic.com",
        "api_key": "sk-test",
        "model_1": {"name": "claude-sonnet-4-6", "capabilities": []},
    })
    resp = client.get("/api/envs")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["envs"]) == 1
    assert data["envs"][0]["api_format"] == "anthropic"
    assert data["envs"][0]["has_credential"] is True


def test_delete_env(client):
    """DELETE /api/envs/{env_key} 删除 env。"""
    create_resp = client.post("/api/envs", json={
        "api_format": "openai",
        "base_url": "https://api.openai.com",
        "api_key": "sk-test2",
        "model_1": {"name": "gpt-4", "capabilities": []},
    })
    env_key = create_resp.json()["env_key"]
    # 创建第二个 env 并激活，以便删除第一个
    create_resp2 = client.post("/api/envs", json={
        "api_format": "anthropic",
        "base_url": "",
        "api_key": "sk-test3",
        "model_1": {"name": "claude-sonnet-4-6", "capabilities": []},
    })
    env_key2 = create_resp2.json()["env_key"]
    client.post(f"/api/envs/{env_key2}/activate")

    resp = client.delete(f"/api/envs/{env_key}")
    assert resp.status_code == 200
    assert resp.json()["success"] is True


def test_delete_active_env_rejected(client):
    """DELETE 激活的 env 应被拒绝。"""
    create_resp = client.post("/api/envs", json={
        "api_format": "anthropic",
        "api_key": "sk-test",
        "model_1": {"name": "claude-sonnet-4-6", "capabilities": []},
    })
    env_key = create_resp.json()["env_key"]
    # 第一个 env 自动激活
    resp = client.delete(f"/api/envs/{env_key}")
    assert resp.status_code == 400


def test_activate_env(client):
    """POST /api/envs/{env_key}/activate 切换 active env。"""
    create_resp1 = client.post("/api/envs", json={
        "api_format": "anthropic",
        "api_key": "sk-test1",
        "model_1": {"name": "claude-sonnet-4-6", "capabilities": []},
    })
    create_resp1.json()["env_key"]
    create_resp2 = client.post("/api/envs", json={
        "api_format": "openai",
        "api_key": "sk-test2",
        "model_1": {"name": "gpt-4", "capabilities": []},
    })
    env_key2 = create_resp2.json()["env_key"]

    resp = client.post(f"/api/envs/{env_key2}/activate")
    assert resp.status_code == 200
    assert resp.json()["success"] is True

    # 验证 active env 已切换
    get_resp = client.get("/api/envs")
    assert get_resp.json()["active_env_key"] == env_key2


def test_update_env(client):
    """PATCH /api/envs/{env_key} 修改 env 字段。"""
    create_resp = client.post("/api/envs", json={
        "api_format": "anthropic",
        "api_key": "sk-old",
        "model_1": {"name": "claude-sonnet-4-6", "capabilities": []},
    })
    env_key = create_resp.json()["env_key"]

    resp = client.patch(f"/api/envs/{env_key}", json={
        "api_key": "sk-new",
    })
    assert resp.status_code == 200
    assert resp.json()["success"] is True


def test_update_ui_language(client):
    """PATCH /api/settings/ui_language 修改界面语言。"""
    resp = client.patch("/api/settings/ui_language", json={
        "ui_language": "en-US",
    })
    assert resp.status_code == 200
    assert resp.json()["success"] is True


def test_oauth_start_copilot(client, monkeypatch):
    """POST /api/oauth/copilot/start 启动 device flow（支持企业域名）。"""
    captured = {}

    def _fake_start(self, enterprise_url=None):
        captured["enterprise_url"] = enterprise_url
        return {
            "device_code": "test-device-code",
            "user_code": "TEST-CODE",
            "verification_uri": "https://github.com/login/device",
            "expires_in": 900,
            "interval": 5,
            "domain": "github.com",
        }
    monkeypatch.setattr("illusion.auth.copilot.CopilotAuth.start_device_flow", _fake_start)

    resp = client.post("/api/oauth/copilot/start", json={})
    assert resp.status_code == 200
    data = resp.json()
    assert "device_code" in data
    assert "verification_uri" in data
    assert data["domain"] == "github.com"
    assert captured["enterprise_url"] is None


def test_oauth_start_copilot_enterprise(client, monkeypatch):
    """POST /api/oauth/copilot/start 透传企业域名。"""
    captured = {}

    def _fake_start(self, enterprise_url=None):
        captured["enterprise_url"] = enterprise_url
        return {
            "device_code": "d", "user_code": "u",
            "verification_uri": "https://company.ghe.com/login/device",
            "domain": "company.ghe.com",
        }
    monkeypatch.setattr("illusion.auth.copilot.CopilotAuth.start_device_flow", _fake_start)

    resp = client.post("/api/oauth/copilot/start", json={"enterprise_url": "company.ghe.com"})
    assert resp.status_code == 200
    assert resp.json()["domain"] == "company.ghe.com"
    assert captured["enterprise_url"] == "company.ghe.com"


def test_oauth_status_copilot_success(client, monkeypatch):
    """POST /api/oauth/copilot/status 单次非阻塞查询成功。"""
    def _fake_poll_once(self, device_code, domain="github.com"):
        assert device_code == "test-code"
        assert domain == "github.com"
        return {"status": "success"}
    monkeypatch.setattr("illusion.auth.copilot.CopilotAuth.poll_once", _fake_poll_once)

    resp = client.post("/api/oauth/copilot/status", json={"device_code": "test-code"})
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "success"


def test_oauth_status_copilot_enterprise_domain(client, monkeypatch):
    """POST /api/oauth/copilot/status 透传部署域名。"""
    def _fake_poll_once(self, device_code, domain="github.com"):
        return {"status": "success", "domain_seen": domain}
    monkeypatch.setattr("illusion.auth.copilot.CopilotAuth.poll_once", _fake_poll_once)

    resp = client.post("/api/oauth/copilot/status", json={
        "device_code": "test-code", "domain": "company.ghe.com",
    })
    assert resp.status_code == 200
    assert resp.json()["domain_seen"] == "company.ghe.com"


def test_oauth_status_codex_browser_state(client, monkeypatch):
    """POST /api/oauth/codex/status 浏览器流程按 state 查询。"""
    def _fake_check(self, state):
        assert state == "flow-state"
        return {"status": "pending"}
    monkeypatch.setattr("illusion.auth.codex_oauth.CodexOAuth.check_browser_flow", _fake_check)

    resp = client.post("/api/oauth/codex/status", json={"state": "flow-state"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"


def test_oauth_status_codex_device(client, monkeypatch):
    """POST /api/oauth/codex/status 设备码流程单查。"""
    def _fake_poll_once(self, device_code, user_code=""):
        assert device_code == "dev-1"
        assert user_code == "ABCD"
        return {"status": "success"}
    monkeypatch.setattr("illusion.auth.codex_oauth.CodexOAuth.poll_once", _fake_poll_once)

    resp = client.post("/api/oauth/codex/status", json={
        "device_code": "dev-1", "user_code": "ABCD",
    })
    assert resp.status_code == 200
    assert resp.json()["status"] == "success"


def test_oauth_status_missing_params_returns_422(client):
    """POST /api/oauth/codex/status 缺少 state 与 device_code 返回 422。"""
    resp = client.post("/api/oauth/codex/status", json={})
    assert resp.status_code == 422


def test_oauth_poll_missing_device_code_returns_422(client):
    """POST /api/oauth/copilot/poll 缺少 device_code 返回 422。"""
    resp = client.post("/api/oauth/copilot/poll", json={})
    assert resp.status_code == 422


def test_oauth_start_unknown_provider_returns_400(client):
    """POST /api/oauth/unknown/start 返回 400。"""
    resp = client.post("/api/oauth/unknown/start")
    assert resp.status_code == 400


def test_update_env_add_models(client):
    """PATCH /api/envs/{env_key} 添加模型。"""
    create_resp = client.post("/api/envs", json={
        "api_format": "anthropic",
        "api_key": "sk-test",
        "model_1": {"name": "claude-sonnet-4-6", "capabilities": []},
    })
    env_key = create_resp.json()["env_key"]

    resp = client.patch(f"/api/envs/{env_key}", json={
        "add_models": [{"key": "model_2", "value": {"name": "claude-haiku-3-5", "capabilities": ["image"]}}],
    })
    assert resp.status_code == 200
    assert resp.json()["success"] is True

    # 验证模型已添加（含能力声明）
    get_resp = client.get("/api/envs")
    env = next(e for e in get_resp.json()["envs"] if e["env_key"] == env_key)
    assert "model_2" in env["models"]
    assert env["models"]["model_2"]["name"] == "claude-haiku-3-5"
    assert env["models"]["model_2"]["capabilities"] == ["image"]


def test_update_env_remove_models(client):
    """PATCH /api/envs/{env_key} 删除模型。"""
    create_resp = client.post("/api/envs", json={
        "api_format": "anthropic",
        "api_key": "sk-test",
        "model_1": {"name": "claude-sonnet-4-6", "capabilities": []},
        "model_2": {"name": "claude-haiku-3-5", "capabilities": []},
    })
    env_key = create_resp.json()["env_key"]

    resp = client.patch(f"/api/envs/{env_key}", json={
        "remove_models": ["model_2"],
    })
    assert resp.status_code == 200

    # 验证模型已删除
    get_resp = client.get("/api/envs")
    env = next(e for e in get_resp.json()["envs"] if e["env_key"] == env_key)
    assert "model_2" not in env["models"]


def test_activate_unknown_env_returns_404(client):
    """POST /api/envs/env_99/activate 不存在的 env 返回 404。"""
    resp = client.post("/api/envs/env_99/activate")
    assert resp.status_code == 404


def test_update_ui_language_invalid_returns_422(client):
    """PATCH /api/settings/ui_language 非法值返回 422。"""
    resp = client.patch("/api/settings/ui_language", json={"ui_language": "fr-FR"})
    assert resp.status_code == 422


def test_get_settings_returns_default_theme(client):
    """GET /api/settings 响应含 theme 字段，默认为 light。"""
    resp = client.get("/api/settings")
    assert resp.status_code == 200
    data = resp.json()
    assert data["theme"] == "light"


def test_update_theme(client):
    """PATCH /api/settings/theme 合法值修改主题并持久化。"""
    # 修改为 dark
    resp = client.patch("/api/settings/theme", json={"theme": "dark"})
    assert resp.status_code == 200
    assert resp.json()["success"] is True
    # 回读验证
    get_resp = client.get("/api/settings")
    assert get_resp.json()["theme"] == "dark"
    # 修改为 system
    resp = client.patch("/api/settings/theme", json={"theme": "system"})
    assert resp.status_code == 200
    get_resp = client.get("/api/settings")
    assert get_resp.json()["theme"] == "system"


def test_update_theme_invalid_returns_422(client):
    """PATCH /api/settings/theme 非法值返回 422。"""
    resp = client.patch("/api/settings/theme", json={"theme": "blue"})
    assert resp.status_code == 422


def test_patch_goal_persists_and_hot_applies(client, monkeypatch):
    """PATCH /api/settings/goal 持久化并把热应用广播到所有活跃 Web 主机。"""
    from unittest.mock import MagicMock

    import illusion.ui.web.ws_host as ws_host_mod

    host = MagicMock()
    monkeypatch.setattr(ws_host_mod, "iter_active_hosts", lambda: [host])

    resp = client.patch("/api/settings/goal", json={"enabled": False})
    assert resp.status_code == 200
    assert resp.json() == {"success": True, "goal": {"enabled": False}}
    assert host.apply_goal_settings_sync.call_count == 1

    # 持久化：GET /api/settings 回读开关状态
    resp = client.get("/api/settings")
    assert resp.status_code == 200
    assert resp.json()["goal"]["enabled"] is False


def test_patch_goal_without_active_hosts_succeeds(client):
    """无活跃主机时路由不应失败（iter_active_hosts 返回空）。"""
    resp = client.patch("/api/settings/goal", json={"enabled": True})
    assert resp.status_code == 200
    assert resp.json()["goal"]["enabled"] is True


# ---------------------------------------------------------------------------
# 配置根目录（GET /api/settings 的 config_root 字段 + POST /api/settings/config-root 迁移）
# ---------------------------------------------------------------------------


def test_get_settings_reports_config_root(client, tmp_path):
    """GET /api/settings 携带 config_root 信息（env 覆盖时 env_override=True）"""
    resp = client.get("/api/settings")
    assert resp.status_code == 200
    root_info = resp.json()["config_root"]
    assert root_info["path"] == str(tmp_path / "config")
    assert root_info["env_override"] is True
    assert root_info["default_path"].replace("\\", "/").endswith(".illusion")


def test_config_root_switch_rejects_env_override(client, tmp_path):
    """env 覆盖时切换配置根返回 400（界面不得覆盖显式环境变量；app fixture 已设置 env）"""
    resp = client.post("/api/settings/config-root", json={"path": str(tmp_path / "target")})
    assert resp.status_code == 400
    assert "ILLUSION_CONFIG_DIR" in resp.json()["detail"]


def test_config_root_switch_rejects_relative_path(client, tmp_path, monkeypatch):
    """相对路径目标返回 400"""
    monkeypatch.delenv("ILLUSION_CONFIG_DIR", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir()
    resp = client.post("/api/settings/config-root", json={"path": "relative/dir"})
    assert resp.status_code == 400
    assert "绝对路径" in resp.json()["detail"]


def test_config_root_switch_migrates_and_reports(client, tmp_path, monkeypatch):
    """成功迁移返回 moved 明细与重启提示；指针生效（GET 回读新根）"""
    import json as _json

    monkeypatch.delenv("ILLUSION_CONFIG_DIR", raising=False)
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    current = home / ".illusion"
    current.mkdir(parents=True)
    (current / "settings.json").write_text(_json.dumps({"theme": "dark"}), encoding="utf-8")

    resp = client.post("/api/settings/config-root", json={"path": str(tmp_path / "new-root")})
    assert resp.status_code == 200
    data = resp.json()
    assert data["success"] is True
    assert data["restart_required"] is True
    assert data["root"] == str(tmp_path / "new-root")
    assert set(data["moved"]) == {"settings.json"}
    assert (tmp_path / "new-root" / "settings.json").is_file()

    # 指针切换后 GET /api/settings 回读新根（env 未设置）
    resp = client.get("/api/settings")
    assert resp.json()["config_root"]["path"] == str(tmp_path / "new-root")
    assert resp.json()["config_root"]["is_default"] is False
