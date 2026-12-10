import asyncio
import csv
import io
import logging
import json
import platform
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Union
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import and_, delete, desc, func, or_, select, text

from VoiceClonerAppServer.core.settings_manager import (
    AppSettings,
    ClientApiKeyConfig,
    ModelWorkerConfig,
    settings_manager,
)
from VoiceClonerAppServer.core.database import AsyncSessionLocal
from VoiceClonerAppServer.core.redis_client import get_daily_usage, redis_client
from VoiceClonerAppServer.core.timeutil import (
    BUSINESS_TIMEZONE,
    business_day_start_utc,
    business_today,
    iso_utc,
)
from VoiceClonerAppServer.core.security import (
    dashboard_allowed_origins,
    decode_management_access_token,
    verify_management_key,
)
from VoiceClonerAppServer.core.version import GATEWAY_VERSION
from VoiceClonerAppServer.models.db_models import (
    AnonymousDailyUsage,
    ApiUsageLog,
    AnonymousUser,
    DailyUsage,
    User,
    Voice,
)
from VoiceClonerAppServer.services.cache_service import cache_service
from VoiceClonerAppServer.services.model_dispatcher import model_dispatcher
from VoiceClonerAppServer.services.usage_tracker import usage_tracker

logger = logging.getLogger("VoiceClonerAppServer.ManagementAPI")

router = APIRouter(
    prefix="/v1/management",
    tags=["Management"],
    dependencies=[Depends(verify_management_key)],
)


class CreateClientKeyRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    daily_char_limit: int = Field(50000, ge=1000)


class UpdateSettingsRequest(BaseModel):
    server: Optional[Dict[str, Any]] = None
    security: Optional[Dict[str, Any]] = None
    default_user_limits: Optional[Dict[str, Any]] = None
    default_anonymous_limits: Optional[Dict[str, Any]] = None
    ad_rewards: Optional[Dict[str, Any]] = None
    concurrency: Optional[Dict[str, Any]] = None
    audio_cache: Optional[Dict[str, Any]] = None
    model_workers: Optional[List[Dict[str, Any]]] = None


class UpdateWorkerRequest(BaseModel):
    url: Optional[str] = Field(None, min_length=1)
    api_key: Optional[str] = None
    max_concurrent: Optional[int] = Field(None, ge=1, le=64)
    is_active: Optional[bool] = None


class UpdateClientKeyRequest(BaseModel):
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    daily_char_limit: Optional[int] = Field(None, ge=1000)


class TestWorkerRequest(BaseModel):
    url: str
    api_key: Optional[str] = ""


class CreateWorkerRequest(BaseModel):
    id: str = Field(..., min_length=1, max_length=100)
    url: str = Field(..., min_length=1)
    api_key: Optional[str] = ""
    max_concurrent: int = Field(2, ge=1, le=64)
    is_active: bool = True


class UpdateUserRequest(BaseModel):
    max_cloned_slots: Optional[int] = Field(None, ge=1, le=100)
    daily_tts_char_limit: Optional[int] = Field(None, ge=250)
    rate_limit_requests_per_minute: Optional[int] = Field(None, ge=1, le=1000)
    max_speech_char_limit: Optional[int] = Field(None, ge=100, le=10000)
    max_preview_char_limit: Optional[int] = Field(None, ge=10, le=5000)
    max_concurrent_tts: Optional[int] = Field(None, ge=1, le=64)
    max_queue_waiters: Optional[int] = Field(None, ge=0, le=256)
    full_name: Optional[str] = Field(None, min_length=1, max_length=255)


def serialize_settings(settings: AppSettings) -> Dict[str, Any]:
    """Serialize settings for API responses without leaking the management key."""
    data = settings.model_dump()
    data["security"]["management_key"] = ""
    data["management_key_configured"] = bool(settings.security.management_key)
    data["management_key_source"] = settings_manager.management_key_source
    return data


@router.get("/settings")
async def get_settings() -> Dict[str, Any]:
    """Retrieve active system configuration."""
    return serialize_settings(settings_manager.get_settings())


