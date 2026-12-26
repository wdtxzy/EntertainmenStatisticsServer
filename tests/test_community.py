from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from secrets import token_urlsafe

import pytest
from fastapi.testclient import TestClient

from activity_service.auth import SESSION_COOKIE_NAME, issue_session
from activity_service.community_backup import backup
from activity_service.db import connect, initialize
from activity_service.main import create_app
from activity_service.merge_accounts import run

BASE = "/v1/community"
POST = {"kind": "thought", "body": "今天重温这部电影"}
REASON = {"reason": "人工核对"}
COMMENT = {"body": "值得再看"}
TERMS = {"version": 1}


@pytest.fixture
def clients(tmp_path, monkeypatch):
    path = tmp_path / "service.db"
    initialize(path)
    initialize(path)
    for key, value in {
        "ADMIN_ACCOUNT_IDS": "4",
        "READ": "1",
        "WRITE": "1",
        "BLOCKED_WORDS": "测试拦截",
        "REPORT_THRESHOLD": "2",
    }.items():
        monkeypatch.setenv("ACTIVITY_COMMUNITY_" + key, value)
    app = create_app(path)
    with closing(connect(path)) as db:
        result = []
        for uid in range(1, 5):
            db.execute(
                "INSERT INTO users VALUES(?,?,?,?)",
                (uid, f"login-{uid}", "unused", "Asia/Shanghai"),
            )
            db.execute(
                "INSERT INTO emby_profiles VALUES(?,?,?,?,NULL)",
                (f"ext-{uid}", uid, "private", "name"),
            )
            db.execute(
                "INSERT INTO prd_users VALUES(?,randomblob(32),?)",
                (f"emby:{uid}", f"影迷{uid}"),
            )
            client = TestClient(app, headers={"X-Community-Client": "1"})
            client.cookies.set(SESSION_COOKIE_NAME, issue_session(db, uid, "mobile"))
            result.append(client)
        yield (*result, app, db)
        for client in result:
            client.close()


def req(client, method, path, status=200, data=None):
    r = client.request(method, BASE + path, json=data)
    assert r.status_code == status, (r.text, method, path)
    assert r.headers["cache-control"] == "private, no-store"
    return r.json()


def agree(*clients):
    for client in clients:
        assert req(client, "PUT", "/me/terms", data=TERMS)["accepted"]


def post(client, body="观后感", **extras):
    return req(client, "POST", "/posts", 201, {**POST, "body": body, **extras})["id"]


def test_recovery(clients, tmp_path):
    a, b, c, admin, app, _ = clients
    agree(a, b, c)
    source = app.state.database_path
    removed = post(a)
    hidden = post(b)
    req(c, "PUT", f"/posts/{hidden}/like")
    req(
        c,
        "POST",
        "/reports",
        data={
            "target_type": "post",
            "target_id": removed,
            "reason": "spam",
            "detail": "重复",
        },
    )
    old = tmp_path / "before.db"
    backup(source, old)
    with pytest.raises(FileExistsError):
        backup(source, old)
    req(a, "DELETE", f"/posts/{removed}")
    req(c, "DELETE", "/me/content")
    req(c, "PUT", "/blocks/2")
    req(
        admin,
        "POST",
        f"/admin/content/{hidden}",
        data=dict(REASON, action="remove", version=1),
    )
    req(admin, "PUT", "/admin/users/2/mute", data=dict(REASON, seconds=120))
    ledger = tmp_path / "ledger.db"
    backup(source, ledger, ledger_only=True)
    restored = tmp_path / "restored.db"
    backup(old, restored, replay=ledger)
    assert restored.stat().st_mode & 0o777 == 0o600
    with closing(connect(restored)) as db:
        assert [
            r[0] for r in db.execute("SELECT state FROM community_content ORDER BY id")
        ] == ["deleted", "removed"]
        assert (
            db.execute(
                "SELECT body FROM community_content WHERE id=?", (removed,)
            ).fetchone()[0]
            == ""
        )
        assert not db.execute("SELECT 1 FROM community_likes").fetchone()
        assert db.execute("SELECT 1 FROM community_blocks").fetchone()
        assert db.execute("SELECT 1 FROM community_mutes").fetchone()
        assert not db.execute(
            "SELECT 1 FROM community_reports WHERE closed_at IS NULL OR detail IS NOT NULL"
        ).fetchone()
    unrelated = tmp_path / "other.db"
    initialize(unrelated)
    with pytest.raises(ValueError, match="lineage"):
        backup(unrelated, tmp_path / "bad.db", replay=ledger)
    assert not (tmp_path / "bad.db").exists()


