import asyncio

import pytest
from fastapi.testclient import TestClient

from VoiceClonerAppServer.core import security
from VoiceClonerAppServer.core.redis_client import redis_client
from VoiceClonerAppServer.core.settings_manager import settings_manager
from VoiceClonerAppServer.main import app

KEY = "test_management_key"
client = TestClient(app)


def _reset_login_rate_limit():
    asyncio.run(redis_client.delete("management_login:testclient"))


def test_management_token_roundtrip_and_rotation():
    token = security.create_management_access_token(KEY)
    assert security.decode_management_access_token(token, KEY) is not None
    assert security.decode_management_access_token(token, "different_key") is None
    assert security.decode_management_access_token("garbage", KEY) is None


def test_management_api_fails_closed_when_key_unset(monkeypatch):
    monkeypatch.setattr(settings_manager, "_env_management_key", "")
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    settings_manager._settings.security.management_key = ""
    res = client.get("/v1/management/settings")
    assert res.status_code == 503


def test_header_key_still_authenticates():
    res = client.get("/v1/management/settings", headers={"X-Management-Key": KEY})
    assert res.status_code == 200


@pytest.fixture(autouse=True)
def _reset_rate_limit():
    _reset_login_rate_limit()
    yield
    _reset_login_rate_limit()


def test_login_rate_limit_returns_429():
    for _ in range(10):
        assert client.post("/v1/management/session", json={"key": "wrong"}).status_code == 401
    res = client.post("/v1/management/session", json={"key": "wrong"})
    assert res.status_code == 429
    assert res.headers["retry-after"] == "300"


def test_login_fails_closed_when_key_unset(monkeypatch):
    monkeypatch.setattr(settings_manager, "_env_management_key", "")
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    settings_manager._settings.security.management_key = ""
    res = client.post("/v1/management/session", json={"key": "anything"})
    assert res.status_code == 503


def test_login_with_non_ascii_key_returns_401_not_500():
    res = client.post("/v1/management/session", json={"key": "khóa-mật-khẩu"})
    assert res.status_code == 401


def _login() -> dict:
    res = client.post("/v1/management/session", json={"key": KEY})
    assert res.status_code == 200
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def test_settings_response_redacts_management_key():
    res = client.get("/v1/management/settings", headers={"X-Management-Key": KEY})
    data = res.json()
    assert data["security"]["management_key"] == ""
    assert data["management_key_configured"] is True
    assert data["management_key_source"] == "environment"
    assert data["client_api_keys"] is not None


def test_bearer_token_cannot_rotate_management_key(monkeypatch):
    bearer = _login()
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    monkeypatch.setattr(settings_manager, "_env_management_key", "")
    settings_manager._settings.security.management_key = KEY
    monkeypatch.setattr(settings_manager, "_save_to_disk", lambda: None)
    res = client.put(
        "/v1/management/settings",
        headers=bearer,
        json={"security": {"management_key": "new_key_from_token"}},
    )
    assert res.status_code == 403
    assert settings_manager.get_effective_management_key() == KEY


def test_bearer_token_can_change_other_settings_without_extra_header(monkeypatch):
    bearer = _login()
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    monkeypatch.setattr(settings_manager, "_save_to_disk", lambda: None)
    res = client.put("/v1/management/settings", headers=bearer, json={"audio_cache": {"ttl_days": 9}})
    assert res.status_code == 200
    assert res.json()["audio_cache"]["ttl_days"] == 9


def test_header_rotation_invalidates_tokens(monkeypatch):
    bearer = _login()
    # Simulate a config-managed key without touching the real config file.
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    monkeypatch.setattr(settings_manager, "_env_management_key", "")
    settings_manager._settings.security.management_key = KEY
    monkeypatch.setattr(settings_manager, "_save_to_disk", lambda: None)

    res = client.put(
        "/v1/management/settings",
        headers={"X-Management-Key": KEY},
        json={"security": {"management_key": "rotated_key_123"}},
    )
    assert res.status_code == 200
    assert res.json()["security"]["management_key"] == ""
    assert client.get("/v1/management/whoami", headers=bearer).status_code == 401
    assert client.get("/v1/management/settings", headers={"X-Management-Key": "rotated_key_123"}).status_code == 200


def test_env_managed_key_rotation_is_rejected():
    res = client.put(
        "/v1/management/settings",
        headers={"X-Management-Key": KEY},
        json={"security": {"management_key": "ignored_key_123"}},
    )
    assert res.status_code == 409