@router.put("/settings")
async def update_settings(
    payload: UpdateSettingsRequest,
    principal: str = Depends(verify_management_key),
) -> Dict[str, Any]:
    """Update system configuration in settings.json with immediate hot-reload."""
    updates = payload.model_dump(exclude_unset=True)
    security_update = updates.get("security") or {}
    requested_key = security_update.get("management_key")
    if "management_key" in security_update:
        if not isinstance(requested_key, str):
            raise HTTPException(
                status_code=422,
                detail="management_key must be a string",
            )
        current_key = settings_manager.get_effective_management_key()
        if requested_key == current_key:
            # Unchanged: never persist the effective management key.
            security_update.pop("management_key", None)
        elif settings_manager.management_key_source == "environment":
            # The environment key must never be written to disk, even if the
            # caller submits a value that happens to match it.
            security_update.pop("management_key", None)
            if principal == "management-token":
                raise HTTPException(
                    status_code=403,
                    detail="Rotate the management key with X-Management-Key or the environment",
                )
            raise HTTPException(
                status_code=409,
                detail="Management key is managed by the environment",
            )
        elif principal == "management-token":
            # A leaked 12-hour dashboard token must not be able to lock the owner out.
            raise HTTPException(
                status_code=403,
                detail="Rotate the management key with X-Management-Key or the environment",
            )
        else:
            # Persist the operator's value verbatim. A blank value is an explicit
            # request to disable management access; the server applies no other
            # filtering or special-casing to the configured key.
            security_update["management_key"] = requested_key
    try:
        settings_manager.update_settings(updates)
    except ValidationError as exc:
        # An unhandled error becomes a 500 outside the CORS middleware, which
        # browsers report as a network failure. Answer 422 like FastAPI does.
        raise HTTPException(
            status_code=422,
            detail=exc.errors(include_url=False, include_context=False, include_input=False),
        )
    return serialize_settings(settings_manager.get_settings())


@router.get("/keys", response_model=List[ClientApiKeyConfig])
async def list_client_keys():
    """List all configured client API keys."""
    settings = settings_manager.get_settings()
    return settings.client_api_keys


@router.post("/keys", status_code=status.HTTP_201_CREATED)
async def create_client_key(payload: CreateClientKeyRequest) -> Dict[str, Any]:
    """Generate and register a new client API key."""
    created = settings_manager.generate_client_key(
        name=payload.name, daily_char_limit=payload.daily_char_limit
    )
    return created.model_dump()


@router.delete("/keys/{key_id}")
async def revoke_client_key(key_id: str):
    """Revoke and delete a client API key."""
    success = settings_manager.revoke_client_key(key_id)
    if not success:
        raise HTTPException(status_code=404, detail="API Key not found")
    return {"status": "success", "message": f"Key {key_id} revoked"}


@router.patch("/keys/{key_id}/toggle")
async def toggle_client_key(key_id: str, is_active: bool = Query(...)):
    """Enable or disable a client API key."""
    success = settings_manager.toggle_client_key(key_id, is_active)
    if not success:
        raise HTTPException(status_code=404, detail="API Key not found")
    return {"status": "success", "is_active": is_active}


@router.get("/workers")
async def list_workers():
    """Get status of all configured model inference worker nodes concurrently."""
    settings = settings_manager.get_settings()
    workers = settings.model_workers

    async def _ping_worker(worker):
        ping = await model_dispatcher.ping_worker(worker.url, worker.api_key)
        health = model_dispatcher.get_worker_health(worker.url)
        return {
            "id": worker.id,
            "url": worker.url,
            "api_key_masked": worker.api_key[:4] + "****" if len(worker.api_key) > 4 else ("set" if worker.api_key else "none"),
            "max_concurrent": worker.max_concurrent,
            "is_active": worker.is_active,
            "routing_healthy": health["healthy"],
            "circuit_state": health["circuit_state"],
            "active_jobs": int(health.get("active_jobs", 0)),
            "consecutive_failures": int(health.get("consecutive_failures", 0)),
            "last_error": health.get("last_error"),
            "telemetry": ping,
        }

    results = await asyncio.gather(*[_ping_worker(w) for w in workers])
    return list(results)


