from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.routes import app, ingest_usage_event
from app.api.schemas import UsageEventIn
from app.billing.models import SessionLocal, UsageLedgerEntry


HEADERS = {"X-API-Key": "test-key"}


def payload(org_id: str, event_id: str = "evt-1", idem: str = "idem-1", units: int = 1) -> dict:
    return {
        "organization_id": org_id,
        "product": "feature_flags",
        "event_id": event_id,
        "idempotency_key": idem,
        "units": units,
        "occurred_at": "2026-06-18T10:15:00Z",
        "properties": {"flag_key": "new-onboarding", "sdk": "python"},
    }


def test_same_key_same_payload_returns_200_without_duplicate_ledger(db_session):
    _, orgs, _ = db_session
    client = TestClient(app)
    first = client.post("/api/v1/usage/events", json=payload(orgs[0].id), headers=HEADERS)
    second = client.post("/api/v1/usage/events", json=payload(orgs[0].id), headers=HEADERS)
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["idempotency_status"] == "duplicate"
    assert first.json()["usage_event_id"] == second.json()["usage_event_id"]
    count = db_session[0].execute(select(UsageLedgerEntry)).scalars().all()
    assert len(count) == 1


def test_same_key_different_payload_returns_409_without_new_ledger(db_session):
    _, orgs, _ = db_session
    client = TestClient(app)
    assert client.post("/api/v1/usage/events", json=payload(orgs[0].id), headers=HEADERS).status_code == 200
    changed = payload(orgs[0].id, units=2)
    response = client.post("/api/v1/usage/events", json=changed, headers=HEADERS)
    assert response.status_code == 409
    count = db_session[0].execute(select(UsageLedgerEntry)).scalars().all()
    assert len(count) == 1


def test_same_event_id_different_idempotency_key_is_duplicate_event(db_session):
    _, orgs, _ = db_session
    client = TestClient(app)
    first = client.post("/api/v1/usage/events", json=payload(orgs[0].id), headers=HEADERS)
    second = client.post(
        "/api/v1/usage/events",
        json=payload(orgs[0].id, idem="idem-2"),
        headers=HEADERS,
    )
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.json()["idempotency_status"] == "duplicate"
    assert first.json()["usage_event_id"] == second.json()["usage_event_id"]


def test_1000_concurrent_requests_same_idempotency_key_create_one_ledger_entry(db_session):
    _, orgs, _ = db_session
    event = UsageEventIn(
        organization_id=orgs[0].id,
        product="feature_flags",
        event_id="evt-concurrent",
        idempotency_key="idem-concurrent",
        units=1,
        occurred_at=datetime(2026, 6, 18, 10, 15, tzinfo=timezone.utc),
        properties={"test": "concurrent"},
    )

    def call_once() -> str:
        with SessionLocal() as session:
            try:
                return ingest_usage_event(session, event).usage_event_id
            except HTTPException as exc:
                pytest.fail(f"unexpected HTTP exception: {exc.status_code}")

    with ThreadPoolExecutor(max_workers=24) as pool:
        ids = list(pool.map(lambda _: call_once(), range(1000)))

    assert len(set(ids)) == 1
    count = db_session[0].execute(select(UsageLedgerEntry)).scalars().all()
    assert len(count) == 1
