from app.api import health as health_api
from app.core.config import Settings
from fastapi.testclient import TestClient


def test_health_endpoint(client: TestClient):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"


def test_readiness_endpoint(client: TestClient, tmp_path, monkeypatch):
    settings = Settings(database_root=str(tmp_path / "workspaces"))
    monkeypatch.setattr(health_api, "get_settings", lambda: settings)

    response = client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readiness_fails_when_storage_is_not_writable(client: TestClient, tmp_path, monkeypatch):
    storage_path = tmp_path / "not-a-directory"
    storage_path.write_text("not a directory")
    settings = Settings(database_root=str(storage_path))
    monkeypatch.setattr(health_api, "get_settings", lambda: settings)

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["detail"] == "Workspace storage is unavailable."


def test_dashboard_empty_state(client: TestClient):
    response = client.get(
        "/api/dashboard",
        headers={"X-Workspace-ID": "00000000-0000-0000-0000-000000000001"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["total_datasets"] == 0
    assert payload["total_rows"] == 0