@router.post("/workers/test")
async def test_worker(payload: TestWorkerRequest):
    """Ping test an arbitrary worker URL."""
    res = await model_dispatcher.ping_worker(payload.url, payload.api_key or "")
    return res


@router.post("/workers", status_code=status.HTTP_201_CREATED)
async def create_worker(payload: CreateWorkerRequest):
    """Add a new model inference worker node with URL normalization."""
    settings = settings_manager.get_settings()
    workers = [w.model_dump() for w in settings.model_workers]
    clean_id = payload.id.strip()
    clean_url = payload.url.strip().rstrip("/")
    if not (clean_url.startswith("http://") or clean_url.startswith("https://")):
        raise HTTPException(status_code=400, detail="Worker URL must start with http:// or https://")
    if any(w["id"] == clean_id for w in workers):
        raise HTTPException(status_code=400, detail="Worker ID already exists")

    new_worker = {
        "id": clean_id,
        "url": clean_url,
        "api_key": (payload.api_key or "").strip(),
        "max_concurrent": payload.max_concurrent,
        "is_active": payload.is_active,
    }
    workers.append(new_worker)
    settings_manager.update_settings({"model_workers": workers})
    return {"status": "success", "message": f"Worker {clean_id} created"}


@router.delete("/workers/{worker_id}")
async def delete_worker(worker_id: str):
    """Remove a model inference worker node."""
    settings = settings_manager.get_settings()
    workers = [w.model_dump() for w in settings.model_workers]
    new_workers = [w for w in workers if w["id"] != worker_id]
    if len(new_workers) == len(workers):
        raise HTTPException(status_code=404, detail="Worker not found")
    settings_manager.update_settings({"model_workers": new_workers})
    return {"status": "success", "message": f"Worker {worker_id} deleted"}


@router.patch("/workers/{worker_id}/toggle")
async def toggle_worker(worker_id: str, is_active: bool = Query(...)):
    """Enable or disable a model inference worker node."""
    settings = settings_manager.get_settings()
    workers = [w.model_dump() for w in settings.model_workers]
    found = False
    for w in workers:
        if w["id"] == worker_id:
            w["is_active"] = is_active
            found = True
            break
    if not found:
        raise HTTPException(status_code=404, detail="Worker not found")
    settings_manager.update_settings({"model_workers": workers})
    return {"status": "success", "worker_id": worker_id, "is_active": is_active}


@router.post("/cache/purge")
async def purge_audio_cache():
    """Purge all cached audio WAV files from disk."""
    deleted_files = cache_service.purge_cache()
    return {
        "status": "success",
        "deleted_files": deleted_files,
        "message": f"Successfully deleted {deleted_files} cache files",
    }


@router.get("/metrics/summary")
async def get_metrics_summary(
    hours: Union[int, str] = Query(24),
    key_name: Optional[str] = Query(None),
    range_type: Optional[str] = Query(None),
    tz_offset_minutes: int = Query(0),
):
    """Retrieve aggregated usage metrics and charts data."""
    numeric_hours = 24
    effective_range_type = range_type
    if isinstance(hours, str):
        if hours == "today":
            numeric_hours = 24
            effective_range_type = effective_range_type or "today"
        elif hours == "yesterday":
            numeric_hours = 48
            effective_range_type = effective_range_type or "yesterday"
        elif hours == "7d":
            numeric_hours = 168
            effective_range_type = effective_range_type or "7d"
        elif hours == "30d":
            numeric_hours = 720
            effective_range_type = effective_range_type or "30d"
        else:
            try:
                numeric_hours = int(hours)
            except ValueError:
                numeric_hours = 24
    else:
        numeric_hours = int(hours)

    summary = await usage_tracker.get_metrics_summary(
        hours=numeric_hours,
        key_name=key_name,
        range_type=effective_range_type,
        tz_offset_minutes=tz_offset_minutes,
    )
    settings = settings_manager.get_settings()
    summary["active_keys_count"] = len([k for k in settings.client_api_keys if k.is_active])
    summary["active_workers_count"] = len([w for w in settings.model_workers if w.is_active])
    return summary


