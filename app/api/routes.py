from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.schemas import (
    BatchUsageEventsIn,
    BatchUsageEventsOut,
    DashboardSummaryOut,
    FlagDecisionOut,
    OrganizationUsageOut,
    ProductUsageOut,
    ReconciliationErrorOut,
    ReconciliationRunIn,
    ReconciliationRunOut,
    UsageEventIn,
    UsageEventOut,
)
from app.billing import posthog_events
from app.billing.ledger import billing_period_for, get_period_total
from app.billing.models import (
    InvoiceLineItem,
    Organization,
    Product,
    ReconciliationError,
    ReconciliationRun,
    SessionLocal,
    UsageEvent,
    UsageLedgerEntry,
    init_db,
)
from app.billing.pricing import PricingNotFoundError, resolve_pricing_version
from app.billing.reconciliation import (
    ReconciliationFinding,
    build_summary_report,
    run_reconciliation,
)
from app.billing.workers import process_usage_event_core


app = FastAPI(title="HogBill", version="1.0")


@app.on_event("startup")
def startup() -> None:
    init_db(drop=False)


def require_api_key(x_api_key: Annotated[str | None, Header()] = None) -> None:
    expected = os.getenv("API_KEY", "dev-api-key")
    if x_api_key != expected:
        raise HTTPException(status_code=401, detail="invalid or missing API key")


def get_session() -> Session:
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


SessionDep = Annotated[Session, Depends(get_session)]
AuthDep = Annotated[None, Depends(require_api_key)]


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _resolve_org(session: Session, organization_ref: str) -> Organization:
    org = session.get(Organization, organization_ref)
    if org is None:
        org = session.execute(select(Organization).where(Organization.slug == organization_ref)).scalar_one_or_none()
    if org is None:
        raise HTTPException(status_code=404, detail="organization not found")
    return org


def _resolve_product(session: Session, product_key: str) -> Product:
    product = session.execute(select(Product).where(Product.key == product_key)).scalar_one_or_none()
    if product is None:
        raise HTTPException(status_code=404, detail="product not found")
    return product


def _same_time(left: datetime, right: datetime) -> bool:
    return left.replace(tzinfo=None) == right.replace(tzinfo=None)


def _payload_matches(existing: UsageEvent, org: Organization, product: Product, payload: UsageEventIn) -> bool:
    return (
        existing.organization_id == org.id
        and existing.product_id == product.id
        and existing.event_id == payload.event_id
        and existing.units == payload.units
        and _same_time(existing.occurred_at, payload.occurred_at)
        and (existing.properties or {}) == payload.properties
    )


def _event_out(existing: UsageEvent, status: str) -> UsageEventOut:
    return UsageEventOut(
        usage_event_id=existing.id,
        event_id=existing.event_id,
        idempotency_status=status,
        pricing_version_id=existing.pricing_version_id,
        ledger_entry_id=existing.ledger_entry.id if existing.ledger_entry else None,
    )


def _handle_existing(
    session: Session,
    existing: UsageEvent,
    org: Organization,
    product: Product,
    payload: UsageEventIn,
    status: str,
) -> UsageEventOut:
    if not _payload_matches(existing, org, product, payload):
        posthog_events.usage_event_ingested(org.id, product.key, payload.units, existing.pricing_version_id, "conflict")
        raise HTTPException(status_code=409, detail="duplicate idempotency key or event_id has different payload")
    posthog_events.usage_event_ingested(org.id, product.key, payload.units, existing.pricing_version_id, "duplicate")
    return _event_out(existing, status)