def test_env_key_equal_value_is_not_written_to_disk():
    import json

    def _on_disk_key():
        with open(settings_manager._path, "r", encoding="utf-8") as f:
            return json.load(f)["security"]["management_key"]

    before = _on_disk_key()
    res = client.put(
        "/v1/management/settings",
        headers={"X-Management-Key": KEY},
        json={"security": {"management_key": KEY}},
    )
    assert res.status_code == 200
    assert _on_disk_key() == before


def test_non_string_management_key_returns_422():
    res = client.put(
        "/v1/management/settings",
        headers={"X-Management-Key": KEY},
        json={"security": {"management_key": 123}},
    )
    assert res.status_code == 422


def test_null_management_key_returns_422():
    res = client.put(
        "/v1/management/settings",
        headers={"X-Management-Key": KEY},
        json={"security": {"management_key": None}},
    )
    assert res.status_code == 422


def test_whitespace_padded_key_is_used_verbatim(monkeypatch):
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    monkeypatch.setattr(settings_manager, "_env_management_key", "")
    settings_manager._settings.security.management_key = KEY
    monkeypatch.setattr(settings_manager, "_save_to_disk", lambda: None)

    padded = f" {KEY} "
    res = client.put(
        "/v1/management/settings",
        headers={"X-Management-Key": KEY},
        json={"security": {"management_key": padded}},
    )
    assert res.status_code == 200
    assert settings_manager._settings.security.management_key == padded
    assert settings_manager.get_effective_management_key() == padded
    # The old, unpadded key is no longer valid once the new value is stored.
    assert client.get("/v1/management/settings", headers={"X-Management-Key": KEY}).status_code == 401
    assert client.get("/v1/management/settings", headers={"X-Management-Key": padded}).status_code == 200


def test_empty_header_falls_through_to_valid_query_key():
    res = client.get(
        "/v1/management/settings",
        params={"management_key": KEY},
        headers={"X-Management-Key": ""},
    )
    assert res.status_code == 200


def test_configured_key_can_log_in_even_if_it_matches_an_old_default(monkeypatch):
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    monkeypatch.setattr(settings_manager, "_env_management_key", "")
    settings_manager._settings.security.management_key = "vc_admin_secret_key_123"

    res = client.post("/v1/management/session", json={"key": "vc_admin_secret_key_123"})
    assert res.status_code == 200


def test_rotation_persists_key_verbatim(monkeypatch):
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    monkeypatch.setattr(settings_manager, "_env_management_key", "")
    settings_manager._settings.security.management_key = KEY
    monkeypatch.setattr(settings_manager, "_save_to_disk", lambda: None)

    res = client.put(
        "/v1/management/settings",
        headers={"X-Management-Key": KEY},
        json={"security": {"management_key": "  rotated_key_123  "}},
    )
    assert res.status_code == 200
    assert settings_manager._settings.security.management_key == "  rotated_key_123  "


def test_blank_rotation_disables_management_access(monkeypatch):
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    monkeypatch.setattr(settings_manager, "_env_management_key", "")
    settings_manager._settings.security.management_key = KEY
    monkeypatch.setattr(settings_manager, "_save_to_disk", lambda: None)

    res = client.put(
        "/v1/management/settings",
        headers={"X-Management-Key": KEY},
        json={"security": {"management_key": ""}},
    )
    assert res.status_code == 200
    assert settings_manager.get_effective_management_key() == ""
    assert client.get("/v1/management/settings").status_code == 503


def test_resolve_client_ip_uses_rightmost_forwarded_hop(monkeypatch):
    from starlette.requests import Request

    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    settings_manager._settings.security.trust_forwarded_for = True

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [(b"x-forwarded-for", b"203.0.113.9, 198.51.100.7")],
        "client": ("10.0.0.1", 12345),
    }
    assert security.resolve_client_ip(Request(scope)) == "198.51.100.7"


def test_legacy_dashboard_routes_are_gone():
    assert client.get("/dashboard", follow_redirects=False).status_code == 404
    assert client.get("/dashboard/login", follow_redirects=False).status_code == 404
    assert client.post("/v1/dashboard/session", json={"key": KEY}).status_code in {401, 404}
    assert client.get("/static/dashboard/app.js").status_code == 404


def test_legacy_session_cookie_is_ignored():
    client.cookies.set("vc_dashboard_session", "anything")
    try:
        assert client.get("/v1/management/settings").status_code == 401
    finally:
        client.cookies.clear()


def test_root_describes_the_gateway():
    res = client.get("/", follow_redirects=False)
    assert res.status_code == 200
    assert res.json()["service"] == "VoiceClonerAppServer"
