"""Resolve verified Emby identities inside the login writer transaction."""

import hashlib
import hmac
import logging
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

from .db import connect
from .models import EmbyProfile, EmbySessionInfo

log = logging.getLogger("uvicorn.error.activity")


def alias_digest(external_id: str) -> bytes:
    return hashlib.sha256(external_id.encode()).digest()


def fill_verified_alias(db: sqlite3.Connection, owner: int, external: str) -> bool:
    """Only fill an existing owner/digest pair, never authorize another ID."""
    cursor = db.execute(
        """UPDATE emby_aliases SET external_user_id=:external
           WHERE account_id=:owner AND external_id_digest=:digest
             AND external_user_id IS NULL
             AND NOT EXISTS (SELECT 1 FROM emby_profiles
                             WHERE external_user_id=:external AND account_id<>:owner)""",
        {"owner": owner, "external": external, "digest": alias_digest(external)},
    )
    return cursor.rowcount == 1


def session_info(
    db: sqlite3.Connection, owner: int, profile: EmbyProfile
) -> EmbySessionInfo:
    """Read the resolved account and its aliases inside the login transaction."""
    primary, timezone = db.execute(
        """SELECT p.external_user_id, u.timezone FROM emby_profiles p
           JOIN users u ON u.id=p.account_id WHERE p.account_id=?""",
        (owner,),
    ).fetchone()
    ids = {primary, profile.user_id}
    rows = db.execute(
        """SELECT a.external_user_id, a.external_id_digest FROM emby_aliases a
           WHERE a.account_id=? AND a.external_user_id IS NOT NULL
             AND NOT EXISTS (SELECT 1 FROM emby_profiles p
                             WHERE p.external_user_id=a.external_user_id
                               AND p.account_id<>a.account_id)""",
        (owner,),
    )
    for external, digest in rows:
        if alias_digest(external) == digest:
            ids.add(external)
    return EmbySessionInfo(
        timezone=timezone,
        profile=profile,
        account_id=str(owner),
        alias_user_ids=sorted(ids),
    )


def backfill(path: Path, cipher: Fernet, subkey: bytes) -> None:
    """Enroll existing verified credentials before serving the first login."""
    with closing(connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        # Require positive evidence for the loaded key before isolating bad
        # rows. Keep existing fingerprints so damaged rows retain their guards.
        invalid = []
        verified = 0
        rows = db.execute("SELECT account_id, encrypted_key FROM emby_sync_accounts")
        for owner, encrypted in rows:
            try:
                key = cipher.decrypt(encrypted)
            except InvalidToken:
                invalid.append(owner)
                continue
            remember(db, owner, hmac.digest(subkey, key, "sha256"))
            verified += 1
        if invalid and not verified:
            raise InvalidToken
        for owner in invalid:
            changed = db.execute(
                "UPDATE emby_sync_accounts SET needs_login=1 WHERE account_id=? AND needs_login=0",
                (owner,),
            )
            if changed.rowcount:
                audit(db, owner, "", "", "invalid_ciphertext")
            log.warning("Damaged Emby credential, login required for account %s", owner)


def remember(db: sqlite3.Connection, owner: int, fingerprint: bytes) -> None:
    db.execute(
        """INSERT INTO emby_fingerprints(fingerprint, account_id) VALUES (?, ?)
           ON CONFLICT(fingerprint, account_id) DO NOTHING""",
        (fingerprint, owner),
    )


def prefix(value: str) -> str:
    # Never log an entire short identifier, or untrusted control characters.
    return re.sub(r"[^a-zA-Z0-9]", "_", value[:4]) if len(value) > 4 else "-"


def audit(
    db: sqlite3.Connection, owner: int, original: str, observed: str, source: str
) -> None:
    db.execute(
        """INSERT INTO emby_identity_audit
           (account_id, original_prefix, observed_prefix, source) VALUES (?, ?, ?, ?)""",
        (owner, prefix(original), prefix(observed), source),
    )


def resolve(
    db: sqlite3.Connection, external: str, fingerprint: bytes
) -> sqlite3.Row | None:
    """Only a verified, entirely new pair may create a new account."""
    owners = db.execute(
        """SELECT u.id, u.timezone, p.external_user_id, p.display_name, p.user_name,
                  a.external_id_digest IS NOT NULL AS via_alias
           FROM (
               SELECT account_id FROM emby_profiles WHERE external_user_id=:external
               UNION SELECT account_id FROM emby_aliases WHERE external_id_digest=:digest
               UNION SELECT account_id FROM emby_fingerprints WHERE fingerprint=:fp
           ) AS candidates
           JOIN emby_profiles p USING (account_id)
           JOIN users u ON u.id=p.account_id
           LEFT JOIN emby_aliases a ON a.account_id=p.account_id AND a.external_id_digest=:digest""",
        {"external": external, "digest": alias_digest(external), "fp": fingerprint},
    ).fetchall()
    if not owners:
        return None
    if len(owners) != 1:
        # Never move an authorization across independent registered identities.
        log.warning("Conflicting Emby identity owners. Manual verification required")
        raise HTTPException(409, "Emby identity requires manual verification")
    owner = owners[0]
    original = owner["external_user_id"]
    if owner["via_alias"]:
        fill_verified_alias(db, owner["id"], external)
    elif original != external:
        audit(db, owner["id"], original, external, "login")
        log.warning(
            "Emby identity drift on login, original_prefix=%s observed_prefix=%s",
            prefix(original),
            prefix(external),
        )
    return owner