@router.get("/metrics/analysis")
async def get_metrics_analysis(
    hours: Union[int, str] = Query(24),
    key_name: Optional[str] = Query(None),
    range_type: Optional[str] = Query(None),
    tz_offset_minutes: int = Query(0),
):
    """Retrieve specialized analysis datasets for Analysis tab."""
    numeric_hours = 24
    effective_range_type = range_type
    if isinstance(hours, str):
        if hours == "today":
            numeric_hours = 24
            effective_range_type = effective_range_type or "today"
        elif hours == "yesterday":
            numeric_hours = 48
            effective_range_type = effective_range_type or "yesterday"
        elif hours == "7d":
            numeric_hours = 168
            effective_range_type = effective_range_type or "7d"
        elif hours == "30d":
            numeric_hours = 720
            effective_range_type = effective_range_type or "30d"
        else:
            try:
                numeric_hours = int(hours)
            except ValueError:
                numeric_hours = 24
    else:
        numeric_hours = int(hours)

    summary = await usage_tracker.get_metrics_summary(
        hours=numeric_hours,
        key_name=key_name,
        range_type=effective_range_type,
        tz_offset_minutes=tz_offset_minutes,
    )
    return summary.get("analysis", {})


# ── USER MANAGEMENT ENDPOINTS ──

@router.get("/users")
async def list_users():
    """List registered users with clone slots and today's TTS character usage."""
    today = business_today()
    async with AsyncSessionLocal() as session:
        query = select(User).order_by(desc(User.created_at)).limit(100)
        res = await session.execute(query)
        users = res.scalars().all()

        results = []
        for u in users:
            # 1. Query cloned voices count
            cloned_stmt = select(func.count(Voice.id)).where(Voice.user_id == u.id)
            cloned_res = await session.execute(cloned_stmt)
            cloned_count = cloned_res.scalar() or 0

            # 2. Query usage today from Redis (real-time) with DB fallback
            chars_today = await get_daily_usage(u.id)
            if not chars_today:
                usage_query = select(DailyUsage.tts_characters_used).where(
                    DailyUsage.user_id == u.id,
                    DailyUsage.usage_date == today,
                )
                usage_res = await session.execute(usage_query)
                chars_today = usage_res.scalar_one_or_none() or 0

            default_limits = settings_manager.get_settings().default_user_limits
            results.append({
                "id": u.id,
                "email": u.email,
                "full_name": u.full_name,
                "auth_provider": u.auth_provider,
                "avatar_url": u.avatar_url,
                "cloned_voices_count": cloned_count,
                "max_cloned_slots": getattr(u, "max_cloned_slots", None) if getattr(u, "max_cloned_slots", None) is not None else default_limits.max_cloned_slots,
                "daily_tts_char_limit": getattr(u, "daily_tts_char_limit", None) if getattr(u, "daily_tts_char_limit", None) is not None else default_limits.daily_tts_char_limit,
                "rate_limit_requests_per_minute": getattr(u, "rate_limit_requests_per_minute", None) if getattr(u, "rate_limit_requests_per_minute", None) is not None else default_limits.rate_limit_requests_per_minute,
                "max_speech_char_limit": getattr(u, "max_speech_char_limit", None) if getattr(u, "max_speech_char_limit", None) is not None else default_limits.max_speech_char_limit,
                "max_preview_char_limit": getattr(u, "max_preview_char_limit", None) if getattr(u, "max_preview_char_limit", None) is not None else default_limits.max_preview_char_limit,
                "max_concurrent_tts": getattr(u, "max_concurrent_tts", None) if getattr(u, "max_concurrent_tts", None) is not None else default_limits.max_concurrent_tts,
                "max_queue_waiters": getattr(u, "max_queue_waiters", None) if getattr(u, "max_queue_waiters", None) is not None else default_limits.max_queue_waiters,
                "tts_chars_today": chars_today,
                "created_at": iso_utc(u.created_at),
            })
        return results


