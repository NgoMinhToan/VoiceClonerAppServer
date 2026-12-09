"""Timestamps leave the gateway with an explicit offset, and "today" means the business day."""

from datetime import date, datetime, timezone

from VoiceClonerAppServer.core import timeutil
from VoiceClonerAppServer.core.timeutil import business_day_start_utc, business_today, iso_utc


def test_iso_utc_tags_naive_values_as_utc():
    assert iso_utc(datetime(2026, 12, 9, 17, 30, 0)) == "2026-12-09T17:30:00Z"


def test_iso_utc_converts_aware_values_to_utc():
    from datetime import timedelta
    vn = timezone(timedelta(hours=7))
    assert iso_utc(datetime(2026, 12, 10, 0, 30, tzinfo=vn)) == "2026-12-09T17:30:00Z"
    assert iso_utc(None) is None


def test_browser_parses_iso_utc_as_the_same_instant():
    stored = datetime(2026, 12, 9, 17, 30, 0)  # naive UTC from the DB
    parsed = datetime.fromisoformat(iso_utc(stored))
    assert parsed == stored.replace(tzinfo=timezone.utc)


def test_business_day_rolls_over_at_local_midnight(monkeypatch):
    monkeypatch.setattr(timeutil, "BUSINESS_TIMEZONE", "Asia/Ho_Chi_Minh")
    # 17:30 UTC on 9 Dec is 00:30 on 10 Dec in Vietnam.
    now = datetime(2026, 12, 9, 17, 30, tzinfo=timezone.utc)
    assert business_today(now) == date(2026, 12, 10)
    assert business_day_start_utc(now) == datetime(2026, 12, 9, 17, 0)
    # 16:59 UTC is still 9 Dec locally.
    earlier = datetime(2026, 12, 9, 16, 59, tzinfo=timezone.utc)
    assert business_today(earlier) == date(2026, 12, 9)
    assert business_day_start_utc(earlier) == datetime(2026, 12, 8, 17, 0)


def test_quota_key_and_usage_rows_share_the_business_date():
    from VoiceClonerAppServer.core.redis_client import get_current_business_date
    assert get_current_business_date() == business_today().isoformat()


def test_management_timestamps_carry_utc_offset():
    import asyncio
    from fastapi.testclient import TestClient
    from VoiceClonerAppServer.core.database import AsyncSessionLocal, init_db
    from VoiceClonerAppServer.main import app
    from VoiceClonerAppServer.models.db_models import ApiUsageLog

    async def seed():
        await init_db()
        async with AsyncSessionLocal() as session:
            session.add(ApiUsageLog(
                client_key_id="tz", client_key_name="tz-test", endpoint="/v1/audio/speech",
                model_worker_id="w1", char_count=5, latency_ms=100.0, status_code=200,
            ))
            await session.commit()
    asyncio.run(seed())

    client = TestClient(app)
    headers = {"X-Management-Key": "test_management_key"}
    summary = client.get("/v1/management/metrics/summary",
                         params={"hours": "today", "key_name": "tz-test", "tz_offset_minutes": -420},
                         headers=headers).json()
    assert summary["recent_logs"] and all(l["time"].endswith("Z") for l in summary["recent_logs"])
    users = client.get("/v1/management/users", headers=headers).json()
    assert all(u["created_at"] is None or u["created_at"].endswith("Z") for u in users)
    info = client.get("/v1/management/system/info", headers=headers).json()
    assert info["business_timezone"] == timeutil.BUSINESS_TIMEZONE
