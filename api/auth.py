"""Single-user session auth for the dashboard.

Login exchanges the shared password for an HMAC-signed, expiring cookie. An optional second
password (VIEWER_PASSWORD) gives a read-only cookie that can fetch only the data of the Today, Suggestions, Trades and Market screens. Every
API route except /api/health and /api/auth/* requires that cookie. Browser
state-changing requests must also send ``X-Requested-With: dashboard`` (a simple
CSRF guard on top of SameSite=Lax cookies).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from collections import defaultdict, deque
from typing import Deque, Dict, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

COOKIE_NAME = "session"
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "dashboard"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}

MAX_FAILURES = 5
LOCKOUT_SECONDS = 15 * 60

_failures: Dict[str, Deque[float]] = defaultdict(deque)


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(secret: str, payload: str) -> str:
    return _b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())


ADMIN, VIEWER = "admin", "viewer"
# The only requests a viewer may make: GETs that feed the Today, Suggestions, Trades and Market screens. Nothing that
# changes state, no settings or credentials, no exports, no previews that compute on demand.
VIEWER_PATHS = re.compile(
    r"^/api/("
    r"suggest/(weekly|intraday)"
    r"|status|signal|monitor|journals"
    r"|trades|trades/live"
    r"|auto/(status|events|alerts|backup|position|position/history)"
    r"|broker/(status|live)"
    r")$"
)


def make_token(secret: str, hours: float, now: Optional[float] = None, role: str = ADMIN) -> str:
    now = time.time() if now is None else now
    body = {"iat": int(now), "exp": int(now + hours * 3600)}
    if role != ADMIN:
        body["role"] = role
    payload = _b64(json.dumps(body).encode())
    return f"{payload}.{_sign(secret, payload)}"


def token_role(secret: str, token: Optional[str], now: Optional[float] = None) -> Optional[str]:
    """The role in a valid, unexpired token, or None. Tokens issued before roles existed are admin tokens."""
    if not token or "." not in token:
        return None
    payload, sig = token.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(secret, payload)):
        return None
    try:
        body = json.loads(_unb64(payload))
        exp = body["exp"]
    except (ValueError, KeyError, TypeError):
        return None
    if not (time.time() if now is None else now) < exp:
        return None
    role = body.get("role", ADMIN) if isinstance(body, dict) else ADMIN
    return role if role in (ADMIN, VIEWER) else None


def verify_token(secret: str, token: Optional[str], now: Optional[float] = None) -> bool:
    return token_role(secret, token, now) is not None


def _viewer_allowed(request: Request) -> bool:
    if request.method != "GET":
        return False
    path = request.url.path
    return bool(VIEWER_PATHS.match(path))


def request_role(request: Request) -> Optional[str]:
    return token_role(request.app.state.settings.session_secret, request.cookies.get(COOKIE_NAME))


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _check_lockout(ip: str) -> None:
    window = _failures[ip]
    cutoff = time.time() - LOCKOUT_SECONDS
    while window and window[0] < cutoff:
        window.popleft()
    if len(window) >= MAX_FAILURES:
        raise HTTPException(status_code=429, detail="Too many failed attempts. Try again in 15 minutes.")


def require_auth(request: Request) -> None:
    """Dependency applied to every protected route."""
    role = request_role(request)
    if role is None:
        raise HTTPException(status_code=401, detail="Not authenticated")
    request.state.role = role
    if role == VIEWER and not _viewer_allowed(request):
        raise HTTPException(status_code=403, detail="This account is read-only and can only view the Today, Suggestions, Trades and Market screens")
    if request.method not in SAFE_METHODS and request.headers.get(CSRF_HEADER) != CSRF_VALUE:
        raise HTTPException(status_code=403, detail="Missing CSRF header")


router = APIRouter(prefix="/auth", tags=["auth"])


class LoginBody(BaseModel):
    password: str


@router.post("/login")
async def login(body: LoginBody, request: Request, response: Response):
    settings = request.app.state.settings
    ip = _client_ip(request)
    _check_lockout(ip)
    given = body.password.encode()
    # Both comparisons always run so the response time does not reveal which password was close.
    is_admin = hmac.compare_digest(given, settings.password.encode())
    is_viewer = bool(settings.viewer_password) and hmac.compare_digest(given, settings.viewer_password.encode())
    if not (is_admin or is_viewer):
        _failures[ip].append(time.time())
        raise HTTPException(status_code=401, detail="Incorrect password")
    role = ADMIN if is_admin else VIEWER
    _failures.pop(ip, None)
    response.set_cookie(
        COOKIE_NAME,
        make_token(settings.session_secret, settings.session_hours, role=role),
        max_age=int(settings.session_hours * 3600),
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )
    return {"authenticated": True, "role": role}


@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"authenticated": False}


@router.get("/me")
async def me(request: Request):
    role = request_role(request)
    return {"authenticated": role is not None, "role": role}


def reset_lockouts() -> None:
    """Test helper."""
    _failures.clear()


__all__ = ["router", "require_auth", "make_token", "verify_token", "token_role", "request_role", "reset_lockouts", "Depends", "ADMIN", "VIEWER"]
