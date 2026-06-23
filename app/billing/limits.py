from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing import posthog_events
from app.billing.ledger import billing_period_for
from app.billing.models import CreditGrant, Organization, UsageLedgerEntry


STATUS_ORDER = {
    "ok": 0,
    "approaching_limit": 1,
    "over_limit": 2,
    "billing_blocked": 3,
}


def status_for_usage(units_consumed: int, limit_threshold: int) -> str:
    ratio = units_consumed / limit_threshold if limit_threshold else 0
    if ratio < 0.8:
        return "ok"
    if ratio < 1:
        return "approaching_limit"
    if ratio <= 1.1:
        return "over_limit"
    return "billing_blocked"


def _has_current_period_credit(session: Session, org_id: str, billing_period: str) -> bool:
    year, month = [int(part) for part in billing_period.split("-")]
    start = datetime(year, month, 1, tzinfo=timezone.utc)
    if month == 12:
        end = datetime(year + 1, 1, 1, tzinfo=timezone.utc)
    else:
        end = datetime(year, month + 1, 1, tzinfo=timezone.utc)
    return (
        session.execute(
            select(CreditGrant.id)
            .where(CreditGrant.organization_id == org_id)
            .where(CreditGrant.created_at >= start)
            .where(CreditGrant.created_at < end)
            .limit(1)
        ).scalar_one_or_none()
        is not None
    )


def aggregate_usage_limits(session: Session, now: datetime | None = None) -> dict[str, int]:
    now = now or datetime.now(timezone.utc)
    period = billing_period_for(now)
    updated = 0
    checked = 0

    orgs = session.execute(select(Organization).order_by(Organization.slug.asc())).scalars().all()
    for org in orgs:
        checked += 1
        consumed = session.execute(
            select(func.coalesce(func.sum(UsageLedgerEntry.units), 0)).where(
                UsageLedgerEntry.organization_id == org.id,
                UsageLedgerEntry.billing_period == period,
            )
        ).scalar_one()
        consumed_int = int(consumed or 0)
        proposed = status_for_usage(consumed_int, int(org.usage_limit_threshold))
        current_rank = STATUS_ORDER[org.billing_status]
        proposed_rank = STATUS_ORDER[proposed]
        if proposed_rank < current_rank and not _has_current_period_credit(session, org.id, period):
            proposed = org.billing_status
        if proposed != org.billing_status:
            org.billing_status = proposed
            updated += 1
            if proposed in {"over_limit", "billing_blocked"}:
                posthog_events.usage_limit_exceeded(org.id, proposed, consumed_int, int(org.usage_limit_threshold))

    session.flush()
    return {"checked": checked, "updated": updated}