def test_session_and_switches(clients):
    a, b, _, admin, app, db = clients
    guest = TestClient(app)
    req(guest, "GET", "/posts", 401)
    value = token_urlsafe(32)
    db.execute("INSERT INTO prd_users VALUES('stats',randomblob(32),NULL)")
    db.execute(
        "INSERT INTO prd_sessions VALUES(?,?,unixepoch())",
        (sha256(value.encode()).digest(), "stats"),
    )
    guest.cookies.set(SESSION_COOKIE_NAME, value)
    req(guest, "GET", "/posts", 403)
    req(a, "POST", "/posts", 403, POST)
    req(a, "GET", "/admin/actions", 403)
    req(a, "PUT", "/admin/users/2/mute", 403, {**REASON, "seconds": 120})
    assert (
        a.put(
            BASE + "/me/terms", headers={"Origin": "https://other.example"}, json=TERMS
        ).status_code
        == 403
    )
    del a.headers["X-Community-Client"]
    req(a, "PUT", "/me/terms", 403, TERMS)
    assert (
        a.put(
            BASE + "/me/terms", headers={"Origin": "http://testserver"}, json=TERMS
        ).status_code
        == 200
    )
    a.headers["X-Community-Client"] = "1"
    assert a.post(BASE + "/posts", content=b"{}").status_code == 415
    assert (
        a.post(BASE + "/posts", content=iter([b"x" * 16384, b"x" * 16385])).status_code
        == 413
    )
    db.execute("DELETE FROM emby_profiles WHERE account_id=1")
    db.execute("DELETE FROM prd_users WHERE user_id='emby:1'")
    assert req(a, "GET", "/me")["author"]["nickname"] == "影友"
    ident = post(a)
    app.state.community = replace(app.state.community, write=False)
    req(a, "POST", "/posts", 503, POST)
    req(b, "GET", "/posts")
    req(a, "DELETE", f"/posts/{ident}")
    app.state.community = replace(app.state.community, read=False)
    req(admin, "GET", "/me", 503)


def test_cards_edit_privacy(clients, caplog):
    a, b, _, _, _app, db = clients
    agree(a, b)
    db.execute("""INSERT INTO home_tv_shows(douban_id,title,poster_url,episodes_info,completed)
                  VALUES('123','片名','https://img9.doubanio.com/view/photo/p123.jpg','',0)""")
    film = {"kind": "film", "title": "片名", "external_id": "123"}
    payload = dict(POST, kind="film", item=film, rating=5, title="喜欢")
    with caplog.at_level("INFO"):
        first = req(a, "POST", "/posts", 201, payload)
    assert POST["body"] not in caplog.text
    assert first["item"]["cover_url"].endswith("p123.jpg")
    assert first["author"] == {"id": 1, "nickname": "影迷1"}
    assert "account_id" not in first and "login-" not in str(first)
    url = f"/posts/{first['id']}"
    edit = dict(payload, version=1, body="修改观后感")
    req(b, "PATCH", url, 404, edit)
    req(b, "DELETE", url, 404)
    req(a, "PATCH", url, 422, dict(edit, body="加微信abc123"))
    assert req(a, "PATCH", url, data=edit)["version"] == 2
    req(a, "PATCH", url, 409, edit)
    req(a, "POST", "/posts", 409, dict(payload, body="修改  观后感"))
    for extra in (
        {"body": " \t "},
        {"body": "a" * 2001},
        {"title": "片" * 61},
        {"body": "测试 拦截"},
        {"body": "https://example.org"},
        {"body": "138-0000-0000"},
        {"body": "刷 单 返 现"},
        {"kind": "movie"},
        {"kind": "book"},
        {"rating": 3},
        {"item": dict(film, cover_url="private")},
        {"item": dict(film, kind="book")},
        {"item": dict(film, subtitle="电话123456")},
    ):
        req(a, "POST", "/posts", 422, {**POST, **extra})
    for user, kind in [(b, "music"), (b, "book")]:
        ident = post(
            user,
            kind,
            kind=kind,
            item={"kind": kind, "title": "推荐", "subtitle": "作者"},
        )
        saved = req(a, "GET", f"/posts/{ident}")
        assert "cover_url" not in saved["item"]
        assert len(req(a, "GET", "/posts?kind=" + kind)["items"]) == 1
    assert len(req(b, "GET", "/me/posts")["items"]) == 2


