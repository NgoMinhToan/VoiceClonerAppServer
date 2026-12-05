"""Regression tests for the cache-integrity and auth hardening fixes."""

import asyncio
import base64
import io
import os
import time
import uuid

import numpy as np
import pytest
from fastapi.testclient import TestClient
from starlette.requests import Request

from VoiceClonerAppServer.core import security
from VoiceClonerAppServer.core.database import init_db
from VoiceClonerAppServer.core.redis_client import clear_login_failures
from VoiceClonerAppServer.core.settings_manager import settings_manager
from VoiceClonerAppServer.main import app
from VoiceClonerAppServer.services import model_dispatcher
from VoiceClonerAppServer.services.cache_service import CacheService, cache_service

# Use whichever active client key the test settings define instead of repeating it here.
API_HEADERS = {"X-API-Key": next(k.key for k in settings_manager.get_settings().client_api_keys if k.is_active)}
WAV = b"RIFF" + b"\x00" * 40 + b"neutralRecording48k" * 4


@pytest.fixture(autouse=True)
def setup_db():
    asyncio.run(init_db())


@pytest.fixture
def api():
    return TestClient(app, headers=API_HEADERS)


def _register(api, password="password123"):
    email = f"hardening_{uuid.uuid4().hex[:8]}@example.com"
    res = api.post("/v1/auth/register", json={
        "email": email, "password": password, "full_name": "Hardening"
    })
    assert res.status_code == 200
    body = res.json()
    return email, body, {"Authorization": f"Bearer {body['access_token']}"}


def _npz_b64() -> str:
    buf = io.BytesIO()
    np.savez(buf, speaker_emb=np.ones(192, dtype=np.float32))
    return base64.b64encode(buf.getvalue()).decode()


# --- speech cache integrity -------------------------------------------------

def test_client_supplied_embedding_is_rejected_and_never_cached(api, monkeypatch):
    calls = []

    async def mock_synth(**kwargs):
        calls.append(kwargs)
        return WAV, 0.01, "mock"

    monkeypatch.setattr(model_dispatcher.model_dispatcher, "synthesize", mock_synth)
    _, _, headers = _register(api)
    text = f"Không được đầu độc cache {time.time()}"

    res = api.post("/v1/audio/speech", headers=headers, json={
        "text": text, "voice": "minh_duc", "ref_npz_base64": _npz_b64(),
    })

    assert res.status_code == 400
    assert calls == []
    assert cache_service.get_cached_file(cache_service.get_cache_key("minh_duc", text)) is None


def test_worker_always_receives_neutral_speed_and_pitch(api, monkeypatch):
    captured = {}

    async def mock_synth(**kwargs):
        captured.update(kwargs)
        return WAV, 0.01, "mock"

    monkeypatch.setattr(model_dispatcher.model_dispatcher, "synthesize", mock_synth)
    _, _, headers = _register(api)

    res = api.post("/v1/audio/speech", headers=headers, json={
        "text": f"Tốc độ do player xử lý {time.time()}", "voice": "minh_duc",
        "speed": 1.8, "pitch": 7, "emotion": 40,
    })

    assert res.status_code == 200
    assert captured["speed"] == 1.0
    assert captured["pitch"] == 0
    assert captured["emotion"] == 40


def test_speed_variants_share_one_cached_recording(api, monkeypatch):
    calls = []

    async def mock_synth(**kwargs):
        calls.append(kwargs)
        return WAV, 0.01, "mock"

    monkeypatch.setattr(model_dispatcher.model_dispatcher, "synthesize", mock_synth)
    _, _, headers = _register(api)
    text = f"Một bản ghi cho mọi tốc độ {time.time()}"

    first = api.post("/v1/audio/speech", headers=headers, json={"text": text, "voice": "minh_duc", "speed": 0.5})
    second = api.post("/v1/audio/speech", headers=headers, json={"text": text, "voice": "minh_duc", "speed": 2.0})

    assert first.headers["x-cache-status"] == "MISS"
    assert second.headers["x-cache-status"] == "HIT"
    assert len(calls) == 1


def test_emotion_variants_do_not_share_cache(api, monkeypatch):
    calls = []

    async def mock_synth(**kwargs):
        calls.append(kwargs)
        return WAV, 0.01, "mock"

    monkeypatch.setattr(model_dispatcher.model_dispatcher, "synthesize", mock_synth)
    _, _, headers = _register(api)
    text = f"Cảm xúc khác nhau {time.time()}"

    api.post("/v1/audio/speech", headers=headers, json={"text": text, "voice": "minh_duc", "emotion": 0})
    second = api.post("/v1/audio/speech", headers=headers, json={"text": text, "voice": "minh_duc", "emotion": 90})

    assert second.headers["x-cache-status"] == "MISS"
    assert [c["emotion"] for c in calls] == [0, 90]


