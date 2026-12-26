import json
import sqlite3
import sys
from contextlib import closing

import pytest

from activity_service.db import connect, initialize
from activity_service.emby_identity import alias_digest
from activity_service.merge_accounts import MergeError, main, run


@pytest.fixture
def accounts(tmp_path):
    path = tmp_path / "test.sqlite3"
    initialize(path)
    initialize(path)
    with closing(connect(path)) as db:
        for owner in (1, 4):
            db.execute(
                "INSERT INTO users VALUES(?,?,?,?)",
                (owner, f"u{owner}", "unused", "Asia/Shanghai"),
            )
            db.execute(
                "INSERT INTO emby_profiles VALUES(?,?,?,?,NULL)",
                (f"user-{owner}", owner, "same", "same"),
            )
            db.execute(
                "INSERT INTO prd_users VALUES(?,randomblob(32),'same')",
                (f"emby:{owner}",),
            )
            db.execute(
                "INSERT INTO sessions VALUES(?,'same',randomblob(32),0)", (owner,)
            )
            db.execute(
                "INSERT INTO prd_sessions VALUES(randomblob(32),?,0)",
                (f"emby:{owner}",),
            )
            db.execute("INSERT INTO emby_fingerprints VALUES(zeroblob(32),?)", (owner,))
        yield path, db


def scalar(db, sql):
    return db.execute(sql).fetchone()[0]


