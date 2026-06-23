from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.routes import ingest_usage_event
from app.api.schemas import UsageEventIn
from app.billing import posthog_events
from app.billing.ledger import get_period_total, write_ledger_entry
from app.billing.models import (
    CreditConsumption,
    CreditGrant,
    InvoiceLineItem,
    Organization,
    Product,
    SessionLocal,
    UsageEvent,
    UsageLedgerEntry,
    init_db,
)
from app.billing.pricing import create_pricing_version, resolve_pricing_version
from app.billing.reconciliation import detect_reconciliation_errors
from app.billing.workers import process_usage_event_core
from scripts.generate_mock_stripe_invoice import generate_mock_stripe_invoice
from scripts.seed_demo_data import seed_organizations, seed_products_and_pricing


def ensure_baseline(session, org_count: int) -> tuple[list[Organization], dict[str, Product]]:
    products = seed_products_and_pricing(session)
    orgs = seed_organizations(session, org_count)
    session.flush()
    return orgs, products


def scenario_duplicate_events(session, org_count: int) -> dict[str, int]:
    orgs, _ = ensure_baseline(session, org_count)
    target_count = max(1, int(org_count * 0.2))
    for org in orgs[:target_count]:
        payload = UsageEventIn(
            organization_id=org.id,
            product="feature_flags",
            event_id=f"chaos-duplicate-{org.slug}",
            idempotency_key=f"chaos-duplicate-{org.slug}-a",
            units=10,
            occurred_at=datetime(2026, 6, 18, tzinfo=timezone.utc),
            properties={"scenario": "duplicate_events"},
        )
        first = ingest_usage_event(session, payload)
        second_payload = payload.model_copy(update={"idempotency_key": f"chaos-duplicate-{org.slug}-b"})
        second = ingest_usage_event(session, second_payload)
        assert first.usage_event_id == second.usage_event_id
    return {"orgs_affected": target_count}


def scenario_idempotency_key_conflict(session, org_count: int) -> dict[str, int]:
    orgs, _ = ensure_baseline(session, org_count)
    org = orgs[0]
    payload = UsageEventIn(
        organization_id=org.id,
        product="feature_flags",
        event_id="chaos-idem-conflict-a",
        idempotency_key="chaos-idem-conflict",
        units=10,
        occurred_at=datetime(2026, 6, 18, tzinfo=timezone.utc),
        properties={"scenario": "idempotency_key_conflict"},
    )
    ingest_usage_event(session, payload)
    try:
        ingest_usage_event(session, payload.model_copy(update={"units": 11}))
    except Exception:
        return {"orgs_affected": 1}
    raise AssertionError("expected idempotency conflict")


def scenario_late_arriving_events(session, org_count: int) -> dict[str, int]:
    orgs, products = ensure_baseline(session, org_count)
    occurred = datetime(2026, 5, 4, tzinfo=timezone.utc)
    product = products["feature_flags"]
    expected = resolve_pricing_version(session, product.id, occurred)
    event = UsageEvent(
        organization_id=orgs[0].id,
        product_id=product.id,
        event_id="chaos-late-arriving",
        idempotency_key="chaos-late-arriving",
        units=100,
        occurred_at=occurred,
        received_at=occurred + timedelta(days=45),
        properties={"scenario": "late_arriving_events"},
    )
    session.add(event)
    session.flush()
    process_usage_event_core(session, event.id)
    assert event.pricing_version_id == expected.id
    return {"orgs_affected": 1}


def scenario_pricing_change_mid_cycle(session, org_count: int) -> dict[str, int]:
    orgs, products = ensure_baseline(session, org_count)
    product = products["session_replay"]
    create_pricing_version(
        session,
        product.id,
        datetime(2026, 6, 10, tzinfo=timezone.utc),
        5_000,
        Decimal("0.006"),
    )
    before = UsageEvent(
        organization_id=orgs[0].id,
        product_id=product.id,
        event_id="chaos-pricing-before",
        idempotency_key="chaos-pricing-before",
        units=10,
        occurred_at=datetime(2026, 6, 9, tzinfo=timezone.utc),
        properties={"scenario": "pricing_change_mid_cycle"},
    )
    after = UsageEvent(
        organization_id=orgs[0].id,
        product_id=product.id,
        event_id="chaos-pricing-after",
        idempotency_key="chaos-pricing-after",
        units=10,
        occurred_at=datetime(2026, 6, 11, tzinfo=timezone.utc),
        properties={"scenario": "pricing_change_mid_cycle"},
    )
    session.add_all([before, after])
    session.flush()
    process_usage_event_core(session, before.id)
    process_usage_event_core(session, after.id)
    assert before.pricing_version_id != after.pricing_version_id
    return {"orgs_affected": 1}


