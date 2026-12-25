import hashlib
import hmac
import os
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from threading import BoundedSemaphore, Lock
from time import monotonic, time
from typing import Annotated
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
)
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyCookie, HTTPAuthorizationCredentials, HTTPBearer

from . import emby_identity, http_client
from .db import Database
from .emby_sync import DAY, EMBY_API_ROOT, enroll, sync_due
from .models import (
    Account,
    EmbyLogin,
    EmbyProfile,
    EmbySessionInfo,
    Login,
    Registration,
    SessionInfo,
)
from .observability import ObservedRoute
from .periods import SHANGHAI
from .prd_users import upsert_prd_user_for_emby_in_tx

router = APIRouter(route_class=ObservedRoute, prefix="/v1/auth", tags=["auth"])
password_hasher = PasswordHasher()
# Keep the existing work factor, but cap the 64 MiB allocations per worker.
password_slots = BoundedSemaphore(3)
bearer = HTTPBearer(auto_error=False)
SESSION_COOKIE_NAME = "activity_session"
SESSION_COOKIE_PATH = "/v1"
session_cookie = APIKeyCookie(name=SESSION_COOKIE_NAME, auto_error=False)
SESSION_IDLE_SECONDS = 30 * 24 * 60 * 60
COOKIE_AUTH_ERROR = {"description": "Missing, invalid, or expired session cookie"}
EMBY_PROFILE_URL = f"{EMBY_API_ROOT}/me"
EMBY_TIMEZONE = "Asia/Shanghai"
EMBY_PROFILE_MAX_BYTES = 128 * 1024


class AuthRateLimiter:
    def __init__(self) -> None:
        self._lock = Lock()
        self._window = -1
        self._counts: dict[tuple[str, str], int] = {}

    def check(self, request: Request, action: str, limit: int) -> None:
        ip = request.client.host if request.client else "unknown"
        key = (action, ip)
        with self._lock:
            minute, elapsed = divmod(int(monotonic()), 60)
            if minute != self._window:
                self._window = minute
                self._counts.clear()
            count = self._counts.get(key, 0)
            if count >= limit:
                raise HTTPException(
                    429, "Too many requests", headers={"Retry-After": str(60 - elapsed)}
                )
            self._counts[key] = count + 1


@dataclass(frozen=True)
class Session:
    user_id: int
    installation_id: str
    timezone: str
    token_hash: bytes
    is_emby: bool


@dataclass(frozen=True)
class PrdSession:
    user_id: str
    token_hash: bytes


def invalid_session() -> HTTPException:
    return HTTPException(401, "Missing, invalid, or expired session cookie")


def set_session_cookie(request: Request, response: Response, value: str) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        value,
        max_age=SESSION_IDLE_SECONDS,
        path=SESSION_COOKIE_PATH,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
    )
    response.headers["Cache-Control"] = "no-store"


def is_same_origin_write(request: Request) -> bool:
    if request.headers.get("sec-fetch-site") in {"same-site", "cross-site"}:
        return False
    origin = request.headers.get("origin")
    if origin is not None:
        return origin == f"{request.url.scheme}://{request.url.netloc}"
    referer = request.headers.get("referer")
    if referer is not None:
        try:
            source = urlsplit(referer)
        except ValueError:
            return False
        return (source.scheme, source.netloc) == (request.url.scheme, request.url.netloc)
    return True


async def cookie_session_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    if (
        request.url.path.startswith("/v1/")
        and request.method not in {"GET", "HEAD", "OPTIONS"}
        and not is_same_origin_write(request)
    ):
        return JSONResponse({"detail": "Cross-origin writes are forbidden"}, status_code=403)

    response = await call_next(request)
    cookie = getattr(request.state, "session_cookie", None)
    if cookie and response.status_code < 400 and "set-cookie" not in response.headers:
        set_session_cookie(request, response, cookie)
    return response


def get_identity(
    request: Request,
    cookie: Annotated[str | None, Depends(session_cookie)],
    database: Database,
) -> Session | PrdSession:
    if cookie is None or re.fullmatch(r"[A-Za-z0-9_-]{43}", cookie) is None:
        raise invalid_session()

    token_hash = hashlib.sha256(cookie.encode()).digest()
    now = int(time())
    parameters = {"now": now, "token_hash": token_hash, "cutoff": now - SESSION_IDLE_SECONDS}
    for table in ("sessions", "prd_sessions"):
        row = database.execute(
            f"""SELECT * FROM {table}
                WHERE token_hash=:token_hash AND last_used_at > :cutoff""",
            parameters,
        ).fetchone()
        if row is None:
            continue
        if table == "prd_sessions" and not valid_user_id(row["user_id"]):
            raise invalid_session()
        if row["last_used_at"] <= now - 300:
            touched = database.execute(
                f"""UPDATE {table} SET last_used_at=max(last_used_at,:now)
                    WHERE token_hash=:token_hash AND last_used_at > :cutoff""",
                parameters,
            )
            if not touched.rowcount:
                raise invalid_session()
        request.state.session_cookie = cookie
        if table == "prd_sessions":
            return PrdSession(row["user_id"], token_hash)
        account = database.execute(
            """SELECT timezone, EXISTS(SELECT 1 FROM emby_profiles WHERE account_id=users.id)
               FROM users WHERE id=?""",
            (row["user_id"],),
        ).fetchone()
        return Session(
            row["user_id"],
            row["installation_id"],
            account[0],
            token_hash,
            bool(account[1]),
        )
    raise invalid_session()