def test_comments_likes_blocks_and_clear(clients):
    a, b, c, admin, _app, db = clients
    agree(a, b, c)
    path = f"/posts/{post(a)}"
    comments = path + "/comments"
    one = req(b, "POST", comments, 201, COMMENT)
    target = f"/comments/{one['id']}"
    req(c, "DELETE", target, 404)
    req(a, "POST", f"/posts/{one['id']}/comments", 404, COMMENT)
    req(b, "POST", comments, 409, COMMENT)
    req(b, "POST", comments, 422, {"body": "a" * 501})
    req(c, "POST", comments, 201, COMMENT)
    page = req(a, "GET", comments + "?limit=1")
    assert (
        req(a, "GET", comments + "?cursor=" + page["next_cursor"])["items"][0]["id"]
        == one["id"]
    )
    for url in (path, target):
        for method, result in (
            ("PUT", True),
            ("PUT", True),
            ("DELETE", False),
            ("DELETE", False),
            ("PUT", True),
        ):
            assert req(c, method, url + "/like") == {
                "liked": result,
                "like_count": int(result),
            }
    assert req(a, "GET", path)["comment_count"] == 2
    req(a, "PUT", "/blocks/1", 422)
    req(a, "PUT", "/blocks/2")
    assert req(a, "GET", "/blocks")["items"][0]["id"] == 2
    assert req(a, "GET", path)["comment_count"] == 1
    assert len(req(a, "GET", comments)["items"]) == 1
    req(a, "PUT", target + "/like", 404)
    req(a, "DELETE", "/blocks/2")
    req(c, "PUT", "/blocks/1")
    assert not req(c, "GET", "/posts")["items"]
    req(c, "GET", path, 404)
    req(c, "PUT", target + "/like", 404)
    req(c, "DELETE", "/me/content")
    assert not req(b, "GET", path)["like_count"]
    assert req(b, "GET", path)["comment_count"] == 1
    req(b, "DELETE", target)
    assert not req(a, "GET", path)["comment_count"]
    req(b, "POST", comments, 201, COMMENT)
    assert req(a, "DELETE", "/me/content") == {"deleted": 2}
    assert req(a, "DELETE", "/me/content") == {"deleted": 0}
    assert db.execute("SELECT count(*) FROM community_deletions").fetchone()[0] == 4
    assert not db.execute(
        "SELECT 1 FROM community_content WHERE body<>'' OR item IS NOT NULL"
    ).fetchone()
    req(b, "GET", comments, 404)
    req(
        admin,
        "POST",
        "/admin/content/1",
        404,
        dict(REASON, action="restore", version=1),
    )