def test_preview_keeps_explicit_zero_emotion(api, monkeypatch):
    captured = {}

    async def mock_synth(**kwargs):
        captured.update(kwargs)
        return WAV, 0.01, "mock"

    monkeypatch.setattr(model_dispatcher.model_dispatcher, "synthesize", mock_synth)
    _, _, headers = _register(api)

    res = api.post("/v1/voices/preview", headers=headers, json={
        "voice_id": "minh_duc", "text": f"Nghe thử {time.time()}", "emotion": 0, "speed": 1.5,
    })

    assert res.status_code == 200
    assert captured["emotion"] == 0
    assert captured["speed"] == 1.0


# --- auth --------------------------------------------------------------------

def test_refresh_rejects_token_revoked_by_logout(api):
    _, body, headers = _register(api)
    refresh = body["refresh_token"]

    assert api.post("/v1/auth/refresh", json={"refresh_token": refresh}).status_code == 200
    api.post("/v1/auth/logout", headers=headers, json={"refresh_token": refresh})

    assert api.post("/v1/auth/refresh", json={"refresh_token": refresh}).status_code == 401


def test_login_locks_after_repeated_failures(api, monkeypatch):
    from VoiceClonerAppServer.core import redis_client

    monkeypatch.setattr(redis_client, "LOGIN_FAILURE_LIMIT", 3)
    email, _, _ = _register(api)
    try:
        for _ in range(3):
            assert api.post("/v1/auth/login", json={"email": email, "password": "wrong-pass"}).status_code == 401
        # Even the right password is refused while the account is locked.
        assert api.post("/v1/auth/login", json={"email": email, "password": "password123"}).status_code == 429
    finally:
        asyncio.run(clear_login_failures(email))


def test_successful_login_resets_failure_count(api, monkeypatch):
    from VoiceClonerAppServer.core import redis_client

    monkeypatch.setattr(redis_client, "LOGIN_FAILURE_LIMIT", 2)
    email, _, _ = _register(api)
    try:
        api.post("/v1/auth/login", json={"email": email, "password": "wrong-pass"})
        assert api.post("/v1/auth/login", json={"email": email, "password": "password123"}).status_code == 200
        api.post("/v1/auth/login", json={"email": email, "password": "wrong-pass"})
        assert api.post("/v1/auth/login", json={"email": email, "password": "password123"}).status_code == 200
    finally:
        asyncio.run(clear_login_failures(email))


@pytest.mark.parametrize("secret, insecure", [
    ("", True),
    (security.INSECURE_DEFAULT_JWT_SECRET, True),
    ("short", True),
    ("x" * 48, False),
])
def test_jwt_secret_validation(secret, insecure):
    assert (security.jwt_secret_problem(secret) is not None) is insecure


def test_insecure_jwt_secret_blocks_startup(monkeypatch):
    monkeypatch.setattr(security, "JWT_SECRET_KEY", security.INSECURE_DEFAULT_JWT_SECRET)
    monkeypatch.delenv("ALLOW_INSECURE_JWT_SECRET", raising=False)
    with pytest.raises(RuntimeError):
        security.ensure_secure_jwt_secret()

    monkeypatch.setenv("ALLOW_INSECURE_JWT_SECRET", "1")
    security.ensure_secure_jwt_secret()


def test_google_sign_in_fails_closed_without_client_id(monkeypatch):
    monkeypatch.setattr(security, "GOOGLE_CLIENT_ID", "")
    assert security.verify_google_id_token("any-token") is None


def _fake_google(monkeypatch, claims):
    from google.oauth2 import id_token

    monkeypatch.setattr(security, "GOOGLE_CLIENT_ID", "web-client.apps.googleusercontent.com")
    monkeypatch.setattr(id_token, "verify_oauth2_token", lambda token, request, audience=None: dict(claims))


def test_google_sign_in_requires_verified_email(monkeypatch):
    _fake_google(monkeypatch, {
        "aud": "web-client.apps.googleusercontent.com", "email": "a@example.com", "email_verified": False,
    })
    assert security.verify_google_id_token("token") is None


def test_google_sign_in_accepts_verified_email_for_our_client(monkeypatch):
    _fake_google(monkeypatch, {
        "aud": "web-client.apps.googleusercontent.com", "email": "a@example.com", "email_verified": True,
    })
    assert security.verify_google_id_token("token")["email"] == "a@example.com"


# --- client IP behind a proxy -------------------------------------------------

def _request(peer: str, xff: str) -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/",
        "headers": [(b"x-forwarded-for", xff.encode())],
        "client": (peer, 1234),
    })


def _security(monkeypatch, **overrides):
    monkeypatch.setattr(settings_manager, "_settings", settings_manager._settings.model_copy(deep=True))
    for name, value in overrides.items():
        setattr(settings_manager._settings.security, name, value)