CurrentIdentity = Annotated[Session | PrdSession, Depends(get_identity)]


def get_optional_identity(
    request: Request,
    cookie: Annotated[str | None, Depends(session_cookie)],
    database: Database,
) -> Session | PrdSession | None:
    if cookie is not None:
        return get_identity(request, cookie, database)
    # APIKeyCookie maps both absent and empty values to None. Reject empty
    # or bare session cookies and preserve the rejection of bearer-only auth.
    if "authorization" in request.headers or any(
        part.partition("=")[0].strip() == SESSION_COOKIE_NAME
        for header in request.headers.getlist("cookie")
        for part in header.split(";")
    ):
        raise invalid_session()
    return None


OptionalIdentity = Annotated[Session | PrdSession | None, Depends(get_optional_identity)]


def get_session(session: CurrentIdentity) -> Session:
    if not isinstance(session, Session):
        raise HTTPException(403, "An account session is required")
    return session


CurrentSession = Annotated[Session, Depends(get_session)]


def cleanup_sessions(database: Database) -> None:
    cutoff = int(time()) - SESSION_IDLE_SECONDS
    for table in ("sessions", "prd_sessions"):
        database.execute(f"DELETE FROM {table} WHERE last_used_at<=?", (cutoff,))


def issue_session(database: Database, user_id: int, installation_id: str) -> str:
    cleanup_sessions(database)
    access_token = secrets.token_urlsafe(32)
    database.execute(
        """
        INSERT INTO sessions (user_id, installation_id, token_hash, last_used_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (user_id, installation_id) DO UPDATE SET
            token_hash = excluded.token_hash,
            last_used_at = excluded.last_used_at
        """,
        (user_id, installation_id, hashlib.sha256(access_token.encode()).digest(), int(time())),
    )
    return access_token


def invalid_emby_key(detail: str = "Invalid Emby API key") -> HTTPException:
    return HTTPException(401, detail, headers={"WWW-Authenticate": "Bearer"})


def emby_profile(api_key: str) -> EmbyProfile:
    if not 1 <= len(api_key) <= 512 or not all("!" <= char <= "~" for char in api_key):
        raise invalid_emby_key()
    try:
        body = http_client.request_json(
            "emby", "GET", EMBY_PROFILE_URL,
            headers={"Accept": "application/json", "Authorization": f"Bearer {api_key}"},
            timeout=8, max_bytes=EMBY_PROFILE_MAX_BYTES,
            retry_statuses=frozenset({502, 503, 504}),
        )
        if not isinstance(body, dict) or body.get("ok") is not True:
            raise ValueError("Invalid Emby response")
        return EmbyProfile.model_validate(body.get("data"))
    except http_client.ExternalError as error:
        if error.status in (401, 403):
            raise invalid_emby_key() from None
        raise HTTPException(503, "Emby could not verify the API key") from None
    except ValueError:
        raise HTTPException(503, "Emby could not verify the API key") from None


@router.post("/register", status_code=201)
def register(payload: Registration, request: Request, database: Database) -> Account:
    request.app.state.auth_rate_limiter.check(request, "register", limit=10)
    if os.getenv("ACTIVITY_ALLOW_REGISTRATION", "1") == "0":
        raise HTTPException(403, "Local registration disabled")
    with password_slots:
        password_hash = password_hasher.hash(payload.password.get_secret_value())
    cursor = database.execute(
        """
        INSERT INTO users (username, password_hash, timezone)
        VALUES (?, ?, ?)
        ON CONFLICT (username) DO NOTHING
        """,
        (payload.username, password_hash, payload.timezone),
    )
    if cursor.rowcount == 0:
        raise HTTPException(409, "Username already exists")
    return Account(username=payload.username, timezone=payload.timezone)


@router.post("/login")
def login(
    payload: Login, request: Request, response: Response, database: Database
) -> SessionInfo:
    request.app.state.auth_rate_limiter.check(request, "login", limit=30)
    user = database.execute(
        """SELECT id, password_hash, timezone FROM users WHERE username = ?
           AND NOT EXISTS (SELECT 1 FROM emby_profiles WHERE account_id=users.id)
           AND NOT EXISTS (SELECT 1 FROM merged_accounts WHERE retired_id=users.id)""",
        (payload.username,),
    ).fetchone()
    password_hash = user["password_hash"] if user else request.app.state.dummy_password_hash
    try:
        with password_slots:
            password_hasher.verify(password_hash, payload.password.get_secret_value())
    except VerifyMismatchError:
        raise HTTPException(401, "Invalid username or password") from None
    if user is None:
        raise HTTPException(401, "Invalid username or password")

    access_token = issue_session(database, user["id"], str(payload.installation_id))
    set_session_cookie(request, response, access_token)
    return SessionInfo(timezone=user["timezone"])


