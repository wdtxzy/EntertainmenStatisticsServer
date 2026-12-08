import hashlib
import json
import secrets
from dataclasses import dataclass
from http.client import HTTPException as HTTPProtocolError
from threading import Lock
from time import monotonic, time
from typing import Annotated
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, build_opener
from urllib.request import Request as ClientRequest

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .db import Database
from .models import (
    Account,
    EmbyLogin,
    EmbyProfile,
    EmbySessionInfo,
    Login,
    Registration,
    SessionInfo,
)

router = APIRouter(prefix="/v1/auth", tags=["auth"])
password_hasher = PasswordHasher()
bearer = HTTPBearer(auto_error=False)
SESSION_IDLE_SECONDS = 30 * 24 * 60 * 60
EMBY_PROFILE_URL = "https://lembybackend.mon3tr.cn/api/v1/me"
EMBY_TIMEZONE = "Asia/Shanghai"
EMBY_PROFILE_MAX_BYTES = 128 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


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


def invalid_session() -> HTTPException:
    return HTTPException(
        401, "Invalid or expired session", headers={"WWW-Authenticate": "Bearer"}
    )


def get_session(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    database: Database,
) -> Session:
    if credentials is None:
        raise invalid_session()

    token_hash = hashlib.sha256(credentials.credentials.encode()).digest()
    now = int(time())
    rows = database.execute(
        """
        UPDATE sessions
        SET last_used_at = max(last_used_at, :now)
        WHERE token_hash = :token_hash AND last_used_at > :cutoff
        RETURNING user_id, installation_id,
            (SELECT timezone FROM users WHERE id = sessions.user_id) AS timezone,
            EXISTS(SELECT 1 FROM emby_profiles WHERE account_id = sessions.user_id) AS is_emby
        """,
        {"now": now, "token_hash": token_hash, "cutoff": now - SESSION_IDLE_SECONDS},
    ).fetchall()
    if not rows:
        raise invalid_session()
    row = rows[0]
    return Session(
        row["user_id"], row["installation_id"], row["timezone"], token_hash, bool(row["is_emby"])
    )


CurrentSession = Annotated[Session, Depends(get_session)]


def issue_session(database: Database, user_id: int, installation_id: str) -> str:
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
    request = ClientRequest(EMBY_PROFILE_URL, headers={"Accept": "application/json"})
    request.add_unredirected_header("Authorization", f"Bearer {api_key}")
    try:
        with build_opener(NoRedirect()).open(request, timeout=8) as response:
            if response.status != 200:
                raise ValueError("Unexpected Emby status")
            content = response.read(EMBY_PROFILE_MAX_BYTES + 1)
        if len(content) > EMBY_PROFILE_MAX_BYTES:
            raise ValueError("Emby response is too large")
        body = json.loads(content)
        if not isinstance(body, dict) or body.get("ok") is not True:
            raise ValueError("Invalid Emby response")
        return EmbyProfile.model_validate(body.get("data"))
    except HTTPError as error:
        error.close()
        if error.code in (401, 403):
            raise invalid_emby_key() from None
        raise HTTPException(503, "Emby could not verify the API key") from None
    except (ValueError, OSError, HTTPProtocolError):
        raise HTTPException(503, "Emby could not verify the API key") from None


@router.post("/register", status_code=201)
def register(payload: Registration, request: Request, database: Database) -> Account:
    request.app.state.auth_rate_limiter.check(request, "register", limit=10)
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
        "SELECT id, password_hash, timezone FROM users WHERE username = ?",
        (payload.username,),
    ).fetchone()
    password_hash = user["password_hash"] if user else request.app.state.dummy_password_hash
    try:
        password_hasher.verify(password_hash, payload.password.get_secret_value())
    except VerifyMismatchError:
        raise HTTPException(401, "Invalid username or password") from None
    if user is None:
        raise HTTPException(401, "Invalid username or password")

    access_token = issue_session(database, user["id"], str(payload.installation_id))
    response.headers["Cache-Control"] = "no-store"
    return SessionInfo(access_token=access_token, timezone=user["timezone"])


@router.post(
    "/emby",
    responses={
        401: {"description": "Missing or invalid Emby API key"},
        403: {"description": "The verified Emby account does not match the requested user ID"},
        429: {"description": "Login rate limit reached"},
        503: {"description": "Emby verification or the statistics service is unavailable"},
    },
)
def login_with_emby(
    payload: EmbyLogin,
    request: Request,
    response: Response,
    database: Database,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
) -> EmbySessionInfo:
    request.app.state.auth_rate_limiter.check(request, "emby_login", limit=30)
    if credentials is None:
        raise invalid_emby_key("Emby API key required")
    profile = emby_profile(credentials.credentials)
    if payload.user_id != profile.user_id:
        raise HTTPException(403, "Emby account does not match the API key")

    with database:
        database.execute("BEGIN IMMEDIATE")
        account = database.execute(
            """
            SELECT users.id, users.timezone
            FROM emby_profiles JOIN users ON users.id = emby_profiles.account_id
            WHERE external_user_id = ?
            """,
            (profile.user_id,),
        ).fetchone()
        if account is None:
            account = database.execute(
                """
                INSERT INTO users (username, password_hash, timezone)
                VALUES (?, ?, ?) RETURNING id, timezone
                """,
                (
                    f"emby_{secrets.token_hex(12)}",
                    password_hasher.hash(secrets.token_urlsafe(32)),
                    EMBY_TIMEZONE,
                ),
            ).fetchone()
        database.execute(
            """
            INSERT INTO emby_profiles (external_user_id, account_id, user_name, display_name, avatar_url)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (external_user_id) DO UPDATE SET
                user_name = excluded.user_name,
                display_name = excluded.display_name,
                avatar_url = excluded.avatar_url
            """,
            (
                profile.user_id,
                account["id"],
                profile.user_name,
                profile.display_name,
                str(profile.avatar_url) if profile.avatar_url else None,
            ),
        )
        access_token = issue_session(database, account["id"], str(payload.installation_id))
    response.headers["Cache-Control"] = "no-store"
    return EmbySessionInfo(
        access_token=access_token, timezone=account["timezone"], profile=profile
    )


@router.post("/logout", status_code=204)
def logout(session: CurrentSession, database: Database) -> Response:
    database.execute("DELETE FROM sessions WHERE token_hash = ?", (session.token_hash,))
    return Response(status_code=204)