def ingest_usage_event(session: Session, payload: UsageEventIn) -> UsageEventOut:
    org = _resolve_org(session, payload.organization_id)
    product = _resolve_product(session, payload.product)

    by_key = session.execute(
        select(UsageEvent).where(UsageEvent.idempotency_key == payload.idempotency_key)
    ).scalar_one_or_none()
    if by_key is not None:
        return _handle_existing(session, by_key, org, product, payload, "duplicate")

    by_event = session.execute(
        select(UsageEvent).where(
            UsageEvent.organization_id == org.id,
            UsageEvent.event_id == payload.event_id,
        )
    ).scalar_one_or_none()
    if by_event is not None:
        return _handle_existing(session, by_event, org, product, payload, "duplicate")

    usage_event = UsageEvent(
        organization_id=org.id,
        product_id=product.id,
        event_id=payload.event_id,
        idempotency_key=payload.idempotency_key,
        units=payload.units,
        occurred_at=payload.occurred_at,
        received_at=datetime.now(timezone.utc),
        properties=payload.properties,
        status="pending",
    )
    session.add(usage_event)
    try:
        session.flush()
        ledger_entry_id = process_usage_event_core(session, usage_event.id)
        session.commit()
    except IntegrityError:
        session.rollback()
        winner = session.execute(
            select(UsageEvent).where(UsageEvent.idempotency_key == payload.idempotency_key)
        ).scalar_one_or_none()
        if winner is None:
            winner = session.execute(
                select(UsageEvent).where(
                    UsageEvent.organization_id == org.id,
                    UsageEvent.event_id == payload.event_id,
                )
            ).scalar_one_or_none()
        if winner is None:
            raise
        return _handle_existing(session, winner, org, product, payload, "duplicate")
    except PricingNotFoundError as exc:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    session.refresh(usage_event)
    posthog_events.usage_event_ingested(
        org.id,
        product.key,
        payload.units,
        usage_event.pricing_version_id,
        "new",
    )
    return UsageEventOut(
        usage_event_id=usage_event.id,
        event_id=usage_event.event_id,
        idempotency_status="new",
        pricing_version_id=usage_event.pricing_version_id,
        ledger_entry_id=ledger_entry_id,
    )


@app.post("/api/v1/usage/events", response_model=UsageEventOut)
def post_usage_event(_: AuthDep, payload: UsageEventIn, session: SessionDep) -> UsageEventOut:
    return ingest_usage_event(session, payload)


@app.post("/api/v1/usage/events/batch", response_model=BatchUsageEventsOut)
def post_usage_events_batch(_: AuthDep, payload: BatchUsageEventsIn, session: SessionDep) -> BatchUsageEventsOut:
    summary = {"accepted": 0, "duplicates": 0, "conflicts": 0, "failed": 0}
    for item in payload.events:
        try:
            result = ingest_usage_event(session, item)
            if result.idempotency_status == "new":
                summary["accepted"] += 1
            else:
                summary["duplicates"] += 1
        except HTTPException as exc:
            if exc.status_code == 409:
                summary["conflicts"] += 1
            else:
                summary["failed"] += 1
            session.rollback()
        except Exception:
            summary["failed"] += 1
            session.rollback()
    return BatchUsageEventsOut(**summary)


@app.get("/api/v1/organizations/{org_id}/usage", response_model=OrganizationUsageOut)
def get_organization_usage(
    _: AuthDep,
    org_id: str,
    session: SessionDep,
    period: str | None = Query(default=None, pattern=r"^\d{4}-\d{2}$"),
) -> OrganizationUsageOut:
    org = _resolve_org(session, org_id)
    billing_period = period or billing_period_for(datetime.now(timezone.utc))
    products: list[ProductUsageOut] = []
    for product in session.execute(select(Product).order_by(Product.key.asc())).scalars():
        total = get_period_total(session, org.id, product.id, billing_period)
        pricing = resolve_pricing_version(session, product.id, datetime.now(timezone.utc))
        free_tier_remaining = max(0, int(pricing.free_tier_units) - total["units"])
        billable_units = max(0, total["units"] - int(pricing.free_tier_units))
        products.append(
            ProductUsageOut(
                product=product.key,
                units_consumed=total["units"],
                free_tier_remaining=free_tier_remaining,
                billable_units=billable_units,
                estimated_charge=total["amount_usd"],
            )
        )
    return OrganizationUsageOut(
        organization_id=org.id,
        billing_period=billing_period,
        billing_status=org.billing_status,
        products=products,
    )


@app.get("/api/v1/flags/{flag_key}", response_model=FlagDecisionOut)
def get_flag_decision(
    _: AuthDep,
    flag_key: str,
    session: SessionDep,
    organization_id: str = Query(...),
) -> FlagDecisionOut:
    org = _resolve_org(session, organization_id)
    if org.billing_status == "billing_blocked":
        posthog_events.billing_flag_evaluated(org.id, flag_key, "disabled", "usage_limit_exceeded")
        return FlagDecisionOut(enabled=False, reason="usage_limit_exceeded")
    if org.billing_status == "over_limit":
        posthog_events.billing_flag_evaluated(org.id, flag_key, "disabled", "over_limit")
        return FlagDecisionOut(enabled=False, reason="over_limit")
    posthog_events.billing_flag_evaluated(org.id, flag_key, "enabled", None)
    return FlagDecisionOut(enabled=True)