@router.patch("/users/{user_id}")
async def update_user(user_id: str, payload: UpdateUserRequest):
    """Update user quota or profile details."""
    async with AsyncSessionLocal() as session:
        user = await session.get(User, user_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        if payload.max_cloned_slots is not None:
            user.max_cloned_slots = payload.max_cloned_slots
        if payload.daily_tts_char_limit is not None:
            user.daily_tts_char_limit = payload.daily_tts_char_limit
        if payload.rate_limit_requests_per_minute is not None:
            user.rate_limit_requests_per_minute = payload.rate_limit_requests_per_minute
        if payload.max_speech_char_limit is not None:
            user.max_speech_char_limit = payload.max_speech_char_limit
        if payload.max_preview_char_limit is not None:
            user.max_preview_char_limit = payload.max_preview_char_limit
        if payload.max_concurrent_tts is not None:
            user.max_concurrent_tts = payload.max_concurrent_tts
        if payload.max_queue_waiters is not None:
            user.max_queue_waiters = payload.max_queue_waiters
        if payload.full_name is not None:
            user.full_name = payload.full_name

        await session.commit()
        await session.refresh(user)
        return {
            "status": "success",
            "id": user.id,
            "full_name": user.full_name,
            "max_cloned_slots": user.max_cloned_slots,
            "daily_tts_char_limit": user.daily_tts_char_limit,
            "rate_limit_requests_per_minute": user.rate_limit_requests_per_minute,
            "max_speech_char_limit": user.max_speech_char_limit,
            "max_preview_char_limit": user.max_preview_char_limit,
            "max_concurrent_tts": user.max_concurrent_tts,
            "max_queue_waiters": user.max_queue_waiters,
        }


@router.delete("/users/{user_id}")
async def delete_user(user_id: str):
    """Delete a user account and associated voices."""
    async with AsyncSessionLocal() as session:
        user = await session.get(User, user_id)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        await session.delete(user)
        await session.commit()
        return {"status": "success", "message": f"User {user_id} deleted"}


# ── ANONYMOUS USER MANAGEMENT ENDPOINTS ──

@router.get("/anonymous-users")
async def list_anonymous_users():
    """List anonymous install accounts with bonus balance and today's TTS usage."""
    today = business_today()
    default_limits = settings_manager.get_settings().default_anonymous_limits
    async with AsyncSessionLocal() as session:
        query = select(AnonymousUser).order_by(desc(AnonymousUser.created_at)).limit(100)
        res = await session.execute(query)
        users = res.scalars().all()

        results = []
        for u in users:
            # Query usage today from Redis (real-time) with DB fallback
            chars_today = await get_daily_usage(u.id)
            if not chars_today:
                usage_query = select(AnonymousDailyUsage.tts_characters_used).where(
                    AnonymousDailyUsage.user_id == u.id,
                    AnonymousDailyUsage.usage_date == today,
                )
                usage_res = await session.execute(usage_query)
                chars_today = usage_res.scalar_one_or_none() or 0

            results.append({
                "id": u.id,
                "install_id": u.install_id,
                "email": u.email,
                "full_name": u.full_name,
                "auth_provider": u.auth_provider,
                "avatar_url": u.avatar_url,
                "max_cloned_slots": u.max_cloned_slots if u.max_cloned_slots is not None else default_limits.max_cloned_slots,
                "daily_tts_char_limit": u.daily_tts_char_limit if u.daily_tts_char_limit is not None else default_limits.daily_tts_char_limit,
                "rate_limit_requests_per_minute": u.rate_limit_requests_per_minute if u.rate_limit_requests_per_minute is not None else default_limits.rate_limit_requests_per_minute,
                "max_speech_char_limit": u.max_speech_char_limit if u.max_speech_char_limit is not None else default_limits.max_speech_char_limit,
                "max_preview_char_limit": u.max_preview_char_limit if u.max_preview_char_limit is not None else default_limits.max_preview_char_limit,
                "max_concurrent_tts": u.max_concurrent_tts if u.max_concurrent_tts is not None else default_limits.max_concurrent_tts,
                "max_queue_waiters": u.max_queue_waiters if u.max_queue_waiters is not None else default_limits.max_queue_waiters,
                "bonus_tts_chars": u.bonus_tts_chars,
                "tts_chars_today": chars_today,
                "created_at": iso_utc(u.created_at),
            })
        return results


@router.patch("/anonymous-users/{user_id}")
async def update_anonymous_user(user_id: str, payload: UpdateUserRequest):
    """Update an anonymous account's quota or profile. Clone slots are immutable."""
    async with AsyncSessionLocal() as session:
        user = await session.get(AnonymousUser, user_id)
        if not user:
            raise HTTPException(status_code=404, detail="Anonymous user not found")

        if payload.max_cloned_slots is not None:
            raise HTTPException(
                status_code=400,
                detail="Anonymous accounts do not support cloned voices",
            )

        if payload.daily_tts_char_limit is not None:
            user.daily_tts_char_limit = payload.daily_tts_char_limit
        if payload.rate_limit_requests_per_minute is not None:
            user.rate_limit_requests_per_minute = payload.rate_limit_requests_per_minute
        if payload.max_speech_char_limit is not None:
            user.max_speech_char_limit = payload.max_speech_char_limit
        if payload.max_preview_char_limit is not None:
            user.max_preview_char_limit = payload.max_preview_char_limit
        if payload.max_concurrent_tts is not None:
            user.max_concurrent_tts = payload.max_concurrent_tts
        if payload.max_queue_waiters is not None:
            user.max_queue_waiters = payload.max_queue_waiters
        if payload.full_name is not None:
            user.full_name = payload.full_name

        await session.commit()
        await session.refresh(user)
        return {
            "status": "success",
            "id": user.id,
            "full_name": user.full_name,
            "max_cloned_slots": user.max_cloned_slots,
            "daily_tts_char_limit": user.daily_tts_char_limit,
            "rate_limit_requests_per_minute": user.rate_limit_requests_per_minute,
            "max_speech_char_limit": user.max_speech_char_limit,
            "max_preview_char_limit": user.max_preview_char_limit,
            "max_concurrent_tts": user.max_concurrent_tts,
            "max_queue_waiters": user.max_queue_waiters,
        }


@router.delete("/anonymous-users/{user_id}")
async def delete_anonymous_user(user_id: str):
    """Delete an anonymous account and its daily usage rows."""
    async with AsyncSessionLocal() as session:
        user = await session.get(AnonymousUser, user_id)
        if not user:
            raise HTTPException(status_code=404, detail="Anonymous user not found")

        await session.delete(user)
        await session.commit()
        return {"status": "success", "message": f"Anonymous user {user_id} deleted"}


# ── STANDALONE DASHBOARD ENDPOINTS ──

_STARTED_AT = time.time()

EVENT_STATUS_FILTERS = {"success", "cache_hit", "client_error", "server_error"}
EVENT_EXPORT_LIMIT = 10_000


@router.get("/whoami")
async def whoami(request: Request):
    """Confirm the caller's management credentials and describe the server."""
    authorization = request.headers.get("authorization", "")
    expires_at = None
    if authorization.lower().startswith("bearer "):
        payload = decode_management_access_token(
            authorization[7:].strip(), settings_manager.get_effective_management_key()
        )
        if payload and payload.get("exp"):
            expires_at = datetime.fromtimestamp(payload["exp"], tz=timezone.utc).isoformat()
    return {
        "authenticated": True,
        "server_version": GATEWAY_VERSION,
        "token_expires_at": expires_at,
    }


@router.get("/system/info")
async def system_info():
    """Runtime diagnostics for the dashboard's system page."""
    database_ok = True
    try:
        async with AsyncSessionLocal() as session:
            await session.execute(text("SELECT 1"))
    except Exception:
        database_ok = False

    redis_backend = await redis_client.get_client()
    redis_ok = redis_backend is not redis_client._fallback

    settings = settings_manager.get_settings()
    settings_mtime = None
    try:
        settings_mtime = datetime.fromtimestamp(
            settings_manager._path.stat().st_mtime, tz=timezone.utc
        ).isoformat()
    except OSError:
        pass

    return {
        "server_version": GATEWAY_VERSION,
        "python_version": platform.python_version(),
        "uptime_seconds": int(time.time() - _STARTED_AT),
        "database": {"ok": database_ok},
        "redis": {"ok": redis_ok, "fallback": "in-memory" if not redis_ok else None},
        "settings_hot_reload": {"enabled": True, "last_modified_at": settings_mtime},
        "management_key_source": settings_manager.management_key_source,
        "require_client_api_key": settings.security.require_client_api_key,
        "dashboard_origins": dashboard_allowed_origins(),
        "business_timezone": BUSINESS_TIMEZONE,
    }


def _event_filters(
    worker: Optional[str],
    key_name: Optional[str],
    status_filter: Optional[str],
    q: Optional[str],
    hours: Optional[int],
):
    conditions = []
    if worker:
        conditions.append(ApiUsageLog.model_worker_id == worker)
    if key_name:
        conditions.append(ApiUsageLog.client_key_name == key_name)
    if hours:
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=hours)
        conditions.append(ApiUsageLog.timestamp >= since)
    if status_filter == "cache_hit":
        conditions.append(ApiUsageLog.model_worker_id == "cache-hit")
    elif status_filter == "success":
        conditions.append(and_(ApiUsageLog.status_code < 400, or_(
            ApiUsageLog.model_worker_id.is_(None), ApiUsageLog.model_worker_id != "cache-hit"
        )))
    elif status_filter == "client_error":
        conditions.append(and_(ApiUsageLog.status_code >= 400, ApiUsageLog.status_code < 500))
    elif status_filter == "server_error":
        conditions.append(ApiUsageLog.status_code >= 500)
    if q:
        term = q.strip()
        if term.isdigit():
            conditions.append(or_(ApiUsageLog.id == int(term), ApiUsageLog.endpoint.contains(term)))
        else:
            conditions.append(ApiUsageLog.endpoint.contains(term))
    return conditions


