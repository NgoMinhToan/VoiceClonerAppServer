"""Bearer-token login for the standalone management dashboard.

The dashboard exchanges the management key for a short-lived access token and
then sends ``Authorization: Bearer <token>`` on every management request. No
cookie is involved, so the dashboard can live on a different origin.
"""

import secrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from VoiceClonerAppServer.api.dashboard import (
    LOGIN_MAX_ATTEMPTS,
    LOGIN_WINDOW_SECONDS,
    NO_STORE_HEADERS,
    _attempts,
    _record_failure,
)
from VoiceClonerAppServer.core.redis_client import redis_client
from VoiceClonerAppServer.core.security import (
    MANAGEMENT_ACCESS_TOKEN_TTL_SECONDS,
    create_management_access_token,
    resolve_client_ip,
)
from VoiceClonerAppServer.core.settings_manager import settings_manager
from VoiceClonerAppServer.core.version import GATEWAY_VERSION

router = APIRouter(prefix="/v1/management", tags=["Management"])


class ManagementSessionRequest(BaseModel):
    key: str = Field(..., min_length=1)


@router.post("/session")
async def create_session(payload: ManagementSessionRequest, request: Request, response: Response):
    """Exchange the management key for a bearer access token (12 hours)."""
    configured = settings_manager.get_effective_management_key()
    if not configured:
        raise HTTPException(status_code=503, detail="Management key is not configured",
                            headers=dict(NO_STORE_HEADERS))

    ip = resolve_client_ip(request)
    if await _attempts(ip) >= LOGIN_MAX_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts",
            headers={**NO_STORE_HEADERS, "Retry-After": str(LOGIN_WINDOW_SECONDS)},
        )

    if not secrets.compare_digest(payload.key.encode("utf-8"), configured.encode("utf-8")):
        failures = await _record_failure(ip)
        raise HTTPException(
            status_code=401,
            detail={
                "message": "Invalid management key",
                "attempts_left": max(0, LOGIN_MAX_ATTEMPTS - failures),
            },
            headers=dict(NO_STORE_HEADERS),
        )

    await redis_client.delete(f"dashboard_login:{ip}")
    expires_at = datetime.now(timezone.utc) + timedelta(seconds=MANAGEMENT_ACCESS_TOKEN_TTL_SECONDS)
    response.headers["Cache-Control"] = "no-store"
    return {
        "access_token": create_management_access_token(configured),
        "token_type": "bearer",
        "expires_in": MANAGEMENT_ACCESS_TOKEN_TTL_SECONDS,
        "expires_at": expires_at.isoformat(),
        "server_version": GATEWAY_VERSION,
    }
