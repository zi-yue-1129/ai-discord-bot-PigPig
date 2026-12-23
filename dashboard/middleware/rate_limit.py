"""Rate and body-size limits for the dashboard API.

- Login endpoints: ``AUTH_RATE_LIMIT`` per endpoint and client
- All endpoints: ``API_RATE_LIMIT`` per user (from the JWT sub claim), or per IP without a token
- ``read_json_limited``: body size cap for endpoints anyone can call
"""

from __future__ import annotations

import json
from typing import Any

from limits import parse
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse


def _get_user_or_ip(request: Request) -> str:
    """Extract rate-limit key: authenticated user ID or client IP.

    Args:
        request: The current FastAPI request.

    Returns:
        User ID string if authenticated, otherwise remote IP.
    """
    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        try:
            from dashboard.auth.jwt_handler import verify_access_token
            payload = verify_access_token(auth_header[7:])
            if payload and payload.get("sub"):
                return f"user:{payload['sub']}"
        except Exception:
            pass
    return get_remote_address(request)


# Global limiter instance — attached to the FastAPI app in main.py
limiter = Limiter(key_func=_get_user_or_ip)

# Rate limit constants. Behind a reverse proxy that is not on this machine every visitor can share
# one IP, so the login limit leaves room for several people; a page load makes a handful of API calls.
AUTH_RATE_LIMIT = "30/minute"
API_RATE_LIMIT = "300/minute"

# Largest request body accepted from people who are not (yet) known to be administrators.
MAX_BODY_BYTES = 64 * 1024


def _hit(request: Request, limit: str, scope: str) -> None:
    """Counts the request and raises HTTP 429 when the client is over the limit."""
    if not limiter.limiter.hit(parse(limit), scope, _get_user_or_ip(request)):
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. Please try again later.",
            headers={"Retry-After": "60"},
        )


async def enforce_auth_limit(request: Request) -> None:
    """Dependency for the login endpoints, which call Discord or start a login."""
    _hit(request, AUTH_RATE_LIMIT, f"auth:{request.url.path}")


async def enforce_api_limit(request: Request) -> None:
    """Dependency for whole routers: one shared budget per user."""
    _hit(request, API_RATE_LIMIT, "api")


async def read_json_limited(request: Request) -> dict[str, Any]:
    """Reads a JSON object without ever holding more than ``MAX_BODY_BYTES`` of it.

    Args:
        request: The current FastAPI request.

    Returns:
        The parsed JSON object.

    Raises:
        HTTPException: 413 when the body is too large, 400 when it is not a JSON object.
    """
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail="Request body too large")
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        data = None
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return data


async def rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    """Custom handler for rate limit exceeded errors.

    Args:
        request: The current FastAPI request.
        exc: The RateLimitExceeded exception from slowapi.

    Returns:
        429 JSON response with retry-after information.
    """
    return JSONResponse(
        status_code=429,
        content={
            "detail": "Rate limit exceeded. Please try again later.",
            "retry_after": str(exc.detail),
        },
    )
