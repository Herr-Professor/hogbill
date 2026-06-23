from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.billing.models import PricingVersion


class PricingNotFoundError(LookupError):
    pass


class PricingOverlapError(ValueError):
    pass


def _comparable(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=None)


def resolve_pricing_version(session: Session, product_id: str, occurred_at: datetime) -> PricingVersion:
    statement = (
        select(PricingVersion)
        .where(PricingVersion.product_id == product_id)
        .where(PricingVersion.effective_from <= occurred_at)
        .where(or_(PricingVersion.effective_until.is_(None), PricingVersion.effective_until > occurred_at))
        .order_by(PricingVersion.effective_from.desc())
        .limit(1)
    )
    version = session.execute(statement).scalar_one_or_none()
    if version is None:
        raise PricingNotFoundError(f"no pricing version for product {product_id} at {occurred_at.isoformat()}")
    return version


def compute_charge(
    units: int,
    pricing_version: PricingVersion,
    existing_free_tier_consumed: int = 0,
) -> Decimal:
    free_tier = int(pricing_version.free_tier_units or 0)
    free_remaining = max(0, free_tier - int(existing_free_tier_consumed or 0))
    billable_units = max(0, int(units) - free_remaining)
    return (Decimal(billable_units) * Decimal(pricing_version.price_per_unit)).quantize(Decimal("0.0000000001"))


def _overlaps(existing: PricingVersion, effective_from: datetime, effective_until: datetime | None) -> bool:
    existing_from = _comparable(existing.effective_from)
    existing_until = _comparable(existing.effective_until)
    new_from = _comparable(effective_from)
    new_until = _comparable(effective_until)
    starts_before_existing_ends = existing_until is None or new_from < existing_until
    ends_after_existing_starts = new_until is None or new_until > existing_from
    return starts_before_existing_ends and ends_after_existing_starts


def create_pricing_version(
    session: Session,
    product_id: str,
    effective_from: datetime,
    free_tier_units: int,
    price_per_unit: Decimal,
    effective_until: datetime | None = None,
) -> PricingVersion:
    versions = session.execute(
        select(PricingVersion)
        .where(PricingVersion.product_id == product_id)
        .order_by(PricingVersion.effective_from.asc())
    ).scalars().all()

    active_to_close: PricingVersion | None = None
    for existing in versions:
        if (
            existing.effective_until is None
            and _comparable(existing.effective_from) < _comparable(effective_from)
            and effective_until is None
        ):
            active_to_close = existing
            continue
        if _overlaps(existing, effective_from, effective_until):
            raise PricingOverlapError("pricing version overlaps an existing effective range")

    if active_to_close is not None:
        active_to_close.effective_until = effective_from

    version = PricingVersion(
        product_id=product_id,
        effective_from=effective_from,
        effective_until=effective_until,
        free_tier_units=free_tier_units,
        price_per_unit=Decimal(price_per_unit),
    )
    session.add(version)
    session.flush()
    return version


def pricing_was_active(version: PricingVersion, occurred_at: datetime) -> bool:
    version_from = _comparable(version.effective_from)
    version_until = _comparable(version.effective_until)
    occurred = _comparable(occurred_at)
    if version_from > occurred:
        return False
    if version_until is not None and version_until <= occurred:
        return False
    return True
