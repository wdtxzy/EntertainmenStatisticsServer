import hashlib
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from activity_service.auth import SESSION_COOKIE_NAME
from activity_service.db import connect
from activity_service.main import create_app
from activity_service.periods import SHANGHAI

NOW = datetime(2026, 6, 15, 10, tzinfo=SHANGHAI)


@pytest.fixture
def client(tmp_path: Path):
    with TestClient(create_app(tmp_path / "activity.sqlite3")) as instance:
        yield instance


def login_main(client: TestClient) -> dict[str, str]:
    assert client.post(
        "/v1/auth/register",
        json={"username": "alice", "password": "abcdefghij", "timezone": "UTC"},
    ).status_code == 201
    response = client.post(
        "/v1/auth/login",
        json={
            "username": "alice",
            "password": "abcdefghij",
            "installation_id": str(uuid4()),
        },
    )
    assert response.status_code == 200
    return {"Cookie": f"{SESSION_COOKIE_NAME}={response.cookies[SESSION_COOKIE_NAME]}"}


def test_main_weread_days_override_reports_and_validate(client, monkeypatch):
    monkeypatch.setattr("activity_service.observability.utc_now", lambda: NOW.astimezone())
    auth = login_main(client)
    today = NOW.date().isoformat()
    yesterday = (NOW.date() - timedelta(days=1)).isoformat()

    response = client.put(
        "/v1/weread/reading-days",
        headers=auth,
        json={
            "source_account_hash": "  source-a  ",
            "days": [{"date": today, "duration_seconds": 120}],
        },
    )
    assert response.status_code == 200
    assert response.json() == {"upserted_days": 1}
    assert (
        client.put(
            f"/v1/daily-reports/{today}/reading",
            headers=auth,
            json={"duration_seconds": 999, "revision": 1},
        ).status_code
        == 204
    )
    response = client.get(
        "/v1/daily-stats",
        headers=auth,
        params={"start_date": today, "end_date": today},
    )
    assert response.json()["totals_seconds"]["reading"] == 120

    assert (
        client.put(
            "/v1/weread/reading-days",
            headers=auth,
            json={
                "source_account_hash": "source-a",
                "days": [
                    {"date": today, "duration_seconds": 1},
                    {"date": today, "duration_seconds": 2},
                ],
            },
        ).status_code
        == 422
    )
    assert (
        client.put(
            "/v1/weread/reading-days",
            headers=auth,
            json={
                "source_account_hash": "source-a",
                "days": [{"date": (NOW.date() + timedelta(days=1)).isoformat(), "duration_seconds": 2}],
            },
        ).status_code
        == 422
    )
    assert (
        client.put(
            f"/v1/daily-reports/{yesterday}/reading",
            headers=auth,
            json={"duration_seconds": 33, "revision": 1},
        ).status_code
        == 204
    )
    response = client.get(
        "/v1/daily-stats",
        headers=auth,
        params={"start_date": yesterday, "end_date": yesterday},
    )
    assert response.json()["totals_seconds"]["reading"] == 33


def test_main_weread_books_are_a_snapshot_and_sorted(client, monkeypatch):
    monkeypatch.setattr("activity_service.observability.utc_now", lambda: NOW.astimezone())
    auth = login_main(client)
    response = client.put(
        "/v1/weread/books",
        headers=auth,
        json={
            "source_account_hash": "source-a",
            "books": [
                {"book_id": "z", "title": "No time", "reading_seconds": 10},
                {
                    "book_id": "a",
                    "title": "Recent",
                    "reading_seconds": 1,
                    "last_read_at": "2026-06-14T10:00:00+08:00",
                },
                {
                    "book_id": "b",
                    "title": "Recent two",
                    "reading_seconds": 2,
                    "last_read_at": "2026-06-14T10:00:00+08:00",
                },
            ],
        },
    )
    assert response.status_code == 200
    assert response.json() == {"saved_books": 3}
    response = client.get("/v1/weread/books", headers=auth)
    assert [book["book_id"] for book in response.json()["books"]] == ["b", "a", "z"]

    invalid = {
        "source_account_hash": "source-a",
        "books": [{"book_id": "a", "title": "A"}, {"book_id": "a", "title": "A2"}],
    }
    assert client.put("/v1/weread/books", headers=auth, json=invalid).status_code == 422
    invalid["books"] = [{"book_id": "a", "title": "A", "cover_url": "ftp://example.test/a"}]
    assert client.put("/v1/weread/books", headers=auth, json=invalid).status_code == 422
    assert (
        client.put(
            "/v1/weread/books",
            headers=auth,
            json={"source_account_hash": "source-a", "books": []},
        ).json()
        == {"saved_books": 0}
    )
    assert client.get("/v1/weread/books", headers=auth).json() == {"books": []}


def test_prd_weread_overrides_reading_and_total_includes_all_reported_activities(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("activity_service.observability.utc_now", lambda: NOW.astimezone())
    path = tmp_path / "activity.sqlite3"
    with TestClient(create_app(path)) as client:
        token = "prd-token"
        with closing(connect(path)) as database:
            database.execute(
                "INSERT INTO prd_users (user_id, token_hash) VALUES (?, ?)",
                ("prd-user", hashlib.sha256(token.encode()).digest()),
            )
        response = client.post(
            "/v1/auth/prd",
            headers={"X-User-Id": "prd-user", "Authorization": f"Bearer {token}"},
        )
        auth = {"Cookie": f"{SESSION_COOKIE_NAME}={response.cookies[SESSION_COOKIE_NAME]}"}
        date = NOW.date().isoformat()
        assert client.post(
            "/v1/reports",
            headers=auth,
            json={
                "type": "reading",
                "durationSeconds": 90,
                "sessionId": "reading-session",
                "clientTimestamp": "2026-06-15T09:00:00+08:00",
            },
        ).status_code == 204
        assert client.post(
            "/v1/reports",
            headers=auth,
            json={
                "type": "music",
                "durationSeconds": 30,
                "sessionId": "music-session",
                "clientTimestamp": "2026-06-15T09:00:00+08:00",
            },
        ).status_code == 204
        assert client.post(
            "/v1/reports",
            headers=auth,
            json={
                "type": "fitness",
                "durationSeconds": 100,
                "sessionId": "movie-session",
                "clientTimestamp": "2026-06-15T09:00:00+08:00",
            },
        ).status_code == 204
        response = client.put(
            "/v1/prd/weread/reading-days",
            headers=auth,
            json={
                "source_account_hash": "source-a",
                "days": [{"date": date, "duration_seconds": 12}],
            },
        )
        assert response.status_code == 200
        assert response.json() == {"upsertedDays": 1}
        stats = client.get("/v1/personal-stats", headers=auth).json()
        assert stats["durationSeconds"] == {"movie": 0, "reading": 12, "fitness": 100, "music": 30}
        assert stats["totalDurationSeconds"] == 142
        leaderboard = client.get(
            "/v1/leaderboards",
            headers=auth,
            params={"type": "total", "period": "this_week"},
        ).json()
        assert leaderboard["entries"][0]["durationSeconds"] == 142


def test_weread_book_metadata_limits():
    import pytest
    from pydantic import ValidationError

    from activity_service.weread import WereadBook

    for key, size in (("author", 2048), ("reader_link", 4096), ("cover_url", 4096)):
        value = "https://example.org/".ljust(size, "a")
        WereadBook(book_id="1", title="book", **{key: value})
        with pytest.raises(ValidationError):
            WereadBook(book_id="1", title="book", **{key: value + "x"})