@router.post(
    "/emby",
    responses={
        401: {"description": "Missing or invalid Emby API key"},
        403: {"description": "The verified Emby account does not match the requested user ID"},
        409: {"description": "Emby identity requires manual verification"},
        429: {"description": "Login rate limit reached"},
        503: {"description": "Emby verification or the statistics service is unavailable"},
    },
)
def login_with_emby(
    payload: EmbyLogin,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    database: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> EmbySessionInfo:
    request.app.state.auth_rate_limiter.check(request, "emby_login", limit=30)
    if credentials is None:
        raise invalid_emby_key("Emby API key required")
    profile = emby_profile(credentials.credentials)
    if payload.user_id != profile.user_id:
        raise HTTPException(403, "Emby account does not match the API key")

    cipher = request.app.state.emby_sync_cipher
    if cipher is None:
        raise HTTPException(503, "Emby identity verification unavailable")
    fingerprint = hmac.digest(
        request.app.state.emby_fingerprint_key, credentials.credentials.encode("ascii"), "sha256"
    )
    with database:
        database.execute("BEGIN IMMEDIATE")
        account = emby_identity.resolve(database, profile.user_id, fingerprint)
        canonical = account is None or account["external_user_id"] == profile.user_id
        if account is None:
            account = database.execute(
                """
                INSERT INTO users (username, password_hash, timezone)
                VALUES (?, ?, ?) RETURNING id, timezone
                """,
                (
                    f"emby_{secrets.token_hex(12)}",
                    "!",  # Emby-only account, never eligible for local login.
                    EMBY_TIMEZONE,
                ),
            ).fetchone()
        if canonical:
            database.execute(
                """INSERT INTO emby_profiles
                       (external_user_id, account_id, user_name, display_name, avatar_url)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT (external_user_id) DO UPDATE SET
                       user_name = excluded.user_name,
                       display_name = excluded.display_name,
                       avatar_url = excluded.avatar_url""",
                (profile.user_id, account["id"], profile.user_name, profile.display_name,
                 str(profile.avatar_url) if profile.avatar_url else None),
            )
        # Keep canonical profile metadata on drift. The response must still
        # echo the verified upstream ID for existing clients' login check.
        upsert_prd_user_for_emby_in_tx(
            database, account["id"],
            profile.display_name if canonical else account["display_name"],
            profile.user_name if canonical else account["user_name"],
        )
        emby_identity.remember(database, account["id"], fingerprint)
        info = emby_identity.session_info(database, account["id"], profile)
        start_sync = enroll(database, cipher, account["id"], credentials.credentials)
        access_token = issue_session(database, account["id"], str(payload.installation_id))
    if start_sync and request.app.state.emby_sync_enabled:
        background_tasks.add_task(
            sync_due,
            request.app.state.database_path,
            cipher,
            datetime.now(SHANGHAI).date() - DAY,
            request.app.state.sync_stop,
            account_id=account["id"],
        )
    set_session_cookie(request, response, access_token)
    return info


def valid_user_id(user_id: str) -> bool:
    return not user_id.startswith("emby:") and 1 <= len(user_id) <= 64 and all("!" <= char <= "~" for char in user_id)


@router.post("/prd", status_code=204)
def login_with_prd_credentials(
    request: Request,
    database: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    user_id: Annotated[str, Header(alias="X-User-Id")] = "",
) -> Response:
    request.app.state.auth_rate_limiter.check(request, "prd_login", limit=30)
    if credentials is None or not valid_user_id(user_id):
        raise HTTPException(401, "Invalid credentials", headers={"WWW-Authenticate": "Bearer"})
    row = database.execute(
        "SELECT token_hash FROM prd_users WHERE user_id = ?", (user_id,)
    ).fetchone()
    supplied_hash = hashlib.sha256(credentials.credentials.encode()).digest()
    if row is None or not secrets.compare_digest(row["token_hash"], supplied_hash):
        raise HTTPException(401, "Invalid credentials", headers={"WWW-Authenticate": "Bearer"})

    cleanup_sessions(database)
    token = secrets.token_urlsafe(32)
    now = int(time())
    database.execute(
        "INSERT INTO prd_sessions (token_hash, user_id, last_used_at) VALUES (?, ?, ?)",
        (hashlib.sha256(token.encode()).digest(), user_id, now),
    )
    response = Response(status_code=204)
    set_session_cookie(request, response, token)
    return response


@router.post("/logout", status_code=204, responses={401: COOKIE_AUTH_ERROR})
def logout(request: Request, session: CurrentIdentity, database: Database) -> Response:
    statement = (
        "DELETE FROM sessions WHERE token_hash = ?"
        if isinstance(session, Session)
        else "DELETE FROM prd_sessions WHERE token_hash = ?"
    )
    database.execute(statement, (session.token_hash,))
    response = Response(status_code=204, headers={"Cache-Control": "no-store"})
    response.delete_cookie(
        SESSION_COOKIE_NAME,
        path=SESSION_COOKIE_PATH,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
    )
    return response
