from contextlib import closing
from time import time

from fastapi.testclient import TestClient

from activity_service.db import connect
from activity_service.main import create_app
from activity_service.observability import record_run


def test_non_prd_route_template(tmp_path):
    with TestClient(create_app(tmp_path / "test.db")) as client:
        client.delete("/v1/home/tv-shows/987654/subscription")
        metrics = client.get("/metrics").text
        assert 'route="/v1/home/tv-shows/{douban_id}/subscription"' in metrics
        assert "987654" not in metrics


def test_readiness_and_job_freshness(tmp_path):
    path = tmp_path / "test.db"
    app = create_app(path)
    with TestClient(app) as client:
        assert client.get("/readyz").json() == {
            "database": True,
            "cipher": True,
            "jobs": {},
        }
        cipher = app.state.emby_sync_cipher
        app.state.emby_sync_cipher = None
        assert client.get("/readyz").status_code == 503
        app.state.emby_sync_cipher = cipher
        app.state.enabled_jobs = ["completion"]
        record_run(path, "completion", True, 1.5)
        assert client.get("/readyz").status_code == 200
        with closing(connect(path)) as db:
            assert db.execute("SELECT count(*) FROM readiness_probe").fetchone()[0] == 0
            db.execute("UPDATE job_runs SET last_success = ?", (time() - 14 * 3600,))
        assert client.get("/readyz").status_code == 503
        record_run(path, "completion", False, 2)
        assert (
            'activity_job_consecutive_failures{job="completion"} 1.0'
            in client.get("/metrics").text
        )
        app.state.database_path = tmp_path / "missing.db"
        response = client.get("/readyz")
        assert response.status_code == 503
        assert response.json()["database"] is False
        assert not app.state.database_path.exists()