def _serialize_event(row: ApiUsageLog) -> Dict[str, Any]:
    cache_hit = row.model_worker_id == "cache-hit"
    return {
        "id": row.id,
        "timestamp": iso_utc(row.timestamp),
        "client_key_id": row.client_key_id,
        "client_key_name": row.client_key_name,
        "endpoint": row.endpoint,
        "worker_id": None if cache_hit else row.model_worker_id,
        "cache_hit": cache_hit,
        "status_code": row.status_code,
        "char_count": row.char_count,
        "latency_ms": round(row.latency_ms, 2),
    }


def _validate_status_filter(status_filter: Optional[str]) -> Optional[str]:
    if status_filter and status_filter not in EVENT_STATUS_FILTERS:
        raise HTTPException(
            status_code=400,
            detail=f"status must be one of: {', '.join(sorted(EVENT_STATUS_FILTERS))}",
        )
    return status_filter


@router.get("/events")
async def list_events(
    worker: Optional[str] = Query(None),
    key_name: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    q: Optional[str] = Query(None, max_length=200),
    hours: Optional[int] = Query(None, ge=1, le=24 * 90),
    limit: int = Query(25, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """Request log with server-side filters and offset pagination, newest first."""
    conditions = _event_filters(worker, key_name, _validate_status_filter(status_filter), q, hours)
    async with AsyncSessionLocal() as session:
        total = (await session.execute(
            select(func.count(ApiUsageLog.id)).where(*conditions)
        )).scalar_one()
        rows = (await session.execute(
            select(ApiUsageLog).where(*conditions).order_by(desc(ApiUsageLog.id))
            .offset(offset).limit(limit)
        )).scalars().all()
    return {
        "items": [_serialize_event(r) for r in rows],
        "total": int(total),
        "limit": limit,
        "offset": offset,
    }


@router.get("/events/export")
async def export_events(
    format: str = Query("csv", pattern="^(csv|json)$"),
    worker: Optional[str] = Query(None),
    key_name: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    q: Optional[str] = Query(None, max_length=200),
    hours: Optional[int] = Query(None, ge=1, le=24 * 90),
):
    """Download the filtered request log (at most 10,000 newest rows)."""
    conditions = _event_filters(worker, key_name, _validate_status_filter(status_filter), q, hours)
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            select(ApiUsageLog).where(*conditions).order_by(desc(ApiUsageLog.id))
            .limit(EVENT_EXPORT_LIMIT)
        )).scalars().all()
    items = [_serialize_event(r) for r in rows]
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    if format == "json":
        return Response(
            content=json.dumps(items, ensure_ascii=False, indent=2),
            media_type="application/json",
            headers={"Content-Disposition": f'attachment; filename="request-events-{stamp}.json"'},
        )
    buffer = io.StringIO()
    fields = ["id", "timestamp", "client_key_id", "client_key_name", "endpoint",
              "worker_id", "cache_hit", "status_code", "char_count", "latency_ms"]
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    writer.writerows(items)
    return Response(
        content=buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="request-events-{stamp}.csv"'},
    )


