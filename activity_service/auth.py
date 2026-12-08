import hashlib
import secrets
from dataclasses import dataclass
from threading import Lock
from time import monotonic, time
from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .db import Database
from .models import Account, Login, Registration, SessionInfo

router = APIRouter(prefix="/v1/auth", tags=["auth"])
password_hasher = PasswordHasher()
bearer = HTTPBearer(auto_error=False)
SESSION_IDLE_SECONDS = 30 * 24 * 60 * 60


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
            (SELECT timezone FROM users WHERE id = sessions.user_id) AS timezone
        """,
        {"now": now, "token_hash": token_hash, "cutoff": now - SESSION_IDLE_SECONDS},
    ).fetchall()
    if not rows:
        raise invalid_session()
    row = rows[0]
    return Session(row["user_id"], row["installation_id"], row["timezone"], token_hash)


CurrentSession = Annotated[Session, Depends(get_session)]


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

    access_token = secrets.token_urlsafe(32)
    database.execute(
        """
        INSERT INTO sessions (user_id, installation_id, token_hash, last_used_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (user_id, installation_id) DO UPDATE SET
            token_hash = excluded.token_hash,
            last_used_at = excluded.last_used_at
        """,
        (
            user["id"],
            str(payload.installation_id),
            hashlib.sha256(access_token.encode()).digest(),
            int(time()),
        ),
    )
    response.headers["Cache-Control"] = "no-store"
    return SessionInfo(access_token=access_token, timezone=user["timezone"])


@router.post("/logout", status_code=204)
def logout(session: CurrentSession, database: Database) -> Response:
    database.execute("DELETE FROM sessions WHERE token_hash = ?", (session.token_hash,))
    return Response(status_code=204)
