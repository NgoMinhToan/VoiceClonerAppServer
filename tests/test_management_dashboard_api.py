"""Standalone dashboard support: bearer tokens, origin guard and new management endpoints."""

import asyncio
import csv
import io
import uuid

import pytest
from fastapi.testclient import TestClient

from VoiceClonerAppServer.core import security
from VoiceClonerAppServer.core.database import AsyncSessionLocal, init_db
from VoiceClonerAppServer.core.redis_client import redis_client
from VoiceClonerAppServer.core.settings_manager import settings_manager
from VoiceClonerAppServer.main import app
from VoiceClonerAppServer.models.db_models import ApiUsageLog

KEY = "test_management_key"
HEADERS = {"X-Management-Key": KEY}
client = TestClient(app)


@pytest.fixture(autouse=True)
def _reset_login_attempts():
    asyncio.run(redis_client.delete("management_login:testclient"))
    yield
    asyncio.run(redis_client.delete("management_login:testclient"))


def _token() -> str:
    res = client.post("/v1/management/session", json={"key": KEY})
    assert res.status_code == 200
    return res.json()["access_token"]


# ── session + bearer ──

def test_session_returns_bearer_token_without_cookie():
    res = client.post("/v1/management/session", json={"key": KEY})
    assert res.status_code == 200
    body = res.json()
    assert body["token_type"] == "bearer"
    assert body["expires_in"] == security.MANAGEMENT_ACCESS_TOKEN_TTL_SECONDS
    assert body["server_version"]
    assert "set-cookie" not in {k.lower() for k in res.headers}
    assert res.headers["cache-control"] == "no-store"


def test_session_wrong_key_reports_attempts_left():
    res = client.post("/v1/management/session", json={"key": "wrong"})
    assert res.status_code == 401
    assert res.json()["detail"]["attempts_left"] == 9


def test_session_rate_limited_after_too_many_failures():
    for _ in range(10):
        client.post("/v1/management/session", json={"key": "wrong"})
    res = client.post("/v1/management/session", json={"key": KEY})
    assert res.status_code == 429


def test_bearer_token_authenticates_management_routes():
    res = client.get("/v1/management/settings", headers={"Authorization": f"Bearer {_token()}"})
    assert res.status_code == 200


def test_bearer_mutation_needs_no_csrf_header():
    token = _token()
    res = client.post(
        "/v1/management/workers/test",
        headers={"Authorization": f"Bearer {token}"},
        json={"url": "http://127.0.0.1:9", "api_key": ""},
    )
    assert res.status_code == 200


def test_invalid_bearer_is_rejected():
    res = client.get("/v1/management/settings", headers={"Authorization": "Bearer nope"})
    assert res.status_code == 401
    assert res.headers["www-authenticate"] == "Bearer"


def test_user_jwt_is_not_a_management_token():
    user_token = security.create_access_token({"sub": str(uuid.uuid4())})
    res = client.get("/v1/management/settings", headers={"Authorization": f"Bearer {user_token}"})
    assert res.status_code == 401


def test_token_of_another_type_is_not_a_bearer_token():
    from jose import jwt as jose_jwt
    forged = jose_jwt.encode(
        {"type": "dashboard", "kv": "x", "exp": 9999999999},
        security._management_signing_key(KEY), algorithm=security.JWT_ALGORITHM,
    )
    res = client.get("/v1/management/settings", headers={"Authorization": f"Bearer {forged}"})
    assert res.status_code == 401


def test_rotating_management_key_revokes_tokens():
    token = security.create_management_access_token(KEY)
    assert security.decode_management_access_token(token, KEY) is not None
    assert security.decode_management_access_token(token, "rotated_key") is None


def test_whoami_reports_token_expiry():
    res = client.get("/v1/management/whoami", headers={"Authorization": f"Bearer {_token()}"})
    assert res.status_code == 200
    body = res.json()
    assert body["authenticated"] is True
    assert body["token_expires_at"]


def test_new_endpoints_require_credentials():
    for path in ["/v1/management/whoami", "/v1/management/system/info", "/v1/management/events",
                 "/v1/management/cache/stats", "/v1/management/keys/usage"]:
        assert client.get(path).status_code == 401, path