def test_merge_overlaps_and_sanitized_plan(accounts):
    path, db = accounts
    db.executescript("""
        INSERT INTO emby_sync_accounts(account_id,encrypted_key,first_day,next_day,needs_login) VALUES
          (1,randomblob(32),'2026-04-01','2026-05-01',0),
          (4,randomblob(32),'2026-04-01','2026-06-01',0);
        INSERT INTO emby_movie_days VALUES
          (1,'2026-04-01',40),(4,'2026-04-01',41),(1,'2026-04-02',12),
          (4,'2026-04-02',12),(4,'2026-04-03',9),(1,'2026-04-04',19);
        INSERT INTO emby_movie_pending_days VALUES
          (4,'2026-04-04'),(1,'2026-04-05'),(4,'2026-04-05'),(4,'2026-04-06');
        INSERT INTO weread_reading_days VALUES
          (1,'2026-04-01',3,'private-a','2026-04-02'),
          (4,'2026-04-01',6,'private-b','2026-04-04'),
          (1,'2026-04-02',8,'private-a','2026-04-05');
        INSERT INTO prd_weread_reading_days VALUES
          ('emby:4','2026-04-03',10,'private-b','2026-04-05'),
          ('emby:1','2026-04-02',7,'private-a','2026-04-06');
        INSERT INTO weread_books(account_id,item_type,book_id,title,source_account_hash,updated_at)
          VALUES (1,'ebook','a','private-a','a','2026-04-02'),
                 (4,'ebook','b','private-b','b','2026-04-03');
        INSERT INTO musicops_bindings(account_id,status,created_at,updated_at)
          VALUES(1,'active',0,0),(4,'disabled',1,1);
        INSERT INTO musicops_listening_days VALUES
          (1,'2026-04-01',7,1,1,'x',0),(4,'2026-04-01',99,1,1,'y',0),(4,'2026-04-02',3,1,1,'z',0);
        INSERT INTO workout_reports(user_id,idempotency_key,day,duration_seconds,activity_type,calories_kcal)
          VALUES(1,'duplicate','2026-04-01',30,1,1),(4,'duplicate','2026-04-01',45,1,1),
                (4,NULL,'2026-04-01',20,1,1),(1,NULL,'2026-04-01',10,1,1);
        INSERT INTO daily_reports VALUES
          (1,'2026-04-01','music','same',2,1),(4,'2026-04-01','music','same',3,1),
          (4,'2026-04-01','music','other',5,1);
        INSERT INTO report_event VALUES
          ('emby:1','a','music','2026-04-01',1,'2026-04-01','x'),
          ('emby:4','a','music','2026-04-01',1,'2026-04-01','x'),
          ('emby:4','b','music','2026-04-01',10,'2026-04-01','x');
        INSERT INTO user_daily_duration VALUES
          ('emby:1','music','2026-04-01',1,'x'),('emby:4','music','2026-04-01',11,'x');
        INSERT INTO telegram_notify_configs(account_id,encrypted_bot_token,bot_id_prefix,masked_token,chat_id,updated_at)
          VALUES (4,randomblob(32),'x','y','z','2026-04-01');
        INSERT INTO tv_completion_subscriptions(account_id,douban_id,title,status,created_at,updated_at)
          VALUES (4,'a','title','pending','x','x'),(1,'a','title','notified','x','x');
    """)
    version = scalar(db, "PRAGMA data_version")
    plan = run(path, 4, 1, apply=False)
    assert version == scalar(db, "PRAGMA data_version")
    assert plan["tables"]["emby_movie_days"] == [3, 3, 0, 4]
    assert plan["movie_max_conflicts"] == [
        {
            "day": "2026-04-01",
            "from_seconds": 41,
            "into_seconds": 40,
            "keep_seconds": 41,
        }
    ]
    assert plan["reading_max_conflicts"]["2026-04-01"] == [3, 6]
    assert "private-" not in json.dumps(plan) and "user-4" not in json.dumps(plan)
    assert plan == run(path, 4, 1, apply=True)
    assert scalar(db, "SELECT sum(duration_seconds) FROM emby_movie_days") == 81
    assert scalar(db, "SELECT count(*) FROM emby_movie_pending_days") == 2
    assert scalar(db, "SELECT sum(duration_seconds) FROM weread_reading_days") == 24
    assert scalar(db, "SELECT sum(duration_seconds) FROM prd_weread_reading_days") == 24
    assert scalar(db, "SELECT book_id FROM weread_books") == "b"
    assert scalar(db, "SELECT status FROM musicops_bindings") == "active"
    assert scalar(db, "SELECT sum(duration_seconds) FROM musicops_listening_days") == 10
    assert scalar(db, "SELECT sum(duration_seconds) FROM workout_reports") == 60
    assert scalar(db, "SELECT sum(duration_seconds) FROM daily_reports") == 7
    assert scalar(db, "SELECT duration_seconds FROM user_daily_duration") == 11
    assert scalar(db, "SELECT account_id FROM telegram_notify_configs") == 1
    assert scalar(db, "SELECT status FROM tv_completion_subscriptions") == "notified"
    assert scalar(db, "SELECT target_id FROM merged_accounts WHERE retired_id=4") == 1
    assert scalar(db, "SELECT count(*) FROM users") == 2
    assert scalar(db, "SELECT count(*) FROM prd_users") == 1
    assert scalar(db, "SELECT user_id FROM sessions") == 1
    assert scalar(db, "SELECT user_id FROM prd_sessions") == "emby:1"
    assert scalar(db, "SELECT external_user_id FROM emby_profiles") == "user-1"
    assert scalar(db, "SELECT external_id_digest FROM emby_aliases") == alias_digest(
        "user-4"
    )
    assert run(path, 4, 1, apply=True)["status"] == "already merged"
    assert scalar(db, "SELECT count(*) FROM emby_identity_audit") == 1


def test_target_missing_checkpoint_and_prd(accounts):
    path, db = accounts
    db.executescript("""
        DELETE FROM prd_sessions;
        DELETE FROM prd_users;
        INSERT INTO emby_sync_accounts(account_id,encrypted_key,first_day,next_day,needs_login) VALUES(4,randomblob(32),'x','y',0);
        INSERT INTO emby_movie_pending_days VALUES(4,'2026-04-06');
        INSERT INTO musicops_top_tracks(account_id,day,rank,computed_at) VALUES(4,'2026-04-06',1,0);
    """)
    run(path, 4, 1, apply=True)
    assert scalar(db, "SELECT account_id FROM emby_sync_accounts") == 1
    assert scalar(db, "SELECT account_id FROM emby_movie_pending_days") == 1
    assert scalar(db, "SELECT account_id FROM musicops_top_tracks") == 1
    assert scalar(db, "SELECT user_id FROM prd_users") == "emby:1"


