import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from activity_service import auth, emby_identity
from activity_service.db import connect, initialize
from activity_service.emby_sync import enroll, load_emby_keys
from activity_service.main import create_app
from activity_service.merge_accounts import run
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
        assert response.json()["account_id"] == "1"
        assert response.json()["alias_user_ids"] == sorted({original, external})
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
    conflict = login(client, mapping, b, "verified-alias")
    assert conflict.status_code == 409 and "alias_user_ids" not in conflict.json()
    assert db.execute("SELECT external_user_id FROM emby_aliases").fetchone()[0] is None
    alias = login(client, mapping, str(uuid4()), "verified-alias")
    assert alias.status_code == 200
    assert alias.json()["account_id"] == "1"
    assert alias.json()["alias_user_ids"] == ["first", "verified-alias"]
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
    client, mapping, db, path = identities
    first, other = str(uuid4()), str(uuid4())
    original = login(client, mapping, first, "primary").json()
    assert original["alias_user_ids"] == ["primary"]
    assert login(client, mapping, other, "old-id").status_code == 200
    run(path, 2, 1, apply=True)
    assert client.get("/v1/leaderboards?type=total&period=this_week").status_code == 401
    for key, external in [
        (first, "primary"),
        (other, "old-id"),
        (str(uuid4()), "old-id"),
        (other, "changed"),
    ]:
        response = login(client, mapping, key, external)
        assert response.status_code == 200
        body = response.json()
        assert body["account_id"] == original["account_id"] == "1"
        assert body["profile"]["user_id"] == external
        assert body["alias_user_ids"] == sorted({"primary", "old-id", external})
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


def test_distinct_merged_accounts_never_share_aliases(identities):
    client, mapping, db, path = identities
    for name in ("one", "old-one", "two", "old-two", "older-one"):
        assert login(client, mapping, str(uuid4()), name).status_code == 200
    run(path, 5, 2, apply=True)
    run(path, 2, 1, apply=True)
    run(path, 4, 3, apply=True)
    first = login(client, mapping, str(uuid4()), "one").json()
    second = login(client, mapping, str(uuid4()), "old-two").json()
    assert first["account_id"] == "1" and second["account_id"] == "3"
    assert first["alias_user_ids"] == ["old-one", "older-one", "one"]
    assert second["alias_user_ids"] == ["old-two", "two"]
    # Even a mismatched stored ID must not leak through its owner's digest.
    db.execute("UPDATE emby_aliases SET external_user_id='old-two' WHERE account_id=1")
    assert login(client, mapping, str(uuid4()), "one").json()["alias_user_ids"] == [
        "one"
    ]


@pytest.mark.parametrize("from_backup", [False, True])
def test_digest_only_merge_upgrade(identities, from_backup):
    client, mapping, db, path = identities
    primary, other = str(uuid4()), str(uuid4())
    login(client, mapping, primary, "primary")
    login(client, mapping, other, "retired")
    backup = path.with_name("pre-merge.sqlite3")
    with closing(connect(backup)) as prior:
        db.backup(prior)
    run(path, 2, 1, apply=True)
    db.execute("ALTER TABLE emby_aliases DROP COLUMN external_user_id")
    initialize(path)
    initialize(path)
    assert login(client, mapping, primary, "primary").json()["alias_user_ids"] == [
        "primary"
    ]
    if from_backup:
        run(path, 2, 1, apply=True, alias_backup=backup)
    else:
        alias = login(client, mapping, other, "retired").json()
        assert alias["alias_user_ids"] == ["primary", "retired"]
    response = login(client, mapping, primary, "primary").json()
    assert response["account_id"] == "1"
    assert response["alias_user_ids"] == ["primary", "retired"]


def test_damaged_credential_isolated_but_mismatched_key_fails_closed(identities):
    from cryptography.fernet import Fernet, InvalidToken

    client, mapping, db, path = identities
    for name in ("one", "two"):
        assert login(client, mapping, str(uuid4()), name).is_success
    cipher, subkey = load_emby_keys(path)
    db.execute(
        "UPDATE emby_sync_accounts SET encrypted_key=randomblob(32) WHERE account_id=1"
    )
    for _ in range(2):
        emby_identity.backfill(path, cipher, subkey)
    assert dict(
        db.execute("SELECT account_id,needs_login FROM emby_sync_accounts")
    ) == {1: 1, 2: 0}
    assert (
        db.execute(
            "SELECT count(*) FROM emby_identity_audit WHERE source='invalid_ciphertext'"
        ).fetchone()[0]
        == 1
    )
    with pytest.raises(InvalidToken):
        emby_identity.backfill(path, Fernet(Fernet.generate_key()), subkey)
    assert (
        db.execute(
            "SELECT needs_login FROM emby_sync_accounts WHERE account_id=2"
        ).fetchone()[0]
        == 0
    )
    assert login(client, mapping, str(uuid4()), "one").is_success
    assert (
        db.execute("SELECT sum(needs_login) FROM emby_sync_accounts").fetchone()[0] == 0
    )
