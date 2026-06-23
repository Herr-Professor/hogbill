from __future__ import annotations

from datetime import datetime, timezone

from fastapi.testclient import TestClient

from app.api.routes import app
from app.billing.limits import aggregate_usage_limits
from tests.conftest import create_usage_event


HEADERS = {"X-API-Key": "test-key"}


def test_org_transitions_to_approaching_limit_at_80_percent(db_session):
    session, orgs, products = db_session
    orgs[0].usage_limit_threshold = 100
    create_usage_event(session, orgs[0], products["ai_observability"], "limit-approaching", 80)
    aggregate_usage_limits(session, datetime(2026, 6, 18, tzinfo=timezone.utc))
    assert orgs[0].billing_status == "approaching_limit"


def test_feature_flag_endpoint_returns_disabled_when_billing_blocked(db_session):
    _, orgs, _ = db_session
    orgs[0].billing_status = "billing_blocked"
    db_session[0].commit()
    client = TestClient(app)
    response = client.get(
        f"/api/v1/flags/new-onboarding?organization_id={orgs[0].id}",
        headers=HEADERS,
    )
    assert response.status_code == 200
    assert response.json() == {"enabled": False, "reason": "usage_limit_exceeded"}


def test_status_transitions_are_monotonic_without_credit_grant(db_session):
    session, orgs, _ = db_session
    orgs[0].usage_limit_threshold = 100
    orgs[0].billing_status = "over_limit"
    aggregate_usage_limits(session, datetime(2026, 6, 18, tzinfo=timezone.utc))
    assert orgs[0].billing_status == "over_limit"
