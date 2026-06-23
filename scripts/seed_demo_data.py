from __future__ import annotations

import argparse
import random
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select

from app.billing.ledger import write_ledger_entry
from app.billing.models import (
    InvoiceLineItem,
    Organization,
    Product,
    SessionLocal,
    UsageEvent,
    init_db,
)
from app.billing.pricing import create_pricing_version, resolve_pricing_version
from app.billing.reconciliation import run_reconciliation
from app.billing.workers import process_usage_event_core
from scripts.generate_mock_stripe_invoice import generate_mock_stripe_invoice


PRODUCTS = [
    ("product_analytics", "Product Analytics", "event", 1_000_000, Decimal("0.000225")),
    ("session_replay", "Session Replay", "recording", 5_000, Decimal("0.005")),
    ("feature_flags", "Feature Flags", "request", 1_000_000, Decimal("0.0001")),
    ("ai_observability", "AI Observability", "token", 0, Decimal("0.00002")),
]


def seed_products_and_pricing(session) -> dict[str, Product]:
    products: dict[str, Product] = {}
    for key, display_name, unit_label, free_tier, rate in PRODUCTS:
        product = session.execute(select(Product).where(Product.key == key)).scalar_one_or_none()
        if product is None:
            product = Product(key=key, display_name=display_name, unit_label=unit_label)
            session.add(product)
            session.flush()
        products[key] = product
        if not product.pricing_versions:
            create_pricing_version(
                session,
                product.id,
                datetime(2026, 1, 1, tzinfo=timezone.utc),
                free_tier,
                rate,
            )
            if key == "feature_flags":
                create_pricing_version(
                    session,
                    product.id,
                    datetime(2026, 6, 15, tzinfo=timezone.utc),
                    free_tier,
                    Decimal("0.00012"),
                )
    session.flush()
    return products


def seed_organizations(session, count: int = 100) -> list[Organization]:
    orgs: list[Organization] = []
    for index in range(1, count + 1):
        slug = f"org-{index:03d}"
        org = session.execute(select(Organization).where(Organization.slug == slug)).scalar_one_or_none()
        if org is None:
            org = Organization(name=f"Demo Organization {index:03d}", slug=slug)
            session.add(org)
        orgs.append(org)
    session.flush()
    return orgs


def generate_usage(session, orgs: list[Organization], products: dict[str, Product]) -> None:
    random.seed(20260618)
    start = datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc)
    end = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
    current = start
    product_multipliers = {
        "product_analytics": 1800,
        "session_replay": 8,
        "feature_flags": 2400,
        "ai_observability": 9000,
    }
    while current <= end:
        for org_index, org in enumerate(orgs, start=1):
            if random.random() > 0.8:
                continue
            power_weight = max(1, int((len(orgs) - org_index + 1) ** 1.25))
            for product_key, product in products.items():
                units = max(1, int(power_weight * product_multipliers[product_key] * random.uniform(0.55, 1.35)))
                event = UsageEvent(
                    organization_id=org.id,
                    product_id=product.id,
                    event_id=f"{current:%Y%m%d}-{org.slug}-{product_key}",
                    idempotency_key=f"idem-{current:%Y%m%d}-{org.slug}-{product_key}",
                    units=units,
                    occurred_at=current,
                    received_at=current + timedelta(minutes=random.randint(1, 45)),
                    properties={"source": "seed", "day": current.strftime("%Y-%m-%d")},
                )
                session.add(event)
                session.flush()
                process_usage_event_core(session, event.id)
        current += timedelta(days=1)


def inject_known_errors(session, orgs: list[Organization], products: dict[str, Product]) -> None:
    may_lines = session.execute(
        select(InvoiceLineItem)
        .where(InvoiceLineItem.billing_period == "2026-05")
        .order_by(InvoiceLineItem.created_at.asc(), InvoiceLineItem.id.asc())
    ).scalars().all()
    for line in may_lines[:3]:
        line.quantity += 100
    if len(may_lines) > 3:
        duplicate_source = may_lines[3]
        session.add(
            InvoiceLineItem(
                organization_id=duplicate_source.organization_id,
                product_id=duplicate_source.product_id,
                source="stripe_mock",
                billing_period=duplicate_source.billing_period,
                quantity=duplicate_source.quantity,
                amount_usd=duplicate_source.amount_usd,
                invoice_ref=f"{duplicate_source.invoice_ref}-duplicate",
            )
        )

    feature_flags = products["feature_flags"]
    stale_version = resolve_pricing_version(session, feature_flags.id, datetime(2026, 6, 15, tzinfo=timezone.utc))
    stale_event = UsageEvent(
        organization_id=orgs[4].id,
        product_id=feature_flags.id,
        event_id="known-stale-pricing-version",
        idempotency_key="known-stale-pricing-version",
        units=25_000,
        occurred_at=datetime(2026, 5, 20, 12, 0, tzinfo=timezone.utc),
        received_at=datetime(2026, 6, 16, 12, 0, tzinfo=timezone.utc),
        properties={"source": "seed", "known_error": "stale_pricing_version"},
        pricing_version_id=stale_version.id,
        pricing_version=stale_version,
        status="priced",
    )
    session.add(stale_event)
    session.flush()
    write_ledger_entry(session, stale_event)


def seed_demo_data(org_count: int = 100) -> None:
    init_db(drop=True)
    with SessionLocal() as session:
        products = seed_products_and_pricing(session)
        orgs = seed_organizations(session, org_count)
        generate_usage(session, orgs, products)
        generate_mock_stripe_invoice(session, "2026-05", "mock_stripe_invoice_2026-05.csv")
        inject_known_errors(session, orgs, products)
        result = run_reconciliation(session, "2026-05", dry_run=False)
        session.commit()
        print(result.report)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--orgs", type=int, default=100)
    args = parser.parse_args()
    seed_demo_data(args.orgs)


if __name__ == "__main__":
    main()
