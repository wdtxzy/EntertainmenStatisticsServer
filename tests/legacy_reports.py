"""Seed historical movie records without reopening either public write path."""

from contextlib import closing

from activity_service import observability
from activity_service.db import connect
from activity_service.prd import ActivityReport, record_event


def legacy_movie(client, user, seconds, session):
    now = observability.utc_now()
    with closing(connect(client.app.state.database_path)) as db:
        record_event(
            db,
            user,
            ActivityReport(
                type="movie",
                durationSeconds=seconds,
                sessionId=session,
                clientTimestamp=now,
            ),
            now,
        )
