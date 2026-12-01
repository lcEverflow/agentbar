import json
import threading
import urllib.error
import urllib.request

import pytest

from agentbar.server import ApiServer

@pytest.fixture(autouse=True)
def _stub_cli_credential_status(monkeypatch):
    """HTTP tests never probe the developer machine's real CLI login state."""
    monkeypatch.setattr("agentbar.server.credential_status", lambda tool, **kwargs: {
        "available": False,
        "source": f"{tool}_cli",
        "status": "not_logged_in",
        "detail": "not logged in",
        "needs_authorization": False,
    })


@pytest.fixture
def api(monitor, settings):
    settings.port = 0  # 随机端口
    srv = ApiServer(monitor, settings)
    srv.start()
    yield srv, settings
    srv.stop()


def _call(srv, path, method="GET", token=None, body=None, host=None, headers=None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{srv.port}{path}",
        method=method,
        data=json.dumps(body).encode() if body else None,
    )
    if token:
        req.add_header("X-Agentbar-Token", token)
    if host:
        req.add_header("Host", host)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def _call_raw(srv, path, data, token):
    req = urllib.request.Request(
        f"http://127.0.0.1:{srv.port}{path}",
        method="POST",
        data=data,
        headers={
            "X-Agentbar-Token": token,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read().decode())


def test_ping_no_auth(api):
    srv, _ = api
    code, j = _call(srv, "/api/ping")
    assert code == 200 and j["app"] == "agentbar"


def test_server_stop_before_start_is_bounded_and_idempotent(monitor, settings):
    settings.port = 0
    srv = ApiServer(monitor, settings)
    stopped = threading.Event()
    thread = threading.Thread(target=lambda: (srv.stop(), stopped.set()), daemon=True)
    thread.start()

    assert stopped.wait(2)
    thread.join(timeout=1)
    srv.stop()
    srv.start()  # stopped instances cannot be resurrected on a closed socket
    assert srv._thread is None


def test_state_requires_token(api):
    srv, s = api
    code, _ = _call(srv, "/api/state")
    assert code == 401
    code, _ = _call(srv, "/api/state", token="wrong-token")
    assert code == 401
    code, j = _call(srv, "/api/state", token=s.token)
    assert code == 200 and j["ok"] and j["quota"] == {} and "tasks" not in j


def test_query_token_is_rejected(api):
    """Access tokens must never work from a URL query string."""
    srv, s = api
    code, j = _call(srv, f"/api/state?token={s.token}")
    assert code == 401
    assert j["error"] == "unauthorized"


def test_dns_rebinding_blocked(api):
    srv, s = api
    code, _ = _call(srv, "/api/state", token=s.token, host="evil.example.com")
    assert code == 403


def test_lan_ip_host_allowed(api):
    """lan_access 模式下 IP 字面量 Host 放行（手机以 http://10.x… 访问）。"""
    _srv, s = api
    s.port = 0
    s.lan_access = True
    srv = ApiServer(_srv.monitor, s)
    srv.start()
    try:
        code, j = _call(srv, "/api/state", token=s.token, host="172.20.118.198:8737")
        assert code == 200 and j["ok"]
        # IPv6 字面量
        code, _ = _call(srv, "/api/ping", host="[fe80::1]:8737")
        assert code == 200
    finally:
        srv.stop()


def test_lan_host_rejected_when_disabled(monitor, settings):
    settings.port = 0
    settings.lan_access = False
    srv = ApiServer(monitor, settings)
    srv.start()
    try:
        code, _ = _call(srv, "/api/ping", host="172.20.118.198:8737")
        assert code == 403
    finally:
        srv.stop()


def test_index_served(api):
    srv, _ = api
    with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/", timeout=5) as r:
        assert r.status == 200
        assert "AgentBar" in r.read().decode()


def test_html_and_api_responses_have_security_headers(api):
    srv, s = api
    with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/", timeout=5) as r:
        assert r.headers["Cache-Control"] == "no-store"
        assert r.headers["X-Frame-Options"] == "DENY"
        assert r.headers["X-Content-Type-Options"] == "nosniff"
        assert r.headers["Referrer-Policy"] == "no-referrer"
        assert "frame-ancestors 'none'" in r.headers["Content-Security-Policy"]

    req = urllib.request.Request(
        f"http://127.0.0.1:{srv.port}/api/state",
        headers={"X-Agentbar-Token": s.token},
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        assert r.headers["Cache-Control"] == "no-store"
        assert r.headers["X-Frame-Options"] == "DENY"
        assert r.headers["X-Content-Type-Options"] == "nosniff"


def test_mobile_page_served(api):
    srv, _ = api
    with urllib.request.urlopen(f"http://127.0.0.1:{srv.port}/m", timeout=5) as r:
        assert r.status == 200
        body = r.read().decode()
        assert "AgentBar" in body and "用量与额度" in body


def test_quota_refresh_endpoint_refreshes_all_without_source(api):
    srv, s = api
    refreshed = []
    srv.monitor.refresh_now = lambda tool=None: refreshed.append(tool)
    code, j = _call(srv, "/api/quota/refresh", "POST", s.token)
    assert code == 202 and j["ok"]
    assert refreshed == [None]


def test_quota_refresh_endpoint_targets_only_enabled_source(api):
    srv, s = api
    refreshed = []
    srv.monitor.provider_tools = lambda: ["codex"]
    srv.monitor.refresh_now = lambda tool=None: refreshed.append(tool)

    code, j = _call(srv, "/api/quota/refresh", "POST", s.token,
                    {"tool": "codex"})
    assert code == 202 and j["ok"]
    assert refreshed == ["codex"]

    srv.monitor.provider_tools = lambda: ["mytoken"]
    code, j = _call(srv, "/api/quota/refresh", "POST", s.token,
                    {"tool": "mytoken"})
    assert code == 202 and j["ok"]
    assert refreshed == ["codex", "mytoken"]

    code, j = _call(srv, "/api/quota/refresh", "POST", s.token,
                    {"tool": "claude"})
    assert code == 400
    assert "已启用" in j["error"]
    assert refreshed == ["codex", "mytoken"]


def test_provider_config_endpoint_masks_cookie(api):
    srv, s = api
    s.providers["mytoken"].update({
        "enabled": True,
        "cookie": "SESSION=secret; token=hidden",
        "unit": "credits",
    })
    code, j = _call(srv, "/api/provider-config", token=s.token)
    assert code == 200
    assert j["providers"]["mytoken"]["enabled"] is True
    assert j["providers"]["mytoken"]["cookie_set"] is True
    assert "SESSION" in j["providers"]["mytoken"]["cookie_preview"]
    assert "secret" not in json.dumps(j)


def test_provider_cookie_preview_never_echoes_raw_or_malformed_secret(api):
    srv, s = api
    secret = "SENTINEL_RAW_COOKIE_SECRET_0123456789"
    s.providers["mytoken"].update({"enabled": True, "cookie": secret})

    code, payload = _call(srv, "/api/provider-config", token=s.token)

    assert code == 200
    preview = payload["providers"]["mytoken"]["cookie_preview"]
    assert preview == "已配置"
    assert secret not in json.dumps(payload)


def test_provider_config_exposes_only_non_secret_cli_status(api, monkeypatch):
    srv, s = api
    monkeypatch.setattr("agentbar.server.credential_status", lambda *a, **k: {
        "available": True,
        "source": "codex_app_server",
        "status": "available",
    })
    s.quota_sources["codex"].update({
        "enabled": True,
        "model": "codex_bengalfox",
        "access_token": "oauth-super-secret",
        "account_id": "account-private-id",
    })
    code, j = _call(srv, "/api/provider-config", token=s.token)
    assert code == 200
    source = j["quota_sources"]["codex"]
    assert source == {
        "enabled": True,
        "model": "codex_bengalfox",
    }
    serialized = json.dumps(j)
    assert "oauth-super-secret" not in serialized
    assert "account-private-id" not in serialized
    assert "access_token" not in source and "api_key" not in source
    assert "account_id" not in source

    code, state = _call(srv, "/api/state", token=s.token)
    assert code == 200
    serialized_state = json.dumps(state)
    assert "oauth-super-secret" not in serialized_state
    assert "account-private-id" not in serialized_state


def test_cli_credential_redetect_is_local_noninteractive_and_source_scoped(
    api, monkeypatch,
):
    srv, settings = api
    settings.quota_sources["codex"]["enabled"] = True
    calls = []

    def detect(tool, **kwargs):
        calls.append((tool, kwargs))
        return {
            "available": True,
            "source": "codex_app_server",
            "status": "available",
            "detail": "must not be returned",
            "account_id": "must-not-leak",
        }

    monkeypatch.setattr("agentbar.server.credential_status", detect)
    reloads = []
    refreshes = []
    srv.monitor.reload_fetchers = lambda refresh=True: reloads.append(refresh)
    srv.monitor.refresh_now = refreshes.append

    code, payload = _call(
        srv,
        "/api/provider-config/detect-credential",
        "POST",
        settings.token,
        {"source": "codex"},
    )

    assert code == 200
    assert calls and all(call[1]["allow_interactive"] is False for call in calls)
    assert calls[0][1]["refresh"] is True
    assert calls[0][1]["settings"] is settings
    assert reloads == [False]
    assert refreshes == ["codex"]
    assert payload["credential_available"] is True
    assert payload["credential_source"] == "codex_app_server"
    assert payload["credential_status"] == "available"
    serialized = json.dumps(payload)
    assert "must-not-leak" not in serialized
    assert "must not be returned" not in serialized


def test_cli_credential_redetect_rejects_secret_fields_before_detection(
    api, monkeypatch,
):
    srv, settings = api
    monkeypatch.setattr(
        "agentbar.server.credential_status",
        lambda *a, **k: pytest.fail("secret payload reached detector"),
    )

    code, payload = _call(
        srv,
        "/api/provider-config/detect-credential",
        "POST",
        settings.token,
        {"source": "codex", "access_token": "must-not-save"},
    )

    assert code == 400
    assert "不接受任何凭据" in payload["error"]


def test_provider_config_save_reloads_fetchers(api):
    srv, s = api
    reloaded = []
    srv.monitor.reload_fetchers = lambda: reloaded.append(True)
    code, j = _call(srv, "/api/provider-config", "POST", s.token, {
        "providers": {
            "mytoken": {
                "enabled": True,
                "cookie": "c=1",
                "unit": "percent",
                "refresh_seconds": 90,
            }
        },
        "title_provider": "mytoken",
    })
    assert code == 200, j
    assert s.providers["mytoken"]["enabled"] is True
    assert s.providers["mytoken"]["cookie"] == "c=1"
    assert s.providers["mytoken"]["unit"] == "percent"
    assert s.title_provider == "mytoken"
    assert reloaded == [True]


@pytest.mark.parametrize(
    "body",
    [
        {"providers": []},
        {"providers": {"mytoken": []}},
        {"providers": {"mytoken": {"enabled": "false"}}},
        {"providers": {"mytoken": {"cookie": {"secret": "value"}}}},
        {"providers": {"mytoken": {"refresh_seconds": True}}},
        {"providers": {"mytoken": {"unit": ["credits"]}}},
        {"quota_sources": []},
        {"quota_sources": {"claude": []}},
        {"quota_sources": {"claude": {"enabled": 1}}},
        {"quota_sources": {"claude": {"model": ["sonnet"]}}},
        {"quota_sources": {"claude": {"access_token": {"token": "secret"}}}},
        {"quota_sources": {"codex": {"account_id": ["account"]}}},
        {"access_token": "top-level-secret"},
        {"usage_auto_refresh": "false"},
        {"title_provider": {"name": "codex"}},
        {"title_provider": "unknown"},
    ],
)
def test_provider_config_rejects_malformed_known_fields_without_mutation(
    api, body,
):
    srv, settings = api
    before = (
        settings.title_provider,
        settings.usage_auto_refresh,
        json.loads(json.dumps(settings.providers)),
        json.loads(json.dumps(settings.quota_sources)),
    )
    srv.monitor.reload_fetchers = lambda: pytest.fail("invalid config reloaded")

    code, payload = _call(
        srv, "/api/provider-config", "POST", settings.token, body,
    )

    assert code == 400
    assert payload["ok"] is False
    assert (
        settings.title_provider,
        settings.usage_auto_refresh,
        settings.providers,
        settings.quota_sources,
    ) == before


def test_provider_config_cli_source_and_limit_id_roundtrip(api, monkeypatch):
    srv, s = api
    monkeypatch.setattr("agentbar.server.credential_status", lambda *a, **k: {
        "available": True, "source": "codex_app_server", "status": "available",
    })
    reloaded = []
    srv.monitor.reload_fetchers = lambda: reloaded.append(True)
    code, j = _call(srv, "/api/provider-config", "POST", s.token, {
        "quota_sources": {
            "codex": {
                "enabled": True,
                "model": "codex_bengalfox",
            },
        },
        "usage_auto_refresh": False,
        "title_provider": "codex",
    })
    assert code == 200, j
    assert s.quota_sources["codex"] == {
        "enabled": True,
        "model": "codex_bengalfox",
    }
    assert s.usage_auto_refresh is False
    assert s.title_provider == "codex"
    assert j["quota_sources"]["codex"] == {
        "enabled": True,
        "model": "codex_bengalfox",
    }
    assert reloaded == [True]


def test_provider_config_rejects_legacy_secret_payload_without_mutation(api):
    srv, s = api
    before = json.loads(json.dumps(s.quota_sources))
    code, j = _call(srv, "/api/provider-config", "POST", s.token, {
        "quota_sources": {
            "claude": {
                "api_key": "legacy-client-token",
            },
        },
    })
    assert code == 400, j
    assert s.quota_sources == before
    serialized = json.dumps(j)
    assert "legacy-client-token" not in serialized
    assert "API 不接收任何密钥" in j["error"]


def test_provider_config_is_direct_local_only_even_through_loopback_proxy(api):
    srv, s = api
    tunnel_host = "audit-security.trycloudflare.com"
    before = json.loads(json.dumps(s.quota_sources))

    code, j = _call(
        srv,
        "/api/provider-config",
        "POST",
        s.token,
        {"quota_sources": {"claude": {
            "enabled": True,
            "access_token": "must-not-save",
        }}},
        host=tunnel_host,
    )
    assert code == 403
    assert j["error"] == "bad host"
    assert s.quota_sources == before

    code, _ = _call(
        srv,
        "/api/provider-config",
        "POST",
        s.token,
        {"providers": {"mytoken": {"cookie": "must-not-save"}}},
        headers={"Forwarded": "for=203.0.113.8"},
    )
    assert code == 403
    assert s.providers["mytoken"]["cookie"] == ""

    code, _ = _call(
        srv,
        "/api/provider-config",
        "POST",
        s.token,
        {"providers": {"mytoken": {"cookie": "must-not-save"}}},
        headers={"X-Forwarded-Port": "443"},
    )
    assert code == 403
    assert s.providers["mytoken"]["cookie"] == ""

    code, _ = _call(
        srv,
        "/api/provider-config",
        token=s.token,
        host=tunnel_host,
    )
    assert code == 403


def test_provider_config_save_failure_rolls_back_memory(api, monkeypatch):
    from agentbar.server import _apply_provider_settings

    _srv, s = api
    before = (
        s.title_provider,
        json.loads(json.dumps(s.providers)),
        json.loads(json.dumps(s.quota_sources)),
    )

    def fail_save(_settings):
        raise OSError("simulated disk failure")

    monkeypatch.setattr("agentbar.server.save_settings", fail_save)
    with pytest.raises(OSError):
        _apply_provider_settings(s, {
            "title_provider": "mytoken",
            "providers": {"mytoken": {"enabled": True}},
        })
    assert s.title_provider == before[0]
    assert s.providers == before[1]
    assert s.quota_sources == before[2]


def test_provider_config_persistence_failure_returns_503_without_secret_echo(
    api, monkeypatch,
):
    srv, settings = api
    before = json.loads(json.dumps(settings.quota_sources))
    monkeypatch.setattr(
        "agentbar.server.save_settings",
        lambda _settings: (_ for _ in ()).throw(OSError("secret disk detail")),
    )

    code, payload = _call(srv, "/api/provider-config", "POST", settings.token, {
        "title_provider": "mytoken",
    })

    assert code == 503
    assert "操作未生效" in payload["error"]
    assert "must-not-echo" not in json.dumps(payload)
    assert "secret disk detail" not in json.dumps(payload)
    assert settings.quota_sources == before


def test_provider_config_save_removes_existing_legacy_secrets(api, monkeypatch):
    srv, s = api
    monkeypatch.setattr("agentbar.server.credential_status", lambda *a, **k: {
        "available": True, "source": "codex_app_server", "status": "available",
    })
    s.quota_sources["codex"].update({
        "enabled": True,
        "model": "old-model",
        "access_token": "keep-this-secret",
        "account_id": "keep-this-account",
    })
    srv.monitor.reload_fetchers = lambda: None
    code, j = _call(srv, "/api/provider-config", "POST", s.token, {
        "quota_sources": {
            "codex": {"enabled": True, "model": "new-model"},
        },
    })
    assert code == 200, j
    assert s.quota_sources["codex"] == {
        "enabled": True,
        "model": "new-model",
    }


def test_provider_config_rejects_blank_legacy_secret_fields(api):
    srv, s = api
    s.quota_sources["claude"].update({
        "enabled": True,
        "model": "sonnet",
        "access_token": "remove-this-secret",
        "account_id": "remove-this-account",
    })
    srv.monitor.reload_fetchers = lambda: None
    code, j = _call(srv, "/api/provider-config", "POST", s.token, {
        "quota_sources": {
            "claude": {
                "enabled": False,
                "access_token": "",
                "account_id": "",
            },
        },
    })
    assert code == 400, j
    assert s.quota_sources["claude"]["enabled"] is True
    assert s.quota_sources["claude"]["access_token"] == "remove-this-secret"


def test_provider_config_saves_enabled_source_while_cli_is_logged_out(
    api, monkeypatch,
):
    srv, s = api
    monkeypatch.setattr("agentbar.server.credential_status", lambda *a, **k: {
        "available": False, "source": "claude_cli", "status": "not_logged_in",
    })
    reloaded = []
    srv.monitor.reload_fetchers = lambda: reloaded.append(True)
    code, j = _call(srv, "/api/provider-config", "POST", s.token, {
        "quota_sources": {
            "claude": {
                "enabled": True,
            },
        },
    })
    assert code == 200
    assert s.quota_sources["claude"]["enabled"] is True
    assert j["quota_sources"]["claude"] == {"enabled": True}
    assert reloaded == [True]


def test_provider_cookie_import_updates_config(api, monkeypatch):
    from agentbar.browser_cookies import ImportedCookie

    srv, s = api

    def fake_import(host):
        assert host == "tokenverse.corp.kuaishou.com"
        return ImportedCookie("tv=1; sso=2", "Chrome / Default", 2)

    monkeypatch.setattr("agentbar.server.import_cookie_header", fake_import)
    reloaded = []
    srv.monitor.reload_fetchers = lambda: reloaded.append(True)
    code, j = _call(srv, "/api/provider-config/import-cookie", "POST", s.token,
                    {"provider": "tokenverse"})
    assert code == 200, j
    assert "2 个 Cookie" in j["message"]
    assert s.providers["tokenverse"]["enabled"] is True
    assert s.providers["tokenverse"]["cookie"] == "tv=1; sso=2"
    assert reloaded == [True]


def test_server_stop_is_bounded_and_discards_late_cookie_import(
    api, monkeypatch,
):
    from agentbar.browser_cookies import ImportedCookie

    srv, settings = api
    entered = threading.Event()
    release = threading.Event()
    response = []
    before = json.loads(json.dumps(settings.providers))
    reloads = []

    def blocked_import(_host):
        entered.set()
        assert release.wait(3)
        return ImportedCookie("late=secret", "Chrome / Late", 1)

    monkeypatch.setattr("agentbar.server.import_cookie_header", blocked_import)
    monkeypatch.setattr("agentbar.server.HANDLER_DRAIN_SECONDS", 0.1)
    srv.monitor.reload_fetchers = lambda: reloads.append(True)
    requester = threading.Thread(
        target=lambda: response.append(_call(
            srv,
            "/api/provider-config/import-cookie",
            "POST",
            settings.token,
            {"provider": "tokenverse"},
        )),
        daemon=True,
    )
    requester.start()
    assert entered.wait(2)

    stopped = threading.Event()
    stopper = threading.Thread(target=lambda: (srv.stop(), stopped.set()), daemon=True)
    stopper.start()
    assert stopped.wait(2)

    release.set()
    requester.join(timeout=2)
    stopper.join(timeout=1)
    assert response and response[0][0] == 503
    assert settings.providers == before
    assert reloads == []




def test_task_submission_and_management_routes_are_gone(api):
    srv, settings = api
    for method, path in (
        ("POST", "/api/tasks"),
        ("GET", "/api/tasks/old-task/log"),
        ("POST", "/api/tasks/old-task/retry"),
        ("POST", "/api/pause-all"),
        ("POST", "/api/resume-all"),
    ):
        code, _ = _call(srv, path, method, settings.token, {"prompt": "never dispatched"})
        assert code == 404


def test_codex_account_configuration_lifecycle(api):
    import shlex
    import stat

    from agentbar.config import load_settings

    srv, settings = api
    path = "/api/codex-accounts"
    code, result = _call(srv, path, "POST", settings.token, {"action": "add", "name": "工作"})
    assert code == 200
    work, = result["codex_accounts"]
    code, result = _call(srv, path, "POST", settings.token, {"action": "add", "name": "个人"})
    assert code == 200
    _, personal = result["codex_accounts"]
    homes = []
    for account in (work, personal):
        arguments = shlex.split(account["login_command"])
        home = settings.state_dir.resolve() / "codex-accounts" / account["id"]
        assert f"CODEX_HOME={home}" in arguments
        assert arguments[-1] == "login"
        assert stat.S_IMODE(home.stat().st_mode) == 0o700
        homes.append(home)
    work_key = f"codex:{work['id']}"
    personal_key = f"codex:{personal['id']}"
    code, state = _call(srv, "/api/state", token=settings.token)
    assert list(state["quota"]) == [work_key, personal_key]
    assert state["quota"][work_key]["label"] == "Codex · 工作"
    assert state["quota"][personal_key]["label"] == "Codex · 个人"
    assert state["quota"][work_key]["refreshing"] is True
    assert "login_command" not in json.dumps(state)

    code, _ = _call(srv, "/api/provider-config", "POST", settings.token, {"title_provider": work_key})
    assert code == 200
    code, result = _call(srv, path, "POST", settings.token, {
        "action": "update", "id": work["id"], "name": "公司", "model": "codex_spark", "enabled": False,
    })
    assert code == 200
    assert result["codex_accounts"][0]["login_command"] == work["login_command"]
    assert srv.monitor.provider_tools() == [personal_key]
    persisted = load_settings(settings.state_dir)
    assert persisted.codex_accounts[work["id"]] == {
        "name": "公司", "model": "codex_spark", "enabled": False,
    }
    assert persisted.title_provider == work_key

    code, result = _call(srv, path, "POST", settings.token, {"action": "remove", "id": work["id"]})
    assert code == 200
    assert result["codex_accounts"] == [personal]
    assert result["title_provider"] == "codex"
    assert homes[0].is_dir()


def test_codex_account_rejects_remote_requests_and_caller_selected_home(api):
    srv, settings = api
    path = "/api/codex-accounts"
    payload = {"action": "add", "name": "工作"}
    assert _call(srv, path, "POST", None, payload)[0] == 401
    assert _call(srv, path, "POST", settings.token, payload, headers={"Forwarded": "for=192.0.2.1"})[0] == 403
    for rejected in (
        {**payload, "home": "/tmp/elsewhere"},
        {**payload, "access_token": "must-never-appear"},
        {"action": "remove", "id": "../another-directory"},
    ):
        code, result = _call(srv, path, "POST", settings.token, rejected)
        assert code == 400
        assert "must-never-appear" not in json.dumps(result)
    assert settings.codex_accounts == {}


def test_failed_codex_account_save_cleans_up_new_home(api, monkeypatch):
    srv, settings = api

    def fail_save(_settings):
        raise OSError("private path")

    monkeypatch.setattr("agentbar.server.save_settings", fail_save)
    code, result = _call(srv, "/api/codex-accounts", "POST", settings.token, {
        "action": "add", "name": "工作",
    })
    assert code == 503
    assert "private path" not in json.dumps(result)
    assert settings.codex_accounts == {}
    assert not list((settings.state_dir / "codex-accounts").iterdir())
    assert srv.monitor.provider_tools() == []
