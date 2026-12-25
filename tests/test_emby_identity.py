import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from activity_service import auth, emby_identity
from activity_service.db import connect
from activity_service.emby_sync import enroll, load_emby_keys
from activity_service.main import create_app
from activity_service.models import EmbyProfile


@pytest.fixture
def identities(tmp_path, monkeypatch):
    path = tmp_path / "activity.sqlite3"
    mapping = {}
    monkeypatch.setattr(auth, "emby_profile", mapping.__getitem__)
    monkeypatch.setenv("ACTIVITY_EMBY_SYNC_ENABLED", "0")
    app = create_app(path)
    with TestClient(app) as client, closing(connect(path)) as db:
        yield client, mapping, db, path


def profile(external):
    return EmbyProfile(user_id=external, user_name="Same", display_name="Same")


def login(client, mapping, secret, external):
    mapping[secret] = profile(external)
    return client.post(
        "/v1/auth/emby",
        json={**mapping[secret].model_dump(), "installation_id": str(uuid4())},
        headers={"Authorization": "Bearer " + secret},
    )


def test_alternating_sustained_drift_rotation_and_redaction(identities, caplog):
    client, mapping, db, _ = identities
    original, changed = "orig-private-user", "next-private-user"
    auth_input = str(uuid4())
    caplog.set_level(logging.WARNING)
    for external in [original, changed, original, changed, changed, changed, changed]:
        response = login(client, mapping, auth_input, external)
        assert response.status_code == 200
        assert response.json()["profile"]["user_id"] == external
    assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert (
        db.execute("SELECT external_user_id FROM emby_profiles").fetchone()[0]
        == original
    )
    assert not db.execute("SELECT 1 FROM emby_aliases").fetchone()
    rows = db.execute("SELECT * FROM emby_identity_audit").fetchall()
    assert len(rows) == 5
    assert all(r["occurred_at"] and r["source"] == "login" for r in rows)
    assert caplog.text.count("Emby identity drift") == 5
    assert "original_prefix=orig observed_prefix=next" in caplog.text
    rendered = caplog.text + str([tuple(r) for r in rows])
    fp = db.execute("SELECT fingerprint FROM emby_fingerprints").fetchone()[0]
    assert len(fp) == 32
    for value in (original, changed, auth_input, fp.hex(), repr(fp)):
        assert value not in rendered
    # A rotated authorization on the same profile must not forget the previous one.
    assert login(client, mapping, str(uuid4()), original).status_code == 200
    assert login(client, mapping, auth_input, changed).status_code == 200
    assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert emby_identity.prefix("x") == "-"
    assert emby_identity.prefix("a\nb/_") == "a_b_"


def test_distinct_users_known_id_conflict_and_alias(identities):
    client, mapping, db, _ = identities
    a, b = str(uuid4()), str(uuid4())
    assert login(client, mapping, a, "first").status_code == 200
    assert login(client, mapping, b, "second").status_code == 200
    assert login(client, mapping, a, "second").status_code == 409
    db.execute(
        "INSERT INTO emby_aliases(external_id_digest,account_id,source,note) VALUES (?,1,'merge','test')",
        (emby_identity.alias_digest("verified-alias"),),
    )
    assert login(client, mapping, b, "verified-alias").status_code == 409
    assert login(client, mapping, str(uuid4()), "verified-alias").status_code == 200
    assert (
        db.execute("SELECT count(*) FROM sessions WHERE user_id=1").fetchone()[0] == 2
    )
    assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 2
    assert not db.execute("SELECT 1 FROM emby_identity_audit").fetchone()
    client.app.state.emby_sync_cipher = None
    assert login(client, mapping, a, "new-identity").status_code == 503


def test_legacy_backfill_and_ambiguous_owner(identities):
    client, mapping, db, path = identities
    a = str(uuid4())
    assert login(client, mapping, a, "person").status_code == 200
    db.execute("DELETE FROM emby_fingerprints")
    cipher, subkey = load_emby_keys(path)
    for _ in range(2):
        emby_identity.backfill(path, cipher, subkey)
    assert login(client, mapping, a, "changed").status_code == 200
    assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert login(client, mapping, str(uuid4()), "another").status_code == 200
    enroll(db, cipher, 2, a)
    db.execute("DELETE FROM emby_fingerprints")
    emby_identity.backfill(path, cipher, subkey)
    assert login(client, mapping, a, "unknown").status_code == 409


def test_concurrent_different_ids_for_one_credential(identities, monkeypatch):
    from threading import Barrier

    client, _, db, _ = identities
    rendezvous = Barrier(4)
    auth_input = str(uuid4())
    # Build each request with its own upstream fixture in a separate worker.
    from contextvars import ContextVar

    current = ContextVar("verified")

    def verify(_):
        rendezvous.wait(timeout=10)
        return current.get()

    monkeypatch.setattr(auth, "emby_profile", verify)

    def attempt(i):
        current.set(profile(f"alternative-{i}"))
        return login(client, {}, auth_input, f"alternative-{i}").status_code

    with ThreadPoolExecutor(4) as pool:
        assert list(pool.map(attempt, range(4))) == [200] * 4
    assert db.execute("SELECT count(*) FROM users").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM emby_fingerprints").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM emby_identity_audit").fetchone()[0] == 3


def test_merge_then_relogin_known_alias_rotated_credential(identities):
    from activity_service.merge_accounts import run

    client, mapping, db, path = identities
    first, other = str(uuid4()), str(uuid4())
    assert login(client, mapping, first, "primary").status_code == 200
    assert login(client, mapping, other, "old-id").status_code == 200
    run(path, 2, 1, apply=True)
    assert client.get("/v1/leaderboards?type=total&period=this_week").status_code == 401
    for key, external in [
        (other, "old-id"),
        (first, "primary"),
        (str(uuid4()), "old-id"),
        (other, "changed"),
    ]:
        assert login(client, mapping, key, external).status_code == 200
        assert (
            client.get("/v1/leaderboards?type=total&period=this_week").status_code
            == 200
        )
    assert [r[0] for r in db.execute("SELECT DISTINCT user_id FROM sessions")] == [1]
    assert db.execute("SELECT count(*) FROM emby_aliases").fetchone()[0] == 1
    assert db.execute("SELECT count(*) FROM prd_users").fetchone()[0] == 1
    assert (
        db.execute(
            "SELECT count(*) FROM emby_identity_audit WHERE source='login'"
        ).fetchone()[0]
        == 1
    )