def test_reports_moderation_mute(clients):
    a, b, c, admin, _app, _db = clients
    agree(a, b)
    ident = post(a)
    path = f"/posts/{ident}"
    review = f"/admin/content/{ident}"
    report = {
        "target_type": "post",
        "target_id": ident,
        "reason": "abuse",
        "detail": "投诉",
    }
    req(a, "POST", "/reports", 422, report)
    original = req(b, "POST", "/reports", data=report)
    assert req(b, "POST", "/reports", data=report) == original
    assert req(c, "GET", path)["state"] == "reported"
    req(a, "PATCH", path, data=dict(POST, version=1))
    req(c, "POST", "/reports", data=report)
    assert req(admin, "GET", "/admin/reports?limit=1")["next_cursor"]
    req(b, "GET", path, 404)
    assert req(a, "GET", "/me/posts")["items"][0]["state"] == "hidden"
    req(a, "PATCH", path, 403, dict(POST, version=2))
    req(b, "POST", review, 403, dict(REASON, version=2, action="restore"))

    def decide(version, action, status=200):
        return req(
            admin, "POST", review, status, dict(REASON, version=version, action=action)
        )

    decide(1, "restore", 409)
    decide(2, "dismiss", 409)
    decide(2, "restore")
    assert not req(admin, "GET", "/admin/reports")["items"]
    req(b, "POST", "/reports", data=report)
    decide(3, "dismiss")
    decide(4, "hide")
    decide(5, "remove")
    req(b, "GET", path, 404)
    decide(6, "restore")
    comment = req(b, "POST", path + "/comments", 201, COMMENT)
    req(
        a,
        "POST",
        "/reports",
        data=dict(report, target_type="comment", target_id=comment["id"]),
    )
    req(
        admin,
        "POST",
        f"/admin/content/{comment['id']}",
        data=dict(REASON, version=1, action="remove"),
    )
    assert req(a, "GET", path)["comment_count"] == 0
    req(b, "POST", "/reports", data=dict(report, target_type="user", target_id=1))
    mute = "/admin/users/1/mute"
    req(admin, "PUT", mute, data=dict(REASON, seconds=300))
    for method, url, data in [
        ("POST", "/posts", POST),
        ("POST", path + "/comments", COMMENT),
        ("PATCH", path, dict(POST, version=7)),
    ]:
        assert req(a, method, url, 403, data)["detail"] == "muted"
    req(a, "POST", "/appeals", data=REASON)
    queue = req(admin, "GET", "/admin/reports")["items"]
    assert {r["target_type"] for r in queue} == {"user", "appeal"}
    for item in queue:
        url = f"/admin/reports/{item['id']}/resolve"
        req(admin, "POST", url, data=REASON)
        req(admin, "POST", url, 404, REASON)
    assert req(admin, "GET", "/admin/actions")["items"]
    req(a, "DELETE", path)
    req(admin, "DELETE", mute, data=REASON)
    post(a, "解除禁言")


def test_pagination(clients):
    a, b, c, _, _app, db = clients
    agree(a, b)
    p1, p2, p3 = post(a, "一"), post(a, "二"), post(b, "三")
    req(c, "PUT", f"/posts/{p1}/like")
    latest = req(a, "GET", "/posts?limit=1")
    hot = req(a, "GET", "/posts?sort=hot&limit=1")
    assert latest["items"][0]["id"] == p3 and hot["items"][0]["id"] == p1
    post(b, "四")
    req(c, "DELETE", f"/posts/{p1}/like")
    assert [
        r["id"]
        for r in req(a, "GET", "/posts?cursor=" + latest["next_cursor"])["items"]
    ] == [p2, p1]
    url = "/posts?sort=hot&cursor=" + hot["next_cursor"]
    assert [r["id"] for r in req(a, "GET", url)["items"]] == [p3, p2]
    req(a, "PUT", "/blocks/2")
    assert [r["id"] for r in req(a, "GET", url)["items"]] == [p2]
    req(b, "GET", url, 409)
    req(a, "GET", "/posts?sort=hot&cursor=bad", 422)
    req(a, "GET", "/posts?cursor=bad", 422)
    db.execute("UPDATE community_hot SET expires_at=0")
    req(a, "GET", url, 409)


def test_comment_threshold_and_parent_visibility(clients):
    a, b, c, admin, _, _ = clients
    agree(a, b)
    path = f"/posts/{post(a)}"
    comment = req(b, "POST", path + "/comments", 201, COMMENT)
    cid = comment["id"]
    for client in (a, c):
        req(
            client,
            "POST",
            "/reports",
            data={"target_type": "comment", "target_id": cid, "reason": "spam"},
        )
    assert not req(a, "GET", path + "/comments")["items"]
    assert req(a, "GET", path)["comment_count"] == 0
    review = f"/admin/content/{cid}"
    req(b, "GET", review, 403)
    assert req(admin, "GET", review)["state"] == "hidden"
    req(admin, "POST", review, data=dict(REASON, action="restore", version=1))
    assert req(a, "GET", path)["comment_count"] == 1
    req(admin, "POST", "/admin/content/1", data=dict(REASON, action="hide", version=1))
    req(b, "GET", path + "/comments", 404)
    req(b, "DELETE", f"/comments/{cid}")