def test_restore_alias_requires_completed_merge_and_matching_backup(
    accounts, monkeypatch, capsys
):
    path, db = accounts
    backup = path.with_name("prior.sqlite3")
    with closing(connect(backup)) as prior:
        db.backup(prior)
        with pytest.raises(MergeError, match="completed merge"):
            run(path, 4, 1, apply=True, alias_backup=backup)
        run(path, 4, 1, apply=True)
        db.execute("UPDATE emby_aliases SET external_user_id=NULL")
        with pytest.raises(MergeError, match="Missing source profile"):
            run(path, 4, 1, apply=True, alias_backup=path)
        prior.execute(
            "UPDATE emby_profiles SET external_user_id='unrelated' WHERE account_id=4"
        )
        with pytest.raises(MergeError, match="does not match"):
            run(path, 4, 1, apply=True, alias_backup=backup)
        prior.execute(
            "UPDATE emby_profiles SET external_user_id='user-4' WHERE account_id=4"
        )
        prior_version = scalar(prior, "PRAGMA data_version")
        plan = run(path, 4, 1, apply=False, alias_backup=backup)
        assert plan == {"status": "alias restored", "from": 4, "into": 1}
        assert scalar(db, "SELECT external_user_id FROM emby_aliases") is None
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "merge",
                "--database",
                str(path),
                "--from",
                "4",
                "--into",
                "1",
                "--alias-backup",
                str(backup),
                "--apply",
            ],
        )
        assert main() == 0 and json.loads(capsys.readouterr().out) == plan
        assert scalar(prior, "PRAGMA data_version") == prior_version
    assert scalar(db, "SELECT external_user_id FROM emby_aliases") == "user-4"
    assert (
        run(path, 4, 1, apply=True, alias_backup=backup)["status"]
        == "alias already recorded"
    )


def test_rollback_on_late_failure_and_schema_guard(accounts, monkeypatch, capsys):
    path, db = accounts
    db.execute(
        "CREATE TRIGGER stop BEFORE INSERT ON merged_accounts BEGIN SELECT raise(abort,'private'); END"
    )
    with pytest.raises(sqlite3.IntegrityError):
        run(path, 4, 1, apply=True)
    assert scalar(db, "SELECT count(*) FROM emby_profiles") == 2
    assert scalar(db, "SELECT count(*) FROM sessions") == 2
    assert scalar(db, "SELECT count(*) FROM emby_aliases") == 0
    monkeypatch.setattr(
        sys,
        "argv",
        ["merge", "--database", str(path), "--from", "4", "--into", "1", "--apply"],
    )
    assert main() == 1
    assert "private" not in capsys.readouterr().err
    db.execute("DROP TRIGGER stop")
    sys.argv[-1] = "--dry-run"
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["unhandled"] == []
    db.execute("CREATE TABLE surprises(owner INTEGER REFERENCES users(id))")
    assert main() == 1
    assert "surprises.owner" in capsys.readouterr().err
    with pytest.raises(MergeError, match="surprises"):
        run(path, 4, 1, apply=True)


def test_blocks_invalid_accounts_and_running_jobs(accounts):
    path, db = accounts
    for src, dst in [(1, 1), (1, 999), (0, 1)]:
        with pytest.raises(MergeError):
            run(path, src, dst, apply=False)
    db.execute(
        "INSERT INTO job_leases VALUES ('test','job',unixepoch()+60,unixepoch())"
    )
    with pytest.raises(MergeError, match="job"):
        run(path, 4, 1, apply=True)


