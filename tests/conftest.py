from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.billing.models import Organization, Product, SessionLocal, UsageEvent, configure_database, init_db
from app.billing.workers import process_usage_event_core
from scripts.seed_demo_data import seed_organizations, seed_products_and_pricing


@pytest.fixture()
def db_session(tmp_path, monkeypatch):
    monkeypatch.setenv("API_KEY", "test-key")
    configure_database(f"sqlite:///{tmp_path / 'hogbill-test.db'}")
    init_db(drop=True)
    with SessionLocal() as session:
        products = seed_products_and_pricing(session)
        orgs = seed_organizations(session, 8)
        session.commit()
        yield session, orgs, products


def create_usage_event(
    session,
    org: Organization,
    product: Product,
    event_id: str,
    units: int,
    occurred_at: datetime | None = None,
    process: bool = True,
) -> UsageEvent:
    event = UsageEvent(
        organization_id=org.id,
        product_id=product.id,
        event_id=event_id,
        idempotency_key=f"idem-{event_id}",
        units=units,
        occurred_at=occurred_at or datetime(2026, 6, 18, tzinfo=timezone.utc),
        properties={"test": event_id},
    )
    session.add(event)
    session.flush()
    if process:
        process_usage_event_core(session, event.id)
    return event


def money(value: str) -> Decimal:
    return Decimal(value)
