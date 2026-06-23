from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select

from app.billing.ledger import write_ledger_entry
from app.billing.models import (
    CreditConsumption,
    CreditGrant,
    InvoiceLineItem,
    ReconciliationError,
    UsageEvent,
    UsageLedgerEntry,
)
from app.billing.pricing import resolve_pricing_version
from app.billing.reconciliation import detect_reconciliation_errors, run_reconciliation
from tests.conftest import create_usage_event


def test_all_reconciliation_error_types_are_detectable(db_session):
    session, orgs, products = db_session

    mismatch_event = create_usage_event(session, orgs[0], products["ai_observability"], "recon-mismatch", 100_000)
    session.add(
        InvoiceLineItem(
            organization_id=orgs[0].id,
            product_id=products["ai_observability"].id,
            source="stripe_mock",
            billing_period="2026-06",
            quantity=99_000,
            amount_usd=Decimal("1.00"),
            invoice_ref="bad-quantity-and-amount",
        )
    )

    create_usage_event(session, orgs[1], products["ai_observability"], "recon-missing-line", 100_000)

    duplicate_event = create_usage_event(session, orgs[2], products["ai_observability"], "recon-duplicate-line", 10_000)
    for suffix in ["a", "b"]:
        session.add(
            InvoiceLineItem(
                organization_id=orgs[2].id,
                product_id=products["ai_observability"].id,
                source="stripe_mock",
                billing_period="2026-06",
                quantity=duplicate_event.units,
                amount_usd=duplicate_event.ledger_entry.amount_usd,
                invoice_ref=f"duplicate-{suffix}",
            )
        )

    feature_flags = products["feature_flags"]
    stale_version = resolve_pricing_version(session, feature_flags.id, datetime(2026, 6, 16, tzinfo=timezone.utc))
    stale_event = UsageEvent(
        organization_id=orgs[3].id,
        product_id=feature_flags.id,
        event_id="recon-stale",
        idempotency_key="idem-recon-stale",
        units=100,
        occurred_at=datetime(2026, 6, 10, tzinfo=timezone.utc),
        pricing_version_id=stale_version.id,
        pricing_version=stale_version,
        status="priced",
        properties={"test": "stale"},
    )
    session.add(stale_event)
    session.flush()
    write_ledger_entry(session, stale_event)

    credit_event = create_usage_event(session, orgs[4], products["ai_observability"], "recon-credit", 100_000)
    grant = CreditGrant(organization_id=orgs[4].id, amount_usd=Decimal("0.25"), reason="small credit")
    session.add(grant)
    session.flush()
    session.add(
        CreditConsumption(
            credit_grant_id=grant.id,
            ledger_entry_id=credit_event.ledger_entry.id,
            amount_consumed=Decimal("1.00"),
        )
    )

    post_cutoff_event = UsageEvent(
        organization_id=orgs[5].id,
        product_id=products["ai_observability"].id,
        event_id="recon-post-cutoff",
        idempotency_key="idem-recon-post-cutoff",
        units=100,
        occurred_at=datetime(2026, 7, 1, tzinfo=timezone.utc),
        pricing_version_id=resolve_pricing_version(
            session,
            products["ai_observability"].id,
            datetime(2026, 7, 1, tzinfo=timezone.utc),
        ).id,
        status="priced",
        properties={"test": "post_cutoff"},
    )
    session.add(post_cutoff_event)
    session.flush()
    session.add(
        UsageLedgerEntry(
            usage_event_id=post_cutoff_event.id,
            organization_id=post_cutoff_event.organization_id,
            product_id=post_cutoff_event.product_id,
            pricing_version_id=post_cutoff_event.pricing_version_id,
            units=100,
            unit_price=Decimal("0.00002"),
            amount_usd=Decimal("0.002"),
            billing_period="2026-06",
        )
    )

    unpriced_event = UsageEvent(
        organization_id=orgs[6].id,
        product_id=products["ai_observability"].id,
        event_id="recon-unpriced",
        idempotency_key="idem-recon-unpriced",
        units=100,
        occurred_at=datetime(2026, 6, 18, tzinfo=timezone.utc),
        status="priced",
        properties={"test": "unpriced"},
    )
    session.add(unpriced_event)
    session.flush()
    session.add(
        UsageLedgerEntry(
            usage_event_id=unpriced_event.id,
            organization_id=unpriced_event.organization_id,
            product_id=unpriced_event.product_id,
            pricing_version_id=None,
            units=100,
            unit_price=None,
            amount_usd=Decimal("0.002"),
            billing_period="2026-06",
        )
    )

    errors = detect_reconciliation_errors(session, "2026-06")
    error_types = {error.error_type for error in errors}
    assert {
        "quantity_mismatch",
        "amount_mismatch",
        "missing_invoice_line",
        "duplicate_invoice_line",
        "stale_pricing_version",
        "credit_pool_mismatch",
        "post_cutoff_usage",
        "unpriced_usage",
    } <= error_types
    assert mismatch_event.ledger_entry is not None


def test_clean_dataset_produces_zero_errors(db_session):
    session, orgs, products = db_session
    event = create_usage_event(session, orgs[0], products["ai_observability"], "recon-clean", 100_000)
    session.add(
        InvoiceLineItem(
            organization_id=orgs[0].id,
            product_id=products["ai_observability"].id,
            source="stripe_mock",
            billing_period="2026-06",
            quantity=event.units,
            amount_usd=event.ledger_entry.amount_usd,
            invoice_ref="clean",
        )
    )
    assert detect_reconciliation_errors(session, "2026-06") == []


def test_reconciliation_is_idempotent(db_session):
    session, orgs, products = db_session
    create_usage_event(session, orgs[0], products["ai_observability"], "recon-idem", 100_000)
    first = run_reconciliation(session, "2026-06")
    second = run_reconciliation(session, "2026-06")
    assert [error.error_type for error in first.errors] == [error.error_type for error in second.errors]


def test_dry_run_does_not_write_reconciliation_error_rows(db_session):
    session, orgs, products = db_session
    create_usage_event(session, orgs[0], products["ai_observability"], "recon-dry-run", 100_000)
    before = session.execute(select(ReconciliationError)).scalars().all()
    result = run_reconciliation(session, "2026-06", dry_run=True)
    after = session.execute(select(ReconciliationError)).scalars().all()
    assert result.errors
    assert before == after