def scenario_failed_worker_retry(session, org_count: int) -> dict[str, int]:
    orgs, products = ensure_baseline(session, org_count)
    product = products["feature_flags"]
    event = UsageEvent(
        organization_id=orgs[0].id,
        product_id=product.id,
        event_id="chaos-failed-worker-retry",
        idempotency_key="chaos-failed-worker-retry",
        units=10,
        occurred_at=datetime(2026, 6, 18, tzinfo=timezone.utc),
        properties={"scenario": "failed_worker_retry"},
    )
    session.add(event)
    session.flush()
    try:
        process_usage_event_core(session, event.id, force_fail=True)
    except RuntimeError:
        pass
    process_usage_event_core(session, event.id)
    try:
        process_usage_event_core(session, event.id)
    except IntegrityError:
        pass
    count = session.execute(
        select(UsageLedgerEntry).where(UsageLedgerEntry.usage_event_id == event.id)
    ).scalars().all()
    assert len(count) == 1
    return {"orgs_affected": 1}


def scenario_partial_invoice_generation(session, org_count: int) -> dict[str, int]:
    orgs, products = ensure_baseline(session, org_count)
    for org in orgs:
        event = UsageEvent(
            organization_id=org.id,
            product_id=products["ai_observability"].id,
            event_id=f"chaos-partial-invoice-{org.slug}",
            idempotency_key=f"chaos-partial-invoice-{org.slug}",
            units=100,
            occurred_at=datetime(2026, 6, 12, tzinfo=timezone.utc),
            properties={"scenario": "partial_invoice_generation"},
        )
        session.add(event)
        session.flush()
        process_usage_event_core(session, event.id)
    generate_mock_stripe_invoice(session, "2026-06", partial_ratio=0.8)
    errors = detect_reconciliation_errors(session, "2026-06")
    missing = [error for error in errors if error.error_type == "missing_invoice_line"]
    assert missing
    return {"orgs_affected": org_count}


def scenario_credit_pool_exhaustion(session, org_count: int) -> dict[str, int]:
    orgs, products = ensure_baseline(session, org_count)
    event = UsageEvent(
        organization_id=orgs[0].id,
        product_id=products["ai_observability"].id,
        event_id="chaos-credit-pool",
        idempotency_key="chaos-credit-pool",
        units=1_000_000,
        occurred_at=datetime(2026, 6, 18, tzinfo=timezone.utc),
        properties={"scenario": "credit_pool_exhaustion"},
    )
    session.add(event)
    session.flush()
    process_usage_event_core(session, event.id)
    grant = CreditGrant(organization_id=orgs[0].id, amount_usd=Decimal("1.00"), reason="chaos small credit")
    session.add(grant)
    session.flush()
    session.add(CreditConsumption(credit_grant_id=grant.id, ledger_entry_id=event.ledger_entry.id, amount_consumed=Decimal("1.50")))
    errors = detect_reconciliation_errors(session, "2026-06")
    assert any(error.error_type == "credit_pool_mismatch" for error in errors)
    return {"orgs_affected": 1}


def scenario_negative_adjustment(session, org_count: int) -> dict[str, int]:
    orgs, products = ensure_baseline(session, org_count)
    event = UsageEvent(
        organization_id=orgs[0].id,
        product_id=products["ai_observability"].id,
        event_id="chaos-negative-adjustment",
        idempotency_key="chaos-negative-adjustment",
        units=100_000,
        occurred_at=datetime(2026, 6, 18, tzinfo=timezone.utc),
        properties={"scenario": "negative_adjustment"},
    )
    session.add(event)
    session.flush()
    process_usage_event_core(session, event.id)
    session.add(CreditGrant(organization_id=orgs[0].id, amount_usd=Decimal("0.50"), reason="corrective adjustment"))
    total = get_period_total(session, orgs[0].id, products["ai_observability"].id, "2026-06")
    assert total["amount_usd"] > 0
    return {"orgs_affected": 1}


SCENARIOS = {
    "duplicate_events": scenario_duplicate_events,
    "idempotency_key_conflict": scenario_idempotency_key_conflict,
    "late_arriving_events": scenario_late_arriving_events,
    "pricing_change_mid_cycle": scenario_pricing_change_mid_cycle,
    "failed_worker_retry": scenario_failed_worker_retry,
    "partial_invoice_generation": scenario_partial_invoice_generation,
    "credit_pool_exhaustion": scenario_credit_pool_exhaustion,
    "negative_adjustment": scenario_negative_adjustment,
}


def run_scenario(name: str, org_count: int, reset: bool = False) -> dict[str, int]:
    if name not in SCENARIOS:
        raise ValueError(f"unknown scenario: {name}")
    init_db(drop=reset)
    with SessionLocal() as session:
        result = SCENARIOS[name](session, org_count)
        session.commit()
        posthog_events.chaos_scenario_run(name, result["orgs_affected"])
        return result


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", required=True, choices=sorted(SCENARIOS))
    parser.add_argument("--orgs", type=int, default=10)
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()
    result = run_scenario(args.scenario, args.orgs, reset=args.reset)
    print(f"{args.scenario}: {result}")


if __name__ == "__main__":
    main()