@router.get("/cache/stats")
async def cache_stats():
    """Size and file count of the audio cache directory."""
    def _scan():
        files = 0
        total = 0
        oldest = None
        if cache_service.cache_dir.exists():
            for item in cache_service.cache_dir.glob("*.wav"):
                try:
                    st = item.stat()
                except OSError:
                    continue
                files += 1
                total += st.st_size
                oldest = st.st_mtime if oldest is None else min(oldest, st.st_mtime)
        return files, total, oldest

    files, total, oldest = await asyncio.to_thread(_scan)
    config = settings_manager.get_settings().audio_cache
    return {
        "files": files,
        "size_bytes": total,
        "max_size_bytes": config.max_size_mb * 1024 * 1024,
        "oldest_entry_at": datetime.fromtimestamp(oldest, tz=timezone.utc).isoformat() if oldest else None,
    }


@router.patch("/workers/{worker_id}")
async def update_worker(worker_id: str, payload: UpdateWorkerRequest):
    """Edit a worker in place. Omitted fields keep their value; an empty api_key clears it."""
    settings = settings_manager.get_settings()
    workers = [w.model_dump() for w in settings.model_workers]
    target = next((w for w in workers if w["id"] == worker_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="Worker not found")
    if payload.url is not None:
        clean_url = payload.url.strip().rstrip("/")
        if not (clean_url.startswith("http://") or clean_url.startswith("https://")):
            raise HTTPException(status_code=400, detail="Worker URL must start with http:// or https://")
        target["url"] = clean_url
    if payload.api_key is not None:
        target["api_key"] = payload.api_key.strip()
    if payload.max_concurrent is not None:
        target["max_concurrent"] = payload.max_concurrent
    if payload.is_active is not None:
        target["is_active"] = payload.is_active
    settings_manager.update_settings({"model_workers": workers})
    return {"status": "success", "worker_id": worker_id}


@router.patch("/keys/{key_id}")
async def update_client_key(key_id: str, payload: UpdateClientKeyRequest):
    """Rename a client key or change its daily character limit."""
    settings = settings_manager.get_settings()
    keys = [k.model_dump() for k in settings.client_api_keys]
    target = next((k for k in keys if k["id"] == key_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="API Key not found")
    if payload.name is not None:
        target["name"] = payload.name.strip()
    if payload.daily_char_limit is not None:
        target["daily_char_limit"] = payload.daily_char_limit
    settings_manager.update_settings({"client_api_keys": keys})
    return next(k for k in settings_manager.get_settings().client_api_keys if k.id == key_id).model_dump()


@router.get("/keys/usage")
async def client_key_usage():
    """Characters each client key used since midnight in BUSINESS_TIMEZONE, keyed by key id."""
    today = business_day_start_utc()
    async with AsyncSessionLocal() as session:
        rows = (await session.execute(
            select(ApiUsageLog.client_key_id, func.coalesce(func.sum(ApiUsageLog.char_count), 0),
                   func.count(ApiUsageLog.id))
            .where(ApiUsageLog.timestamp >= today)
            .group_by(ApiUsageLog.client_key_id)
        )).all()
    return {key_id: {"chars_today": int(chars), "requests_today": int(count)} for key_id, chars, count in rows}