def test_forwarded_for_ignored_from_untrusted_peer(monkeypatch):
    _security(monkeypatch, trust_forwarded_for=True, trusted_proxies=["172.16.0.0/12"])
    assert security.resolve_client_ip(_request("203.0.113.50", "1.2.3.4")) == "203.0.113.50"


def test_forwarded_for_honored_from_trusted_proxy(monkeypatch):
    _security(monkeypatch, trust_forwarded_for=True, trusted_proxies=["172.16.0.0/12"])
    assert security.resolve_client_ip(_request("172.18.0.5", "1.2.3.4, 198.51.100.7")) == "198.51.100.7"


def test_trusted_hops_are_skipped(monkeypatch):
    _security(monkeypatch, trust_forwarded_for=True, trusted_proxies=["172.16.0.0/12"])
    assert security.resolve_client_ip(_request("172.18.0.5", "198.51.100.7, 172.18.0.9")) == "198.51.100.7"


# --- clone upload -------------------------------------------------------------

def test_clone_upload_over_limit_is_rejected(api, monkeypatch):
    from VoiceClonerAppServer.api import voices

    monkeypatch.setattr(voices, "MAX_CLONE_UPLOAD_BYTES", 1024)
    _, _, headers = _register(api)
    res = api.post(
        "/v1/voices/clone",
        headers=headers,
        files={"audio_file": ("s.wav", b"RIFF" + b"\x00" * 4096, "audio/wav")},
        data={"name": "Too big"},
    )
    assert res.status_code == 413


# --- audio cache eviction ---------------------------------------------------------

def _entry(cache: CacheService, name: str, size: int, age_seconds: float, now: float):
    p = cache.cache_dir / name
    p.write_bytes(b"\x00" * size)
    os.utime(p, (now - age_seconds, now - age_seconds))
    return p


def test_cleanup_evicts_expired_and_stale_temp_files(tmp_path):
    cache = CacheService(cache_dir=tmp_path)
    now = time.time()
    old = _entry(cache, "old.wav", 100, 8 * 86400, now)
    old_unbilled = _entry(cache, "unbilled_x.wav", 100, 8 * 86400, now)
    fresh = _entry(cache, "fresh.wav", 100, 3600, now)
    stale_tmp = _entry(cache, "k.tmp_123", 100, 2 * 3600, now)
    live_tmp = _entry(cache, "k.tmp_456", 100, 10, now)

    cache.cleanup(max_size_mb=64, ttl_days=7, now=now)

    assert not old.exists() and not old_unbilled.exists() and not stale_tmp.exists()
    assert fresh.exists() and live_tmp.exists()


def test_cleanup_enforces_size_cap_least_recently_used_first(tmp_path):
    cache = CacheService(cache_dir=tmp_path)
    now = time.time()
    mb = 1024 * 1024
    oldest = _entry(cache, "a.wav", 40 * mb, 300, now)
    middle = _entry(cache, "b.wav", 30 * mb, 200, now)
    newest = _entry(cache, "c.wav", 30 * mb, 100, now)

    result = cache.cleanup(max_size_mb=64, ttl_days=7, now=now)

    assert not oldest.exists()
    assert middle.exists() and newest.exists()
    assert result["remaining_bytes"] <= 64 * mb


def test_cache_hit_refreshes_recency(tmp_path):
    cache = CacheService(cache_dir=tmp_path)
    p = cache.save_cache("k", WAV)
    past = time.time() - 5 * 86400
    os.utime(p, (past, past))

    cache.get_cached_file("k")

    assert p.stat().st_mtime > past + 86400


def _request_with(peer: str, headers: dict) -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": (peer, 1234),
    })


def test_cdn_client_ip_header_wins_from_trusted_proxy(monkeypatch):
    _security(monkeypatch, trust_forwarded_for=True, trusted_proxies=["172.16.0.0/12"],
              client_ip_header="CF-Connecting-IP")
    req = _request_with("172.18.0.5", {"CF-Connecting-IP": "198.51.100.7", "X-Forwarded-For": "198.51.100.7, 104.21.24.115"})
    assert security.resolve_client_ip(req) == "198.51.100.7"


def test_cdn_client_ip_header_ignored_from_untrusted_peer(monkeypatch):
    _security(monkeypatch, trust_forwarded_for=True, trusted_proxies=["172.16.0.0/12"],
              client_ip_header="CF-Connecting-IP")
    req = _request_with("203.0.113.50", {"CF-Connecting-IP": "1.2.3.4"})
    assert security.resolve_client_ip(req) == "203.0.113.50"


def test_invalid_cdn_header_falls_back_to_forwarded_for(monkeypatch):
    _security(monkeypatch, trust_forwarded_for=True, trusted_proxies=["172.16.0.0/12"],
              client_ip_header="CF-Connecting-IP")
    req = _request_with("172.18.0.5", {"CF-Connecting-IP": "not-an-ip", "X-Forwarded-For": "198.51.100.9"})
    assert security.resolve_client_ip(req) == "198.51.100.9"