# ── origin guard ──

def test_origin_guard_blocks_unlisted_browser_origin(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ORIGINS", "https://dashboard.example.com")
    res = client.get("/v1/management/settings", headers={**HEADERS, "Origin": "https://evil.example.com"})
    assert res.status_code == 403
    ok = client.get("/v1/management/settings", headers={**HEADERS, "Origin": "https://dashboard.example.com/"})
    assert ok.status_code == 200


def test_origin_guard_allows_non_browser_and_same_origin(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ORIGINS", "https://dashboard.example.com")
    assert client.get("/v1/management/settings", headers=HEADERS).status_code == 200
    same = client.get("/v1/management/settings", headers={**HEADERS, "Origin": "http://testserver"})
    assert same.status_code == 200


def test_origin_guard_off_when_unset(monkeypatch):
    monkeypatch.delenv("DASHBOARD_ORIGINS", raising=False)
    res = client.get("/v1/management/settings", headers={**HEADERS, "Origin": "https://anywhere.example.com"})
    assert res.status_code == 200


def test_origin_guard_does_not_touch_client_endpoints(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ORIGINS", "https://dashboard.example.com")
    res = client.get("/health", headers={"Origin": "https://studio.example.com"})
    assert res.status_code == 200


# ── system info + cache stats ──

def test_system_info_shape(monkeypatch):
    monkeypatch.setenv("DASHBOARD_ORIGINS", "https://a.example.com, https://b.example.com/")
    res = client.get("/v1/management/system/info", headers=HEADERS)
    assert res.status_code == 200
    body = res.json()
    assert body["server_version"]
    assert body["uptime_seconds"] >= 0
    assert body["database"]["ok"] is True
    assert "ok" in body["redis"]
    assert body["management_key_source"] == "environment"
    assert body["dashboard_origins"] == ["https://a.example.com", "https://b.example.com"]


def test_cache_stats_counts_wav_files(tmp_path, monkeypatch):
    from VoiceClonerAppServer.services.cache_service import cache_service
    monkeypatch.setattr(cache_service, "cache_dir", tmp_path)
    (tmp_path / "a.wav").write_bytes(b"x" * 100)
    (tmp_path / "b.wav").write_bytes(b"x" * 50)
    (tmp_path / "ignore.tmp_1").write_bytes(b"x" * 999)
    res = client.get("/v1/management/cache/stats", headers=HEADERS)
    assert res.status_code == 200
    body = res.json()
    assert body["files"] == 2
    assert body["size_bytes"] == 150
    assert body["max_size_bytes"] > 0
    assert body["oldest_entry_at"]


# ── events ──

MARK = f"/test-events-{uuid.uuid4().hex[:8]}"


@pytest.fixture(scope="module")
def seeded_events():
    async def _seed():
        await init_db()
        async with AsyncSessionLocal() as session:
            rows = [
                ApiUsageLog(client_key_id="k1", client_key_name="Evt A", endpoint=MARK + "/speech",
                            model_worker_id="worker-x", char_count=100, latency_ms=700, status_code=200),
                ApiUsageLog(client_key_id="k1", client_key_name="Evt A", endpoint=MARK + "/speech",
                            model_worker_id="cache-hit", char_count=40, latency_ms=10, status_code=200),
                ApiUsageLog(client_key_id="k2", client_key_name="Evt B", endpoint=MARK + "/preview",
                            model_worker_id="worker-y", char_count=0, latency_ms=5, status_code=400),
                ApiUsageLog(client_key_id="k2", client_key_name="Evt B", endpoint=MARK + "/speech",
                            model_worker_id="worker-y", char_count=230, latency_ms=30000, status_code=503),
            ]
            session.add_all(rows)
            await session.commit()
    asyncio.run(_seed())


def _events(**params):
    res = client.get("/v1/management/events", headers=HEADERS, params={"q": MARK, **params})
    assert res.status_code == 200, res.text
    return res.json()


def test_events_filters_and_pagination(seeded_events):
    everything = _events()
    assert everything["total"] == 4
    ids = [e["id"] for e in everything["items"]]
    assert ids == sorted(ids, reverse=True)

    assert _events(status="cache_hit")["total"] == 1
    cache_row = _events(status="cache_hit")["items"][0]
    assert cache_row["cache_hit"] is True and cache_row["worker_id"] is None
    assert _events(status="success")["total"] == 1
    assert _events(status="client_error")["total"] == 1
    assert _events(status="server_error")["total"] == 1
    assert _events(worker="worker-y")["total"] == 2
    assert _events(key_name="Evt A")["total"] == 2
    assert _events(hours=1)["total"] == 4

    page = _events(limit=3, offset=3)
    assert page["total"] == 4 and len(page["items"]) == 1


def test_events_search_by_id(seeded_events):
    first = _events()["items"][0]
    res = client.get("/v1/management/events", headers=HEADERS, params={"q": str(first["id"])})
    assert any(e["id"] == first["id"] for e in res.json()["items"])


def test_events_rejects_unknown_status(seeded_events):
    res = client.get("/v1/management/events", headers=HEADERS, params={"status": "bogus"})
    assert res.status_code == 400


def test_events_export_csv_and_json(seeded_events):
    res = client.get("/v1/management/events/export", headers=HEADERS, params={"q": MARK, "format": "csv"})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/csv")
    assert "attachment" in res.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(res.text)))
    assert len(rows) == 4 and rows[0]["endpoint"].startswith(MARK)

    res = client.get("/v1/management/events/export", headers=HEADERS,
                     params={"q": MARK, "format": "json", "status": "server_error"})
    assert res.status_code == 200
    assert [e["status_code"] for e in res.json()] == [503]


def test_keys_usage_sums_today(seeded_events):
    res = client.get("/v1/management/keys/usage", headers=HEADERS)
    assert res.status_code == 200
    body = res.json()
    assert body["k1"]["chars_today"] >= 140
    assert body["k2"]["requests_today"] >= 2


# ── edit worker / key ──

def test_patch_worker_edits_in_place():
    worker_id = f"patch-worker-{uuid.uuid4().hex[:6]}"
    created = client.post("/v1/management/workers", headers=HEADERS, json={
        "id": worker_id, "url": "http://127.0.0.1:8011", "api_key": "s", "max_concurrent": 2, "is_active": True,
    })
    assert created.status_code == 201
    try:
        bad = client.patch(f"/v1/management/workers/{worker_id}", headers=HEADERS, json={"url": "ftp://x"})
        assert bad.status_code == 400
        res = client.patch(f"/v1/management/workers/{worker_id}", headers=HEADERS,
                           json={"url": "http://127.0.0.1:8012/", "max_concurrent": 6, "api_key": ""})
        assert res.status_code == 200
        worker = next(w for w in settings_manager.get_settings().model_workers if w.id == worker_id)
        assert worker.url == "http://127.0.0.1:8012"
        assert worker.max_concurrent == 6
        assert worker.api_key == ""
        assert worker.is_active is True
        assert client.patch("/v1/management/workers/missing-xyz", headers=HEADERS, json={}).status_code == 404
        listed = next(w for w in client.get("/v1/management/workers", headers=HEADERS).json() if w["id"] == worker_id)
        assert listed["active_jobs"] == 0
        assert "consecutive_failures" in listed and "last_error" in listed
    finally:
        client.delete(f"/v1/management/workers/{worker_id}", headers=HEADERS)


def test_patch_client_key_limit_and_name():
    created = client.post("/v1/management/keys", headers=HEADERS, json={"name": "Patch me", "daily_char_limit": 5000})
    key_id = created.json()["id"]
    try:
        res = client.patch(f"/v1/management/keys/{key_id}", headers=HEADERS,
                           json={"name": "Patched", "daily_char_limit": 9000})
        assert res.status_code == 200
        assert res.json()["name"] == "Patched" and res.json()["daily_char_limit"] == 9000
        assert client.patch(f"/v1/management/keys/{key_id}", headers=HEADERS,
                            json={"daily_char_limit": 10}).status_code == 422
        assert client.patch("/v1/management/keys/missing", headers=HEADERS, json={}).status_code == 404
    finally:
        client.delete(f"/v1/management/keys/{key_id}", headers=HEADERS)