def _finding_to_out(finding: ReconciliationFinding) -> ReconciliationErrorOut:
    detail = {
        key: format(value, "f") if isinstance(value, Decimal) else value
        for key, value in finding.detail.items()
    }
    return ReconciliationErrorOut(
        organization_id=finding.organization_id,
        error_type=finding.error_type,
        detail=detail,
        human_summary=finding.human_summary,
    )


@app.post("/api/v1/reconciliation/run", response_model=ReconciliationRunOut)
def post_reconciliation_run(_: AuthDep, payload: ReconciliationRunIn, session: SessionDep) -> ReconciliationRunOut:
    if payload.dry_run:
        result = run_reconciliation(session, payload.billing_period, dry_run=True)
        return ReconciliationRunOut(
            run_id=result.run_id,
            billing_period=result.billing_period,
            status=result.status,
            report=result.report,
            errors=[_finding_to_out(error) for error in result.errors],
        )
    run = ReconciliationRun(billing_period=payload.billing_period, status="running")
    session.add(run)
    session.flush()
    result = run_reconciliation(session, payload.billing_period, dry_run=False, run_id=run.id)
    session.commit()
    return ReconciliationRunOut(
        run_id=result.run_id,
        billing_period=result.billing_period,
        status=result.status,
        report=result.report,
        errors=[_finding_to_out(error) for error in result.errors],
    )


@app.get("/api/v1/reconciliation/runs/{run_id}", response_model=ReconciliationRunOut)
def get_reconciliation_run(_: AuthDep, run_id: str, session: SessionDep) -> ReconciliationRunOut:
    run = session.get(ReconciliationRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="reconciliation run not found")
    errors = session.execute(
        select(ReconciliationError)
        .where(ReconciliationError.run_id == run.id)
        .order_by(ReconciliationError.created_at.asc(), ReconciliationError.id.asc())
    ).scalars().all()
    findings = [
        ReconciliationFinding(error.organization_id, error.error_type, error.detail, error.human_summary)
        for error in errors
    ]
    return ReconciliationRunOut(
        run_id=run.id,
        billing_period=run.billing_period,
        status=run.status,
        report=build_summary_report(run.billing_period, findings),
        errors=[_finding_to_out(finding) for finding in findings],
    )


@app.get("/api/v1/dashboard/summary", response_model=DashboardSummaryOut)
def get_dashboard_summary(_: AuthDep, session: SessionDep) -> DashboardSummaryOut:
    total_events = int(session.execute(select(func.count(UsageEvent.id))).scalar_one() or 0)
    total_orgs = int(session.execute(select(func.count(Organization.id))).scalar_one() or 0)
    total_errors = int(session.execute(select(func.count(ReconciliationError.id))).scalar_one() or 0)
    total_runs = int(session.execute(select(func.count(ReconciliationRun.id))).scalar_one() or 0)
    duplicate_rate = 0.0
    error_rate = float(Decimal(total_errors) / Decimal(total_runs)) if total_runs else 0.0
    revenue_rows = session.execute(
        select(Product.key, func.coalesce(func.sum(UsageLedgerEntry.amount_usd), 0))
        .join(UsageLedgerEntry, UsageLedgerEntry.product_id == Product.id)
        .group_by(Product.key)
    ).all()
    revenue = {key: Decimal(amount or 0) for key, amount in revenue_rows}
    orgs_at_limit = int(
        session.execute(
            select(func.count(Organization.id)).where(
                Organization.billing_status.in_(["over_limit", "billing_blocked"])
            )
        ).scalar_one()
        or 0
    )
    _ = session.execute(select(func.count(InvoiceLineItem.id))).scalar_one()
    return DashboardSummaryOut(
        total_events_ingested=total_events,
        total_orgs=total_orgs,
        duplicate_event_rate=duplicate_rate,
        reconciliation_error_rate=error_rate,
        total_revenue_by_product=revenue,
        orgs_at_or_over_limit=orgs_at_limit,
    )
