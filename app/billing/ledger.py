from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import TypedDict

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.billing import posthog_events
from app.billing.models import Product, UsageEvent, UsageLedgerEntry
from app.billing.pricing import compute_charge


class PeriodTotal(TypedDict):
    units: int
    amount_usd: Decimal


def billing_period_for(occurred_at: datetime) -> str:
    return f"{occurred_at.year:04d}-{occurred_at.month:02d}"


def write_ledger_entry(session: Session, usage_event: UsageEvent) -> UsageLedgerEntry:
    existing = session.execute(
        select(UsageLedgerEntry).where(UsageLedgerEntry.usage_event_id == usage_event.id)
    ).scalar_one_or_none()
    if existing is not None:
        raise IntegrityError("ledger entry already exists", {}, None)
    if usage_event.pricing_version is None:
        raise ValueError("usage event must be priced before writing a ledger entry")

    billing_period = billing_period_for(usage_event.occurred_at)
    consumed_before = session.execute(
        select(func.coalesce(func.sum(UsageLedgerEntry.units), 0)).where(
            UsageLedgerEntry.organization_id == usage_event.organization_id,
            UsageLedgerEntry.product_id == usage_event.product_id,
            UsageLedgerEntry.billing_period == billing_period,
        )
    ).scalar_one()

    amount = compute_charge(usage_event.units, usage_event.pricing_version, int(consumed_before or 0))
    entry = UsageLedgerEntry(
        usage_event_id=usage_event.id,
        organization_id=usage_event.organization_id,
        product_id=usage_event.product_id,
        pricing_version_id=usage_event.pricing_version_id,
        units=usage_event.units,
        unit_price=usage_event.pricing_version.price_per_unit,
        amount_usd=amount,
        billing_period=billing_period,
    )
    entry.usage_event = usage_event
    usage_event.ledger_entry = entry
    session.add(entry)
    session.flush()

    product_key = usage_event.product.key if usage_event.product is not None else usage_event.product_id
    posthog_events.ledger_entry_created(usage_event.organization_id, product_key, amount, billing_period)
    return entry


def get_period_total(session: Session, org_id: str, product_id: str, billing_period: str) -> PeriodTotal:
    units, amount = session.execute(
        select(
            func.coalesce(func.sum(UsageLedgerEntry.units), 0),
            func.coalesce(func.sum(UsageLedgerEntry.amount_usd), 0),
        ).where(
            UsageLedgerEntry.organization_id == org_id,
            UsageLedgerEntry.product_id == product_id,
            UsageLedgerEntry.billing_period == billing_period,
        )
    ).one()
    return {"units": int(units or 0), "amount_usd": Decimal(amount or 0)}


def get_ledger_entries(session: Session, org_id: str, billing_period: str) -> list[UsageLedgerEntry]:
    return list(
        session.execute(
            select(UsageLedgerEntry)
            .where(
                UsageLedgerEntry.organization_id == org_id,
                UsageLedgerEntry.billing_period == billing_period,
            )
            .order_by(UsageLedgerEntry.created_at.asc(), UsageLedgerEntry.id.asc())
        ).scalars()
    )


def product_totals_for_period(session: Session, billing_period: str) -> list[tuple[Product, int, Decimal]]:
    rows = session.execute(
        select(Product, func.coalesce(func.sum(UsageLedgerEntry.units), 0), func.coalesce(func.sum(UsageLedgerEntry.amount_usd), 0))
        .join(UsageLedgerEntry, UsageLedgerEntry.product_id == Product.id)
        .where(UsageLedgerEntry.billing_period == billing_period)
        .group_by(Product.id)
    ).all()
    return [(product, int(units or 0), Decimal(amount or 0)) for product, units, amount in rows]