def test_reviewed_plan_checked_before_commit(accounts, monkeypatch):
    from io import StringIO

    path, db = accounts
    plan = run(path, 4, 1, apply=False)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "merge",
            "--database",
            str(path),
            "--from",
            "4",
            "--into",
            "1",
            "--apply",
            "--expect-plan",
        ],
    )
    for unexpected in ["bad", "null", "{}"]:
        monkeypatch.setattr(sys, "stdin", StringIO(unexpected))
        assert main() == 1
        assert scalar(db, "SELECT count(*) FROM sessions") == 2
    db.execute("INSERT INTO emby_movie_days VALUES(4,'2026-01-01',1)")
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(plan)))
    assert main() == 1
    assert scalar(db, "SELECT count(*) FROM emby_profiles") == 2
    fresh = run(path, 4, 1, apply=False)
    monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(fresh)))
    assert main() == 0
    assert scalar(db, "SELECT account_id FROM emby_movie_days") == 1


def test_prefer_active_source_and_pending_over_canceled(accounts):
    path, db = accounts
    db.executescript("""
        INSERT INTO musicops_bindings(account_id,status,created_at,updated_at)
            VALUES(1,'disabled',1,1),(4,'active',1,1);
        INSERT INTO tv_completion_subscriptions(account_id,douban_id,title,status,created_at,updated_at)
            VALUES (4,'a','title','pending','x','x'),(1,'a','title','canceled','x','x');
    """)
    db.execute(
        """INSERT INTO emby_aliases(external_id_digest,account_id,source,note)
                  VALUES(?,1,'merge','')""",
        (alias_digest("user-4"),),
    )
    plan = run(path, 4, 1, apply=False)
    assert plan["prefer_source"] == {
        "musicops_bindings": 1,
        "tv_completion_subscriptions": 1,
    }
    run(path, 4, 1, apply=True, expected=plan)
    assert (
        scalar(db, "SELECT status FROM musicops_bindings WHERE account_id=1")
        == "active"
    )
    assert (
        scalar(db, "SELECT status FROM tv_completion_subscriptions WHERE account_id=1")
        == "pending"
    )
    assert scalar(db, "SELECT external_user_id FROM emby_aliases") == "user-4"


def test_conflicting_alias_rolls_back_merge(accounts):
    path, db = accounts
    db.execute("INSERT INTO users VALUES(2,'test','','UTC')")
    db.execute("INSERT INTO emby_profiles VALUES('other',2,'','',NULL)")
    db.execute(
        """INSERT INTO emby_aliases(external_id_digest,account_id,source,note)
                  VALUES(?,2,'merge','')""",
        (alias_digest("user-4"),),
    )
    with pytest.raises(MergeError, match="Alias"):
        run(path, 4, 1, apply=True)
    assert scalar(db, "SELECT count(*) FROM sessions") == 2
    assert scalar(db, "SELECT count(*) FROM emby_profiles") == 3


def test_merge_invalidates_private_replay_and_chart(accounts):
    path,db=accounts
    db.executescript("""
        INSERT INTO musicops_bindings(account_id,status,created_at,updated_at) VALUES(4,'active',1,1);
        INSERT INTO musicops_sync_state(account_id,binding_version,generation) VALUES(4,1,randomblob(32));
        INSERT INTO musicops_dirty_days(account_id,day) VALUES(4,'2026-04-01');
        INSERT INTO musicops_plays VALUES(4,randomblob(32),randomblob(32),'2026-04-01',NULL);
        INSERT INTO musicops_top_tracks(account_id,day,rank,computed_at) VALUES(4,'2026-04-01',1,1);
    """)
    run(path,4,1,apply=True)
    for table in ("plays","dirty_days","sync_state","top_tracks"):
        assert not scalar(db,f"SELECT count(*) FROM musicops_{table}")
    assert scalar(db,"SELECT binding_version FROM musicops_bindings WHERE account_id=1")==2
