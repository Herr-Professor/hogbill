from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.billing.pricing import PricingOverlapError, compute_charge, create_pricing_version, resolve_pricing_version
from tests.conftest import create_usage_event


def test_event_before_pricing_change_uses_old_version(db_session):
    session, orgs, products = db_session
    event = create_usage_event(
        session,
        orgs[0],
        products["feature_flags"],
        "before-change",
        10,
        datetime(2026, 6, 14, tzinfo=timezone.utc),
    )
    version = resolve_pricing_version(session, products["feature_flags"].id, event.occurred_at)
    assert event.pricing_version_id == version.id
    assert Decimal(version.price_per_unit) == Decimal("0.0001000000")


def test_event_after_pricing_change_uses_new_version(db_session):
    session, orgs, products = db_session
    event = create_usage_event(
        session,
        orgs[0],
        products["feature_flags"],
        "after-change",
        10,
        datetime(2026, 6, 16, tzinfo=timezone.utc),
    )
    version = resolve_pricing_version(session, products["feature_flags"].id, event.occurred_at)
    assert event.pricing_version_id == version.id
    assert Decimal(version.price_per_unit) == Decimal("0.0001200000")


def test_overlapping_pricing_versions_cannot_be_created(db_session):
    session, _, products = db_session
    with pytest.raises(PricingOverlapError):
        create_pricing_version(
            session,
            products["feature_flags"].id,
            datetime(2026, 6, 10, tzinfo=timezone.utc),
            1_000_000,
            Decimal("0.00011"),
        )


def test_free_tier_units_are_subtracted_before_charging(db_session):
    session, _, products = db_session
    version = resolve_pricing_version(
        session,
        products["product_analytics"].id,
        datetime(2026, 6, 18, tzinfo=timezone.utc),
    )
    assert compute_charge(1_100_000, version, 0) == Decimal("22.5000000000")
    assert compute_charge(100, version, 999_950) == Decimal("0.0112500000")


def test_late_arriving_event_uses_occurred_at_version(db_session):
    session, orgs, products = db_session
    event = create_usage_event(
        session,
        orgs[0],
        products["feature_flags"],
        "late-arriving",
        10,
        datetime(2026, 6, 10, tzinfo=timezone.utc),
    )
    assert Decimal(event.pricing_version.price_per_unit) == Decimal("0.0001000000")