def test_defaults_and_mute_expiry(clients, monkeypatch):
    a, _, _, admin, app, _ = clients
    for key in ("READ", "WRITE", "ADMIN_ACCOUNT_IDS", "REPORT_THRESHOLD"):
        monkeypatch.delenv("ACTIVITY_COMMUNITY_" + key)
    settings = type(app.state.community).load()
    assert not settings.read and not settings.write and not settings.admins
    assert settings.threshold == 3
    monkeypatch.setenv("ACTIVITY_COMMUNITY_REPORT_THRESHOLD", "0")
    with pytest.raises(ValueError):
        type(settings).load()
    agree(a)
    req(admin, "PUT", "/admin/users/9/mute", 404, dict(REASON, seconds=60))
    start = req(admin, "PUT", "/admin/users/1/mute", data=dict(REASON, seconds=60))
    monkeypatch.setattr(
        "activity_service.community_policy.time", lambda: start["muted_until"]
    )
    post(a)


def test_persistent_rates(clients, monkeypatch):
    a, b, c, _, _app, db = clients
    now = 1780000000
    monkeypatch.setattr("activity_service.community_policy.time", lambda: now)
    agree(a, b)
    for minute in range(5):
        now += 60
        first = post(a, str(minute))
        post(a, f"second{minute}")
        req(a, "POST", "/posts", 429, POST)
    now += 60
    req(a, "POST", "/posts", 429, POST)
    for i in range(5):
        req(b, "POST", f"/posts/{first}/comments", 201, {"body": str(i)})
    req(b, "POST", f"/posts/{first}/comments", 429, COMMENT)
    for i in range(20):
        req(
            a,
            "PATCH",
            f"/posts/{first}",
            data=dict(POST, version=i + 1, body=str(100 + i)),
        )
    req(a, "PATCH", f"/posts/{first}", 429, dict(POST, version=21))
    for i in range(1, 11):
        req(
            b,
            "POST",
            "/reports",
            data={"target_type": "post", "target_id": i, "reason": "spam"},
        )
    req(
        b,
        "POST",
        "/reports",
        429,
        {"target_type": "user", "target_id": 1, "reason": "spam"},
    )
    req(c, "GET", "/posts")
    db.execute(
        "UPDATE community_rates SET hits=90 WHERE account_id=3 AND action='read'"
    )
    assert c.get(BASE + "/me").headers["retry-after"]
    req(c, "GET", "/me", 429)
    now += 86400
    req(c, "GET", "/me")
    post(a)


def test_community_merge(clients):
    a, b, c, admin, app, db = clients
    agree(a, b, c)
    p = post(a)
    other = post(c)
    req(a, "POST", f"/posts/{other}/comments", 201, COMMENT)
    for client, uid, seconds in ((a, 1, 600), (b, 2, 120)):
        req(client, "PUT", f"/posts/{other}/like")
        req(client, "PUT", "/blocks/4")
        req(
            admin, "PUT", f"/admin/users/{uid}/mute", data=dict(REASON, seconds=seconds)
        )
        req(
            client,
            "POST",
            "/reports",
            data={"target_type": "post", "target_id": other, "reason": "spam"},
        )
        req(
            c,
            "POST",
            "/reports",
            data={"target_type": "user", "target_id": uid, "reason": "spam"},
        )
    req(a, "PUT", "/blocks/2")
    req(c, "PUT", "/blocks/1")
    until = req(a, "GET", "/me")["muted_until"]
    path = app.state.database_path
    plan = run(path, 1, 2, apply=False)
    run(path, 1, 2, apply=True, expected=plan)
    req(a, "GET", "/me", 401)
    assert req(b, "GET", "/me")["muted_until"] == until
    assert req(b, "GET", f"/posts/{p}")["is_mine"]
    assert (
        db.execute(
            "SELECT count(*) FROM community_content WHERE account_id=2"
        ).fetchone()[0]
        == 2
    )
    assert (
        db.execute(
            "SELECT count(*) FROM community_likes WHERE account_id=2"
        ).fetchone()[0]
        == 1
    )
    assert db.execute("SELECT count(*) FROM community_reports").fetchone()[0] == 2
    assert {tuple(row) for row in db.execute("SELECT * FROM community_blocks")} == {
        (2, 4),
        (3, 2),
    }
