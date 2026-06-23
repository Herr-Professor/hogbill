from __future__ import annotations

from fastapi.testclient import TestClient

from app.api.routes import app


HEADERS = {"X-API-Key": "test-key"}


def test_dashboard_rates_serialize_as_json_numbers(db_session):
    client = TestClient(app)

    response = client.get("/api/v1/dashboard/summary", headers=HEADERS)

    assert response.status_code == 200
    payload = response.json()
    assert isinstance(payload["duplicate_event_rate"], float)
    assert isinstance(payload["reconciliation_error_rate"], float)

